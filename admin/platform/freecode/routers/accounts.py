"""FreeCode 管理接口：`/api/freecode/*`。

    GET  /api/freecode/meta                    平台元信息
    GET  /api/freecode/scan-local              本机探测（是否有客户端/登录态）
    POST /api/freecode/import-local            导入本机登录态
    POST /api/freecode/import                  导入一条（refresh_token + dpop_jwk）
    POST /api/freecode/device-login/start      申请设备码
    POST /api/freecode/device-login/poll       轮询设备码（pending 返回 202）
    GET  /api/freecode/device-login/status     轮询设备码（GET 版，控制台用）
    POST /api/freecode/device-login/approve    纯协议确认（读浏览器会话，替用户点）
    POST /api/freecode/device-login/cancel     取消待授权设备码
    GET  /api/freecode/browser-session         持久浏览器会话状态（能否免点击确认）
    DELETE /api/freecode/browser-session       解绑持久浏览器会话
    GET  /api/freecode/invite                  邀请码 / 邀请链接（读）
    PUT  /api/freecode/invite                  邀请码 / 邀请链接（写）
    PUT  /api/freecode/accounts/{id}/invite    账号级邀请码覆盖（空串=清除）
    GET  /api/freecode/accounts                账号列表
    POST /api/freecode/accounts/{id}/refresh   续签 + 拉槽位
    POST /api/freecode/accounts/{id}/test      分段健康检查
    POST /api/freecode/accounts/{id}/status    启用 / 停用
    DELETE /api/freecode/accounts/{id}         删除
    GET  /api/freecode/export                  导出（含 refresh_token，管理员）
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.freecode import platform_gateway as pg
from admin.platform.freecode.core import client, endpoints, oauth, paths
from admin.platform.freecode.services import accounts as fa
from admin.platform.freecode.services import invite as invite_service
from admin.platform.shared import PlatformRejected
from admin.security import require_admin

logger = logging.getLogger("admin.platform.freecode.routers")
router = APIRouter(prefix="/api/freecode", tags=["freecode"])


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = pg.account_of(db, acc_id)
    if account is None:
        raise HTTPException(404, "账号不存在或不属于 FreeCode")
    return account


def _open_browser(url: str) -> bool:
    """在**跑本服务这台机器**的浏览器里打开链接（不阻塞请求）。

    为什么由服务端开、而不是前端 `window.open`：抽屉里那次 `window.open`
    在 `await begin(...)` 之后才执行，用户手势已经丢了，Chrome/Edge 一律拦掉
    —— 现场表现就是「点了授权登录，什么都没跳出来」。服务端这边是 Shell
    直接 handed off，不受弹窗策略影响。

    容器 / 无桌面环境下 `startfile` 会抛异常，返回 False 让前端自己再试一次。
    """
    if not url:
        return False
    try:
        if os.name == "nt":
            os.startfile(url)  # noqa: S606 - 打开的是我们自己拼的 https 授权页
            return True
        import webbrowser

        return bool(webbrowser.open(url, new=2))
    except Exception:  # noqa: BLE001 - 打不开只是体验降级
        logger.debug("FreeCode 授权页打开失败：%s", url, exc_info=True)
        return False


class ImportBody(BaseModel):
    refresh_token: str = ""
    dpop_jwk: dict | None = None
    name: str = ""
    auth_json: str = ""


class DeviceStartBody(BaseModel):
    """发起授权的开关。

    `mode`：
        browser（默认）**始终走浏览器设备授权**：发设备码 + 带码链接 + 打开授权页，
                       并在浏览器有会话时替用户协议确认（`/device-login/approve`）。
                       控制台那颗「授权登录」按钮要的就是这一条 —— 用户点它，
                       是去浏览器登录，**不是**悄悄把本机客户端的号导入进来。
        auto          先看本机有没有登录态：有就直接导入（0 点击、不开浏览器），
                       没有才走设备码。只留给脚本/批量场景，**不做默认值**。
        local         只导入本机登录态，没有就报错（不开浏览器）。
                       控制台的「导入本机」走的也是这条路。

    `auto_confirm`（默认 **False**）：
        True 才允许服务端**自己起一个浏览器**去把「connect and continue」点掉
        （`core/confirm.py`，首次要在一个窗口里登录一次）。
        默认关：正常情况下用**用户自己的浏览器** —— `open` 打开带码授权页，
        用户在那边点一下，剩下的发码/轮询/入库全是协议。不额外弹我们自己
        的窗口，也就不会出现「两个浏览器窗口」。
    """

    mode: str = "browser"
    #: 是否允许服务端自己起浏览器自动点确认（默认否，见类注释）
    auto_confirm: bool = False


class DevicePollBody(BaseModel):
    device_code: str


class StatusBody(BaseModel):
    status: str


class DeviceCancelBody(BaseModel):
    device_code: str = ""


class InviteBody(BaseModel):
    invite_code: str = ""
    invite_url: str = ""


@router.get("/meta")
def meta(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return {
        "platform": endpoints.PLATFORM,
        "label": "FreeCode",
        "auth_origin": endpoints.auth_origin(),
        "api_origin": endpoints.api_origin(),
        "protocol": "anthropic",
        "models": [dict(item) for item in pg.live_models(db)],
        "auth": "refresh_token + DPoP 私钥（ES256）；access_token 由网关注销续签",
        "auth_mode": "local-scan / device-code",
        "quota_unit": "percent",
        "quota_unit_label": "%",
        "paths": {
            "session": str(paths.session_file()),
            "installation": str(paths.installation_file()),
        },
        "invite": invite_service.current(db),
    }


@router.get("/scan-local")
def scan_local(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return pg.FreecodeAccountOps().scan(db)


@router.post("/import-local")
def import_local(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    try:
        result = fa.import_local(db)
    except Exception as exc:  # noqa: BLE001 - 统一转 HTTP
        raise HTTPException(getattr(exc, "status", 400) or 400,
                            str(getattr(exc, "message", exc))) from None
    # 导入后立刻拉一次额度：否则列表页要等用户手点「刷新」才有百分比可显示。
    # 失败不影响导入结果（凭证已经落库，稍后刷新仍可补上）。
    try:
        account_id = int(result.get("account_id") or 0)
        if account_id:
            pg.refresh_account(db, account_id)
    except Exception:  # noqa: BLE001
        logger.warning("FreeCode 导入后同步额度失败（不影响导入）", exc_info=True)
    return result


@router.post("/import")
def import_one(body: ImportBody, db: Session = Depends(get_db),
               _: bool = Depends(require_admin)):
    try:
        account, created = pg.FreecodeAccountOps().import_record(db, body.model_dump())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "account_id": account.id, "created": created}


@router.post("/device-login/start")
def device_login_start(body: DeviceStartBody | None = None,
                       db: Session = Depends(get_db),
                       _: bool = Depends(require_admin)):
    mode = str((body.mode if body else "browser") or "browser").strip().lower()
    if mode not in ("browser", "auto", "local"):
        mode = "browser"
    try:
        invite = invite_service.current(db)
    except Exception:  # noqa: BLE001 - 邀请码只是附加参数，读不到就不带
        invite = {}
    if mode == "local":
        try:
            return fa.local_login(db)
        except Exception as exc:  # noqa: BLE001 - 统一转 HTTP
            raise HTTPException(getattr(exc, "status", 400) or 400,
                                str(getattr(exc, "message", exc))) from None
    try:
        payload = fa.start_device_login(invite, db=db, prefer_local=(mode == "auto"))
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, exc.message) from None
    # 服务端把浏览器打开：前端 `window.open` 在 `await` 之后已经丢了用户手势，
    # Chrome 会直接拦掉 —— 那就是「点了授权、什么都没跳」的真因。
    # 服务跑在操作者本机（控制台就是本机浏览器访问的），所以这里开最自然；
    # 真正开不起来（无桌面 / 容器里）时 `opened=False`，前端仍会试一次。
    # 已经**协议确认过**就不用再开网页了：开了反而是让用户去点一个已经点过的按钮。
    url = str(payload.get("verification_uri_complete")
              or payload.get("verification_uri") or "")
    if url and not payload.get("approved"):
        # 默认用**用户自己的浏览器**：服务端 `open` 打开带码授权页，用户在那边
        # 点一下「connect and continue」，发码 / 轮询 / 入库全走协议。
        # 只有显式 `auto_confirm: true` 时才让服务端自己起浏览器替用户点
        # （首次要在那个窗口登录一次）—— 那是可选加速，不是默认行为。
        if (body.auto_confirm if body else False) and fa.begin_auto_confirm(
                str(payload.get("device_code") or ""), url):
            payload["opened"] = True
            payload["confirm"] = "started"
            payload["hint"] = ("正在用服务端浏览器会话自动确认；首次会弹一个窗口，"
                               "在里面登录一次之后就不用再点了")
        else:
            payload["opened"] = _open_browser(url)
            payload["hint"] = ("已在你的浏览器打开授权页（码已填好）；"
                               "点一下 connect and continue，授完自动入池")
            reason = str(payload.get("approve_reason") or "")
            if reason:
                # 说明这次为什么没能免点击：会话读不到（浏览器常驻独占 Cookie 库）
                payload["confirm"] = "manual"
                payload["hint"] += "（无法免点击：%s）" % "；".join(reason.split("；")[:2])
    payload["mode"] = mode
    return payload


@router.post("/device-login/poll")
def device_login_poll(body: DevicePollBody, db: Session = Depends(get_db),
                      _: bool = Depends(require_admin)):
    try:
        return fa.poll_device_login(db, body.device_code)
    except client.UpstreamError as exc:
        raise HTTPException(exc.status or 502, exc.message) from None


@router.post("/device-login/approve")
def device_login_approve(body: DevicePollBody,
                         _: bool = Depends(require_admin)):
    """**纯协议确认**：用本机浏览器的 freecode.sh 会话替用户点那一下确认。

    成功之后轮询立刻拿票，用户全程不用开网页；读不到会话 Cookie 时返回
    `approved: False` + 原因（前端回落成「打开授权链接」）。
    """
    return fa.approve_device_login(body.device_code)


class WebSessionBody(BaseModel):
    cookie: str = ""
    account_id: int = 0


@router.get("/web-session")
def get_web_session(account_id: int = 0, db: Session = Depends(get_db),
                    _: bool = Depends(require_admin)):
    """查看网页会话（推理真正走的那条通道）状态。"""
    account = _account_or_404(db, account_id) if account_id else None
    if account is None:
        rows = (db.query(Account).filter(Account.platform == "freecode")
                .order_by(Account.id.desc()).all())
        account = rows[0] if rows else None
    if account is None:
        return {"ok": False, "reason": "没有 FreeCode 账号"}
    return {"ok": True, "account_id": account.id, **fa.web_session_of(account)}


@router.post("/web-session")
def put_web_session(body: WebSessionBody, db: Session = Depends(get_db),
                    _: bool = Depends(require_admin)):
    """导入网页会话 Cookie（`__Secure-freecode.session_token`）。

    网页聊天（`/prompt` + WebSocket）只认它；桌面端那条路对我们是 403。
    """
    account = _account_or_404(db, body.account_id) if body.account_id else None
    if account is None:
        rows = (db.query(Account).filter(Account.platform == "freecode")
                .order_by(Account.id.desc()).all())
        account = rows[0] if rows else None
    if account is None:
        raise HTTPException(404, "没有 FreeCode 账号")
    try:
        return fa.save_web_cookie(db, account, body.cookie)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(getattr(exc, "status", 400) or 400,
                            str(getattr(exc, "message", exc))) from None


@router.get("/browser-session")
def browser_session(_: bool = Depends(require_admin)):
    """持久浏览器会话状态。

    `bound=True` 表示「授权登录」的确认那一步可以**无窗口、无点击**完成；
    `bound=False` 时下一次授权会弹一个窗口让用户登录一次（只需一次）。
    """
    return fa.browser_session()


@router.delete("/browser-session")
def clear_browser_session(_: bool = Depends(require_admin)):
    """解绑持久浏览器会话（删 profile；下次授权重新登录一次）。"""
    return fa.clear_browser_session()


# ---------------------------------------------------------------------------
# OAuth2 授权码 + PKCE（回环回调）—— 默认的「授权登录」
# ---------------------------------------------------------------------------
class CodeStartBody(BaseModel):
    """发起授权码流程。"""

    #: 回调地址；空就用 `_callback_base()` 推出来的（本机 127.0.0.1:<端口>/callback）
    redirect_uri: str = ""
    #: 服务端顺手把授权页打开（默认是，走 `open`）
    open_browser: bool = True


def _callback_base(request: Request) -> str:
    """回调地址：浏览器登录完会 302 到这里，code 就从这里回到我们手里。

    优先级：
        ① `FREECODE_OAUTH_CALLBACK`（整条地址，要固定端口 / 走反代时用）
        ② 控制台自身是从回环地址打开的 → 就用它的 host:port（最常见）
        ③ 否则（反代 / 远程访问）→ 退到服务端口，回调必须落在**跑服务这台机器**
    """
    env = str(os.environ.get("FREECODE_OAUTH_CALLBACK") or "").strip()
    if env:
        return env
    host = str(request.url.hostname or "").lower()
    port = int(request.url.port or 80)
    if host in ("127.0.0.1", "localhost", "::1"):
        return "http://127.0.0.1:%d%s" % (port, oauth.CALLBACK_PATH)
    fallback = int(os.environ.get("WB_PORT") or os.environ.get("PORT") or 8790)
    return "http://127.0.0.1:%d%s" % (fallback, oauth.CALLBACK_PATH)


@router.post("/oauth/start")
def oauth_start(request: Request, body: CodeStartBody | None = None,
                _: bool = Depends(require_admin)):
    """发起**授权码 + PKCE** 流程：返回 authorize 链接，并由服务端 `open` 打开。

    与设备码的区别：浏览器登录完自己 302 回 `/callback?code=…`，**不需要**
    任何「确认」点击，也不需要用户抄码。
    """
    redirect = str((body.redirect_uri if body else "") or "").strip() \
        or _callback_base(request)
    try:
        payload = fa.start_code_login(redirect)
    except Exception as exc:  # noqa: BLE001 - 统一转 HTTP
        raise HTTPException(getattr(exc, "status", 400) or 400,
                            str(getattr(exc, "message", exc))) from None
    if body is None or body.open_browser:
        payload["opened"] = _open_browser(str(payload.get("auth_url") or ""))
    payload["hint"] = ("已在你自己的浏览器打开授权页；登录并同意后自动回调完成，"
                       "不用再点任何确认")
    return payload


@router.get("/oauth/status")
def oauth_status(state: str = "", db: Session = Depends(get_db),
                 _: bool = Depends(require_admin)):
    """轮询授权码流程（与设备码那套同形：pending / done / failed）。"""
    return fa.code_login_status(state, db)


def oauth_callback(code: str = "", state: str = "", error: str = "",
                   error_description: str = "", iss: str = "",
                   db: Session = Depends(get_db)):
    """回环回调：`GET /callback?code=…&state=…&iss=…`（挂在**根路径**）。

    **不校验管理员身份**：这是浏览器跳过来的，凭证是 `state`（43 字符随机）。
    要求后台 session 会把「在浏览器里授权」变成「必须在同一浏览器里」——
    而这两件事没关系。state 对不上就拿不到会话，换不了票。
    """
    if error:
        message = error_description or error
        logger.info("FreeCode 授权回调带 error：%s", message)
        return _callback_page(False, message, status_code=400)
    try:
        result = fa.finish_code_login(db, state=state, code=code, iss=iss)
    except Exception as exc:  # noqa: BLE001 - 回调页不能抛 500
        logger.exception("FreeCode 授权回调失败")
        result = {"ok": False, "reason": str(exc) or exc.__class__.__name__}
    if result.get("ok"):
        return _callback_page(True, "账号已入池，可以关闭这个页面")
    return _callback_page(False, str(result.get("reason") or "授权失败"), status_code=400)


def _callback_page(ok: bool, message: str, *, status_code: int = 200) -> HTMLResponse:
    """回调落地页：统一版式（`admin/platform/callback_page.py`），只传文案。"""
    from admin.platform import callback_page

    return callback_page.render(
        ok=ok,
        title="授权完成" if ok else "授权失败",
        message=message,
        platform="FreeCode",
        hint=("回到 MiraiHub 控制台，账号会自动出现在列表里"
              if ok else "可以关掉这个页面，回控制台重新发起授权"),
        # 成功后自动收掉标签页；失败留着，让人能看清原因
        auto_close=1.2 if ok else 0,
        status_code=status_code,
    )


@router.get("/device-login/status")
def device_login_status(device_code: str = "", db: Session = Depends(get_db),
                        _: bool = Depends(require_admin)):
    """轮询设备码（GET 版）。

    控制台的「授权登录」只有一个 poll 入口，而且**只发 GET**
    （`admin/ui/src/api/account-add.ts` 的 `pollBrowserAuth`）。原来只有
    POST /device-login/poll，于是加号里永远等不到结果。这里把上游状态
    压成前端认的三个值：pending / done / failed。
    """
    code = str(device_code or "").strip()
    if not code:
        return {"status": "failed", "message": "缺少 device_code"}
    # 状态由后台轮询线程维护，这里**只读**：前端 2 秒问一次也不会打太密，
    # 更不会把上游的 `slow_down` 喂出来。
    return fa.login_status(code, db)


@router.post("/device-login/cancel")
def device_login_cancel(body: DeviceCancelBody,
                        _: bool = Depends(require_admin)):
    return {"ok": True, "cancelled": fa.cancel_device_login(body.device_code)}


@router.get("/invite")
def get_invite(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return {"ok": True, **invite_service.current(db)}


@router.put("/invite")
def put_invite(body: InviteBody, db: Session = Depends(get_db),
               _: bool = Depends(require_admin)):
    try:
        saved = invite_service.save(body.invite_code, body.invite_url, db)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, **saved}


@router.put("/accounts/{acc_id}/invite")
def put_account_invite(acc_id: int, body: InviteBody,
                       db: Session = Depends(get_db),
                       _: bool = Depends(require_admin)):
    """账号级邀请码：只影响本账号展示，传空串即清除；平台码不回落。"""
    account = _account_or_404(db, acc_id)
    try:
        saved = invite_service.save_account(
            db, account, body.invite_code, body.invite_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, "account_id": account.id,
            "invite_code": saved["invite_code"],
            "invite_url": saved["invite_url"],
            "source": "account" if saved["enabled"] else "",
            "override": saved}


@router.get("/accounts")
def list_accounts(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    return pg.FreecodeAccountOps().list(db)


@router.post("/accounts/{acc_id}/refresh")
def refresh_account(acc_id: int, db: Session = Depends(get_db),
                    _: bool = Depends(require_admin)):
    _account_or_404(db, acc_id)
    return pg.refresh_account(db, acc_id)


@router.post("/accounts/{acc_id}/test")
def test_account(acc_id: int, db: Session = Depends(get_db),
                 _: bool = Depends(require_admin)):
    _account_or_404(db, acc_id)
    try:
        return pg.FreecodeAccountOps().health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


@router.post("/accounts/{acc_id}/status")
def set_status(acc_id: int, body: StatusBody, db: Session = Depends(get_db),
               _: bool = Depends(require_admin)):
    account = _account_or_404(db, acc_id)
    status = str(body.status or "").strip().lower()
    if status not in ("active", "disabled"):
        raise HTTPException(400, "status 只能是 active / disabled")
    account.status = status
    db.commit()
    return {"ok": True, "account_id": account.id, "status": status}


@router.delete("/accounts/{acc_id}")
def delete_account(acc_id: int, db: Session = Depends(get_db),
                   _: bool = Depends(require_admin)):
    account = _account_or_404(db, acc_id)
    db.delete(account)
    db.commit()
    return {"ok": True, "deleted": acc_id}


@router.get("/export")
def export_accounts(ids: str = "", db: Session = Depends(get_db),
                    _: bool = Depends(require_admin)):
    parsed = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    return pg.FreecodeAccountOps().export(db, parsed)
