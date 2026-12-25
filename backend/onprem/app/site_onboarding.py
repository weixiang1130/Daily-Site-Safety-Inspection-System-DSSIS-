# -*- coding: utf-8 -*-
"""工地串接狀態（2026-12-16）：每個工務所的每一種資料來源「設了沒、有沒有資料進來、最後一筆何時」。

為什麼要有：接一個新工務所要動 6 種設定（監視器、門禁、氣象、出工、列控表、看板），
以前只能一項一項問、一項一項查。這裡一次列出來，指令工具（backend/tools/site_onboard.py）
與管理員網頁（/static/site-integrations.html）用同一份判斷。

只看「設定裡有沒有對應到這個工務所」與「資料庫裡最後一筆」——
  - 不連任何設備：門禁雲端帳密錯會停止重試（collectors/face_moa.py），檢查不能去碰它
  - 不輸出網址、主機、帳密：只有畫面代號、筆數、時間（結果會被貼到對話或畫面上）
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Dict, Optional, Set

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import projects
from .db import CctvSnapshot, DeviceReading, PlannedTask, Site, WorkLog
from .deps import forms_onprem, get_db, need_login

# 超過這麼久沒有新資料就標「停了」（只是提醒：週日沒出工、沒截圖是正常的）
STALE = {"cctv": timedelta(days=2), "people": timedelta(days=1), "env": timedelta(hours=3),
         "worklog": timedelta(days=2)}

SOURCES = [
    ("sites", "工地與填報"), ("cctv", "監視器"), ("people", "門禁人數"), ("env", "環境／氣象"),
    ("worklog", "LINE 出工"), ("schedule", "列控表（今日工項）"), ("board", "看板作業循環"),
]

# 改了要重開服務才生效的設定（其餘由收集排程下一輪自己讀）
APP_KEYS = {"PROJECTS", "PRIMARY_SITE_CODE", "BUILDING_LABELS", "CCTV_SNAP_SOURCES", "CCTV_SNAP_SITE",
            "CAM_USER", "CAM_PASS"}


def _safe(fn, default):
    """讀設定失敗不能讓整頁掛掉；只回例外類型（訊息可能帶設定內容）。"""
    try:
        return fn(), None
    except (Exception, SystemExit) as e:                # noqa: BLE001（收集程式缺套件時 import 就 sys.exit）
        return default, type(e).__name__


# ---------------------------------------------------------------------------
# 設定：每種來源對應到哪些工地（不含任何網址、帳密）
# ---------------------------------------------------------------------------
def configured_map() -> Dict[str, dict]:
    """{來源: {"by_site": {工地代碼: [說明...]}, "error": 例外類型或 None}}"""
    out: Dict[str, dict] = {}

    def cctv():
        from . import cctv as c
        m: Dict[str, list] = {}
        for cam in c.snap_cameras():
            m.setdefault(cam["site"], []).append(f"{cam['camera']} {cam['label']}" if cam["label"] else cam["camera"])
        return m

    def people():
        from collectors import access, face, face_moa
        from .envfile import env
        m: Dict[str, list] = {}
        for _url, smap in face.devices():
            try:
                for code in set((json.loads(smap) or {}).values()):
                    m.setdefault(str(code), []).append("人臉辨識裝置")
            except ValueError:
                pass
        if face_moa.configured() and (env("FACE_MOA_SITE") or "").strip():
            m.setdefault(env("FACE_MOA_SITE").strip(), []).append("考勤雲門禁")
        if env("ACCESS_DB_HOST"):
            for code in set(access.site_filters().values()):
                m.setdefault(code, []).append("門禁資料庫")
        return m

    def envs():
        from collectors import weather, weather_cwa
        m: Dict[str, list] = {}
        for a in weather.accounts():
            for code in set((a.get("own_map") or a.get("site_map") or {}).values()):
                m.setdefault(str(code), []).append("工地微型氣象站")
        if weather_cwa.configured():
            for sid, code in weather_cwa.stations().items():
                m.setdefault(code, []).append(f"借用氣象署測站 {sid}（參考）")
        return m

    def worklog():
        from collectors import worklog as w
        return {code or projects.first_primary(): ["LINE 出工回報"] for code in w.worklog_sources()}

    for key, fn in (("cctv", cctv), ("people", people), ("env", envs), ("worklog", worklog)):
        by_site, err = _safe(fn, {})
        # 去重、保留順序
        out[key] = {"by_site": {k: list(dict.fromkeys(v)) for k, v in by_site.items()}, "error": err}
    return out


# ---------------------------------------------------------------------------
# 資料：每種來源在這些工地的最後一筆
# ---------------------------------------------------------------------------
def _latest(db: Session, codes: Set[str], first_group: bool) -> Dict[str, dict]:
    c = list(codes)
    out = {}
    q = db.query(func.max(CctvSnapshot.taken_at), func.count(CctvSnapshot.id)) \
        .filter(CctvSnapshot.site_code.in_(c), CctvSnapshot.taken_at >= datetime.combine(date.today(), datetime.min.time()))
    today_n = q.one()[1]
    last = db.query(func.max(CctvSnapshot.taken_at)).filter(CctvSnapshot.site_code.in_(c)).scalar()
    out["cctv"] = {"last": last, "count": f"今天 {today_n} 張截圖"}
    for t in ("people", "env"):
        row = (db.query(DeviceReading.reading_at, DeviceReading.vendor_code)
               .filter(DeviceReading.site_code.in_(c), DeviceReading.device_type == t)
               .order_by(DeviceReading.reading_at.desc()).first())
        out[t] = {"last": row[0] if row else None,
                  "count": ("氣象署參考測站" if row and row[1] == "cwa" else "") if t == "env" else ""}
    wq = db.query(func.max(WorkLog.report_date))
    wq = wq.filter((WorkLog.site_code.in_(c)) | (WorkLog.site_code.is_(None))) if first_group \
        else wq.filter(WorkLog.site_code.in_(c))
    wl = wq.scalar()
    out["worklog"] = {"last": datetime.combine(wl, datetime.min.time()) if wl else None, "count": "", "date_only": True}
    n, imp = (db.query(func.count(PlannedTask.id), func.max(PlannedTask.imported_at))
              .filter(PlannedTask.site_code.in_(c)).one())
    today_n = (db.query(func.count(PlannedTask.id))
               .filter(PlannedTask.site_code.in_(c), PlannedTask.is_leaf == True,  # noqa: E712（SQL Server 不認 IS 1）
                       PlannedTask.start_date <= date.today(), PlannedTask.end_date >= date.today()).scalar())
    out["schedule"] = {"last": imp, "count": f"{n} 個工項、今天進行中 {today_n} 項" if n else ""}
    return out


def _fmt(t: Optional[datetime]) -> str:
    if not t:
        return ""
    return t.strftime("%m/%d %H:%M") if t.date() != date.today() else "今天 " + t.strftime("%H:%M")


def _board_schedule(site: Optional[Site]) -> int:
    if not site:
        return 0
    from .site_board import apply_local, load_config
    cfg = load_config(site.board_config)
    apply_local(cfg, site.board_local)
    return len(cfg.get("schedule") or [])


def status(db: Session, only: Optional[str] = None) -> dict:
    """全部工務所（或 only 指定的那一個）的串接狀態。"""
    conf = configured_map()
    groups = projects.groups()
    if not groups:                                      # 單一工地部署：沒有工務所分組
        first = projects.first_primary()
        groups = [{"primary": first, "sites": {first: ""}}] if first else []
    sites = {s.code: s for s in db.query(Site).all()}
    now = datetime.now()
    first_primary = groups[0]["primary"] if groups else None
    result = []
    for g in groups:
        if only and g["primary"] != only:
            continue
        codes = set(g["sites"]) | {g["primary"]}
        prim = sites.get(g["primary"])
        latest = _latest(db, codes, g["primary"] == first_primary)
        items = []
        # 工地與填報
        missing = sorted(c for c in codes if c not in sites)
        inactive = sorted(c for c in codes if c in sites and not sites[c].active)
        # 切換到內網填報前，工地主檔的正本在雲端（只在內網啟用會被 18:00 同步蓋回）；切換後同步停用，改在內網做
        where = "在內網的系統管理{}" if forms_onprem() else "在雲端的系統管理{}，等每天 18:00 同步帶回"
        if missing:
            items.append({"key": "sites", "state": "missing",
                          "detail": f"資料庫沒有工地 {'、'.join(missing)}（要先{where.format('新增')}）"})
        elif inactive:
            items.append({"key": "sites", "state": "warn",
                          "detail": f"{'、'.join(inactive)} 未啟用：填報選單看不到（{where.format('啟用')}）"})
        else:
            items.append({"key": "sites", "state": "ok", "detail": f"{len(codes)} 個工地都已啟用"})
        # 四種設定＋資料的來源
        for key in ("cctv", "people", "env", "worklog"):
            c = conf[key]
            what = [x for code in sorted(codes) for x in c["by_site"].get(code, [])]
            lt = latest[key]
            if c["error"]:
                state, detail = "error", f"設定讀不出來（{c['error']}），請檢查設定檔格式"
            elif not what and lt["last"] and now - lt["last"] <= STALE[key]:
                # 服務只在啟動時讀一次設定檔：開辦工具剛加的來源，收集排程已經在收，這裡要重開服務才看得到設定
                state, detail = "warn", "有資料進來，但服務啟動時還沒有這項設定（剛加的？重開服務後顯示）"
            elif not what:
                state, detail = "unset", "未設定"
            elif not lt["last"]:
                state, detail = "warn", "已設定，還沒有收到資料（收集排程跑過一輪後再看）"
            elif (key in ("cctv", "people") and now.weekday() < 6 and now.hour >= 11
                  and lt["last"].date() < now.date()):
                # 平日過了上午還沒有今天的資料：多半是設備或工地網路斷了（截圖排程從 07:30 起）
                state, detail = "warn", f"今天還沒有資料（最後一筆 {_fmt(lt['last'])}），請查設備或工地網路"
            elif now - lt["last"] > STALE[key]:
                state, detail = "warn", f"已設定，但 {_fmt(lt['last'])} 之後沒有新資料"
            else:
                state, detail = "ok", "正常"
            last = (("今天" if lt["last"].date() == now.date() else lt["last"].strftime("%m/%d"))
                    if lt.get("date_only") and lt["last"] else _fmt(lt["last"]))
            items.append({"key": key, "state": state, "detail": detail,
                          "configured": what if key == "cctv" else list(dict.fromkeys(what)),
                          "last": last, "count": lt["count"]})
        sch = latest["schedule"]
        items.append({"key": "schedule", "state": "ok" if sch["count"] else "unset",
                      "detail": "已匯入" if sch["count"] else "未匯入（backend/tools/import_schedule.py）",
                      "last": _fmt(sch["last"]), "count": sch["count"]})
        n = _board_schedule(prim)
        items.append({"key": "board", "state": "ok" if n else "unset",
                      "detail": f"{n} 個時段" if n else "未設定（可從其他工務所複製）",
                      "local": bool(prim and prim.board_local)})
        labels = dict(SOURCES)
        for it in items:
            it["label"] = labels[it["key"]]
        result.append({"primary": g["primary"], "name": prim.name if prim else g["primary"],
                       "sites": sorted(codes), "items": items,
                       "ready": sum(1 for it in items if it["state"] == "ok"), "total": len(items)})
    return {"projects": result, "generated_at": now.isoformat(timespec="seconds")}


# ---------------------------------------------------------------------------
# 複製看板設定（寫地端覆寫 board_local：board_config 每次同步會被雲端整包蓋掉）
# ---------------------------------------------------------------------------
COPYABLE = ("schedule", "contacts", "safety", "announcements")


def copy_board(db: Session, src_code: str, dst_code: str, sections, force: bool = False) -> dict:
    """把來源工地「目前看板顯示的」那幾個區塊，存成目標工地的地端覆寫。回傳 {"previous": 舊 board_local}。

    防呆：來源那一區塊是空的不複製（會把目標洗成空白）；目標那一區塊已經有內容，沒給 force 不覆蓋。"""
    from .site_board import LOCAL_SECTIONS, apply_local, load_config, load_local, validate_config
    sections = [s for s in sections if s in LOCAL_SECTIONS]
    if not sections:
        raise ValueError("沒有可複製的區塊")
    if src_code == dst_code:
        raise ValueError("來源與目標是同一個工地")
    src = db.query(Site).filter(Site.code == src_code).first()
    dst = db.query(Site).filter(Site.code == dst_code).first()
    if not src or not dst:
        raise ValueError("找不到工地 " + (src_code if not src else dst_code))
    shown = load_config(src.board_config)
    apply_local(shown, src.board_local)
    empty = [s for s in sections if not shown.get(s)]
    if empty:
        raise ValueError(f"{src_code} 看板的 {'、'.join(empty)} 是空的，不複製")
    cur = load_config(dst.board_config)
    apply_local(cur, dst.board_local)
    filled = [s for s in sections if cur.get(s)]
    if filled and not force:
        raise ValueError(f"{dst_code} 看板的 {'、'.join(filled)} 已經有內容；確定要蓋掉才加 force")
    cloud = load_config(dst.board_config)
    cleaned = validate_config({**{k: cloud[k] for k in LOCAL_SECTIONS}, **{s: shown[s] for s in sections}})
    previous = dst.board_local
    local = load_local(dst.board_local)
    at = datetime.now().astimezone().isoformat(timespec="seconds")
    for s in sections:
        local[s] = {"value": cleaned[s], "base": cloud[s], "at": at}
    dst.board_local = json.dumps(local, ensure_ascii=False)
    db.commit()
    return {"previous": previous, "sections": sections, "site_id": dst.id}


# ---------------------------------------------------------------------------
# 管理員網頁用的 API（不掛 need_forms_onprem：只讀狀態＋寫地端專屬欄位，切換前也能用）
# ---------------------------------------------------------------------------
def _admin(request: Request):
    user = need_login(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="僅系統管理員可使用")
    return user


router = APIRouter(dependencies=[Depends(_admin)])


@router.get("/api/site-integrations")
def api_status(request: Request, db: Session = Depends(get_db)):
    from .auth import current_user
    vp = (current_user(request) or {}).get("view_project")
    data = status(db, only=vp)
    data["view_project"] = vp
    data["sources"] = [{"key": k, "label": l} for k, l in SOURCES]
    return data


@router.post("/api/site-integrations/copy-board")
def api_copy_board(request: Request, body: dict = Body(...), db: Session = Depends(get_db)):
    src, dst = str(body.get("from") or "").strip(), str(body.get("to") or "").strip()
    sections = body.get("sections") or ["schedule"]
    if not isinstance(sections, list):
        raise HTTPException(status_code=400, detail="sections 應為清單")
    try:
        res = copy_board(db, src, dst, [str(s) for s in sections], force=body.get("force") is True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 操作日誌由中介層自動記（誰、何時、site_id）；要還原：backend/tools/board_local.py clear <目標> <區塊>
    return {"ok": True, "site_id": res["site_id"], "sections": res["sections"],
            "had_previous": bool(res["previous"])}
