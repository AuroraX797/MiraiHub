"""FreeCode 平台（freecode.sh 的桌面客户端所连的那套云）。

## 这个平台是什么

`C:\\Users\\<user>\\AppData\\Local\\Programs\\freecode` 是 Electron 客户端，
推理与账号体系都在 `freecode.sh` 云端：

    auth  https://auth.freecode.sh   设备码 / refresh_token / DPoP（ES256）
    api   https://api.freecode.sh    POST /api/workspace/inference/v1/messages

上游只有 **Anthropic Messages** 一套协议，所以 `/v1/chat/completions` 由
`core/bridge.py` 现场翻译；`/v1/messages` 原样透传。

## 凭证与「本机导入」

客户端的登录态在 `~/.freecode/native/desktop/session.json`，用 Electron
OSCrypt（DPAPI 包裹的 AES-256-GCM）加密。**我们能读它** —— 所以控制台一条
「导入本机登录态」就能拿到号，不需要用户去浏览器里复制 token。

## 目录职责

    __init__.py            平台声明 + install()（幂等）
    gateway.py             /v1/*（chat 翻译 / messages 原生 / responses 折算）
    platform_gateway.py    Gateway 契约（账号池 / 任务 / 探测 / 卡片）
    core/endpoints.py      主机、路径、模型目录（上游 id ↔ 可读名）
    core/paths.py          客户端安装目录、登录态、机器身份缓存位置
    core/protocol.py       DPoP 签名、机器身份（并行 + 落盘）、OSCrypt 解密
    core/browser.py        本机浏览器里的 freecode.sh 会话 Cookie（协议确认用）
    core/confirm.py        持久浏览器会话（CDP）自动点掉「connect and continue」
    core/client.py         HTTP（令牌 / 推理 / SSE / 设备码状态与确认）
    core/bridge.py         OpenAI ⟷ Anthropic 请求响应与流式翻译
    services/accounts.py   凭证、续签、本机导入、设备码登录（后台轮询）
    routers/accounts.py    /api/freecode/*
"""
from __future__ import annotations

import logging

from admin.platform.registry import PlatformSpec

logger = logging.getLogger("admin.platform.freecode")

PLATFORM = "freecode"


def _task_runners() -> dict:
    try:
        from admin.platform.freecode.platform_gateway import TASKS

        return dict(TASKS)
    except Exception:  # noqa: BLE001 - 装配期读不到也别让登记失败
        logger.warning("FreeCode 任务表读取失败，按名字兜底登记", exc_info=True)
        return {"freecode_keepalive": None, "freecode_refresh_quota": None}


def install() -> None:
    """登记 PlatformSpec（幂等：重复调用安静返回）。"""
    from admin.platform import registry as _registry

    if _registry.get(PLATFORM) is not None:
        return
    _registry.register(PlatformSpec(
        id=PLATFORM,
        label="FreeCode",
        realms=(),
        enabled=True,
        # 客户端把登录态放磁盘（DPAPI + AES-GCM），可解 → 支持本机扫描/导入
        supports_local_scan=True,
        auth_mode="local-scan",
        gateway="admin.platform.freecode.gateway",
        platform_gateway="admin.platform.freecode.platform_gateway:FreecodeGateway",
        storage_platform=PLATFORM,
        realm="",
        icon="freecode",
        notes=("FreeCode（freecode.sh）：本机 Electron 客户端登录态可直接导入；",
               "上游只有 Anthropic 协议，chat/completions 由网关翻译；",
               "免费档按账号槽位 + 时间窗限流，不是美元余额"),
        rating={"tier": "good",
                "reason": "协议可翻译、真流式；免费档限流偏紧，且需要 DPoP + 机器身份"},
        extra={
            "actions": ["scan", "import-local", "device-login", "refresh-quota",
                        "keepalive", "invite", "export"],
            "task_runners": list(_task_runners().keys()),
            "protocols": ["openai", "anthropic", "responses"],
            "quota_unit": "percent",
        "quota_unit_label": "%",
        },
    ))
    # 机器身份（x-freecode-machine-identity）要跑 5 个外部进程算硬件快照，
    # 冷启动约 4 秒（并行后）。这里提前在后台算好并落盘，别让第一个点
    # 「授权登录」的用户等在那儿 —— 那正是「发起授权链接太慢」的现场。
    try:
        from admin.platform.freecode.core import protocol as _protocol

        _protocol.prewarm()
    except Exception:  # noqa: BLE001 - 预热失败不影响任何功能
        logger.debug("FreeCode 机器身份预热启动失败", exc_info=True)
    logger.debug("FreeCode 平台已登记")


install()


def mount_routers() -> list:
    from admin.platform.freecode.routers import accounts

    return [accounts.router]


def root_routes() -> list:
    """必须挂在**根路径**的回调：`GET /callback`。

    授权码流程的 `redirect_uri` 是浏览器直接跳过来的回环地址
    （`http://127.0.0.1:<port>/callback`），路径由上游客户端约定成 `/callback`，
    挂到 `/api/freecode/...` 下就永远收不到 code。
    """
    from admin.platform.freecode.core import oauth
    from admin.platform.freecode.routers import accounts

    return [{"path": oauth.CALLBACK_PATH, "endpoint": accounts.oauth_callback,
             "methods": ["GET"], "include_in_schema": False}]
