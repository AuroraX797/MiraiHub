# -*- coding: utf-8 -*-
"""千问办公会员领取状态机（中文阶段，持久化到 JSON，重启不丢）。

阶段（phase -> 中文 label）：
  checking         正在检查
  activating       正在激活（阿里云绑定）
  waiting_bind_code 等待阿里云绑定验证码
  filling          正在填表
  submitting       提交中
  waiting_benefit  等待权益下派中
  completed        已完成（权益已到账）
  already          已领取（无需重复）
  failed           领取失败
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from admin.platform.qwenwork.services.referral_evidence import EVIDENCE_DIR

STORE = EVIDENCE_DIR / "claim-status.json"
_LOCK = threading.Lock()

PHASE_LABELS: dict[str, str] = {
    "checking": "正在检查",
    "activating": "正在激活",
    "waiting_bind_code": "等待阿里云绑定验证码",
    "filling": "正在填表",
    "submitting": "提交中",
    "waiting_benefit": "等待权益下派中",
    "completed": "已完成",
    "already": "已领取（无需重复）",
    "failed": "领取失败",
}


def _load() -> dict[str, dict[str, Any]]:
    if not STORE.exists():
        return {}
    try:
        data = json.loads(STORE.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(data: dict[str, dict[str, Any]]) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STORE)


def set_phase(uid: str, phase: str, *, message: str = "", account_id: int = 0,
              **extra: Any) -> dict[str, Any]:
    uid = str(uid or "")
    now = int(time.time())
    with _LOCK:
        data = _load()
        row = dict(data.get(uid) or {})
        if not row.get("started_at"):
            row["started_at"] = now
        row.update({
            "uid": uid,
            "account_id": account_id or row.get("account_id") or 0,
            "phase": phase,
            "label": PHASE_LABELS.get(phase, phase),
            "message": message,
            "updated_at": now,
            "updated_at_text": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        })
        if extra:
            for k, v in extra.items():
                if v is not None:
                    row[k] = v
        data[uid] = row
        _save(data)
    return row


def get(uid: str) -> dict[str, Any] | None:
    key = str(uid or "")
    with _LOCK:
        row = _load().get(key)
    return dict(row) if row else None


def get_by_account(account_id: int) -> dict[str, Any] | None:
    target = int(account_id or 0)
    with _LOCK:
        for row in _load().values():
            if int(row.get("account_id") or 0) == target:
                return dict(row)
    return None


def all_statuses() -> list[dict[str, Any]]:
    with _LOCK:
        rows = list(_load().values())
    return sorted(rows, key=lambda r: int(r.get("updated_at") or 0), reverse=True)
