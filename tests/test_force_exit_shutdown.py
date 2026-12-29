"""强制退出契约：stop/restart 不等业务租约与卡死线程，收到指令后立刻退出。"""
from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.helpers.managed_imports import managed_imports

import admin.lifecycle_control as control  # noqa: E402
import admin.managed_worker as managed_worker  # noqa: E402
from admin.lifecycle import Lifecycle  # noqa: E402


async def _app(scope, receive, send):
    raise AssertionError("ASGI app must not run in unit tests")


class _Server:
    def __init__(self):
        self._should_exit = False
        self.force_exit = False
        self.exit_requested = asyncio.Event()
        self.started = asyncio.Event()
        self.writes = []

    @property
    def should_exit(self):
        return self._should_exit

    @should_exit.setter
    def should_exit(self, value):
        self.writes.append(value)
        self._should_exit = value
        if value:
            self.exit_requested.set()

    async def serve(self):
        self.started.set()
        await self.exit_requested.wait()


class ForceExitUnitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lifecycle = Lifecycle()
        self.lifecycle.reset(instance_id="inst-force")
        self.lifecycle.mark_ready()
        self.runner = managed_worker.ManagedWorker(
            _app, host="127.0.0.1", port=0, lifecycle=self.lifecycle,
            instance_id="inst-force", supervised=True)
        self.runner.server = _Server()
        self.runner._loop = asyncio.get_running_loop()
        self.local = control.LocalControl(
            self.lifecycle, instance_id="inst-force", can_restart=True,
            on_sealed=self.runner._on_sealed, on_force=self.runner._on_force,
            on_resume=self.runner._on_resume)
        self.local.attach_loop(self.runner._loop)
        self.runner.local = self.local

    async def asyncTearDown(self):
        self.runner._retire_drain(self.runner._drain_context)
        for task in tuple(self.runner._drain_tasks):
            task.cancel()
        tasks = tuple(self.runner._drain_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.local._cancel_hold_lease()

    async def test_stop_ignores_held_job_lease_and_exits_immediately(self):
        lease = self.lifecycle.try_admit("job")
        self.assertIsNotNone(lease)
        wait_empty = mock.AsyncMock(side_effect=AssertionError("must not wait_empty"))
        self.lifecycle.wait_empty = wait_empty
        gate_wait = mock.AsyncMock(side_effect=AssertionError("must not wait gate without arm"))
        self.local.wait_response_gate = gate_wait

        started = time.monotonic()
        self.assertTrue(self.local.begin("stop", "stop-force-1")["ok"])
        await asyncio.wait_for(self.runner.server.exit_requested.wait(), 2.0)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        self.assertTrue(self.runner.server.force_exit)
        self.assertEqual(self.runner.server.writes, [True])
        self.assertEqual(self.runner._exit_code(), 0)
        self.assertEqual(self.runner.config.timeout_graceful_shutdown, 0)
        wait_empty.assert_not_awaited()

    async def test_restart_waits_only_for_response_gate_then_forces_exit(self):
        self.local.arm_response_gate("restart-force-1", "inst-force")
        self.assertTrue(self.local.begin("restart", "restart-force-1")["ok"])
        await asyncio.sleep(0.1)
        self.assertFalse(self.runner.server.should_exit)
        self.local.release_response_gate(sent=True)
        await asyncio.wait_for(self.runner.server.exit_requested.wait(), 2.0)
        self.assertTrue(self.runner.server.force_exit)
        self.assertEqual(self.runner._exit_code(), 75)

    async def test_upgrade_hold_still_allows_resume_without_exiting(self):
        self.assertTrue(self.local.begin("upgrade_hold", "hold-1")["ok"])
        await asyncio.sleep(0.05)
        self.assertFalse(self.runner.server.should_exit)
        self.assertTrue(self.local.resume("hold-1", "inst-force")["ok"])
        self.assertFalse(self.runner.server.should_exit)


class ForceExitRealProcessTests(unittest.TestCase):
    """子进程里真的卡死一个线程池线程并持有后台租约，验证收到 stop 后秒退。"""

    def test_real_serve_exits_despite_stuck_executor_thread_and_job_lease(self):
        child_code = r'''
import asyncio, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, sys.argv[1])
port = int(sys.argv[2])
control_dir = Path(sys.argv[3])

from admin.jobs import managed_worker
from admin.lifecycle import get_lifecycle
from admin.runtime import lifecycle_control as control

lifecycle = get_lifecycle()
lifecycle.reset(instance_id="force-e2e")
lifecycle.mark_ready()

# 模拟星驰启动补跑：后台任务租约一直不归还 + 默认线程池线程卡在 30 秒阻塞里
lease = lifecycle.try_admit("job")
executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="wb-blocking")
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
loop.set_default_executor(executor)
executor.submit(time.sleep, 30)
time.sleep(0.2)
loop.close()

# 最小 ASGI 应用，模拟 lifespan shutdown 里挂 15 秒等待的旧行为已去掉
async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            msg = await receive()
            if msg["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif msg["type"] == "lifespan.shutdown":
                lifecycle.mark_stopped()
                await send({"type": "lifespan.shutdown.complete"})
                return
        return
    if scope["type"] == "http":
        if scope["path"] == "/api/app/ready":
            body = b'{"ready": true}'
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

code = managed_worker.serve(
    app, host="127.0.0.1", port=port, lifecycle=lifecycle,
    control_dir=control_dir, instance_id="force-e2e",
    authkey=bytes.fromhex(os.environ[control.AUTHKEY_ENV]),
    supervised=True, log_level="warning", access_log=False,
    loop="asyncio", http="h11", ws="none",
)
sys.exit(code)
'''
        free = subprocess.run(
            [sys.executable, "-c",
             "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1]); s.close()"],
            capture_output=True, text=True, check=True)
        port = int(free.stdout.strip())
        with tempfile.TemporaryDirectory(prefix="mh-force-exit-") as tmp:
            env = dict(os.environ)
            env.update(control.prepare_control_secrets(Path(tmp), instance_id="force-e2e", supervised=True))
            env["APP_ENV"] = "dev"
            # 确保 PATH/编码正常，子进程输出落到文件以便失败时诊断
            log_path = Path(tmp) / "child.log"
            started = time.monotonic()
            with log_path.open("w", encoding="utf-8") as logf:
                proc = subprocess.Popen(
                    [sys.executable, "-c", child_code, str(ROOT), str(port), tmp],
                    cwd=str(ROOT), env=env, stdout=logf, stderr=subprocess.STDOUT)
            try:
                owner = control.WorkerOwner(
                    Path(tmp), bytes.fromhex(env[control.AUTHKEY_ENV]),
                    timeout=1.5, popen=proc)
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    st = owner.status()
                    if st.get("phase") == "ready":
                        break
                    if proc.poll() is not None:
                        self.fail("子进程提前退出 code=%s\n%s" % (proc.returncode, log_path.read_text(encoding="utf-8", errors="replace")))
                    time.sleep(0.1)
                else:
                    self.fail("子进程未 ready\n" + log_path.read_text(encoding="utf-8", errors="replace"))

                t0 = time.monotonic()
                receipt = owner.begin("stop", "stop-" + secrets.token_hex(6))
                self.assertTrue(receipt.get("ok"), receipt)
                code = proc.wait(timeout=6.0)
                elapsed = time.monotonic() - t0
                self.assertEqual(code, 0, log_path.read_text(encoding="utf-8", errors="replace"))
                self.assertLess(elapsed, 4.0, "停止耗时 %.2fs，仍在等待后台任务或卡死线程" % elapsed)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
