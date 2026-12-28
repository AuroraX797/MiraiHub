"""FreeCode 网页会话通道：`Cookie + /prompt + WebSocket`。

## 为什么需要它

桌面端推理接口 `/api/workspace/inference/v1/messages` 只认官方客户端（DPoP +
客户端真身），外部程序一律 `403 desktop_client_required`。网页版聊天走的是
另一套，**会话 Cookie + 项目/子对话 + /prompt + WebSocket**：

    GET  /api/auth/get-session                                   验证会话
    POST /api/workspace/projects         {id,name,scratch}        建项目（201）
    POST /api/workspace/projects/{pid}/chats  {id,reset}          建子对话（201）
    WS   wss://auth.freecode.sh/api/workspace/projects/{pid}/chats/{cid}/events?history=page&v=2
    POST /api/workspace/projects/{pid}/chats/{cid}/prompt?view={uuid}
         {"plugins":"{\"enabled\":[],\"custom\":[]}","text":…,"operationId":…,"fundedModel":"free"}   (202)

## 四个踩过的坑（2026-12-28 实测）

1. **WS 握手不能带 `Origin`** —— 带了必回 `403 Forbidden`；
2. **先连 WS 再发 /prompt** —— 反了会丢开头的事件；
3. 回复有**两种帧**，都要处理：
   - `{"type":"delta","messageId":…,"part":"text"|"reasoning","text":…,"ordinal":N}`
     —— **真增量**，约每 200ms 一帧，这才是流式的来源；
   - `{"type":"messages","messages":[…]}` —— 消息骨架/最终快照，`type ==
     "assistant"` 那条的 `content[]` 是 `{type:"text"|"reasoning"|"tool",text:…}`，
     自带 `usage{input,output,reasoning,cacheRead,cacheWrite,contextLimit}`。
     中途可能只带**空块**（`tool(0)` / `reasoning(0)` / `text(0)`），别当成内容。
4. **项目额度**：一天内建太多项目会回 `429 IP_PROJECT_LIMIT`
   （"Too many projects have been created from this network today"），
   所以必须**优先复用**已有 scratch 项目，只建子对话（建对话不占项目额度）。

单次 `/prompt` 上游硬限 16000 字符，超了要分片（见 `MAX_PROMPT_CHARS`）。

## 延迟构成（实测，2026-12-28）

| 阶段 | 耗时 |
|---|---|
| 建项目（撞额度前） | 4~5s |
| 建子对话 | 0.3s |
| WS 握手 | 0.9s |
| `/prompt` → 首个 delta | **4~11s**（波动大） |
| delta 间隔 | ~0.2s（120~240ms） |
| 末个 delta → 带 usage 的快照帧 | +2~3s |

首帧那几秒是上游结构成本：云端 agent 每轮注入约 **9.8k tokens** 系统提示
（`usage.input` 起点就是 9842~10354），模型得先 prefill 完才开始出字。
**如果问题触发了它自带的联网搜索，首帧会拖到 20s+**（实测问天气那次 24s）。

所以：改真流式能把「完整等完 16s」变成「首字 8s」，但**首字再快不下去** ——
除非走桌面通道（那条恒 403）。

## 思考内容（reasoning）

`free`（DeepSeek 4.1 Flash 12-14）**不产**：`usage.reasoning` 恒 0，assistant 的
`content` 里只给一个 `{type:"reasoning", text:""}` 空块，`delta` 帧的 `part`
只有 `text`。协议层是预留好的（`part` 可以是 `reasoning`，reducer 里有
`delta:reasoning:N` 的合并逻辑），换模型就会填 —— 所以这里照常往上透传，
`chat()` 的返回里带 `reasoning` 字段，网关映射成 `reasoning_content` /
`thinking_delta`，现在为空而已。

## 工具调用（Tool Calling）

**能跑，走纯文本中继**（`core/toolbridge.py`），但**成功率约 50%，必须重试**。

2026-12-28 实测结论（别被早期判断误导）：

* 起初判定「不通」是**测错了**：只给 2 个工具、还让模型读一个不存在的
  `C:\\tmp\\config.json` —— 模型判断请求本身不合理，回「我不会用 read_file 去猜这个文件」。
  换成 **8 个真实工具 + 真实路径** 后，三种配置全部正确输出
  `<<<RELAY>>>{"action":"host_fn_bash",…}<<<END_RELAY>>>`。
* 但同一段提示词反复跑，**约一半概率**模型改说「我运行在 Freecode Cloud，无法访问你磁盘」，
  或干脆去调它自己的原生工具（这一轮空回，`content` 里只有 `{type:"tool"}` 空块）。
  四种措辞对照（原版 / 中性 / 极简 / 用户口吻）里**只有参考实现原版最有效**，
  其他写法都是 0/2，所以措辞照抄 `freecode2api`，别自己改。
* 于是：网关侧带工具时重试最多 3 次（`_attempt` 非流式、`_web_stream_events` 流式），
  流式在**还没往客户端发任何东西之前**先缓冲 400 字符判定，判失败整轮重来 ——
  客户端感知不到。实测连跑三次全部 `finish_reason=tool_calls`。
* 代价是延迟：一次成功约 13s，重试到第三次约 40s。

另一个坑：`webchat.chat` 抛 `RuntimeError` 会走 `_attempt` 的 `except Exception`，
**不要**把它当账号故障记 `note_failure` —— 那是模型行为问题，不是账号问题。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid

import httpx

from . import endpoints

logger = logging.getLogger("admin.platform.freecode.webchat")

#: 单段 prompt 的安全上限（上游硬限 16000）
MAX_PROMPT_CHARS = 15_500
#: 一段对话最多拆多少片
MAX_CHUNKS = 24
#: 网页端 UA（桌面 UA 会被当成「客户端」，网页通道要浏览器 UA）
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
#: 空插件（不带任何插件，避免云端插件注入）
EMPTY_PLUGINS = '{"enabled":[],"custom":[]}'
#: 项目/子对话复用多久（秒）
SESSION_TTL = 1800
#: 单轮推理默认超时（秒）
DEFAULT_TIMEOUT = 180.0

_state: dict[str, dict] = {}
_lock = threading.Lock()


def _state_file() -> str:
    """项目/对话缓存落盘位置 —— 服务重启后不必重新建项目（否则很快撞 429）。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "freecode", "mirai-web-state.json")


def _load_state() -> None:
    try:
        with open(_state_file(), encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict):
            _state.update({str(k): v for k, v in data.items() if isinstance(v, dict)})
    except Exception:  # noqa: BLE001 - 缓存坏了就当没有
        pass


def _save_state() -> None:
    try:
        path = _state_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(_state, handle, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - 落盘失败不影响主流程
        pass


_load_state()


def _list_projects(client: httpx.Client) -> list[str]:
    """列出账号下可复用的 scratch 项目（新→旧顺序不保证，取前几个即可）。"""
    try:
        response = client.get("/api/workspace/projects")
    except Exception:  # noqa: BLE001
        return []
    if response.status_code != 200:
        return []
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        return []
    rows = data if isinstance(data, list) else (data or {}).get("projects") or []
    ids: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or "")
        if pid and row.get("archived") is not True:
            ids.append(pid)
    return ids


def _headers(cookie: str) -> dict:
    return {
        "cookie": str(cookie or ""),
        "user-agent": BROWSER_UA,
        "accept": "application/json",
        "origin": "https://freecode.sh",
        "referer": "https://freecode.sh/",
        "x-freecode-surface": "web",
    }


def _key(cookie: str) -> str:
    import hashlib

    return hashlib.sha256(str(cookie or "").encode()).hexdigest()[:16]


def _session_headers() -> dict:
    return {"upgrade": "websocket", "connection": "upgrade",
            "cache-control": "no-cache", "pragma": "no-cache"}


def check_cookie(cookie: str) -> dict:
    """验证一枚会话 Cookie 是否有效，返回 profile（无效给空 dict）。"""
    try:
        with httpx.Client(base_url=endpoints.auth_origin(), headers=_headers(cookie),
                          timeout=20.0) as client:
            response = client.get(endpoints.SESSION_PATH)
        if response.status_code != 200:
            return {}
        data = response.json()
    except Exception:  # noqa: BLE001 - 校验失败按无效处理
        return {}
    session = (data or {}).get("session") if isinstance(data, dict) else None
    user = (data or {}).get("user") if isinstance(data, dict) else None
    if not session:
        return {}
    return {"user": user or {}, "expires_at": str(session.get("expiresAt") or "")}


def _ensure_project(cookie: str, client: httpx.Client) -> tuple[str, str]:
    """拿可复用的 (project, chat)。

    顺序：内存/磁盘缓存 → 账号已有项目 → 新建。
    新建项目每天有 IP 额度（超了回 `429 IP_PROJECT_LIMIT`），所以**能复用就不建**：
    只建子对话不占项目额度。
    """
    key = _key(cookie)
    now = time.time()
    with _lock:
        cached = _state.get(key)
        if cached and now - float(cached.get("at") or 0) < SESSION_TTL \
                and cached.get("project_id") and cached.get("chat_id"):
            return str(cached["project_id"]), str(cached["chat_id"])
        stale_project = str((cached or {}).get("project_id") or "")

    # 1) 优先复用：账号下已有项目（先看缓存那个，再看列表第一个）
    existing = _list_projects(client)
    project_id = ""
    if stale_project and (not existing or stale_project in existing):
        project_id = stale_project
    elif existing:
        project_id = existing[0]

    # 2) 一个都没有才新建
    if not project_id:
        project_id = str(uuid.uuid4())
        response = client.post("/api/workspace/projects", json={
            "readablePreviewHost": True, "id": project_id, "name": "api-workspace",
            "scratch": True})
        if response.status_code == 429:
            raise RuntimeError(
                "上游项目额度用尽（HTTP 429 IP_PROJECT_LIMIT，每天重置）。"
                "请在账号里保留至少一个 api-workspace 项目，或等重置后再试")
        if response.status_code >= 400:
            raise RuntimeError("建项目失败：HTTP %d %s"
                               % (response.status_code, response.text[:200]))
        project_id = str(((response.json() or {}) if response.content else {}).get("id")
                         or project_id)

    chat_id = str(uuid.uuid4())
    response = client.post("/api/workspace/projects/%s/chats" % project_id,
                           json={"id": chat_id, "reset": True})
    if response.status_code < 400 and response.content:
        chat_id = str((response.json() or {}).get("id") or chat_id)

    with _lock:
        _state[key] = {"project_id": project_id, "chat_id": chat_id, "at": now}
        _save_state()
    return project_id, chat_id


def _reset_chat(cookie: str, project_id: str, client: httpx.Client) -> str:
    chat_id = str(uuid.uuid4())
    response = client.post("/api/workspace/projects/%s/chats" % project_id,
                           json={"id": chat_id, "reset": True})
    if response.status_code < 400 and response.content:
        chat_id = str((response.json() or {}).get("id") or chat_id)
    with _lock:
        state = _state.setdefault(_key(cookie), {})
        state.update({"project_id": project_id, "chat_id": chat_id, "at": time.time()})
    return chat_id


def _drop_cached_project(cookie: str) -> None:
    """丢掉缓存的 (project, chat)。上游会清理项目，缓存指向已删项目会 404。"""
    with _lock:
        _state.pop(_key(cookie), None)
        _save_state()


def _open_socket(cookie: str, project_id: str, chat_id: str, timeout: float):
    """连 WS；项目已被上游删掉时（握手 404）清缓存重建一次再连。"""
    import websocket

    url = ("wss://auth.freecode.sh/api/workspace/projects/%s/chats/%s/events"
           "?history=page&v=2" % (project_id, chat_id))
    # ⚠ 不要带 Origin / Accept 之类的额外头：实测只要带了 Origin，
    # 握手就回 403（这就是之前一直连不上的原因）。
    headers = ["Cookie: %s" % cookie, "User-Agent: %s" % BROWSER_UA]
    try:
        return websocket.create_connection(url, timeout=max(10.0, timeout),
                                           header=headers)
    except Exception as exc:  # noqa: BLE001
        if "404" not in str(exc):
            raise
        logger.warning("FreeCode 项目/对话已失效（WS 404），清缓存重建后重试")


def split_prompt(text: str, *, max_chars: int = MAX_PROMPT_CHARS,
                 max_chunks: int = MAX_CHUNKS) -> list[str]:
    """按段落切成不超过 `max_chars` 的若干段（超上限抛 ValueError）。"""
    text = str(text or "")
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        if len(current) + len(line) > max_chars:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    if len(chunks) > max_chunks:
        raise ValueError("内容太长：需要 %d 段，超过上限 %d 段" % (len(chunks), max_chunks))
    return chunks


def _assistant_of(event: dict) -> dict | None:
    if str(event.get("type") or "") != "messages":
        return None
    for message in event.get("messages") or []:
        if isinstance(message, dict) and message.get("type") == "assistant" \
                and message.get("content"):
            return message
    return None


def _message_text(message: dict) -> str:
    return "".join(block.get("text", "") for block in (message.get("content") or [])
                   if isinstance(block, dict) and block.get("type") == "text")


def _usage_of(message: dict) -> dict:
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    prompt = int(usage.get("input") or 0)
    completion = int(usage.get("output") or 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "reasoning_tokens": int(usage.get("reasoning") or 0),
            "context_limit": int(usage.get("contextLimit") or 0)}


def _reasoning_of(message: dict) -> str:
    """取 `reasoning` 块（思考内容）。

    ⚠ 实测 `free`（DeepSeek 4.1 Flash 12-14）**不产出思考内容**：content 里有
    `{type:"reasoning"}` 空块、`usage.reasoning` 恒为 0。上游结构预留了这条
    通道（`delta` 帧的 `part` 也可以是 `reasoning`），所以照常透传：有就发。
    """
    return "".join(str(block.get("text") or "") for block in (message.get("content") or [])
                   if isinstance(block, dict) and block.get("type") == "reasoning")


def _native_tool_of(message: dict) -> bool:
    """这一轮里上游是不是改去调它自己的原生工具了。

    实测：放开提示词时模型有概率不走 `<<<RELAY>>>`，而是触发云端 agent 的原生工具槽，
    结果 `content` 里只有一个 `{type:"tool", text:""}` 空块、正文全空 —— 这一轮
    等于白跑。调用方需要知道，好重试。
    """
    return any(isinstance(block, dict) and block.get("type") == "tool"
               for block in (message.get("content") or []))


def _chat_once(cookie: str, text: str, *, model: str, timeout: float,
               on_delta=None) -> dict:
    """跑一轮，不抛「空回复」错 —— 空的时候把原因带回去让 `chat()` 决定要不要重试。"""
    import websocket

    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("缺少会话 Cookie（网页通道需要 __Secure-freecode.session_token）")
    if not check_cookie(cookie):
        raise RuntimeError("会话 Cookie 已失效，请重新登录 freecode.sh")

    pieces = split_prompt(text)
    deadline = time.time() + max(30.0, float(timeout))
    outputs: list[str] = []
    reasons: list[str] = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    last_id = ""
    first_delta_at = 0.0
    native_tool = False

    with httpx.Client(base_url=endpoints.auth_origin(), headers=_headers(cookie),
                      timeout=60.0) as client:
        project_id, _ = _ensure_project(cookie, client)
        for index, piece in enumerate(pieces):
            # 每片用新的子对话，避免上下文越滚越大（与参考实现一致）
            ws = None
            for _try in range(2):
                chat_id = _reset_chat(cookie, project_id, client)
                ws = _open_socket(cookie, project_id, chat_id,
                                  deadline - time.time())
                if ws is not None:
                    break
                # 缓存的项目被上游清掉了：丢掉缓存、重建项目再来一次
                _drop_cached_project(cookie)
                project_id, _ = _ensure_project(cookie, client)
            if ws is None:
                raise RuntimeError("WebSocket 连不上：项目反复失效（上游 404）")
            streamed: list[str] = []
            streamed_reason: list[str] = []
            final_body = ""
            final_reason = ""
            try:
                response = client.post(
                    "/api/workspace/projects/%s/chats/%s/prompt?view=%s"
                    % (project_id, chat_id, uuid.uuid4()),
                    json={"plugins": EMPTY_PLUGINS, "text": piece,
                          "operationId": str(uuid.uuid4()), "fundedModel": model})
                if response.status_code >= 400:
                    raise RuntimeError("/prompt 被拒：HTTP %d %s"
                                       % (response.status_code, response.text[:200]))
                while time.time() < deadline:
                    try:
                        event = json.loads(ws.recv())
                    except Exception:  # noqa: BLE001 - 超时/关闭都按结束处理
                        break
                    # ① 增量帧：真流式就靠它（实测约 200ms 一帧）
                    if str(event.get("type") or "") == "delta":
                        part = str(event.get("part") or "text")
                        chunk = str(event.get("text") or "")
                        if not chunk:
                            continue
                        if not first_delta_at:
                            first_delta_at = time.time()
                        if part == "reasoning":
                            streamed_reason.append(chunk)
                        else:
                            streamed.append(chunk)
                        if on_delta is not None:
                            try:
                                on_delta(chunk, part)
                            except Exception:  # noqa: BLE001 - 回调不能拖垮主流程
                                pass
                        continue
                    # ② 快照帧：messages 里带 usage 的 assistant 才是这一轮的终点
                    message = _assistant_of(event)
                    if message is None:
                        continue
                    body = _message_text(message)
                    reason = _reasoning_of(message)
                    if body:
                        final_body = body
                    if reason:
                        final_reason = reason
                    if _native_tool_of(message):
                        native_tool = True
                    usage = _usage_of(message)
                    # 中途的 messages 帧可能只带空块（tool(0)/reasoning(0)/text(0)），
                    # 只有出现**非零 output** 才算真正结束。
                    if usage.get("completion_tokens"):
                        last_id = str(message.get("id") or "")
                        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                            usage_total[key] += usage.get(key, 0)
                        usage_total["reasoning_tokens"] = (
                            usage_total.get("reasoning_tokens", 0)
                            + usage.get("reasoning_tokens", 0))
                        break
            finally:
                try:
                    ws.close()
                except Exception:  # noqa: BLE001
                    pass
            # 收尾：优先用快照全文（更完整），没有再退回增量累积
            body = final_body or "".join(streamed)
            if body:
                outputs.append(body)
            reason = final_reason or "".join(streamed_reason)
            if reason:
                reasons.append(reason)
            if index + 1 < len(pieces):
                continue

    text_out = "\n".join(outputs).strip()
    return {"text": text_out, "reasoning": "\n".join(filter(None, reasons)),
            "usage": usage_total, "message_id": last_id,
            "chunks": len(pieces), "first_delta_at": first_delta_at,
            "native_tool": native_tool}


def chat(cookie: str, text: str, *, model: str = "free",
         timeout: float = DEFAULT_TIMEOUT, on_delta=None,
         retries: int = 1) -> dict:
    """发一句话，等完整回复。

    `on_delta(chunk, part)` 在**每个增量帧**到来时被调用（实测约 200ms 一帧，
    `part` 是 `"text"` 或 `"reasoning"`）—— 网关用它做真 SSE 流式，
    首字能比「等完整回复」早 5~10 秒。

    上游偶尔会改去调它自己的原生工具（这一轮空回），这时自动重试一次。

    返回 `{text, reasoning, usage, message_id, chunks, first_delta_at}`。
    """
    result: dict = {}
    for attempt in range(max(0, int(retries)) + 1):
        result = _chat_once(cookie, text, model=model, timeout=timeout,
                            on_delta=on_delta)
        if result.get("text"):
            return result
        if not result.get("native_tool"):
            break
        logger.warning("FreeCode 上游改去调原生工具（这一轮空回），重试第 %d 次",
                       attempt + 1)
    if not result.get("text"):
        hint = ("上游尝试了它自己的原生工具，未走纯文本中继（本轮空回）。"
                if result.get("native_tool") else "上游受理了 prompt，但没等到回复内容")
        raise RuntimeError(hint)
    return result
