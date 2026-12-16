# -*- coding: utf-8 -*-
"""監視器危害資料庫：把累積的判讀整理成「哪個畫面、哪一處、哪類危害、出現幾次、還在不在、查核了沒」。

不另存一份。判讀寫進來時就已經留在 cctv_snapshots／cctv_hazard_reviews／cctv_hazard_findings／
cctv_hazard_checks（截圖檔至少留三年），那四張表就是資料庫；這裡只負責整理（唯讀），
所以不必回填、也不會跟來源對不起來。

整理規則（改這裡要同步改 docs/監視器危害辨識.md「危害資料庫」）：
  - 每張截圖只算**最新一筆判讀**：判讀規則改版重判後，舊版判讀留著對照，但不重複計數。
  - **同一處**＝同畫面、同類別、框重疊（IoU ≥ cctv_hazards.MATCH_IOU，或兩邊都沒有框）。
    固定的東西每輪截圖都會被再判一次：一處一筆，記首次／最近看到的時間、看到幾次、幾天。
    比對對象是那一處「最近一次」的框（東西會被挪動，跟著它走）。
    **分處一律用全部歷史來分**，期間篩選只決定「列出期間內看到過的處、算期間內的次數」——
    處編號（該處第一筆的項目編號）才不會因為換了期間就變。
  - **查核以「處」計**：同一處每輪都會多一筆，逐筆算「未查核」數字永遠降不下來。一處只要有任何
    一次被現場查核過，這一處就是查核過了，結果取最近一次查核；另外記「查核後又被看到幾次」。
  - **還在不在**：該畫面最近 ACTIVE_ROUNDS 張看得清楚的已判讀截圖裡還有這一處＝持續中，否則＝已不見。
    取兩張不取一張：單輪被遮住或判讀沒列，不該馬上變成已不見。這是「畫面上沒再看到」，不代表現場已改善。
    持續中再分兩種：幾乎天天看到的才寫「持續 N 天」；隔幾天才又看到的是「反覆出現」（多半是行為，不是放著沒動的東西）。

查詢全部用 JOIN、只取用得到的欄位：資料累積幾年後，IN (一長串編號) 會超過 SQL Server 單句
2100 個參數；整列物件也比欄位列慢得多（每次開頁都整理全部歷史）。
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, time as dtime, timedelta
from types import SimpleNamespace
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from .cctv import snap_site_code
from .cctv_hazards import MATCH_IOU, SEVERITY, _box, _finding_dict, _iou, _labels, check_dict
from .db import CctvHazardCheck, CctvHazardFinding, CctvHazardReview, CctvSnapshot, Finding

STATUSES = ("unchecked", "confirmed", "dismissed")
STATUS_LABEL = {"unchecked": "未查核", "confirmed": "屬實", "dismissed": "排除"}
ACTIVE_FILTERS = ("active", "gone")
SORTS = ("recent", "times", "severity", "span")
ACTIVE_ROUNDS = 2           # 該畫面最近幾張看得清楚的截圖裡有，才算「持續中」
MAX_SIGHTINGS = 40          # 一處帶回最近幾次（卡片的時間軸）；完整明細用 CSV
FINDING_STATUS = {"open": "改善中", "fixed": "待複驗", "verified": "已複驗", "closed": "已結案"}  # 同 v_findings


def _collect(db: Session, site: Optional[str] = None):
    """全部歷史：截圖、每張的最新判讀、最新判讀裡的危害（含查核與開出的缺失狀態）。
    site＝哪個工地的監視器（每個工務所各自一份資料庫）；不給＝第一個工務所的。"""
    site = site or snap_site_code()
    snaps = (db.query(CctvSnapshot.id, CctvSnapshot.camera, CctvSnapshot.camera_label,
                      CctvSnapshot.taken_at)
             .filter(CctvSnapshot.site_code == site).all())
    snap_by = {s.id: s for s in snaps}
    latest: Dict[int, object] = {}                      # 截圖 → 最新判讀
    for rv in (db.query(CctvHazardReview.id, CctvHazardReview.snapshot_id, CctvHazardReview.usable,
                        CctvHazardReview.work_items, CctvHazardReview.prompt_version)
               .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
               .filter(CctvSnapshot.site_code == site)
               .order_by(CctvHazardReview.reviewed_at, CctvHazardReview.id)):
        latest[rv.snapshot_id] = rv                     # 依時間排序，後者覆蓋前者
    by_review = {rv.id: rv for rv in latest.values()}
    F, C = CctvHazardFinding, CctvHazardCheck
    sightings = []
    for r in (db.query(F.id, F.review_id, F.category, F.severity, F.description, F.location,
                       F.suggestion, F.basis, F.box_x, F.box_y, F.box_w, F.box_h,
                       C.status.label("c_status"), C.finding_id.label("c_finding_id"),
                       C.note.label("c_note"), C.checker_name.label("c_checker"),
                       C.checked_at.label("c_at"), Finding.status.label("f_status"))
              .join(CctvHazardReview, CctvHazardReview.id == F.review_id)
              .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
              .outerjoin(C, C.cctv_finding_id == F.id)
              .outerjoin(Finding, Finding.id == C.finding_id)
              .filter(CctvSnapshot.site_code == site)):
        rv = by_review.get(r.review_id)
        if rv is None:
            continue                                    # 舊版判讀的項目：已被重判取代
        check = SimpleNamespace(status=r.c_status, finding_id=r.c_finding_id, note=r.c_note,
                                checker_name=r.c_checker, checked_at=r.c_at) if r.c_status else None
        sightings.append({"f": r, "s": snap_by[rv.snapshot_id], "rv": rv, "check": check,
                          "finding_status": r.f_status})
    sightings.sort(key=lambda x: (x["s"].taken_at, x["f"].id))
    # 各畫面「看得清楚、已判讀」的截圖時間（判斷還在不在用）
    usable: Dict[str, List[datetime]] = {}
    for sid, rv in latest.items():
        if rv.usable:
            usable.setdefault(snap_by[sid].camera, []).append(snap_by[sid].taken_at)
    for times in usable.values():
        times.sort()
    return snaps, latest, sightings, usable


def state_label(p: dict) -> str:
    """這一處現在的狀態（CSV 與畫面用同一組字）。"""
    return ("反覆出現" if p["recurring"] else "持續中") if p["active"] else "已不見"


def _status(x) -> str:
    return x["check"].status if x["check"] is not None else "unchecked"


def _places(sightings: List[dict], usable: Dict[str, List[datetime]]) -> List[dict]:
    """依「同一處」分組並算出每一處的累計。sightings 已依時間排序。"""
    places: List[dict] = []
    index: Dict[tuple, List[dict]] = {}
    for x in sightings:
        f, s = x["f"], x["s"]
        box = _box(f)
        best, best_iou = None, -1.0
        for p in index.get((s.camera, f.category), ()):
            ref = p["ref_box"]
            if box is None or ref is None:
                if box is None and ref is None:
                    best = p
                    break
                continue
            v = _iou(box, ref)
            if v >= MATCH_IOU and v > best_iou:
                best, best_iou = p, v
        if best is None:
            best = {"key": f.id, "camera": s.camera, "category": f.category, "items": [],
                    "ref_box": box}
            places.append(best)
            index.setdefault((s.camera, f.category), []).append(best)
        best["items"].append(x)
        best["ref_box"] = box                           # 跟著最近一次的位置走
    for p in places:
        items = p["items"]
        first, last = items[0]["s"].taken_at, items[-1]["s"].taken_at
        checked = [x for x in items if x["check"] is not None]
        # 這一處的查核結果＝最近一次查核
        lc = max(checked, key=lambda x: (x["check"].checked_at or datetime.min, x["f"].id)) if checked else None
        at = lc["check"].checked_at if lc else None
        times = usable.get(p["camera"], [])
        missed = len(times) - bisect_right(times, last)  # 最近一次看到之後，又拍了幾張看得清楚的
        p.update(
            first=first, last=last, times=len(items),
            days=len({x["s"].taken_at.date() for x in items}),
            span_days=(last.date() - first.date()).days + 1,
            max_severity=max(x["f"].severity for x in items),
            status=lc["check"].status if lc else "unchecked", last_check=lc,
            seen_after=sum(1 for x in items if at and x["s"].taken_at > at),
            missed=missed, active=missed < ACTIVE_ROUNDS)
        # 還看得到、但不是幾乎天天看到的＝反覆出現（例如同一個位置隔幾天又有人站在堆高機前），
        # 不能寫成「持續 N 天」。每 7 天容許一天沒看到（週日不拍、整天被遮住）
        off = -(-p["span_days"] // 7)
        p["recurring"] = p["active"] and p["days"] < p["span_days"] - off
    return places


def _match(p: dict, camera, category, min_severity, status, active, q) -> bool:
    if camera and p["camera"] != camera:
        return False
    if category and p["category"] != category:
        return False
    if p["max_severity"] < min_severity:
        return False
    if status and p["status"] != status:
        return False
    if active and p["active"] != (active == "active"):
        return False
    if q:
        needle = q.lower()
        if not any(needle in " ".join(filter(None, (x["f"].description, x["f"].location,
                                                    x["f"].suggestion, x["rv"].work_items))).lower()
                   for x in p["items"]):
            return False
    return True


def _summary(snaps, latest, places, lo, hi, labels) -> dict:
    """期間總覽：期間內的截圖，與期間內看到過的各處（查核與還在不在是那一處現在的狀態）。"""
    in_range = lambda t: (lo is None or t >= lo) and (hi is None or t < hi)   # noqa: E731
    mine = [s for s in snaps if in_range(s.taken_at)]
    reviewed = [latest[s.id] for s in mine if s.id in latest]
    by_cat: Dict[str, dict] = {}
    by_cam: Dict[str, dict] = {}
    counts = {k: 0 for k in STATUSES}
    active = new = sightings = longest = major = 0
    for p in places:
        n = len(p["range"])
        sightings += n
        counts[p["status"]] += 1
        major += p["status"] == "unchecked" and p["max_severity"] >= 2
        active += p["active"]
        new += lo is not None and p["first"] >= lo       # 期間內才第一次出現（有設起日才有意義）
        if p["active"] and not p["recurring"]:
            longest = max(longest, p["span_days"])
        c = by_cat.setdefault(p["category"], {"category": p["category"], "places": 0, "sightings": 0,
                                              "max_severity": 0, "active": 0,
                                              "confirmed": 0, "dismissed": 0, "unchecked": 0})
        c["places"] += 1
        c["sightings"] += n
        c["max_severity"] = max(c["max_severity"], p["max_severity"])
        c["active"] += p["active"]
        c[p["status"]] += 1
        m = by_cam.setdefault(p["camera"], {"camera": p["camera"], "label": labels.get(p["camera"]),
                                            "places": 0, "sightings": 0})
        m["places"] += 1
        m["sightings"] += n
    for c in by_cat.values():
        c["severity_label"] = SEVERITY.get(c["max_severity"], "?")
    times = [s.taken_at for s in mine]
    return {
        "days": len({t.date() for t in times}),
        "first_at": min(times).isoformat(timespec="minutes") if times else None,
        "last_at": max(times).isoformat(timespec="minutes") if times else None,
        "snapshots": len(mine), "reviewed": len(reviewed),
        "unusable": sum(1 for rv in reviewed if not rv.usable),
        "sightings": sightings, "places": len(places),
        "new_places": new if lo is not None else None,
        "active": active, "gone": len(places) - active, "longest_active_days": longest,
        # 查核以「處」計
        "confirmed": counts["confirmed"], "dismissed": counts["dismissed"],
        "unchecked": counts["unchecked"], "unchecked_major": major,
        "by_category": sorted(by_cat.values(), key=lambda c: (-c["places"], -c["sightings"], c["category"])),
        "by_camera": sorted(by_cam.values(), key=lambda m: m["camera"]),
    }


def _sorted(rows: List[dict], sort: str) -> List[dict]:
    last = lambda p: -p["range"][-1]["s"].taken_at.timestamp()     # noqa: E731
    if sort == "times":
        return sorted(rows, key=lambda p: (-len(p["range"]), last(p)))
    if sort == "severity":
        return sorted(rows, key=lambda p: (-p["max_severity"], last(p)))
    if sort == "span":                                  # 還在的、放最久的在前
        return sorted(rows, key=lambda p: (not p["active"], -p["span_days"], last(p)))
    return sorted(rows, key=last)


def _prepare(db: Session, date_from, date_to, camera, category, min_severity, status, active, q, sort,
             site=None):
    snaps, latest, sightings, usable = _collect(db, site)
    lo = datetime.combine(date_from, dtime.min) if date_from else None
    hi = datetime.combine(date_to + timedelta(days=1), dtime.min) if date_to else None
    seen = []
    for p in _places(sightings, usable):
        p["range"] = [x for x in p["items"]
                      if (lo is None or x["s"].taken_at >= lo) and (hi is None or x["s"].taken_at < hi)]
        if p["range"]:
            seen.append(p)                              # 期間內看到過的處
    rows = [p for p in seen if _match(p, camera, category, min_severity, status, active, q)]
    labels = _labels()
    for s in snaps:                                     # 設定拿掉的畫面，沿用截圖當時的位置說明
        if s.camera not in labels:
            labels[s.camera] = s.camera_label
    return snaps, latest, seen, _sorted(rows, sort if sort in SORTS else "recent"), lo, hi, labels


def _place_check(p: dict, full: bool) -> Optional[dict]:
    lc = p["last_check"]
    if lc is None:
        return None
    out = check_dict(lc["check"], full)
    out["finding_status"] = FINDING_STATUS.get(lc["finding_status"], lc["finding_status"])
    out["cctv_finding_id"] = lc["f"].id
    return out


def library(db: Session, *, date_from: Optional[date] = None, date_to: Optional[date] = None,
            camera: Optional[str] = None, category: Optional[str] = None, min_severity: int = 1,
            status: Optional[str] = None, active: Optional[str] = None, q: Optional[str] = None,
            sort: str = "recent", limit: int = 60, offset: int = 0, full: bool = True,
            site: Optional[str] = None) -> dict:
    """危害資料庫：期間總覽（只看期間，不受其他篩選影響）＋符合篩選的各處危害（分頁）。

    full=False（內網免登入）不帶查核人姓名與排除原因，與監視器頁同一條規則。
    """
    snaps, latest, seen, rows, lo, hi, labels = _prepare(
        db, date_from, date_to, camera, category, min_severity, status, active, q, sort, site)
    out = []
    for p in rows[offset:offset + limit]:
        x = p["range"][-1]                              # 代表＝期間內最近一次看到的那一筆
        f, s, rv = x["f"], x["s"], x["rv"]
        out.append({
            "key": p["key"], "camera": p["camera"], "label": labels.get(p["camera"]) or s.camera_label,
            "category": p["category"],
            "max_severity": p["max_severity"], "severity_label": SEVERITY.get(p["max_severity"], "?"),
            "first_seen": p["first"].isoformat(timespec="minutes"),
            "last_seen": p["last"].isoformat(timespec="minutes"),
            "times": p["times"], "days": p["days"], "span_days": p["span_days"],
            "range_times": len(p["range"]),
            "active": p["active"], "recurring": p["recurring"], "missed": p["missed"],
            "status": p["status"], "check": _place_check(p, full), "seen_after": p["seen_after"],
            "latest": dict(_finding_dict(f), snapshot_id=s.id, work_items=rv.work_items,
                           prompt_version=rv.prompt_version,
                           taken_at=s.taken_at.isoformat(timespec="minutes")),
            # 時間軸：最近 MAX_SIGHTINGS 次（舊到新）。每次的完整內容用截圖編號另外取
            "sightings": [{"id": y["f"].id, "snapshot_id": y["s"].id,
                           "taken_at": y["s"].taken_at.isoformat(timespec="minutes"),
                           "severity": y["f"].severity, "status": _status(y)}
                          for y in p["items"][-MAX_SIGHTINGS:]],
        })
    return {"site_code": site or snap_site_code(),
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
            "active_rounds": ACTIVE_ROUNDS,
            "summary": _summary(snaps, latest, seen, lo, hi, labels),
            "total": len(rows), "offset": offset, "limit": limit, "places": out}


CSV_HEADER = ["處編號", "畫面", "畫面位置", "危害類別", "嚴重度", "拍攝時間", "看到的狀況", "畫面中位置",
              "建議", "法規依據", "推定工項", "這一次的查核", "缺失單號", "缺失狀態", "查核人", "查核時間",
              "查核說明", "該處查核結果", "該處目前狀態", "該處首次看到", "該處最近看到", "該處累計次數",
              "截圖編號", "項目編號", "判讀規則版本"]


def csv_rows(db: Session, *, date_from: Optional[date] = None, date_to: Optional[date] = None,
             camera: Optional[str] = None, category: Optional[str] = None, min_severity: int = 1,
             status: Optional[str] = None, active: Optional[str] = None,
             q: Optional[str] = None, site: Optional[str] = None) -> List[list]:
    """匯出明細：期間內每看到一次一列，依處、時間排序。含查核人與說明，要登入才給。"""
    *_, rows, _lo, _hi, labels = _prepare(db, date_from, date_to, camera, category, min_severity,
                                          status, active, q, "recent", site)
    out = []
    for p in sorted(rows, key=lambda p: p["key"]):
        for x in p["range"]:
            f, s, rv, c = x["f"], x["s"], x["rv"], x["check"]
            out.append([
                f"P{p['key']:06d}", s.camera, labels.get(s.camera) or s.camera_label,
                f.category, SEVERITY.get(f.severity, "?"), s.taken_at.strftime("%Y-%m-%d %H:%M:%S"),
                f.description, f.location, f.suggestion, f.basis, rv.work_items,
                STATUS_LABEL[_status(x)] if c is not None else None,
                f"F{c.finding_id:06d}" if c is not None and c.finding_id else None,
                FINDING_STATUS.get(x["finding_status"], x["finding_status"]) if x["finding_status"] else None,
                c.checker_name if c is not None else None,
                c.checked_at.strftime("%Y-%m-%d %H:%M") if c is not None and c.checked_at else None,
                c.note if c is not None else None,
                STATUS_LABEL[p["status"]], state_label(p),
                p["first"].strftime("%Y-%m-%d %H:%M"), p["last"].strftime("%Y-%m-%d %H:%M"),
                p["times"], s.id, f.id, rv.prompt_version])
    return out
