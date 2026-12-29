# -*- coding: utf-8 -*-
"""千问办公手机号纯协议登录 + OAuth refresh_token 换取。

链路（全部 urllib；人机票据由 aliyun_traceless 纯协议无痕验证获取，无浏览器）：
  1. GET  /signin 热身拿 acw_tc
  2. POST /user/phone/send-code  {"phone_number","country_code":"86","purpose":"login","token":<captcha>}
  3. POST /user/phone/verify     {"code","phone_number","country_code":"86"}
  4. 拿会话 Cookie 里的 `token`（aud=user 网页 JWT，用于领会员接口）
  5. 纯 HTTP 走 OAuth2 + PKCE：
       GET  /oauth2/auth?... -> 302 /biz/signin?login_challenge=...
       POST /auth/oauth/accept-login {"login_challenge","user_id"}
       GET  redirect_to -> /consent?consent_challenge=...
       POST /auth/oauth/accept-consent {"consent_challenge","grant_scope":[...]}
       GET  redirect_to -> 303 http://127.0.0.1:43821/oauth/callback?code=...
       POST /auth/oauth/token (form) -> access_token + refresh_token(ory_rt_)
  6. 组装 import_record 可用凭证：token=OAuth access、refresh_token=ory_rt_、web_token=网页 token
"""
from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE = "https://qwenwork.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0")
CLIENT_ID = "qwenwork-desktop-app"
REDIRECT_URI = "http://127.0.0.1:43821/oauth/callback"
SCOPE = "openid offline_access qwen_work"


class PhoneProtocolError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", status: int = 0,
                 payload: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.payload = payload or {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class PurePhoneSession:
    def __init__(self, phone: str, country_code: str = "86") -> None:
        self.phone = str(phone or "").strip()
        self.country_code = str(country_code or "86").lstrip("+")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.auth_id = secrets.token_hex(16)
        self.created_at = int(time.time())
        self.stage = "created"
        self.code_sent_at = 0
        self.retry_after = 0
        self.last_verify: dict = {}

    def expired(self, ttl: int = 600) -> bool:
        return int(time.time()) - self.created_at > ttl

    def _op(self, follow: bool = False):
        if follow:
            return self.opener
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect)

    def request(self, method: str, path_or_url: str, body: dict | None = None,
                *, form: bool = False, follow: bool = False, timeout: float = 25.0):
        url = path_or_url if path_or_url.startswith("http") else BASE + path_or_url
        hdr = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9",
            "user-agent": UA,
            "origin": BASE,
            "referer": BASE + "/signin",
            "bx-v": "2.5.38",
            "x-marketing-csrf": "1",
            "x-client-source": "web",
            "x-mule-language": "zh-CN",
        }
        data = None
        if body is not None:
            if form:
                data = urllib.parse.urlencode(body).encode()
                hdr["content-type"] = "application/x-www-form-urlencoded"
            else:
                data = json.dumps(body, ensure_ascii=False).encode()
                hdr["content-type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdr, method=method)
        try:
            with self._op(follow).open(req, timeout=timeout) as resp:
                sc = int(getattr(resp, "status", 200) or 200)
                txt = resp.read().decode("utf-8", "replace")
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            sc = int(exc.code or 0)
            txt = exc.read().decode("utf-8", "replace")
            hdrs = {k.lower(): v for k, v in exc.headers.items()}
        except Exception as exc:  # noqa: BLE001
            raise PhoneProtocolError("网络失败：%s" % str(exc)[:120], code="network") from exc
        try:
            parsed = json.loads(txt) if txt.strip() else {}
        except ValueError:
            parsed = {"raw": txt[:400]}
        if not isinstance(parsed, dict):
            parsed = {"data": parsed}
        return sc, parsed, hdrs

    def warm_up(self) -> None:
        self.request("GET", "/signin", follow=False)

    def cookies(self) -> dict[str, str]:
        return {c.name: c.value for c in self.jar}

    def token_cookie(self) -> str:
        return str(self.cookies().get("token") or "")

    def send_code(self, captcha_token: str, *, purpose: str = "login",
                  extra: dict | None = None) -> tuple[int, dict]:
        body = {"phone_number": self.phone, "country_code": self.country_code,
                "purpose": purpose, "token": str(captcha_token or "")}
        if extra:
            body.update(extra)
        sc, j, _ = self.request("POST", "/user/phone/send-code", body)
        if sc == 200:
            self.code_sent_at = int(time.time())
            self.retry_after = int(j.get("retry_after_seconds") or j.get("retry_after") or 60)
            self.stage = "code_sent"
        return sc, j

    def verify_code(self, code: str, *, extra: dict | None = None) -> tuple[int, dict]:
        body = {"code": str(code or "").strip(), "phone_number": self.phone,
                "country_code": self.country_code}
        if extra:
            body.update(extra)
        sc, j, _ = self.request("POST", "/user/phone/verify", body)
        self.last_verify = j if isinstance(j, dict) else {}
        if sc == 200:
            self.stage = "verified"
        return sc, j

    def current_user_id(self) -> str:
        sc, j, _ = self.request("GET", "/user/v2/account-context?include=user&allow_partial=true")
        if sc == 200:
            root = j.get("data") if isinstance(j.get("data"), dict) else j
            user = root.get("user") if isinstance(root, dict) else None
            if isinstance(user, dict) and user.get("id"):
                return str(user["id"])
        tok = self.token_cookie()
        if tok:
            try:
                seg = tok.split(".")[1]
                seg += "=" * (-len(seg) % 4)
                claims = json.loads(base64.urlsafe_b64decode(seg))
                return str(claims.get("sub") or claims.get("user_id") or "")
            except Exception:  # noqa: BLE001
                pass
        return ""

    def oauth_exchange(self, user_id: str = "") -> dict[str, Any]:
        """用当前网页会话 Cookie 走 OAuth 授权码 + PKCE，换可续期 refresh_token。"""
        if not self.token_cookie():
            # 有些登录响应只设置业务 Cookie，先访问 /user/info 确认
            self.request("GET", "/user/info")
        if not user_id:
            user_id = self.current_user_id()
        if not user_id:
            raise PhoneProtocolError("无法获取用户 ID，不能完成 OAuth 授权", code="no_user")

        verifier = secrets.token_urlsafe(48)
        challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        state = "p" + secrets.token_hex(8)
        params = {
            "client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI,
            "scope": SCOPE, "code_challenge": challenge, "code_challenge_method": "S256",
            "state": state,
        }
        sc, j, h = self.request("GET", "/oauth2/auth?" + urllib.parse.urlencode(params))
        loc = h.get("location", "")
        if sc not in (301, 302, 303) or not loc:
            raise PhoneProtocolError("OAuth 授权入口未返回跳转：HTTP %s" % sc,
                                     code="oauth_start", status=sc, payload=j)
        lc = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query).get("login_challenge", [""])[0]
        if not lc:
            # 已经带 code
            code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query).get("code", [""])[0]
            if not code:
                raise PhoneProtocolError("没有拿到 login_challenge", code="oauth_challenge")
        else:
            sc2, j2, h2 = self.request("POST", "/auth/oauth/accept-login",
                                       {"login_challenge": lc, "user_id": user_id})
            if sc2 != 200:
                raise PhoneProtocolError("OAuth accept-login 失败：%s" % (j2.get("msg") or sc2),
                                         code="oauth_accept_login", status=sc2, payload=j2)
            redir = str((j2.get("data") or {}).get("redirect_to") or "")
            if not redir:
                raise PhoneProtocolError("accept-login 未返回 redirect_to", code="oauth_no_redirect",
                                         payload=j2)
            sc3, j3, h3 = self.request("GET", redir)
            loc3 = h3.get("location", "")
            code = urllib.parse.parse_qs(urllib.parse.urlparse(loc3).query).get("code", [""])[0]
            if not code:
                cc = urllib.parse.parse_qs(urllib.parse.urlparse(loc3).query).get("consent_challenge", [""])[0]
                if not cc:
                    raise PhoneProtocolError("OAuth 同意阶段未返回 consent_challenge：HTTP %s" % sc3,
                                             code="oauth_consent", status=sc3, payload=j3)
                sc4, j4, h4 = self.request("POST", "/auth/oauth/accept-consent", {
                    "consent_challenge": cc, "grant_scope": SCOPE.split(),
                })
                if sc4 != 200:
                    raise PhoneProtocolError("OAuth accept-consent 失败：%s" % (j4.get("msg") or sc4),
                                             code="oauth_accept_consent", status=sc4, payload=j4)
                redir2 = str((j4.get("data") or {}).get("redirect_to") or "")
                if not redir2:
                    raise PhoneProtocolError("accept-consent 未返回 redirect_to", code="oauth_no_redirect",
                                             payload=j4)
                sc5, j5, h5 = self.request("GET", redir2)
                loc5 = h5.get("location", "")
                code = urllib.parse.parse_qs(urllib.parse.urlparse(loc5).query).get("code", [""])[0]

        if not code:
            raise PhoneProtocolError("OAuth 授权码未拿到", code="oauth_code")
        sc6, j6, _ = self.request("POST", "/auth/oauth/token", {
            "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID, "code_verifier": verifier,
        }, form=True)
        if sc6 != 200 or not j6.get("access_token"):
            raise PhoneProtocolError("OAuth 换票失败：%s" % (j6.get("error_description") or j6.get("msg") or sc6),
                                     code="oauth_token", status=sc6, payload=j6)
        return {
            "access_token": str(j6["access_token"]),
            "refresh_token": str(j6.get("refresh_token") or ""),
            "id_token": str(j6.get("id_token") or ""),
            "expires_in": int(j6.get("expires_in") or 3600),
            "scope": str(j6.get("scope") or SCOPE),
            "token_type": str(j6.get("token_type") or "Bearer"),
        }

    def as_dict(self) -> dict:
        return {
            "auth_id": self.auth_id,
            "phone": self.phone[:3] + "****" + self.phone[-4:] if len(self.phone) >= 8 else "",
            "country_code": self.country_code,
            "stage": self.stage,
            "retry_after": self.retry_after,
            "expires_in": max(0, 600 - (int(time.time()) - self.created_at)),
        }


def phone_verify_and_oauth(sess: PurePhoneSession, code: str, *, extra: dict | None = None) -> dict:
    """验证码校验 → 网页会话 token + OAuth 可续期凭证。"""
    sc, j = sess.verify_code(code, extra=extra)
    if sc != 200:
        msg = j.get("msg") or j.get("message") or ("HTTP %s" % sc)
        raise PhoneProtocolError("短信验证码校验失败：%s" % msg, code=str(j.get("code") or ""),
                                 status=sc, payload=j)
    web_token = sess.token_cookie()
    if not web_token:
        # 有的注册分支不直接种 Cookie，而是返回 redirect_to（内含 identity_receipt）
        data = j.get("data") if isinstance(j.get("data"), dict) else j
        redirect_to = str(data.get("redirect_to") or "")
        if redirect_to:
            if redirect_to.startswith("/"):
                redirect_to = BASE + redirect_to
            try:
                sess.request("GET", redirect_to, follow=True)
            except Exception:  # noqa: BLE001
                pass
            web_token = sess.token_cookie()
    if not web_token:
        # 注册分支返回 identity_receipt：走网页登录态续接（纯 HTTP GET /oauth/signin）
        data = j.get("data") if isinstance(j.get("data"), dict) else j
        receipt = str(data.get("identity_receipt") or j.get("identity_receipt") or "")
        if receipt:
            q = urllib.parse.urlencode({
                "auth_source": "phone", "agreement_accepted": "true",
                "return_to": "/app", "resume_onboarding": "true",
                "identity_receipt": receipt,
            })
            try:
                sess.request("GET", "/oauth/signin?" + q, follow=True)
            except Exception:  # noqa: BLE001
                pass
            web_token = sess.token_cookie()
    if not web_token:
        raise PhoneProtocolError("验证码已通过但未拿到网页会话 token", code="no_web_token",
                                 status=sc, payload=j)
    uid = sess.current_user_id()
    tok = sess.oauth_exchange(uid)
    return {
        "token": tok["access_token"],
        "refresh_token": tok["refresh_token"],
        "expires_at": int(time.time()) + int(tok.get("expires_in") or 3600),
        "uid": uid,
        "web_token": web_token,
        "source": "phone",
        "phone": sess.phone,
    }
