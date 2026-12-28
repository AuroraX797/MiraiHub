"""FreeCode `/v1/*` 转发（供 dispatch.py 调用）。

## 协议栈：上游只有一套 = Anthropic Messages

    /v1/messages            → 原样透传（body 只补 model 归一与 max_tokens）
    /v1/chat/completions    → bridge 翻译成 Anthropic，回来再翻成 OpenAI
    /v1/responses           → 翻译成 Anthropic，回来拼 Responses 结构
    /v1/messages/count_tokens → 本地估算（上游没有）
    /v1/models              → 本地目录（上游模型目录要登录态，不值得每次拉）
    /v1/balance             → 槽位状态

## 鉴权 / 选号 / 记账

统一走 `admin.platform.shared`：`authenticate()`、`select_account()`、
`lease/release`、`note_success/note_failure`、`record_usage()`。
**不要自己写一份** —— 否则用量日志里看不到这个平台。

## 流式为什么直接交 async 生成器给 StreamingResponse

`http_shared.async_stream()` 桥的是**同步**迭代器（丢进工作线程）。我们上游是
`httpx.AsyncClient` 的异步流，再绕回线程只会多一层拷贝，所以这里直接返回
异步生成器；Starlette 原生支持 async `body_iterator`。代价是没有自动心跳
（`ping`），但 Anthropic 协议在生成前就会发 `message_start`，TTFT 不会空转。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from starlette.responses import JSONResponse, StreamingResponse

from admin.platform import shared
from admin.platform.freecode.core import bridge, client, endpoints, toolbridge, webchat
from admin.platform.freecode.services import accounts as fa

logger = logging.getLogger("admin.platform.freecode.gateway")

PATHS = (
    "/v1/chat/completions",
    "/v1/messages",
    "/v1/messages/count_tokens",
    "/v1/responses",
    "/v1/models",
    "/v1/balance",
)

PUBLIC = endpoints.PLATFORM
MAX_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# 请求解析
# ---------------------------------------------------------------------------
async def _body_of(request) -> dict:
    if request.scope.get("method", "GET").upper() in ("GET", "HEAD", "OPTIONS"):
        return {}
    cached = request.scope.get("_wb_body")
    if isinstance(cached, bytes) and cached:
        try:
            data = json.loads(cached)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _public(request) -> str:
    return shared.public_platform_of(request, PUBLIC)


def _realm(request) -> str:
    _storage, realm, _spec = shared.locate(request, PUBLIC)
    return realm or ""


def _client_ip(request) -> str:
    try:
        from admin.client_ip import request_ip

        return request_ip(request)
    except Exception:  # noqa: BLE001
        return ""


def _echo_model(request, body: dict) -> str:
    return str(request.scope.get("_wb_requested_model")
               or body.get("model") or "")


def _fail(exc: client.UpstreamError) -> JSONResponse:
    logger.warning("FreeCode 上游失败 kind=%s status=%s msg=%s detail=%s",
                   exc.kind, exc.status, str(exc.message)[:200],
                   str(exc.detail)[:600])
    return shared.upstream_error_response(exc, platform=PUBLIC)


# ---------------------------------------------------------------------------
# 选号 + 单次调用
# ---------------------------------------------------------------------------
def _pick(db, request, key, model: str, realm: str, exclude: set[int]):
    return shared.select_account(
        db, storage=PUBLIC, realm=realm, key=key, model=model,
        exclude_ids=exclude)


def _cool_seconds(kind: str) -> int:
    """冷却口径按「这个号还能不能自愈」分档。

    `device` 是上游按设备/账号判的（不是这条请求的问题）—— 冷却长一点，
    否则换着号连续试只会把设备信誉继续打薄。
    """
    if kind in ("auth", "device"):
        return 900
    if kind == "quota":
        return 300
    if kind == "rate_limit":
        return 60
    return 0


def _anthropic_body(body: dict, *, stream: bool) -> dict:
    """`/v1/messages` 请求体：归一并补 `max_tokens`（上游必填）。"""
    payload = dict(body or {})
    payload["model"] = endpoints.canonical_model(payload.get("model"))
    if not payload.get("max_tokens"):
        payload["max_tokens"] = int(payload.get("max_completion_tokens")
                                    or bridge.DEFAULT_MAX_TOKENS)
    payload.pop("max_completion_tokens", None)
    payload["stream"] = bool(stream)
    return payload


def _responses_to_anthropic(body: dict) -> dict:
    """OpenAI Responses 请求 → Anthropic 请求。

    Responses 的 `input` 既可以是字符串，也可以是 item 列表（message /
    function_call / function_call_output）。这里只映射对话部分，工具调用按
    OpenAI 的 tool_calls 形状塞回去，让 `bridge.openai_to_anthropic` 统一处理。
    """
    messages: list[dict] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})
    raw = body.get("input")
    if isinstance(raw, str):
        messages.append({"role": "user", "content": raw})
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or "message")
            if kind == "function_call_output":
                messages.append({"role": "tool",
                                 "tool_call_id": str(item.get("call_id") or ""),
                                 "content": str(item.get("output") or "")})
            elif kind == "function_call":
                messages.append({"role": "assistant", "content": "",
                                 "tool_calls": [{"id": str(item.get("call_id") or ""),
                                                 "type": "function",
                                                 "function": {
                                                     "name": str(item.get("name") or ""),
                                                     "arguments": str(item.get("arguments") or "{}")}}]})
            else:
                role = str(item.get("role") or "user")
                content = item.get("content")
                messages.append({"role": role,
                                 "content": content if isinstance(content, (str, list)) else ""})
    converted = bridge.openai_to_anthropic({
        "messages": messages,
        "model": body.get("model"),
        "max_tokens": body.get("max_output_tokens") or body.get("max_tokens"),
        "temperature": body.get("temperature"),
        "tools": [({"type": "function",
                    "function": {"name": (t or {}).get("name"),
                                 "description": (t or {}).get("description"),
                                 "parameters": (t or {}).get("parameters")}})
                   for t in (body.get("tools") or []) if isinstance(t, dict)],
    })
    converted.pop("_dropped", None)
    return converted


def _anthropic_to_responses(data: dict, model: str) -> dict:
    """Anthropic 消息体 → OpenAI Responses 结构（够客户端解析即可）。"""
    output: list[dict] = []
    texts: list[str] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
    if texts:
        output.append({"type": "message", "id": "msg_%s" % (data.get("id") or ""),
                       "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": "".join(texts),
                                    "annotations": []}]})
    usage = bridge.usage_of_anthropic(data.get("usage") or {})
    return {
        "id": str(data.get("id") or "resp_%d" % int(time.time() * 1000)),
        "object": "response",
        "created_at": int(time.time()),
        "model": model or str(data.get("model") or ""),
        "status": "completed",
        "output": output,
        "output_text": "".join(texts),
        "usage": {"input_tokens": usage["prompt_tokens"],
                  "output_tokens": usage["completion_tokens"],
                  "total_tokens": usage["total_tokens"]},
    }


#: 浏览器通道的会话 Cookie 缓存（读本机 Chromium 配置里的 freecode.sh 会话）。
#:
#: 为什么需要这条通道：上游把「桌面端」推理锁在官方客户端上
#: （403 desktop_client_required），但网页端自己还在用同一个
#: `/inference/v1/messages` —— 只是用**会话 Cookie**鉴权
#: （无 Cookie 回 `401 Sign in to continue.`，2026-12-28 实测）。
#: 桌面客户端/浏览器常驻时 Cookie 库是独占的，读不到就退回原逻辑。
_COOKIE_STATE = {"value": "", "at": 0.0}
COOKIE_TTL = 600.0


def _browser_cookie(force: bool = False) -> str:
    """本机可用的 freecode.sh 会话 Cookie（读不到就是空串，不抛）。"""
    now = time.time()
    if not force and _COOKIE_STATE["value"] \
            and now - float(_COOKIE_STATE["at"] or 0) < COOKIE_TTL:
        return str(_COOKIE_STATE["value"])
    value = ""
    try:
        from admin.platform.freecode.core import browser as fc_browser

        found = fc_browser.session_cookie()
        value = str(found.get("cookie") or "")
        if not value:
            logger.debug("FreeCode 没有可用的浏览器会话：%s", found.get("reason"))
    except Exception:  # noqa: BLE001 - 读 Cookie 失败只是没有这条通道
        logger.debug("FreeCode 读取浏览器会话失败", exc_info=True)
    _COOKIE_STATE.update({"value": value, "at": now})
    return value


def _forget_cookie() -> None:
    _COOKIE_STATE.update({"value": "", "at": 0.0})


def _web_prompt_text(payload: dict) -> str:
    """把 Anthropic 请求体压成一段纯文本（网页通道只收 text）。

    带 tools 时 `_attempt` 已经用 `toolbridge.build_prompt()` 构造好并塞进
    `_web_prompt`（含 `<<<RELAY>>>` 协议说明 + 别名表），直接用它。
    """
    prepared = payload.get("_web_prompt")
    if isinstance(prepared, str) and prepared.strip():
        return prepared
    parts: list[str] = []
    system = payload.get("system")
    if isinstance(system, str) and system.strip():
        parts.append(system.strip())
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("text"):
                parts.append(str(block["text"]).strip())
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user")
        content = message.get("content")
        if isinstance(content, str):
            text = content
        else:
            text = "".join(str(block.get("text") or "")
                           for block in content or []
                           if isinstance(block, dict) and block.get("type") == "text")
        if text.strip():
            parts.append("%s: %s" % (role, text.strip()))
    return "\n\n".join(parts).strip()


def _web_anthropic(result: dict, payload: dict, echoed: str) -> dict:
    """webchat 的结果 → Anthropic Messages 形状（后续再折算成 chat/responses）。

    正文里若有 `<<<RELAY>>>` 指令块，摘出来转成 `tool_use` —— 这样后续的
    `bridge.anthropic_to_openai` 就能把它变成标准的 `tool_calls`。
    """
    usage = result.get("usage") or {}
    alias_to_orig = _alias_map(payload)
    clean, calls = toolbridge.parse_tool_calls(str(result.get("text") or ""),
                                               alias_to_orig)
    content: list[dict] = []
    reasoning = str(result.get("reasoning") or "")
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    if clean:
        content.append({"type": "text", "text": clean})
    for call in calls:
        try:
            args = json.loads(call["function"]["arguments"] or "{}")
        except ValueError:
            args = {}
        content.append({"type": "tool_use", "id": call["id"],
                        "name": call["function"]["name"],
                        "input": args if isinstance(args, dict) else {}})
    if not content:
        content.append({"type": "text", "text": ""})
    return {
        "id": str(result.get("message_id") or ("msg_" + uuid.uuid4().hex)),
        "type": "message", "role": "assistant",
        "model": echoed or str(payload.get("model") or ""),
        "content": content,
        "stop_reason": "tool_use" if calls else "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": int(usage.get("prompt_tokens") or 0),
                  "output_tokens": int(usage.get("completion_tokens") or 0)},
    }


def _alias_map(payload: dict) -> dict[str, str]:
    """从 payload 里取「别名 → 原名」表（`_attempt` 构造 prompt 时挂上去的）。"""
    reverse = payload.get("_tool_aliases")
    if isinstance(reverse, dict):
        return {str(k): str(v) for k, v in reverse.items()}
    return {}


def _attempt(db, request, key, body: dict, realm: str, kind: str, *, stream: bool = False):
    """选号 → 上游调用 → 成功计数。返回 `(payload, account, started)`。

    `payload` 已是**对外协议**的形状（chat 是 OpenAI、messages 是 Anthropic、
    responses 是 Responses）。流式只做建连前的准备，真正读流在 `_stream`.
    """
    model = str(body.get("model") or "")
    exclude: set[int] = set()
    last_error: client.UpstreamError | None = None
    echoed = _echo_model(request, body)
    # 桌面端自己也会轮换令牌：别人的新令牌一发，我们手里的 access 立刻作废（401
    # Sign in to continue）。这种 401 强制续签一次就能救回来，不该直接判号死掉。
    auth_retried: set[int] = set()
    for _ in range(MAX_ATTEMPTS):
        account = _pick(db, request, key, model, realm, exclude)
        if account is None:
            break
        if not shared.lease(account):
            exclude.add(int(account.id or 0))
            continue
        started = time.perf_counter()
        try:
            data = fa.ensure_token(db, account)
            token = str(data.get("access_token") or "")
            jwk = data.get("dpop_jwk") or {}
            install = str(data.get("installation_id") or "")
            identity = str(data.get("identity") or "")
            cookie = _browser_cookie()
            if kind == "messages":
                payload = _anthropic_body(body, stream=stream)
            elif kind == "responses":
                payload = _responses_to_anthropic(body)
            else:
                payload = bridge.openai_to_anthropic(body)
                dropped = payload.pop("_dropped", None)
                if dropped:
                    logger.info("FreeCode /chat/completions 丢弃无对应字段：%s",
                                ", ".join(dropped))
            web_cookie = str(data.get("web_cookie") or "")
            if web_cookie:
                # 网页通道：Cookie + /prompt + WebSocket（桌面端被拒后的正路）
                # 工具调用靠纯文本 `<<<RELAY>>>` 协议（见 core/toolbridge.py）
                prompt_text, orig_to_alias = toolbridge.build_prompt(payload)
                payload["_web_prompt"] = prompt_text
                payload["_tool_aliases"] = {alias: orig
                                            for orig, alias in orig_to_alias.items()}
                if len(prompt_text) > webchat.MAX_PROMPT_CHARS:
                    logger.warning(
                        "FreeCode 网页通道 prompt 超长（%d > %d），将按段落分片；"
                        "带工具时上下文会被截断", len(prompt_text),
                        webchat.MAX_PROMPT_CHARS)
                if stream:
                    payload["stream"] = True
                    # 元组形状必须与桌面通道一致（_stream 统一解包），
                    # 首元素标记 web，cookie 放在最后一位。
                    return ("web", payload, account, started, "", {}, "", "",
                            echoed, web_cookie)
                # 带工具时上游**约 50% 概率**不走中继（改说「我无法访问你磁盘」或
                # 误触原生工具空回），实测四种措辞都压不住，只能重试。
                # 不带工具就一次到位，别白白多花 10 秒。
                wants_tools = bool(payload.get("tools")) and str(
                    (payload.get("tool_choice") or {}).get("type") or "auto") != "none"
                tries = 3 if wants_tools else 1
                raw = None
                for round_index in range(tries):
                    result = webchat.chat(web_cookie, _web_prompt_text(payload),
                                          model=str(payload.get("model") or "free"))
                    _clean, calls = toolbridge.parse_tool_calls(
                        str(result.get("text") or ""), _alias_map(payload))
                    if calls or round_index + 1 >= tries:
                        raw = _web_anthropic(result, payload, echoed)
                        if wants_tools and not calls:
                            logger.info(
                                "FreeCode 重试 %d 次仍未拿到中继指令，按纯文本返回", tries)
                        break
                    logger.info("FreeCode 第 %d 次没拿到中继指令，重试", round_index + 1)
                shared.note_success(account)
            else:
                if stream:
                    payload["stream"] = True
                    return ("stream", payload, account, started,
                            token, jwk, install, identity, echoed, cookie)
                raw = client.messages(payload, token, jwk, installation_id=install,
                                      identity=identity, cookie=cookie)
                shared.note_success(account)
            if kind == "messages":
                raw["model"] = echoed or str(raw.get("model") or "")
                return raw, account, started
            if kind == "responses":
                return _anthropic_to_responses(raw, echoed), account, started
            return bridge.anthropic_to_openai(raw, echoed), account, started
        except shared.PlatformRejected:
            shared.release(account)
            raise
        except client.UpstreamError as exc:
            shared.release(account)
            if exc.kind == "client":
                # 上游要求官方桌面端。如果这次带的正是浏览器 Cookie，说明
                # 会话可能过期了 —— 清缓存，下一拍重读本机配置。
                _forget_cookie()
                # 判的是**客户端类型**，跟这个号无关。
                # 不冷却、不记错、不换号 —— 换号只会把整个池子白撞一遍。
                shared.note_failure(
                    db, account, kind=exc.kind, detail=exc.detail or exc.message,
                    status=exc.status, model=model, public_platform=PUBLIC,
                    cool_seconds=0, count_error=False)
                last_error = exc
                break
            shared.note_failure(
                db, account, kind=exc.kind, detail=exc.detail or exc.message,
                status=exc.status, model=model, public_platform=PUBLIC,
                cool_seconds=_cool_seconds(exc.kind))
            last_error = exc
            if exc.kind == "auth" and int(account.id or 0) not in auth_retried:
                auth_retried.add(int(account.id or 0))
                if fa.refresh_account(db, account, force=True).get("ok"):
                    logger.info("FreeCode 上游 401（多半是客户端抢先轮换了令牌）："
                                "强制续签后重试 acc=%s", account.id)
                    continue
            if exc.kind in ("auth", "device", "quota", "request"):
                break
            exclude.add(int(account.id or 0))
        except Exception as exc:  # noqa: BLE001
            shared.release(account)
            logger.exception("FreeCode 调用失败 acc=%s", account.id)
            last_error = client.UpstreamError(str(exc), kind="network")
            exclude.add(int(account.id or 0))
    if last_error is not None:
        if last_error.kind == "client":
            raise shared.PlatformRejected(
                403, last_error.message, kind="client",
                code=client.CLIENT_REQUIRED_CODE,
                headers={"X-MiraiHub-Hint": "desktop-client-required"})
        raise last_error
    raise shared.PlatformRejected(
        503, "FreeCode 没有可用账号（先在控制台「导入本机登录态」或扫码授权）",
        kind="server_error", code="no_available_account",
        headers={"Retry-After": "3"})


def _bill(key, account, model: str, usage: dict | None, *, request,
          started=None, error: str = "", body: dict | None = None) -> None:
    try:
        from admin.db import SessionLocal

        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        with SessionLocal() as db:
            shared.record_usage(
                db, key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(account, "id", 0) or 0),
                model=model, usage=usage or {},
                public_platform=PUBLIC, storage=PUBLIC,
                error_kind=error, client_ip=_client_ip(request),
                use_case="freecode-chat", seq=1,
                ttfb_ms=elapsed, latency_ms=elapsed,
                reasoning_effort=shared.reasoning_effort_of(body or {}))
    except Exception:  # noqa: BLE001
        logger.exception("FreeCode 记账失败")


def _force_refresh(db, account) -> dict:
    """强制续签一次并返回新的 `{token, jwk, install, identity}`（失败给空 dict）。"""
    try:
        if not fa.refresh_account(db, account, force=True).get("ok"):
            return {}
        data = fa.load(account)
    except Exception:  # noqa: BLE001 - 续签失败就走原来的错误路径
        logger.debug("FreeCode 强制续签失败 acc=%s", getattr(account, "id", ""),
                     exc_info=True)
        return {}
    return {
        "token": str(data.get("access_token") or ""),
        "jwk": data.get("dpop_jwk") or {},
        "install": str(data.get("installation_id") or ""),
        "identity": str(data.get("identity") or ""),
    }


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------
def _sse(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


def _sse_event(name: str, payload: dict) -> bytes:
    return (b"event: " + str(name).encode() + b"\n"
            + b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n")


async def _web_stream_events(payload: dict, cookie: str, kind: str,
                             echoed: str, model: str):
    """网页通道**真流式**：上游 `delta` 帧一到就转发，不再等整段生成完。

    实测上游每 ~200ms 推一个 `{"type":"delta","part":"text","text":…}`，首帧
    （从 `/prompt` 算起）4~11 秒 —— 那 4~11 秒是云端 agent 注入 ~9.8k tokens
    系统提示的 prefill 成本，绕不过去；能省掉的是「生成完再吐」那一段。

    `part == "reasoning"` 的帧映射成 OpenAI 的 `reasoning_content` /
    Anthropic 的 `thinking_delta`；`free` 模型实测不产生，留通道给别的模型。
    """
    loop = asyncio.get_running_loop()
    fallback_id = "msg_" + uuid.uuid4().hex
    alias_map = _alias_map(payload)
    wants_tools = bool(payload.get("tools")) and str(
        (payload.get("tool_choice") or {}).get("type") or "auto") != "none"
    translator = bridge.AnthropicToOpenAiStream(echoed) if kind == "chat" else None

    def frames(name: str, data: dict):
        """统一出口：Anthropic 事件 → 三种对外协议。"""
        if kind == "messages":
            return [_sse_event(name, data)]
        if kind == "chat":
            return [_sse(chunk) for chunk in translator.feed(name, data)]
        # Responses：只翻译文本增量，reasoning 没有对应的官方事件
        delta = data.get("delta") or {}
        if name == "content_block_delta" and delta.get("type") == "text_delta":
            return [_sse({"type": "response.output_text.delta",
                          "delta": delta.get("text", "")})]
        if name == "message_start":
            return [_sse({"type": "response.created", "response": {
                "id": fallback_id, "object": "response", "status": "in_progress"}})]
        return []

    def opening() -> list:
        """开场帧。**延迟到决定要发内容时才发** —— 重试时客户端不能看到两份开场。"""
        return (frames("message_start", {
                    "type": "message_start", "message": {
                        "id": fallback_id, "type": "message", "role": "assistant",
                        "model": echoed or model,
                        "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": 0, "output_tokens": 0}}})
                + frames("content_block_start", {
                    "type": "content_block_start", "index": 0,
                    "content_block": {"type": "text", "text": ""}}))

    def emit_text(text: str) -> list:
        return frames("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text}})

    # 带工具时上游约 50% 概率不走中继（改说「我无法访问你磁盘」）。这里在
    # **还没往客户端发任何东西之前**先缓冲一段，确认不是拒绝再开始发 ——
    # 判定失败就整轮重来，客户端感知不到。
    tries = 3 if wants_tools else 1
    relay = toolbridge.RelayFilter()
    result: dict = {}
    opened = False
    carried = ""
    reason_parts: list[str] = []

    for round_index in range(tries):
        queue: "asyncio.Queue" = asyncio.Queue()
        box: dict = {}

        def on_delta(chunk: str, part: str, _q=queue) -> None:
            loop.call_soon_threadsafe(_q.put_nowait, (part, chunk))

        def worker(_q=queue, _box=box) -> None:
            try:
                _box["result"] = webchat.chat(
                    cookie, _web_prompt_text(payload),
                    model=str(payload.get("model") or "free"), on_delta=on_delta)
            except BaseException as exc:  # noqa: BLE001 - 原样抛给生成器
                _box["error"] = exc
            finally:
                try:
                    loop.call_soon_threadsafe(_q.put_nowait, None)
                except Exception:  # noqa: BLE001 - 事件循环已关就放弃
                    pass

        task = asyncio.create_task(asyncio.to_thread(worker))
        relay = toolbridge.RelayFilter()
        buffer = ""
        decided = False
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                part, chunk = item
                if part == "reasoning":
                    if not decided:
                        reason_parts.append(chunk)
                        continue
                    if kind == "chat":
                        yield _sse({"choices": [{"index": 0, "delta":
                                                 {"reasoning_content": chunk}}]})
                    else:
                        for piece in frames("content_block_delta", {
                                "type": "content_block_delta", "index": 0,
                                "delta": {"type": "thinking_delta",
                                          "thinking": chunk}}):
                            yield piece
                    continue
                visible = relay.feed(chunk)
                if not visible:
                    continue
                if not decided:
                    buffer += visible
                    # 出现中继块，或正文已经长到不像拒绝 → 定下来开始发
                    if relay.blocks or len(buffer) >= 400:
                        decided = True
                        if not opened:
                            opened = True
                            for piece in opening():
                                yield piece
                        for piece in emit_text(buffer):
                            yield piece
                        buffer = ""
                    continue
                for piece in emit_text(visible):
                    yield piece
        finally:
            try:
                await task
            except Exception:  # noqa: BLE001 - 错误在下面统一抛
                pass

        result = box.get("result") or {}
        if box.get("error") is not None and not result:
            raise box["error"]
        if relay.blocks or decided or not wants_tools or round_index + 1 >= tries:
            break
        reason_parts.clear()
        logger.info("FreeCode 流式第 %d 轮没拿到中继指令（模型这次没走工具），重试",
                    round_index + 1)
    carried = buffer

    usage = result.get("usage") or {}
    input_tokens = int(usage.get("prompt_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or 0)
    message_id = str(result.get("message_id") or fallback_id)
    text = str(result.get("text") or "")

    # 整轮都没决定（短正文/纯工具调用）→ 现在补开场
    if not opened:
        opened = True
        for piece in opening():
            yield piece
        if carried:
            for piece in emit_text(carried):
                yield piece
            carried = ""
    if reason_parts:
        thought = "".join(reason_parts)
        if kind == "chat":
            yield _sse({"choices": [{"index": 0, "delta":
                                     {"reasoning_content": thought}}]})
        else:
            for piece in frames("content_block_delta", {
                    "type": "content_block_delta", "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": thought}}):
                yield piece

    # 收尾前把过滤器里残留的正文吐出去
    tail_text = relay.flush()
    if tail_text:
        for piece in emit_text(tail_text):
            yield piece

    # —— 收尾 ——
    for piece in frames("content_block_stop", {
            "type": "content_block_stop", "index": 0}):
        yield piece

    # 中继块 → 工具调用块（index 从 1 起，0 是正文）
    calls = relay.tool_inputs(alias_map) if relay.blocks else []
    for offset, (name, args) in enumerate(calls, start=1):
        call_id = "toolu_" + uuid.uuid4().hex[:20]
        for piece in frames("content_block_start", {
                "type": "content_block_start", "index": offset,
                "content_block": {"type": "tool_use", "id": call_id,
                                  "name": name, "input": {}}}):
            yield piece
        for piece in frames("content_block_delta", {
                "type": "content_block_delta", "index": offset,
                "delta": {"type": "input_json_delta",
                          "partial_json": json.dumps(args, ensure_ascii=False)}}):
            yield piece
        for piece in frames("content_block_stop", {
                "type": "content_block_stop", "index": offset}):
            yield piece
    for piece in frames("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use" if calls else "end_turn",
                      "stop_sequence": None},
            "usage": {"output_tokens": output_tokens}}):
        yield piece
    for piece in frames("message_stop", {"type": "message_stop"}):
        yield piece
    if kind == "responses":
        yield _sse({"type": "response.completed", "response": {
            "id": message_id, "object": "response", "status": "completed",
            "output_text": text,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens}}})


async def _stream(body: dict, request, kind: str):
    """真流式：边读上游边发，收尾补终帧 + 记账。"""
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    key = shared.authenticate(db, request, platform=_public(request))
    model = str(body.get("model") or "")
    usage: dict = {}
    started = time.perf_counter()
    try:
        prepared = await asyncio.to_thread(
            _attempt, db, request, key, body, realm, kind, stream=True)
    except shared.PlatformRejected:
        db.close()
        raise
    except client.UpstreamError as exc:
        db.close()
        return _fail(exc)
    (_, payload, account, started, token, jwk, install, identity, echoed,
     *rest) = prepared
    # 老形状是 9 元组（没有 cookie 通道）；这里两种都接
    cookie = str(rest[0] if rest else "")

    async def generator():
        error = ""
        if prepared[0] == "web":
            # 网页通道没有增量事件（只有最终一条 assistant 消息），
            # 这里把整段文本拆成多个 delta 合成为标准 SSE —— 客户端看到的是
            # 正常的流，只是首帧要等整段生成完。
            async for piece in _web_stream_events(payload, cookie, kind, echoed, model):
                yield piece
            return
        translator = bridge.AnthropicToOpenAiStream(echoed) if kind == "chat" else None
        state = {"token": token, "jwk": jwk, "install": install,
                 "identity": identity, "emitted": 0, "cookie": cookie}
        try:
            for _reconnect in range(2):
                try:
                    async for name, data in client.stream_messages(
                            payload, state["token"], state["jwk"],
                            installation_id=state["install"],
                            identity=state["identity"],
                            cookie=state.get("cookie") or ""):
                        state["emitted"] += 1
                        if name == "message_start":
                            usage.update(((data or {}).get("message") or {})
                                         .get("usage") or {})
                        elif name == "message_delta":
                            usage.update((data or {}).get("usage") or {})
                        if kind == "messages":
                            # 上游对 muse-ember 也把 message.model 写成 "free"
                            # （路由 id 就是 free）。客户端按这个字段显示模型名，
                            # 不改会让人以为请求被降级了。
                            if name == "message_start" and isinstance(data, dict):
                                message = data.get("message")
                                if isinstance(message, dict):
                                    message["model"] = echoed or model
                            yield _sse_event(name, data)
                        elif kind == "chat":
                            for chunk in translator.feed(name, data):
                                yield _sse(chunk)
                        else:
                            # Responses：逐事件折算成 output_text.delta，
                            # 客户端能拼回文本
                            delta = (data or {}).get("delta") or {}
                            if (delta.get("type") == "text_delta"
                                    and delta.get("text")):
                                yield _sse_event("response.output_text.delta", {
                                    "type": "response.output_text.delta",
                                    "delta": str(delta.get("text"))})
                    break
                except client.UpstreamError as exc:
                    # 还没发过任何字节时，401 多半是客户端抢先轮换了令牌：
                    # 强制续签一次，用同一账号重连，客户端完全看不到这次抖动。
                    if (exc.kind == "auth" and _reconnect == 0
                            and not state["emitted"]):
                        fresh = await asyncio.to_thread(_force_refresh, db, account)
                        if fresh:
                            state.update(fresh)
                            logger.info("FreeCode 流式 401：强制续签后重连一次 acc=%s",
                                        account.id)
                            continue
                    raise
            if kind == "chat":
                yield b"data: [DONE]\n\n"
            elif kind == "responses":
                yield _sse_event("response.completed", {"type": "response.completed"})
        except client.UpstreamError as exc:
            error = exc.kind or "upstream_error"
            logger.warning("FreeCode 流内失败 kind=%s msg=%s", exc.kind,
                           str(exc.message)[:200])
            if kind == "chat":
                yield _sse({"error": {"message": exc.message, "type": "upstream_error"}})
                yield b"data: [DONE]\n\n"
        except Exception as exc:  # noqa: BLE001 - 客户端断开等
            error = error or "stream_aborted"
            logger.debug("FreeCode 流出错", exc_info=True)
        finally:
            try:
                shared.release(account)
                if not error:
                    shared.note_success(account)
                db.commit()
            except Exception:  # noqa: BLE001
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.to_thread(
                _bill, key, account, echoed or model,
                bridge.usage_of_anthropic(usage),
                request=request, started=started, error=error, body=body)
            db.close()

    return StreamingResponse(
        generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------------------
# 非流式
# ---------------------------------------------------------------------------
async def _forward(body: dict, request, kind: str) -> JSONResponse:
    from admin.db import SessionLocal

    realm = _realm(request)
    db = SessionLocal()
    try:
        key = shared.authenticate(db, request, platform=_public(request))
        try:
            payload, account, started = await asyncio.to_thread(
                _attempt, db, request, key, body, realm, kind)
        except shared.PlatformRejected:
            raise
        except client.UpstreamError as exc:
            return _fail(exc)
        shared.release(account)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        usage = (payload.get("usage") if isinstance(payload, dict) else None) or {}
        if kind == "chat":
            usage = usage
        elif kind == "messages":
            usage = bridge.usage_of_anthropic(usage)
        await asyncio.to_thread(
            _bill, key, account, _echo_model(request, body) or str(body.get("model") or ""),
            usage, request=request, started=started, body=body)
        return JSONResponse(payload)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 六个入口
# ---------------------------------------------------------------------------
async def chat_completions(request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _stream(body, request, "chat")
    return await _forward(body, request, "chat")


async def messages(request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _stream(body, request, "messages")
    return await _forward(body, request, "messages")


async def responses(request):
    body = await _body_of(request)
    if body.get("stream"):
        return await _stream(body, request, "responses")
    return await _forward(body, request, "responses")


async def count_tokens(request):
    body = await _body_of(request)
    return JSONResponse({"input_tokens": bridge.count_tokens(body)})


async def list_models(request):
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=_public(request))
        from admin.platform.freecode import platform_gateway as pg

        # 同时给 display_name 与 name：模型同步用 name 写 note、用 display_name
        # 写上游元数据；少一个控制台就只剩裸 id（free）。
        return JSONResponse({"object": "list", "data": [
            {"id": item["id"], "object": "model", "owned_by": PUBLIC,
             "name": item["name"], "display_name": item["name"],
             "context_window": item["context"],
             "max_output_tokens": item["max_output"]}
            for item in pg.live_models(db)]})


async def balance(request):
    """/v1/balance —— 槽位状态（不是美元；FreeCode 免费档按槽位限流）。"""
    from admin.db import SessionLocal

    with SessionLocal() as db:
        shared.authenticate(db, request, platform=_public(request))
        realm = _realm(request)
        account = await asyncio.to_thread(
            shared.select_account, db, storage=PUBLIC, realm=realm,
            key=shared.key_row(db, request))
        if account is None:
            return JSONResponse({"platform": PUBLIC, "reachable": False,
                                 "balance": 0, "note": "号池没有可用账号"},
                                status_code=503)
        stage: dict = {}
        try:
            data = await asyncio.to_thread(fa.ensure_token, db, account)
            slots = await asyncio.to_thread(
                client.account_slots, str(data.get("access_token") or ""),
                data.get("dpop_jwk") or {},
                installation_id=str(data.get("installation_id") or ""),
                identity=str(data.get("identity") or ""))
            stage = slots
        except Exception as exc:  # noqa: BLE001
            logger.debug("FreeCode 余额查询失败", exc_info=True)
            stage = {}
    return JSONResponse({"platform": PUBLIC, "realm": realm, "reachable": True,
                         "balance": 0, "unit": "slots", "slots": stage,
                         "note": "免费模型按账号槽位 + 时间窗限流"})


_HANDLERS = {
    "/v1/chat/completions": chat_completions,
    "/v1/messages": messages,
    "/v1/messages/count_tokens": count_tokens,
    "/v1/responses": responses,
    "/v1/models": list_models,
    "/v1/balance": balance,
}


async def dispatch(request, path: str):
    """`PlatformDispatchMiddleware` 的唯一入口（必须 async）。"""
    handler = _HANDLERS.get(path)
    if handler is None:
        return JSONResponse(
            {"error": {"message": "FreeCode 不支持 %s" % path,
                       "type": "invalid_request_error"}},
            status_code=404)
    try:
        return await handler(request)
    except shared.PlatformRejected as exc:
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            return exc.anthropic()
        return exc.openai()
