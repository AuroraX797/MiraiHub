"""FreeCode 上游客户端：设备授权、令牌刷新、Messages 推理（含流式）。

## 与其它平台最大的不同：鉴权是 DPoP

平台里绝大多数上游是 `Authorization: Bearer <token>`。FreeCode 要求每条请求
带一个**单次**的 ES256 证明（`dpop` 头），并把它和 access token 的哈希绑定
（`ath`）。所以这里不能只传 token，必须带上账号自己的 DPoP 私钥。

## 超时与重试口径

  令牌接口   15 秒（Cloudflare 后面，偶尔慢一档）
  推理请求   读超时 600 秒（长上下文 + 慢模型，客户端自己也是 600）

重试只做 1 次，且只对「连接层失败 / 502 / 503」这种幂等场景；401/403/429
一律不重试 —— 那是上游在做判定，重放只会加重风控（Marvis 的 4100404 就是
重放喂出来的）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import uuid
from urllib.parse import urlencode

import httpx

from . import endpoints, protocol

logger = logging.getLogger("admin.platform.freecode.client")

#: 令牌接口超时（秒）
AUTH_TIMEOUT = 15.0
#: 推理读超时（秒）—— 与客户端一致
INFER_TIMEOUT = 600.0
#: 连接超时（秒）
CONNECT_TIMEOUT = 15.0


class UpstreamError(RuntimeError):
    """上游失败。带 `status/kind/code/detail`，网关按 `kind` 决定冷却口径。"""

    def __init__(self, message: str, *, status: int = 0, kind: str = "upstream",
                 code: str = "", detail: str = "") -> None:
        super().__init__(message)
        self.message = str(message or "")
        self.status = int(status or 0)
        self.kind = str(kind or "upstream")
        self.code = str(code or "")
        self.detail = str(detail or "")

    def __str__(self) -> str:
        return self.message


def _classify(status: int, payload: dict, text: str) -> tuple[str, str, str]:
    """`(kind, code, message)` —— 把上游五花八门的错误体归一。"""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code") or error.get("type") or "")
        message = str(error.get("message") or "")
    elif isinstance(error, str):
        # OAuth 风格错误体（{`error`: "authorization_pending"}）：字符串本身就是
        # 机器可读的 code，丢了它就没法把「等授权」与真失败区分开。
        code, message = error.strip(), error
    else:
        code = str(payload.get("code") or "") if isinstance(payload, dict) else ""
        message = (str(payload.get("message") or "") if isinstance(payload, dict)
                   else "") or (text or "")[:400]
    if status in (401, 403):
        kind = "auth" if "device" not in code and "verif" not in code else "device"
    elif status == 402:
        kind = "quota"
    elif status == 429:
        kind = "rate_limit"
    elif status >= 500:
        kind = "upstream"
    else:
        kind = "request"
    if code in ("device_verification_required",):
        kind = "device"
    return kind, code, message


#: 上游「只认官方桌面端」的那条 403。**不是账号问题**：同号在桌面端能用，
#: 纯 HTTP 调用（本网关）一律被拒（2026-12-28 实测：换版本号、换 surface、
#: gzip 编码、换 token 来源都是同一条，见 `docs` 里的探针结论）。
CLIENT_REQUIRED_CODE = "desktop_client_required"


def classify_public(status: int, payload: dict, text: str) -> tuple[str, str, str]:
    """`_classify` 的对外版本：把「需要桌面端」单独归一成一类。

    为什么单独一类：这条必须**不换号、不冷却、不算号的错**。
    它判的是「你不是官方客户端」，跟哪个号没关系 —— 当成 auth 错误处理的话，
    每 10 分钟会把整个号池白撞一遍，还会把好号打进熔断。
    """
    kind, code, message = _classify(status, payload, text)
    raw = str(payload.get("code") or "") if isinstance(payload, dict) else ""
    if raw == CLIENT_REQUIRED_CODE or code == CLIENT_REQUIRED_CODE:
        return ("client", CLIENT_REQUIRED_CODE,
                "上游要求官方桌面端才能推理：%s（账号与令牌都正常，"
                "额度/资料接口都能用；这条 403 判的是客户端类型）" % (message or raw))
    return kind, code, message


def _json_of(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 - 非 JSON 错误体也要能报出来
        return {}
    return data if isinstance(data, dict) else {}


def sync_clock(headers: dict) -> None:
    """用响应头里的服务端时间校准 DPoP 的 `iat`（上游只容忍 2 秒偏差）。"""
    raw = ""
    for key, value in (headers or {}).items():
        if str(key).lower() == endpoints.SERVER_TIME_HEADER:
            raw = str(value)
            break
    if not raw:
        return
    try:
        server_ms = int(float(raw))
    except (TypeError, ValueError):
        return
    protocol.set_clock_offset_ms(server_ms - time.time() * 1000.0)


# ---------------------------------------------------------------------------
# 设备授权（没有本机登录态时用）
# ---------------------------------------------------------------------------
def device_code(*, installation_id: str = "", identity: str = "",
                dpop_jwk: dict | None = None) -> dict:
    """申请设备码：用户在浏览器里输 user_code 完成授权。

    设备流也要 DPoP：上游把 proof 里的公钥与后续 token 请求绑定，
    只在 token 那一步补 proof 会被判 `invalid_dpop_proof`。
    """
    url = endpoints.auth_origin() + endpoints.DEVICE_CODE_PATH
    body = {"client_id": endpoints.CLIENT_ID, "scope": endpoints.SCOPE,
            "resource": endpoints.api_origin()}
    headers = protocol.client_headers(installation_id, identity=identity)
    headers["content-type"] = "application/json"
    if dpop_jwk:
        headers["dpop"] = protocol.dpop_proof(dpop_jwk, "POST", url)
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
            response = http.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("申请设备码失败：%s" % exc, kind="upstream") from None
    sync_clock(dict(response.headers))
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "申请设备码失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:500])
    return payload


def poll_device_token(device_code_value: str, *, installation_id: str = "",
                      identity: str = "", dpop_jwk: dict | None = None) -> dict:
    """轮询设备流令牌。`authorization_pending` 会原样抛出，调用方继续轮。"""
    return _token_request({
        "grant_type": endpoints.DEVICE_GRANT,
        "device_code": str(device_code_value or ""),
        "client_id": endpoints.CLIENT_ID,
    }, dpop_jwk=dpop_jwk, installation_id=installation_id, identity=identity)


# ---------------------------------------------------------------------------
# 授权码（PKCE 回环回调）
# ---------------------------------------------------------------------------
def exchange_authorization_code(code: str, *, redirect_uri: str, code_verifier: str,
                                installation_id: str = "", identity: str = "",
                                dpop_jwk: dict | None = None) -> dict:
    """`grant_type=authorization_code` 换票（与客户端同一套参数）。

    `redirect_uri` 必须与 authorize 那一次**完全一致**，`code_verifier` 是
    PKCE 的原始值（不是 challenge）—— 这两处写错上游只会回一句
    `invalid_grant`，看不出是哪一处。
    """
    return _token_request({
        "grant_type": "authorization_code",
        "code": str(code or ""),
        "redirect_uri": str(redirect_uri or ""),
        "code_verifier": str(code_verifier or ""),
        "client_id": endpoints.CLIENT_ID,
        "resource": endpoints.api_origin(),
    }, dpop_jwk=dpop_jwk, installation_id=installation_id, identity=identity)


# ---------------------------------------------------------------------------
# 网页端那两条（浏览器会话 Cookie 才能用）
# ---------------------------------------------------------------------------
def device_code_status(user_code: str, *, cookie: str) -> dict:
    """`GET /api/auth/device?user_code=` —— 网页 /activate 的「校验授权码」。

    返回 `{"user_code": "...", "status": "pending"}`；码不存在/过期时上游回 4xx。
    """
    url = endpoints.auth_origin() + endpoints.DEVICE_STATUS_PATH
    headers = {"accept": "application/json", "cookie": str(cookie or "")}
    headers.update(_browser_headers())
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
            response = http.get(url, params={"user_code": str(user_code or "")},
                                headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("查询设备码失败：%s" % exc, kind="upstream") from None
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "查询设备码失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:300])
    return payload


def approve_device(user_code: str, *, cookie: str) -> dict:
    """`POST /api/auth/device/approve` —— 网页上那一颗「Connect this computer」。

    只认浏览器会话 Cookie（`Authorization` 头一律 403）。
    """
    url = endpoints.auth_origin() + endpoints.DEVICE_APPROVE_PATH
    headers = {"accept": "application/json", "content-type": "application/json",
               "cookie": str(cookie or ""),
               "origin": "https://freecode.sh",
               "referer": "https://freecode.sh/"}
    headers.update(_browser_headers())
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
            response = http.post(url, json={"userCode": str(user_code or "")},
                                 headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("确认设备失败：%s" % exc, kind="upstream") from None
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "确认设备失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:300])
    return payload


def deny_device(user_code: str, *, cookie: str) -> dict:
    """`POST /api/auth/device/deny`（回收站：确认错了可以撤销）。"""
    url = endpoints.auth_origin() + endpoints.DEVICE_DENY_PATH
    headers = {"accept": "application/json", "content-type": "application/json",
               "cookie": str(cookie or "")}
    headers.update(_browser_headers())
    with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
        response = http.post(url, json={"userCode": str(user_code or "")},
                             headers=headers)
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        raise UpstreamError(message or "撤销确认失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code)
    return payload


def _browser_headers() -> dict:
    """网页端身份：上游对 `/api/auth/*` 的浏览器请求会看 UA/Origin。"""
    return {
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/140.0.0.0 Safari/537.36"),
        "x-freecode-client": endpoints.CLIENT_ID,
    }


# ---------------------------------------------------------------------------
# 令牌刷新
# ---------------------------------------------------------------------------
def refresh(refresh_token: str, dpop_jwk: dict, *, installation_id: str = "",
            identity: str = "") -> dict:
    """用 refresh_token 换新 access（同时会轮换 refresh_token）。"""
    if not refresh_token:
        raise UpstreamError("账号缺少 refresh_token，请重新导入或授权登录",
                            status=401, kind="auth", code="missing_refresh_token")
    return _token_request({
        "grant_type": endpoints.REFRESH_GRANT,
        "refresh_token": str(refresh_token),
        "client_id": endpoints.CLIENT_ID,
    }, dpop_jwk=dpop_jwk, installation_id=installation_id, identity=identity)


def _token_request(form: dict, *, dpop_jwk: dict | None = None,
                   installation_id: str = "", identity: str = "") -> dict:
    url = endpoints.auth_origin() + endpoints.TOKEN_PATH
    headers = protocol.client_headers(installation_id, identity=identity)
    headers["content-type"] = "application/x-www-form-urlencoded"
    headers["accept"] = "application/json"
    if dpop_jwk:
        headers["dpop"] = protocol.dpop_proof(dpop_jwk, "POST", url)
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT, follow_redirects=False) as http:
            response = http.post(url, content=urlencode(form), headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("令牌接口不可达：%s" % exc, kind="upstream") from None
    sync_clock(dict(response.headers))
    payload = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = _classify(response.status_code, payload, response.text)
        if code in ("authorization_pending", "slow_down") or message in (
                "authorization_pending", "slow_down"):
            kind = "pending"
        raise UpstreamError(message or "令牌请求失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:500])
    access = str(payload.get("access_token") or "")
    if not access:
        raise UpstreamError("令牌响应里没有 access_token", status=502,
                            kind="upstream", detail=json.dumps(payload)[:300])
    payload["access_token"] = access
    return payload


# ---------------------------------------------------------------------------
# 推理（Anthropic Messages）
# ---------------------------------------------------------------------------
#: 浏览器通道用的 UA（与网页端一致；桌面端 UA 会让上游走「桌面端鉴定」）
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


def _browser_infer_headers(cookie: str, *, stream: bool = False,
                           conversation_id: str = "", prompt_id: str = "") -> dict:
    """网页端推理头：**会话 Cookie** + 浏览器身份（不带走 DPoP）。

    何时用：上游对「桌面端通道」要求官方客户端（`desktop_client_required`），
    但网页端自己还在用同一套 `/inference/v1/messages`（只是用 Cookie 鉴权）。
    手里有本机客户端/浏览器里的 `*.session_token` 时，走这条更通。
    """
    headers = {
        "cookie": str(cookie or ""),
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
        "user-agent": BROWSER_UA,
        "origin": "https://freecode.sh",
        "referer": "https://freecode.sh/",
        "x-freecode-surface": "web",
        "x-freecode-version": endpoints.CLIENT_VERSION,
        "x-freecode-platform": "win32" if sys.platform == "win32" else sys.platform,
        "x-freecode-architecture": "x64" if sys.maxsize > 2 ** 32 else "ia32",
        "x-freecode-conversation": conversation_id or str(uuid.uuid4()),
        "x-freecode-conversation-created-at": str(int(time.time() * 1000)),
        "x-freecode-prompt-id": prompt_id or str(uuid.uuid4()),
    }
    headers.update(EMBER_CAPABILITY_HEADER)
    return headers


def _infer_headers(access_token: str, dpop_jwk: dict, *, installation_id: str,
                   identity: str, conversation_id: str = "",
                   prompt_id: str = "", stream: bool = False,
                   cookie: str = "") -> dict:
    # 浏览器通道：上游对**网页端**用会话 Cookie 鉴权（无 Cookie 时回
    # `401 {"error":"Sign in to continue."}`，而不是桌面端那句
    # `desktop_client_required`）—— 2026-12-28 用 Safari/Edge 的 TLS 指纹实测到的。
    if cookie:
        return _browser_infer_headers(cookie, stream=stream,
                                      conversation_id=conversation_id,
                                      prompt_id=prompt_id)
    url = endpoints.api_origin() + endpoints.MESSAGES_PATH
    headers = protocol.client_headers(installation_id, identity=identity)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "POST", url, access_token=access_token),
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
        "x-freecode-surface": "desktop",
        # 桌面 relay 会带这两个头；缺了不影响 free，但带上与官方客户端一致。
        "x-freecode-desktop-funded-catalog": "1",
        "x-freecode-conversation": conversation_id or str(uuid.uuid4()),
        "x-freecode-conversation-created-at": str(int(time.time() * 1000)),
        "x-freecode-prompt-id": prompt_id or str(uuid.uuid4()),
    })
    # 不带这个头，muse-ember 会被上游 403 unsupported_model_route。
    headers.update(EMBER_CAPABILITY_HEADER)
    return headers


def messages(body: dict, access_token: str, dpop_jwk: dict, *,
             installation_id: str = "", identity: str = "",
             conversation_id: str = "", prompt_id: str = "",
             cookie: str = "") -> dict:
    """非流式推理。返回上游原始 JSON（Anthropic 消息体）。"""
    url = endpoints.api_origin() + endpoints.MESSAGES_PATH
    headers = _infer_headers(access_token, dpop_jwk, installation_id=installation_id,
                             identity=identity, conversation_id=conversation_id,
                             prompt_id=prompt_id, cookie=cookie)
    payload = dict(body or {})
    payload["stream"] = False
    try:
        with httpx.Client(timeout=httpx.Timeout(INFER_TIMEOUT, connect=CONNECT_TIMEOUT)) as http:
            response = http.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise UpstreamError("推理接口不可达：%s" % exc, kind="upstream") from None
    sync_clock(dict(response.headers))
    data = _json_of(response)
    if response.status_code >= 400:
        kind, code, message = classify_public(response.status_code, data, response.text)
        raise UpstreamError(message or "推理失败：HTTP %d" % response.status_code,
                            status=response.status_code, kind=kind, code=code,
                            detail=response.text[:800])
    if not data:
        raise UpstreamError("推理响应不是 JSON", status=502, kind="upstream",
                            detail=response.text[:300])
    return data


async def messages_async(body: dict, access_token: str, dpop_jwk: dict, *,
                         installation_id: str = "", identity: str = "",
                         conversation_id: str = "", prompt_id: str = "",
                         cookie: str = "") -> dict:
    """异步非流式推理（网关注入线程池前用它，避免阻塞事件循环）。"""
    return await asyncio.to_thread(
        messages, body, access_token, dpop_jwk,
        installation_id=installation_id, identity=identity,
        conversation_id=conversation_id, prompt_id=prompt_id, cookie=cookie)


async def stream_messages(body: dict, access_token: str, dpop_jwk: dict, *,
                          installation_id: str = "", identity: str = "",
                          conversation_id: str = "", prompt_id: str = "",
                          cookie: str = ""):
    """流式推理：逐事件 `yield (event, data)`，与上游 SSE 原样对齐。

    ## 为什么要解析成 (event, data) 而不是转发原始字节

    网关要同时服务 `/v1/messages`（原样透传）与 `/v1/chat/completions`
    （转成 OpenAI chunk）。解析一次、两种组装，好过读两遍流。
    """
    url = endpoints.api_origin() + endpoints.MESSAGES_PATH
    headers = _infer_headers(access_token, dpop_jwk, installation_id=installation_id,
                             identity=identity, conversation_id=conversation_id,
                             prompt_id=prompt_id, stream=True, cookie=cookie)
    payload = dict(body or {})
    payload["stream"] = True
    timeout = httpx.Timeout(INFER_TIMEOUT, connect=CONNECT_TIMEOUT)
    async with httpx.AsyncClient(timeout=timeout) as http:
        async with http.stream("POST", url, json=payload, headers=headers) as response:
            if response.status_code >= 400:
                raw = await response.aread()
                text = raw.decode("utf-8", "replace")
                try:
                    data = json.loads(text)
                except ValueError:
                    data = {}
                kind, code, message = classify_public(response.status_code, data, text)
                raise UpstreamError(message or "推理失败：HTTP %d" % response.status_code,
                                    status=response.status_code, kind=kind, code=code,
                                    detail=text[:800])
            sync_clock(dict(response.headers))
            event = ""
            async for line in response.aiter_lines():
                if not line:
                    continue
                if line.startswith("event:"):
                    event = line[6:].strip()
                    continue
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        yield ("done", {})
                        return
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        continue
                    name = event or str(data.get("type") or "")
                    yield (name, data)
                    event = ""


# ---------------------------------------------------------------------------
# 账号信息（额度 / 槽位）
# ---------------------------------------------------------------------------
def account_slots(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "") -> dict:
    """查询账号槽位/额度。失败不抛 —— 额度是展示数据。"""
    url = endpoints.api_origin() + endpoints.SLOTS_PATH
    headers = protocol.client_headers(installation_id, identity=identity)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url, access_token=access_token),
        "accept": "application/json",
    })
    try:
        with httpx.Client(timeout=AUTH_TIMEOUT) as http:
            response = http.get(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.debug("FreeCode 槽位查询失败：%s", exc)
        return {}
    sync_clock(dict(response.headers))
    if response.status_code >= 400:
        logger.debug("FreeCode 槽位查询 HTTP %d：%s", response.status_code,
                     response.text[:200])
        return {}
    return _json_of(response)

def workspace_get(path: str, access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "", timeout: float = AUTH_TIMEOUT,
                  extra_headers: dict | None = None) -> dict:
    """带 DPoP 的 Workspace GET。失败返回 {}（调用方都要能兜底）。"""
    url = endpoints.api_origin() + path
    headers = protocol.client_headers(installation_id, identity=identity,
                                      extra=extra_headers)
    headers.update({
        "authorization": "DPoP " + str(access_token),
        "dpop": protocol.dpop_proof(dpop_jwk, "GET", url, access_token=access_token),
        "accept": "application/json",
    })
    try:
        with httpx.Client(timeout=timeout) as http:
            response = http.get(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.debug("FreeCode %s 查询失败：%s", path, exc)
        return {}
    sync_clock(dict(response.headers))
    if response.status_code >= 400:
        logger.debug("FreeCode %s HTTP %d：%s", path, response.status_code,
                     response.text[:200])
        return {}
    return _json_of(response)


def account_profile(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                    identity: str = "") -> dict:
    """账号档案。id 是上游账号唯一标识，用来做去重（同一个号登录两次）。"""
    return workspace_get(endpoints.PROFILE_PATH, access_token, dpop_jwk,
                         installation_id=installation_id, identity=identity)


def account_bootstrap(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                      identity: str = "") -> dict:
    """账号 bootstrap：返回 `user`（id/name/email/tier/expiresAt）。

    只取 `user` 段；`firstTask/projects` 与额度无关，不往凭证里塞。
    """
    payload = workspace_get(endpoints.BOOTSTRAP_PATH + "?firstTaskOnly=1",
                            access_token, dpop_jwk,
                            installation_id=installation_id, identity=identity)
    user = payload.get("user") if isinstance(payload, dict) else None
    return user if isinstance(user, dict) else {}


#: 模型目录/推理的能力头。不带它上游只回 free；带上才把 muse-ember 算作可用。
#: 注意：这只是让服务端下发/放行，真能不能推理仍由账号额度决定（gpt-astra / ergo 依旧 403）。
EMBER_CAPABILITY_HEADER = {"x-freecode-ember-fallback-v1": "1"}


def funded_models(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "") -> dict:
    """上游当前可用模型（models: id/label）。"""
    return workspace_get(endpoints.FUNDED_MODELS_PATH, access_token, dpop_jwk,
                         installation_id=installation_id, identity=identity,
                         extra_headers=EMBER_CAPABILITY_HEADER)


def account_usage(access_token: str, dpop_jwk: dict, *, installation_id: str = "",
                  identity: str = "", today: bool = True) -> dict:
    """每日额度：`usage.today.usedRatio` + `resetsAt`。

    这是客户端 Usage 页「100% left」的数据源。槽位（account-slots）是并发数，
    两者别混：额度按 usedRatio 算百分比，槽位单独展示。
    """
    path = endpoints.USAGE_PATH + ("?view=today" if today else "")
    payload = workspace_get(path, access_token, dpop_jwk,
                            installation_id=installation_id, identity=identity)
    usage = payload.get("usage") if isinstance(payload, dict) else None
    return usage if isinstance(usage, dict) else {}
