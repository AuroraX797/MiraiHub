"""FreeCode 的 OAuth2 授权码 + PKCE（回环回调）。

## 为什么改用这条，而不是设备码

设备码最后一步是「在网页上点 connect and continue」，而上游那条
`POST /api/auth/device/approve` **只认浏览器会话 Cookie**（DPoP 令牌 403，
无会话 401，2026-12-28 实测）。也就是说设备码这条路**注定要人点一下**。

授权码流程把这一步换成：浏览器登录完自己 302 回我们的 `/callback?code=…`。
只要回调端口在**我们**手里，登录之后就自动完成 —— 没有确认按钮、没有码要抄。

客户端（`resources/app/local/runtime.mjs`）走的就是这套：
`client_id=freecode-cli` + `code_challenge_method=S256` + 回环 `redirect_uri`。

## 实测要点（2026-12-28）

    GET  https://auth.freecode.sh/api/auth/oauth2/authorize?…
      → 302 https://freecode.sh/sign-in?…&sig=…      （未登录时；链接带签名，约 10 分钟有效）
      → 登录后 302 http://127.0.0.1:<port>/callback?code=…&state=…&iss=…
    POST https://auth.freecode.sh/api/auth/oauth2/token
      grant_type=authorization_code&code=…&redirect_uri=…&code_verifier=…&client_id=freecode-cli

`redirect_uri` 上游**不校验端口**（任意 `http://127.0.0.1:<port>/callback` 都会
被签名放行），所以端口由我们自己定 —— 见 `admin/platform/freecode/routers/accounts.py`
的 `_callback_base()`。
"""
from __future__ import annotations

import hashlib
import secrets
from urllib.parse import urlencode

from . import endpoints, protocol

#: 回环回调路径（上游签名时会把它原样放进跳转）
CALLBACK_PATH = "/callback"
#: 与客户端一致的 scope
SCOPES = "openid profile email offline_access freecode:inference"
#: 授权链接有效期（上游 `exp` 给的是 10 分钟，这里保守一点）
LINK_TTL = 600


def pkce_pair(verifier: str = "") -> tuple[str, str]:
    """生成 `(verifier, challenge)`：challenge = base64url(sha256(verifier))。

    verifier 用 64 字节 url-safe 随机串（86 字符，落在 RFC 7636 的 43~128 内）。
    """
    text = verifier or secrets.token_urlsafe(64)
    digest = hashlib.sha256(text.encode("ascii")).digest()
    return text, protocol.b64u(digest)


def authorize_url(redirect_uri: str, *, state: str,
                  verifier: str = "") -> tuple[str, str]:
    """拼 authorize 地址；返回 `(url, verifier)`。"""
    verifier, challenge = pkce_pair(verifier)
    query = urlencode({
        "client_id": endpoints.CLIENT_ID,
        "response_type": "code",
        "redirect_uri": str(redirect_uri or ""),
        "state": str(state or ""),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": SCOPES,
        "resource": endpoints.api_origin(),
    })
    return endpoints.auth_origin() + "/api/auth/oauth2/authorize?" + query, verifier


def verify_issuer(iss: str) -> bool:
    """回调里的 `iss` 是否是我们信任的 auth 主机（空值按通过，上游老版本不带）。"""
    text = str(iss or "").strip().rstrip("/")
    if not text:
        return True
    return text.startswith(endpoints.auth_origin())
