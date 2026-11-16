# -*- coding: utf-8 -*-
"""填報預設清單、廠商預帶、帶入當日出工（搬自雲端 api.mts）。

/api/form-options（GET、POST）、/api/form-options/rename、/api/form-options/hide、
/api/vendors/hints、/api/worklog/day。清理規則在 form_options.py。

權限比照雲端：登入即可。工地使用者就能維護清單，等管理員建檔現場只會亂打或卡住。
"""
import re
from datetime import date, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .db import FormOption, Site, WorklogReport
from . import site_scope
from .deps import get_db, need_forms_onprem, need_login
from .form_options import (
    UNNAMED_VENDOR, _jstr, _now, _s, clean_person, clean_task_text, js_parse_int, js_slice,
    js_trim, option_lists, option_value_error, report_vendor, site_code_of, split_trades,
)

router = APIRouter()


def _site_allowed(user, site_id) -> bool:
    """依工地隔離：只能讀寫自己綁的工地的清單（管理員不限；site_scope）。"""
    return site_scope.allowed(user, js_parse_int(_s(site_id) or "0"))


def _code_or_404(db: Session, site_id, user) -> str:
    code = site_code_of(db, site_id)
    if not code or not _site_allowed(user, site_id):
        raise HTTPException(404, "查無此工地")
    return code


def _site_rows(db: Session, code: str, field: str) -> list[FormOption]:
    """某工地某欄位的所有列。文字比對在 Python 做：與雲端一樣逐字。"""
    return [o for o in db.query(FormOption)
            .filter(FormOption.site_code == code, FormOption.field == field)
            .order_by(FormOption.id) if o.site_code == code and o.field == field]


def _retry(db: Session, work):
    """先讀後寫的 upsert 在兩人同時新增時會撞唯一鍵：退回重做一次（第二次讀得到對方那筆）。"""
    try:
        return work()
    except IntegrityError:
        db.rollback()
        return work()


@router.get("/api/form-options")
def get_form_options(request: Request, site_id: str = "", db: Session = Depends(get_db)):
    """填報預設清單：協議巡視表、自主檢查表的可搜尋下拉。各工地各自一份，
    內容來自歷史出工回報（重算）與現場新增、表單送出累積。"""
    user = need_login(request)
    return option_lists(db, _code_or_404(db, site_id, user))


# 下列三支都回完整清單，前端直接覆蓋本地，不自己推算。
@router.post("/api/form-options", dependencies=[Depends(need_forms_onprem)])
def add_form_option(request: Request, b: dict = Body(...), db: Session = Depends(get_db)):
    """「＋ 新增」：逐筆合併，兩人同時新增不會互蓋；曾被刪除的由這裡恢復。"""
    user = need_login(request)
    code = _code_or_404(db, b.get("site_id"), user)
    value = js_trim(_s(b.get("value")))
    bad = option_value_error(b.get("field"), value)
    if bad:
        raise HTTPException(400, bad)
    field = _jstr(b.get("field"))
    vendor = "" if field == "vendor" else js_slice(js_trim(_s(b.get("vendor"))), 0, 64)

    def work():
        rows = _site_rows(db, code, field)
        # 只差大小寫視為同值：abc 已存在時輸入 ABC 不另存一筆（只認還在清單上的）
        groups: dict[str, bool] = {}
        for o in rows:
            groups[o.value] = groups.get(o.value, True) and bool(o.active)
        same = [v for v, active in groups.items() if active and v.lower() == value.lower()]
        stored = value if value in same else (same[0] if same else value)
        today, now = date.today(), _now()
        mine = next((o for o in rows if o.value == stored and o.vendor == vendor
                     and o.source == "manual"), None)
        if mine:
            mine.n, mine.last_used, mine.active, mine.updated_at = mine.n + 1, today, True, now
        else:
            db.add(FormOption(site_code=code, field=field, value=stored, vendor=vendor,
                              source="manual", n=1, last_used=today, active=True, updated_at=now))
        for o in rows:
            if o.value == stored and not o.active:
                o.active, o.canonical, o.updated_at = True, None, now
        db.commit()
        return stored

    stored = _retry(db, work)
    return {"ok": True, "value": stored, "options": option_lists(db, code)}


@router.post("/api/form-options/rename", dependencies=[Depends(need_forms_onprem)])
def rename_form_option(request: Request, b: dict = Body(...), db: Session = Depends(get_db)):
    """改正錯字：舊值停用並記下新值、先前改到舊值的跟著指向新值、次數併到新值
    （新值已存在就是合併）。已送出的單據不動：送出即已簽核存查。"""
    user = need_login(request)
    code = _code_or_404(db, b.get("site_id"), user)
    frm = _s(b.get("from"))
    to = js_trim(_s(b.get("to")))
    bad = option_value_error(b.get("field"), to)
    if bad:
        raise HTTPException(400, bad)
    field = _jstr(b.get("field"))
    if frm == to:
        return {"ok": True, "options": option_lists(db, code)}

    def work():
        rows = _site_rows(db, code, field)
        now = _now()
        moved = [o for o in rows if o.value == frm and o.active]
        if not moved:
            db.rollback()
            return False
        merged: dict[str, dict] = {}
        for o in moved:
            m = merged.setdefault(o.vendor, {"n": 0, "last": None})
            m["n"] += o.n or 0
            if o.last_used and (m["last"] is None or o.last_used > m["last"]):
                m["last"] = o.last_used
            o.active, o.canonical, o.updated_at = False, to, now
        for o in rows:                                   # 先前改到舊值的跟著指向新值
            if o.canonical == frm and o.value != to:
                o.canonical, o.updated_at = to, now
        for vendor, m in merged.items():
            hit = next((o for o in rows if o.value == to and o.vendor == vendor
                        and o.source == "form"), None)
            if hit:
                hit.n, hit.updated_at = hit.n + m["n"], now
            else:
                hit = FormOption(site_code=code, field=field, value=to, vendor=vendor, source="form",
                                 n=m["n"], last_used=m["last"], active=True, updated_at=now)
                db.add(hit)
                rows.append(hit)
        for o in rows:
            if o.value == to:
                o.active, o.canonical, o.updated_at = True, None, now
        if field == "vendor":        # 人員、職種記的「這家廠商用過」跟著換名
            every = [o for o in db.query(FormOption).filter(FormOption.site_code == code)
                     if o.site_code == code]
            taken = {(o.field, o.value, o.source) for o in every if o.vendor == to}
            for o in every:
                if o.vendor == frm and (o.field, o.value, o.source) not in taken:
                    o.vendor, o.updated_at = to, now
        db.commit()
        return True

    if not _retry(db, work):
        raise HTTPException(404, "這個選項可能已被改正或刪除，請重新整理")
    return {"ok": True, "options": option_lists(db, code)}


@router.post("/api/form-options/hide", dependencies=[Depends(need_forms_onprem)])
def hide_form_option(request: Request, b: dict = Body(...), db: Session = Depends(get_db)):
    """刪除：只標記不真的刪，重算時才不會長回來；不動任何單據。冪等：已經不在清單裡也算成功。"""
    user = need_login(request)
    code = _code_or_404(db, b.get("site_id"), user)
    field, value = _jstr(b.get("field")), _jstr(b.get("value"))
    now = _now()
    for o in _site_rows(db, code, field):
        if o.value == value:
            o.active, o.updated_at = False, now
    db.commit()
    return {"ok": True, "options": option_lists(db, code)}


def _latest_first(r):
    """report_date DESC, reported_at DESC NULLS LAST（同時間再依 id 新的在前）。"""
    return (r.report_date, r.reported_at is not None, r.reported_at or 0, r.id)


@router.get("/api/vendors/hints")
def vendor_hints(request: Request, site_id: str = "", db: Session = Depends(get_db)):
    """填報預帶：這個工地近 30 天出工回報裡各廠商最近一次的工種與作業主管。
    選了廠商就帶出工種／責任人，現場不必再打一次（仍可修改）。"""
    user = need_login(request)
    n = js_parse_int(site_id or "0")
    site = db.get(Site, n) if n else None
    if not site or not site_scope.allowed(user, site.id):
        return []
    since = date.today() - timedelta(days=30)
    rows = [r for r in db.query(WorklogReport)
            .filter(WorklogReport.site_code == site.code, WorklogReport.report_date >= since)
            if r.site_code == site.code]
    by_vendor: dict[str, list] = {}
    for r in sorted(rows, key=_latest_first, reverse=True):
        by_vendor.setdefault(r.vendor, []).append(r)
    out = []
    for vendor in sorted(by_vendor):
        latest = by_vendor[vendor][0]
        # 最近一次有寫的主管：當天沒寫不代表換人。「王大明/李小華」不預帶
        sup = next((x.supervisor for x in by_vendor[vendor]
                    if x.supervisor is not None and x.supervisor != ""), None)
        out.append({
            "vendor": vendor,
            # 「電班8、水班1」→「電班、水班」：預帶的是職種，人數由現場當天另計
            "trade": "、".join(t["name"] for t in split_trades(latest.trade_summary)) or None,
            "supervisor": clean_person(sup),
            "report_date": latest.report_date.isoformat() if latest.report_date else None,
        })
    return out


def _is_iso_date(v: str) -> bool:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def _shape(r, summary):
    """回報的廠商欄常帶人數或工項；看不出是廠商的留原文，由現場判斷。
    明確是工項的（鋼承板）不當廠商：供應商留空讓現場選，否則會多出一個假的簽名格。"""
    rv = report_vendor(r.vendor, summary)
    said = rv["work"]
    work = None if said == UNNAMED_VENDOR else said     # 沒寫廠商不是一種作業項目
    vendor = rv["vendor"] if rv["vendor"] is not None else (None if said else r.vendor)
    person = clean_person(r.supervisor)
    return {
        "building": r.building, "vendor": vendor, "work": work,
        "trade": rv["trade"] if rv["trade"] is not None else work,
        "headcount": r.headcount,
        "supervisor": person if person is not None else r.supervisor,
        "tasks": clean_task_text(r.tasks) or None,
    }


@router.get("/api/worklog/day")
def worklog_day(request: Request, site_id: str = "", db: Session = Depends(get_db)):
    """某日出工回報：協議巡視表的「參加協議人員」直接帶入，現場不必再打一次。

    雲端的「今天」讀看板快取；地端沒有快取，一律讀 worklog_reports（今天的資料多新，
    取決於出工資料寫進地端資料庫的頻率）。未來日期不帶。"""
    user = need_login(request)
    raw = request.query_params.get("date") or ""
    code = site_code_of(db, site_id) if _site_allowed(user, site_id) else None
    today = date.today().isoformat()
    day = raw if raw and _is_iso_date(raw) else today
    if not code or day > today:
        return {"date": day, "updated_at": None, "rows": []}
    # 0 人的是「施工回報」改版後消失的廠商，當天不在場
    rows = [r for r in db.query(WorklogReport)
            .filter(WorklogReport.site_code == code, WorklogReport.report_date == date.fromisoformat(day))
            if r.site_code == code and (r.headcount is None or r.headcount > 0)]
    rows.sort(key=lambda r: (r.vendor, r.id))
    return {"date": day, "updated_at": None, "rows": [_shape(r, r.trade_summary) for r in rows]}
