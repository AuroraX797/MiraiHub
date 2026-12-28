# -*- coding: utf-8 -*-
"""FreeCode 账号卡片上的「昵称 / 邮箱 / 套餐 / 套餐到期 / 续签状态」。

## 原来是什么样

入库只存凭证，`accounts.name` 永远是占位名 `FreeCode`，列表里就一行
`FreeCode  fc:****b6dc` —— 几十个号分不清谁是谁。其实上游
`/workspace/bootstrap` 早就有 `name` / `email` / `tier` / `expiresAt`，
控制台也早就在读 `plan` / `plan_expires_at` / `email`，只是这边没填。

这个文件钉三件事：

1. `public_view` 必须把这些字段带出去（列表与详情抽屉都靠它）；
2. 上游昵称只覆盖**默认名**，用户自己改过的名字不许被动；
3. 套餐到期是**上游给的**时间，缺了就留空 —— 不许本地编一个。
"""
from __future__ import annotations

import json
import types

from admin.platform.freecode import platform_gateway as pg
from admin.platform.freecode.services import accounts as fa

PROFILE = {"id": "408245c7-c723-4914-93f5-86650ee6b6dc", "name": "李凡",
           "email": "lifan200436@gmail.com", "tier": "free",
           "expiresAt": "2026-12-28T03:55:28.000Z"}


def _account(name="FreeCode", credential=None):
    return types.SimpleNamespace(
        id=653, platform="freecode", name=name, uid="fc:408245c7-c723-4914-93f5-86650ee6b6dc",
        status="active", auth_json=json.dumps(credential or {}, ensure_ascii=False),
        last_used_at=None, last_err_msg="", balance_total=0, balance_remain=0,
        credit_multiplier=None, balance_synced_at=None, credits_synced_at=None,
        cool_until=None, breaker_until=None, err_count=0, tags="")


class _DB:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def test_public_view_exposes_nickname_plan_and_expiry():
    account = _account(credential={
        "access_token": "at", "expires_at": 9999999999,
        "profile": PROFILE, "profile_at": 1798427400})
    view = pg.public_view(account)
    assert view["nickname"] == "李凡"
    assert view["email"] == "lifan200436@gmail.com"
    assert view["plan"] == "free"
    assert view["plan_expires_at"] == "2026-12-28T03:55:28.000Z"
    assert view["token_ok"] is True and view["refresh_dead"] is False
    assert view["profile_at"] == 1798427400


def test_public_view_leaves_missing_plan_empty():
    """上游没给就不编（宁缺勿假）。"""
    view = pg.public_view(_account(credential={"access_token": "at"}))
    assert view["plan"] == "" and view["plan_expires_at"] == ""
    assert view["nickname"] == "" and view["email"] == ""


def test_rename_uses_upstream_nickname_for_default_names():
    for default in ("", "FreeCode", "FreeCode（本机）"):
        account = _account(name=default)
        db = _DB()
        assert fa.rename_from_profile(db, account, PROFILE) == "李凡"
        assert account.name == "李凡"
        assert db.commits == 1


def test_rename_falls_back_to_email_local_part():
    account = _account(name="FreeCode")
    fa.rename_from_profile(_DB(), account, {"email": "someone@example.com"})
    assert account.name == "someone"


def test_rename_never_touches_a_user_chosen_name():
    """用户自己改的名字（哪怕改成了别的）不许被上游覆盖。"""
    account = _account(name="我的主号")
    db = _DB()
    assert fa.rename_from_profile(db, account, PROFILE) == "我的主号"
    assert account.name == "我的主号"
    assert db.commits == 0


def test_sync_profile_persists_and_renames(monkeypatch):
    saved = {}
    monkeypatch.setattr(fa.client, "account_bootstrap",
                        lambda token, jwk, **kw: dict(PROFILE))
    monkeypatch.setattr(fa, "save", lambda db, account, data: saved.update(data))
    account = _account(credential={"access_token": "at", "dpop_jwk": {"kty": "EC"}})
    out = fa.sync_profile(_DB(), account)
    assert out["name"] == "李凡"
    assert saved["profile"]["tier"] == "free"
    assert saved["profile_at"] > 0
    assert account.name == "李凡"


def test_sync_profile_swallows_upstream_failures(monkeypatch):
    def boom(*a, **kw):
        raise fa.client.UpstreamError("bootstrap 挂了", status=502)

    monkeypatch.setattr(fa.client, "account_bootstrap", boom)
    account = _account(credential={"access_token": "at"})
    assert fa.sync_profile(_DB(), account) == {}
    assert account.name == "FreeCode", "拉不到资料时不许把名字清空"


def test_sync_profile_noop_without_token(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(fa.client, "account_bootstrap",
                        lambda *a, **kw: called.__setitem__("n", called["n"] + 1))
    assert fa.sync_profile(_DB(), _account(credential={})) == {}
    assert called["n"] == 0
