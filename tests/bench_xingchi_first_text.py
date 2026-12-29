"""Offline first-visible-text benchmark. Run with python -B tests/bench_xingchi_first_text.py.

Measure through the actual content gate and relay. The synthetic feed splits a
UTF-8 character and delays item completion. No HTTP server or model is involved.
"""
import asyncio
import json
import os
from pathlib import Path
import statistics
import sys
import time


def wire(event):
    return b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n"


def frames():
    item = dict(id="msg_demo", type="message", role="assistant", status="in_progress", content=[])
    header = dict(type="response.output_item.added", item=item, output_index=0)
    delta = dict(type="response.output_text.delta", item_id=item["id"], output_index=0, content_index=0)
    final = dict(item, status="completed", content=[dict(type="output_text", text="你好")])
    done = dict(type="response.output_item.done", item=final, output_index=0)
    end = dict(type="response.completed", response=dict(id="resp_demo", status="completed", output=[final]))
    first = wire(dict(delta, delta="你"))
    split = first.index("你".encode()) + 1
    return [(0, b": heartbeat\n\n" + wire(header)), (10, first[:split]), (20, first[split:]),
            (80, wire(dict(delta, delta="好"))), (140, wire(done)), (150, wire(end))]


class Feed:
    def __init__(self):
        self.events = iter(frames())
        self.start = time.perf_counter()

    def elapsed(self):
        return (time.perf_counter() - self.start) * 1000

    def read1(self, size):
        at, raw = next(self.events, (0, b""))
        delay = (at - self.elapsed()) / 1000
        if delay > 0:
            time.sleep(delay)
        return raw

    def close(self):
        pass


async def run(gateway, mode):
    feed, state = Feed(), {}
    result = await gateway._peek_first_content(feed)
    # Both return types are accepted so this file also runs on the original gateway.
    prefetch, pending = result if isinstance(result, tuple) else (result, None)
    if prefetch is None:
        raise AssertionError("synthetic feed timed out")
    kwargs = {"pending_read": pending} if pending is not None else {}
    visible, parts, data = None, [], b""
    async for chunk in gateway._relay(feed, mode=mode, model="synthetic",
                                      response_state=state, prefetch=prefetch, **kwargs):
        arrived = feed.elapsed()
        data += chunk
        while b"\n\n" in data:
            event, data = data.split(b"\n\n", 1)
            for line in event.splitlines():
                if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                    continue
                obj = json.loads(line[5:])
                if mode == "chat":
                    part = "".join(c["delta"].get("content", "") for c in obj.get("choices", []))
                else:
                    part = obj.get("delta", "") if obj.get("type") == "response.output_text.delta" else ""
                if visible is None and part.replace("\u200b", "").strip():
                    visible = arrived
                parts.append(part)
    if "".join(parts) != "你好" or state.get("status") != "completed" or visible is None or visible < 20:
        raise AssertionError("incomplete or duplicated visible content")
    return visible


async def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(PYTHON_DOTENV_DISABLED="1", ADMIN_DATABASE_URL="sqlite:///:memory:",
                      XINGCHI_CONTENT_GATE_SECONDS="60", XINGCHI_FIRST_EVENT_GUARD_SECONDS="2")
    from tests.helpers.xingchi_protocol import gateway
    print("Synthetic schedule in ms: first text 20, item done 140, terminal 150")
    for mode in ("responses", "chat"):
        await run(gateway, mode)
        samples = [await run(gateway, mode) for _ in range(9)]
        print(f"{mode} median first visible text {statistics.median(samples):.1f} ms, n={len(samples)}")


if __name__ == "__main__":
    asyncio.run(main())
