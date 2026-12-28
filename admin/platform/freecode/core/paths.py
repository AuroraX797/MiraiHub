"""FreeCode 客户端在本机的安装目录与登录态文件。

## 为什么先找文件再谈协议

FreeCode 桌面端把 refresh token 加密落在 `~/.freecode/native/desktop/session.json`，
密钥在 Electron 的 `Local State`（Chromium OSCrypt v10，Windows 上是 DPAPI 包一层）。
能读到就等于「已经登录」，用户点一次扫描就能加号，不必再走一遍设备授权。

路径全部按环境变量推导，不写死盘符：本机装在
`%LOCALAPPDATA%\\Programs\\freecode`，换机器可能是别处。
"""
from __future__ import annotations

import os
from pathlib import Path

#: 客户端可执行文件名（用于探测是否运行中）
EXE_NAME = "freecode.exe"


def home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def roaming() -> Path:
    return Path(os.environ.get("APPDATA") or (home() / "AppData" / "Roaming"))


def local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or (home() / "AppData" / "Local"))


def session_file() -> Path:
    """登录态（refresh token + DPoP 私钥）。"""
    return home() / ".freecode" / "native" / "desktop" / "session.json"


def opencode_config() -> Path:
    return (home() / ".freecode" / "native" / "desktop" / "config"
            / "opencode" / "opencode.json")


def installation_file() -> Path:
    """安装标识（请求头 x-freecode-installation 的内容）。"""
    return roaming() / "freecode" / "installation.json"


def identity_cache_file() -> Path:
    """机器身份（`x-freecode-machine-identity`）的落盘缓存。

    放 `%APPDATA%\\freecode` 而不是仓库目录：这台机器上只有这一个
    freecode 安装，身份是**本机硬件**的属性，跟着用户走才对；
    也避免多份部署各算一份（每份冷启动 4 秒）。
    """
    return roaming() / "freecode" / "miraihub-identity.json"


def identity_override_file() -> Path:
    """客户端真身的机器身份（抓包取得，优先于本地重算）。"""
    return roaming() / "freecode" / "machine-identity.override"


def browser_profile_dir() -> Path:
    """我们自己养的浏览器 profile（登录一次，之后可读、可复用）。

    用户自己浏览器里的 freecode.sh Cookie 是 Chromium 的 **v20 app-bound**
    加密（只能由浏览器自己解，且浏览器常驻时库还独占），所以这里单独养一个
    profile：它用 v10，随时可读；只需在它里面登录一次。
    """
    return roaming() / "freecode" / "mirai-session"


def local_state_file() -> Path:
    """Chromium Local State：里面有 OSCrypt 的 32 字节主密钥（DPAPI 包裹）。"""
    return roaming() / "freecode-desktop" / "Local State"


def install_dirs() -> list[Path]:
    """安装目录候选（存在的才返回，去重保序）。"""
    candidates = [
        local_appdata() / "Programs" / "freecode",
        Path("C:/Program Files/freecode"),
        Path("C:/Program Files (x86)/freecode"),
    ]
    seen: list[Path] = []
    for item in candidates:
        try:
            if item.exists() and item not in seen:
                seen.append(item)
        except OSError:
            continue
    return seen


def existing_dirs() -> list[str]:
    """给 `ClientProbe.dirs()` 用：安装目录 + 数据目录。"""
    out = [str(p) for p in install_dirs()]
    tails = (session_file().parent, roaming() / "freecode",
             roaming() / "freecode-desktop")
    for item in tails:
        try:
            if item.exists():
                out.append(str(item))
        except OSError:
            continue
    return out
