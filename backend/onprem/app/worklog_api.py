# -*- coding: utf-8 -*-
"""出工資料庫：推送入口與資料庫頁（搬自雲端 api.mts，見 docs/搬回內網進度.md）。

- POST /api/v1/ingest/worklog   收集程式每晚推送（Bearer WALL_INGEST_TOKEN）
- GET  /api/worklog/summary     概況與各工地一列
- GET  /api/worklog/trades      工種寫法統計（供歸類）
- POST /api/worklog/trade-aliases  工種歸類維護
- GET  /api/worklog/export      CSV 匯出（reports／trades／rejects）

與雲端的差異（都是 SQL Server 的關係）：
- 雲端以唯一鍵 (site_code, report_date, building, vendor) upsert。地端那幾欄是預設
  定序（CI_AS，不分大小寫全半形、把 emoji 當不存在），直接加唯一索引會把雲端
  認為不同的兩家廠商當成同一筆。所以鍵的比對在 Python 以完全相同的字串做，
  唯一性由這裡維持（同一進程以鎖串起來，推送一次一批）。
- cloud_id：地端新建的列給負數（目前最小值再減一），不會撞到雲端的正整數 id。
  推送與同步（SYNC_WORKLOG）只能二擇一——同步以雲端 id 對帳，會刪掉負數那些。
- 單一查詢的參數上限約 2100，所有 IN 都分批（每批 500）。
- 字串長度依 UTF-16 計（與雲端 JS 的 slice、SQL Server 的 NVARCHAR(n) 相同）。
"""
import hmac
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .db import (SessionLocal, Site, WorklogReject, WorklogReport, WorklogTrade,
                 WorklogTradeAlias)
from . import site_scope
from .deps import get_db, need_forms_onprem, need_login
from .trade_class import BY_LABEL

router = APIRouter()

WORKLOG_MAX_REPORTS = 1000     # 單次推送上限；收集程式會分批
WORKLOG_MAX_OWNED = 50000      # 「訊息→鍵」對照的上限（全部歷史回補時一次送完）
# 單一廠商一天的人數上限。解析器會把「聯絡電話：0912345678」這類行當成人數，
# 超過 int 範圍時整批寫入失敗、之後每晚卡在同一批——寧可把離譜值存成 NULL
WORKLOG_MAX_HEADCOUNT = 2000
SITE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CHUNK = 500
# JS String.prototype.trim 去掉的空白（Python 的 strip() 不含 U+FEFF）
_JS_WS = (" \t\n\v\f\r         "
          "        　﻿")
_INGEST_LOCK = threading.Lock()
_VIEW_ROLES = ("admin", "manager", "safety")
_MISSING = object()


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _need(request: Request, roles, msg: str):
    user = need_login(request)
    if user.get("role") not in roles:
        raise HTTPException(status_code=403, detail=msg)
    return user


def _chunks(seq, n=_CHUNK):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _cut(s: str, n: int) -> str:
    """取前 n 個 UTF-16 單位（同 JS slice、NVARCHAR(n)），不留半個代理對。"""
    if len(s) <= n // 2:
        return s
    enc = s.encode("utf-16-le")
    if len(enc) <= 2 * n:
        return s
    part = enc[:2 * n]
    if 0xD8 <= part[-1] <= 0xDB:          # 最後一個單位是高代理 → 去掉
        part = part[:-2]
    return part.decode("utf-16-le", errors="ignore")


def _cut_opt(v, n: int):
    return None if v is None else _cut(str(v), n)


def _trim(v) -> str:
    return str(v).strip(_JS_WS)


def _is_iso_date(v) -> bool:
    """YYYY-MM-DD 且是真實存在的日期（2026-02-30 不算）。"""
    t = "" if v is None else str(v)
    if not _ISO_DATE_RE.match(t):
        return False
    try:
        date.fromisoformat(t)
        return True
    except ValueError:
        return False


def _headcount(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return v if isinstance(v, int) and 0 <= v <= WORKLOG_MAX_HEADCOUNT else None


def _ts(v):
    """推送來的時間（台北時間 ISO 字串）。帶時區的照雲端 ::timestamp 的作法直接去掉時區。"""
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise ValueError("時間格式錯誤")
    try:
        dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"時間格式錯誤：{v[:40]}")
    return dt.replace(tzinfo=None)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _primary_site() -> str:
    return os.environ.get("PRIMARY_SITE_CODE", "").strip()


# ---------------------------------------------------------------------------
# 推送入口
# ---------------------------------------------------------------------------
def _parse_ingest(b):
    """驗證並整理推送內容。格式錯誤丟 ValueError（訊息給 400 用）。"""
    if not isinstance(b, dict):
        b = {}
    reports = b.get("reports") if isinstance(b.get("reports"), list) else []
    rejects = b.get("rejects") if isinstance(b.get("rejects"), list) else []
    owned_in = b.get("owned", _MISSING)
    if len(reports) > WORKLOG_MAX_REPORTS:
        raise ValueError(f"單次最多 {WORKLOG_MAX_REPORTS} 筆")
    if owned_in is not _MISSING and (not isinstance(owned_in, list)
                                     or len(owned_in) > WORKLOG_MAX_OWNED):
        raise ValueError("owned 格式錯誤")
    for x in [*reports, *rejects, *(owned_in if owned_in is not _MISSING else [])]:
        if isinstance(x, dict) and x.get("site_code") is not None \
                and not SITE_CODE_RE.match(str(x["site_code"])):
            raise ValueError("工地代碼格式錯誤")
    for r in reports:
        if not isinstance(r, dict) or not _is_iso_date(r.get("report_date")) \
                or not _trim(r.get("vendor") or ""):
            raise ValueError("回報缺日期或廠商")
        if "trades" in r and not isinstance(r["trades"], list):
            raise ValueError("工種明細格式錯誤")
        if "superseded_message_ids" in r and not isinstance(r["superseded_message_ids"], list):
            raise ValueError("superseded_message_ids 格式錯誤")

    primary = _primary_site()

    def site_of(x):
        v = x.get("site_code") if isinstance(x, dict) else None
        return str(v) if v else primary

    seen = set()
    rows = []
    for r in reports:
        site_code = site_of(r)
        building = _cut(str(r.get("building") or ""), 32)
        vendor = _cut(_trim(r["vendor"]), 64)
        # 鍵用截斷後的值：兩筆只在第 64 字後不同時，會撞同一列
        key = (site_code, r["report_date"], building, vendor)
        if key in seen:
            continue                         # 同鍵只取第一筆（收集程式已去重）
        seen.add(key)
        trades = []
        for t in r.get("trades") or []:
            if not isinstance(t, dict):
                continue
            name = _trim(t.get("trade") or "")
            hc = _headcount(t.get("headcount"))
            if name and (hc or 0) > 0:
                trades.append((_cut(name, 32), hc))
        mid = r.get("message_id")
        rows.append({
            "key": key, "site_code": site_code, "report_date": date.fromisoformat(r["report_date"]),
            "building": building, "vendor": vendor,
            "headcount": _headcount(r.get("headcount")),
            "trade_summary": _cut_opt(r.get("trade_summary"), 128),
            "supervisor": _cut_opt(r.get("supervisor"), 64),
            "tasks": None if r.get("tasks") is None else str(r["tasks"]),
            "reporter": _cut_opt(r.get("reporter"), 128),
            "reported_at": _ts(r.get("reported_at")),
            "message_id": _cut(str(mid), 64) if mid not in (None, "") else None,
            "raw": None if r.get("raw") is None else str(r["raw"]),
            "superseded": [_cut(str(m), 64) for m in (r.get("superseded_message_ids") or [])
                           if m not in (None, "")],
            "trades": trades,
        })

    # 「訊息 → 它擁有的鍵」對照。資料庫裡某則訊息留在對照以外的鍵上，就是改判前的
    # 舊列，要刪。分批推送時只有最後一批帶完整 owned，前面幾批送空陣列＝不刪；
    # 沒有 owned 欄位（舊版收集程式）時退回用本批推出來的對照。
    if owned_in is not _MISSING:
        owned = [(site_of(o), o["report_date"], _cut(str(o.get("building") or ""), 32),
                  _cut(_trim(o.get("vendor") or ""), 64), _cut(str(o["message_id"]), 64))
                 for o in owned_in
                 if isinstance(o, dict) and o.get("message_id") and _is_iso_date(o.get("report_date"))]
    else:
        owned = [(*r["key"], m) for r in rows
                 for m in [r["message_id"], *r["superseded"]] if m]

    reject_rows = {}
    for x in rejects:
        if not isinstance(x, dict) or not x.get("message_id"):
            continue
        mid = _cut(str(x["message_id"]), 64)
        reject_rows[mid] = {                 # 同一則重複出現時取最後一筆
            "message_id": mid, "site_code": site_of(x), "reported_at": _ts(x.get("reported_at")),
            "reporter": _cut_opt(x.get("reporter"), 128),
            "raw": None if x.get("raw") is None else str(x["raw"]),
        }
    return rows, owned, list(reject_rows.values()), owned_in is _MISSING or len(owned_in) > 0


def _norm_key(rep):
    return (rep.site_code or "", rep.report_date, rep.building or "", rep.vendor)


def _apply_ingest(rows, owned, reject_rows, recompute: bool) -> dict:
    with _INGEST_LOCK:
        db = SessionLocal()
        try:
            now = _utcnow()
            owned_ids = sorted({o[4] for o in owned})

            # 1. 改判前的舊列：某則訊息在對照以外的鍵上
            if owned:
                owned_keys = {(o[0], date.fromisoformat(o[1]), o[2], o[3], o[4]) for o in owned}
                id_set = set(owned_ids)
                stale = []
                for part in _chunks(owned_ids):
                    q = (db.query(WorklogReport.id, WorklogReport.message_id, WorklogReport.site_code,
                                  WorklogReport.report_date, WorklogReport.building,
                                  WorklogReport.vendor)
                         .filter(WorklogReport.message_id.in_(part)))
                    for rid, mid, site, d, b, v in q:
                        # 預設定序下 IN 不分大小寫，這裡再以完全相同比對一次
                        if mid in id_set and (site or "", d, b or "", v, mid) not in owned_keys:
                            stale.append(rid)
                for part in _chunks(stale):
                    db.query(WorklogTrade).filter(WorklogTrade.report_id.in_(part)) \
                        .delete(synchronize_session=False)
                    db.query(WorklogReport).filter(WorklogReport.id.in_(part)) \
                        .delete(synchronize_session=False)
                db.flush()

            # 2. 回報 upsert：先撈同工地同日期的既有列，在 Python 以完全相同的鍵比對
            if rows:
                sites = sorted({r["site_code"] for r in rows})
                dates = sorted({r["report_date"] for r in rows})
                site_cond = WorklogReport.site_code.in_(sites)
                if "" in sites:
                    site_cond = or_(site_cond, WorklogReport.site_code.is_(None))
                existing = {}
                for part in _chunks(dates):
                    for rep in db.query(WorklogReport).filter(
                            site_cond, WorklogReport.report_date.in_(part)):
                        existing.setdefault(_norm_key(rep), rep)

                next_id = None
                objs = []
                for r in rows:
                    key = (r["site_code"], r["report_date"], r["building"], r["vendor"])
                    rep = existing.get(key)
                    if rep is None:
                        if next_id is None:
                            low = db.query(func.min(WorklogReport.cloud_id)).scalar()
                            next_id = min(0, low or 0) - 1
                        rep = WorklogReport(cloud_id=next_id, site_code=r["site_code"],
                                            report_date=r["report_date"], building=r["building"],
                                            vendor=r["vendor"])
                        next_id -= 1
                        db.add(rep)
                        existing[key] = rep
                    for f in ("headcount", "trade_summary", "supervisor", "tasks", "reporter",
                              "reported_at", "message_id", "raw"):
                        setattr(rep, f, r[f])
                    rep.updated_at = now
                    rep.synced_at = datetime.now()
                    objs.append((rep, r))
                db.flush()

                # 3. 工種明細整組替換（同一交易內，失敗就整批回滾）
                for part in _chunks([rep.id for rep, _ in objs]):
                    db.query(WorklogTrade).filter(WorklogTrade.report_id.in_(part)) \
                        .delete(synchronize_session=False)
                for rep, r in objs:
                    merged = {}
                    for name, hc in r["trades"]:
                        merged[name] = merged.get(name, 0) + hc
                    db.add_all(WorklogTrade(report_id=rep.id, trade=name, headcount=hc)
                               for name, hc in merged.items())

            # 4. 這次解析成功的訊息（含被蓋過的舊訊息）從解析失敗清單移除，再寫入新的失敗清單
            for part in _chunks(owned_ids):
                db.query(WorklogReject).filter(WorklogReject.message_id.in_(part)) \
                    .delete(synchronize_session=False)
            if reject_rows:
                have = {}
                for part in _chunks([x["message_id"] for x in reject_rows]):
                    for obj in db.query(WorklogReject).filter(WorklogReject.message_id.in_(part)):
                        have[obj.message_id] = obj
                for x in reject_rows:
                    obj = have.get(x["message_id"])
                    if obj is None:
                        obj = WorklogReject(message_id=x["message_id"])
                        db.add(obj)
                    obj.site_code = x["site_code"]
                    obj.reported_at = x["reported_at"]
                    obj.reporter = x["reporter"]
                    obj.raw = x["raw"]
            db.commit()

            # 5. 填報預設清單跟著出工資料更新：只在最後一批（附完整 owned）做，
            #    一個工地重算一次。失敗不影響已寫入的出工資料
            if recompute:
                _refresh_form_options(db, {r["site_code"] for r in rows} | {o[0] for o in owned})
            return {"ok": True, "reports": len(rows), "rejects": len(reject_rows)}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def _refresh_form_options(db: Session, sites):
    try:
        from .form_options import refresh_form_options
    except (ImportError, AttributeError) as e:
        print(f"[form-options] 尚未提供 refresh_form_options，略過重算：{e}")
        return
    for code in sorted(s for s in sites if s):
        try:
            refresh_form_options(db, code)
            db.commit()
        except Exception as e:                    # noqa: BLE001
            db.rollback()
            print(f"[form-options] {code} 重算失敗：{e}")


@router.post("/api/v1/ingest/worklog", dependencies=[Depends(need_forms_onprem)])
async def ingest_worklog(request: Request):
    """出工資料庫：收集程式推送最近 14 天（首次為全部歷史）的解析結果。

    以 (工地, 日期, 棟別, 廠商) upsert；來源消失的列不刪（來源被截斷不能丟歷史）。
    訊息因解析規則改進而改判到不同鍵時，刪掉舊鍵那筆（owned 對照）。每步都是
    冪等的，整批在同一交易：失敗時收集程式以非 0 結束，隔晚重送即可補齊。
    """
    expected = os.environ.get("WALL_INGEST_TOKEN", "")
    token = re.sub(r"^Bearer\s+", "", request.headers.get("authorization", ""), flags=re.I)
    if not expected or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="出工資料推送權杖驗證失敗")
    import json
    try:
        body = json.loads((await request.body()).decode("utf-8"))
        parsed = _parse_ingest(body)
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail="出工資料格式錯誤：" + str(e))
    return await run_in_threadpool(_apply_ingest, *parsed)


# ---------------------------------------------------------------------------
# 出工資料庫頁
# ---------------------------------------------------------------------------
NO_SITE = "__none__"          # 對不到任何列的工地代碼（沒綁工地的非管理員）


def _site_param(request: Request, db=None, user=None) -> str:
    """要看哪個工地（工地代碼；空白＝全部看得到的）。依工地隔離（site_scope）：
    非管理員選了看不到的工地，當作選了一個沒有資料的工地。"""
    site = request.query_params.get("site") or ""
    if site and not SITE_CODE_RE.match(site):
        raise HTTPException(status_code=400, detail="工地代碼格式錯誤")
    if site and user is not None:
        codes = site_scope.site_codes(db, user)
        if codes is not None and site not in codes:
            return NO_SITE
    return site


def _code_cond(column, site: str, db, user) -> tuple:
    """出工資料的工地條件：選了工地就是那一個；沒選＝管理員全部、其他人看得到的工地。"""
    if site:
        return (column == site,)
    codes = site_scope.site_codes(db, user)
    if codes is None:
        return ()
    return (column.in_(sorted(codes)),) if codes else (column == NO_SITE,)


def _d(v):
    return v.isoformat() if v else None


@router.get("/api/worklog/summary")
def worklog_summary(request: Request, db: Session = Depends(get_db)):
    user = _need(request, _VIEW_ROLES, "無權檢視出工資料")
    site = _site_param(request, db, user)
    q = db.query(func.count(WorklogReport.id), func.sum(WorklogReport.headcount),
                 func.min(WorklogReport.report_date), func.max(WorklogReport.report_date),
                 func.max(WorklogReport.updated_at))
    rq = db.query(func.count()).select_from(WorklogReject)
    q = q.filter(*_code_cond(WorklogReport.site_code, site, db, user))
    rq = rq.filter(*_code_cond(WorklogReject.site_code, site, db, user))
    n, mandays, first, last, upd = q.one()
    # updated_at 存 UTC（同步的列是雲端時間），顯示轉台北
    upd_s = (upd + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M") if upd else None
    # 各工地一列，供頁面的工地選單與概況表
    sites = [
        {"code": code, "name": name or code, "reports": cnt, "mandays": int(md or 0),
         "first_date": _d(f), "last_date": _d(l)}
        for code, name, cnt, md, f, l in (
            db.query(WorklogReport.site_code, Site.name, func.count(WorklogReport.id),
                     func.sum(WorklogReport.headcount), func.min(WorklogReport.report_date),
                     func.max(WorklogReport.report_date))
            .outerjoin(Site, Site.code == WorklogReport.site_code)
            .filter(*_code_cond(WorklogReport.site_code, "", db, user))
            .group_by(WorklogReport.site_code, Site.name)
            .order_by(WorklogReport.site_code).all())
    ]
    return Response(
        content=_json({"reports": n, "mandays": int(mandays or 0), "first_date": _d(first),
                       "last_date": _d(last), "updated_at": upd_s, "rejects": rq.scalar(),
                       "sites": sites}),
        media_type="application/json", headers={"Cache-Control": "no-store"})


def _json(obj) -> bytes:
    import json
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


@router.get("/api/worklog/trades")
def worklog_trades(request: Request, db: Session = Depends(get_db)):
    user = _need(request, _VIEW_ROLES, "無權檢視出工資料")
    site = _site_param(request, db, user)
    mandays = func.sum(WorklogTrade.headcount)
    q = (db.query(WorklogTrade.trade, WorklogTradeAlias.trade_group, func.count(),
                  mandays, func.min(WorklogReport.report_date), func.max(WorklogReport.report_date))
         .join(WorklogReport, WorklogReport.id == WorklogTrade.report_id)
         .outerjoin(WorklogTradeAlias, WorklogTradeAlias.trade == WorklogTrade.trade))
    q = q.filter(*_code_cond(WorklogReport.site_code, site, db, user))
    rows = q.group_by(WorklogTrade.trade, WorklogTradeAlias.trade_group) \
        .order_by(mandays.desc()).all()
    return Response(
        content=_json([{"trade": t, "trade_group": g, "reports": n, "mandays": int(m or 0),
                        "first_date": _d(f), "last_date": _d(l)} for t, g, n, m, f, l in rows]),
        media_type="application/json", headers={"Cache-Control": "no-store"})


@router.post("/api/worklog/trade-aliases", dependencies=[Depends(need_forms_onprem)])
async def worklog_trade_aliases(request: Request):
    """工種歸類：{aliases: [{trade, trade_group}]}；trade_group 空白＝移除歸類。"""
    _need(request, ("admin", "manager"), "僅管理員或主管可維護工種歸類")
    try:
        b = await request.json()
        items = b.get("aliases") if isinstance(b, dict) else None
        items = items if isinstance(items, list) else []
        if len(items) > 500:
            raise ValueError
    except Exception:                             # noqa: BLE001
        raise HTTPException(status_code=400, detail="格式錯誤")
    clean = {}
    for x in items:
        if not isinstance(x, dict):
            continue
        trade = _cut(_trim(x.get("trade") or ""), 32)
        if trade:
            clean[trade] = _cut(_trim(x.get("trade_group") or ""), 32)
    return await run_in_threadpool(_save_aliases, clean)


def _save_aliases(clean: dict) -> dict:
    db = SessionLocal()
    try:
        set_ = {t: g for t, g in clean.items() if g}
        del_ = [t for t, g in clean.items() if not g]
        if set_:
            have = {}
            for part in _chunks(set_):
                for a in db.query(WorklogTradeAlias).filter(WorklogTradeAlias.trade.in_(part)):
                    have[a.trade] = a
            for t, g in set_.items():
                if t in have:
                    have[t].trade_group = g
                else:
                    db.add(WorklogTradeAlias(trade=t, trade_group=g))
        for part in _chunks(del_):
            db.query(WorklogTradeAlias).filter(WorklogTradeAlias.trade.in_(part)) \
                .delete(synchronize_session=False)
        db.commit()
        return {"ok": True, "saved": len(set_), "removed": len(del_)}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ---------------------------------------------------------------------------
# CSV 匯出
# ---------------------------------------------------------------------------
def _csv_cell(v) -> str:
    """含逗號／引號／換行時加引號；開頭是 = + - @、Tab、CR 時前綴單引號（CSV injection：
    Excel 會把這些開頭當公式，Tab／CR 開頭的也會被部分版本當成公式再解析）。"""
    if v is None:
        return ""
    t = str(v)
    if t[:1] in ("=", "+", "-", "@", "\t", "\r"):
        t = "'" + t
    return '"' + t.replace('"', '""') + '"' if re.search(r'[",\r\n]', t) else t


def _csv_response(filename: str, ascii_name: str, header, rows) -> Response:
    """帶 BOM 的 UTF-8 CSV（沒有 BOM 的話 Excel 會把中文開成亂碼）。
    HTTP 標頭只能放 Latin-1：filename 給 ASCII 備援、filename* 給 RFC 5987 的中文名。"""
    body = "﻿" + "\r\n".join(",".join(_csv_cell(c) for c in r) for r in [header, *rows])
    return Response(content=body.encode("utf-8"), headers={
        "Content-Type": "text/csv; charset=utf-8",
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; "
                               f"filename*=UTF-8''{quote(filename, safe='')}",
        "Cache-Control": "no-store",
    })


_warned_helpers = False


def _vendor_helpers():
    """廠商欄拆成「廠商＋工項」（app/form_options.py 的 report_vendor／clean_vendor）。
    該模組還沒有時退回原文，匯出照常可用。"""
    global _warned_helpers
    try:
        from .form_options import clean_vendor, report_vendor
    except (ImportError, AttributeError) as e:
        if not _warned_helpers:
            print(f"[worklog] form_options 尚未提供 report_vendor／clean_vendor，廠商欄改匯出原文：{e}")
            _warned_helpers = True

        def report_vendor(v, trade):
            return {"vendor": v, "work": None, "trade": trade}

        def clean_vendor(v):
            return {"vendor": v, "work": None}
    return report_vendor, clean_vendor


def _field(res, name, idx):
    if isinstance(res, dict):
        return res.get(name)
    if isinstance(res, (tuple, list)):
        return res[idx] if len(res) > idx else None
    return getattr(res, name, None)


def _fmt_min(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


@router.get("/api/worklog/export")
def worklog_export(request: Request, db: Session = Depends(get_db)):
    """資料含廠商、作業主管與回報人姓名，限管理員、主管、職安人員。"""
    user = _need(request, _VIEW_ROLES, "無權匯出出工資料")
    qp = request.query_params
    kind = qp.get("kind") or "reports"
    frm = qp.get("from") or "2000-01-01"
    to = qp.get("to") or "2999-12-31"
    if not _is_iso_date(frm) or not _is_iso_date(to):
        raise HTTPException(status_code=400, detail="日期格式應為 YYYY-MM-DD")
    site = _site_param(request, db, user)        # 空白＝全部工地（只有管理員）
    tag = (f"{site + '_' if site else ''}{'all' if frm == '2000-01-01' else frm}_"
           f"{'now' if to == '2999-12-31' else to}")
    d_from, d_to = date.fromisoformat(frm), date.fromisoformat(to)
    report_vendor, clean_vendor = _vendor_helpers()

    if kind == "reports":
        with_raw = qp.get("raw") == "1"
        q = (db.query(WorklogReport, Site.name)
             .outerjoin(Site, Site.code == WorklogReport.site_code)
             .filter(WorklogReport.report_date.between(d_from, d_to)))
        q = q.filter(*_code_cond(WorklogReport.site_code, site, db, user))
        q = q.order_by(WorklogReport.site_code, WorklogReport.report_date,
                       WorklogReport.building, WorklogReport.vendor)
        # 「工種」是寫入時依 app/trade_class.py 判斷存下的（看板同一套規則）；「工種摘要」是回報原寫法
        header = ["工地代碼", "工地", "日期", "棟別", "廠商", "工種", "工項", "總人數", "工種摘要", "作業主管",
                  "施作項目", "回報人", "回報時間", "LINE訊息ID", "廠商原文", "工種判斷依據",
                  *(["原文"] if with_raw else [])]
        out = []
        for r, name in q.all():
            c = report_vendor(r.vendor, r.trade_summary)
            v = _field(c, "vendor", 0)
            out.append([r.site_code, name or r.site_code, _d(r.report_date), r.building,
                        r.vendor_name or (v if v is not None else r.vendor), r.trade_class,
                        _field(c, "work", 1), r.headcount,
                        _field(c, "trade", 2), r.supervisor, r.tasks, r.reporter,
                        _fmt_min(r.reported_at), r.message_id, r.vendor,
                        BY_LABEL.get(r.trade_class_by or "", ""),
                        *([r.raw] if with_raw else [])])
        return _csv_response(f"出工回報_{tag}.csv", f"worklog_reports_{tag}.csv", header, out)

    if kind == "trades":
        q = (db.query(WorklogReport.site_code, Site.name, WorklogReport.report_date,
                      WorklogReport.building, WorklogReport.vendor, WorklogTrade.trade,
                      WorklogTradeAlias.trade_group, WorklogTrade.headcount)
             .select_from(WorklogTrade)
             .join(WorklogReport, WorklogReport.id == WorklogTrade.report_id)
             .outerjoin(Site, Site.code == WorklogReport.site_code)
             .outerjoin(WorklogTradeAlias, WorklogTradeAlias.trade == WorklogTrade.trade)
             .filter(WorklogReport.report_date.between(d_from, d_to)))
        q = q.filter(*_code_cond(WorklogReport.site_code, site, db, user))
        q = q.order_by(WorklogReport.site_code, WorklogReport.report_date, WorklogReport.building,
                       WorklogReport.vendor, WorklogTrade.trade)
        out = []
        for code, name, d, b, vendor, trade, group, hc in q.all():
            c = clean_vendor(vendor)
            v = _field(c, "vendor", 0)
            out.append([code, name or code, _d(d), b, v if v is not None else vendor,
                        _field(c, "work", 1), trade, group or trade, hc, vendor])
        return _csv_response(f"工種明細_{tag}.csv", f"worklog_trades_{tag}.csv",
                             ["工地代碼", "工地", "日期", "棟別", "廠商", "工項", "工種（原寫法）",
                              "工種歸類", "人數", "廠商原文"], out)

    if kind == "rejects":
        q = (db.query(WorklogReject, Site.name)
             .outerjoin(Site, Site.code == WorklogReject.site_code))
        q = q.filter(*_code_cond(WorklogReject.site_code, site, db, user))
        q = q.order_by(WorklogReject.site_code, WorklogReject.reported_at)
        out = [[x.site_code, name or x.site_code, x.message_id, _fmt_min(x.reported_at),
                x.reporter, x.raw] for x, name in q.all()]
        return _csv_response("出工回報_解析失敗.csv", "worklog_rejects.csv",
                             ["工地代碼", "工地", "LINE訊息ID", "回報時間", "回報人", "原文"], out)

    raise HTTPException(status_code=400, detail="kind 應為 reports、trades 或 rejects")
