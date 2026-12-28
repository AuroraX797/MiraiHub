"""FreeCode 主机、协议常量与模型目录。

## 为什么常量集中在这里

FreeCode 的协议是从客户端 `resources/app/local/runtime.mjs` 里读出来的（2026-12-25），
不是公开文档。集中一处，日后上游改版本只需要改这里；散落在 client / gateway 里
会出现「登录走新路径、推理走旧路径」这种半迁移状态。

实测结论（真机真号，2026-12-25）：

    POST https://auth.freecode.sh/api/auth/oauth2/token      refresh_token 换 access
    POST https://api.freecode.sh/api/workspace/inference/v1/messages   Anthropic 风格

鉴权不是 Bearer：`Authorization: DPoP <access>` + 头 `dpop: <proof>`，
proof 是 ES256 签名、`htu` 只到 pathname、带 access 时还要 `ath`。
"""
from __future__ import annotations

import os

#: 落库平台名（`accounts.platform`）
PLATFORM = "freecode"

DEFAULT_AUTH_ORIGIN = "https://auth.freecode.sh"
DEFAULT_API_ORIGIN = "https://api.freecode.sh"

#: 设备流 / 刷新都认这个 client_id（客户端的硬编码值）
CLIENT_ID = "freecode-cli"
def _installed_version() -> str:
    """读本机客户端 `resources/app/package.json` 的版本（跟着客户端升级走）。

    写死版本是踩过的坑：`rc.2035` 打不过去，上游回
    `Update Free Code before continuing.`（409）；而抓包看到客户端自己发的是
    `0.1.0-rc.2042`。所以这里动态读，读不到才退回常量。
    """
    import json
    import os

    base = os.environ.get("LOCALAPPDATA") or ""
    path = os.path.join(base, "Programs", "freecode", "resources", "app", "package.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return str((json.load(fh) or {}).get("version") or "")
    except Exception:  # noqa: BLE001 - 没装客户端就用兜底版本
        return ""


#: 客户端版本：Cloudflare 与上游都会看，写错会被 403 error 1010 拦掉
CLIENT_VERSION = (os.environ.get("FREECODE_CLIENT_VERSION")
                  or _installed_version() or "0.1.0-rc.2042")
CLIENT_UA = "FreeCode/%s" % CLIENT_VERSION
#: 客户端自报的设备标签（抓包实测值：不是 "Free Code on Windows"）
DEVICE_LABEL = "Freecode desktop"

SCOPE = "openid profile email offline_access freecode:inference"

TOKEN_PATH = "/api/auth/oauth2/token"
DEVICE_CODE_PATH = "/api/auth/device/code"
#: 网页端 `/activate` 用的两条：查设备码状态 / 确认设备（**只认浏览器会话 Cookie**，
#: DPoP 访问令牌会 403 unauthorized —— 2026-12-28 实测）。
DEVICE_STATUS_PATH = "/api/auth/device"
DEVICE_APPROVE_PATH = "/api/auth/device/approve"
DEVICE_DENY_PATH = "/api/auth/device/deny"
SESSION_PATH = "/api/auth/get-session"
TIME_PATH = "/api/auth/freecode/time"
REVOKE_PATH = "/api/auth/oauth2/revoke"

#: 推理入口：Anthropic Messages 协议（就是 opencode 的 /v1/messages）
MESSAGES_PATH = "/api/workspace/inference/v1/messages"
#: 会话槽位 / 额度口径（展示与探测用）
SLOTS_PATH = "/api/workspace/account-slots/status"
#: 每日额度（usedRatio + resetsAt）
USAGE_PATH = "/api/workspace/usage"
FUNDED_MODELS_PATH = "/api/workspace/funded-models"
#: 账号 bootstrap：套餐（tier）、邮箱、套餐到期时间。`/account/rewards` 的码取不到，
#: 但套餐信息走 DPoP 可以拿。
BOOTSTRAP_PATH = "/api/workspace/bootstrap"
PROFILE_PATH = "/api/workspace/profile"

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
REFRESH_GRANT = "refresh_token"

#: 服务端时钟头：DPoP 的 iat 只容忍 2 秒偏差，客户端靠它校准
SERVER_TIME_HEADER = "x-freecode-server-time"
DPOP_CLOCK_TOLERANCE_MS = 2000
SERVER_TIME_TIMEOUT_MS = 3000

#: 上游 id -> 对外可读名。
#:
#: 上游只认 `free` / `muse-ember` 这种内部代号（客户端 opencode.json 里写死），
#: 但控制台与 `/v1/models` 必须给出**能认出是什么模型**的名字 —— 原来面板上
#: 就是一行 `free-freecode`，用户根本看不出这是 DeepSeek。
#:
#: ⚠ 与 `admin/platform/models_router.MODEL_NAME_MAP["freecode"]` 是**同一份
#: 映射抄了两遍**：那边管「display / 归一 key」，这里管「网关还原成上游 id」。
#: 改一处必须改另一处（`tests/test_freecode_model_naming.py` 守着一致性）。
READABLE_BY_ID = {
    "free": "deepseek-v4.1-flash-1214",
    "muse-ember": "muse-ember-1.1",
}
READABLE_TO_ID = {readable: raw for raw, readable in READABLE_BY_ID.items()}


def readable_model_id(model_id: str) -> str:
    """上游 id -> 可读名；不认识的 id 原样返回。"""
    return READABLE_BY_ID.get(str(model_id or ""), str(model_id or ""))


#: 对外模型目录。上游的模型 id 就是 `free`（客户端 opencode.json 里写死）
MODELS = (
    {
        "id": "free",
        "name": "DeepSeek 4.1 Flash 12-14",
        "context": 200_000,
        "max_output": 32_768,
        "capabilities": ["text", "image", "tools"],
    },
    {
        "id": "muse-ember",
        "name": "Muse Ember 1.1",
        # 官方规格：1M 上下文 / 512K 输出（上游实测 max_tokens=600000 也接受；
        # endpoints.MODELS 只做兜底，正常走 live_models 的 funded-models）。
        "context": 1_000_000,
        "max_output": 512_000,
        "capabilities": ["text", "image", "tools"],
    },
)

#: 客户端自己用的别名 → 上游 id
#:
#: 键一律小写（`canonical_model` 用 `.lower()` 查）。三种写法都要通：
#:   1. 客户端里的裸 id（`free` / `freecode/free`）；
#:   2. 控制台/`/v1/models` 的可读名（`deepseek-v4.1-flash-1214`）；
#:   3. 人肉会打的形式（`DeepSeek 4.1 Flash 12-14`、`freecode-deepseek…`）。
#: 少一种就表现为「按面板上复制的名字调用 → 上游 400」。
MODEL_ALIASES = {
    "freecode/free": "free",
    "freecode-free": "free",
    "deepseek-4.1-flash": "free",
    "deepseek-v4.1-flash": "free",
    "deepseek-v4.1-flash-1214": "free",
    "deepseek v4.1 flash 12-14": "free",
    "deepseek 4.1 flash 12-14": "free",
    "deepseek-4.1-flash-12-14": "free",
    "freecode/deepseek-v4.1-flash-1214": "free",
    "freecode-deepseek-v4.1-flash-1214": "free",
    "muse-ember-1.1": "muse-ember",
    "muse ember 1.1": "muse-ember",
    "freecode/muse-ember": "muse-ember",
    "freecode-muse-ember": "muse-ember",
}


def auth_origin() -> str:
    """账号主机（可用 FREECODE_AUTH_URL 覆盖，客户端也认这个变量）。"""
    return (os.environ.get("FREECODE_AUTH_URL") or DEFAULT_AUTH_ORIGIN).rstrip("/")


def api_origin() -> str:
    """推理主机（可用 FREECODE_API_URL 覆盖）。"""
    return (os.environ.get("FREECODE_API_URL") or DEFAULT_API_ORIGIN).rstrip("/")


def canonical_model(name: str) -> str:
    """把客户端传来的模型名归一成上游 id；未知名字原样返回。

    接受的写法（都不分大小写）：
        free / muse-ember                     上游裸 id
        deepseek-v4.1-flash-1214              可读名（控制台与 /v1/models 用这套）
        deepseek-v4.1-flash-1214-freecode     控制台「完整调用名」（带平台后缀）
        freecode/free、DeepSeek 4.1 Flash 12-14 …

    为什么原样返回未知名字：上游对未知模型会回 400 并给出可用清单，
    比我们在本地编一个「模型不存在」更接近事实。
    """
    text = str(name or "").strip()
    if not text:
        return "free"
    lowered = text.lower()
    # 带上平台后缀的完整调用名（面板上复制出来的那串）：先剥后缀再查别名。
    # dispatch 通常已经剥过一次，这里是**兜底** —— 网关被直接调用、
    # 或某个旁路漏剥时不会把 `…-freecode` 原样发给上游。
    if lowered.endswith("-" + PLATFORM):
        stripped = text[: -(len(PLATFORM) + 1)].rstrip()
        if stripped:
            return canonical_model(stripped)
    return MODEL_ALIASES.get(lowered, text)


def model_ids() -> list[str]:
    """上游 id 清单（发给上游用，不是面板上那套可读名）。"""
    return [item["id"] for item in MODELS]


def readable_ids() -> list[str]:
    """对外可读 id 清单（`/v1/models` 与控制台用这套）。"""
    return [readable_model_id(item["id"]) for item in MODELS]