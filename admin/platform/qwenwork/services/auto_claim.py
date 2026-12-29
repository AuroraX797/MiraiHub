# -*- coding: utf-8 -*-
"""千问办公：导入/注册到网关后自动判断并纯协议领取会员。

- 已领取（benefit_received 且 subscription_status）→ 标记「已领取（无需重复）」；
- 未领取 → 检查阿里云绑定；未绑定时停在「等待阿里云绑定验证码」，
  绑定完成后自动继续：正在填表 → 提交中 → 等待权益下派中 → 已完成；
- 状态写入 claim_state（中文阶段）。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from admin.platform.qwenwork.services import claim_state
from admin.platform.qwenwork.services import referral as ref_svc
from admin.platform.qwenwork.services.aliyun_bind import (
    AliyunBindError, discover_accounts, get_state as aliyun_get_state,
    bind_and_authorize, create_and_bind, try_auto_bind,
)

logger = logging.getLogger("admin.platform.qwenwork.auto_claim")

_RUNNING: set[str] = set()
_LOCK = threading.Lock()

PHASE_MAP = {
    "filling": "filling",
    "submitting": "submitting",
    "waiting_benefit": "waiting_benefit",
    "completed": "completed",
    "already": "already",
    "activating": "activating",
}


def schedule_auto_claim(account_id: int, *, delay: float = 0.0) -> bool:
    """后台线程跑自动领取（同一 uid 去重）。返回是否新起线程。"""
    from admin.platform.qwenwork.services.accounts import get_account, credentials_of
    from admin.db import SessionLocal

    db = SessionLocal()
    try:
        account = get_account(db, int(account_id or 0))
        if account is None:
            return False
        uid = str(account.uid or "")
        creds = credentials_of(account)
    finally:
        db.close()
    if not uid:
        return False
    with _LOCK:
        if uid in _RUNNING:
            return False
        _RUNNING.add(uid)

    def _target():
        try:
            if delay:
                time.sleep(delay)
            run_auto_claim(int(account_id or 0))
        except Exception:  # noqa: BLE001
            logger.exception("千问办公自动领取线程异常 uid=%s", uid)
            try:
                claim_state.set_phase(uid, "failed", message="自动领取线程异常", account_id=account_id,
                                      error="thread_error")
            except Exception:  # noqa: BLE001
                pass
        finally:
            with _LOCK:
                _RUNNING.discard(uid)

    threading.Thread(target=_target, name=f"qwen-claim-{uid[:8]}", daemon=True).start()
    return True


def _progress(uid: str, account_id: int):
    def _cb(phase: str, **kw: Any) -> None:
        mapped = PHASE_MAP.get(phase)
        if not mapped:
            return
        claim_state.set_phase(uid, mapped, account_id=account_id, **kw)
    return _cb


def run_auto_claim(account_id: int, *, share_code: str = ref_svc.DEFAULT_SHARE_CODE) -> dict[str, Any]:
    """自动领取主流程（同步执行，供线程或手动调用）。"""
    from admin.db import SessionLocal
    from admin.platform.qwenwork.services.accounts import get_account, credentials_of, token_of

    db = SessionLocal()
    try:
        account = get_account(db, int(account_id or 0))
        if account is None:
            return {"ok": False, "error": "账号不存在"}
        uid = str(account.uid or "")
        creds = credentials_of(account)
    finally:
        db.close()
    if not uid:
        return {"ok": False, "error": "账号缺少 uid"}

    web_token = str(creds.get("web_token") or "").strip()
    if not web_token:
        # 没有网页会话凭证：先查是否已领取（用 OAuth token 接口只能确认已登录），
        # 无法调用领会员接口，直接标记失败原因。
        claim_state.set_phase(uid, "failed", account_id=account_id,
                              message="缺少网页会话凭证（web_token），无法自动领取；请用手机号纯协议重新登录该账号",
                              error="missing_web_token")
        return {"ok": False, "phase": "failed", "message": "missing_web_token"}

    sess = ref_svc.QwenSession(web_token)
    claim_state.set_phase(uid, "checking", account_id=account_id, message="正在检查会员领取状态")
    try:
        st = ref_svc.check_status(sess)
    except Exception as exc:  # noqa: BLE001
        claim_state.set_phase(uid, "failed", account_id=account_id, message=f"查询领取状态失败：{exc}",
                              error=str(exc)[:200])
        return {"ok": False, "phase": "failed"}

    if st.get("http_user") != 200:
        claim_state.set_phase(uid, "failed", account_id=account_id,
                              message=f"网页会话凭证无效（HTTP {st.get('http_user')}）", error="unauthorized")
        return {"ok": False, "phase": "failed"}

    if st.get("benefit_received") and st.get("subscription_status"):
        # 98 元店铺权益已到账，但 28 元首次调用礼包可能仍未领取 —— 继续检查并补领。
        first = _claim_first_call_gift(sess, uid, account_id)
        extra = ""
        if isinstance(first, dict) and first.get("state") in ("arrived", "claimed"):
            extra = "；28 元首次调用礼包已到账"
        elif isinstance(first, dict) and first.get("needs_first_call"):
            extra = "；28 元礼包待完成首次调用"
        row = claim_state.set_phase(uid, "already", account_id=account_id,
                                    message=f"已领取 {st.get('plan_name')}（无需重复）{extra}",
                                    benefit_received=True, plan_name=st.get("plan_name"),
                                    next_due_date=st.get("next_due_date"))
        return {"ok": True, "already_claimed": True, "phase": "already", "status": row}

    # 1) 先看 ecommerce 礼包本身是否已到 claimable/processing（例如之前店铺已审过但没领会员）
    try:
        _, e_st = ref_svc.benefit_state(sess, "ecommerce")
    except Exception:  # noqa: BLE001
        e_st = {}
    e_state = str(e_st.get("state") or "")
    if e_state in ("claimable", "processing"):
        out = finish_membership_claim(sess, uid, account_id, creds, from_state=e_state)
        if out is not None:
            return out

    # 2) 店铺认证 / 填表提交（注意：未绑阿里云也能先审店铺，阿里云只在最后 claim 发放时要求）
    cb = _progress(uid, account_id)
    try:
        res = ref_svc.run_flow(sess, share_code=share_code, progress=cb, max_wait_s=60)
    except Exception as exc:  # noqa: BLE001
        claim_state.set_phase(uid, "failed", account_id=account_id, message=f"领取失败：{exc}",
                              error=str(exc)[:300])
        return {"ok": False, "phase": "failed", "error": str(exc)[:300]}

    if res.get("already_claimed"):
        row = claim_state.set_phase(uid, "already", account_id=account_id,
                                    message=f"已领取 {res.get('plan_name')}（无需重复）",
                                    benefit_received=True, plan_name=res.get("plan_name"))
        return {"ok": True, "already_claimed": True, "phase": "already", "status": row}

    if res.get("subscription_status") and res.get("plan_name"):
        _claim_first_call_gift(sess, uid, account_id)
        row = claim_state.set_phase(uid, "completed", account_id=account_id,
                                    message=f"权益已到账：{res.get('plan_name')}（到期 {res.get('next_due_date')}）",
                                    benefit_received=True, plan_name=res.get("plan_name"),
                                    next_due_date=res.get("next_due_date"), shop_id=res.get("shop_id"),
                                    **({"receipt": res["receipt"]} if res.get("receipt") else {}))
        return {"ok": True, "phase": "completed", "status": row}

    # 3) 店铺已通过但会员还没下派（常见于阿里云未授权 aliyun_authorization_required）：补绑 + claim
    out = finish_membership_claim(sess, uid, account_id, creds, shop_id=res.get("shop_id"))
    if out is not None:
        return out

    # 已提交但还没到账：继续轮询一段时间
    claim_state.set_phase(uid, "waiting_benefit", account_id=account_id,
                          message="已提交审核，等待权益下派中", shop_id=res.get("shop_id"))
    deadline = time.time() + 180
    while time.time() < deadline:
        time.sleep(8)
        try:
            st = ref_svc.check_status(sess)
        except Exception:  # noqa: BLE001
            continue
        if st.get("benefit_received") and st.get("subscription_status"):
            row = claim_state.set_phase(uid, "completed", account_id=account_id,
                                        message=f"权益已到账：{st.get('plan_name')}（到期 {st.get('next_due_date')}）",
                                        benefit_received=True, plan_name=st.get("plan_name"),
                                        next_due_date=st.get("next_due_date"), shop_id=res.get("shop_id"))
            return {"ok": True, "phase": "completed", "status": row}
    row = claim_state.set_phase(uid, "waiting_benefit", account_id=account_id,
                                message="已提交，权益仍在审核/下派中；可稍后调用 claim/start 重新检查",
                                shop_id=res.get("shop_id"))
    return {"ok": True, "phase": "waiting_benefit", "status": row}


def _refresh_credits_snapshot(account_id: int) -> None:
    if not account_id:
        return
    try:
        from admin.db import SessionLocal
        from admin.platform.qwenwork.services import accounts as qwen_accounts
        db = SessionLocal()
        try:
            acc = qwen_accounts.get_account(db, int(account_id))
            if acc is not None:
                qwen_accounts.sync_quota(db, acc)
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        logger.info("领取后刷新积分快照失败 account=%s", account_id, exc_info=True)


def finish_membership_claim(sess, uid: str, account_id: int, creds: dict | None = None,
                            *, shop_id: Any = None, from_state: str = "") -> dict[str, Any] | None:
    """在店铺权益已确认/可领取后，确保阿里云已绑定并调用 newcomer/claim 领取会员。

    返回 dict 表示流程已终结（成功或停在等待绑定验证码）；返回 None 表示还没结论，
    调用方可继续走审核轮询兜底。
    """
    creds = creds or {}
    claim_state.set_phase(uid, "activating", account_id=account_id,
                          message="正在绑定/检查阿里云授权并领取会员", shop_id=shop_id)
    bound_ok = False
    try:
        auto = try_auto_bind(sess)
        bound_ok = bool(auto.get("ok"))
        if not bound_ok and auto.get("need_code"):
            return _pause_for_bind_code(sess, uid, account_id, creds,
                                        reason=str(auto.get("reason") or ""))
    except Exception as exc:  # noqa: BLE001
        logger.info("自动绑定阿里云异常 uid=%s：%s", uid, exc)

    # 阿里云绑定好了 → 查 ecommerce 状态并 claim
    try:
        _, st_e = ref_svc.benefit_state(sess, "ecommerce")
        state = str(st_e.get("state") or from_state or "")
        if state in ("claimable", ""):
            sc_c, res_c = ref_svc.claim_newcomer(sess, "ecommerce")
            logger.info("newcomer/claim ecommerce -> %s %s", sc_c, str(res_c)[:200])
        elif state == "arrived":
            st_now = ref_svc.check_status(sess)
            if st_now.get("subscription_status"):
                _refresh_credits_snapshot(account_id)
                _claim_first_call_gift(sess, uid, account_id)
                row = claim_state.set_phase(uid, "completed", account_id=account_id,
                                            message=f"权益已到账：{st_now.get('plan_name')}（到期 {st_now.get('next_due_date')}）",
                                            benefit_received=True, plan_name=st_now.get("plan_name"),
                                            next_due_date=st_now.get("next_due_date"), shop_id=shop_id)
                return {"ok": True, "phase": "completed", "status": row}
    except Exception as exc:  # noqa: BLE001
        logger.info("ecommerce claim 调用异常 uid=%s：%s", uid, exc)

    # 轮询会员到账
    deadline = time.time() + 45
    while time.time() < deadline:
        time.sleep(3)
        try:
            st = ref_svc.check_status(sess)
        except Exception:  # noqa: BLE001
            continue
        if st.get("subscription_status") and st.get("plan_name"):
            _refresh_credits_snapshot(account_id)
            _claim_first_call_gift(sess, uid, account_id)
            row = claim_state.set_phase(uid, "completed", account_id=account_id,
                                        message=f"纯协议领取成功：{st.get('plan_name')}（到期 {str(st.get('next_due_date') or '')[:10]}）",
                                        benefit_received=True, plan_name=st.get("plan_name"),
                                        next_due_date=st.get("next_due_date"), shop_id=shop_id)
            return {"ok": True, "phase": "completed", "status": row}

    # 若仍卡在阿里云授权，进入补验证码分支
    if not bound_ok:
        try:
            bstate = str(aliyun_get_state(sess).get("binding_state") or "")
        except Exception:  # noqa: BLE001
            bstate = ""
        if bstate != "authorized":
            return _pause_for_bind_code(sess, uid, account_id, creds, reason="阿里云仍未授权")

    return None


def _pause_for_bind_code(sess, uid: str, account_id: int, creds: dict,
                         *, reason: str = "") -> dict[str, Any]:
    """纯协议自动绑定被拒（要求验证码）时：自动发绑定验证码并停在 waiting_bind_code。"""
    phone = str(creds.get("phone") or "").strip()
    auto_sent = False
    send_err = ""
    if phone:
        try:
            from admin.platform.qwenwork.services import referral_phone
            from admin.platform.qwenwork.services.aliyun_bind import send_bind_code
            cap = referral_phone.mint_captcha_token_and_abort(phone)
            ticket = str((cap.get("body") or {}).get("token") or "")
            if ticket:
                send_bind_code(sess, phone, ticket)
                auto_sent = True
        except Exception as exc:  # noqa: BLE001
            send_err = str(exc)[:120]

    msg = ("已自动发送阿里云绑定验证码到手机，提交验证码后自动领会员"
           if auto_sent else
           f"需要绑定阿里云账号授权才能发放会员；请调用 POST /api/qwenwork/claim/{account_id}/aliyun（mode=send）发码后再提交验证码")
    if reason and not auto_sent:
        msg = f"{msg}（{reason[:60]}）"
    row = claim_state.set_phase(
        uid, "waiting_bind_code", account_id=account_id,
        message=msg, pending_phone=phone, auto_sent_code=auto_sent,
        binding_state="unbound", **({"send_error": send_err} if send_err else {}),
    )
    return {"ok": False, "phase": "waiting_bind_code", "status": row,
            "binding_state": "unbound", "auto_sent_code": auto_sent}


def _claim_first_call_gift(sess, uid: str, account_id: int) -> dict[str, Any]:
    """检查并领取 ¥28「电脑桌面端首次调用」礼包（general 分支）。

    - arrived：已到账；
    - claimable：直接 claim；
    - conversation：需要先在桌面端发起首轮对话，由调用方触发后再查。
    """
    try:
        sc, st = ref_svc.benefit_state(sess, "general")
        state = str(st.get("state") or "")
        if state == "arrived":
            return {"ok": True, "state": "arrived", "already": True}
        if state == "claimable":
            sc2, res = ref_svc.claim_newcomer(sess, "general")
            if sc2 == 200:
                claim_state.set_phase(uid, "completed", account_id=account_id,
                                      message="28 元首次调用礼包已领取")
                return {"ok": True, "state": "claimed", "result": res}
            return {"ok": False, "state": "claim_failed", "result": res}
        if state == "conversation":
            # 需要先用该账号在客户端协议下发一次真实对话，任务未完成前无法领取。
            if account_id:
                try:
                    from admin.db import SessionLocal
                    from admin.platform.qwenwork.services import accounts as qwen_accounts
                    from admin.platform.qwenwork.services import chat as qwen_chat
                    from admin.platform.qwenwork.core import client as gwclient

                    db = SessionLocal()
                    try:
                        account = qwen_accounts.get_account(db, int(account_id))
                        if account is not None:
                            data = qwen_accounts.ensure_token(db, account)
                            token = qwen_accounts.token_of(data)
                            auid = qwen_accounts.uid_of(data)
                            mid = qwen_accounts.machine_id_of(data)
                            if token and auid:
                                body = {
                                    "model": "qwenwork-standard",
                                    "messages": [{"role": "user", "content": "你好"}],
                                    "max_tokens": 32,
                                    "stream": False,
                                }
                                catalog = gwclient.fetch_model_catalog(
                                    token, uid=auid, machine_id=mid, account_id=int(account.id))
                                plan = qwen_chat.prepare(db, account, body, catalog=catalog)
                                resp = qwen_chat.collect_openai(plan)
                                if not (resp.get("choices") or []):
                                    return {"ok": False, "state": "conversation", "needs_first_call": True}
                    finally:
                        db.close()
                except Exception as exc:  # noqa: BLE001
                    logger.info("触发首次对话失败（28 元礼包）：%s", exc)
                    return {"ok": False, "state": "conversation", "needs_first_call": True}
            # 对话已发，等一会儿重新查状态
            time.sleep(3)
            sc, st = ref_svc.benefit_state(sess, "general")
            state = str(st.get("state") or "")
            if state == "arrived":
                return {"ok": True, "state": "arrived"}
            if state == "claimable":
                sc2, res = ref_svc.claim_newcomer(sess, "general")
                if sc2 == 200:
                    claim_state.set_phase(uid, "completed", account_id=account_id,
                                          message="28 元首次调用礼包已领取")
                    return {"ok": True, "state": "claimed", "result": res}
                return {"ok": False, "state": "claim_failed", "result": res}
            return {"ok": False, "state": state or "conversation", "needs_first_call": True}
        return {"ok": False, "state": state or "unknown"}
    except Exception as exc:  # noqa: BLE001
        logger.info("检查 28 元礼包状态失败：%s", exc)
        return {"ok": False, "error": str(exc)[:160]}


def bind_aliyun_for_account(account_id: int, *, phone: str = "", code: str = "",
                            captcha_token: str = "", mode: str = "verify") -> dict[str, Any]:
    """给指定账号发送或校验阿里云绑定验证码；校验成功自动恢复领取。"""
    from admin.db import SessionLocal
    from admin.platform.qwenwork.services.accounts import get_account, credentials_of

    db = SessionLocal()
    try:
        account = get_account(db, int(account_id or 0))
        if account is None:
            return {"ok": False, "error": "账号不存在"}
        uid = str(account.uid or "")
        creds = credentials_of(account)
    finally:
        db.close()
    web_token = str(creds.get("web_token") or "").strip()
    if not web_token:
        return {"ok": False, "error": "缺少网页会话凭证，请用手机号纯协议重新登录"}
    phone = (phone or str(creds.get("phone") or "")).strip()
    sess = ref_svc.QwenSession(web_token)

    if mode == "send":
        from admin.platform.qwenwork.services.aliyun_bind import send_bind_code
        ticket = str(captcha_token or "").strip()
        if not ticket:
            # 未传票据时用纯协议无痕验证取一次票（不启动浏览器、不登录、不发码）
            from admin.platform.qwenwork.services import referral_phone
            cap = referral_phone.mint_captcha_token_and_abort(phone)
            ticket = str((cap.get("body") or {}).get("token") or "")
        if not ticket:
            return {"ok": False, "error": "缺少阿里云人机验证票据 captcha_token"}
        sent = send_bind_code(sess, phone, ticket)
        claim_state.set_phase(uid, "waiting_bind_code", account_id=account_id,
                              message="阿里云绑定验证码已发送，请提交验证码", pending_phone=phone)
        return {"ok": True, "retry_after_seconds": sent.get("retry_after_seconds", 60)}

    disc = discover_accounts(sess, phone, code)
    accounts = disc.get("accounts") or []
    current = disc.get("current_account") or (accounts[0] if accounts else None)
    verification_id = str(disc.get("verification_id") or "")
    if current and current.get("uid"):
        result = bind_and_authorize(sess, str(current["uid"]), verification_id)
    else:
        if not disc.get("can_create_account"):
            claim_state.set_phase(uid, "failed", account_id=account_id,
                                  message="没有可绑定的阿里云账号，且不允许创建新账号",
                                  error="no_aliyun_account")
            return {"ok": False, "error": "no_aliyun_account", "discover": disc}
        result = create_and_bind(sess, verification_id)
    after = aliyun_get_state(sess)
    authorized = str(after.get("binding_state")) == "authorized"
    claim_state.set_phase(uid, "activating", account_id=account_id,
                          message="阿里云账号已绑定，正在领取会员权益" if authorized else "阿里云绑定未完成",
                          binding_state=str(after.get("binding_state") or ""))
    if authorized:
        # 若店铺已审过，直接 claim 会员；否则触发完整自动领取流程
        out = finish_membership_claim(sess, uid, account_id, creds)
        if out is not None:
            return {"ok": True, "authorized": True, "state": after, "result": result, "claim": out}
        schedule_auto_claim(account_id, delay=0.5)
    return {"ok": True, "authorized": authorized, "state": after, "result": result}
