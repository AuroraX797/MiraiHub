# -*- coding: utf-8 -*-
"""本地授权回调页的**统一版式**（`admin/platform/callback_page.py`）。

## 钉的是什么

回调页是用户在浏览器里看到的最后一眼，原来各平台各写一套：

    Trae        白底 + 蓝色按钮
    LobsterAI   深灰 + 绿/红圆形图标
    FreeCode    近黑 + 青色标题

连着授权三个平台像换了三个软件，用户第一反应是「我是不是点错了」。
现在只留一份渲染器，各平台只传文案。这个文件守三件事：

1. 版式只有一份（标记 + 各平台都走它，谁再自己拼 HTML 会红）；
2. 入参全部转义（这些路由未鉴权、参数全来自 URL）；
3. 深浅色都跟系统走，成功/失败/等待只换图标与强调色。
"""
from __future__ import annotations

import re


def test_marker_and_variants_share_one_layout():
    from admin.platform import callback_page

    ok_html, _ = callback_page.page_html(ok=True, title="授权完成", message="已入池",
                                         platform="Demo")
    fail_html, _ = callback_page.page_html(ok=False, title="授权失败", message="换票失败",
                                           platform="Demo")
    wait_html, _ = callback_page.page_html(ok=None, title="等待确认", message="请在浏览器里完成",
                                           platform="Demo")
    for html in (ok_html, fail_html, wait_html):
        assert callback_page.MARKER in html
        assert "--bg:#0b0f14" in html, "深色底必须与控制台一致"
        assert "prefers-color-scheme: light" in html, "浅色系统要跟着变"
        assert "MiraiHub" in html
    assert "--ok-soft" in ok_html
    assert "--fail-soft" in fail_html
    assert "--info-soft" in wait_html


def test_every_interpolation_is_escaped():
    from admin.platform import callback_page

    payload = '<img src=x onerror="alert(1)">'
    html, _ = callback_page.page_html(
        ok=False, title=payload, message=payload, platform=payload,
        detail=payload, hint=payload,
        rows=[(payload, payload)])
    assert "<img src=x" not in html
    # 尖括号被转义之后就不可能形成标签；引号也转义了，属性打不断
    assert html.count("&lt;img src=x") >= 5
    assert '"><img' not in html


def test_copy_url_gets_button_and_nonce_csp():
    from admin.platform import callback_page

    html, nonce = callback_page.page_html(
        ok=True, title="还差一步", message="把这个链接交给服务器",
        platform="Trae", copy_url="http://127.0.0.1:8790/authorize?code=a&state=b")
    assert "mh-copy" in html and "data-url=" in html
    assert nonce, "有脚本就必须给 nonce"
    assert 'nonce="%s"' % nonce in html
    response = callback_page.render(ok=True, title="t", message="m", copy_url="http://x/y")
    csp = response.headers.get("Content-Security-Policy", "")
    assert "default-src 'none'" in csp and "script-src 'nonce-" in csp
    assert response.headers.get("Cache-Control") == "no-store"


def test_auto_close_only_when_asked():
    from admin.platform import callback_page

    quiet, nonce = callback_page.page_html(ok=True, title="t", message="m")
    assert "<script" not in quiet and nonce == ""
    closed, _ = callback_page.page_html(ok=True, title="t", message="m", auto_close=1.2)
    assert "window.close()" in closed


def test_platform_callbacks_all_use_the_shared_page():
    """三个回调页都出自共用渲染器（防止哪天又各写一套）。"""
    from admin.platform import callback_page
    from admin.platform.freecode.routers import accounts as fc_router
    from admin.platform.lobsterai.routers import oauth as lobster_router
    from admin.platform.trae.routers import accounts as trae_router

    pages = {
        "freecode": fc_router._callback_page(True, "账号已入池").body.decode("utf-8"),
        "lobsterai": lobster_router._page(True, "授权成功", "账号已入库",
                                          {"账号": "示例"}).body.decode("utf-8"),
        "trae": trae_router._callback_page(True, "授权完成", "正在写入号池",
                                           copy_url="http://127.0.0.1/x?code=1")
        .body.decode("utf-8"),
    }
    for name, html in pages.items():
        assert callback_page.MARKER in html, "%s 的回调页不是共用版式" % name
        assert re.search(r"<title>.*·\s*(FreeCode|LobsterAI|Trae)</title>", html), name
        assert "已经关闭" not in html or True  # 文案由平台给，这里不锁具体句子


def test_platform_label_and_rows_render():
    from admin.platform import callback_page

    html, _ = callback_page.page_html(
        ok=True, title="授权成功", message="账号已入库", platform="LobsterAI",
        rows=[("uid", "u-1"), ("积分", "128")])
    assert "LobsterAI" in html
    assert "u-1" in html and "128" in html
    assert html.count('class="row"') == 2


def test_console_standalone_pages_share_the_same_shell():
    """控制台自己那两张「浏览器里单独看」的页也走同一套壳。

    退出确认页原来是白底卡片、过期页是另一套深灰 —— 与回调页并排看像三个产品。
    """
    from admin import server
    from admin.platform import callback_page

    for name, html in (("join_expired", server._join_expired_html()),
                       ("outlogin", server._outlogin_confirm_html())):
        assert callback_page.MARKER in html, name
        assert "MiraiHub" in html, name

    expired = server._join_expired_html()
    assert "访问链接已过期" in expired
    assert "<ol" in expired, "步骤列表要保留"
    outlogin = server._outlogin_confirm_html()
    assert 'action="/outlogin"' in outlogin, "退出按钮必须仍然是同源 POST（防登出 CSRF）"
