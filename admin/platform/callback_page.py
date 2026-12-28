"""本地授权回调的统一结果页（各平台共用一份）。

## 为什么要统一

回调页是「用户在自己浏览器里看最后一眼」的界面，原来每个平台各写一套：

    Trae        白底 + 蓝色按钮（`#f6f7f9` / `#2563eb`）
    LobsterAI   深灰 + 绿/红圆形图标（`#0f1115`）
    FreeCode    近黑 + 青色标题（`#0b0f14` / `#0f766e`）

同一个产品里连着点三个平台，看到的像是三个不同的软件 —— 用户第一反应是
「这是不是我打开错了 / 被钓鱼了」。所以这里只留**一份**渲染器，
各平台只传文案，不传样式。

## 约定

* 色板与控制台一致（`--bg #0b0f14` / `--card #111820` / `--line #1f2a35`），
  并且**跟随系统深浅色**（`prefers-color-scheme`）：白底党也不会瞎。
* 所有文案一律 HTML 转义。这些路由都挂在**未鉴权**的回调路径上，
  `?error=<img onerror=…>` 这类参数会直接反射 —— 每个参数都过 `escape()`。
* 页面自带 CSP：只允许本页带 nonce 的那段内联脚本，不许外连 / 被嵌套。
* 成功/失败/等待三种状态只影响图标与强调色，版式完全一致。

## 用法

    from admin.platform import callback_page

    return callback_page.render(
        ok=True, title="授权完成", message="账号已入池，可以关闭这个页面",
        platform="FreeCode", hint="回到控制台刷新账号列表即可", auto_close=1.2)
"""
from __future__ import annotations

import html as _html
import secrets
from string import Template

from fastapi.responses import HTMLResponse

#: 统一版式标记：测试用它确认「这个页面出自共用渲染器」，防止哪天又各写一套。
MARKER = 'data-miraihub-callback="v1"'

#: 图标（线性 SVG，描边跟随强调色）
_ICONS = {
    "ok": '<path d="M20 6 9 17l-5-5"/>',
    "fail": '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 8h.01"/><path d="M11 12h1v5h1"/>',
}

_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>${title} · ${platform}</title>
<style>
:root{
  --bg:#0b0f14; --card:#111820; --line:#1f2a35; --fg:#e6edf3; --muted:#9aa7b4;
  --ok:#2dd4bf; --ok-soft:rgba(45,212,191,.12);
  --fail:#f87171; --fail-soft:rgba(248,113,113,.12);
  --info:#93c5fd; --info-soft:rgba(147,197,253,.12);
  --shadow:0 24px 60px rgba(0,0,0,.45);
}
@media (prefers-color-scheme: light){
  :root{
    --bg:#f6f7f9; --card:#ffffff; --line:#e5e7eb; --fg:#111827; --muted:#6b7280;
    --ok:#0f766e; --ok-soft:rgba(15,118,110,.10);
    --fail:#b91c1c; --fail-soft:rgba(185,28,28,.10);
    --info:#1d4ed8; --info-soft:rgba(29,78,216,.10);
    --shadow:0 18px 40px rgba(15,23,42,.12);
  }
}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
  padding:24px;background:var(--bg);color:var(--fg);
  font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",
  "Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
.card{width:100%;max-width:520px;padding:32px 36px;border-radius:16px;
  background:var(--card);border:1px solid var(--line);box-shadow:var(--shadow)}
.brand{display:flex;align-items:center;gap:8px;font-size:12px;letter-spacing:.08em;
  text-transform:uppercase;color:var(--muted);margin-bottom:22px}
.brand b{font-weight:600;color:var(--fg);letter-spacing:0}
.brand .dot{width:4px;height:4px;border-radius:50%;background:var(--line)}
.icon{width:52px;height:52px;border-radius:50%;display:flex;align-items:center;
  justify-content:center;margin-bottom:18px;background:var(--${tone}-soft)}
.icon svg{width:26px;height:26px;fill:none;stroke:var(--${tone});stroke-width:2;
  stroke-linecap:round;stroke-linejoin:round}
h1{margin:0 0 10px;font-size:19px;font-weight:600;letter-spacing:.01em}
p{margin:0;color:var(--muted);word-break:break-word}
.rows{margin:20px 0 0;border-top:1px solid var(--line)}
.row{display:flex;justify-content:space-between;gap:16px;padding:9px 0;
  border-bottom:1px solid var(--line);font-size:13.5px;color:var(--muted)}
.row b{color:var(--fg);font-weight:600;text-align:right;word-break:break-all}
.copy{margin:20px 0 12px;width:100%;padding:11px 16px;border-radius:10px;
  border:1px solid var(--line);background:transparent;color:var(--fg);
  font:inherit;font-weight:600;cursor:pointer}
.copy:hover{border-color:var(--${tone});color:var(--${tone})}
.url{margin:0 0 6px;padding:10px 12px;border-radius:10px;background:var(--bg);
  border:1px solid var(--line);font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;
  color:var(--muted);word-break:break-all}
.tip,.hint{margin:14px 0 0;font-size:12.5px;color:var(--muted)}
.foot{display:flex;align-items:center;gap:8px;margin-top:22px;padding-top:16px;
  border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
.foot svg{width:14px;height:14px;fill:none;stroke:currentColor;stroke-width:2}
</style></head>
<body><main class="card" ${marker}>
<div class="brand"><b>MiraiHub</b><span class="dot"></span><span>${platform}</span></div>
<div class="icon"><svg viewBox="0 0 24 24" aria-hidden="true">${icon}</svg></div>
<h1>${title}</h1>
<p>${message}</p>
${detail}
${extra}
${copy}
${action}
<p class="hint">${hint}</p>
<div class="foot"><svg viewBox="0 0 24 24" aria-hidden="true">
<path d="M12 3l7 4v5c0 4.5-3 7.7-7 9-4-1.3-7-4.5-7-9V7l7-4z"/></svg>
<span>本页由 MiraiHub 本地网关生成，不含任何外部资源</span></div>
</main>${script}</body></html>"""


def page_html(*, ok: bool | None = True, title: str = "", message: str = "",
              platform: str = "", detail: str = "", rows: list[tuple[str, str]] | None = None,
              copy_url: str = "", copy_label: str = "复制这条链接",
              hint: str = "", auto_close: float = 0,
              body_html: str = "", action_html: str = "") -> tuple[str, str]:
    """渲染页面；返回 `(html, csp_nonce)`。nonce 为空表示这段 HTML 没有脚本。

    `body_html` / `action_html` 是给**调用方自己拼好、且已转义**的片段用
    （有序步骤、表单按钮）。这两个参数**原样插入**，调用方必须自己保证安全 ——
    只给「内容是我们写死的」页面用（例如「访问链接已过期」的步骤说明、
    退出登录的确认表单），不要拿它塞用户输入。
    """
    tone = "ok" if ok is True else ("fail" if ok is False else "info")
    icon = _ICONS["ok" if ok is True else ("fail" if ok is False else "info")]
    body = ""
    if rows:
        body = '<div class="rows">%s</div>' % "".join(
            '<div class="row"><span>%s</span><b>%s</b></div>'
            % (_esc(key), _esc(value)) for key, value in rows)
    elif detail:
        body = '<div class="rows"><div class="row"><b>%s</b></div></div>' % _esc(detail)
    copy = ""
    nonce = ""
    if copy_url:
        nonce = secrets.token_urlsafe(16)
        safe = _esc(copy_url)
        copy = ('<button id="mh-copy" class="copy" type="button" data-url="%s">%s</button>'
                '<div class="url">%s</div>') % (safe, _esc(copy_label), safe)
    script = ""
    close = float(auto_close or 0)
    if close > 0 or copy_url:
        script_nonced = ""
        if close > 0:
            script_nonced += ("setTimeout(function(){try{window.close()}catch(e){}},%d);"
                              % int(close * 1000))
        if copy_url:
            script_nonced += ("var b=document.getElementById('mh-copy');"
                              "if(b){b.addEventListener('click',function(){"
                              "var t=b.getAttribute('data-url')||'';"
                              "var done=function(){b.textContent='已复制';};"
                              "if(navigator.clipboard&&navigator.clipboard.writeText){"
                              "navigator.clipboard.writeText(t).then(done,function(){"
                              "window.prompt('手动复制这条链接',t)});}"
                              "else{window.prompt('手动复制这条链接',t)}});}")
        if not nonce:
            nonce = secrets.token_urlsafe(16)
        script = '<script nonce="%s">%s</script>' % (nonce, script_nonced)
    html = Template(_TEMPLATE).substitute({
        "title": _esc(title or "授权结果"),
        "platform": _esc(platform or "MiraiHub"),
        "marker": MARKER,
        "tone": tone,
        "icon": icon,
        "message": _esc(message or ""),
        "detail": body,
        "extra": body_html or "",
        "copy": copy,
        "action": action_html or "",
        "hint": _esc(hint or ""),
        "script": script,
    })
    return html, nonce


def render(**kwargs) -> HTMLResponse:
    """直接拿到 `HTMLResponse`（带 CSP，脚本用 nonce 白名单）。"""
    status = int(kwargs.pop("status_code", 200) or 200)
    html, nonce = page_html(**kwargs)
    headers = {"Cache-Control": "no-store"}
    if nonce:
        headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'nonce-%s'; style-src 'unsafe-inline'; "
            "img-src data:; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'" % nonce)
    return HTMLResponse(html, status_code=status, headers=headers)


def _esc(value) -> str:
    return _html.escape(str(value or ""), quote=True)
