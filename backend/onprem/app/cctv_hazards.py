"""監視器危害主畫面的資料組裝（/api/cctv-hazards）。

主畫面回答兩個問題，並排對照：
  - 依今天的出工工項，**應該**注意哪些危害（沿用工地看板的 hazards_section）
  - 監視器畫面上**實際看到**哪些危害（cctv_hazard_findings）
兩邊不一致本身就是資訊：畫面看到、出工回報卻推不出來的（例如車斗載人），
多半是計畫外的現場狀況。

判讀由 Claude 桌面版排程寫入（見 docs/監視器危害辨識.md），這裡只讀不寫。
同一張圖若有多個判讀規則版本，取最新判讀的那一筆。
"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from .cctv import snap_cameras, snap_site_code
from .db import CctvHazardFinding, CctvHazardReview, CctvSnapshot

SEVERITY = {1: "低", 2: "中", 3: "高"}


def _latest_reviews(db: Session, snap_ids: List[int]) -> Dict[int, CctvHazardReview]:
    """每張圖最新的一筆判讀。"""
    out: Dict[int, CctvHazardReview] = {}
    if not snap_ids:
        return out
    rows = (db.query(CctvHazardReview)
            .filter(CctvHazardReview.snapshot_id.in_(snap_ids))
            .order_by(CctvHazardReview.reviewed_at).all())
    for r in rows:                                      # 依時間排序，後者覆蓋前者
        out[r.snapshot_id] = r
    return out


def _finding_dict(f: CctvHazardFinding) -> dict:
    return {"category": f.category, "severity": f.severity,
            "severity_label": SEVERITY.get(f.severity, "?"),
            "description": f.description, "location": f.location,
            "suggestion": f.suggestion, "basis": f.basis,
            # 畫面框（比例）：[左, 上, 寬, 高]；沒有框的危害為 None
            "box": ([float(f.box_x), float(f.box_y), float(f.box_w), float(f.box_h)]
                    if f.box_x is not None and f.box_w is not None else None)}


def overview(db: Session, day: date, expected: list) -> dict:
    site = snap_site_code()
    lo = datetime.combine(day, dtime.min)
    hi = lo + timedelta(days=1)
    snaps = (db.query(CctvSnapshot)
             .filter(CctvSnapshot.site_code == site,
                     CctvSnapshot.taken_at >= lo, CctvSnapshot.taken_at < hi)
             .order_by(CctvSnapshot.taken_at).all())
    reviews = _latest_reviews(db, [s.id for s in snaps])
    rv_ids = [r.id for r in reviews.values()]
    findings: Dict[int, List[CctvHazardFinding]] = {}
    if rv_ids:
        for f in (db.query(CctvHazardFinding)
                  .filter(CctvHazardFinding.review_id.in_(rv_ids))
                  .order_by(CctvHazardFinding.severity.desc(), CctvHazardFinding.id)):
            findings.setdefault(f.review_id, []).append(f)

    def snap_dict(s: CctvSnapshot) -> dict:
        rv = reviews.get(s.id)
        fs = findings.get(rv.id, []) if rv else []
        return {
            "id": s.id, "camera": s.camera,
            "taken_at": s.taken_at.isoformat(timespec="seconds"),
            "reviewed": rv is not None,
            "usable": rv.usable if rv else None,
            "risk_level": rv.risk_level if rv else None,
            "scene": rv.scene if rv else None,
            "work_items": rv.work_items if rv else None,
            "people_count": rv.people_count if rv else None,
            "findings": [_finding_dict(f) for f in fs],
        }

    # 畫面卡片：依設定順序；設定拿掉的畫面若今天有圖也照樣列在後面
    configured = snap_cameras()
    labels = {c["camera"]: c["label"] for c in configured}
    order = [c["camera"] for c in configured]
    for s in snaps:
        if s.camera not in labels:
            labels[s.camera] = s.camera_label
            order.append(s.camera)
    cameras = []
    for cam in order:
        mine = [s for s in snaps if s.camera == cam]
        # 最新一張「已判讀」的優先：剛拍、還沒判讀的那張只有圖沒有結論，
        # 放在卡片上反而把上一輪的危害蓋掉
        done = [s for s in mine if s.id in reviews]
        main = done[-1] if done else (mine[-1] if mine else None)
        cameras.append({
            "camera": cam, "label": labels.get(cam) or (main.camera_label if main else None),
            "latest": snap_dict(main) if main else None,
            "newer_unreviewed": bool(mine and done and mine[-1].id != done[-1].id),
            "history": [{"id": s.id, "taken_at": s.taken_at.strftime("%H:%M"),
                         "risk_level": reviews[s.id].risk_level if s.id in reviews else None,
                         "reviewed": s.id in reviews} for s in mine],
        })

    # 今日實際看到：依類別彙總
    observed: Dict[str, dict] = {}
    high = []
    for s in snaps:
        rv = reviews.get(s.id)
        for f in (findings.get(rv.id, []) if rv else []):
            o = observed.setdefault(f.category, {"category": f.category, "count": 0,
                                                 "max_severity": 0, "cameras": []})
            o["count"] += 1
            o["max_severity"] = max(o["max_severity"], f.severity)
            if s.camera not in o["cameras"]:
                o["cameras"].append(s.camera)
            if f.severity >= 3:
                high.append(dict(_finding_dict(f), camera=s.camera,
                                 label=labels.get(s.camera), snapshot_id=s.id,
                                 taken_at=s.taken_at.strftime("%H:%M")))
    for o in observed.values():
        o["severity_label"] = SEVERITY.get(o["max_severity"], "?")
    expected_labels = {e["label"] for e in expected}
    for o in observed.values():
        o["expected"] = o["category"] in expected_labels

    last = snaps[-1].taken_at if snaps else None
    last_review = max((r.reviewed_at for r in reviews.values() if r.reviewed_at), default=None)
    return {
        "date": day.isoformat(),
        "site_code": site,
        "snapshot_count": len(snaps),
        "reviewed_count": len(reviews),
        "pending_count": len(snaps) - len(reviews),
        "last_snapshot_at": last.isoformat(timespec="seconds") if last else None,
        "last_review_at": last_review.isoformat(timespec="seconds") if last_review else None,
        "expected": [{"label": e["label"], "sources": e["sources"],
                      "observed": e["label"] in observed} for e in expected],
        "observed": sorted(observed.values(), key=lambda o: (-o["max_severity"], -o["count"])),
        "high": high[::-1],                             # 新的在前
        "cameras": cameras,
    }


def snapshot_detail(db: Session, snapshot_id: int) -> Optional[dict]:
    s = db.get(CctvSnapshot, snapshot_id)
    if s is None:
        return None
    rv = _latest_reviews(db, [s.id]).get(s.id)
    fs = (db.query(CctvHazardFinding).filter_by(review_id=rv.id)
          .order_by(CctvHazardFinding.severity.desc(), CctvHazardFinding.id).all()) if rv else []
    labels = {c["camera"]: c["label"] for c in snap_cameras()}
    return {
        "id": s.id, "camera": s.camera, "label": labels.get(s.camera) or s.camera_label,
        "taken_at": s.taken_at.isoformat(timespec="seconds"),
        "reviewed": rv is not None,
        "usable": rv.usable if rv else None,
        "risk_level": rv.risk_level if rv else None,
        "scene": rv.scene if rv else None,
        "work_items": rv.work_items if rv else None,
        "people_count": rv.people_count if rv else None,
        "reviewer": rv.reviewer if rv else None,
        "prompt_version": rv.prompt_version if rv else None,
        "findings": [_finding_dict(f) for f in fs],
    }
