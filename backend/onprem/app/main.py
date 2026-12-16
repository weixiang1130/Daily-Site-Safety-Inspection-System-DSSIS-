# -*- coding: utf-8 -*-
"""職安填報系統 API。

啟動：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
import base64
import hmac
import json
import os
import re
import secrets
import time
import uuid
from urllib.parse import quote
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

# 必須在下面任何 os.environ.get() 之前載入，否則設定檔填了也不會生效
from .envfile import load_env

load_env()

from .auth import (AD_DOMAIN, AUTH_MODE, LOGIN_FAILED_MSG, SECRET_KEY, LoginError,  # noqa: E402
                   authenticate, current_user, user_for_ad_account)
from .hazard import (LEVEL_LABEL, level_of, station_level,  # noqa: E402
                     heat_index_c)
from .heat_guidance import heat_guidance
from .cold_guidance import YELLOW as COLD_AT, cold_guidance  # noqa: E402
from .noise_guidance import noise_guidance, period_alarms
from .work_hazards import guide_of, hazards_of
from . import cctv, cctv_hazards, cctv_library, projects, site_scope
from .db import (
    UPLOAD_DIR,
    BASE_DIR, CctvSnapshot, Coordination, CoordinationAttendee, DeviceReading, Finding, FormItem,
    FormTemplate, Inspection, InspectionResult, NewsItem, PlannedTask, SessionLocal,
    Signature, Site, User,
    Vendor, WorkLog, db_info, init_db,
)
from .pdf import build_cctv_check_pdf
from .site_board import CCTV_MODES, board_payload, validate_config
from .deps import forms_onprem  # noqa: E402
from .paths import data_path  # noqa: E402

NOT_SUBMITTED = ("draft", "signing", "void")

PHOTO_DIR = os.path.join(UPLOAD_DIR, "photos")
SIG_DIR = os.path.join(UPLOAD_DIR, "signatures")
for d in (PHOTO_DIR, SIG_DIR):
    os.makedirs(d, exist_ok=True)

def _env_pairs(name: str) -> dict:
    """逗號分隔的 key:value 環境變數 → dict。

    INGEST_TOKENS 與 BUILDING_LABELS 共用同一條解析規則。用 partition
    而不是 split(":")[1]——值裡含冒號時後者會把值截斷，權杖被截斷等於
    驗證永遠對不上，而且錯誤完全無聲。
    """
    out = {}
    for pair in os.environ.get(name, "").split(","):
        key, _, value = pair.partition(":")
        if key.strip() and value.strip():
            out[key.strip()] = value.strip()
    return out


# 設備廠商推送資料用的權杖，一家廠商一組（格式 vendor-a:xxx,vendor-b:yyy）。
# 刻意沒有預設值：預設權杖印在公開 repo 裡，等於任何人都能推送偽造的
# 環境數據與人數——而疏散點名會照著牆上的數字。未設定時端點直接停用。
INGEST_TOKENS = _env_pairs("INGEST_TOKENS")

# site_code → 棟別標籤（如 BD04:辦公棟,BD05:住宅棟）。
# 主場站的兩張建照各自匯入列控表（site_code 不同），看板「今日作業危害」
# 與出工分棟用這個對應顯示棟別。env 只在啟動時載入（load_env），
# 因此在模組層解析一次即可，不必每個請求重算。
BUILDING_LABELS = _env_pairs("BUILDING_LABELS")

# 品牌識別。本 repo 為公開，預設值一律為中性名稱；
# 實際公司名稱由部署環境的環境變數提供，不寫進程式碼。
# 閒置自動登出（分鐘，0＝不限）。只算「人的動作」：換頁、送出表單、網頁回報的滑鼠鍵盤活動
# （/api/activity）。定時輪詢不算；看板、即時六格這兩頁由網頁在前景時每 2 分鐘回報一次活動
# （common.js idleWatch），所以開著就不閒置登出（使用者 2026-11-19 定）。
SESSION_IDLE_MINUTES = int(os.environ.get("SESSION_IDLE_MINUTES", "10") or 0)
# 看板專用帳號（逗號分隔，不分大小寫）：戰情室大螢幕那台電腦用這個網域帳號登入，Windows 自動登入、
# 不受閒置登出（任何頁面）。一般帳號開著看板、即時六格也不會閒置登出，但 12 小時上限到了要重新登入
# （管理員要打密碼），看板帳號則會自動重新登入。
# 只免閒置，權限照該帳號的角色（建議給唯讀的看板帳號）；12 小時上限照舊（之後自動重新登入）
BOARD_ACCOUNTS = {x.strip().lower() for x in os.environ.get("BOARD_ACCOUNTS", "").split(",") if x.strip()}


def is_board_account(username) -> bool:
    u = (username or "").lower()
    return bool(u) and (u in BOARD_ACCOUNTS or u.split("\\")[-1] in BOARD_ACCOUNTS)
FORMS_ONPREM = forms_onprem()   # 寫入路由另由 deps.need_forms_onprem 在伺服器端擋
BRANDING = {
    "system_name": os.environ.get("SYSTEM_NAME", "職安填報系統"),
    "war_room_name": os.environ.get("WAR_ROOM_NAME", "職安戰情室"),
    "org_name": os.environ.get("BRAND_NAME", "示範營造股份有限公司"),
    "org_short": os.environ.get("BRAND_SHORT_NAME", "示範營造"),
    "org_name_en": os.environ.get("BRAND_NAME_EN", "Demo Construction"),
    "group_name": os.environ.get("BRAND_GROUP", ""),
    # 戰情室的主場站。環境與進出場人次以它為主，缺失統計仍涵蓋全部工地；
    # 填報頁（前端）據此只列主場站。strip：這個值到處被拿去做字串比對，
    # 設定檔帶到尾隨空白就是「一個工地」與「四十個工地」的差別。
    "primary_site_code": os.environ.get("PRIMARY_SITE_CODE", "").strip(),
    # 棟別選項：BUILDING_LABELS 的標籤值依序去重。前端填報選單據此建立，
    # 未設定時退回預設清單（frontend/common.js 的 BUILDINGS）。
    "buildings": list(dict.fromkeys(BUILDING_LABELS.values())),
    # 工務所清單（app/projects.py）：[{primary, sites: {工地代碼: 棟別}}]。前端依「選的工地」
    # 決定填報要列哪個主場站、棟別選單有哪些（不分棟的工務所＝沒有棟別選單）。沒設＝空清單、照舊
    "projects": projects.public(),
    # 戰情室就跑在這裡，首頁要顯示入口。
    "war_room": True,
    # 看板模式（讀雲端快照）只在雲端；地端看板走即時查詢。
    "wallboard": False,
    # 監視器危害主畫面（app/cctv_hazards.py）：有設定隨機截圖才在首頁顯示入口
    "cctv_hazards": cctv.snap_configured(),
    # 首頁「缺失分析」三張圖（/api/findings/analytics）只有地端有；雲端不送就不顯示
    "analytics": True,
    # 首頁「工地串接狀態」（app/site_onboarding.py）只有地端有；雲端不送就不顯示
    "site_integrations": True,
    # 閒置幾分鐘自動登出（網頁據此倒數；雲端不送＝不啟用）
    "idle_minutes": SESSION_IDLE_MINUTES,
    # 登入方式：ad＝公司 AD 帳號（登入頁據此改欄位名稱與說明）；雲端不送，視同 local
    "auth_mode": AUTH_MODE,
    # 填報、簽核、已填單據、出工資料庫、系統管理已搬到內網（forms_flow 等模組），
    # 但正式切換前內網只是平行測試：FORMS_ONPREM=true 才打開這些入口（測試站有設），
    # 正式站維持關閉，填報照舊走雲端。
    "sign_flow": FORMS_ONPREM,
    "admin_page": FORMS_ONPREM,
    "records_page": FORMS_ONPREM,
    "worklog_db": FORMS_ONPREM,
    # 公司 AD 登入時每人一個帳號，檢查／查核人員姓名直接帶登入者（仍可改）。
    # 雲端與本機帳號模式是工地共用帳號，帶進去的會是帳號名稱而不是人名，維持記住上次填的
    "name_from_login": AUTH_MODE == "ad",
}

# 戰情室大螢幕是否免登入。放在公司內網時可設為 true（大螢幕不必有人登入）；
# **部署到公開網際網路時務必維持 false**，否則任何拿到網址的人都能看到
# 全公司的缺失、廠商與工地資料。
PUBLIC_DASHBOARD = os.environ.get("PUBLIC_DASHBOARD", "false").lower() == "true"

# 部署在 HTTPS 後方時，session cookie 應限定僅走加密連線。
HTTPS_ONLY = os.environ.get("HTTPS_ONLY", "false").lower() == "true"

app = FastAPI(title=BRANDING["system_name"], version="0.1.0")
# 壓縮 HTML／CSS／JS／JSON：看板、首頁冷開可少六成流量。JPEG、PNG、PDF 本來就是
# 壓過的，再壓一次只省 0.05% 卻要花 30ms，排除。
import starlette.middleware.gzip as _gzip  # noqa: E402
_gzip.DEFAULT_EXCLUDED_CONTENT_TYPES = tuple(_gzip.DEFAULT_EXCLUDED_CONTENT_TYPES) + (
    "image/", "application/pdf", "font/")
# 看板自帶的字型（frontend/fonts/*.woff2）：Windows 的 mimetypes 不一定認得，會被當成 text/plain
# 送出、還被 gzip 白壓一次
import mimetypes  # noqa: E402
mimetypes.add_type("font/woff2", ".woff2")
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
# 登入中的帳號每隔這麼久重讀一次資料庫：停用、改角色不必等對方重新登入
SESSION_RECHECK_SECONDS = 60
# 一次登入最長有效時間（從登入起算，不因操作延長）。cookie 每次改內容都會重發、
# max_age 跟著重算，所以上限要記在 session 裡自己檢查
SESSION_MAX_SECONDS = 12 * 3600
# 管理員能不能用 Windows 自動登入（預設不行，見 login_windows）
WINAUTH_ALLOW_ADMIN = os.environ.get("WINAUTH_ALLOW_ADMIN", "false").lower() == "true"

# 已登出的登入編號 → 到期時間。session 存在 cookie 裡，登出當下還沒回來的請求
# 會把舊 cookie 再發一次；記下編號，舊 cookie 再出現就直接作廢。
# 只存在記憶體：服務重啟後清空（那段空窗只剩登出瞬間剛好有請求在路上的情況）
_REVOKED: dict = {}


def _end_session(sess) -> None:
    sid = sess.get("sid")
    if sid:
        now = time.time()
        for k in [k for k, exp in _REVOKED.items() if exp < now]:
            _REVOKED.pop(k, None)
        _REVOKED[sid] = now + SESSION_MAX_SECONDS
    sess.clear()


class IdleSessionMiddleware(BaseHTTPMiddleware):
    """必須排在 SessionMiddleware 裡面（先 add 這個、再 add SessionMiddleware），才拿得到 session。"""

    async def dispatch(self, request, call_next):
        sess = request.scope.get("session")
        if sess is not None and sess.get("user"):
            now = int(time.time())
            name = sess["user"].get("username")
            seen = sess.get("seen") or now
            if not sess.get("sid") or sess["sid"] in _REVOKED:
                _end_session(sess)                      # 已登出的舊 cookie，或改版前的登入
            elif now - (sess.get("iat") or 0) > SESSION_MAX_SECONDS:
                print(f"[auth] 登入超過 {SESSION_MAX_SECONDS // 3600} 小時，請重新登入：{name}")
                _end_session(sess)
            elif SESSION_IDLE_MINUTES and now - seen > SESSION_IDLE_MINUTES * 60 and not is_board_account(name):
                print(f"[auth] 閒置逾 {SESSION_IDLE_MINUTES} 分鐘，自動登出：{name}")
                _end_session(sess)
            else:
                path = request.url.path
                if request.method != "GET" or path == "/" or path.endswith(".html"):
                    sess["seen"] = now
                # 上傳檔（/uploads/）也要重查：檔案權限依角色與工地判斷，只在 /api/ 重查的話，
                # 被停用或改綁工地的人避開 /api/ 就能用舊的權限一直開檔案
                if (path.startswith(("/api/", "/uploads/"))
                        and now - (sess.get("chk") or 0) > SESSION_RECHECK_SECONDS):
                    try:
                        fresh = await run_in_threadpool(_reload_session_user, sess["user"]["id"])
                    except Exception as e:              # noqa: BLE001
                        # 資料庫暫時連不上：沿用登入狀態、下一個請求再查。不能讓每個 API
                        # （連登出）都跟著 500；真正要讀資料的端點自己會失敗
                        print(f"[auth] 重讀帳號失敗，沿用登入狀態：{type(e).__name__}")
                    else:
                        if fresh is None:
                            print(f"[auth] 帳號已停用或刪除，登出：{name}")
                            _end_session(sess)
                        elif (sess.get("via") == "windows" and fresh["role"] == "admin"
                              and not WINAUTH_ALLOW_ADMIN):
                            # 自動登入時不是管理員、之後才被升：要輸入密碼重新登入才給管理員權限
                            print(f"[auth] 自動登入的帳號已升為管理員，要求輸入密碼：{name}")
                            _end_session(sess)
                        else:
                            sess["user"] = fresh
                            sess["chk"] = now
        return await call_next(request)


def _session_user(u) -> dict:
    """存進 session 的登入者。登入與每分鐘重查（_reload_session_user）共用這一份欄位。

    personal＝公司 AD 個人帳號（一人一號）。只有這種帳號，填單時檢查／紀錄／查核人員
    才帶登入者姓名；AD 模式下照樣登得進來的本機帳號（admin、共用帳號）帶的會是帳號名稱。
    """
    from .auth import AD_AUTO_MARK, AD_PASSWORD_MARK
    return {"id": u.id, "username": u.username, "name": u.display_name,
            "role": u.role, "site_id": u.site_id, "employee_no": u.employee_no,
            "personal": u.password_hash in (AD_PASSWORD_MARK, AD_AUTO_MARK)}


def _reload_session_user(user_id: int):
    db = SessionLocal()
    try:
        u = db.get(User, user_id)
        if not u or not u.active:
            return None
        return _session_user(u)
    finally:
        db.close()


# 寫入操作日誌（app/audit_log.py）：排在閒置檢查裡面，讀得到登入者，也看得到閒置登出後的結果
from .audit_log import AuditLogMiddleware  # noqa: E402
app.add_middleware(AuditLogMiddleware)
app.add_middleware(IdleSessionMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=SESSION_MAX_SECONDS,
    same_site="lax",
    https_only=HTTPS_ONLY,
)


from .deps import get_db, need_login  # noqa: E402  搬自雲端的路由模組也用同一份


def _board_user(request: Request):
    """看板類路由的登入者：要登入（免登入模式下匿名也行，匿名＝看得到全部工地，見 site_scope）。"""
    if not PUBLIC_DASHBOARD:
        return need_login(request)
    return current_user(request)


@app.get("/api/board-sites")
def board_sites(request: Request, db: Session = Depends(get_db)):
    user = _board_user(request)
    q = site_scope.filter_site(db.query(Site).filter(Site.active == True),  # noqa: E712
                               Site.id, user, anonymous_all=PUBLIC_DASHBOARD)
    return [{"id": s.id, "code": s.code, "name": s.name}
            for s in q.order_by(Site.sort_order, Site.id)]


@app.get("/api/site-board/{site_id}")
def read_site_board(site_id: int, request: Request, db: Session = Depends(get_db)):
    user = _board_user(request)
    site_scope.need_site(user, site_id, "工地", anonymous_all=PUBLIC_DASHBOARD)
    site = db.get(Site, site_id)
    if not site or not site.active:
        raise HTTPException(404, "工地不存在或已停用")
    result = board_payload(site)
    result["management_url"] = os.environ.get("CLOUD_API_URL", "").rstrip("/")
    return result


def _need_board_editor(session, user, site_id: int) -> None:
    """看板設定的維護權限：管理員，或看得到這個工地的職安人員、主管（同一個工務所的工地互通，見 site_scope）。
    角色與是否停用以資料庫為準（session 最多晚 60 秒）。"""
    if not user or not user.active or not (user.role == "admin" or (
            user.role in ("safety", "manager")
            and site_scope.allowed({"role": user.role, "site_id": user.site_id}, site_id))):
        raise HTTPException(403, "僅管理員或所屬工地（含同一工務所）的職安人員、主管可維護")


@app.post("/api/site-board/{site_id}")
def save_site_board(site_id: int, request: Request, payload: dict = Body(...),
                    db: Session = Depends(get_db)):
    session = need_login(request)
    user = db.get(User, session["id"])
    _need_board_editor(session, user, site_id)
    if os.environ.get("CLOUD_API_URL", "").strip():
        raise HTTPException(409, "請至雲端填報站維護，設定將隨表單同步帶回")
    site = db.get(Site, site_id)
    if not site or not site.active:
        raise HTTPException(404, "工地不存在或已停用")
    revision = payload.get("revision")
    if type(revision) is not int or revision < 0:
        raise HTTPException(400, "設定版本格式錯誤")
    try:
        config = validate_config(payload.get("config"))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    config["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    changed = db.query(Site).filter(Site.id == site_id,
        func.coalesce(Site.board_revision, 0) == revision).update({
        Site.board_config: json.dumps(config, ensure_ascii=False),
        # 這一頁載入的內容已含地端覆寫，存檔後就是正式設定：覆寫功成身退
        Site.board_local: None,
        Site.board_revision: revision + 1}, synchronize_session=False)
    if not changed:
        db.rollback()
        raise HTTPException(409, "其他人已更新，請重新載入再編輯")
    db.commit()
    db.refresh(site)
    return board_payload(site)


@app.post("/api/site-board/{site_id}/cctv-mode")
def save_board_cctv_mode(site_id: int, request: Request, payload: dict = Body(...),
                         db: Session = Depends(get_db)):
    """看板監視器格的預設顯示。地端專屬設定，看板其他設定改在雲端維護時也照樣能在這裡存。"""
    session = need_login(request)
    user = db.get(User, session["id"])
    _need_board_editor(session, user, site_id)
    if not cctv.snap_configured():
        raise HTTPException(404, "這台主機沒有設定監視器")
    mode = payload.get("mode")
    if mode not in CCTV_MODES:
        raise HTTPException(400, "監視器格顯示方式錯誤")
    site = db.get(Site, site_id)
    if not site or not site.active:
        raise HTTPException(404, "工地不存在或已停用")
    site.board_cctv_mode = mode
    db.commit()
    return {"cctv_mode": mode}


# ---------------------------------------------------------------------------
# 工地看板的「外部來源」三段：地端 board_data 與雲端排程 runner
# （backend/cloud-runner/run_external.py）共用同一份組裝邏輯——兩邊輸出的
# 欄位必須一致，雲端合併時才不用再轉換，也不會各改各的而靜默分歧。
# ---------------------------------------------------------------------------
def _site_filter(column, codes):
    """codes＝None：不依工地過濾（沒設工務所的單一工地部署、雲端排程）；否則限這幾個工地代碼。"""
    if codes is None:
        return ()
    return (column.in_(sorted(codes)),) if codes else (column == "\x00never",)


def worklog_section(db: Session, today: date, codes=None):
    """本日出工。回傳 (WorkLog 物件清單, 看板用 dict)，物件清單供危害對應。
    codes＝看板工地的工務所（projects.scope_codes）；None＝不過濾。"""
    # 0 人＝施工回報更正版把這家改成沒出工（見 collectors/worklog.py），不上牆；
    # 人數未知（None）的照常顯示
    wl = [w for w in (db.query(WorkLog).filter(WorkLog.report_date == today,
                                               *_site_filter(WorkLog.site_code, codes))
                      .order_by(WorkLog.building, WorkLog.vendor).all())
          if w.headcount != 0]
    # 今天才收到、日期卻寫之前的：多半沿用範本忘了改日期。不自動搬到今天（也可能是
    # 真的補報昨天），列出來讓填表的人判斷。今天已有回報的不列：發錯日期馬上重發是常態
    start = datetime(today.year, today.month, today.day)
    reported = {w.vendor for w in wl}
    late = {}
    for w in (db.query(WorkLog).filter(WorkLog.report_date < today, WorkLog.reported_at >= start,
                                       *_site_filter(WorkLog.site_code, codes))
              .order_by(WorkLog.reported_at).all()):
        if w.vendor not in reported:
            late[(w.vendor, w.report_date)] = w
    return wl, {
        "date": today.isoformat(),
        "total": sum(w.headcount or 0 for w in wl),
        "late": [{"vendor": v, "report_date": d.isoformat()} for v, d in late],
        "rows": [{
            "building": w.building, "vendor": w.vendor, "trade": w.trade,
            "headcount": w.headcount, "supervisor": w.supervisor,
            "tasks": w.tasks,
            # 寫入時算好的工種（app/trade_class.py）；前端有這兩欄就不自己再判一次
            "trade_class": w.trade_class, "trade_class_by": w.trade_class_by,
            "reported_at": (w.reported_at.isoformat(timespec="minutes")
                            if w.reported_at else None),
        } for w in wl],
    }


def hazards_section(worklogs, tasks=()) -> list:
    """今日作業危害告知：出工的工種與施作項目＋列控表今日進行中的葉工項，
    經 work_hazards 對應出「應注意危害」。只做提示不做判定（對不到關鍵字
    的作業不硬湊）。雲端沒有列控表，tasks 傳空。"""
    hazard_map = {}          # 危害 → 觸發它的作業來源（去重、保序）

    def note(text, source):
        for hz in hazards_of(text or ""):
            lst = hazard_map.setdefault(hz, [])
            if source not in lst and len(lst) < 6:
                lst.append(source)

    for w in worklogs:
        note(f"{w.trade or ''} {w.tasks or ''}",
             w.vendor + (f"（{w.building}）" if w.building else ""))
    labels = projects.labels() or BUILDING_LABELS
    for t in tasks:
        bld = labels.get(t.site_code)
        note(t.name, t.name[:16] + (f"（{bld}）" if bld else ""))
    # measures：該危害的法定應辦事項（含條號），牆上的危害面板逐項列出
    return sorted([{"label": k, "sources": v, "measures": guide_of(k)}
                   for k, v in hazard_map.items()],
                  key=lambda x: -len(x["sources"]))


def gate_headcount(db: Session, primary_code: str) -> Optional[dict]:
    """門禁（人臉辨識／門禁資料庫）的在場、進場、出場人數，取一小時內最新一筆。

    以看板工地所屬工務所的主場站為準（呼叫端傳入），解析不到就回 None（不顯示）——
    退回全公司加總會把總和放在單一工地名稱底下，疏散時會照著錯的數字點名。
    """
    head_since = datetime.now() - timedelta(hours=1)
    rows = (db.query(DeviceReading)
            .filter(DeviceReading.device_type == "people",
                    DeviceReading.reading_at >= head_since)
            .order_by(DeviceReading.reading_at.desc()).all())
    out: dict = {}
    seen = set()
    for r in rows:
        if primary_code and r.site_code != primary_code:
            continue
        if r.metric in seen:
            continue
        seen.add(r.metric)
        out[r.metric] = float(r.value_num) if r.value_num is not None else None
        out["reading_at"] = r.reading_at.isoformat(timespec="minutes")
    return out or None


def news_section(db: Session, limit: int = 8) -> list:
    return [{"title": n.title, "url": n.url,
             "published": n.published.isoformat() if n.published else None}
            for n in db.query(NewsItem)
            .order_by(NewsItem.published.desc(), NewsItem.id.desc())
            .limit(limit).all()]


def planned_tasks(db: Session, day: date, codes=None) -> list:
    """列控表當天進行中的葉工項。工地看板與監視器頁的「應注意危害」共用，
    兩個畫面對同一天才不會推出不同的危害清單。
    codes＝看板工地的工務所；None＝沒設工務所時沿用舊規則（BUILDING_LABELS 或主場站）。"""
    if codes is None:
        primary_code = BRANDING["primary_site_code"]
        codes = list(BUILDING_LABELS) or ([primary_code] if primary_code else [])
    codes = sorted(codes)
    if not codes:
        return []
    return (db.query(PlannedTask)
            .filter(PlannedTask.is_leaf == True,  # noqa: E712
                    PlannedTask.site_code.in_(codes),
                    PlannedTask.start_date <= day,
                    PlannedTask.end_date >= day).all())


@app.get("/api/board-data/{site_id}")
def board_data(site_id: int, request: Request, db: Session = Depends(get_db)):
    """工地看板的整頁資料。

    看板每分鐘輪詢一次，一次呼叫拿齊五個區塊（環境、缺失統計、出工、
    無災害工時、職安新知），不讓牆面打五支 API。
    """
    user = _board_user(request)
    site_scope.need_site(user, site_id, "工地", anonymous_all=PUBLIC_DASHBOARD)
    site = db.get(Site, site_id)
    if not site or not site.active:
        raise HTTPException(404, "工地不存在或已停用")
    today = date.today()
    # 出工、門禁、列控表、測站是工務所共用的來源：只放在工務所涵蓋的工地看板上，
    # 而且只放「這個工地所屬工務所」的——一個工務所的看板不能帶出另一個工務所的出工名單（見 projects、site_scope）
    shared = site_scope.site_in_project(site)
    codes = projects.scope_codes(site.code)          # None＝沒設工務所：不依工地過濾（單一工地部署）
    primary_code = projects.primary_of(site.code) if codes is not None else BRANDING["primary_site_code"]

    # 環境：看板顯示工務所主場站的測站；主場站沒有測站就取同工務所危害最高的一站
    env_all = environment_snapshot(db) if shared else []
    if codes is not None:
        # 沒對應到任何工務所的測站（WEATHER_SITE_MAP 漏寫）算第一個工務所的，與分組前一樣有退路
        allc = projects.all_codes()
        first = set(projects.groups()[0]["sites"]) if projects.groups() else set()
        env_all = [s for s in env_all
                   if s["site_code"] in codes or (codes == first and s["site_code"] not in allc)]
    # 工地自己的測站優先；氣象署鄰近測站（reference）只在沒有自己的測站時頂上
    station = (next((s for s in env_all if s["site_code"] == primary_code and not s.get("reference")), None)
               or next((s for s in env_all if s["site_code"] == primary_code), None)
               or (env_all[0] if env_all else None))

    # 缺失統計：與首頁 /api/findings/summary 同一份、同一口徑（不設時間窗）——
    # 同一間工務所兩個螢幕不能對同一個標籤給兩種數字。管理員不分工地，其他人只算自己的工地
    stats = finding_stats(db, site_scope.scope(user, anonymous_all=PUBLIC_DASHBOARD))

    # 本日出工（工務所 LINE 出工回報，collectors/worklog.py 解析落地）
    wl, worklog = worklog_section(db, today, codes) if shared else ([], {
        "date": today.isoformat(), "total": 0, "late": [], "rows": []})

    # 今日作業危害告知：出工＋列控表今日進行中的葉工項
    hazards = hazards_section(wl, planned_tasks(db, today, codes) if shared else [])

    # 無災害紀錄以「天」計：起算日當天算第 1 天，逐日累計；起算日
    # （出過事就改成復工日重算）與起算前已累計天數由看板維護頁提供。
    # 未設定（或還沒到）起算日就回 None、牆上顯示「—」並提示設定——
    # 這是訪客與稽核會當真的數字，用別的日期湊出來的值比空白更糟，
    # 而且會跨過沒登錄的事故繼續累加。
    board = board_payload(site)
    safety = board["config"].get("safety") or {}
    base_days = int(safety.get("base_days") or 0)
    start_raw = safety.get("start_date") or ""
    days = None
    if start_raw:
        start_d = date.fromisoformat(start_raw)
        if start_d <= today:
            days = base_days + (today - start_d).days + 1
    # 上月總出工（人日）：出工回報人數逐日加總
    first_this = today.replace(day=1)
    lm_end = first_this - timedelta(days=1)
    lm = (db.query(func.coalesce(func.sum(WorkLog.headcount), 0))
          .filter(WorkLog.report_date >= lm_end.replace(day=1),
                  WorkLog.report_date <= lm_end,
                  *_site_filter(WorkLog.site_code, codes)).scalar()) if shared else 0
    record = {
        "days": days,
        "last_month_mandays": int(lm or 0),
        "since": start_raw or None,
    }

    news = news_section(db)

    return {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "station": station, "stats": stats, "worklog": worklog,
            "record": record, "hazards": hazards, "news": news, "board": board,
            # 門禁在場人數（地端才有：設備在公司內網）；沒有讀數就是 None
            "headcount": gate_headcount(db, primary_code) if shared else None}


def clean_building(payload: dict):
    """棟別欄位淨化。資料庫此欄為 32 字（NVARCHAR(32)），超長值會讓寫入
    失敗——雲端同步側甚至會因一筆髒值整批 rollback、每輪重試同一批。
    表單送不出超長值，這裡擋的是直接打 API 的寫入。"""
    v = (payload.get("building") or "").strip()
    if len(v) > 32:
        raise HTTPException(400, "棟別長度不可超過 32 字")
    return v or None


def _save_data_url(data_url: str, folder: str, prefix: str) -> str:
    """把前端 canvas 的 data:image/png;base64,... 存成檔案，回傳相對路徑。"""
    m = re.match(r"data:image/(png|jpeg);base64,(.+)", data_url or "", re.S)
    if not m:
        raise HTTPException(status_code=400, detail="簽名格式錯誤")
    ext = "png" if m.group(1) == "png" else "jpg"
    name = f"{prefix}-{uuid.uuid4().hex[:12]}.{ext}"
    path = os.path.join(folder, name)
    with open(path, "wb") as f:
        f.write(base64.b64decode(m.group(2)))
    return os.path.relpath(path, BASE_DIR).replace("\\", "/")


# ==========================================================================
# 認證
# ==========================================================================
@app.post("/api/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    try:
        user = authenticate(username, password)
    except LoginError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    if not user:
        raise HTTPException(status_code=401,
                            detail=LOGIN_FAILED_MSG if AUTH_MODE == "ad" else "帳號或密碼錯誤")
    _start_session(request, user)
    return {"ok": True, "user": request.session["user"]}


def _start_session(request: Request, user, via: str = "password"):
    _end_session(request.session)                       # 同一個瀏覽器換人登入：舊的登入作廢
    now = int(time.time())
    request.session.update({
        "user": _session_user(user),
        "sid": secrets.token_urlsafe(16),               # 登出時記下，舊 cookie 再出現就作廢
        "iat": now, "seen": now, "chk": now,
        "via": via,                                     # windows＝自動登入（升管理員時要重新輸入密碼）
    })


@app.post("/api/activity")
def activity(request: Request):
    """網頁回報「有人在操作」（滑鼠、鍵盤、捲動，每分鐘最多一次），用來延長閒置登出的計時。
    計時本身在 IdleSessionMiddleware：POST 一律算活動。"""
    return {"ok": bool(current_user(request))}


def _password_url(target: str, extra: str = "") -> str:
    return ("/static/index.html?manual=1" + extra
            + (f"&next={quote(target)}" if target != "/static/home.html" else ""))


def _winauth_401(target: str, headers: dict) -> Response:
    """NTLM 握手要的 401。瀏覽器自動送 Windows 身分時看不到這頁；放棄（不是公司電腦、網址不在內部網站清單、
    帳密視窗按取消）時才會顯示，所以內容就是立刻轉到帳號密碼登入，不再多一頁要人點。"""
    import html
    url = html.escape(_password_url(target, "&note=nowin"))
    body = (f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={url}">'
            f'<title>登入</title><a href="{url}">改用帳號密碼登入</a>')
    return Response(body, status_code=401, media_type="text/html; charset=utf-8", headers=headers)


def _to_password(request: Request, target: str, kind: str, msg: str) -> Response:
    """自動登入沒成功：直接帶到帳號密碼登入頁（2026-11-11 使用者：中間那頁「無法自動登入」多點一次、沒有用）。
    原因放 session（不放網址：可能含部門等個人資料），登入頁取一次就清掉。
    kind：win＝這台電腦的 Windows 驗證不通、再試也一樣（登入頁記住，之後直接顯示帳密）；retry＝這一次沒成功
    （握手中斷等，下次照常再試）；account＝帳號本身被擋（未開通、離職、沒有角色、ERP 連不上——打密碼也會得到
    同樣結果，登入頁要講清楚）。"""
    request.session["login_note"] = {"kind": kind, "msg": msg[:300]}
    return RedirectResponse(_password_url(target, "&note=1"), status_code=302)


@app.get("/api/login/note")
def login_note(request: Request):
    """登入頁取自動登入失敗的原因（取一次就清掉）。"""
    return {"note": request.session.pop("login_note", None)}


def _server_port(request: Request):
    """本服務實際收到這個請求的埠（監聽 socket 的埠，不是用戶端可以亂填的 Host 標頭）。"""
    server = request.scope.get("server")
    return server[1] if server and len(server) > 1 else None


@app.get("/api/login/windows")
def login_windows(request: Request, next: str = "/static/home.html"):
    """用目前登入 Windows 的公司帳號自動登入（NTLM，見 app/winauth.py）。"""
    if AUTH_MODE != "ad":
        raise HTTPException(404, "未啟用公司帳號登入")
    from . import winauth

    target = next if next.startswith("/static/") and "//" not in next else "/static/home.html"
    header = request.headers.get("authorization", "")
    if not header:
        return _winauth_401(target, {"WWW-Authenticate": "NTLM"})
    client = request.scope.get("client") or ("?", 0)
    try:
        kind, value = winauth.step(tuple(client), header, tls=request.url.scheme == "https",
                                   server_port=_server_port(request))
    except winauth.WinAuthError as e:
        print(f"[auth] Windows 自動登入失敗：{e}")
        # 不回 401＋WWW-Authenticate：瀏覽器會改跳帳密視窗、一直重跳。直接帶去帳號密碼登入
        return _to_password(request, target, "win" if e.persistent else "retry", str(e))
    if kind == "challenge":
        return _winauth_401(target, {"WWW-Authenticate": value})

    domain, _, account = value.rpartition("\\")
    # 只認公司網域：本機的 Windows 帳號（或 Guest）也能通過 NTLM，不能讓它們對到公司帳號
    if not AD_DOMAIN or domain.lower() != AD_DOMAIN.lower():
        print(f"[auth] Windows 自動登入拒絕：非公司網域帳號 {value}")
        return _to_password(request, target, "win", "目前登入 Windows 的不是公司網域帳號")
    try:
        user = user_for_ad_account(account)
    except LoginError as e:
        return _to_password(request, target, "account", e.message)
    # 縱深防禦：管理員權限最大，自動登入萬一被中繼（見 winauth.py）損害也最大，
    # 所以管理員一律輸入密碼。真的要開放才設 WINAUTH_ALLOW_ADMIN=true。
    if user.role == "admin" and not WINAUTH_ALLOW_ADMIN:
        return RedirectResponse("/static/index.html?manual=1&admin=1"
                                + (f"&next={quote(target)}" if target != "/static/home.html" else ""),
                                status_code=302)
    _start_session(request, user, via="windows")
    print(f"[auth] Windows 自動登入：{user.username}")
    return RedirectResponse(target, status_code=302)


@app.get("/api/whoami/windows")
def whoami_windows(request: Request):
    """登不進去的人也能看的身分診斷：用目前登入 Windows 的帳號走一次自動登入的驗證（同一套防中繼與網域檢查），
    再逐段回報人員資料與角色判定。**只診斷、不登入、不建帳號**（管理員也一樣）；只回報握手證明的這個帳號，
    不接受帳號參數（否則等於讓人查別人、繞過登入失敗一律同一句話的設計）。"""
    from fastapi.responses import JSONResponse
    if AUTH_MODE != "ad":
        raise HTTPException(404, "未啟用公司帳號登入")
    from . import winauth
    from .auth import diagnose_ad_account

    def stage1_fail(status, reason, headers=None):
        return JSONResponse({"stage_auth": {"ok": False, "reason": reason}, "result": "會被擋下",
                             "note": "只診斷、不登入"}, status_code=status, headers=headers or {})

    header = request.headers.get("authorization", "")
    if not header:
        return stage1_fail(401, "瀏覽器沒有自動提供 Windows 帳號（網址請用主機名稱、不要用 IP；"
                                "或這台不是公司電腦）", {"WWW-Authenticate": "NTLM"})
    try:
        kind, value = winauth.step(tuple(request.scope.get("client") or ("?", 0)), header,
                                   tls=request.url.scheme == "https", server_port=_server_port(request))
    except winauth.WinAuthError as e:
        return stage1_fail(403, str(e))
    if kind == "challenge":
        return stage1_fail(401, "驗證中…", {"WWW-Authenticate": value})
    domain, _, account = value.rpartition("\\")
    if not AD_DOMAIN or domain.lower() != AD_DOMAIN.lower():
        return stage1_fail(403, f"目前登入 Windows 的不是公司網域帳號（{domain or '本機'}）")
    out = {"stage_auth": {"ok": True, "windows_account": value}, "note": "只診斷、不登入"}
    out.update(diagnose_ad_account(account))
    print(f"[auth] 身分診斷：{value} → {out['result']}（{out['reason']}）")
    return out


@app.post("/api/logout")
def logout(request: Request):
    _end_session(request.session)
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    user = current_user(request)
    # board：看板專用帳號（BOARD_ACCOUNTS），前端不啟動閒置登出
    return {"user": user, "board": bool(user) and is_board_account(user.get("username"))}


@app.get("/api/whoami")
def whoami(request: Request, db: Session = Depends(get_db), user=Depends(need_login)):
    """自我診斷：我是誰、怎麼登入的、ERP 現在會判成什麼（權限跟預期不同時先看這頁）。
    只回自己的資料。ERP 結果是即時重查的，角色要下次登入才會更新。"""
    from .auth import AD_AUTO_MARK, AD_PASSWORD_MARK
    from . import erp_authz
    row = db.get(User, user["id"])
    kind = {AD_PASSWORD_MARK: "公司帳號（手動開通，優先於 ERP）",
            AD_AUTO_MARK: "公司帳號（依 ERP 自動判定）"}.get(row.password_hash if row else "", "本機帳號")
    out = {"user": user, "login_kind": kind, "auth_mode": AUTH_MODE, "erp": None}
    if AUTH_MODE == "ad" and row and row.password_hash in (AD_PASSWORD_MARK, AD_AUTO_MARK)             and erp_authz.configured():
        try:
            d = erp_authz.decide(row.username, os.environ.get("PRIMARY_SITE_CODE", "").strip())
            out["erp"] = {k: d[k] for k in ("source", "emp_no", "dept", "on_job", "erp", "unmapped",
                                            "role", "site_code", "stopped_at", "reason")}
        except erp_authz.ErpUnavailable as e:
            out["erp"] = {"error": str(e)}
    return out


# ==========================================================================
# 主檔
# ==========================================================================
@app.get("/api/sites")
def list_sites(db: Session = Depends(get_db), user=Depends(need_login)):
    # 布林欄位一律用 == True；.is_(True) 在 SQL Server 會編譯成不合法的 `IS 1`
    #
    # 「填報只列主場站」是填報頁自己的事（frontend/common.js 的 fillableSites），這裡不過濾。
    # 但依工地隔離（site_scope，2026-11-13）：管理員拿完整主檔（匯入、補登工具要用管理員帳號）；
    # 其他人只有自己綁的工地——選得到別的工地，送出也會被擋，不如一開始就不列
    # department、sort_order：前端工地下拉依事業處分組、依排序顯示（同雲端 /api/sites）
    q = site_scope.filter_site(db.query(Site).filter(Site.active == True), Site.id, user)  # noqa: E712
    return [{"id": s.id, "code": s.code, "name": s.name, "department": s.department,
             "sort_order": s.sort_order or 0}
            for s in q.order_by(Site.sort_order, Site.id).all()]


@app.get("/api/vendors")
def list_vendors(db: Session = Depends(get_db), user=Depends(need_login)):
    return [{"id": v.id, "code": v.code, "name": v.name}
            for v in db.query(Vendor).filter(Vendor.active == True)  # noqa: E712
            .order_by(Vendor.name).all()]


@app.post("/api/vendors/resolve")
def resolve_vendor(payload: dict = Body(...), db: Session = Depends(get_db),
                   user=Depends(need_login)):
    """依名稱取得廠商，不存在就建立。

    協力商在各工地差異很大且會隨工程階段更換，不可能由管理員預先維護齊全，
    因此填報時允許現場直接輸入新廠商名稱。這裡必須建立正式的廠商資料
    （而非存成自由文字），否則儀表板的「廠商缺失排行」會漏統計。
    """
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "廠商名稱不可為空")
    if len(name) > 128:
        raise HTTPException(400, "廠商名稱過長")

    # 比對時忽略大小寫與前後空白，避免同一家廠商因輸入差異被建成兩筆
    existing = next(
        (v for v in db.query(Vendor).all() if v.name.strip().lower() == name.lower()),
        None)
    if existing:
        if not existing.active:
            existing.active = True
            db.commit()
        return {"id": existing.id, "code": existing.code, "name": existing.name,
                "created": False}

    v = Vendor(code=f"TMP-{uuid.uuid4().hex[:12]}", name=name, active=True)
    db.add(v)
    db.commit()
    v.code = f"V{v.id:03d}"
    db.commit()
    return {"id": v.id, "code": v.code, "name": v.name, "created": True}


@app.get("/api/forms")
def list_forms(db: Session = Depends(get_db), user=Depends(need_login)):
    rows = db.query(FormTemplate).filter(FormTemplate.active == True)\
        .order_by(FormTemplate.form_code).all()  # noqa: E712
    return [{"form_code": f.form_code, "title": f.title, "short_name": f.short_name,
             "form_type": f.form_type, "item_count": f.item_count} for f in rows]


@app.get("/api/forms/{form_code}")
def get_form(form_code: str, db: Session = Depends(get_db), user=Depends(need_login)):
    f = db.get(FormTemplate, form_code)
    if not f:
        raise HTTPException(404, "查無此表單")
    return {
        "form_code": f.form_code, "title": f.title, "form_type": f.form_type,
        "items": [{"id": i.id, "seq": i.seq, "category": i.category,
                   "hazard_code": i.hazard_code, "hazard_label": i.hazard_label,
                   "text": i.text} for i in f.items],
    }


# 巡檢單、協議表的填單／清單／PDF、簽核、修改、已填單據：見 forms_flow.py（搬自雲端）。
# 舊版單張讀取 GET /api/inspections/{id} 已移除（2026-11-10）：沒有畫面或工具使用，
# 讀單一律走簽核頁、修改頁的 /api/sign、/api/edit

# ==========================================================================
# 缺失
# ==========================================================================
@app.get("/api/findings")
def list_findings(site_id: int = None, status: str = None, overdue: bool = False,
                  days: int = 30, db: Session = Depends(get_db), user=Depends(need_login)):
    q = site_scope.filter_site(db.query(Finding).filter(
        Finding.found_at >= datetime.now() - timedelta(days=days)), Finding.site_id, user)
    if site_id:
        q = q.filter(Finding.site_id == site_id)
    # 未結案、逾期都要在 LIMIT 之前篩：先取 500 筆再篩，舊的未結案會被截掉、
    # 清單筆數就對不上首頁數字。逾期條件與 Finding.is_overdue／finding_stats 一致
    if status == "unclosed":
        q = q.filter(Finding.status.in_(("open", "fixed")))
    elif status:
        q = q.filter(Finding.status == status)
    if overdue:
        q = q.filter(Finding.action_type == "scheduled", Finding.due_date.isnot(None),
                     ~Finding.status.in_(("verified", "closed")),
                     Finding.due_date < date.today())
    rows = q.order_by(Finding.found_at.desc()).limit(500).all()
    return [{
        "id": f.id, "no": f"F{f.id:06d}", "site": f.site.name, "site_id": f.site_id,
        "building": f.building,
        "source": f.source, "found_at": f.found_at.isoformat(timespec="minutes"),
        "location": f.location, "hazard_code": f.hazard_code,
        "hazard_label": f.hazard_label, "description": f.description,
        "vendor": f.vendor.name if f.vendor else None,
        "responsible_person": f.responsible_person, "severity": f.severity,
        "action_type": f.action_type,
        "due_date": f.due_date.isoformat() if f.due_date else None,
        "status": f.status, "overdue": f.is_overdue,
        "photo_before": f.photo_before, "photo_after": f.photo_after,
        # 改善說明與時間：缺失清單顯示「改善：…」（同雲端 shapeFinding）
        "fix_note": f.fix_note,
        "fixed_at": f.fixed_at.isoformat(timespec="seconds") if f.fixed_at else None,
        "verified_at": f.verified_at.isoformat(timespec="seconds") if f.verified_at else None,
        # 處置可複選、覆驗退回紀錄：前端已會顯示，地端先前沒回傳
        "dispositions": [d for d in (f.dispositions or "").split(",") if d],
        "penalty": float(f.penalty) if f.penalty is not None else None,
        "review_note": f.review_note,
        # 缺失連回開立它的單據（同雲端 shapeFinding）。切換前單據頁不開放（簽核路由回 404），
        # 給了連結只會點到錯誤頁，所以不給
        "doc_url": None if not FORMS_ONPREM else (
            f"/static/sign.html?kind=inspection&id={f.inspection_id}" if f.inspection_id
            else f"/static/sign.html?kind=coordination&id={f.coordination_id}"
            if f.coordination_id else None),
        # 雲端同步來、內網還沒切換：正本在雲端，這裡只能看（見 _guard_cloud_finding）
        "cloud_locked": bool(f.cloud_id) and not FORMS_ONPREM,
    } for f in rows]


@app.post("/api/findings")
def create_finding(payload: dict = Body(...), db: Session = Depends(get_db),
                   user=Depends(need_login)):
    action = payload.get("action_type", "onsite")
    due = payload.get("due_date")
    try:
        site_id = int(payload["site_id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "請選擇工地")
    site_scope.need_site(user, site_id, "工地")
    f = Finding(
        site_id=site_id, building=clean_building(payload),
        source=payload.get("source", "audit"),
        found_at=datetime.now(), location=payload.get("location"),
        hazard_code=payload.get("hazard_code", "OTHER"),
        hazard_label=payload.get("hazard_label", "其他"),
        description=payload["description"],
        vendor_id=int(payload["vendor_id"]) if payload.get("vendor_id") else None,
        responsible_person=payload.get("responsible_person"),
        severity=payload.get("severity", "minor"), action_type=action,
        due_date=date.fromisoformat(due) if due and action == "scheduled" else None,
        photo_before=payload.get("photo_before"), created_by=user["id"],
    )
    if action == "onsite":
        f.mark_fixed_onsite(payload.get("fix_note"))
    db.add(f)
    db.commit()
    return {"ok": True, "finding_id": f.id}


def _guard_cloud_finding(f) -> None:
    """還沒切換到內網填報（FORMS_ONPREM 關）時，從雲端同步來的缺失正本在雲端：
    在內網回報改善、覆驗，雲端不會知道，兩邊從此不一致；雲端那筆之後一有更新，
    同步（每天 10:00、18:00）又會把內網的修改蓋回雲端的值。所以只能看，改要到手機版（雲端）。
    切換後（FORMS_ONPREM 開）內網就是正本，照常可改。內網自己開的缺失（監視器、缺失清單開立）不受影響。"""
    if f is not None and f.cloud_id and not FORMS_ONPREM:
        raise HTTPException(409, "這筆缺失來自手機填報（雲端），請到手機版處理；內網切換後即可在這裡處理")


@app.post("/api/findings/{fid}/fix")
def fix_finding(fid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                user=Depends(need_login)):
    f = db.get(Finding, fid)
    if not f or not site_scope.allowed(user, f.site_id):
        raise HTTPException(404, "查無此缺失")
    _guard_cloud_finding(f)
    note = str(payload.get("fix_note") or "").strip()
    photo = payload.get("photo_after") or None
    if not note and not photo:
        raise HTTPException(400, "請附改善後照片或改善說明")
    # 狀態條件寫在 UPDATE 裡（同雲端）：另一人剛覆驗結案時，舊頁面送來的改善回報
    # 不能把已結案的缺失拉回待複驗
    vals = {"fixed_at": datetime.now(), "fix_note": note or None, "status": "fixed",
            "updated_at": datetime.now()}
    if photo:
        vals["photo_after"] = photo
    n = (db.query(Finding).filter(Finding.id == fid, Finding.status.in_(("open", "fixed")))
         .update(vals, synchronize_session=False))
    db.commit()
    if not n:
        raise HTTPException(409, "這筆缺失已結案，不能再回報改善")
    return {"ok": True}


@app.post("/api/findings/{fid}/verify")
def verify_finding(fid: int, db: Session = Depends(get_db), user=Depends(need_login)):
    if user["role"] not in ("safety", "manager", "admin"):
        raise HTTPException(403, "僅職安人員或主管可複驗")
    f = db.get(Finding, fid)
    if not f or not site_scope.allowed(user, f.site_id):
        raise HTTPException(404, "查無此缺失")
    _guard_cloud_finding(f)
    # 只能對「待複驗」的缺失按（同雲端）：另一人剛退回、或還在改善中的，
    # 舊頁面上的「覆驗通過」不能把沒改善的缺失直接結案
    n = (db.query(Finding).filter(Finding.id == fid, Finding.status == "fixed")
         .update({"verifier_id": user["id"], "verified_at": datetime.now(), "status": "closed",
                  "updated_at": datetime.now()}, synchronize_session=False))
    db.commit()
    if not n:
        raise HTTPException(409, "只能複驗「待複驗」的缺失，請先回報改善")
    return {"ok": True}


@app.post("/api/findings/{fid}/reject")
def reject_finding(fid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                   user=Depends(need_login)):
    if user["role"] not in ("safety", "manager", "admin"):
        raise HTTPException(403, "僅職安人員或主管可複驗")
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        raise HTTPException(400, "請填寫覆驗不通過的原因")
    if len(reason) > 200:
        raise HTTPException(400, "原因請在 200 字以內")
    f = db.get(Finding, fid)
    if not f or not site_scope.allowed(user, f.site_id):
        raise HTTPException(404, "查無此缺失")
    _guard_cloud_finding(f)
    if f.status != "fixed":
        raise HTTPException(409, "只能退回「待複驗」的缺失")
    # 與雲端相同：前次改善說明與照片移進紀錄，下次回報才不會沿用被退回的照片
    note = f"{datetime.now():%m/%d %H:%M} 覆驗未通過（{user.get('name') or ''}）：{reason}"
    if f.fix_note:
        note += f"；前次改善說明：{f.fix_note}"
    if f.photo_after:
        note += "；前次改善照片：" + f.photo_after.replace("\n", "、")
    f.review_note = "\n".join(x for x in (f.review_note, note) if x)
    f.status, f.fixed_at, f.fix_note, f.photo_after = "open", None, None, None
    db.commit()
    return {"ok": True}


# ==========================================================================
# 檔案上傳
# ==========================================================================
@app.post("/api/upload/photo")
async def upload_photo(file: UploadFile = File(...), user=Depends(need_login)):
    ext = os.path.splitext(file.filename or "")[1].lower() or ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(400, "僅接受 jpg / png / webp")
    name = f"{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:12]}{ext}"
    path = os.path.join(PHOTO_DIR, name)
    with open(path, "wb") as f:
        f.write(await file.read())
    # 回傳可直接放進 href 的網址（/uploads/<相對 UPLOAD_DIR 的路徑>，由 serve_upload 提供）。
    # 不能相對 BASE_DIR：UPLOAD_DIR 可用環境變數指到別處，相對路徑會變成 /../../…
    return {"ok": True, "path": "/uploads/photos/" + name}


# ---------------------------------------------------------------------------
# 監視器判讀：隨機截圖＋初判＋現場查核（見 docs/監視器危害辨識.md）
#
# 看板與監視器頁在內網免登入模式（PUBLIC_DASHBOARD）下可以看判讀截圖；
# 查核人員姓名、排除原因、查核單 PDF、確認／排除等動作一律要登入。
# 沒設定隨機截圖（CCTV_SNAP_SOURCES）的主機與工地檢視器，整組回 404，
# 前端看 branding.cctv_hazards 就不會呼叫。
# ---------------------------------------------------------------------------
def _cctv_sites_for(request: Request, safe: bool = False) -> list:
    """這個人看得到的監視器工地（依設定順序）。每個工務所各有自己的 NVR（2026-12-16 起），
    只看得到自己工務所的；管理員與內網免登入的牆面（PUBLIC_DASHBOARD）全部看得到，
    其他未登入的請求看不到任何一個。
    safe＝設定檔 CCTV_SNAP_SOURCES 寫錯時當作沒有監視器（品牌設定、首頁動態這種每頁都打的
    API 不能因為監視器設定有錯就整個失敗；監視器頁本身仍回錯誤讓人看到）。"""
    try:
        sites = cctv.snap_site_codes()
    except Exception as e:                              # noqa: BLE001
        if not safe:
            raise
        print(f"[cctv] CCTV_SNAP_SOURCES 讀不出來，監視器功能暫停：{str(e)[:160]}")
        return []
    user = current_user(request)
    if not user:
        return sites if PUBLIC_DASHBOARD else []
    if site_scope.unrestricted(user):
        return sites
    with SessionLocal() as db:
        return [c for c in sites if site_scope.sees_project(db, user, code=c)]


def _cctv_gate(request: Request, site: Optional[str] = None) -> str:
    """監視器路由的關卡。回傳要看的監視器工地代碼：site 有給就檢查看不看得到，
    沒給就取這個人看得到的第一個。看不到一律 404（不洩漏別的工地有監視器）。"""
    if not cctv.snap_configured():
        raise HTTPException(status_code=404, detail="這台主機沒有設定監視器截圖")
    user = current_user(request)
    if not PUBLIC_DASHBOARD and not user:
        raise HTTPException(status_code=401, detail="請先登入")
    # 監視器是工務所共用的來源：綁在該工務所的工地（或管理員）才看得到（site_scope）
    visible = _cctv_sites_for(request)
    if site:
        if site not in visible:
            raise HTTPException(status_code=404, detail="這個工地沒有監視器")
        return site
    if not visible:
        raise HTTPException(status_code=404, detail="這個工地沒有監視器")
    return visible[0]


def _cctv_board_site(request: Request, db: Session, site: Optional[str], site_id: Optional[int]):
    """看板與缺失清單帶 site_id：那個工地本身有監視器就看它的，沒有就回 None（呼叫端回空清單）。"""
    if site_id is not None:
        st = db.get(Site, site_id)
        code = (st.code or "").strip() if st else ""
        if code not in cctv.snap_site_codes():
            _cctv_gate(request)
            return None
        site = code
    return _cctv_gate(request, site)


def _cctv_site_writer(db: Session, user, site_code: str) -> None:
    """確認屬實會在監視器所在的工地開缺失、排除會記在那個工地的判讀上：要看得到那個工地才能做
    （管理員、或同一個工務所的人——工務所的工地互通，見 site_scope）。"""
    if not _is_cctv_site_writer(db, user, site_code):
        raise HTTPException(status_code=403, detail="監視器屬於另一個工地，請由該工地的人員查核")


def _is_cctv_site_writer(db: Session, user, site_code: Optional[str] = None) -> bool:
    site = db.query(Site).filter(Site.code == (site_code or cctv.snap_site_code())).first()
    return site_scope.allowed(user, site.id if site else None)


def _cctv_record_gate(request: Request, db: Session, code: Optional[str], detail: str) -> str:
    """以截圖或初判項目編號進來的路由：依那筆資料自己的工地判斷看不看得到。
    不要求工地還在目前的監視器設定裡——NVR 拿掉或改過 CCTV_SNAP_SITE 之後，
    舊截圖與查核單（保存三年）仍要讀得到。查無此筆與屬於看不到的工地回同一個 404，不洩漏有沒有這筆。"""
    if not cctv.snap_configured():
        raise HTTPException(status_code=404, detail="這台主機沒有設定監視器截圖")
    user = current_user(request)
    if not PUBLIC_DASHBOARD and not user:
        raise HTTPException(status_code=401, detail="請先登入")
    if code is None:
        raise HTTPException(status_code=404, detail=detail)
    if user and user.get("role") != site_scope.ADMIN and not site_scope.sees_project(db, user, code=code):
        raise HTTPException(status_code=404, detail=detail)
    return code


def _cctv_finding_gate(request: Request, db: Session, finding_id: int) -> str:
    """以初判項目編號進來的路由：項目所在工地要看得到。"""
    return _cctv_record_gate(request, db, cctv_hazards.finding_site(db, finding_id),
                             "查無此項目，或該截圖已重新判讀")


def _cctv_snapshot_gate(request: Request, db: Session, snapshot_id: int) -> str:
    return _cctv_record_gate(request, db, cctv_hazards.snapshot_site(db, snapshot_id), "查無此截圖")


def _logged_in(request: Request) -> bool:
    return bool(current_user(request))


def _sev(sev: int) -> int:
    return max(1, min(3, sev))


def _jpeg_or_304(request: Request, tag: str, data_fn):
    """有 ETag 的影像回應：瀏覽器帶同一個 If-None-Match 就回 304，不重算也不重傳。"""
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers={"ETag": tag})
    data = data_fn()
    if data is None:
        # 檔案可能已依保留天數刪除，判讀紀錄還在
        raise HTTPException(status_code=404, detail="截圖檔已不存在")
    # private＋no-cache：可以存、每次先問；沒變就是一個 304
    return Response(content=data, media_type="image/jpeg",
                    headers={"ETag": tag, "Cache-Control": "private, no-cache"})


@app.get("/api/cctv-hazards")
def cctv_hazards_overview(request: Request, day: Optional[str] = None, site: Optional[str] = None,
                          db: Session = Depends(get_db)):
    """site＝哪個工地的監視器（每個工務所各一組）；不給＝看得到的第一個。"""
    code = _cctv_gate(request, site)
    try:
        d = date.fromisoformat(day) if day else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式應為 YYYY-MM-DD")
    codes = projects.scope_codes(code)                  # 應注意危害只看這個工務所的出工與列控表
    wl, _ = worklog_section(db, d, codes)
    out = cctv_hazards.overview(db, d, hazards_section(wl, planned_tasks(db, d, codes)),
                                full=_logged_in(request), site=code)
    out["site_code"] = code
    out["sites"] = _cctv_sites_for(request)
    return out


@app.get("/api/cctv-hazards/snapshot/{snapshot_id}")
def cctv_hazards_snapshot(snapshot_id: int, request: Request, db: Session = Depends(get_db)):
    _cctv_snapshot_gate(request, db, snapshot_id)
    detail = cctv_hazards.snapshot_detail(db, snapshot_id, full=_logged_in(request))
    if detail is None:
        raise HTTPException(status_code=404, detail="查無此截圖")
    return detail


@app.get("/api/cctv-hazards/image/{snapshot_id}")
def cctv_hazards_image(snapshot_id: int, request: Request, w: Optional[int] = None,
                       db: Session = Depends(get_db)):
    """原始截圖。w＝縮小寬度（監視器頁卡片用 640，框由前端以比例座標疊上）。"""
    _cctv_snapshot_gate(request, db, snapshot_id)
    s = db.get(CctvSnapshot, snapshot_id)
    path = cctv_hazards.image_path(s) if s else None
    if path is None:
        raise HTTPException(status_code=404, detail="截圖檔已不存在")
    if w:
        tag, data = cctv_hazards.resized_original(s, max(160, min(w, 1920)))
        return _jpeg_or_304(request, tag, lambda: data)
    # 截圖拍完就不會變，可以放心讓瀏覽器快取
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/cctv/live/{camera}")
def cctv_live(camera: str, request: Request):
    """工地看板「即時畫面」用：隨機截圖設定中的畫面即時取一張（伺服器端快取 3 秒）。"""
    code = cctv.camera_site(camera)
    if code is None or code not in _cctv_sites_for(request):
        _cctv_gate(request)
        # 沒有這個畫面、與畫面屬於看不到的工地回同一個訊息
        raise HTTPException(status_code=404, detail=f"畫面 {camera} 不在設定內")
    try:
        data, at = cctv.live_snapshot(camera)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:                              # noqa: BLE001
        # 例外原文可能含主機位址，只進伺服器記錄，不回給免登入的牆面
        print(f"[cctv] 即時畫面 {camera} 取像失敗：{e}")
        raise HTTPException(status_code=503, detail="取像失敗，請查看伺服器記錄")
    return Response(content=data, media_type="image/jpeg", headers={
        "Cache-Control": "no-store",
        # 前端據此顯示取像時間，看得出畫面是不是卡住了
        "X-Captured-At": datetime.fromtimestamp(at).isoformat(timespec="seconds"),
    })


@app.get("/api/cctv/live-cameras")
def cctv_live_cameras(request: Request, site: Optional[str] = None):
    """即時六格頁用：隨機截圖設定中的畫面清單（不含網址帳密），依設定順序。
    site＝哪個工地的（不給＝看得到的第一個）；sites＝這個人看得到的監視器工地（頁面切換用）。"""
    code = _cctv_gate(request, site)
    return {"site_code": code, "sites": _cctv_sites_for(request), "cameras": cctv.snap_cameras(code)}


@app.get("/api/cctv-hazards/alerts")
def cctv_hazards_alerts(request: Request, site_id: Optional[int] = None, sev: int = 2,
                        site: Optional[str] = None, db: Session = Depends(get_db)):
    """看板用：待查核項目＋各畫面最新判讀。規則見 cctv_hazards 模組說明。"""
    code = _cctv_board_site(request, db, site, site_id)
    if code is None:
        return {"site_code": None, "items": [], "cameras": [], "suppressed": 0}
    return cctv_hazards.alerts(db, site_id=site_id, min_severity=_sev(sev), site=code)


@app.get("/api/cctv-hazards/annotated/{snapshot_id}")
def cctv_hazards_annotated(snapshot_id: int, request: Request, f: Optional[int] = None,
                           sev: int = 1, w: Optional[int] = None, db: Session = Depends(get_db)):
    """畫好危害框與編號的截圖。f＝只強調某一項；w＝寬度（縮圖用 320～480）。

    ETag 由（截圖、最新判讀、強調項、門檻、寬度）組成，先算 ETag 再決定要不要畫：
    看板每 15 秒換圖、縮圖重新整理，只要判讀沒變都是 304。
    """
    _cctv_snapshot_gate(request, db, snapshot_id)
    width = cctv_hazards._clamp_width(w)
    hit = cctv_hazards.annotated_etag(db, snapshot_id, f, _sev(sev), width)
    if hit is None:
        raise HTTPException(status_code=404, detail="查無此截圖")
    tag, s, rv = hit
    return _jpeg_or_304(request, tag, lambda: cctv_hazards.annotated_bytes(
        db, tag, s, rv, f, _sev(sev), width))


@app.get("/api/cctv-hazards/item/{finding_id}")
def cctv_hazards_item(finding_id: int, request: Request, db: Session = Depends(get_db),
                      user=Depends(need_login)):
    """單一初判項目：缺失清單從監視器頁連過來時，不在待查核清單裡也能查核。"""
    _cctv_finding_gate(request, db, finding_id)
    item = cctv_hazards.item_detail(db, finding_id)
    if item is None:
        raise HTTPException(status_code=404, detail="查無此項目，或該截圖已重新判讀")
    return item


@app.get("/api/cctv-hazards/finding/{finding_id}/report.pdf")
def cctv_hazards_report(finding_id: int, request: Request, db: Session = Depends(get_db),
                        user=Depends(need_login)):
    """單一危害項目的查核單 PDF。即時產生、不存檔：資料都在資料庫，
    隨時可重產；查核後的紙本簽名掃描才是要留存的紀錄。已查核的帶出結果與缺失單號。"""
    _cctv_finding_gate(request, db, finding_id)
    ctx = cctv_hazards.report_context(db, finding_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="查無此項目，或該截圖已重新判讀")
    return Response(content=build_cctv_check_pdf(ctx), media_type="application/pdf",
                    headers={"Content-Disposition":
                             f'inline; filename="CV-{finding_id:06d}.pdf"',
                             "Cache-Control": "no-store"})


@app.get("/api/cctv-hazards/checks")
def cctv_hazards_checks(request: Request, site_id: Optional[int] = None, site: Optional[str] = None,
                        db: Session = Depends(get_db), user=Depends(need_login)):
    """缺失清單「監視器初判・待查核」：待查核（與看板同一份）＋今日已處理。
    沒指定工地時，看得到的每個監視器工地都列（每個工務所各自的待查核）。"""
    if site_id is None and not site:
        codes = [_cctv_gate(request, c) for c in _cctv_sites_for(request)] or [_cctv_gate(request)]
    else:
        code = _cctv_board_site(request, db, site, site_id)
        codes = [code] if code else []
    pending, handled, suppressed = [], [], 0
    for code in codes:
        a = cctv_hazards.alerts(db, site_id=site_id, min_severity=2, site=code)
        pending += [dict(x, site_code=code) for x in a["items"]]
        suppressed += a["suppressed"]
        handled += [dict(x, site_code=code) for x in cctv_hazards.handled_today(db, site_id=site_id, site=code)]
    # 多個工地串起來後要重排：首頁取第一項當 KPI、只列前幾項，別的工地的高危害不能排在後面
    pending.sort(key=lambda x: (-x["severity"], x["taken_date"], x["taken_at"]))
    return {"site_code": codes[0] if len(codes) == 1 else None, "site_codes": codes,
            "pending": pending, "suppressed": suppressed, "handled": handled,
            # 每個工地各自判斷（前端依項目的 site_code 決定要不要顯示排除鈕）
            "can_dismiss_sites": [c for c in codes if user.get("role") in cctv_hazards.CHECK_ROLES
                                  and _is_cctv_site_writer(db, user, c)],
            "can_dismiss": user.get("role") in cctv_hazards.CHECK_ROLES
            and any(_is_cctv_site_writer(db, user, c) for c in codes)}


@app.post("/api/cctv-hazards/finding/{finding_id}/confirm")
def cctv_hazards_confirm(finding_id: int, request: Request, payload: dict = Body(...),
                         db: Session = Depends(get_db), user=Depends(need_login)):
    """現場確認屬實：開立正式缺失（地端，source=cctv）。"""
    _cctv_site_writer(db, user, _cctv_finding_gate(request, db, finding_id))
    try:
        fd = cctv_hazards.confirm(db, finding_id, payload, user)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "finding_id": fd.id, "no": f"F{fd.id:06d}"}


@app.post("/api/cctv-hazards/finding/{finding_id}/dismiss")
def cctv_hazards_dismiss(finding_id: int, request: Request, payload: dict = Body(...),
                         db: Session = Depends(get_db), user=Depends(need_login)):
    """誤判或現場已排除：記錄原因，不開缺失。比照缺失覆驗，限職安人員或主管。"""
    code = _cctv_finding_gate(request, db, finding_id)
    if user.get("role") not in cctv_hazards.CHECK_ROLES:
        raise HTTPException(status_code=403, detail="僅職安人員或主管可以排除")
    _cctv_site_writer(db, user, code)
    try:
        cctv_hazards.dismiss(db, finding_id, payload, user)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


def _library_filters(date_from, date_to, camera, category, sev, status, active, q) -> dict:
    """危害資料庫的篩選條件（清單與匯出共用，兩邊才會是同一批）。"""
    def day(v, name):
        try:
            return date.fromisoformat(v) if v else None
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{name} 格式應為 YYYY-MM-DD")
    lo, hi = day(date_from, "date_from"), day(date_to, "date_to")
    if lo and hi and lo > hi:
        raise HTTPException(status_code=400, detail="起日不可晚於迄日")
    if status and status not in cctv_library.STATUSES:
        raise HTTPException(status_code=400, detail="status 只能是 unchecked／confirmed／dismissed")
    if active and active not in cctv_library.ACTIVE_FILTERS:
        raise HTTPException(status_code=400, detail="active 只能是 active／gone")
    return {"date_from": lo, "date_to": hi, "camera": (camera or "").strip() or None,
            "category": (category or "").strip() or None, "min_severity": _sev(sev),
            "status": status or None, "active": active or None,
            "q": (q or "").strip()[:64] or None}


@app.get("/api/cctv-hazards/library")
def cctv_hazards_library(request: Request, date_from: Optional[str] = None,
                         date_to: Optional[str] = None, camera: Optional[str] = None,
                         category: Optional[str] = None, sev: int = 1,
                         status: Optional[str] = None, active: Optional[str] = None,
                         q: Optional[str] = None, site: Optional[str] = None,
                         sort: str = "recent", limit: int = 60, offset: int = 0,
                         db: Session = Depends(get_db)):
    """危害資料庫：累積的判讀依「同一處」整理（期間總覽＋各處清單）。規則見 cctv_library。
    site＝哪個工地的監視器（每個工務所各一份資料庫）。"""
    code = _cctv_gate(request, site)
    out = cctv_library.library(
        db, **_library_filters(date_from, date_to, camera, category, sev, status, active, q),
        sort=sort, limit=max(1, min(limit, 200)), offset=max(0, offset),
        full=_logged_in(request), site=code)
    out["sites"] = _cctv_sites_for(request)
    return out


@app.get("/api/cctv-hazards/library.csv")
def cctv_hazards_library_csv(request: Request, date_from: Optional[str] = None,
                             date_to: Optional[str] = None, camera: Optional[str] = None,
                             category: Optional[str] = None, sev: int = 1,
                             status: Optional[str] = None, active: Optional[str] = None,
                             q: Optional[str] = None, site: Optional[str] = None,
                             db: Session = Depends(get_db), user=Depends(need_login)):
    """危害資料庫明細匯出（一次看到一列，含查核人與說明，所以要登入）。"""
    code = _cctv_gate(request, site)
    from .worklog_api import _csv_response
    f = _library_filters(date_from, date_to, camera, category, sev, status, active, q)
    tag = f"{f['date_from'] or '起'}_{f['date_to'] or date.today()}"
    return _csv_response(f"監視器危害資料庫_{tag}.csv",
                         f"cctv_hazard_library_{f['date_from'] or 'all'}_{f['date_to'] or date.today()}.csv",
                         cctv_library.CSV_HEADER, cctv_library.csv_rows(db, **f, site=code))


def finding_stats(db: Session, site_ids=None) -> dict:
    """今日新增／未結案／逾期三個彙總數字，COUNT 聚合、不撈整表。

    首頁與工地看板共用同一份，同一個標籤在兩個螢幕上才不會是兩種數字。
    刻意不設時間窗：「逾期未改善」放越久越該被看到，設了 30 天窗
    反而讓拖最久的那筆先從牆上消失。
    逾期條件須與 Finding.is_overdue 一致（限期改善、有期限、未複驗
    結案、期限已過）——改其中一邊時另一邊要跟上。
    site_ids：None＝全部工地（管理員）；其他＝只算這些工地（site_scope.scope 的值，空集合＝沒有）。
    """
    today = date.today()
    day_start = datetime(today.year, today.month, today.day)
    count = func.count(Finding.id)
    def q():
        base = db.query(count)
        if site_ids is None:
            return base
        return base.filter(Finding.site_id.in_(sorted(site_ids))) if site_ids else base.filter(Finding.id == -1)
    return {
        # 今天新填的。作業日期不行：多數的單隔天才補填，永遠算不進「今日」
        "findings_today": q()
            .filter(Finding.created_at >= day_start).scalar() or 0,
        "open": q()
            .filter(Finding.status.in_(("open", "fixed"))).scalar() or 0,
        "overdue": q()
            .filter(Finding.action_type == "scheduled",
                    Finding.due_date.isnot(None),
                    ~Finding.status.in_(("verified", "closed")),
                    Finding.due_date < today).scalar() or 0,
    }


def finding_breakdown(findings, today: date) -> dict:
    """災害類別分布、廠商缺失排行、近 14 日趨勢。

    首頁「缺失分析」用（原舊戰情室的分析區）。
    """
    by_hazard, by_vendor = {}, {}
    for f in findings:
        by_hazard[f.hazard_label or "其他"] = by_hazard.get(f.hazard_label or "其他", 0) + 1
        if f.vendor:
            by_vendor[f.vendor.name] = by_vendor.get(f.vendor.name, 0) + 1
    trend = {(today - timedelta(days=i)).isoformat(): 0 for i in range(13, -1, -1)}
    for f in findings:
        k = f.found_at.date().isoformat()
        if k in trend:
            trend[k] += 1
    return {
        "by_hazard": sorted([{"label": k, "count": v} for k, v in by_hazard.items()],
                            key=lambda x: -x["count"]),
        "by_vendor": sorted([{"label": k, "count": v} for k, v in by_vendor.items()],
                            key=lambda x: -x["count"])[:10],
        "trend": [{"date": k, "count": v} for k, v in trend.items()],
    }


@app.get("/api/findings/analytics")
def findings_analytics(days: int = 30, site_id: int = None, db: Session = Depends(get_db),
                       user=Depends(need_login)):
    """首頁「缺失分析」三張圖。只有地端有（branding.analytics）。"""
    days = max(1, min(days, 365))
    q = site_scope.filter_site(
        db.query(Finding).filter(Finding.found_at >= datetime.now() - timedelta(days=days)),
        Finding.site_id, user)
    if site_id:
        q = q.filter(Finding.site_id == site_id)
    out = finding_breakdown(q.all(), date.today())
    out["days"] = days
    return out


@app.get("/api/today-feed")
def today_feed(db: Session = Depends(get_db), user=Depends(need_login)):
    """首頁「今日動態」：今天發生的事依時間排（新的在上）。只有地端有（branding.analytics）。
    開立缺失、回報改善、複驗結案、監視器初判（中、高）、監視器排除、表單送出。不帶人名。
    首頁每分鐘輪詢：每一類一個查詢（不逐筆查）、各自依時間新到舊取上限。"""
    from sqlalchemy.orm import joinedload
    from .db import CctvHazardCheck, CctvHazardFinding, CctvHazardReview
    lo = datetime.combine(date.today(), datetime.min.time())
    hi = lo + timedelta(days=1)
    items = []

    def add(at, kind, tone, text, href):
        if at is not None and lo <= at < hi:
            items.append({"at": at.isoformat(timespec="seconds"), "time": at.strftime("%H:%M"),
                          "kind": kind, "tone": tone, "text": text, "href": href})

    rows = (site_scope.filter_site(db.query(Finding).options(joinedload(Finding.site)), Finding.site_id, user)
            .filter((Finding.created_at >= lo) | (Finding.fixed_at >= lo) | (Finding.verified_at >= lo))
            .order_by(func.coalesce(Finding.verified_at, Finding.fixed_at, Finding.created_at).desc())
            .limit(200).all())
    for f in rows:
        no = f"F{f.id:06d}"
        where = f.building or (f.site.name if f.site else "")
        what = f"{f.hazard_label or '其他'}（{where}）" if where else (f.hazard_label or "其他")
        src = "監視器" if f.source == "cctv" else ""
        add(f.created_at, "open", "warn", f"開立{src}缺失 {no}・{what}", "/static/findings.html")
        # 立即改善：開立時就記了改善時間（與建立時間只差幾毫秒），不另列「回報改善」
        onsite = f.created_at is not None and f.fixed_at is not None and abs(
            (f.fixed_at - f.created_at).total_seconds()) < 60
        if f.fixed_at and not onsite:
            add(f.fixed_at, "fixed", "neutral", f"回報改善 {no}・{what}", "/static/findings.html?status=fixed")
        add(f.verified_at, "verified", "ok", f"複驗結案 {no}・{what}", "/static/findings.html?status=closed")

    try:
        _cs = cctv.snap_site_codes() if cctv.snap_configured() else []
    except Exception as e:                              # noqa: BLE001
        print(f"[cctv] CCTV_SNAP_SOURCES 讀不出來，今日動態略過監視器：{str(e)[:160]}")
        _cs = []
    cctv_sites = [c for c in _cs if site_scope.sees_project(db, user, code=c)]
    if cctv_sites:
        sevname = {3: "高", 2: "中"}
        # 每張截圖只算第一次判讀：判讀規則改版會把近 7 天的截圖整批重判，不能每次都冒出一堆「今天的初判」
        first = (db.query(CctvHazardReview.snapshot_id, func.min(CctvHazardReview.id).label("rid"))
                 .group_by(CctvHazardReview.snapshot_id).subquery())
        q = (db.query(CctvHazardReview, CctvSnapshot)
             .join(first, first.c.rid == CctvHazardReview.id)
             .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
             .filter(CctvHazardReview.reviewed_at >= lo, CctvHazardReview.reviewed_at < hi,
                     CctvHazardReview.risk_level >= 2,
                     CctvSnapshot.site_code.in_(cctv_sites))
             .order_by(CctvHazardReview.reviewed_at.desc()).limit(60))
        reviews = q.all()
        cats = {}
        if reviews:
            for rid, cat in (db.query(CctvHazardFinding.review_id, CctvHazardFinding.category)
                             .filter(CctvHazardFinding.review_id.in_([rv.id for rv, _ in reviews]),
                                     CctvHazardFinding.severity >= 2)):
                cats.setdefault(rid, set()).add(cat)
        for rv, sn in reviews:
            # 補判前幾天漏判的截圖：寫出拍攝日期，免得被當成今天的畫面
            shot = sn.taken_at.strftime("%H:%M") if sn.taken_at >= lo else sn.taken_at.strftime("%m/%d %H:%M")
            add(rv.reviewed_at, "cctv", "critical" if rv.risk_level >= 3 else "warn",
                f"監視器初判 {sn.camera_label or sn.camera}（{shot} 拍）：{sevname.get(rv.risk_level, '')}"
                f"・{'、'.join(sorted(cats.get(rv.id, ()))) or '危害'}", f"/static/cctv-hazards.html?snap={sn.id}&site={quote(sn.site_code or '')}")
        # 確認屬實會開立缺失，上面「開立監視器缺失」已經列了，這裡只列排除（同一個動作不列兩次）
        # 排除也只列看得到的工地（查核記在初判項目上，回推到截圖的工地）
        for c in (db.query(CctvHazardCheck)
                  .join(CctvHazardFinding, CctvHazardFinding.id == CctvHazardCheck.cctv_finding_id)
                  .join(CctvHazardReview, CctvHazardReview.id == CctvHazardFinding.review_id)
                  .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
                  .filter(CctvHazardCheck.checked_at >= lo, CctvHazardCheck.checked_at < hi,
                          CctvHazardCheck.status != "confirmed",
                          CctvSnapshot.site_code.in_(cctv_sites))
                  .order_by(CctvHazardCheck.checked_at.desc()).limit(60)):
            add(c.checked_at, "check", "neutral", "監視器查核：排除一項初判", "/static/findings.html#cc")

    titles = dict(db.query(FormTemplate.form_code, FormTemplate.title).all())
    for i in (site_scope.filter_site(db.query(Inspection), Inspection.site_id, user)
              .filter(Inspection.submitted_at >= lo, Inspection.submitted_at < hi)
              .order_by(Inspection.submitted_at.desc()).limit(60)):
        add(i.submitted_at, "form", "neutral",
            f"自主檢查表送出：{titles.get(i.form_code, i.form_code)}{f'（{i.building}）' if i.building else ''}"
            f"{f'，不合格 {i.fail_count} 項' if i.fail_count else ''}", "/static/records.html")
    for c in (site_scope.filter_site(db.query(Coordination), Coordination.site_id, user)
              .filter(Coordination.submitted_at >= lo, Coordination.submitted_at < hi)
              .order_by(Coordination.submitted_at.desc()).limit(60)):
        add(c.submitted_at, "form", "neutral",
            f"協議巡視紀錄送出{f'（{c.building}）' if c.building else ''}", "/static/records.html")

    items.sort(key=lambda x: x["at"], reverse=True)
    return {"date": date.today().isoformat(), "items": items[:40], "total": len(items)}


@app.get("/api/findings/summary")
def findings_summary(db: Session = Depends(get_db), user=Depends(need_login)):
    """首頁「缺失概況」的三個數字。

    與雲端同名同結構：首頁兩邊共用同一份程式碼，端點不一致就得在前端分岔。
    只要三個數字，COUNT 聚合即可。管理員是全部工地，其他人是自己的工地（site_scope）。
    """
    return finding_stats(db, site_scope.scope(user))


def environment_snapshot(db: Session, site_by_id: dict = None,
                         site_by_code: dict = None) -> list:
    """各測站的環境即時值與危害判定。儀表板與工地看板共用。

    每個測站每個指標取三小時內最新的一筆，危害等級高的排前面。
    """
    if site_by_id is None or site_by_code is None:
        _all_sites = db.query(Site).all()
        site_by_id = {s.id: s for s in _all_sites}
        site_by_code = {s.code: s for s in _all_sites if s.code}

    env_since = datetime.now() - timedelta(hours=3)
    env_rows = (db.query(DeviceReading)
                .filter(DeviceReading.device_type == "env",
                        DeviceReading.reading_at >= env_since)
                .order_by(DeviceReading.reading_at.desc()).all())

    stations = {}
    for r in env_rows:
        st = stations.get(r.device_id)
        if st is None:
            st = stations[r.device_id] = {
                "device_id": r.device_id, "site": None, "site_code": r.site_code,
                "station": r.device_id, "reading_at": None, "metrics": {},
            }
            # 氣象署鄰近測站（collectors/weather_cwa.py）不是工地實測：標出來源，看板寫「參考：氣象署○○站」
            if r.vendor_code == "cwa":
                try:
                    name = (json.loads(r.raw_payload or "{}") or {}).get("station") or ""
                except ValueError:
                    name = ""
                st["reference"] = f"氣象署{name}站" if name else "氣象署測站"
        if r.metric in st["metrics"]:
            continue                      # 已取到更新的一筆
        st["metrics"][r.metric] = float(r.value_num) if r.value_num is not None else None
        stamp = r.reading_at.isoformat(timespec="minutes")
        if st["reading_at"] is None or stamp > st["reading_at"]:
            st["reading_at"] = stamp
        if st["site"] is None:
            # 先用 site_id，沒有就退而用 site_code 對。收集程式若在工地資料
            # 同步進來之前就跑過，那批讀值的 site_id 會是空的，只認 site_id
            # 會讓牆上顯示一串 MAC 位址而不是工地名稱。
            site_obj = site_by_id.get(r.site_id) if r.site_id else None
            if site_obj is None and r.site_code:
                site_obj = site_by_code.get(r.site_code)
            if site_obj:
                st["site"] = site_obj.name
                st["site_code"] = site_obj.code

    # 低溫提醒的「連續 24 小時」條件要近 24 小時的氣溫（只有氣溫，一個測站一天約百筆）
    # 只有現值到低溫門檻的測站才查（一年沒幾天），其餘時候每次看板輪詢不多這一次查詢
    temp_hist: dict = {}
    cold_now = [st for st in stations.values()
                if st["metrics"].get("temperature") is not None and st["metrics"]["temperature"] <= COLD_AT]
    if cold_now:
        q = (db.query(DeviceReading.device_id, DeviceReading.reading_at, DeviceReading.value_num)
             .filter(DeviceReading.device_type == "env", DeviceReading.metric == "temperature",
                     DeviceReading.device_id.in_([st["device_id"] for st in cold_now]),
                     DeviceReading.reading_at >= datetime.now() - timedelta(hours=24)))
        raw_codes = {r.site_code for r in env_rows if r.device_id in {st["device_id"] for st in cold_now}}
        if raw_codes and None not in raw_codes:        # 索引是 (site_code, device_type, reading_at)
            q = q.filter(DeviceReading.site_code.in_(list(raw_codes)))
        for dev, at, val in q:
            if val is not None:
                temp_hist.setdefault(dev, []).append((at, float(val)))

    environment = []
    for st in stations.values():
        # 廠商的危害等級不可信（實測熱指數 49.4 仍回報 0），排除在判定之外。
        # 噪音時段警報也排除：那是環保的營建工程周界噪音管制，與勞工聽力
        # 保護是兩回事，併進危害等級會讓現場以為「環保沒超標＝聽力沒問題」。
        judged = {k: v for k, v in st["metrics"].items()
                  if k not in ("hazard_level", "vendor_hazard_level")
                  and not k.startswith("noise_alarm")}
        hi = judged.get("heat_index")
        if hi is None and judged.get("temperature") is not None \
                and judged.get("humidity") is not None:
            derived = heat_index_c(judged["temperature"], judged["humidity"])
            if derived is not None:
                # 推導值要寫回 metrics 再做分級：牆上的警示卡與數值表都讀
                # metrics，只留在 guidance 裡會出現「第三級卻顯示 — °C」，
                # 而且測站級的危害判定也會漏掉這個推導出來的熱指數
                hi = round(float(derived), 1)
                judged["heat_index"] = hi
                st["metrics"]["heat_index"] = hi

        st["levels"] = {k: level_of(k, v) for k, v in judged.items()}
        st["level"] = station_level(judged)
        st["level_label"] = LEVEL_LABEL[st["level"]]
        st["heat"] = heat_guidance(hi)
        # 低溫提醒（10°C 以下才有；參考氣象署低溫特報燈號，不是法定分級，不併進測站危害等級）
        st["cold"] = cold_guidance(judged.get("temperature"), temp_hist.get(st["device_id"], ()),
                                   judged.get("wind_speed"))

        # 噪音：職安的聽力保護（依即時音壓級）與環保的時段管制（廠商旗標）
        # 分開呈現，兩者法源與主管機關都不同
        st["noise"] = noise_guidance(judged.get("noise"))
        st["noise_alarm"] = period_alarms(st["metrics"])

        environment.append(st)

    # 危害等級高的排前面，值班人員第一眼就看到最需要處理的工地
    environment.sort(key=lambda x: -x["level"])
    return environment


# ==========================================================================
# 對外 API —— 設備廠商推送資料的統一入口
# ==========================================================================
@app.post("/api/v1/ingest/device")
def ingest_device(request: Request, payload: dict = Body(...),
                  db: Session = Depends(get_db)):
    """設備廠商（設備商甲／設備商乙／設備商丙…）依此格式推送資料。

    Header: X-Vendor-Token: <廠商權杖>
    Body:
    {
      "vendor_code": "vendor-a",
      "site_code": "SITE-A",
      "device_type": "access",           # access / env / cctv_ai
      "device_id": "GATE-01",
      "readings": [
        {"metric": "headcount_in", "value_num": 128,
         "reading_at": "2026-08-17T09:00:00"},
        {"metric": "alarm", "value_text": "未戴安全帽",
         "reading_at": "2026-08-17T09:03:12"}
      ]
    }
    """
    token = request.headers.get("X-Vendor-Token", "")
    vendor_code = payload.get("vendor_code", "")
    if not INGEST_TOKENS:
        raise HTTPException(status_code=503,
                            detail="未設定 INGEST_TOKENS，推送端點停用")
    expected = INGEST_TOKENS.get(vendor_code) if isinstance(vendor_code, str) else None
    # 定時比對（compare_digest）；設定裡權杖是空字串的廠商一律不收，不能用空標頭混過去
    if not expected or not hmac.compare_digest(str(expected).encode(), token.encode()):
        raise HTTPException(401, "廠商權杖驗證失敗")

    site = db.query(Site).filter(Site.code == payload.get("site_code")).first()
    n = 0
    for r in payload.get("readings", []):
        db.add(DeviceReading(
            site_id=site.id if site else None, site_code=payload.get("site_code"),
            vendor_code=vendor_code, device_type=payload.get("device_type"),
            device_id=payload.get("device_id"), metric=r.get("metric"),
            value_num=r.get("value_num"), value_text=r.get("value_text"),
            reading_at=datetime.fromisoformat(r["reading_at"]),
            raw_payload=str(r),
        ))
        n += 1
    db.commit()
    return {"ok": True, "accepted": n}


@app.get("/api/v1/device/latest")
def device_latest(request: Request, site_code: str = None, device_type: str = None, limit: int = 50,
                  db: Session = Depends(get_db)):
    """設備最新讀數。要登入：讀數含門禁人數、告警文字，原本不用登入、內網任何人都查得到。"""
    user = need_login(request)
    limit = max(1, min(int(limit), 500))
    q = site_scope.filter_code(db.query(DeviceReading), DeviceReading.site_code, db, user)
    if site_code:
        q = q.filter(DeviceReading.site_code == site_code)
    if device_type:
        q = q.filter(DeviceReading.device_type == device_type)
    rows = q.order_by(DeviceReading.reading_at.desc()).limit(limit).all()
    return [{"site_code": r.site_code, "vendor_code": r.vendor_code,
             "device_type": r.device_type, "device_id": r.device_id,
             "metric": r.metric, "value_num": float(r.value_num) if r.value_num else None,
             "value_text": r.value_text,
             "reading_at": r.reading_at.isoformat(timespec="seconds")} for r in rows]


# ==========================================================================
# 靜態網頁
# ==========================================================================
@app.get("/")
def root():
    return RedirectResponse("/static/index.html")


# 上傳檔（缺失照片、手寫簽名）需登入才能取用。原本用免驗證的靜態掛載，
# 內網任何人拿到網址就能看——雲端版有登入把關，地端必須比照。
# 網址形狀維持 /uploads/...，既有的資料庫路徑不必改。
@app.get("/uploads/{subpath:path}")
def serve_upload(subpath: str, db: Session = Depends(get_db), user=Depends(need_login)):
    # 磁碟代號（C:、網路磁碟機 Z:）直接擋：網址只會是上傳目錄內的相對路徑
    if ":" in subpath:
        raise HTTPException(status_code=404, detail="檔案不存在")
    # 共用 forms_flow 的路徑檢查：先把 \ 轉 /、去掉開頭斜線再 realpath，
    # 網址帶 %5C%5Chost%5Cshare 時不會變成 UNC 路徑、讓伺服器去連外部主機（洩漏 NTLM）；
    # realpath 之後驗證前綴，.. 與符號連結都繞不出上傳目錄
    full = forms_flow._upload_abs("/uploads/" + subpath)
    # 依工地隔離：別的工地的 PDF、照片、簽名一律當作不存在（forms_flow.upload_visible）
    if not full or not os.path.isfile(full) or not forms_flow.upload_visible(db, user, "/uploads/" + subpath):
        raise HTTPException(status_code=404, detail="檔案不存在")
    return FileResponse(full)

FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(BASE_DIR)), "frontend")

# 只接受單純的檔名。這個值來自網址，放行斜線或點點就等於讓外部讀取
# frontend 以外的任何檔案。
_PAGE_NAME = re.compile(r"[a-z0-9_-]+")


def asset_version() -> str:
    """前端樣式與腳本的版本戳，取自這些檔案的最後修改時間。"""
    latest = 0
    try:
        for name in os.listdir(FRONTEND_DIR):
            if name.endswith((".css", ".js")):
                latest = max(latest,
                             int(os.path.getmtime(os.path.join(FRONTEND_DIR, name))))
    except OSError:
        return "0"
    return str(latest)


# 已刪除頁面的舊網址：牆上的大螢幕、工地電腦可能存成書籤或開機首頁，
# 直接 404 的話沒人看管的牆面會一直停在錯誤頁。參數原樣帶過去（含 ?k=）。
RETIRED_PAGES = {
    "dashboard-detail": "/static/dashboard.html",   # 舊戰情室（2026-11-05 刪除）
    "cctv-live": "/static/cctv-grid.html",          # 監視器即時監看（改名即時六格）
}


@app.get("/static/{page}.html")
def serve_page(page: str, request: Request):
    """送出前端頁面，並在樣式與腳本的網址後面加上版本戳。

    為什麼不只靠 Cache-Control
    --------------------------
    no-cache 能讓「之後」的更新立刻生效，但救不了**已經**被快取起來的舊檔——
    瀏覽器是在存進去的當下就決定要留多久的。實際踩過：深色主題上線後，
    畫面拿到新的 HTML 卻配上舊的 CSS，警示帶底色還是淺的、文字卻已改成亮色，
    整段變成亮字配亮底完全看不見，而且重新整理也沒用。

    改成帶版本戳之後，檔案一改網址就跟著變，舊的快取條目根本對不上，
    不需要任何人去清快取——牆上那台機器不會有人去按重新整理。
    """
    if not _PAGE_NAME.fullmatch(page):
        raise HTTPException(status_code=404, detail="查無此頁")
    if page in RETIRED_PAGES:
        q = request.url.query
        return RedirectResponse(RETIRED_PAGES[page] + (f"?{q}" if q else ""), status_code=301)

    path = os.path.join(FRONTEND_DIR, f"{page}.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="查無此頁")

    with open(path, encoding="utf-8") as f:
        html = f.read()

    version = asset_version()
    html = re.sub(
        r'(href|src)="(/static/[^"?]+\.(?:css|js))"',
        lambda m: f'{m.group(1)}="{m.group(2)}?v={version}"',
        html,
    )
    return Response(content=html, media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})


class RevalidatingStatic(StaticFiles):
    """靜態檔一律要求瀏覽器先向伺服器確認有沒有更新。

    為什麼需要這個
    --------------
    戰情室是一台開機就全螢幕、幾個月不會有人去碰的機器。瀏覽器預設會快取
    CSS 與 JS，更新樣式之後那台螢幕可能好幾天還在用舊檔——而且最糟的情況
    不是「看起來像舊版」，是**新舊混用**：新的 HTML 配舊的 CSS。實際發生過一次，
    深色主題上線後，畫面拿到新的 HTML 卻用舊的 CSS，警示帶底色仍是淺色、
    文字卻已改成亮色，整段變成亮字配亮底而看不見。

    no-cache 不是不快取，是「每次都先問」：檔案沒變時伺服器回 304，
    只有標頭的流量。這台機器在區域網路內，這個代價可以忽略。
    """

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        # HTML 內的 CSS／JS 網址都帶了 ?v=<版本戳>（serve_page），檔案一改網址就變，
        # 這種網址可以放心長期快取——換頁不必每個資產都回來問一次。
        # 沒帶版本戳的（直接打網址、圖片字型）維持每次先問。
        if b"v=" in (scope.get("query_string") or b""):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", RevalidatingStatic(
    directory=os.path.join(os.path.dirname(os.path.dirname(BASE_DIR)), "frontend"),
    html=True), name="static")


# 公司標誌。真實 LOGO 不進公開版控：放 backend/data/brand-*.local.png
# （.gitignore 的 backend/data/*.local.* 排除），執行時由這裡提供。
# 沒有檔案就回 404，看板改顯示文字公司名。
# 正式主機放 <DATA_DIR>/brand（部署包不含真實標誌）
BRAND_DIR = data_path("brand", os.path.join(os.path.dirname(BASE_DIR), "data"))
BRAND_FILES = {"mark": "brand-mark.local.png", "wordmark": "brand-wordmark.local.png"}


@app.get("/api/brand/{name}")
def brand_asset(name: str):
    fname = BRAND_FILES.get(name)
    full = os.path.join(BRAND_DIR, fname) if fname else ""
    if not full or not os.path.isfile(full):
        raise HTTPException(404, "未設定公司標誌")
    return FileResponse(full, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/branding")
def branding(request: Request):
    """品牌識別。前端據此渲染版頭，公司名稱不寫死在程式碼或版控中。
    logo：有沒有放公司標誌檔（版頭才去要圖；沒放就顯示公司名稱文字）。
    cctv_hazards 依登入者：監視器是工務所共用，別的工地的人不顯示監視器入口（site_scope）。"""
    out = {**BRANDING, "logo": all(os.path.isfile(os.path.join(BRAND_DIR, f))
                                   for f in BRAND_FILES.values())}
    if out.get("cctv_hazards"):
        # 這個人看得到的監視器工地（每個工務所各一組；多於一個時監視器頁顯示工地切換）。
        # 設定寫錯時當作沒有監視器：每頁都要品牌設定，不能整站失敗
        out["cctv_sites"] = _cctv_sites_for(request, safe=True)
        out["cctv_hazards"] = bool(out["cctv_sites"])
    out["projects"] = _projects_for(request)
    return out


def _projects_for(request: Request) -> list:
    """品牌設定裡的工務所清單只給看得到的：管理員與內網免登入牆面全部，其他人只有自己的工務所，
    未登入（登入頁）不給——不讓人從這支不用登入的 API 列出別的工務所有哪些工地。"""
    allp = projects.public()
    user = current_user(request)
    if not allp:
        return allp
    if not user:
        return allp if PUBLIC_DASHBOARD else []
    with SessionLocal() as db:
        # name＝主場站的工地名稱（首頁的工務所切換顯示用）
        names = {s.code: s.name for s in db.query(Site).filter(Site.code.in_([g["primary"] for g in allp]))}
        allp = [{**g, "name": names.get(g["primary"]) or g["primary"]} for g in allp]
        # 管理員一律列全部（切換工務所要用），不受目前選的工務所影響
        if user.get("role") == site_scope.ADMIN:
            return allp
        return [g for g in allp if site_scope.sees_project(db, user, code=g["primary"])]


@app.get("/health")
@app.get("/api/health")
def health(request: Request, db: Session = Depends(get_db)):
    """健康檢查：確認資料庫連得上、模板已匯入。不用登入（資訊處監控探測用；/health 與 /api/health 同一支）。
    version＝部署包的版本（VERSION.txt，開發機沒有）；config_warnings＝上線組態警告數，詳細看服務日誌；
    schema_problems＝啟動時補不上的資料庫結構數（應為 0；不是 0 多半是服務帳號沒有改結構權限，見 server.log）。
    database（資料庫主機與名稱）只給已登入的人：內網任何人都打得到這支，不必讓他們知道資料庫在哪台。
    不用「連線來自本機」判斷：同一台主機用電腦名稱連進來不是 127.0.0.1，前面有反向代理時大家又都像本機。"""
    from .config_guard import app_env, check
    from .db import SCHEMA_PROBLEMS
    vf = os.path.join(os.path.dirname(os.path.dirname(BASE_DIR)), "VERSION.txt")
    version = open(vf, encoding="utf-8").readline().strip() if os.path.isfile(vf) else None
    danger, warn = check()
    # 只數主鍵：db.query(Finding).count() 會列出所有欄位，資料庫少一個欄位（服務帳號補不上）時
    # 連健康檢查都 500，監控只看得到「資料庫掛了」，看不到真正原因 schema_problems
    return {
        "ok": not SCHEMA_PROBLEMS,
        "version": version,
        "app_env": app_env(),
        "config_warnings": len(danger) + len(warn),
        "schema_problems": len(SCHEMA_PROBLEMS),
        "database": db_info() if _logged_in(request) else None,
        "form_templates": db.query(func.count(FormTemplate.form_code)).scalar(),
        "form_items": db.query(func.count(FormItem.id)).scalar(),
        "findings": db.query(func.count(Finding.id)).scalar(),
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }


# 搬自雲端 api.mts 的路由（雲端搬回內網，見 docs/搬回內網進度.md）。
# 掛在最後：同一路徑若 main.py 還留有舊版，舊版會先被比對到——搬過來時要刪掉舊的。
from . import (admin_api, cctv_review_api, form_options_api, forms_flow, site_onboarding,  # noqa: E402
               worklog_api)

# admin_api 最後：它的最後一條是 /api/admin/ 底下的萬用 404
for _mod in (forms_flow, form_options_api, worklog_api, cctv_review_api, site_onboarding, admin_api):
    app.include_router(_mod.router)


@app.on_event("startup")
def _startup():
    init_db()
    print(f"[safety-ops] 資料庫：{db_info()}")
