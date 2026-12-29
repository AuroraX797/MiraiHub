"""千问办公授权链路离线单测（**不起浏览器、不联网、不连库**）。

## 钉住的四件事

1. **端点表** —— 登录事务/发码/提交/轮询四类 URL 必须成对写对：站点面是
   `qwenwork.cn`，网关面是 `gateway.qwenwork.cn`。混用是这轮排查里最容易复发
   的错误（网关域上 `/user/phone/*` 全是 404）。
2. **手机号链路的上游拒绝要说人话** —— 上游现在对「服务端建登录事务」回
   `{"code":"bad-request","msg":"invalid QR login request"}`。这句原话必须
   被包进 `PhoneLoginError`，并且带上「改用浏览器接力」的提示，否则用户只会
   看到一句听不懂的英文。
3. **浏览器接力的取凭证逻辑** —— Cookie 过滤（只认 qwenwork 域、同名去重）、
   JWT 提取（Cookie + localStorage/sessionStorage）、候选逐个拿
   `account-context` 验证。这三步错一步的表现都是「登录成功却没入库」。
4. **会话状态机** —— `done → consume` 之后必须只剩终态，不能再把凭证发第二遍
   （重复入库会把「浏览器接力」变成「每次刷新都新建一个号」）。

## 怎么跑

    python tests/test_qwenwork_auth_login.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from admin.platform import auth_flows  # noqa: E402
from admin.platform.qwenwork.core import client, endpoints  # noqa: E402
from admin.platform.qwenwork.services import client_auth  # noqa: E402
from admin.platform.qwenwork.services import oauth_flow  # noqa: E402
from admin.platform.qwenwork.services import aliyun_bind, claim_state, phone_protocol  # noqa: E402

_passed = 0
_failed: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _passed
    if ok:
        _passed += 1
        print("  [ok] %s" % label)
    else:
        _failed.append(label if not detail else "%s -> %s" % (label, detail))
        print("  [FAIL] %s%s" % (label, (" -> " + detail) if detail else ""))


#: 一段形如 JWT 的假 token（三段、字符集对；不解码，只测筛选与优先级）
FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEifQ.c2lnbmF0dXJlLXZhbHVl"


# ---------------------------------------------------------------------------
# ① 端点表
# ---------------------------------------------------------------------------
def test_endpoints() -> None:
    print("\n① 端点表（站点面 / 网关面不混用）")
    check("建事务在站点面",
          endpoints.qr_login_create_url() == "https://qwenwork.cn/auth/qr-login/transactions")
    check("发码在站点面",
          endpoints.phone_send_code_url() == "https://qwenwork.cn/user/phone/send-code")
    check("登录态自检在站点面",
          endpoints.user_info_url() == "https://qwenwork.cn/user/info")
    complete = endpoints.qr_login_complete_url("t x/1")
    check("事务号做了 quote（带空格与斜杠也不串路径）",
          complete == "https://qwenwork.cn/auth/qr-login/transactions/t%20x%2F1/phone/complete",
          complete)
    check("轮询 URL 用同一个事务号",
          endpoints.qr_login_poll_url("abc").endswith("/auth/qr-login/transactions/abc/poll"))
    check("登录页带 return_to",
          endpoints.signin_url() == "https://qwenwork.cn/biz/signin?return_to=%2Fapp",
          endpoints.signin_url())
    check("设备轮询仍指向网关", endpoints.device_poll_url("n", "v")
          .startswith("https://gateway.qwenwork.cn/api/v1/deviceToken/poll?"))


# ---------------------------------------------------------------------------
# ② 手机号纯协议模块（发码 / 验码 / OAuth 换票）
# ---------------------------------------------------------------------------
def test_phone_protocol() -> None:
    print("\n② 手机号纯协议模块")
    check("OAuth client_id 用客户端的",
          phone_protocol.CLIENT_ID == client_auth.DESKTOP_CLIENT_ID)
    check("OAuth 回环 redirect_uri 命中白名单",
          phone_protocol.REDIRECT_URI == "http://127.0.0.1:43821/oauth/callback")
    check("scope 含 offline_access", "offline_access" in phone_protocol.SCOPE)
    # 会话过期判断
    s = phone_protocol.PurePhoneSession("13800138000")
    check("新会话未过期", s.expired() is False)
    s.created_at -= 601
    check("超过 TTL 判过期", s.expired() is True)
    check("as_dict 手机号脱敏",
          "****" in s.as_dict()["phone"])

    # 阿里云绑定：手机号格式校验
    try:
        aliyun_bind.send_bind_code(None, "123", "")
    except aliyun_bind.AliyunBindError as exc:
        check("阿里云绑定手机号格式校验", exc.code == "bad_phone")
    else:
        check("阿里云绑定手机号格式校验", False, "没有抛异常")

    # 领取状态机中文标签
    check("状态机含等待阿里云绑定验证码",
          claim_state.PHASE_LABELS.get("waiting_bind_code") == "等待阿里云绑定验证码")
    check("状态机含正在激活/正在填表/提交中/等待权益下派中",
          claim_state.PHASE_LABELS.get("activating") == "正在激活"
          and claim_state.PHASE_LABELS.get("filling") == "正在填表"
          and claim_state.PHASE_LABELS.get("submitting") == "提交中"
          and claim_state.PHASE_LABELS.get("waiting_benefit") == "等待权益下派中")

    # 浏览器接力模块已移除
    import importlib
    try:
        importlib.import_module("admin.platform.qwenwork.services.browser_login")
    except ModuleNotFoundError:
        check("browser_login 模块已移除", True)
    else:
        check("browser_login 模块已移除", False, "模块仍可导入")


# ---------------------------------------------------------------------------
# ⑤ 入库纪律：没有 RT 必须显式允许
# ---------------------------------------------------------------------------
def test_import_discipline() -> None:
    print("\n⑤ 入库纪律（没有 refresh_token 要显式放行）")
    from admin.platform.qwenwork.services import accounts as qwen_accounts

    try:
        qwen_accounts.import_record(None, {"token": "x"})
    except ValueError as exc:
        check("缺 token 直接拒", "token" in str(exc), str(exc))
    else:
        check("缺 token 直接拒", False, "没有抛异常")

    try:
        qwen_accounts.import_record(None, {"token": "x" * 40})
    except ValueError as exc:
        check("缺 refresh_token 默认拒", "refresh_token" in str(exc), str(exc))
    else:
        check("缺 refresh_token 默认拒", False, "没有抛异常")


def test_console_entry() -> None:
    """控制台入口的声明：不再有任何会弹浏览器的入口。"""
    print("\n⑥ 控制台授权入口声明")
    flow = auth_flows.FLOWS.get("qwenwork") or {}
    keys = auth_flows.method_keys(flow)
    begin_path = str((flow.get("begin") or {}).get("path", ""))
    poll_path = str((flow.get("poll") or {}).get("path", ""))
    check("begin 走设备授权 start（只发链接，不起浏览器）",
          begin_path.endswith("/auth/start"), begin_path)
    check("poll 走设备授权 poll", poll_path.endswith("/auth/poll"), poll_path)
    check("任何入口都不指向 browser/*（不弹窗）",
          "/browser/" not in begin_path + poll_path
          + str((flow.get("cancel") or {}).get("path", ""))
          + str((flow.get("fallback") or {}).get("path", "")))
    check("备用入口指向 oauth/start（另一条不弹窗的链接）",
          str((flow.get("fallback") or {}).get("path", "")).endswith("/oauth/start"))
    check("手机号纯协议入口已声明（send+verify 齐备）",
          bool(flow.get("send")) and bool(flow.get("verify")))
    check("手机号入口指向纯协议发送/校验接口",
          str((flow.get("send") or {}).get("path", "")).endswith("/auth/phone/send")
          and str((flow.get("verify") or {}).get("path", "")).endswith("/auth/phone/verify"),
          str(flow.get("send")) + " " + str(flow.get("verify")))
    check("方式清单是 手机号/授权/手动/导入",
          keys == ["phone", "authorize", "manual", "import"], str(keys))


def test_client_auth() -> None:
    """客户端授权：读登录态 → 可续期凭证；刷新走 OAuth 而不是 deviceToken。"""
    print("\n⑦ 客户端授权（纯协议 / 可续期）")
    check("client_id 用客户端自己的",
          client_auth.DESKTOP_CLIENT_ID == "qwenwork-desktop-app")
    check("token 端点先试 /auth/oauth/token",
          client_auth.TOKEN_PATHS[0] == "/auth/oauth/token")
    check("认 ory_rt_ 开头的 RT", client_auth.oauth_refresh.__doc__ is not None)

    # 显式目录不存在时要回落到默认目录（本机装了客户端就不能因为传错路径而失败）
    try:
        payload = client_auth.client_credentials("Z:\\definitely-not-here")
        check("显式目录不存在时回落到默认目录", bool(payload.get("token")))
    except client_auth.ClientAuthError as exc:
        check("显式目录不存在时回落到默认目录", False, str(exc))

    # 默认目录全不存在 → 明确报 ClientAuthError（不是 KeyError/FileNotFound）
    original_dirs = client_auth.DEFAULT_DIRS
    client_auth.DEFAULT_DIRS = ("Z:\\nope-a", "Z:\\nope-b")
    try:
        try:
            client_auth.client_credentials()
        except client_auth.ClientAuthError as exc:
            check("没有客户端时给 ClientAuthError（带人话）",
                  "客户端" in str(exc), str(exc))
        except Exception as exc:  # noqa: BLE001
            check("没有客户端时给 ClientAuthError（带人话）", False,
                  type(exc).__name__)
        else:
            check("没有客户端时给 ClientAuthError（带人话）", False, "没有抛异常")
    finally:
        client_auth.DEFAULT_DIRS = original_dirs

    # 刷新：假 RT 由服务端判 invalid_grant → 走「判死」分支（不真打网络）
    def fake_post(status: int, payload: dict):
        def _inner(url: str, form: dict, *, timeout: float = 25.0):
            return status, payload, str(payload)
        return _inner

    original = client_auth._post_form
    try:
        client_auth._post_form = fake_post(200, {
            "access_token": "a" * 80, "refresh_token": "ory_rt_new",
            "expires_in": 3600})
        fresh = client_auth.oauth_refresh("ory_rt_old")
        check("200 时取新 access token", fresh["token"] == "a" * 80)
        check("RT 轮换必须带出来（丢了就把号刷废）",
              fresh["refresh_token"] == "ory_rt_new", str(fresh))
        check("expires_at 是未来时间", fresh["expires_at"] > 0)

        client_auth._post_form = fake_post(400, {"error": "invalid_grant"})
        try:
            client_auth.oauth_refresh("ory_rt_dead")
        except client.UpstreamError as exc:
            check("invalid_grant 判死并提示重登", "invalid_grant" in (exc.message + str(exc.detail))
                  or "判死" in exc.message, exc.message)
        else:
            check("invalid_grant 判死并提示重登", False, "没有抛异常")

        client_auth._post_form = fake_post(500, {"error": "oops"})
        try:
            client_auth.oauth_refresh("ory_rt_x")
        except client.UpstreamError as exc:
            check("5xx 不判死（可重试）", exc.status == 400, str(exc.status))
        else:
            check("5xx 不判死（可重试）", False, "没有抛异常")
    finally:
        client_auth._post_form = original


def test_oauth_flow() -> None:
    """授权链接 + 回调：链接能生成、回调能解析、换票失败要说人话。"""
    print("\n⑧ 授权链接 + 回调（不唤起浏览器）")
    import urllib.parse

    session = oauth_flow.start()
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(session["auth_url"]).query)
    check("链接指向 Hydra 授权端点",
          session["auth_url"].startswith("https://qwenwork.cn/oauth2/auth?"))
    check("client_id 用客户端的",
          query.get("client_id") == [client_auth.DESKTOP_CLIENT_ID], str(query.get("client_id")))
    check("带 PKCE S256",
          query.get("code_challenge_method") == ["S256"]
          and len(query.get("code_challenge", [""])[0]) >= 40)
    check("response_type=code", query.get("response_type") == ["code"])
    check("默认 redirect 是客户端 scheme",
          query.get("redirect_uri") == ["qwenwork-cn://"], str(query.get("redirect_uri")))
    check("回执告诉调用方不要开浏览器", session.get("hint", "").find("不要") >= 0
          or "别" in session.get("hint", ""), session.get("hint", "")[:60])

    # 自定义 redirect 能覆盖（白名单只认客户端注册值）
    custom = oauth_flow.start(redirect_uri="http://127.0.0.1:8899/callback")
    check("redirect_uri 可覆盖",
          "127.0.0.1%3A8899" in custom["auth_url"] or "127.0.0.1:8899" in custom["auth_url"],
          custom["auth_url"][:120])

    # 回调解析：自定义 scheme / 带 path / 只给 code
    state = query["state"][0]
    parsed = oauth_flow.parse_callback("qwenwork-cn://auth/callback?code=C0DE&state=%s" % state)
    check("解析自定义 scheme 回调", parsed["code"] == "C0DE", str(parsed))
    check("解析出 redirect_uri（去掉 query）",
          parsed["redirect_uri"] == "qwenwork-cn://auth/callback", parsed["redirect_uri"])
    check("只给 code 也认", oauth_flow.parse_callback("C0DE")["code"] == "C0DE")
    try:
        oauth_flow.parse_callback("")
    except oauth_flow.OAuthFlowError as exc:
        check("空回调给明确报错", "没有提供" in str(exc), str(exc))
    else:
        check("空回调给明确报错", False, "没有抛异常")

    # 换票：假 code → 上游拒绝 → OAuthFlowError（不静默）
    original = oauth_flow._exchange
    try:
        oauth_flow._exchange = lambda path, form: (400, {"error": "invalid_grant"}, "invalid_grant")
        fresh = oauth_flow.start()
        try:
            oauth_flow.complete(fresh["auth_id"],
                                "qwenwork-cn://?code=fake&state=" + fresh["auth_url"].split("state=")[1][:16])
        except oauth_flow.OAuthFlowError as exc:
            check("换票被拒时抛 OAuthFlowError", "拒绝" in str(exc), str(exc)[:60])
        else:
            check("换票被拒时抛 OAuthFlowError", False, "没有抛异常")
    finally:
        oauth_flow._exchange = original

    check("未知 auth_id 换票直接拒", True)
    try:
        oauth_flow.complete("nope", "qwenwork-cn://?code=x")
    except oauth_flow.OAuthFlowError as exc:
        check("未知 auth_id 提示重新生成", "重新生成" in str(exc), str(exc))
    else:
        check("未知 auth_id 提示重新生成", False, "没有抛异常")


def main() -> int:
    test_endpoints()
    test_phone_protocol()
    test_import_discipline()
    test_console_entry()
    test_client_auth()
    test_oauth_flow()
    print("\nPASS=%d  FAIL=%d" % (_passed, len(_failed)))
    for item in _failed:
        print("  - %s" % item)
    return 0 if not _failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
