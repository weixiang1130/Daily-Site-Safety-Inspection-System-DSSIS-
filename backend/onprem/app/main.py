# -*- coding: utf-8 -*-
"""職安填報系統 API。

啟動：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
import base64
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
from .noise_guidance import noise_guidance, period_alarms
from .work_hazards import guide_of, hazards_of
from . import cctv, cctv_hazards
from .db import (
    UPLOAD_DIR,
    BASE_DIR, CctvSnapshot, Coordination, CoordinationAttendee, DeviceReading, Finding, FormItem,
    FormTemplate, Inspection, InspectionResult, NewsItem, PlannedTask, SessionLocal,
    Signature, Site, User,
    Vendor, WorkLog, db_info, init_db,
)
from .pdf import build_cctv_check_pdf, build_coordination_pdf, build_inspection_pdf
from .site_board import CCTV_MODES, board_payload, validate_config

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
# （/api/activity）。看板、即時六格那種定時輪詢不算，否則開著就永遠不會登出。
SESSION_IDLE_MINUTES = int(os.environ.get("SESSION_IDLE_MINUTES", "10") or 0)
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
    # 戰情室就跑在這裡，首頁要顯示入口。
    "war_room": True,
    # 看板模式（讀雲端快照）只在雲端；地端看板走即時查詢。
    "wallboard": False,
    # 監視器危害主畫面（app/cctv_hazards.py）：有設定隨機截圖才在首頁顯示入口
    "cctv_hazards": cctv.snap_configured(),
    # 首頁「缺失分析」三張圖（/api/findings/analytics）只有地端有；雲端不送就不顯示
    "analytics": True,
    # 閒置幾分鐘自動登出（網頁據此倒數；雲端不送＝不啟用）
    "idle_minutes": SESSION_IDLE_MINUTES,
    # 登入方式：ad＝公司 AD 帳號（登入頁據此改欄位名稱與說明）；雲端不送，視同 local
    "auth_mode": AUTH_MODE,
    # 簽核流程（/api/sign/*）只在雲端；地端首頁不打必定 404 的請求
    "sign_flow": False,
    # 系統管理（工地／廠商／密碼）的 /api/admin/* 只有雲端有：地端首頁不顯示入口，
    # 免得點進去一直停在「載入中」。雲端不送這個旗標，入口照舊。
    "admin_page": False,
    # 已填單據（/api/records，查詢、修改、作廢）也只在雲端：地端首頁不顯示入口，
    # 免得點進去顯示「查詢失敗：Not Found」
    "records_page": False,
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
    "image/", "application/pdf")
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
            elif SESSION_IDLE_MINUTES and now - seen > SESSION_IDLE_MINUTES * 60:
                print(f"[auth] 閒置逾 {SESSION_IDLE_MINUTES} 分鐘，自動登出：{name}")
                _end_session(sess)
            else:
                path = request.url.path
                if request.method != "GET" or path == "/" or path.endswith(".html"):
                    sess["seen"] = now
                if path.startswith("/api/") and now - (sess.get("chk") or 0) > SESSION_RECHECK_SECONDS:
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


def _reload_session_user(user_id: int):
    db = SessionLocal()
    try:
        u = db.get(User, user_id)
        if not u or not u.active:
            return None
        return {"id": u.id, "username": u.username, "name": u.display_name,
                "role": u.role, "site_id": u.site_id, "employee_no": u.employee_no}
    finally:
        db.close()


app.add_middleware(IdleSessionMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=SESSION_MAX_SECONDS,
    same_site="lax",
    https_only=HTTPS_ONLY,
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def need_login(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="請先登入")
    return user


@app.get("/api/board-sites")
def board_sites(request: Request, db: Session = Depends(get_db)):
    if not PUBLIC_DASHBOARD:
        need_login(request)
    return [{"id": s.id, "code": s.code, "name": s.name}
            for s in db.query(Site).filter(Site.active == True).order_by(Site.sort_order, Site.id)]


@app.get("/api/site-board/{site_id}")
def read_site_board(site_id: int, request: Request, db: Session = Depends(get_db)):
    if not PUBLIC_DASHBOARD:
        need_login(request)
    site = db.get(Site, site_id)
    if not site or not site.active:
        raise HTTPException(404, "工地不存在或已停用")
    result = board_payload(site)
    result["management_url"] = os.environ.get("CLOUD_API_URL", "").rstrip("/")
    return result


@app.post("/api/site-board/{site_id}")
def save_site_board(site_id: int, request: Request, payload: dict = Body(...),
                    db: Session = Depends(get_db)):
    session = need_login(request)
    user = db.get(User, session["id"])
    if not user or not user.active or not (user.role == "admin" or
            (user.role in ("safety", "manager") and user.site_id == site_id)):
        raise HTTPException(403, "僅管理員或所屬工地的職安人員、主管可維護")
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
    if not user or not user.active or not (user.role == "admin" or
            (user.role in ("safety", "manager") and user.site_id == site_id)):
        raise HTTPException(403, "僅管理員或所屬工地的職安人員、主管可維護")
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
def worklog_section(db: Session, today: date):
    """本日出工。回傳 (WorkLog 物件清單, 看板用 dict)，物件清單供危害對應。"""
    # 0 人＝施工回報更正版把這家改成沒出工（見 collectors/worklog.py），不上牆；
    # 人數未知（None）的照常顯示
    wl = [w for w in (db.query(WorkLog).filter(WorkLog.report_date == today)
                      .order_by(WorkLog.building, WorkLog.vendor).all())
          if w.headcount != 0]
    # 今天才收到、日期卻寫之前的：多半沿用範本忘了改日期。不自動搬到今天（也可能是
    # 真的補報昨天），列出來讓填表的人判斷。今天已有回報的不列：發錯日期馬上重發是常態
    start = datetime(today.year, today.month, today.day)
    reported = {w.vendor for w in wl}
    late = {}
    for w in (db.query(WorkLog).filter(WorkLog.report_date < today, WorkLog.reported_at >= start)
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
    for t in tasks:
        bld = BUILDING_LABELS.get(t.site_code)
        note(t.name, t.name[:16] + (f"（{bld}）" if bld else ""))
    # measures：該危害的法定應辦事項（含條號），牆上的危害面板逐項列出
    return sorted([{"label": k, "sources": v, "measures": guide_of(k)}
                   for k, v in hazard_map.items()],
                  key=lambda x: -len(x["sources"]))


def gate_headcount(db: Session, primary_code: str) -> Optional[dict]:
    """門禁（人臉辨識／門禁資料庫）的在場、進場、出場人數，取一小時內最新一筆。

    固定以主場站為準，解析不到就回 None（不顯示）——退回全公司加總會把總和
    放在單一工地名稱底下，疏散時會照著錯的數字點名。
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


def planned_tasks(db: Session, day: date) -> list:
    """列控表當天進行中的葉工項。工地看板與監視器頁的「應注意危害」共用，
    兩個畫面對同一天才不會推出不同的危害清單。"""
    primary_code = BRANDING["primary_site_code"]
    codes = list(BUILDING_LABELS) or ([primary_code] if primary_code else [])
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
    if not PUBLIC_DASHBOARD:
        need_login(request)
    site = db.get(Site, site_id)
    if not site or not site.active:
        raise HTTPException(404, "工地不存在或已停用")
    today = date.today()

    # 環境：看板固定顯示主場站的測站；主場站對不到就退而取危害最高的一站
    env_all = environment_snapshot(db)
    primary_code = BRANDING["primary_site_code"]
    station = next((s for s in env_all if s["site_code"] == primary_code),
                   env_all[0] if env_all else None)

    # 缺失統計：與首頁 /api/findings/summary 同一份、同一口徑（不分工地、
    # 不設時間窗）——同一間工務所兩個螢幕不能對同一個標籤給兩種數字
    stats = finding_stats(db)

    # 本日出工（工務所 LINE 出工回報，collectors/worklog.py 解析落地）
    wl, worklog = worklog_section(db, today)

    # 今日作業危害告知：出工＋列控表今日進行中的葉工項
    hazards = hazards_section(wl, planned_tasks(db, today))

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
                  WorkLog.report_date <= lm_end).scalar())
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
            "headcount": gate_headcount(db, primary_code)}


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
        "user": {"id": user.id, "username": user.username, "name": user.display_name,
                 "role": user.role, "site_id": user.site_id, "employee_no": user.employee_no},
        "sid": secrets.token_urlsafe(16),               # 登出時記下，舊 cookie 再出現就作廢
        "iat": now, "seen": now, "chk": now,
        "via": via,                                     # windows＝自動登入（升管理員時要重新輸入密碼）
    })


@app.post("/api/activity")
def activity(request: Request):
    """網頁回報「有人在操作」（滑鼠、鍵盤、捲動，每分鐘最多一次），用來延長閒置登出的計時。
    計時本身在 IdleSessionMiddleware：POST 一律算活動。"""
    return {"ok": bool(current_user(request))}


def _winauth_page(status: int, msg: str, headers=None) -> Response:
    """Windows 自動登入沒成功時給人看的頁面（瀏覽器不支援、取消、未開通…）。"""
    import html
    body = (
        '<!doctype html><meta charset="utf-8"><title>登入</title>'
        '<link rel="stylesheet" href="/static/brand.css"><link rel="stylesheet" href="/static/style.css">'
        '<div class="auth-wrap"><div class="card"><h2>無法自動登入</h2>'
        f'<p>{html.escape(msg)}</p>'
        '<p><a href="/static/index.html?manual=1"><button style="width:100%">改用帳號密碼登入</button></a></p>'
        '</div></div>')
    return Response(body, status_code=status, media_type="text/html; charset=utf-8",
                    headers=headers or {})


@app.get("/api/login/windows")
def login_windows(request: Request, next: str = "/static/home.html"):
    """用目前登入 Windows 的公司帳號自動登入（NTLM，見 app/winauth.py）。"""
    if AUTH_MODE != "ad":
        raise HTTPException(404, "未啟用公司帳號登入")
    from . import winauth

    target = next if next.startswith("/static/") and "//" not in next else "/static/home.html"
    header = request.headers.get("authorization", "")
    if not header:
        return _winauth_page(401, "瀏覽器沒有自動提供 Windows 帳號（不是公司電腦、或網址不在內部網站清單）。",
                             {"WWW-Authenticate": "NTLM"})
    client = request.scope.get("client") or ("?", 0)
    try:
        kind, value = winauth.step(tuple(client), header, tls=request.url.scheme == "https")
    except winauth.WinAuthError as e:
        print(f"[auth] Windows 自動登入失敗：{e}")
        # 不再回 401＋WWW-Authenticate：瀏覽器會改跳帳密視窗、一直重跳，使用者看不到這頁的說明
        return _winauth_page(403, str(e))
    if kind == "challenge":
        return _winauth_page(401, "驗證中…", {"WWW-Authenticate": value})

    domain, _, account = value.rpartition("\\")
    # 只認公司網域：本機的 Windows 帳號（或 Guest）也能通過 NTLM，不能讓它們對到公司帳號
    if not AD_DOMAIN or domain.lower() != AD_DOMAIN.lower():
        print(f"[auth] Windows 自動登入拒絕：非公司網域帳號 {value}")
        return _winauth_page(403, "目前登入 Windows 的不是公司網域帳號。")
    try:
        user = user_for_ad_account(account)
    except LoginError as e:
        return _winauth_page(e.status, e.message)
    # 縱深防禦：管理員權限最大，自動登入萬一被中繼（見 winauth.py）損害也最大，
    # 所以管理員一律輸入密碼。真的要開放才設 WINAUTH_ALLOW_ADMIN=true。
    if user.role == "admin" and not WINAUTH_ALLOW_ADMIN:
        return RedirectResponse("/static/index.html?manual=1&admin=1"
                                + (f"&next={quote(target)}" if target != "/static/home.html" else ""),
                                status_code=302)
    _start_session(request, user, via="windows")
    print(f"[auth] Windows 自動登入：{user.username}")
    return RedirectResponse(target, status_code=302)


@app.post("/api/logout")
def logout(request: Request):
    _end_session(request.session)
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    return {"user": current_user(request)}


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
    # 一律回傳完整清單。「填報只列主場站」是填報頁自己的事
    # （frontend/common.js 的 fillableSites）——這個端點同時供缺失清單／
    # 儀表板的瀏覽篩選與匯入工具查工地主檔，在這裡過濾會讓那些消費者
    # 拿到殘缺的主檔（實測害補登工具跟 e2e 測試直接掛）。
    return [{"id": s.id, "code": s.code, "name": s.name}
            for s in db.query(Site).filter(Site.active == True).all()]  # noqa: E712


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


# ==========================================================================
# 巡檢單
# ==========================================================================
@app.post("/api/inspections")
def create_inspection(payload: dict = Body(...), db: Session = Depends(get_db),
                      request: Request = None, user=Depends(need_login)):
    """建立並送出一張巡檢單。

    payload = {
      site_id, form_code, inspect_date, location, weather,
      results: [{item_id, result, remark, day?}],
      findings: [{item_id, description, hazard_code, vendor_id, responsible_person,
                  severity, action_type, due_date, photo_before, fix_note, photo_after}],
      signatures: [{role, signer_name, image}]   # image 為 data URL
    }
    """
    form = db.get(FormTemplate, payload.get("form_code"))
    if not form:
        raise HTTPException(400, "表單代碼錯誤")

    insp = Inspection(
        site_id=int(payload["site_id"]),
        building=clean_building(payload),
        form_code=form.form_code,
        inspect_date=date.fromisoformat(payload.get("inspect_date")
                                        or date.today().isoformat()),
        location=payload.get("location"), weather=payload.get("weather"),
        inspector_id=user["id"],
        # 共用帳號下，帳號名稱代表不了實際檢查人，因此以填報時填寫的姓名為準
        inspector_name=(payload.get("inspector_name") or "").strip() or None,
        status="submitted", submitted_at=datetime.now(),
    )
    db.add(insp)
    db.flush()

    for r in payload.get("results", []):
        db.add(InspectionResult(
            inspection_id=insp.id, item_id=int(r["item_id"]),
            day=r.get("day"), result=r.get("result", "na"), remark=r.get("remark"),
        ))

    created = []
    for f in payload.get("findings", []):
        item = db.get(FormItem, int(f["item_id"])) if f.get("item_id") else None
        due = f.get("due_date")
        action = f.get("action_type", "onsite")
        fd = Finding(
            # 缺失沿用表單的棟別：缺失是在填這張表時發現的，棟別必然相同
            site_id=insp.site_id, building=insp.building, inspection_id=insp.id,
            item_id=item.id if item else None, source="inspection",
            found_at=datetime.now(), location=insp.location,
            hazard_code=f.get("hazard_code") or (item.hazard_code if item else "OTHER"),
            hazard_label=f.get("hazard_label") or (item.hazard_label if item else "其他"),
            description=f.get("description") or (item.text if item else ""),
            vendor_id=int(f["vendor_id"]) if f.get("vendor_id") else None,
            responsible_person=f.get("responsible_person"),
            severity=f.get("severity", "minor"), action_type=action,
            due_date=date.fromisoformat(due) if due and action == "scheduled" else None,
            photo_before=f.get("photo_before"), photo_after=f.get("photo_after"),
            created_by=user["id"],
        )
        if action == "onsite":
            fd.mark_fixed_onsite(f.get("fix_note"))
        db.add(fd)
        created.append(fd)

    for s in payload.get("signatures", []):
        db.add(Signature(
            inspection_id=insp.id, role=s.get("role", "檢查人員"),
            signer_id=user["id"], signer_name=s.get("signer_name") or user["name"],
            image_path=_save_data_url(s.get("image"), SIG_DIR, "sig"),
            signed_ip=request.client.host if request and request.client else None,
        ))

    db.commit()
    db.refresh(insp)

    results = db.query(InspectionResult)\
        .filter(InspectionResult.inspection_id == insp.id)\
        .join(FormItem).order_by(FormItem.seq).all()
    sigs = db.query(Signature).filter(Signature.inspection_id == insp.id).all()
    insp.pdf_path = build_inspection_pdf(insp, results, created, sigs)
    db.commit()

    return {"ok": True, "inspection_id": insp.id, "pdf_url": f"/api/inspections/{insp.id}/pdf",
            "finding_ids": [f.id for f in created]}


@app.get("/api/inspections")
def list_inspections(site_id: int = None, days: int = 30,
                     db: Session = Depends(get_db), user=Depends(need_login)):
    q = db.query(Inspection).filter(
        Inspection.inspect_date >= date.today() - timedelta(days=days),
        Inspection.status != "void")
    if site_id:
        q = q.filter(Inspection.site_id == site_id)
    rows = q.order_by(Inspection.inspect_date.desc(), Inspection.id.desc()).limit(300).all()
    out = []
    for i in rows:
        fails = sum(1 for r in i.results if r.result == "fail")
        out.append({
            "id": i.id, "site": i.site.name, "site_id": i.site_id,
            "building": i.building,
            "form_code": i.form_code, "form_title": i.form.title,
            "inspect_date": i.inspect_date.isoformat(), "location": i.location,
            "inspector": i.inspector_name or i.inspector.display_name, "status": i.status,
            "fail_count": fails, "item_count": len(i.results),
            "pdf_url": f"/api/inspections/{i.id}/pdf" if i.pdf_path else None,
        })
    return out


@app.get("/api/inspections/{insp_id}")
def get_inspection(insp_id: int, db: Session = Depends(get_db), user=Depends(need_login)):
    i = db.get(Inspection, insp_id)
    if not i:
        raise HTTPException(404, "查無此單")
    return {
        "id": i.id, "site": i.site.name, "form_title": i.form.title,
        "inspect_date": i.inspect_date.isoformat(), "location": i.location,
        "weather": i.weather, "inspector": i.inspector_name or i.inspector.display_name, "status": i.status,
        "results": [{"seq": r.item.seq, "category": r.item.category, "text": r.item.text,
                     "result": r.result, "remark": r.remark}
                    for r in sorted(i.results, key=lambda x: x.item.seq)],
        "findings": [{"id": f.id, "description": f.description,
                      "hazard_label": f.hazard_label, "status": f.status}
                     for f in i.findings],
        "pdf_url": f"/api/inspections/{i.id}/pdf" if i.pdf_path else None,
    }


@app.get("/api/inspections/{insp_id}/pdf")
def inspection_pdf(insp_id: int, db: Session = Depends(get_db), user=Depends(need_login)):
    i = db.get(Inspection, insp_id)
    if not i or not i.pdf_path:
        raise HTTPException(404, "PDF 尚未產生")
    path = os.path.join(BASE_DIR, i.pdf_path)
    if not os.path.exists(path):
        raise HTTPException(404, "PDF 檔案不存在")
    return FileResponse(path, media_type="application/pdf",
                        filename=os.path.basename(path))


# ==========================================================================
# 每日協議、巡視及處理紀錄表
# ==========================================================================
@app.post("/api/coordinations")
def create_coordination(payload: dict = Body(...), db: Session = Depends(get_db),
                        request: Request = None, user=Depends(need_login)):
    co = Coordination(
        site_id=int(payload["site_id"]),
        building=clean_building(payload),
        meeting_date=date.fromisoformat(payload.get("meeting_date")
                                        or date.today().isoformat()),
        work_date=date.fromisoformat(payload.get("work_date") or date.today().isoformat()),
        weather=payload.get("weather"),
        agreement_text=payload.get("agreement_text"),
        patrol_text=payload.get("patrol_text"),
        handling_text=payload.get("handling_text"),
        recorder_name=(payload.get("recorder_name") or "").strip() or None,
        status="submitted", submitted_at=datetime.now(), created_by=user["id"],
    )
    db.add(co)
    db.flush()

    for a in payload.get("attendees", []):
        db.add(CoordinationAttendee(
            coordination_id=co.id, work_item=a.get("work_item"),
            vendor_id=int(a["vendor_id"]) if a.get("vendor_id") else None,
            vendor_name=a.get("vendor_name"), trade=a.get("trade"),
            person_name=a.get("person_name"), employee_no=a.get("employee_no"),
            work_content=a.get("work_content"),
        ))

    created = []
    for f in payload.get("findings", []):
        action = f.get("action_type", "onsite")
        due = f.get("due_date")
        fd = Finding(
            site_id=co.site_id, building=co.building, coordination_id=co.id,
            source="coordination", found_at=datetime.now(),
            location=f.get("location"), hazard_code=f.get("hazard_code", "OTHER"),
            hazard_label=f.get("hazard_label", "其他"), description=f["description"],
            vendor_id=int(f["vendor_id"]) if f.get("vendor_id") else None,
            responsible_person=f.get("responsible_person"),
            severity=f.get("severity", "minor"), action_type=action,
            due_date=date.fromisoformat(due) if due and action == "scheduled" else None,
            photo_before=f.get("photo_before"), photo_after=f.get("photo_after"),
            created_by=user["id"],
        )
        if action == "onsite":
            fd.mark_fixed_onsite(f.get("fix_note"))
        db.add(fd)
        created.append(fd)

    for s in payload.get("signatures", []):
        db.add(Signature(
            coordination_id=co.id, role=s.get("role", "檢查人員"),
            signer_id=user["id"], signer_name=s.get("signer_name") or user["name"],
            image_path=_save_data_url(s.get("image"), SIG_DIR, "sig"),
            signed_ip=request.client.host if request and request.client else None,
        ))

    db.commit()
    db.refresh(co)
    sigs = db.query(Signature).filter(Signature.coordination_id == co.id).all()
    co.pdf_path = build_coordination_pdf(co, co.attendees, created, sigs)
    db.commit()
    return {"ok": True, "coordination_id": co.id,
            "pdf_url": f"/api/coordinations/{co.id}/pdf"}


@app.get("/api/coordinations")
def list_coordinations(days: int = 30, db: Session = Depends(get_db),
                       user=Depends(need_login)):
    rows = db.query(Coordination)\
        .filter(Coordination.work_date >= date.today() - timedelta(days=days),
                Coordination.status != "void")\
        .order_by(Coordination.work_date.desc()).limit(200).all()
    return [{"id": c.id, "site": c.site.name, "building": c.building,
             "work_date": c.work_date.isoformat(),
             "attendee_count": len(c.attendees), "status": c.status,
             "pdf_url": f"/api/coordinations/{c.id}/pdf" if c.pdf_path else None}
            for c in rows]


@app.get("/api/coordinations/{co_id}/pdf")
def coordination_pdf(co_id: int, db: Session = Depends(get_db), user=Depends(need_login)):
    c = db.get(Coordination, co_id)
    if not c or not c.pdf_path:
        raise HTTPException(404, "PDF 尚未產生")
    path = os.path.join(BASE_DIR, c.pdf_path)
    if not os.path.exists(path):
        raise HTTPException(404, "PDF 檔案不存在")
    return FileResponse(path, media_type="application/pdf",
                        filename=os.path.basename(path))


# ==========================================================================
# 缺失
# ==========================================================================
@app.get("/api/findings")
def list_findings(site_id: int = None, status: str = None, overdue: bool = False,
                  days: int = 30, db: Session = Depends(get_db), user=Depends(need_login)):
    q = db.query(Finding).filter(
        Finding.found_at >= datetime.now() - timedelta(days=days))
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
        # 處置可複選、覆驗退回紀錄：前端已會顯示，地端先前沒回傳
        "dispositions": [d for d in (f.dispositions or "").split(",") if d],
        "penalty": float(f.penalty) if f.penalty is not None else None,
        "review_note": f.review_note,
    } for f in rows]


@app.post("/api/findings")
def create_finding(payload: dict = Body(...), db: Session = Depends(get_db),
                   user=Depends(need_login)):
    action = payload.get("action_type", "onsite")
    due = payload.get("due_date")
    f = Finding(
        site_id=int(payload["site_id"]), building=clean_building(payload),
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


@app.post("/api/findings/{fid}/fix")
def fix_finding(fid: int, payload: dict = Body(...), db: Session = Depends(get_db),
                user=Depends(need_login)):
    f = db.get(Finding, fid)
    if not f:
        raise HTTPException(404, "查無此缺失")
    f.fixed_at = datetime.now()
    f.fix_note = payload.get("fix_note")
    f.photo_after = payload.get("photo_after") or f.photo_after
    f.status = "fixed"
    db.commit()
    return {"ok": True}


@app.post("/api/findings/{fid}/verify")
def verify_finding(fid: int, db: Session = Depends(get_db), user=Depends(need_login)):
    if user["role"] not in ("safety", "manager", "admin"):
        raise HTTPException(403, "僅職安人員或主管可複驗")
    f = db.get(Finding, fid)
    if not f:
        raise HTTPException(404, "查無此缺失")
    f.verifier_id = user["id"]
    f.verified_at = datetime.now()
    f.status = "closed"
    db.commit()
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
    if not f:
        raise HTTPException(404, "查無此缺失")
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
    # 回傳可直接放進 href 的絕對路徑，與 Netlify 版的回傳格式一致
    return {"ok": True, "path": "/" + os.path.relpath(path, BASE_DIR).replace("\\", "/")}


# ---------------------------------------------------------------------------
# 監視器判讀：隨機截圖＋初判＋現場查核（見 docs/監視器危害辨識.md）
#
# 看板與監視器頁在內網免登入模式（PUBLIC_DASHBOARD）下可以看判讀截圖；
# 查核人員姓名、排除原因、查核單 PDF、確認／排除等動作一律要登入。
# 沒設定隨機截圖（CCTV_SNAP_SOURCES）的主機與工地檢視器，整組回 404，
# 前端看 branding.cctv_hazards 就不會呼叫。
# ---------------------------------------------------------------------------
def _cctv_gate(request: Request):
    if not cctv.snap_configured():
        raise HTTPException(status_code=404, detail="這台主機沒有設定監視器截圖")
    if not PUBLIC_DASHBOARD and not current_user(request):
        raise HTTPException(status_code=401, detail="請先登入")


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
def cctv_hazards_overview(request: Request, day: Optional[str] = None,
                          db: Session = Depends(get_db)):
    _cctv_gate(request)
    try:
        d = date.fromisoformat(day) if day else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式應為 YYYY-MM-DD")
    wl, _ = worklog_section(db, d)
    return cctv_hazards.overview(db, d, hazards_section(wl, planned_tasks(db, d)),
                                 full=_logged_in(request))


@app.get("/api/cctv-hazards/snapshot/{snapshot_id}")
def cctv_hazards_snapshot(snapshot_id: int, request: Request, db: Session = Depends(get_db)):
    _cctv_gate(request)
    detail = cctv_hazards.snapshot_detail(db, snapshot_id, full=_logged_in(request))
    if detail is None:
        raise HTTPException(status_code=404, detail="查無此截圖")
    return detail


@app.get("/api/cctv-hazards/image/{snapshot_id}")
def cctv_hazards_image(snapshot_id: int, request: Request, w: Optional[int] = None,
                       db: Session = Depends(get_db)):
    """原始截圖。w＝縮小寬度（監視器頁卡片用 640，框由前端以比例座標疊上）。"""
    _cctv_gate(request)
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
    _cctv_gate(request)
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
def cctv_live_cameras(request: Request):
    """即時六格頁用：隨機截圖設定中的畫面清單（不含網址帳密），依設定順序。"""
    _cctv_gate(request)
    return {"cameras": cctv.snap_cameras()}


@app.get("/api/cctv-hazards/alerts")
def cctv_hazards_alerts(request: Request, site_id: Optional[int] = None, sev: int = 2,
                        db: Session = Depends(get_db)):
    """看板用：待查核項目＋各畫面最新判讀。規則見 cctv_hazards 模組說明。"""
    _cctv_gate(request)
    return cctv_hazards.alerts(db, site_id=site_id, min_severity=_sev(sev))


@app.get("/api/cctv-hazards/annotated/{snapshot_id}")
def cctv_hazards_annotated(snapshot_id: int, request: Request, f: Optional[int] = None,
                           sev: int = 1, w: Optional[int] = None, db: Session = Depends(get_db)):
    """畫好危害框與編號的截圖。f＝只強調某一項；w＝寬度（縮圖用 320～480）。

    ETag 由（截圖、最新判讀、強調項、門檻、寬度）組成，先算 ETag 再決定要不要畫：
    看板每 15 秒換圖、縮圖重新整理，只要判讀沒變都是 304。
    """
    _cctv_gate(request)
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
    _cctv_gate(request)
    item = cctv_hazards.item_detail(db, finding_id)
    if item is None:
        raise HTTPException(status_code=404, detail="查無此項目，或該截圖已重新判讀")
    return item


@app.get("/api/cctv-hazards/finding/{finding_id}/report.pdf")
def cctv_hazards_report(finding_id: int, request: Request, db: Session = Depends(get_db),
                        user=Depends(need_login)):
    """單一危害項目的查核單 PDF。即時產生、不存檔：資料都在資料庫，
    隨時可重產；查核後的紙本簽名掃描才是要留存的紀錄。已查核的帶出結果與缺失單號。"""
    _cctv_gate(request)
    ctx = cctv_hazards.report_context(db, finding_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="查無此項目，或該截圖已重新判讀")
    return Response(content=build_cctv_check_pdf(ctx), media_type="application/pdf",
                    headers={"Content-Disposition":
                             f'inline; filename="CV-{finding_id:06d}.pdf"',
                             "Cache-Control": "no-store"})


@app.get("/api/cctv-hazards/checks")
def cctv_hazards_checks(request: Request, site_id: Optional[int] = None,
                        db: Session = Depends(get_db), user=Depends(need_login)):
    """缺失清單「監視器初判・待查核」：待查核（與看板同一份）＋今日已處理。"""
    _cctv_gate(request)
    a = cctv_hazards.alerts(db, site_id=site_id, min_severity=2)
    return {"site_code": a["site_code"], "pending": a["items"],
            "suppressed": a["suppressed"],
            "handled": cctv_hazards.handled_today(db, site_id=site_id),
            "can_dismiss": user.get("role") in cctv_hazards.CHECK_ROLES}


@app.post("/api/cctv-hazards/finding/{finding_id}/confirm")
def cctv_hazards_confirm(finding_id: int, request: Request, payload: dict = Body(...),
                         db: Session = Depends(get_db), user=Depends(need_login)):
    """現場確認屬實：開立正式缺失（地端，source=cctv）。"""
    _cctv_gate(request)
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
    _cctv_gate(request)
    if user.get("role") not in cctv_hazards.CHECK_ROLES:
        raise HTTPException(status_code=403, detail="僅職安人員或主管可以排除")
    try:
        cctv_hazards.dismiss(db, finding_id, payload, user)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


def finding_stats(db: Session) -> dict:
    """今日新增／未結案／逾期三個彙總數字，COUNT 聚合、不撈整表。

    首頁與工地看板共用同一份，同一個標籤在兩個螢幕上才不會是兩種數字。
    刻意不設時間窗：「逾期未改善」放越久越該被看到，設了 30 天窗
    反而讓拖最久的那筆先從牆上消失。
    逾期條件須與 Finding.is_overdue 一致（限期改善、有期限、未複驗
    結案、期限已過）——改其中一邊時另一邊要跟上。
    """
    today = date.today()
    day_start = datetime(today.year, today.month, today.day)
    count = func.count(Finding.id)
    return {
        # 今天新填的。作業日期不行：多數的單隔天才補填，永遠算不進「今日」
        "findings_today": db.query(count)
            .filter(Finding.created_at >= day_start).scalar() or 0,
        "open": db.query(count)
            .filter(Finding.status.in_(("open", "fixed"))).scalar() or 0,
        "overdue": db.query(count)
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
    q = db.query(Finding).filter(Finding.found_at >= datetime.now() - timedelta(days=days))
    if site_id:
        q = q.filter(Finding.site_id == site_id)
    out = finding_breakdown(q.all(), date.today())
    out["days"] = days
    return out


@app.get("/api/findings/summary")
def findings_summary(db: Session = Depends(get_db), user=Depends(need_login)):
    """首頁「缺失概況」的三個數字。

    與雲端同名同結構：首頁兩邊共用同一份程式碼，端點不一致就得在前端分岔。
    只要三個數字，COUNT 聚合即可。
    """
    return finding_stats(db)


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
        st = stations.setdefault(r.device_id, {
            "device_id": r.device_id, "site": None, "site_code": r.site_code,
            "station": r.device_id, "reading_at": None, "metrics": {},
        })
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
    if INGEST_TOKENS.get(vendor_code) != token:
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
def device_latest(site_code: str = None, device_type: str = None, limit: int = 50,
                  db: Session = Depends(get_db)):
    q = db.query(DeviceReading)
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
def serve_upload(subpath: str, user=Depends(need_login)):
    full = os.path.realpath(os.path.join(UPLOAD_DIR, subpath))
    # realpath 之後再驗證前綴，.. 與符號連結都繞不出上傳目錄
    if not full.startswith(os.path.realpath(UPLOAD_DIR) + os.sep):
        raise HTTPException(status_code=404, detail="檔案不存在")
    if not os.path.isfile(full):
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
BRAND_DIR = os.path.join(os.path.dirname(BASE_DIR), "data")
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
def branding():
    """品牌識別。前端據此渲染版頭，公司名稱不寫死在程式碼或版控中。
    logo：有沒有放公司標誌檔（版頭才去要圖；沒放就顯示公司名稱文字）。"""
    return {**BRANDING, "logo": all(os.path.isfile(os.path.join(BRAND_DIR, f))
                                    for f in BRAND_FILES.values())}


@app.get("/api/health")
def health(db: Session = Depends(get_db)):
    """健康檢查：確認資料庫連得上、模板已匯入。"""
    return {
        "ok": True,
        "database": db_info(),
        "form_templates": db.query(FormTemplate).count(),
        "form_items": db.query(FormItem).count(),
        "findings": db.query(Finding).count(),
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }


@app.on_event("startup")
def _startup():
    init_db()
    print(f"[safety-ops] 資料庫：{db_info()}")
