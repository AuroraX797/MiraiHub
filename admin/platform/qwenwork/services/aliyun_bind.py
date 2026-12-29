# -*- coding: utf-8 -*-
"""千问办公：阿里云账号绑定/激活（纯 HTTP 协议）。

接口（来自官网 index-BqX7qQO_.js 还原）：
  GET  /user/v2/bind-account/state/aliyun
  GET  /user/v2/bind-account/profile-status/aliyun
  GET  /user/v2/bind-account/accounts/aliyun
  POST /user/v2/verification-codes
       {"scene":"aliyun_account_rebind","type":"sms","recipient":{"country_code":"86","phone_number":"..."},"captcha_token":"..."}
  POST /user/v2/bind-account/verify-code/aliyun
       {"type":"sms","recipient":{...},"code":"123456"} -> verification_id / accounts / can_create_account
  POST /user/v2/bind-account/bind-and-authorize/aliyun  {"uid":"...","verification_id":"..."}
  POST /user/v2/bind-account/create/aliyun             {"verification_id":"..."} + Idempotency-Key
"""
from __future__ import annotations

import uuid
from typing import Any, Callable


class AliyunBindError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", status: int = 0, payload: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.payload = payload or {}


def _unwrap(obj: Any) -> dict:
    if isinstance(obj, dict) and isinstance(obj.get("data"), dict):
        return obj["data"]
    return obj if isinstance(obj, dict) else {}


def get_state(sess) -> dict:
    sc, body = sess.request("GET", "/user/v2/bind-account/state/aliyun")
    if sc != 200:
        raise AliyunBindError("查询阿里云绑定状态失败：HTTP %s" % sc, status=sc, payload=body)
    return _unwrap(body)


def get_profile_status(sess) -> dict:
    sc, body = sess.request("GET", "/user/v2/bind-account/profile-status/aliyun")
    if sc != 200:
        raise AliyunBindError("查询阿里云资料状态失败：HTTP %s" % sc, status=sc, payload=body)
    return _unwrap(body)


def list_accounts(sess) -> dict:
    sc, body = sess.request("GET", "/user/v2/bind-account/accounts/aliyun")
    if sc != 200:
        raise AliyunBindError("查询阿里云账号列表失败：HTTP %s" % sc, status=sc, payload=body)
    return _unwrap(body)


def send_bind_code(sess, phone: str, captcha_token: str,
                   country_code: str = "86") -> dict:
    phone = str(phone or "").strip()
    if len(phone) != 11 or not phone.isdigit():
        raise AliyunBindError("手机号格式不正确", code="bad_phone")
    body = {
        "scene": "aliyun_account_rebind",
        "type": "sms",
        "recipient": {"country_code": country_code, "phone_number": phone},
        "captcha_token": str(captcha_token or ""),
    }
    sc, resp = sess.request("POST", "/user/v2/verification-codes", body)
    if sc != 200:
        raise AliyunBindError("发送阿里云绑定验证码失败：%s" % (resp.get("msg") or sc),
                              code=str(resp.get("code") or ""), status=sc, payload=resp)
    data = _unwrap(resp)
    return {"retry_after_seconds": int(data.get("retry_after_seconds") or 60), **data}


def discover_accounts(sess, phone: str, code: str, country_code: str = "86") -> dict:
    body = {
        "type": "sms",
        "recipient": {"country_code": country_code, "phone_number": str(phone or "").strip()},
        "code": str(code or "").strip(),
    }
    sc, resp = sess.request("POST", "/user/v2/bind-account/verify-code/aliyun", body)
    if sc != 200:
        raise AliyunBindError("校验阿里云绑定验证码失败：%s" % (resp.get("msg") or sc),
                              code=str(resp.get("code") or ""), status=sc, payload=resp)
    data = _unwrap(resp)
    if not data.get("verification_id"):
        raise AliyunBindError("上游未返回 verification_id", code="bad_response", payload=resp)
    return data


def bind_and_authorize(sess, uid: str, verification_id: str = "") -> dict:
    body = {"uid": str(uid or "").strip()}
    if verification_id:
        body["verification_id"] = verification_id
    sc, resp = sess.request("POST", "/user/v2/bind-account/bind-and-authorize/aliyun", body)
    if sc != 200 or _unwrap(resp).get("success") is False:
        raise AliyunBindError("绑定并授权阿里云账号失败：%s" % (resp.get("msg") or sc),
                              code=str(resp.get("code") or ""), status=sc, payload=resp)
    return _unwrap(resp)


def create_and_bind(sess, verification_id: str = "", idempotency_key: str = "") -> dict:
    key = idempotency_key or str(uuid.uuid4())
    body = {"verification_id": verification_id} if verification_id else {}
    # Qt 代码里 Idempotency-Key 是 create 分支的 headers
    sc, resp = _post_with_header(sess, "/user/v2/bind-account/create/aliyun", body, {"Idempotency-Key": key})
    if sc != 200 or _unwrap(resp).get("success") is False:
        raise AliyunBindError("创建并绑定阿里云账号失败：%s" % (resp.get("msg") or sc),
                              code=str(resp.get("code") or ""), status=sc, payload=resp)
    return _unwrap(resp)


def _post_with_header(sess, path: str, body: dict, headers: dict) -> tuple[int, dict]:
    # QwenSession.request 目前不支持自定义 header，直接借用其 opener 发一次
    import json
    import urllib.error
    import urllib.request
    hdr = {
        "accept": "application/json, text/plain, */*",
        "origin": "https://qwenwork.cn",
        "referer": "https://qwenwork.cn/app",
        "user-agent": getattr(sess, "ua", "") or ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                                   "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0"),
        "bx-v": "2.5.38",
        "x-marketing-csrf": "1",
        "x-mule-language": "zh-CN",
        "x-qwenwork-app-mode": "standard",
        "x-client-source": "web",
        "content-type": "application/json",
    }
    hdr.update(headers)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("https://qwenwork.cn" + path, data=data, headers=hdr, method="POST")
    try:
        with sess.opener.open(req, timeout=30) as resp:
            sc = resp.status
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        sc = exc.code or 0
        raw = exc.read().decode("utf-8", "replace")
    try:
        return sc, json.loads(raw) if raw else {}
    except ValueError:
        return sc, {"raw": raw[:300]}


def _is_need_verify_error(exc: Exception) -> bool:
    payload = getattr(exc, "payload", None) or {}
    code = str(getattr(exc, "code", "") or payload.get("code") or "").lower()
    msg = str(getattr(exc, "message", "") or str(exc)).lower()
    marks = ("verification-required", "verification_required", "verification_id",
             "need_verify", "need_verify_code", "invalid_verification", "resend-required")
    return any(m in code or m in msg for m in marks)


def try_auto_bind(sess) -> dict:
    """免二次短信验证码纯协议绑定阿里云（官方客户端 load() -> confirm() 分支）。

    官方前端首次绑定（非换绑）在 `GET /user/v2/bind-account/accounts/aliyun`
    返回候选账号列表时，直接 `POST bind-and-authorize/aliyun {uid}` 不带
    `verification_id` 即可绑定并授权；候选为空且 `can_create_account=true` 时
    走 `POST create/aliyun`（带 Idempotency-Key）。

    返回：
      {"ok": True, "bound": True, "state": ...} 绑定成功（含已绑定）
      {"ok": False, "need_code": True, ...} 上游要求短信验证码或名下无可用账号
    """
    state = get_state(sess)
    bstate = str(state.get("binding_state") or "")
    if bstate == "authorized":
        return {"ok": True, "bound": True, "already": True, "state": state}

    lst = list_accounts(sess)
    accounts = lst.get("accounts") or []
    last_exc: Exception | None = None

    # 优先当前已选中的候选，其次列表第一个
    ordered = sorted(accounts, key=lambda a: 0 if a.get("is_current") else 1)
    for acc in ordered:
        uid = str(acc.get("uid") or "").strip()
        if not uid:
            continue
        try:
            bind_and_authorize(sess, uid, "")
            after = get_state(sess)
            if str(after.get("binding_state") or "") == "authorized":
                return {"ok": True, "bound": True, "uid": uid, "state": after}
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if _is_need_verify_error(exc):
                return {"ok": False, "need_code": True, "reason": str(exc)[:200], "state": state}
            # 账号被占用 / 资料不全等换一个候选再试
            continue

    if not accounts and lst.get("can_create_account"):
        try:
            create_and_bind("", str(uuid.uuid4()))
            after = get_state(sess)
            if str(after.get("binding_state") or "") == "authorized":
                return {"ok": True, "bound": True, "created": True, "state": after}
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if _is_need_verify_error(exc):
                return {"ok": False, "need_code": True, "reason": str(exc)[:200], "state": state}

    return {
        "ok": False, "need_code": True, "state": state,
        "reason": str(last_exc or "名下没有可直接绑定的阿里云账号")[:200],
    }


def ensure_authorized(sess, phone: str, *, code_provider: Callable[[str], str] | None = None,
                      captcha_token: str = "", auto_create: bool = True) -> dict:
    """确保当前会话已绑定并授权阿里云账号。

    - 已 authorized 直接返回；
    - 需要绑定时用手机号 + 短信验证码走 verification-codes → verify-code → bind-and-authorize；
    - 没有验证码回调时抛出 need_code，由上层提示补验证码。
    """
    state = get_state(sess)
    bstate = str(state.get("binding_state") or "")
    next_action = str(state.get("next_action") or "")
    if bstate == "authorized" and not bool(state.get("has_pending_entitlements")):
        return {"ok": True, "authorized": True, "state": state}
    if bstate == "authorized" and bool(state.get("has_pending_entitlements")):
        # 已绑定但还有待领取权益：无需重新绑定
        return {"ok": True, "authorized": True, "state": state}

    if not code_provider:
        raise AliyunBindError("需要短信验证码绑定阿里云账号", code="need_bind_code", payload=state)
    if not captcha_token:
        raise AliyunBindError("发送阿里云绑定验证码需要阿里云滑块票据", code="need_captcha")

    sent = send_bind_code(sess, phone, captcha_token)
    code = code_provider(phone)
    if not code:
        raise AliyunBindError("未提供阿里云绑定验证码", code="need_bind_code")
    disc = discover_accounts(sess, phone, code)
    accounts = disc.get("accounts") or []
    current = disc.get("current_account") or state.get("current_account") or (accounts[0] if accounts else None)
    if not current and (not disc.get("can_create_account") or not auto_create):
        raise AliyunBindError("没有找到可绑定的阿里云账号", code="no_aliyun_account", payload=disc)
    uid = str((current or {}).get("uid") or (accounts[0].get("uid") if accounts else "") or "")
    verification_id = str(disc.get("verification_id") or "")
    if uid:
        result = bind_and_authorize(sess, uid, verification_id)
    else:
        result = create_and_bind(sess, verification_id)
    after = get_state(sess)
    return {"ok": True, "authorized": str(after.get("binding_state")) == "authorized",
            "state": after, "result": result, "sent": sent, "discover": disc}
