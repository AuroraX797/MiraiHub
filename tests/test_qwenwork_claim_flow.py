# -*- coding: utf-8 -*-
"""千问办公：自动领取状态机 / 阿里云绑定纯协议离线单测（不联网、不连库）。

覆盖：
  1. claim_state 中文阶段持久化 + 读取；
  2. run_auto_claim：已领取 → already；未领取且未绑定阿里云 → waiting_bind_code；
  3. 未领取且已绑定 → 调 run_flow（mock）→ completed；
  4. 缺少 web_token → failed（不静默假装成功）；
  5. aliyun_bind.ensure_authorized：已授权直接返回；未授权无验证码回调抛 need_bind_code；
  6. phone_protocol.phone_verify_and_oauth：mock verify 返回 token + OAuth 凭证。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from admin.platform.qwenwork.services import (  # noqa: E402
    aliyun_bind, auto_claim, claim_state, phone_protocol, referral, referral_phone,
)

_passed = 0
_failed: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    global _passed
    if ok:
        _passed += 1
        print("  [ok] %s" % label)
    else:
        _failed.append(label if not detail else "%s -> %s" % (label, detail))
        print("  [FAIL] %s%s" % (label, (" -> " + detail) if detail else ""))


def _tmp_store():
    d = tempfile.mkdtemp(prefix="qwen-claim-")
    claim_state.STORE = Path(d) / "claim-status.json"
    return claim_state.STORE


def test_claim_state_file() -> None:
    print("\n① claim_state 中文阶段持久化")
    path = _tmp_store()
    row = claim_state.set_phase("uid-1", "filling", account_id=7, message="正在准备店铺资料")
    check("写入后文件存在", path.exists())
    check("中文 label 正确", row["label"] == "正在填表" and row["phase"] == "filling")
    got = claim_state.get("uid-1")
    check("按 uid 读回", got is not None and got["message"] == "正在准备店铺资料")
    by_acc = claim_state.get_by_account(7)
    check("按 account_id 读回", by_acc is not None and by_acc["uid"] == "uid-1")
    all_rows = claim_state.all_statuses()
    check("all_statuses 返回列表", len(all_rows) == 1)
    # 文件重读（模拟重启）
    raw = json.loads(path.read_text("utf-8"))
    check("落盘 JSON 含中文阶段", raw["uid-1"]["label"] == "正在填表")


class _FakeAccount:
    def __init__(self, uid="uid-a", account_id=1):
        self.uid = uid
        self.id = account_id
        self.name = "测试号"


def _patch_env(monkeypatch_accounts, creds):
    """把 get_account / credentials_of 换成假的，避免连库。"""
    monkeypatch_accounts.get_account = lambda db, aid: _FakeAccount()
    monkeypatch_accounts.credentials_of = lambda acc: dict(creds)


def test_auto_claim_paths() -> None:
    print("\n② 自动领取状态机分支（mock）")
    import admin.db
    from admin.platform.qwenwork.services import accounts as qwen_accounts

    class _FakeSessionLocal:
        def __call__(self):
            outer = self

            class _S:
                def close(self_inner):
                    pass

            return _S()

    original_session = admin.db.SessionLocal
    original_get = qwen_accounts.get_account
    original_creds = qwen_accounts.credentials_of
    original_check = referral.check_status
    original_flow = referral.run_flow
    original_aliyun = aliyun_bind.get_state
    original_aliyun_auto = auto_claim.aliyun_get_state
    original_benefit = referral.benefit_state
    original_try_bind = auto_claim.try_auto_bind
    original_mint = referral_phone.mint_captcha_token_and_abort
    try:
        admin.db.SessionLocal = _FakeSessionLocal()

        # A) 缺少 web_token
        _tmp_store()
        _patch_env(qwen_accounts, {"token": "x"})
        res = auto_claim.run_auto_claim(1)
        check("缺 web_token → failed", res["phase"] == "failed" and res["message"] == "missing_web_token")
        row = claim_state.get_by_account(1)
        check("缺 web_token 状态写 failed", row and row["phase"] == "failed")

        # B) 已领取
        _tmp_store()
        _patch_env(qwen_accounts, {"web_token": "w", "phone": "13800138000"})
        referral.check_status = lambda sess: {
            "http_user": 200, "user_id": "uid-a", "plan_name": "个人标准版",
            "benefit_received": True, "subscription_status": True, "next_due_date": "2027-01-01",
        }
        res = auto_claim.run_auto_claim(1)
        check("已领取 → already", res["phase"] == "already" and res.get("already_claimed"))
        check("已领取中文标签", claim_state.get_by_account(1)["label"] == "已领取（无需重复）")

        # C) 未领取 + 阿里云未绑定
        # 设计口径（见 auto_claim.run_auto_claim 第 2 步注释）：未绑阿里云也能先审店铺，
        # 阿里云只在最后 claim 发放时卡住。所以这里必须让 run_flow 真的跑完「提交店铺」
        # 这一跳，再由 finish_membership_claim → try_auto_bind 报 need_code 停在
        # waiting_bind_code —— 不是一进门就因为未绑定返回。
        # 桩掉 run_flow / benefit_state / try_auto_bind / 发码，全程不联网。
        _tmp_store()
        referral.check_status = lambda sess: {
            "http_user": 200, "user_id": "uid-a", "plan_name": "",
            "benefit_received": False, "subscription_status": False,
        }
        referral.benefit_state = lambda sess, variant="general": (200, {"state": "submitted"})
        referral.run_flow = lambda sess, **kw: {
            "shop_id": "s1", "benefit_received": False, "subscription_status": False,
        }
        auto_claim.try_auto_bind = lambda sess: {
            "ok": False, "need_code": True, "reason": "阿里云账号未绑定",
        }
        # 没有验证码票据 → 不发码，走「请调用 claim/{id}/aliyun 发码」的提示分支
        referral_phone.mint_captcha_token_and_abort = lambda phone, timeout_s=45: {}
        res = auto_claim.run_auto_claim(1)
        check("未领取未绑定 → waiting_bind_code", res["phase"] == "waiting_bind_code")
        check("等待绑定中文标签", claim_state.get_by_account(1)["label"] == "等待阿里云绑定验证码")

        # D) 未领取 + 已绑定 → 走 run_flow 并到 completed
        _tmp_store()
        referral.benefit_state = original_benefit
        auto_claim.try_auto_bind = original_try_bind
        auto_claim.aliyun_get_state = lambda sess: {"binding_state": "authorized", "has_pending_entitlements": False}

        def fake_flow(sess, **kw):
            cb = kw.get("progress")
            if callable(cb):
                cb("filling", message="正在填表")
                cb("submitting", message="提交中")
                cb("waiting_benefit", message="等待权益下派中")
            return {"benefit_received": True, "subscription_status": True,
                    "plan_name": "个人标准版", "next_due_date": "2027-01-01", "shop_id": "s1"}
        referral.run_flow = fake_flow
        res = auto_claim.run_auto_claim(1)
        check("已绑定未领取 → completed", res["phase"] == "completed")
        row = claim_state.get_by_account(1)
        check("completed 中文标签", row["label"] == "已完成" and row["plan_name"] == "个人标准版")

        # E) run_flow 抛错 → failed
        _tmp_store()
        referral.run_flow = lambda sess, **kw: (_ for _ in ()).throw(RuntimeError("上游拒绝"))
        res = auto_claim.run_auto_claim(1)
        check("run_flow 异常 → failed", res["phase"] == "failed")
    finally:
        admin.db.SessionLocal = original_session
        qwen_accounts.get_account = original_get
        qwen_accounts.credentials_of = original_creds
        referral.check_status = original_check
        referral.run_flow = original_flow
        aliyun_bind.get_state = original_aliyun
        auto_claim.aliyun_get_state = original_aliyun_auto
        referral.benefit_state = original_benefit
        auto_claim.try_auto_bind = original_try_bind
        referral_phone.mint_captcha_token_and_abort = original_mint


class _MockSess:
    """记录请求并返回预设响应，用于 aliyun_bind / phone_protocol 离线测试。"""
    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.ua = ""

    def request(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        for (m, p), (sc, payload) in self.responses.items():
            if m == method and p == path:
                return sc, payload
        return 404, {}


def test_aliyun_bind() -> None:
    print("\n③ aliyun_bind 纯协议（mock）")
    sess = _MockSess({("GET", "/user/v2/bind-account/state/aliyun"): (200, {"code": "ok", "data": {"binding_state": "authorized"}})})
    res = aliyun_bind.ensure_authorized(sess, "13800138000")
    check("已授权直接通过", res["authorized"] is True)

    sess2 = _MockSess({("GET", "/user/v2/bind-account/state/aliyun"): (200, {"code": "ok", "data": {"binding_state": "unbound"}})})
    try:
        aliyun_bind.ensure_authorized(sess2, "13800138000")
    except aliyun_bind.AliyunBindError as exc:
        check("未授权且无验证码回调 → need_bind_code", exc.code == "need_bind_code")
    else:
        check("未授权且无验证码回调 → need_bind_code", False, "没有抛异常")

    try:
        aliyun_bind.ensure_authorized(sess2, "13800138000", code_provider=lambda p: "123456")
    except aliyun_bind.AliyunBindError as exc:
        check("无验证码票据 → need_captcha", exc.code == "need_captcha")
    else:
        check("无验证码票据 → need_captcha", False, "没有抛异常")

    # 发码 + 校验 + 绑定（mock 全流程）
    sess3 = _MockSess({
        ("GET", "/user/v2/bind-account/state/aliyun"): (200, {"code": "ok", "data": {"binding_state": "unbound"}}),
        ("POST", "/user/v2/verification-codes"): (200, {"code": "ok", "data": {"retry_after_seconds": 60}}),
        ("POST", "/user/v2/bind-account/verify-code/aliyun"): (200, {"code": "ok", "data": {
            "verification_id": "v-1", "accounts": [{"uid": "ali-1", "name": "alias"}], "can_create_account": True}}),
        ("POST", "/user/v2/bind-account/bind-and-authorize/aliyun"): (200, {"code": "ok", "data": {"success": True}}),
    })
    # get_state 第二次调用需要返回 authorized
    counter = {"n": 0}
    original_state = aliyun_bind.get_state
    def fake_get_state(s):
        counter["n"] += 1
        return {"binding_state": "unbound"} if counter["n"] == 1 else {"binding_state": "authorized"}
    aliyun_bind.get_state = fake_get_state
    try:
        res = aliyun_bind.ensure_authorized(sess3, "13800138000", code_provider=lambda p: "123456", captcha_token="t")
        check("未绑定 → 发码 → 验码 → bind-and-authorize → authorized",
              res["authorized"] is True and res["result"].get("success") is True)
        bind_call = [c for c in sess3.calls if c[1].endswith("bind-and-authorize/aliyun")][0]
        check("绑定 body 带 uid 与 verification_id",
              bind_call[2] == {"uid": "ali-1", "verification_id": "v-1"}, str(bind_call[2]))
        send_call = [c for c in sess3.calls if c[1] == "/user/v2/verification-codes"][0]
        check("发码 body 带 scene=aliyun_account_rebind 与 sms recipient",
              send_call[2]["scene"] == "aliyun_account_rebind"
              and send_call[2]["recipient"]["phone_number"] == "13800138000"
              and send_call[2]["captcha_token"] == "t", str(send_call[2]))
    finally:
        aliyun_bind.get_state = original_state
        original_bind = aliyun_bind.get_state


class _MockPhoneSess(phone_protocol.PurePhoneSession):
    """覆盖网络往返，验证 phone_verify_and_oauth 的串联逻辑。"""
    def __init__(self, phone):
        super().__init__(phone)
        self.token_cookie_val = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1LTEifQ.x"
        self.calls = []

    def token_cookie(self):
        return self.token_cookie_val

    def verify_code(self, code, *, extra=None):
        self.calls.append(("verify", code))
        return 200, {"code": "ok", "data": {}}

    def current_user_id(self):
        return "u-1"

    def oauth_exchange(self, user_id=""):
        self.calls.append(("oauth", user_id))
        return {"access_token": "access-1", "refresh_token": "ory_rt_1", "expires_in": 3600}


def test_phone_protocol_mock() -> None:
    print("\n④ phone_verify_and_oauth 串联（mock）")
    s = _MockPhoneSess("13800138000")
    creds = phone_protocol.phone_verify_and_oauth(s, "123456")
    check("返回 OAuth access 与 refresh_token",
          creds["token"] == "access-1" and creds["refresh_token"] == "ory_rt_1")
    check("保留网页会话 web_token 供领取使用", creds["web_token"] == s.token_cookie_val)
    check("来源标记 phone 且 uid 正确", creds["source"] == "phone" and creds["uid"] == "u-1")
    check("先验码再换 OAuth 票",
          [c[0] for c in s.calls] == ["verify", "oauth"], str(s.calls))

    class _BadSess(_MockPhoneSess):
        def verify_code(self, code, *, extra=None):
            return 400, {"code": "invalid-code", "msg": "验证码错误"}
    try:
        phone_protocol.phone_verify_and_oauth(_BadSess("13800138000"), "000000")
    except phone_protocol.PhoneProtocolError as exc:
        check("验证码错误抛出明确错误", "验证码" in exc.message and exc.code == "invalid-code")
    else:
        check("验证码错误抛出明确错误", False, "没有抛异常")


def main() -> int:
    test_claim_state_file()
    test_auto_claim_paths()
    test_aliyun_bind()
    test_phone_protocol_mock()
    print("\nPASS=%d  FAIL=%d" % (_passed, len(_failed)))
    for item in _failed:
        print("  - %s" % item)
    return 0 if not _failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
