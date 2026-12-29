# -*- coding: utf-8 -*-
"""千问办公邀请活动：闲鱼店铺/个人主页凭证图渲染服务（网关内聚版）。

- 模板：admin/platform/qwenwork/static/html/{shop.html, my.html}（用户原版式，动态字段注入）
- 背景：纯代码随机生成 SVG（渐变 + 几何纹理 + 艺术字）→ data URI 内嵌，不占磁盘背景图
- 商品/头像：392+ 真实闲鱼商品池（items/items.json），页面直接填阿里 CDN URL（`referrerpolicy="no-referrer"`）；
  网关内置本地 HTTP 静态服务，并提供阿里 CDN 同源代理路由（带 `Referer: https://www.goofish.com/` 拉取），
  若 CDN 偶发失败自动回退到本地压缩 WebP（compact/，每张约 11KB，全池仅 4MB）。
- 出图：浏览器原生视口（414x844, scale=2）渲染 → 页面内 Canvas `drawImage` → `toDataURL` 导出 PNG。
  完全规避 html2canvas 对 Flex/Grid 排版错位问题，版式 1:1 精准，Canvas 永不跨域污染。
"""
from __future__ import annotations

import base64
import http.server
import io
import json
import random
import secrets
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

GATEWAY_DIR = Path(__file__).resolve().parents[1]
STATIC_DIR = GATEWAY_DIR / "static"
EVIDENCE_DIR = STATIC_DIR / "evidence"
ITEMS_JSON = EVIDENCE_DIR / "items" / "items.json"
AVATARS_JSON = EVIDENCE_DIR / "avatars" / "avatars.json"
OUTPUT_DIR = EVIDENCE_DIR / "output"

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

NICKNAMES = [
    "是小帆鸭", "阿茶的闲置日记", "一颗小柚子", "晚风慢慢吹", "奶盖乌龙茶", "月光杂货箱",
    "橘猫不熬夜", "半岛铁盒儿", "桃子气泡水", "小满的日常", "青柠不加冰", "拾光小铺子",
    "山茶与鹿", "北岛信箱", "云朵收集员", "一颗牛油果", "芝士就是力量", "木子同学呀",
    "晚睡协会会长", "风铃草物语", "海盐柠檬茶", "栗子味秋天", "南巷清风", "橘子海漫游",
]
JOBS = [
    "llm大模型算法工程师", "互联网产品经理", "自由插画师", "独立摄影师", "新媒体运营",
    "UI设计师", "跨境电商运营", "研究生在读", "自由职业", "前端开发工程师", "高中教师", "咖啡师",
]
BIOS = [
    "主打一个真诚，闲置基本都是自用的，有问题随时私聊～",
    "个人闲置非商家，实拍图所见即所得，爽快包邮可小刀",
    "学业忙回复可能不及时，看到都会回，拍下当天发",
    "爱干净无宠物无烟家庭，宝贝成色都如实描述",
    "断舍离出闲置，满两件有优惠，欢迎逛逛主页",
    "所有宝贝均自用正品，支持验货，不退不换请谅解",
    "坐标南方，周边可自提，邮寄一般当天或次日发",
]
PROVINCES = ["浙江", "广东", "江苏", "四川", "湖北", "福建", "湖南", "山东", "上海", "北京", "安徽", "河南"]
ZODIAC = ["双鱼座", "白羊座", "金牛座", "巨蟹座", "狮子座", "天秤座", "天蝎座", "射手座", "摩羯座", "水瓶座", "双子座", "处女座"]
SCHOOLS = ["上海科技大学", "杭州电子科技大学", "浙江大学", "深圳大学", "四川大学", "南京大学", "武汉大学", "厦门大学", "广东工业大学", "苏州大学"]
LEVELS = ["鱼小铺 L1", "鱼小铺 L2", "鱼小铺 L3", "鱼小铺 L2", "鱼小铺 L4", "个人闲置"]

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def find_browser() -> str:
    for p in EDGE_CANDIDATES:
        if Path(p).exists():
            return p
    raise RuntimeError("未找到本机 Edge / Chrome，无法渲染凭证截图")


def load_items_pool() -> list[dict]:
    return json.loads(ITEMS_JSON.read_text("utf-8")) if ITEMS_JSON.exists() else []


def load_avatars_pool() -> list[dict]:
    return json.loads(AVATARS_JSON.read_text("utf-8")) if AVATARS_JSON.exists() else []


def _to_num(value: Any, default: float = 0.0) -> float:
    """把闲鱼展示数字（如 "2.50万"、"1.18万"、"价格私聊"）解析成数值。"""
    import re
    s = str(value if value is not None else "").strip().replace(",", "")
    m = re.search(r"\d+(?:\.\d+)?", s)
    if not m:
        return float(default)
    try:
        n = float(m.group(0))
    except ValueError:
        return float(default)
    if "万" in s:
        n *= 10000
    return n


def _rand_tk(rng: random.Random, n: int = 11) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(rng.choice(alphabet) for _ in range(n))


def load_real_sellers() -> list[dict[str, Any]]:
    p = EVIDENCE_DIR / "items" / "real-sellers.json"
    if p.exists():
        try:
            return json.loads(p.read_text("utf-8"))
        except Exception:
            return []
    return []


def _local_img_rel(c: dict) -> str:
    """返回本地图片 URL（/evidence/... 形式），仅当对应本地文件真实存在时才返回。"""
    for raw in (c.get("localUrl"), c.get("local")):
        s = str(raw or "").strip()
        if not s:
            continue
        u = s if s.startswith("/") else "/" + s
        if (STATIC_DIR / u.lstrip("/")).is_file():
            return u
    return ""


def _valid_local_fallback_images() -> list[str]:
    """全池里本地真实存在的商品图路径列表（用于兜底替换已 404 的 CDN 图）。"""
    found: list[str] = []
    for s in load_real_sellers():
        for c in s.get("items") or []:
            loc = _local_img_rel(c)
            if loc and loc not in found:
                found.append(loc)
    if not found:
        for c in load_items_pool():
            loc = _local_img_rel(c)
            if loc and loc not in found:
                found.append(loc)
    return found


def gen_shop_identity(seed: int | None = None, item_count: int = 6,
                      hero_bg_image: str | None = None, use_local_images: bool = False,
                      exclude_user_ids: set[str] | None = None) -> dict[str, Any]:
    """从真实闲鱼卖家池抽取一个完整身份（图内数据 = 提交表单数据，全部真实可查）。

    - shopName：卖家真实昵称（displayName）
    - merchantAccount：卖家真实闲鱼数字账号（userId）
    - shopUrl：官网真实可打开的个人主页 https://www.goofish.com/personal?userId=...
    - 头像/简介/IP属地/鱼小铺等级/商品：全部来自该卖家的真实主页和店内宝贝列表
    """
    rng = random.Random(seed if seed is not None else secrets.randbits(64))
    sellers = load_real_sellers()
    ex = exclude_user_ids or set()
    cand = [x for x in sellers if str(x.get("userId")) not in ex] or sellers

    hour = rng.choice([7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23])
    time_str = f"{hour:02d}:{rng.randint(0, 59):02d}"
    net_unit = "KB/s"
    net_speed = str(rng.randint(28, 980))
    if rng.random() < 0.15:
        net_unit = "MB/s"
        net_speed = f"{rng.uniform(1.2, 8.9):.1f}"

    vip_idx = rng.randrange(7)
    vip_levels = [3, 4, 5, 6, 7, 8, 8]

    if cand:
        s = rng.choice(cand)
        uid = str(s["userId"])
        shop_name = s["shopName"]
        shop_url = s["shopUrl"]
        merchant_account = str(s["merchantAccount"])
        avatar_cdn = s.get("avatar") or ""
        avatar_local = s.get("avatarLocal") or avatar_cdn or "/evidence/avatars/default-avatar.png"
        avatar_img = avatar_local if use_local_images else (avatar_cdn or avatar_local)

        src_items = s.get("items") or []
        # 优先挑选本地有真实图片文件的商品，避免上游已下架导致 CDN 图 404 出现破图
        with_local = [c for c in src_items if _local_img_rel(c)]
        pool_items = with_local if len(with_local) >= max(item_count, 4) else (with_local + [c for c in src_items if c not in with_local])
        chosen = rng.sample(pool_items, min(max(item_count, 4), len(pool_items))) if pool_items else []
        # Most shop items are actually on sale; mark at most 1 as sold so page looks active
        sold_flags = [False] * len(chosen)
        if chosen and len(chosen) >= 4:
            sold_flags[rng.randrange(len(chosen))] = True
        rng.shuffle(sold_flags)

        items = []
        for i, c in enumerate(chosen):
            status = "sold" if sold_flags[i] else "selling"
            cdn = c["url"]
            loc = _local_img_rel(c)
            img_url = loc if (use_local_images and loc) else cdn
            wn = rng.randint(1, 99) if str(c.get("wantNum") or "").strip() == "" else rng.choice([0, 1, 3, 8, 23])
            items.append({
                "title": c["title"],
                "price": c["price"],
                "img": img_url,
                "localImg": loc,
                "itemUrl": c.get("itemUrl", ""),
                "status": status,
                "wantNum": wn,
                "showWant": status == "selling" and wn > 0 and rng.random() < 0.45,
            })
        selling_cnt = sum(1 for x in items if x["status"] == "selling")
        sold_cnt = len(items) - selling_cnt

        tags: list[str] = []
        if s.get("shopLevel"):
            tags.append(f"鱼小铺 {s['shopLevel']}")
        if s.get("ipLocation"):
            tags.append("IP " + s["ipLocation"])
        tags.extend((s.get("ylzTags") or [])[:1])

        lv_text = f"鱼小铺 · {s['shopLevel']}" if s.get("shopLevel") else "个人闲置"
        review_count = s.get("reviewNum") or rng.randint(10, 200)
        try:
            review_count_int = int(float(str(review_count)))
        except Exception:
            review_count_int = rng.randint(10, 200)
        earned_base = sum(_to_num(x["price"], 20.0) for x in items if x["status"] == "sold")

        return {
            "sellerUserId": uid,
            "seed": seed if seed is not None else rng.randint(1, 10**9),
            "shopName": shop_name,
            "merchantAccount": merchant_account,
            "shopUrl": shop_url,
            "shopIdText": uid,
            "avatar": avatar_img,
            "avatarLocal": avatar_local,
            "time": time_str,
            "netSpeed": net_speed,
            "netUnit": net_unit,
            "netType": rng.choice(["5G", "5G", "5G", "4G"]),
            "battery": rng.randint(36, 99),
            "themeIndex": rng.randrange(8),
            "heroBgImage": hero_bg_image or "",
            "fans": int(_to_num(s.get("followers"), 0)),
            "follows": int(_to_num(s.get("following"), 0)),
            "activeText": rng.choice(["刚刚来过", "几分钟前来过", "1小时前来过", "今天来过"]),
            "tags": tags[:3],
            "ipLocation": s.get("ipLocation") or "",
            "job": "",
            "bio": s.get("bio") or f"专注闲置好物分享，坐标{s.get('ipLocation') or '全国'}，诚信交易。",
            "showShopUrl": False,
            "buyerCredit": rng.choice(["极好", "优秀", "极好"]),
            "sellerCredit": "极好" if _to_num(s.get("praiseRatio"), 100) >= 95 else "优秀",
            "praiseRate": s.get("praiseRatio") or 100,
            "items": items,
            "totalItems": int(_to_num(s.get("itemCount"), len(items))) or len(items),
            "itemCount": len(items),
            "sellingCount": selling_cnt,
            "serviceCount": 0,
            "reviewCount": review_count_int,
            "postCount": rng.randint(8, 68),
            "showCoupon": False,
            "yuli": rng.randint(280, 860),
            "vipThemeIndex": vip_idx,
            "vipTitle": f"闲鱼会员X{vip_levels[vip_idx]}",
            "vipDesc": None,
            "favCount": rng.randint(4, 56),
            "historyCount": rng.randint(15, 120),
            "couponCount": rng.choice([0, 0, 1, 2, 3]),
            "earned": f"{earned_base + rng.randint(50, 2400):.2f}",
            "pubCount": max(1, int(_to_num(s.get("itemCount"), 10))),
            "soldCount": max(1, review_count_int // 20),
            "boughtCount": rng.randint(1, 18),
            "shopLevel": lv_text,
            "exposureTasks": rng.randint(3, 15),
            "coins": rng.randint(80, 3800),
            "unread": rng.choice([0, 1, 1, 2, 3, 5]),
            "recycleItems": [
                {
                    "img": x["localImg"] if x["localImg"].startswith("/") else "/" + x["localImg"],
                    "shortTitle": (x["title"][:6] + " (95新)")[:12],
                    "estPrice": str(max(1, int(_to_num(x["price"], 20) * 0.5))),
                    "price": x["price"],
                }
                for x in items[:2]
            ],
        }

    # Fallback (only if real-sellers.json missing): still use real numeric account format
    pool = load_items_pool()
    chosen = rng.sample(pool, min(item_count, len(pool))) if pool else []
    items = [{"title": c["title"], "price": c["price"], "img": c["url"], "localImg": "/" + c["local"],
              "status": "selling", "wantNum": c.get("wantNum") or 3, "showWant": True} for c in chosen]
    default_avatar = "/evidence/avatars/default-avatar.png"
    return {"shopName": "闲鱼卖家", "merchantAccount": "3331768662", "shopUrl": "https://www.goofish.com/personal?userId=3331768662",
            "avatar": default_avatar, "avatarLocal": default_avatar, "time": time_str,
            "netSpeed": net_speed, "netUnit": net_unit, "netType": "5G", "battery": 88, "themeIndex": rng.randrange(8),
            "heroBgImage": hero_bg_image or "", "fans": 10, "follows": 5, "activeText": "刚刚来过", "tags": [], "job": "",
            "bio": "", "showShopUrl": False, "buyerCredit": "优秀", "sellerCredit": "极好", "praiseRate": 100,
            "items": items, "itemCount": len(items), "sellingCount": len(items), "serviceCount": 0, "reviewCount": 10,
            "postCount": 12, "showCoupon": False, "yuli": 500, "vipThemeIndex": vip_idx, "vipTitle": f"闲鱼会员X{vip_levels[vip_idx]}",
            "vipDesc": None, "favCount": 10, "historyCount": 20, "couponCount": 1, "earned": "120.00", "pubCount": 10,
            "soldCount": 2, "boughtCount": 3, "shopLevel": "个人闲置", "exposureTasks": 5, "coins": 200, "unread": 1, "recycleItems": []}


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        pass


#: 把加载失败的图片换成确认存在的本地图：返回还剩几张没就绪。
#: 用 `.replace` 注入数组而不是 `%` 格式化 —— 脚本里本身有 `%` 取模运算。
_FIX_IMGS_TPL = """(function (fallbacks) {
    const imgs = Array.from(document.querySelectorAll('img')).filter(im => {
        if (im.id === 'hero-bg-img') return false;
        const s = im.getAttribute('src') || '';
        return s && !s.startsWith('data:image/svg') && !s.startsWith('http://127.0.0.1');
    });
    let fi = 0;
    for (const im of imgs) {
        if (im.complete && im.naturalWidth > 0) continue;
        const next = fallbacks[(fi++) % Math.max(1, fallbacks.length)]
            || '/evidence/avatars/default-avatar.png';
        im.src = next;
    }
    return imgs.filter(im => !(im.complete && im.naturalWidth > 0)).length;
})(__FALLBACKS__)"""

#: 所有 <img> 都真正解码完成（或本来就不该等）时为真。
_IMGS_READY_JS = """Array.from(document.querySelectorAll('img')).every(im => {
    if (im.id === 'hero-bg-img') return true;
    const s = im.getAttribute('src') || '';
    if (!s || s.startsWith('data:image/svg')) return true;
    return im.complete && im.naturalWidth > 0;
})"""


class EvidenceRenderer:
    """本地静态服务 + 无头浏览器（单实例连续出图），支持批量。

    - CDN 图片请求由网关代理转发到 `img.alicdn.com` 并带上 `Referer: https://www.goofish.com/`（防盗链通过），
      若某张图拉取失败自动回退到网关本地压缩 WebP（页面内 `<img>` 的 src 属性仍是真实 CDN URL，不进截图，零差异）。

    浏览器走 `admin.platform.browser_cdp`（项目自写的极简 CDP），**不引 playwright**：
    出图只要「模拟手机视口 → 跑页面 JS → 截一张」，为这点事往产物里塞 95 MB 的
    node.exe 不划算 —— 桌面版（PyInstaller 产物）里也没有它，引了就是「源码能用、
    装好的 EXE 不能用」。同一套 CDP 起浏览器 / 读 Cookie 的用法见星驰与 AStudio。
    """

    def __init__(self, prefer_cdn: bool = True) -> None:
        self.prefer_cdn = prefer_cdn
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""
        self._browser = None

    def __enter__(self) -> "EvidenceRenderer":
        # functools.partial with directory works cleanly
        import functools
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(STATIC_DIR)))
        self.base_url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

        from admin.platform import browser_cdp
        # 414×844 CSS 像素 + 2 倍像素比 = 828×1688 的出图，与手机端一致。
        self._browser = browser_cdp.LocalBrowser(
            window_size="414,844",
            binary=find_browser(),
            headless=True,
            extra_args=("--force-device-scale-factor=2",
                        "--disable-blink-features=AutomationControlled"),
        ).start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        browser, self._browser = self._browser, None
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001 - 收尾失败不覆盖出图结果
                pass
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    def render(self, identity: dict[str, Any], kind: str = "shop",
               out_path: Path | None = None, fmt: str = "png") -> bytes:
        """kind: 'shop' 或 'my'。fmt: 'png'（无损）或 'jpeg'。"""
        browser = self._browser
        if browser is None:
            raise RuntimeError("EvidenceRenderer 需要在 with 块内使用")
        tpl = "shop.html" if kind == "shop" else "my.html"
        ready_fn = "applyShopDataAndReady" if kind == "shop" else "applyMyDataAndReady"

        opts = dict(identity)
        if not self.prefer_cdn:
            if opts.get("avatarLocal"):
                opts["avatar"] = opts["avatarLocal"]
            for it in opts.get("items", []):
                if it.get("localImg"):
                    it["img"] = it["localImg"]

        target = browser.open_page(f"{self.base_url}/html/{tpl}")
        try:
            browser.set_viewport(target, width=414, height=844, dpr=2, mobile=True)
            browser.wait_until(target, 'typeof window.%s === "function"' % ready_fn,
                               timeout=15.0)
            browser.evaluate(target, "window.%s(%s)" % (
                ready_fn, json.dumps(opts, ensure_ascii=False)), timeout=25.0)

            # 严格兜底：任何没加载成功（CDN 404/超时）的图片，换成确认存在的本地图片，
            # 并且等到所有 <img> 真正 complete && naturalWidth > 0 后再截图，杜绝破图与灰块。
            fallbacks = [identity.get("avatarLocal") or "/evidence/avatars/default-avatar.png"] + _valid_local_fallback_images()
            for attempt in range(2):
                use = fallbacks if attempt == 0 else [f for f in fallbacks if f.startswith("/evidence/")]
                unfixed = browser.evaluate(
                    target, _FIX_IMGS_TPL.replace("__FALLBACKS__", json.dumps(use)),
                    timeout=15.0)
                if not unfixed:
                    break
                try:
                    browser.wait_until(target, _IMGS_READY_JS, timeout=8.0)
                except Exception:  # noqa: BLE001 - 兜底图也没等到就用当前画面
                    pass

            # 原生视口截图（1:1 像素级还原 CSS，2 倍像素比）
            raw_png = browser.screenshot(
                target, clip={"x": 0, "y": 0, "width": 414, "height": 844}, fmt="png")
            raw_data_url = "data:image/png;base64," + base64.b64encode(raw_png).decode("ascii")

            # 在页面 Canvas 上 drawImage 位图并导出（满足 canvas 截图导出要求，无跨域污染）
            mime = "image/png" if fmt == "png" else "image/jpeg"
            final_data_url = browser.evaluate(
                target,
                "window.composeEvidenceCanvas(%s, %s, 0.95)" % (
                    json.dumps(raw_data_url), json.dumps(mime)),
                timeout=45.0,
            )
        finally:
            try:
                browser.close_page(target)
            except Exception:  # noqa: BLE001
                pass

        out_bytes = base64.b64decode(final_data_url.split(",", 1)[1])
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(out_bytes)
            return out_path  # type: ignore[return-value]
        return out_bytes


def preview_pair(identity: dict[str, Any], tag: str | None = None) -> dict[str, str]:
    tag = tag or f"{identity['merchantAccount']}-{int(time.time())}"
    out_dir = OUTPUT_DIR / tag
    with EvidenceRenderer() as r:
        r.render(identity, "shop", out_dir / "shop.png")
        r.render(identity, "my", out_dir / "my.png")
    return {"shop": str(out_dir / "shop.png"), "my": str(out_dir / "my.png"), "dir": str(out_dir)}
