"""读本机浏览器里 freecode.sh 的登录 Cookie。

## 用途

设备码授权的最后一步是「在网页上点确认」（`POST /api/auth/device/approve`），
它只认**浏览器会话 Cookie**。而用户的浏览器里其实已经有这枚 Cookie
（他登着 freecode.sh）—— 我们直接读出来替他把那一下点掉，
控制台就变成「点一次授权按钮，几秒后账号入池」，中间不用开网页。

## Cookie 长什么样

Chromium 系列（Chrome / Edge / freecode 桌面端）把 Cookie 存在
`<User Data>/<Profile>/Network/Cookies`（SQLite），值用 OSCrypt 加密：
`v10` + 12 字节 nonce + AES-256-GCM 密文，密钥在 `<User Data>/Local State`
里（DPAPI 包裹）。与 `protocol.oscrypt_*` 是同一套东西，只是这里给的是**裸字节**
（库里是 BLOB，不是 base64）。

## 为什么经常读不到

Cookie 库被浏览器**独占打开**时（Edge 常驻后台、freecode 客户端开着），
Windows 上连共享读都不给。那是正常情况：读不到就回落到「打开网页让用户点一下」，
功能不能因为读不到 Cookie 就坏掉。
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from . import paths, protocol

logger = logging.getLogger("admin.platform.freecode.browser")

#: 只看这些域的 Cookie（`.freecode.sh` 前缀匹配会让子域也算进来）
HOST_SUFFIX = "freecode.sh"
#: 会话 Cookie 的名字里都带这段（better-auth 是 `<app>.session_token`）
SESSION_HINT = "session_token"

#: (Local State 所在目录, Cookies 库所在目录) 候选
_PROFILES = (
    # 我们自己的持久 profile 排第一：它用 v10（可读），而 Chrome/Edge 新版的
    # Cookie 是 v20 app-bound（只能由浏览器自己解密，库还常被独占）。
    ("mirai-session", paths.browser_profile_dir),
    ("edge", lambda: paths.local_appdata() / "Microsoft" / "Edge" / "User Data"),
    ("chrome", lambda: paths.local_appdata() / "Google" / "Chrome" / "User Data"),
    # Electron 客户端：profile 根目录本身就是 profile（Cookies 在 `Network/` 下），
    # 而且它常驻时同样独占，所以排在用户浏览器后面。
    ("freecode-desktop", lambda: paths.roaming() / "freecode-desktop"),
)


def _cookie_dbs(root: Path) -> list[Path]:
    """一个 user-data 目录下所有 Cookie 库。

    两种布局都要认：
        Chromium（Edge/Chrome）  `<root>/Default/Network/Cookies`
        Electron 客户端          `<root>/Network/Cookies`
    只按前者找的话，freecode 桌面端永远报「没有 Cookie 库」—— 于是
    提示语把真正的原因（Edge 被独占）挤掉了。
    """
    out: list[Path] = []
    direct = root / "Network" / "Cookies"
    if direct.is_file():
        out.append(direct)
    try:
        for child in root.iterdir():
            candidate = child / "Network" / "Cookies"
            if candidate.is_file():
                out.append(candidate)
    except OSError:
        return out
    return out


def _copy_readable(source: Path) -> Path | None:
    """把 Cookie 库复制到临时文件（被独占时返回 None）。"""
    try:
        fd, name = tempfile.mkstemp(prefix="fc-cookies-", suffix=".db")
        os.close(fd)
        target = Path(name)
        shutil.copy2(source, target)
        return target
    except OSError:
        return None


def _session_rows(db_path: Path) -> list[tuple[str, str, bytes]]:
    """`[(host, name, encrypted_value)]`：只要 freecode.sh 的会话 Cookie。"""
    conn = sqlite3.connect("file:%s?mode=ro" % str(db_path).replace("\\", "/"), uri=True)
    try:
        rows = conn.execute(
            "SELECT host_key, name, encrypted_value FROM cookies "
            "WHERE host_key LIKE ?", ("%" + HOST_SUFFIX,)).fetchall()
    finally:
        conn.close()
    out = []
    for host, name, value in rows:
        if SESSION_HINT in str(name).lower() and value:
            out.append((str(host), str(name), bytes(value)))
    return out


def session_cookie() -> dict:
    """取 freecode.sh 的会话 Cookie。

    返回 `{"cookie": "<name>=<value>", "source": "edge", "host": "..."}`
    或 `{"cookie": "", "reason": "..."}` —— **不抛异常**，调用方按有没有
    `cookie` 决定走协议确认还是开网页。
    """
    reasons: list[str] = []

    def _note(text: str) -> None:
        if text not in reasons:
            reasons.append(text)

    for label, root_of in _PROFILES:
        try:
            root = Path(root_of())
        except OSError:
            continue
        if not root.exists():
            _note("%s: 未安装" % label)
            continue
        found = session_cookie_in(root, source=label)
        if found.get("cookie"):
            return found
        _note(str(found.get("reason") or "%s: 没有可用的会话 Cookie" % label))
    return {"cookie": "", "reason": "；".join(reasons[:3]) or "没有可读的浏览器配置"}


def session_cookie_in(root: Path, *, source: str = "profile") -> dict:
    """从一个 Chromium **user-data 目录**里读 freecode.sh 会话 Cookie。

    与 `session_cookie()` 的区别只是「目录谁给的」：那边遍历用户自己的
    浏览器，这边给 `core/confirm.py` 的持久 profile 用（那个 profile 不常驻，
    文件随时可读）。
    """
    root = Path(root)
    local_state = root / "Local State"
    if not local_state.is_file():
        return {"cookie": "", "reason": "%s: 缺 Local State" % source}
    try:
        key = protocol.oscrypt_key(local_state.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - DPAPI 换用户就解不开
        return {"cookie": "", "reason": "%s: 主密钥不可用（%s）" % (source, exc)}
    dbs = _cookie_dbs(root)
    if not dbs:
        return {"cookie": "", "reason": "%s: 没有 Cookie 库（还没登录过）" % source}
    for db in dbs:
        copy = _copy_readable(db)
        if copy is None:
            return {"cookie": "",
                    "reason": "%s: Cookie 库被独占（浏览器或客户端正在运行，"
                              "关掉它就能协议确认）" % source}
        try:
            for host, name, blob in _session_rows(copy):
                try:
                    value = protocol.oscrypt_decrypt_blob(blob, key)
                except Exception:  # noqa: BLE001 - v20/app-bound 解不开就跳过
                    continue
                text = value.decode("utf-8", "replace").strip()
                if not text:
                    continue
                logger.debug("命中 freecode 会话 Cookie：%s %s", source, name)
                return {"cookie": "%s=%s" % (name, text), "source": source,
                        "host": host}
            return {"cookie": "",
                    "reason": "%s: 没有 freecode.sh 的会话 Cookie（没在这个浏览器登录过）"
                              % source}
        except sqlite3.Error as exc:
            return {"cookie": "", "reason": "%s: Cookie 库读不了（%s）" % (source, exc)}
        finally:
            try:
                copy.unlink()
            except OSError:
                pass
    return {"cookie": "", "reason": "%s: 没有可用的会话 Cookie" % source}
