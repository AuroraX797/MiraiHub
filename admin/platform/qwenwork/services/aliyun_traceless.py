# -*- coding: utf-8 -*-
"""千问办公阿里云 Captcha V3 无痕票据获取（纯 Node VM 跑官方 SDK，无任何浏览器）。

原理：
  官方前端加载 `AliyunCaptcha.js` 后调用 `initAliyunCaptcha({SceneId:'15rnl2f3', ...})`
  并触发 `startTracelessVerification()`。服务端 `InitCaptchaV3` 判定为 `TRACELESS`
  时直接下发无痕结果，`success` 回调返回 `base64({certifyId, sceneId, isSign, securityToken})`。
  本模块在 Node `vm` 沙箱中补齐浏览器指纹/DOM/Worker PoW 环境运行官方 SDK，通过
  子进程 stdout 返回 JSON 票据。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


class TracelessCaptchaError(RuntimeError):
    pass


def _runner_dir() -> Path:
    here = Path(__file__).resolve().parent / "captcha_node"
    if (here / "runner.js").is_file():
        return here
    # PyInstaller onedir fallback: datas placed at _internal/qwenwork_captcha_node
    meipass = getattr(__import__("sys"), "_MEIPASS", None)
    if meipass:
        alt = Path(meipass) / "qwenwork_captcha_node"
        if (alt / "runner.js").is_file():
            return alt
    return here


def _node_bin() -> str:
    # 1. PATH
    found = shutil.which("node") or shutil.which("node.exe")
    if found:
        return found
    # 2. Desktop private runtime (desktop/runtime.py)
    try:
        if os.getenv("WORKBUDDY_DESKTOP") == "1":
            from desktop.common import data_dir
            from desktop.runtime import node_executable
            exe = node_executable(data_dir())
            if Path(exe).is_file():
                return str(exe)
    except Exception:
        pass
    raise TracelessCaptchaError("未找到 Node 运行时，无法获取纯协议人机验证票据")


def mint_traceless_token(timeout_s: float = 35.0) -> str:
    runner_dir = _runner_dir()
    runner = runner_dir / "runner.js"
    if not runner.is_file():
        raise TracelessCaptchaError("缺少纯协议验证码运行脚本 runner.js")
    env = dict(os.environ)
    env["MIRAI_CAPTCHA_TIMEOUT_MS"] = str(int(min(timeout_s - 3, 28) * 1000))
    try:
        proc = subprocess.run(
            [_node_bin(), str(runner)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
            cwd=str(runner_dir),
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise TracelessCaptchaError("无痕人机验证超时") from exc
    out = (proc.stdout or "").strip().splitlines()
    for line in reversed(out):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            token = str(data.get("token") or "")
            if data.get("ok") and token:
                return token
            raise TracelessCaptchaError("无痕人机验证失败：" + str(data.get("error") or "")[:120])
    raise TracelessCaptchaError("无痕人机验证无返回（exit=%s）" % proc.returncode)
