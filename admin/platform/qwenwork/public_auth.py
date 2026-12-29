"""千问办公公开注册入口（手机号纯协议登录，默认自动纯协议领会员）。

复用控制台「手机号登录（纯协议）」同一套服务流程：
1. `sms_send`：纯协议无痕验证取阿里云人机票据（无浏览器）→ `PurePhoneSession` 发码；
   会话对象只保存在服务端 `public_auth` 会话表里，前端只拿 `sid`。
2. `sms_verify`：提交验证码 → 换取 `web_token` + OAuth `refresh_token` → `import_record` 入库；
   `import_record` 检测到 `web_token` 会自动调度 `auto_claim.schedule_auto_claim`
   在后台跑纯协议店铺认证、阿里云授权与会员领取，无需访客做任何额外操作。
3. 邀请码 / 门禁 / 限流 / IP 绑定由聚合层 `admin/access/public_auth.py` 与 `join_gate` 统一处理。
"""
from __future__ import annotations

import logging

from fastapi import HTTPException

from admin.platform.qwenwork.services import accounts as qwen_accounts
from admin.platform.qwenwork.services import phone_protocol
from admin.platform.qwenwork.services import referral_phone
from admin.security import clean_display_name

logger = logging.getLogger("admin.public_auth.qwenwork")

spec = {"platform": "qwenwork", "label": "千问办公", "modes": ["sms"], "order": 15}

EXPIRES_IN = 540
MAX_VERIFY_ATTEMPTS = 5


def _mask_mobile(phone: str) -> str:
    p = (phone or "").strip()
    if len(p) < 7:
        return "***"
    return p[:3] + "****" + p[-4:]


def _public_error(status: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail=detail)


def sms_send(mobile: str, country: str, db, ip: str) -> dict:
    phone = str(mobile or "").strip()
    cc = str(country or "86").lstrip("+")
    if cc != "86" or len(phone) != 11 or not phone.isdigit() or not phone.startswith("1"):
        raise _public_error(400, "千问办公仅支持中国大陆 11 位手机号")

    try:
        cap = referral_phone.mint_captcha_token_and_abort(phone)
        ticket = str((cap.get("body") or {}).get("token") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("qwenwork public sms captcha failed: %s", str(exc)[:120])
        raise _public_error(400, "人机验证暂不可用，请稍后重试") from exc
    if not ticket:
        raise _public_error(400, "未能获取人机验证票据，请稍后重试")

    sess = phone_protocol.PurePhoneSession(phone, cc)
    try:
        sess.warm_up()
        sc, payload = sess.send_code(ticket)
    except phone_protocol.PhoneProtocolError as exc:
        raise _public_error(400, "发送验证码失败：%s" % str(exc.message or "")[:80]) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("qwenwork public sms send error: %s", str(exc)[:120])
        raise _public_error(502, "发送验证码失败，请稍后重试") from exc

    if sc != 200:
        msg = str((payload or {}).get("msg") or (payload or {}).get("message") or "发送太频繁，请稍后再试")
        raise _public_error(400, msg[:100])

    from admin import public_auth

    sid = public_auth.register_session("qwenwork", "sms", ip, {
        "sess": sess,  # 仅服务端内存持有，绝不序列化到前端
        "phone": phone,
        "attempts": 0,
    })
    return {
        "session": sid,
        "expires_in": EXPIRES_IN,
        "retry_after": int(sess.retry_after or 60),
        "masked_mobile": _mask_mobile(phone),
    }


def sms_verify(session_id: str, info: dict, code: str, password: str,
               db, ip: str) -> dict:
    data = info.get("data") or {}
    sess = data.get("sess")
    phone = str(data.get("phone") or "")
    if sess is None or not phone or sess.expired():
        raise _public_error(400, "登录会话已过期，请重新获取验证码")

    attempts = int(data.get("attempts") or 0)
    if attempts >= MAX_VERIFY_ATTEMPTS:
        raise _public_error(400, "验证码尝试次数过多，请重新获取验证码")

    try:
        credentials = phone_protocol.phone_verify_and_oauth(sess, code)
    except phone_protocol.PhoneProtocolError as exc:
        data["attempts"] = attempts + 1
        logger.info("qwenwork public sms verify rejected ip=%s left=%s", ip, MAX_VERIFY_ATTEMPTS - data["attempts"])
        raise _public_error(400, "短信验证码错误或已失效：%s" % str(exc.message or "")[:60]) from exc

    try:
        result = qwen_accounts.import_record(db, credentials)
    except ValueError as exc:
        raise _public_error(400, str(exc)[:120]) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("qwenwork public import_record failed")
        raise _public_error(502, "账号入库失败，请稍后重试") from exc

    account_id = int(result.get("account_id") or 0)
    try:
        from admin.models import Account

        acc = db.query(Account).filter(Account.id == account_id).first()
        if acc is not None:
            safe = clean_display_name(acc.name, "") or clean_display_name(acc.uid, "") or "千问办公账号"
            if safe != acc.name:
                acc.name = safe
                db.commit()
            from admin import public_auth

            public_auth.refresh_account_quota(db, "qwenwork", acc)
    except Exception:  # noqa: BLE001 - 名称去毒或刷新失败不影响入库结果
        logger.debug("qwenwork public post-import sanitize skipped", exc_info=True)

    # import_record 已因带 web_token 自动调度纯协议领会员；这里显式兜底再触发一次（同 uid 内部去重）。
    try:
        from admin.platform.qwenwork.services import auto_claim

        auto_claim.schedule_auto_claim(account_id, delay=0.5)
    except Exception:  # noqa: BLE001
        logger.debug("qwenwork public auto_claim schedule fallback skipped", exc_info=True)

    return {"status": "done", "account": {"name": _mask_mobile(phone)}}


def poll(session_id: str, db, info: dict) -> dict:
    return {"status": "pending"}


def cancel(session_id: str, info: dict) -> None:
    data = (info or {}).get("data") or {}
    data.pop("sess", None)
    return None
