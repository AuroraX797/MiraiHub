"""用**我们自己**的浏览器会话把「connect and continue」点掉（**可选加速**）。

> 默认不启用：正常路径是服务端 `open` 打开**用户自己的**浏览器，用户点一下就
> 完事（发码 / 轮询 / 入库本来全是协议）。只有显式传
> `auto_confirm: true` 时才会走这里 —— 第一次会弹一个窗口登录一次，
> 之后无窗口无点击。不想多一个窗口就永远别打开它。

## 为什么需要这一层

上游确认设备的那一步（`POST /api/auth/device/approve`）**只认浏览器会话
Cookie**：DPoP 访问令牌回 403 `unauthorized`，没有 Cookie 回 401
（2026-12-28 实测）。

而「用户自己浏览器里那枚 Cookie」经常读不到 —— Chromium 常驻时 Cookies 库是
独占打开的（Edge 后台一开着，连共享读都不给）。于是：

    能读到 → 直接 HTTP 确认（`core/browser.py`，最快）
    读不到 → 用这里：**我们自己养一个 profile**

## 做法

用 CDP 起一个独立 `--user-data-dir` 的 Edge/Chrome：

    首次   窗口可见，落在 `/sign-in?returnTo=/activate?user_code=…`，
           用户在那个窗口登录一次（就这一次）。登录后页面自己回到确认页，
           我们点「connect and continue」，窗口关闭。
    之后   profile 里已有会话 → **headless** 起，打开确认页、点一下、读 Cookie，
           全程无窗口无点击。

## 几个必须做对的细节

1. **只在 `/activate` 上点**：登录页上有「Continue with GitHub」，按
   `/continue/` 匹配会误点成登录方式选择 —— 那一刻页面还没登录完，点了就废。
2. **排除 deny**：确认页第二颗按钮是「no, deny this request」。
3. **不带 browserContextId**：`Target.createTarget` 用默认 context 才能把
   Cookie 落进 profile；`browser_cdp.LocalBrowser` 用的是隔离 context
   （一次性登录场景合适，持久会话不行）。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path

from admin.platform.browser_cdp import (
    BrowserError,
    CDPConnection,
    CDPError,
    _cdp_ready,
    _http_json,
    find_browser,
    free_port,
)
from admin.platform.cdp_ws import WebSocketError

from . import browser, paths

logger = logging.getLogger("admin.platform.freecode.confirm")

#: 持久 profile（`%APPDATA%\\freecode\\mirai-session`）
PROFILE_NAME = "mirai-session"
#: 等浏览器 CDP 就绪（冷启动 Edge 在机械盘上要 4~6 秒）
START_TIMEOUT = 30.0
#: 默认最长等用户登录多久（设备码本身 15 分钟有效）。
#: 180 秒是个折中：够输入账号密码 + 第三方 OAuth，又不会让一个没人管的
#: 窗口在桌面上挂太久（到点自己关）。
LOGIN_TIMEOUT = 180.0
#: 点完确认后等页面跳转/Cookie 生效
SETTLE_TIMEOUT = 12.0

#: 只在这条路径上点按钮
CONFIRM_PATH = "/activate"

#: 页面上「确认」那颗按钮：以 connect / authorize / allow 开头，且不含 deny
_CLICK_JS = r"""
(() => {
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const label = (el) => norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
  const confirmable = (el) => {
    const t = label(el);
    if (!t || t.length > 60) return false;
    if (/deny|decline|cancel|sign ?out|log ?out/i.test(t)) return false;
    return /^(connect|authorize|allow|approve)\b/i.test(t);
  };
  if (location.pathname !== '/activate') {
    return {ok: false, phase: 'elsewhere', href: location.href,
            text: norm(document.body.innerText).slice(0, 160)};
  }
  const all = [...document.querySelectorAll('button, [role="button"], input[type="submit"], form button')];
  const hit = all.find(confirmable);
  if (!hit) {
    return {ok: false, phase: 'no-button', href: location.href,
            text: norm(document.body.innerText).slice(0, 160)};
  }
  hit.click();
  return {ok: true, phase: 'clicked', label: label(hit), href: location.href};
})()
"""

#: 页面自检（不点）：用来判断现在是「登录页 / 确认页 / 别的」
_PROBE_JS = r"""
(() => {
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  return {href: location.href, path: location.pathname,
          title: document.title,
          text: norm(document.body.innerText).slice(0, 200),
          buttons: [...document.querySelectorAll('button, [role="button"]')]
                     .map((el) => norm(el.innerText)).filter(Boolean).slice(0, 8)};
})()
"""


class ConfirmError(RuntimeError):
    """起浏览器 / 点按钮失败。"""


def profile_dir() -> Path:
    return paths.browser_profile_dir()


def profile_session() -> dict:
    """从**我们自己的** profile 里读会话 Cookie（浏览器没开着，随时可读）。

    返回 `{"cookie": "...", "source": "mirai-session"}` 或 `{"cookie": "", "reason": ...}`。
    """
    root = profile_dir()
    if not root.exists():
        return {"cookie": "", "reason": "还没绑定浏览器会话"}
    return browser.session_cookie_in(root, source="mirai-session")


def clear_profile() -> bool:
    """解绑：删掉整个 profile（下次授权会重新要求登录一次）。"""
    root = profile_dir()
    if not root.exists():
        return False
    shutil.rmtree(root, ignore_errors=True)
    return True


# ---------------------------------------------------------------------------
# 浏览器生命周期
# ---------------------------------------------------------------------------
def _spawn(headless: bool) -> tuple[subprocess.Popen, int, str]:
    binary = find_browser()
    if not binary:
        raise ConfirmError("本机没有 Chromium 系浏览器（Edge / Chrome）")
    root = profile_dir()
    root.mkdir(parents=True, exist_ok=True)
    port = free_port()
    args = [
        binary,
        "--remote-debugging-port=%d" % port,
        "--user-data-dir=%s" % root,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        # Edge 首启的「推荐设置 / 登录以同步」会挡在登录页前面
        "--disable-features=msEdgeFirstRunExperience,msEdgeIdentity",
        "--window-size=1280,900",
    ]
    if headless:
        args.append("--headless=new")
    args.append("about:blank")
    if platform.system() == "Linux":
        args[1:1] = ["--no-sandbox", "--disable-dev-shm-usage"]
    proc = subprocess.Popen(  # noqa: S603 - 参数全是本机固定路径
        args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if platform.system() == "Windows" else 0)
    deadline = time.time() + START_TIMEOUT
    while time.time() < deadline:
        if _cdp_ready(port):
            return proc, port, binary
        if proc.poll() is not None:
            raise ConfirmError("浏览器启动后立刻退出（%s）" % os.path.basename(binary))
        time.sleep(0.3)
    raise ConfirmError("浏览器的 CDP 端点没在 %.0f 秒内就绪" % START_TIMEOUT)


def _browser_ws(port: int) -> str:
    info = _http_json(port, "/json/version")
    url = str(info.get("webSocketDebuggerUrl") or "")
    if not url:
        raise ConfirmError("CDP 端点没有 webSocketDebuggerUrl")
    return url


def _kill(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:  # noqa: BLE001 - 退不掉就让它自生自灭
        logger.debug("浏览器没能正常退出", exc_info=True)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def confirm(activate_url: str, *, login_timeout: float = LOGIN_TIMEOUT,
            on_phase=None) -> dict:
    """打开授权页 → 必要时等用户登录 → 点确认 → 返回会话 Cookie。

    返回 `{"ok": bool, "cookie": str, "reason": str, "phase": str, "login": bool}`：
        ok       点成功（接下来用 cookie 走一次 HTTP approve 即可）
        login    True 表示这次**是新登录**（窗口是可见的）
    """
    if not str(activate_url or "").strip():
        return {"ok": False, "reason": "缺少授权链接", "phase": "no-url", "cookie": ""}
    has_session = bool(profile_session().get("cookie"))
    headless = has_session
    proc = None
    browser_conn = None
    page_conn = None
    phase = "starting"
    try:
        proc, port, binary = _spawn(headless=headless)
        browser_conn = CDPConnection(_browser_ws(port))
        target = browser_conn.send("Target.createTarget", {"url": activate_url},
                                   timeout=30.0)
        target_id = str(target.get("targetId") or "")
        if not target_id:
            raise ConfirmError("打开授权页失败：%s" % (target or "无 targetId"))
        page_conn = CDPConnection(
            "ws://127.0.0.1:%d/devtools/page/%s" % (port, target_id))
        phase = "opened"
        _notify(on_phase, phase)
        logger.info("FreeCode 确认页已打开（%s，登录态=%s）",
                    os.path.basename(binary), "有" if has_session else "无")

        deadline = time.time() + login_timeout
        clicked = False
        while time.time() < deadline:
            state = _evaluate(page_conn, _PROBE_JS) or {}
            path = str(state.get("path") or "")
            if path.startswith(CONFIRM_PATH):
                result = _evaluate(page_conn, _CLICK_JS) or {}
                if result.get("ok"):
                    logger.info("FreeCode 已自动点击确认：%r", result.get("label"))
                    phase = "clicked"
                    _notify(on_phase, phase)
                    clicked = True
                    break
                if str(result.get("phase") or "") == "no-button":
                    # 页面还在渲染（或按钮文案变了）：等下一拍
                    phase = "rendering"
                    _notify(on_phase, phase)
            elif "/sign-in" in path:
                phase = "login" if not has_session else "relogin"
                _notify(on_phase, phase)
            else:
                phase = "waiting"
                _notify(on_phase, phase)
            time.sleep(1.2)

        if not clicked:
            reason = ("确认页没等到可点的按钮（页面结构可能变了）" if has_session
                      else "登录还没完成，或确认页没出现")
            return {"ok": False, "cookie": "", "phase": phase, "login": not has_session,
                    "reason": reason}

        # 点完之后等页面把请求发出去（大约 1~2 秒），再从 CDP 里取会话 Cookie。
        # ⚠ 不能去读 profile 里的 Cookies 库：浏览器正开着，那个库是独占的。
        time.sleep(1.5)
        cookie = ""
        settle = time.time() + SETTLE_TIMEOUT
        while time.time() < settle:
            cookie = _session_cookie(page_conn)
            if cookie:
                break
            time.sleep(0.8)
        state = _evaluate(page_conn, _PROBE_JS) or {}
        if not cookie:
            return {"ok": bool(clicked), "cookie": "", "phase": "clicked",
                    "login": not has_session,
                    "reason": "点了确认但没读到会话 Cookie（用页面通道完成）"}
        return {"ok": True, "cookie": cookie, "phase": "clicked",
                "login": not has_session, "reason": "",
                "href": str(state.get("href") or "")}
    except (ConfirmError, CDPError, WebSocketError, OSError) as exc:
        logger.warning("FreeCode 自动确认失败：%s", exc)
        return {"ok": False, "cookie": "", "phase": phase, "login": not has_session,
                "reason": str(exc) or exc.__class__.__name__}
    finally:
        for conn in (page_conn, browser_conn):
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass
        _kill(proc)


#: 登录页（登录完上游会自己跳回站点；我们只要那枚 Cookie）
SIGN_IN_URL = "https://freecode.sh/sign-in?returnTo=%2F"


def login_session(timeout: float = 240.0, on_phase=None) -> dict:
    """打开登录页，等 freecode.sh 会话 Cookie 落进**我们自己的** profile。

    为什么要这一步：用户自己浏览器里那枚 Cookie 是 Chromium 的 **v20
    app-bound** 加密（只能由浏览器自己解，而且浏览器常驻时库还独占）。
    我们自己的 profile 用 v10，随时可读 —— 在里面登录一次就够了。
    """
    proc = None
    browser_conn = None
    page_conn = None
    try:
        proc, port, binary = _spawn(headless=False)
        browser_conn = CDPConnection(_browser_ws(port))
        target = browser_conn.send("Target.createTarget", {"url": SIGN_IN_URL},
                                   timeout=30.0)
        target_id = str(target.get("targetId") or "")
        if not target_id:
            raise ConfirmError("打开登录页失败：%s" % (target or "无 targetId"))
        page_conn = CDPConnection(
            "ws://127.0.0.1:%d/devtools/page/%s" % (port, target_id))
        _notify(on_phase, "opened")
        logger.info("FreeCode 登录窗口已打开（%s）", os.path.basename(binary))
        deadline = time.time() + max(30.0, float(timeout))
        last_log = 0.0
        while time.time() < deadline:
            # 站点作用域优先：登录页只种 auth.* 的会话，真正能给 api 用的是
            # freecode.sh / .freecode.sh 那几枚，要等应用页加载完才出现。
            # **只认** `__Secure-freecode.session_token`：网页聊天（/prompt +
            # WebSocket）只认它。之前用「任意站点 Cookie」当完成条件，结果一打开
            # 就带着 `freecode_signup_signals` 提前收工（2026-12-28 实测）。
            header = session_cookie_header(page_conn)
            if header:
                logger.info("FreeCode 已拿到站点 Cookie（%d 字节）", len(header))
                _notify(on_phase, "done")
                local = {}
                try:
                    raw = page_conn.send("Runtime.evaluate", {
                        "expression": "JSON.stringify(Object.fromEntries("
                                      "Object.entries(localStorage)))",
                        "returnByValue": True}, timeout=15.0)
                    local = json.loads(((raw.get("result") or {}).get("value") or "{}"))
                except Exception:  # noqa: BLE001 - localStorage 只是补充线索
                    local = {}
                return {"ok": True, "cookie": header, "source": "mirai-session",
                        "cookies": site_cookies(page_conn), "local": local}
            if proc.poll() is not None:
                return {"ok": False, "reason": "窗口被关掉了"}
            if time.time() - last_log > 15:
                last_log = time.time()
                logger.info("FreeCode 还在等站点 Cookie（当前 %d 枚 freecode 域 Cookie）",
                            len(site_cookies(page_conn)))
            time.sleep(1.5)
        return {"ok": False, "reason": "等了 %d 秒还没拿到站点 Cookie" % int(timeout)}
    except (ConfirmError, CDPError, WebSocketError, OSError) as exc:
        logger.warning("FreeCode 登录会话失败：%s", exc)
        return {"ok": False, "reason": str(exc) or exc.__class__.__name__}
    finally:
        for conn in (page_conn, browser_conn):
            try:
                if conn is not None:
                    conn.close()
            except Exception:  # noqa: BLE001
                pass
        _kill(proc)


def _evaluate(conn: CDPConnection, expression: str) -> dict:
    """在标签页上跑一段 JS，返回它的 JSON 结果（字符串也认）。"""
    result = conn.send("Runtime.evaluate", {
        "expression": expression, "returnByValue": True, "awaitPromise": True,
    }, timeout=20.0)
    if result.get("exceptionDetails"):
        detail = result["exceptionDetails"]
        raise CDPError("页面 JS 出错：%s" % ((detail.get("exception") or {})
                                          .get("description") or detail.get("text")))
    value = (result.get("result") or {}).get("value")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return value if isinstance(value, dict) else {}


def _session_cookie(conn: CDPConnection) -> str:
    """从浏览器里直接取 freecode.sh 的会话 Cookie（浏览器开着也能读）。"""
    try:
        result = conn.send("Network.getAllCookies", timeout=15.0)
    except (CDPError, WebSocketError):
        return ""
    for row in result.get("cookies") or []:
        if not isinstance(row, dict):
            continue
        host = str(row.get("domain") or row.get("host_key") or "").lower()
        name = str(row.get("name") or "")
        value = str(row.get("value") or "")
        if "freecode.sh" in host and browser.SESSION_HINT in name.lower() and value:
            return "%s=%s" % (name, value)
    return ""


def site_cookies(conn: CDPConnection) -> list[dict]:
    """列出所有 freecode.sh 的 Cookie（带 domain / 过期时间）。

    ⚠ 为什么要**全部**：登录页把会话种在 `auth.freecode.sh` 上，而推理接口在
    `api.freecode.sh` —— host-only Cookie 不会跨子域。真正能发给 API 的，是
    站点（`freecode.sh` / `.freecode.sh` / `api.freecode.sh`）作用域的那几枚，
    它们要等应用页加载完之后才出现。
    """
    try:
        result = conn.send("Network.getAllCookies", timeout=15.0)
    except (CDPError, WebSocketError):
        return []
    out = []
    for row in result.get("cookies") or []:
        if not isinstance(row, dict):
            continue
        host = str(row.get("domain") or "").lower()
        if "freecode.sh" not in host:
            continue
        out.append({"domain": host, "name": str(row.get("name") or ""),
                    "value": str(row.get("value") or ""),
                    "expires": row.get("expires") or 0,
                    "host_only": not host.startswith(".")})
    return out


def session_cookie_header(conn: CDPConnection) -> str:
    """取 `*session_token` 那一枚（任意 freecode 域），没有返回空串。

    网页聊天（`/prompt` + WebSocket）只认它；其余 Cookie 是分析/状态用的，
    带上反而没用（2026-12-28 对照参考实现确认）。
    """
    for row in site_cookies(conn):
        name = str(row.get("name") or "")
        if "session_token" in name.lower() and row.get("value"):
            return "%s=%s" % (name, row["value"])
    return ""


def api_cookie_header(conn: CDPConnection) -> str:
    """拼一条能发给 `api.freecode.sh` 的 Cookie 头（站点作用域优先）。"""
    cookies = site_cookies(conn)
    site = [c for c in cookies if not c["domain"].startswith("auth.")]
    picked = site or cookies
    return "; ".join("%s=%s" % (c["name"], c["value"]) for c in picked if c["value"])


def _notify(callback, phase: str) -> None:
    if callback is None:
        return
    try:
        callback(phase)
    except Exception:  # noqa: BLE001 - 状态回调不能影响主流程
        logger.debug("确认阶段回调失败", exc_info=True)
