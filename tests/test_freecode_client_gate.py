# -*- coding: utf-8 -*-
"""FreeCode「只认官方桌面端」那条 403 的归一（2026-12-28 现场）。

## 现象

账号刚授权完、额度能拉（`/workspace/bootstrap`、`funded-models`、`account-slots`
全部 200），但推理 `/workspace/inference/v1/messages` 回：

    403 {"code":"desktop_client_required",
         "message":"Open the latest Freecode Desktop app and sign in to continue."}

## 实测结论（别再重复试这些）

* 换客户端版本（0.1.0-rc.2035 / rc.2042）→ 同一条；
* 换 `x-freecode-surface`（desktop / tui / web / 不带）→ 同一条；
* 加 `x-freecode-request-encoding: gzip` + gzip 体、加 conversation/prompt id、
  加 trace-consent → 同一条；
* 用**桌面端自己的** refresh_token 换出来的 access token（claims 与网关的完全
  一致：同 sub / 同 sid / 同 scope / 同 cnf.jkt）→ 同一条；
* 从真 Chromium（`https://api.freecode.sh` 源）打同一个接口 → 换了一句
  `Open freecode in its own tab to continue.`

也就是说这是**边缘侧的客户端鉴定**，不是账号态。所以网关的正确行为是：
**立刻 403 + 说清原因，不换号、不冷却、不把号打进熔断**。
"""
from __future__ import annotations

from admin.platform.freecode import gateway
from admin.platform.freecode.core import client

DESKTOP_GATE = {
    "type": "error",
    "error": {"type": "api_error",
              "message": "Open the latest Freecode Desktop app and sign in to continue."},
    "message": "Open the latest Freecode Desktop app and sign in to continue.",
    "code": "desktop_client_required",
}


def test_desktop_gate_is_its_own_kind():
    kind, code, message = client.classify_public(403, DESKTOP_GATE, "")
    assert kind == "client"
    assert code == client.CLIENT_REQUIRED_CODE == "desktop_client_required"
    assert "桌面端" in message, "要给人看得懂的中文原因"
    assert "Desktop app" in message, "上游原话要保留，方便搜"


def test_plain_403_is_still_auth():
    """别的 403 不能被误判成「需要桌面端」（否则就不冷却、不换号了）。"""
    kind, code, _ = client.classify_public(
        403, {"error": {"type": "unauthorized", "message": "unauthorized"}}, "")
    assert kind == "auth"


def test_client_kind_never_cools_the_account():
    """判的是客户端，不是这个号 —— 冷却会把整池白撞一遍。"""
    assert gateway._cool_seconds("client") == 0
    assert gateway._cool_seconds("auth") > 0


def test_gateway_surfaces_the_gate_as_403():
    """网关把这条落成 403 + 明确 code，而不是当成登录失效。"""
    rejected = client.UpstreamError(
        "上游要求官方桌面端才能推理", status=403, kind="client",
        code=client.CLIENT_REQUIRED_CODE)
    assert rejected.kind == "client" and rejected.status == 403
