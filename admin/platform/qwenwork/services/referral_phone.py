# -*- coding: utf-8 -*-
"""千问办公：手机号纯协议发码 + 注册/登录 + OAuth 续期凭证 + 邀请领会员。

全链路（人机票据、发码、验码、登录、OAuth 换票、领会员）均为纯协议实现，
**不启动任何本地浏览器（无头或有头都不用）**：
  - 阿里云 Captcha V3 票据：在 Node VM 沙箱中运行官方 SDK 做无痕验证
    （`aliyun_traceless.mint_traceless_token`）；
  - 发码 / 验码 / OAuth：纯 HTTP（urllib，见 `phone_protocol.py`）。
"""
from __future__ import annotations

import json
from typing import Any

from admin.platform.qwenwork.services import phone_protocol
from admin.platform.qwenwork.services.aliyun_traceless import mint_traceless_token

BASE = phone_protocol.BASE
UA = phone_protocol.UA


def mint_captcha_token_and_abort(phone: str, timeout_s: int = 45) -> dict[str, Any]:
    """纯协议获取阿里云无痕人机票据（保留原函数签名以兼容全部调用方）。

    返回 `{"url": ..., "body": {"token": ...}}` 结构与旧版一致，
    全程不打开浏览器、也不向发码接口发送请求。
    """
    token = mint_traceless_token(timeout_s=float(timeout_s))
    return {
        "url": f"{BASE}/user/phone/send-code",
        "body": {"phone_number": str(phone or ""), "country_code": "86",
                 "purpose": "login", "token": token},
        "headers": {},
        "traceless": True,
    }


def run_phone_referral(phone: str, code_provider, share_code: str = "GRQRN6AUUDEGII3YEFP4TBBRZE",
                       pre_ticket: str | None = None, *, auto_claim: bool = True) -> dict[str, Any]:
    """手机号纯协议注册/登录 + OAuth 续期凭证 + 自动领会员。"""
    from admin.platform.qwenwork.services.referral import QwenSession, run_flow

    sess = phone_protocol.PurePhoneSession(phone)
    sess.warm_up()

    ticket = pre_ticket
    if not ticket:
        cap = mint_captcha_token_and_abort(phone)
        ticket = str((cap.get("body") or {}).get("token") or "")
    if not ticket:
        raise RuntimeError("空的人机验证票据")

    sc, res = sess.send_code(ticket)
    print(f"[phone 1] send-code -> {sc} {json.dumps(res, ensure_ascii=False)[:200]}")
    if sc != 200:
        raise RuntimeError(f"纯协议发码失败：HTTP {sc} {res.get('msg') or res}")

    code = code_provider(phone)
    if not code:
        raise RuntimeError("未提供短信验证码")
    creds = phone_protocol.phone_verify_and_oauth(sess, code)
    print(f"[phone 2] verify + oauth ok uid={creds.get('uid')} rt={str(creds.get('refresh_token'))[:10]}")
    if not auto_claim:
        return creds

    qs = QwenSession(str(creds.get("web_token") or ""))
    # 先领 98 元店铺认证券，再检查/领取 28 元首次调用礼包
    res = run_flow(qs, share_code=share_code)
    try:
        from admin.platform.qwenwork.services.auto_claim import _claim_first_call_gift
        first = _claim_first_call_gift(qs, str(creds.get("uid") or ""), 0)
        res["first_call_gift"] = first
    except Exception:  # noqa: BLE001
        pass
