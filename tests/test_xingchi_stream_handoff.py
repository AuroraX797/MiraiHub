"""Synthetic Responses streams under the real gateway, with isolated lease storage."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
import json
import threading

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.helpers.xingchi_protocol import gateway as protocol
from tests.test_xingchi_lease_integration import h, native_lease_modules  # noqa: F401
from tests.test_xingchi_sse_terminal import objects


CREATED = lease.wire({"type": "response.created", "response": {"output": []}})
ITEM = {"type": "message", "id": "synthetic-message", "role": "assistant", "content": []}
ADDED = lease.wire({"type": "response.output_item.added", "output_index": 0, "item": ITEM})
FINAL = dict(ITEM, content=[{"type": "output_text", "text": "hello"}])
DONE = lease.wire({"type": "response.output_item.done", "output_index": 0, "item": FINAL},
                  lease.event(output=[FINAL]))
LOOP = lease.wire({"type": "error", "error": {"code": "upstream_loop"}})


def delta(text):
    return lease.wire({"type": "response.output_text.delta", "item_id": ITEM["id"],
                       "output_index": 0, "content_index": 0, "delta": text})


@pytest.fixture
def gated(h):
    h.mp.setattr(lease.gw, "_resolve_egress", lambda _account: ("", 0))
    h.mp.setenv("XINGCHI_FIRST_BYTE_SECONDS", "10")
    h.mp.setenv("XINGCHI_CONTENT_GATE_SECONDS", "10")
    h.mp.setenv("XINGCHI_FIRST_EVENT_GUARD_SECONDS", "2")
    return h


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("gate", ["content", "byte", "off"])
def test_first_text_precedes_next_read(gated, mode, gate):
    if gate == "off":
        gated.mp.setenv("XINGCHI_FIRST_BYTE_SECONDS", "0")
    if gate == "byte":
        gated.mp.setenv("XINGCHI_CONTENT_GATE_SECONDS", "0")
    source = lease.Source(CREATED, ADDED, delta(""), delta("hello"), DONE,
                          AssertionError("read after terminal"))

    async def check():
        response = await gated.forward(source, stream=True, mode=mode)
        seen = []
        async for chunk in response.body_iterator:
            for event in objects(chunk):
                if mode == "chat":
                    text = event["choices"][0]["delta"].get("content")
                else:
                    text = event.get("delta")
                if text:
                    seen.append((text, source.read_calls))
        assert seen == [("hello", 4)]
        assert source.read_calls == 5
        assert source.close_calls == len(gated.opens) == len(gated.bill_calls) == 1

    gated.run(check())


class HeldRead(lease.Source):
    """Second read cannot finish until explicitly released or the source closes."""

    def __init__(self, *tail):
        super().__init__(CREATED, *tail)
        self.waiting = threading.Event()
        self.busy = threading.Lock()
        self.overlap = False

    def read1(self, size):
        if not self.busy.acquire(blocking=False):
            self.overlap = True
            return b""
        try:
            if self.read_calls == 1:
                self.waiting.set()
                assert self.read_continue.wait(5), "fixture timed out"
            return super().read1(size)
        finally:
            self.busy.release()


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("partial", [True, False])
def test_late_read_after_created_belongs_to_original_consumer(gated, stream, partial):
    gated.mp.setenv("XINGCHI_FIRST_EVENT_GUARD_SECONDS", "0.02")
    answer = delta("hello") + DONE
    source = HeldRead(IncompleteRead(answer) if partial else answer, AssertionError("late read"))

    async def check():
        task = asyncio.create_task(gated.forward(source, stream=stream))
        try:
            await lease.wait_until(source.waiting.is_set)
            if stream:
                response = await asyncio.wait_for(task, 3)
                first = await anext(response.body_iterator)
                assert first == CREATED
            else:
                await asyncio.sleep(0.06)
                assert not task.done()
        finally:
            source.read_continue.set()
        if stream:
            data = first + await lease.consume(response)
            assert data.count(b"response.output_text.delta") == 1
            assert data.count(b"response.completed") == 1
            assert b"response.failed" not in data
        else:
            response = await task
            assert json.loads(response.body)["output"] == [FINAL]
        assert not source.overlap and source.read_calls == 2
        assert source.close_calls == len(gated.opens) == len(gated.bill_calls) == 1
        assert gated.bill_calls[0]["usage"]["total_tokens"] == 10

    gated.run(check())


@pytest.mark.parametrize("as_json", [True, False])
def test_nonstream_keeps_prefetched_bytes(gated, as_json):
    final = lease.event(output=[FINAL])
    raw = json.dumps(final["response"]).encode() if as_json else lease.wire(final)
    source = lease.Source(raw[:7], raw[7:], b"" if as_json else AssertionError("late read"))
    response = gated.run(gated.forward(source))
    assert response.status_code == 200
    assert json.loads(response.body) == final["response"]
    assert source.close_calls == len(gated.opens) == len(gated.bill_calls) == 1


@pytest.mark.parametrize("during", ["initial", "grace", "relay"])
def test_cancel_interrupts_owned_read_without_opening_another(gated, during):
    source = HeldRead(delta("hello"), DONE)
    if during == "initial":
        source.block_read = True
    if during == "relay":
        gated.mp.setenv("XINGCHI_FIRST_EVENT_GUARD_SECONDS", "0.02")

    async def check():
        task = asyncio.create_task(gated.forward(source, stream=True))
        await lease.wait_until(source.read_entered.is_set if during == "initial" else source.waiting.is_set)
        if during == "relay":
            response = await asyncio.wait_for(task, 3)
            assert await anext(response.body_iterator) == CREATED
            task = asyncio.create_task(anext(response.body_iterator))
            await asyncio.sleep(0)
        await lease.cancel(task)
        assert not source.overlap and source.close_calls == len(gated.opens) == 1

    gated.run(check())


@pytest.mark.parametrize("byte_only", [True, False])
def test_timeout_does_not_resubmit_accepted_request(gated, byte_only):
    gated.reset_pool([{}, {}])
    if byte_only:
        source = lease.Source(block_read=True)
        gated.mp.setattr(lease.gw, "first_byte_seconds", lambda: 0.05)
        gated.mp.setattr(lease.gw, "content_gate_seconds", lambda: 0)
    else:
        source = HeldRead()
        source.chunks[0] = b": heartbeat\n\ndata: \n\n"
        gated.mp.setattr(lease.gw, "content_gate_seconds", lambda: 0.05)
    gated.transport = lambda *args, **kwargs: source
    response = gated.run(gated.forward(stream=True))
    assert response.status_code == 504
    assert json.loads(response.body)["error"]["code"] == "upstream_content_timeout"
    assert len(gated.opens) == source.close_calls == 1


@pytest.mark.parametrize("body", [{"background": True}, {"tools": [{"type": "web_search"}]}])
def test_side_effect_request_never_replays_first_failure(gated, body):
    gated.reset_pool([{}, {}])
    source = lease.Source(CREATED, LOOP)
    gated.transport = lambda *a, **kw: source

    async def check():
        response = await gated.forward(stream=True, body=body)
        assert b"upstream_loop" in await lease.consume(response)
        assert source.close_calls == len(gated.opens) == 1

    gated.run(check())


@pytest.mark.parametrize("mode", ["chat", "responses"])
def test_error_after_empty_message_is_a_single_terminal(gated, mode):
    error = lease.wire({"type": "error", "error": {"code": "invalid_request_error"}})
    source = lease.Source(CREATED + ADDED, error, AssertionError("late read"))

    async def check():
        response = await gated.forward(source, stream=True, mode=mode)
        data = await lease.consume(response)
        assert data.count(b"invalid_request_error") == 1
        assert b"upstream_incomplete_stream" not in data
        assert source.read_calls == 2 and source.close_calls == len(gated.opens) == 1
        assert gated.bill_calls[0]["kwargs"]["error"] == "invalid_request_error"

    gated.run(check())


@pytest.mark.parametrize("stream", [True, False])
def test_chat_placeholder_does_not_renumber_interleaved_message(gated, stream):
    placeholder = dict(ITEM, content=[{"type": "output_text", "text": "\u200b"}])
    item = dict(ITEM, id="synthetic-other")
    final = dict(FINAL, id=item["id"])
    source = lease.Source(ADDED, delta("\u200b"), lease.wire(
        {"type": "response.output_item.added", "item": item, "output_index": 1},
        {"type": "response.output_text.delta", "delta": "hello", "item_id": item["id"], "output_index": 1},
        {"type": "response.output_item.done", "item": placeholder, "output_index": 0},
        {"type": "response.output_item.done", "item": final, "output_index": 1},
        lease.event(output=[placeholder, final])))

    async def check():
        response = await gated.forward(source, stream=stream, mode="chat")
        assert response.status_code == 200
        if stream:
            data = await lease.consume(response)
            assert b"upstream_protocol_error" not in data and data.count(b"data: [DONE]") == 1
            text = "".join(choice["delta"].get("content", "") for event in objects(data)
                           for choice in event.get("choices", []))
        else:
            text = json.loads(response.body)["choices"][0]["message"]["content"]
        assert text == "hello"
        assert source.close_calls == len(gated.opens) == len(gated.bill_calls) == 1

    gated.run(check())


@pytest.mark.parametrize("prior", [
    b'data: {"type":"response.output_text.delta",\r\ndata: "delta":"visible"}\r\n\r\n',
    lease.wire({"type": "response.custom_tool_call_input.delta", "delta": "input"}),
    lease.wire({"type": "response.web_search_call.in_progress"}),
    lease.wire({"type": "response.output_text.done", "text": "sent"}),
    lease.wire({"type": "response.created", "response": {"output": [FINAL]}}),
    lease.wire({"type": "response.cancelled", "response": {"status": "cancelled"}}),
    lease.wire({"type": "response.future_event"}),
    b"data: invalid\n\n",
])
def test_failure_after_progress_or_ambiguous_event_is_not_replayable(prior):
    assert protocol._first_event_recovery_kind(CREATED + prior + LOOP) == ("", "")


def test_only_complete_failures_after_empty_frames_are_replayable():
    prefix = b": ping\r\r" + CREATED + ADDED + delta("")
    assert protocol._first_event_recovery_kind(prefix + LOOP[:-1]) == ("", "")
    assert protocol._first_event_recovery_kind(prefix + LOOP) == ("loop", "upstream_loop")
    assert protocol._first_event_recovery_kind(lease.wire(
        lease.event("failed", error={"code": "upstream_loop"}, output=[FINAL]))) == ("", "")


def test_fragmented_prefix_preserves_wire_and_stops_at_the_first_real_delta(monkeypatch):
    monkeypatch.setenv("XINGCHI_CONTENT_GATE_SECONDS", "10")
    monkeypatch.setenv("XINGCHI_FIRST_EVENT_GUARD_SECONDS", "2")
    prelude = b": keepalive\r\n\r\n" + CREATED + ADDED + delta("")
    first = 'id: 1\r\ndata: {"type":"response.output_text.delta",\r\ndata: "output_index":0,"delta":"字"}\r\n\r\n'.encode()
    index = first.index("字".encode())
    source = lease.Source(prelude, first[:index + 1], first[index + 1:-2], first[-2:],
                          lease.wire(lease.event()), AssertionError("read after terminal"))

    async def check():
        prefix, read = await protocol._peek_first_content(source)
        assert prefix == prelude + first and read is None and source.read_calls == 4
        relay = protocol._relay(source, mode="responses", model="test", prefetch=prefix)
        raw = b"".join([chunk async for chunk in relay])
        assert raw == prefix + lease.wire(lease.event())
        assert source.read_calls == 5 and source.close_calls == 1

    asyncio.run(check())


def test_read_only_fallback_never_waits_for_a_full_block():
    class ReadOnly:
        def read(self, size):
            assert size == 1
            return b"x"

    assert protocol._read_upstream_chunk(ReadOnly()) == b"x"


def test_timeout_closes_source_even_when_all_read_workers_are_busy(gated):
    source = lease.Source(block_read=True)
    gated.mp.setattr(lease.gw, "content_gate_seconds", lambda: 0.1)

    async def check():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        task = asyncio.create_task(gated.forward(source, stream=True))
        try:
            await lease.wait_until(source.read_entered.is_set)
            await lease.wait_until(source.close_entered.is_set, timeout=2)
            assert (await task).status_code == 504
        finally:
            source.read_continue.set()
            await task
        assert len(gated.opens) == source.close_calls == 1

    gated.run(check())
