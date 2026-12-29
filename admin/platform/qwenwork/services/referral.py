#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""千问办公（QwenWork）邀请活动全流程服务（网关内聚版）。

链路（已实测跑通：verification_status=passed，benefit_received=true，plan=个人标准版）：
  1. POST /api/marketing/v1/referral/bind
  2. POST /api/marketing/v1/referral/newcomer/ensure
  3. POST /api/marketing/v1/referral/newcomer/shop-binding/start
  4. 本地渲染闲鱼店铺主页/我的页凭证 PNG（EvidenceRenderer，纯代码 SVG 背景 + 真实商品图）
  5. POST /ecommerce/api/v1/merchant-shops（platform="other", platform_name="闲鱼"）
  6. POST /ecommerce/api/v1/merchant-evidence（multipart 上传 PNG 得 evidence_id）
  7. POST /ecommerce/api/v1/merchant-verifications/off-taobao
  8. 轮询 merchant-progress + user/info 确认会员到账

存储位置：
  - 模板：static/html/{shop.html,my.html}
  - 素材：static/evidence/{items,avatars,vendor}
  - 截图：static/evidence/output/
  - 账号记录：static/evidence/accounts.json
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

if __package__ in (None, ""):
    _repo = Path(__file__).resolve().parents[5]
    if str(_repo) not in sys.path:
        sys.path.insert(0, str(_repo))
from admin.platform.qwenwork.services.referral_evidence import (
    EVIDENCE_DIR, OUTPUT_DIR, EvidenceRenderer, find_browser, gen_shop_identity,
)

BASE = "https://qwenwork.cn"
DEFAULT_SHARE_CODE = "GRQRN6AUUDEGII3YEFP4TBBRZE"
INVITE_URL = f"{BASE}/campaign/referral/invite/{DEFAULT_SHARE_CODE}?variant=ecommerce&utm_source=share"
SHOP_REFERER = (
    f"{BASE}/app/ecommerce/brand?tab=profile&modal=merchant-verification"
    "&entry=external_campaign&utm_source=share"
)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36 Edg/149.0.0.0"
)

GATEWAY_DIR = Path(__file__).resolve().parents[1]
ACCOUNT_STORE = EVIDENCE_DIR / "accounts.json"
RECEIPT_DIR = EVIDENCE_DIR / "receipts"
PROFILE_ROOT = GATEWAY_DIR / ".runtime" / "login-profiles"


def get_receipt_image_path(file_name: str) -> Path | None:
    """安全解析回执截图路径（只允许 receipts/<uid>/<file>.png 两级白名单文件名）。"""
    import re
    name = str(file_name or "").replace("\\", "/").strip("/")
    parts = name.split("/")
    if len(parts) != 2:
        return None
    uid_part, base = parts
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid_part):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}\.png", base) or base.startswith("."):
        return None
    root = RECEIPT_DIR.resolve()
    p = (root / uid_part / base).resolve()
    if root not in p.parents or not p.is_file():
        return None
    return p


class QwenSession:
    def __init__(self, token: str = "", cookie: str = "") -> None:
        self.jar = http.cookiejar.CookieJar()
        self.token = token.strip()
        self.extra_cookie = cookie.strip()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        if self.token:
            self._set_cookie("token", self.token)
        self.utm_source = "share"

    def _set_cookie(self, name: str, value: str) -> None:
        c = http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain="qwenwork.cn", domain_specified=True, domain_initial_dot=False,
            path="/", path_specified=True, secure=True,
            expires=int(time.time()) + 86400 * 15, discard=False, comment=None,
            comment_url=None, rest={"HttpOnly": None}, rfc2109=False,
        )
        self.jar.set_cookie(c)

    @classmethod
    def from_cookies(cls, cookies: list[dict]) -> "QwenSession":
        s = cls()
        tok = ""
        for c in cookies:
            if c.get("name") == "token":
                tok = c["value"]
            nc = http.cookiejar.Cookie(
                version=0, name=c["name"], value=c["value"], port=None, port_specified=False,
                domain=c.get("domain", "qwenwork.cn").lstrip("."),
                domain_specified=True, domain_initial_dot=c.get("domain", "").startswith("."),
                path=c.get("path", "/"), path_specified=True, secure=c.get("secure", True),
                expires=int(time.time()) + 86400 * 14, discard=False, comment=None,
                comment_url=None, rest={}, rfc2109=False,
            )
            s.jar.set_cookie(nc)
        s.token = tok
        return s

    def request(self, method: str, path: str, body=None, form_file: tuple[str, bytes] | None = None,
                timeout: float = 30.0) -> tuple[int, dict]:
        url = path if path.startswith("http") else BASE + path
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9",
            "origin": BASE,
            "referer": SHOP_REFERER,
            "user-agent": UA,
            "bx-v": "2.5.38",
            "x-marketing-csrf": "1",
            "x-mule-language": "zh-CN",
            "x-qwenwork-app-mode": "standard",
            "x-client-source": "web",
            "x-channel": f"variant=ecommerce&return_to=%2Fcampaign%2Freferral%2Finvite%2F{DEFAULT_SHARE_CODE}%3Fvariant%3Decommerce%26utm_source%3Dshare&utm_source=share",
        }
        if self.token and not any(c.name == "token" for c in self.jar):
            headers["cookie"] = f"token={self.token}"

        data = None
        if form_file is not None:
            field, content = form_file
            boundary = "----QwenWorkBoundary" + uuid.uuid4().hex[:24]
            parts = [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{field}"; filename="xianyu-shop.png"\r\n'.encode(),
                b"Content-Type: image/png\r\n\r\n",
                content,
                b"\r\n",
                f"--{boundary}--\r\n".encode(),
            ]
            data = b"".join(parts)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status = e.code or 0
            raw = e.read().decode("utf-8", "replace")
        try:
            obj = json.loads(raw) if raw else {}
        except ValueError:
            obj = {"raw": raw[:500]}
        return status, obj


def unwrap(obj: dict) -> dict:
    if isinstance(obj, dict) and isinstance(obj.get("data"), dict):
        return obj["data"]
    return obj if isinstance(obj, dict) else {}


def check_status(sess: QwenSession) -> dict:
    st_u, u = sess.request("GET", "/user/info")
    st_p, p = sess.request("GET", "/ecommerce/api/v1/merchant-progress")
    ud = unwrap(u)
    pd = unwrap(p)
    plan = ud.get("plan") or {}
    phone = (ud.get("phone") or {}).get("number", "")
    return {
        "http_user": st_u,
        "user_id": ud.get("user_id") or ud.get("id"),
        "phone_masked": phone,
        "plan_name": plan.get("name") or "",
        "plan_pid": plan.get("pid") or "",
        "subscription_status": bool(plan.get("subscription_status")),
        "next_due_date": plan.get("next_due_date"),
        "benefit_received": bool(pd.get("benefit_received")),
        "reward_order": pd.get("reward_order"),
        "raw_user_ok": st_u == 200,
        "raw_progress_ok": st_p == 200,
    }


def benefit_state(sess: QwenSession, variant: str = "general") -> tuple[int, dict]:
    """查询某一个新人礼包的状态（variant: general=PC 首轮对话 ¥28，ecommerce=店铺认证 ¥98）。

    返回状态机取值之一：
      unbound / conversation（待完成首轮对话）/ shop（待完成店铺绑定）/ claimable（可领取）/
      arrived（已到账）/ expired / silent / processing / unavailable
    """
    sc, body = sess.request(
        "POST", f"/api/marketing/v1/referral/newcomer/ensure?direct_variant={variant}", {})
    return sc, unwrap(body) if sc == 200 else body


def claim_newcomer(sess: QwenSession, variant: str = "general") -> tuple[int, dict]:
    """领取已解锁的新人礼包（variant: general=¥28，ecommerce=¥98）。"""
    sc, body = sess.request(
        "POST", f"/api/marketing/v1/referral/newcomer/claim?direct_variant={variant}", {})
    return sc, unwrap(body) if sc == 200 else body


def run_flow(sess: QwenSession, share_code: str = DEFAULT_SHARE_CODE, kind: str = "shop",
             item_count: int = 6, use_local_images: bool = False, keep_png: bool = False,
             max_wait_s: int = 90, progress=None) -> dict:
    def _emit(phase: str, **kw) -> None:
        if callable(progress):
            try:
                progress(phase, **kw)
            except Exception:
                pass

    st = check_status(sess)
    if not st["raw_user_ok"]:
        raise RuntimeError(f"token 无效或未登录（/user/info -> HTTP {st['http_user']}）")
    if st["benefit_received"] and st["subscription_status"]:
        print(f"  [跳过] 已领过会员：{st['plan_name']}（到期 {st['next_due_date']}），benefit_received=True")
        _emit("already", message=f"已领取 {st['plan_name']}（无需重复）")
        return {**st, "already_claimed": True}

    _emit("filling", message="正在绑定邀请并准备店铺资料")
    sc, body = sess.request("POST", "/api/marketing/v1/referral/bind", {"share_code": share_code, "override": False})
    print(f"  [1] referral/bind -> {sc} {json.dumps(body, ensure_ascii=False)[:140]}")
    sc, body = sess.request("POST", "/api/marketing/v1/referral/newcomer/ensure", {})
    print(f"  [2] newcomer/ensure -> {sc} {json.dumps(body, ensure_ascii=False)[:180]}")
    sc, body = sess.request("POST", "/api/marketing/v1/referral/newcomer/shop-binding/start", {})
    print(f"  [3] shop-binding/start -> {sc} {json.dumps(body, ensure_ascii=False)[:140]}")

    # 生成随机闲鱼身份（昵称、闲鱼号、链接、头像、商品、SVG 背景、状态栏均随机）
    identity = gen_shop_identity(item_count=item_count, use_local_images=use_local_images)
    png_path = OUTPUT_DIR / f"{int(time.time())}-{identity['merchantAccount']}-{kind}.png"
    print(f"  [4] 闲鱼身份: 昵称={identity['shopName']} 闲鱼号={identity['merchantAccount']} URL={identity['shopUrl']} 背景主题=#{identity['themeIndex']} 时间={identity['time']} 网速={identity['netSpeed']}{identity['netUnit']}")

    shop_payload = {
        "idempotency_key": str(uuid.uuid4()),
        "platform": "other",
        "platform_name": "闲鱼",
        "shop_name": identity["shopName"],
        "shop_url": identity["shopUrl"],
        "merchant_account": identity["merchantAccount"],
        "utm_source": "share",
    }
    sc, body = sess.request("POST", "/ecommerce/api/v1/merchant-shops", shop_payload)
    sd = unwrap(body)
    shop_id = sd.get("shop_id")
    print(f"  [5] merchant-shops -> {sc} shop_id={shop_id} msg={body.get('msg') if isinstance(body, dict) else ''}")
    if sc != 200 or not shop_id:
        raise RuntimeError(f"建店铺失败：{sc} {json.dumps(body, ensure_ascii=False)[:300]}")

    # 先在本地模板里核对身份是否已就绪（不再弹出任何浏览器窗口；渲染失败继续用兜底图）
    _emit("filling", message="正在生成店铺/我的页凭证图", shop_id=shop_id)
    uid_key = str(st.get("user_id") or "unknown").strip() or "unknown"
    receipt_dir = RECEIPT_DIR / uid_key
    receipt_dir.mkdir(parents=True, exist_ok=True)
    ts_tag = int(time.time())
    main_rel = f"{uid_key}/shop-{shop_id}.png"
    my_rel = f"{uid_key}/my-{shop_id}.png"
    main_abs = RECEIPT_DIR / main_rel
    my_abs = RECEIPT_DIR / my_rel
    with EvidenceRenderer(prefer_cdn=not use_local_images) as renderer:
        target_png = renderer.render(identity, kind, png_path, fmt="png")
        png_bytes = target_png.read_bytes() if isinstance(target_png, Path) else target_png
        main_abs.write_bytes(png_bytes)
        # 同时附带渲染一张「我的」页面留档（用于回执页完整回显）
        renderer.render(identity, "my", my_abs, fmt="png")

    receipt_info = {
        "shop_id": shop_id,
        "shop_name": identity["shopName"],
        "shop_url": identity["shopUrl"],
        "merchant_account": identity["merchantAccount"],
        "shop_platform": "闲鱼",
        "kind": kind,
        "share_code": share_code,
        "invite_url": f"{BASE}/campaign/referral/invite/{share_code}?variant=ecommerce&utm_source=share",
        "evidence_id": None,
        "verification_status": "submitting",
        "submitted_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "shop_image": main_rel,
        "my_image": my_rel,
        "items": [
            {"title": it.get("title", ""), "price": str(it.get("price", "")), "status": it.get("status", "selling")}
            for it in (identity.get("items") or [])[:6]
        ],
    }
    _emit("filling", message="正在生成店铺/我的页凭证图", shop_id=shop_id, receipt=receipt_info)

    print(f"  [4b] 凭证图渲染完成 {len(png_bytes)//1024} KB（{kind}）")

    sc, body = sess.request("POST", "/ecommerce/api/v1/merchant-evidence", form_file=("file", png_bytes))
    ed = unwrap(body)
    evidence_id = ed.get("evidence_id")
    print(f"  [6] merchant-evidence -> {sc} evidence_id={evidence_id}")
    if sc != 200 or not evidence_id:
        raise RuntimeError(f"上传截图失败：{sc} {json.dumps(body, ensure_ascii=False)[:300]}")

    _emit("submitting", message="正在提交闲鱼店铺审核", shop_id=shop_id)
    sc, body = sess.request("POST", "/ecommerce/api/v1/merchant-verifications/off-taobao", {
        "type": "web", "shop_id": shop_id, "evidence_id": evidence_id, "utm_source": "share",
    })
    vd = unwrap(body)
    print(f"  [7] off-taobao -> {sc} {json.dumps(vd, ensure_ascii=False)[:320]}")
    if sc != 200:
        raise RuntimeError(f"提交审核失败：{sc} {json.dumps(body, ensure_ascii=False)[:300]}")

    v_status = vd.get("verification_status") or ""
    receipt_info["evidence_id"] = evidence_id
    receipt_info["verification_status"] = v_status or "submitted"
    _emit("waiting_benefit", message="已提交审核，等待权益下派中", shop_id=shop_id, receipt=receipt_info)
    deadline = time.time() + max_wait_s
    attempt = 0
    while time.time() < deadline:
        st = check_status(sess)
        if st["benefit_received"] and st["subscription_status"]:
            print(f"  [8] 权益到账！会员={st['plan_name']}，到期={st['next_due_date']}")
            _emit("completed", message=f"权益已到账：{st['plan_name']}（到期 {st['next_due_date']}）", receipt=receipt_info)
            save_account(sess, st, identity, shop_id, evidence_id, share_code)
            if not keep_png:
                Path(png_path).unlink(missing_ok=True)
            return {**st, "shop_id": shop_id, "shop_name": identity["shopName"],
                    "shop_url": identity["shopUrl"], "merchant_account": identity["merchantAccount"],
                    "evidence_id": evidence_id, "receipt": receipt_info}
        attempt += 1
        print(f"  [poll {attempt}] verification_status={v_status or '...'} benefit={st['benefit_received']} plan={st['plan_name']!r} sub={st['subscription_status']}")
        if st["benefit_received"] and not st["subscription_status"] and attempt >= 2:
            # 店铺权益单已发放成功但会员未到账：多半卡在 aliyun_authorization_required，
            # 交回上层 finish_membership_claim 做阿里云绑定 + newcomer/claim，不必空转。
            print("  [提前交回] benefit_received=True 但会员未到账，交由上层补阿里云绑定并 claim")
            break
        if v_status == "rejected":
            identity2 = gen_shop_identity(item_count=item_count, use_local_images=use_local_images, exclude_user_ids={str(identity.get('sellerUserId'))})
            with EvidenceRenderer(prefer_cdn=not use_local_images) as renderer:
                rb = renderer.render(identity2, kind, fmt="png")
                png_b = rb if isinstance(rb, bytes) else Path(rb).read_bytes()
            _, ev2 = sess.request("POST", "/ecommerce/api/v1/merchant-evidence", form_file=("file", png_b))
            ev2_id = unwrap(ev2).get("evidence_id")
            if ev2_id:
                sess.request("POST", "/ecommerce/api/v1/merchant-verifications/off-taobao", {
                    "type": "web", "shop_id": shop_id, "evidence_id": ev2_id, "utm_source": "share",
                })
            v_status = "retry_submitted"
        time.sleep(4)
    st = check_status(sess)
    return {**st, "shop_id": shop_id, "shop_name": identity["shopName"],
            "shop_url": identity["shopUrl"], "merchant_account": identity["merchantAccount"],
            "evidence_id": evidence_id, "receipt": receipt_info}


def save_account(sess: QwenSession, st: dict, identity: dict, shop_id: str, evidence_id: str, share_code: str) -> None:
    records = json.loads(ACCOUNT_STORE.read_text("utf-8")) if ACCOUNT_STORE.exists() else []
    records.append({
        "user_id": st["user_id"],
        "phone_masked": st["phone_masked"],
        "token": sess.token,
        "plan_name": st["plan_name"],
        "next_due_date": st["next_due_date"],
        "benefit_received": st["benefit_received"],
        "shop_id": shop_id,
        "shop_name": identity["shopName"],
        "shop_url": identity["shopUrl"],
        "merchant_account": identity["merchantAccount"],
        "evidence_id": evidence_id,
        "share_code": share_code,
        "claimed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    ACCOUNT_STORE.parent.mkdir(parents=True, exist_ok=True)
    ACCOUNT_STORE.write_text(json.dumps(records, ensure_ascii=False, indent=2), "utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="千问办公新用户闲鱼店铺填报领会员（网关版）")
    ap.add_argument("--token", help="已有网页登录 token（JWT）")
    ap.add_argument("--file", help="token 列表文件，每行一个（或 备注,token）")
    ap.add_argument("--phone", help="手机号：纯协议发码/验码登录（票据由自动过验证生成），输入短信码后直接领会员")
    ap.add_argument("--code", help="配合 --phone 非交互使用：提前指定 6 位短信验证码")
    ap.add_argument("--ticket", help="配合 --phone 纯 HTTP 无浏览器发码：直接传入已有的阿里云 CaptchaVerifyParam 票据")
    ap.add_argument("--share-code", default=DEFAULT_SHARE_CODE, help="邀请码")
    ap.add_argument("--status", action="store_true", help="只查询当前会员与权益状态")
    ap.add_argument("--kind", choices=["shop", "my"], default="shop", help="上传哪种凭证页：shop 店铺宝贝主页(默认) / my 我的页")
    ap.add_argument("--items", type=int, default=6, help="店铺主页展示商品数，默认 6")
    ap.add_argument("--local-images", action="store_true", help="商品图使用网关本地压缩 WebP，不连阿里 CDN")
    ap.add_argument("--keep-png", action="store_true", help="保留生成的主凭证 PNG 到 static/evidence/output/")
    ap.add_argument("--preview", type=int, default=0, help="仅生成 N 组预览图（不提交接口），输出到 static/evidence/output/")
    args = ap.parse_args()

    if args.preview > 0:
        out_dir = OUTPUT_DIR
        used: set[str] = set()
        with EvidenceRenderer(prefer_cdn=not args.local_images) as r:
            for i in range(args.preview):
                ident = gen_shop_identity(item_count=args.items, use_local_images=args.local_images, exclude_user_ids=used)
                used.add(str(ident.get("sellerUserId")))
                ts = int(time.time()) + i
                sp = r.render(ident, "shop", out_dir / f"preview-shop-{ts}.png")
                mp = r.render(ident, "my", out_dir / f"preview-my-{ts}.png")
                print(f"[preview {i+1}] {ident['shopName']} / {ident['merchantAccount']} -> {sp.name}, {mp.name}")
        return

    if args.phone:
        from admin.platform.qwenwork.services.referral_phone import run_phone_referral

        def _ask_code(ph: str) -> str:
            if args.code:
                return args.code.strip()
            return input(f"请输入手机号 {ph} 收到的 6 位短信验证码: ").strip()

        try:
            res = run_phone_referral(args.phone.strip(), _ask_code, share_code=args.share_code, pre_ticket=args.ticket)
            print("手机号纯协议领会员结果：", json.dumps({k: v for k, v in res.items() if k != "reward_order"}, ensure_ascii=False))
        except Exception as exc:
            print(f"手机号纯协议执行失败: {exc}")
        return

    tokens: list[str] = []
    if args.token:
        tokens.append(args.token.strip())
    if args.file:
        for line in Path(args.file).read_text("utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                tokens.append(line.split(",")[-1].strip())

    for idx, tk in enumerate(tokens, 1):
        print(f"\n=== Token {idx}/{len(tokens)} ===")
        sess = QwenSession(tk)
        try:
            if args.status:
                print(json.dumps(check_status(sess), ensure_ascii=False, indent=2))
            else:
                res = run_flow(sess, share_code=args.share_code, kind=args.kind,
                               item_count=args.items, use_local_images=args.local_images,
                               keep_png=args.keep_png)
                print(f"结果汇总: {json.dumps({k: v for k, v in res.items() if k != 'reward_order'}, ensure_ascii=False)}")
        except Exception as exc:
            print(f"执行失败: {exc}")


if __name__ == "__main__":
    # 支持直接以脚本路径运行时找到项目根目录（保证 admin.platform 包可 import）
    repo_root = Path(__file__).resolve().parents[5]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from admin.platform.qwenwork.services.referral import main as _m
    _m()
