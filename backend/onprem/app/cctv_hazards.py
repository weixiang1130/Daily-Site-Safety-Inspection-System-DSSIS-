"""監視器危害主畫面的資料組裝（/api/cctv-hazards）。

主畫面回答兩個問題，並排對照：
  - 依今天的出工工項，**應該**注意哪些危害（沿用工地看板的 hazards_section）
  - 監視器畫面上**實際看到**哪些危害（cctv_hazard_findings）
兩邊不一致本身就是資訊：畫面看到、出工回報卻推不出來的（例如車斗載人），
多半是計畫外的現場狀況。

判讀由桌面版排程寫入（見 docs/監視器危害辨識.md），這裡只讀不寫。
同一張圖若有多個判讀規則版本，取最新判讀的那一筆。

另外提供給戰情室（工地看板）的警示 alerts()、畫好框的截圖 annotate_jpeg()、
查核單的資料 report_context()。
"""

from __future__ import annotations

import io
import os
from datetime import date, datetime, time as dtime, timedelta
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from .cctv import snap_cameras, snap_site_code
from .db import (BASE_DIR, CctvHazardCheck, CctvHazardFinding, CctvHazardReview,
                 CctvSnapshot, Finding, Site)

UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")             # 與 main.py 相同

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
    return {"id": f.id, "category": f.category, "severity": f.severity,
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
    done = checks_of(db, [h["id"] for h in high])
    for h in high:
        h["check"] = check_dict(done.get(h["id"]))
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
    done = checks_of(db, [f.id for f in fs])
    return {
        "id": s.id, "camera": s.camera, "label": labels.get(s.camera) or s.camera_label,
        "taken_at": s.taken_at.isoformat(timespec="seconds"),
        "reviewed": rv is not None,
        "usable": rv.usable if rv else None,
        "risk_level": rv.risk_level if rv else None,
        "scene": rv.scene if rv else None,
        "work_items": rv.work_items if rv else None,
        "people_count": rv.people_count if rv else None,
        "prompt_version": rv.prompt_version if rv else None,
        "findings": [dict(_finding_dict(f), check=check_dict(done.get(f.id))) for f in fs],
    }


def _findings_of(db: Session, review_id: int) -> List[CctvHazardFinding]:
    """一筆判讀的危害，排序與主畫面清單相同——編號 1、2、3 才對得起來。"""
    return (db.query(CctvHazardFinding).filter_by(review_id=review_id)
            .order_by(CctvHazardFinding.severity.desc(), CctvHazardFinding.id).all())


def image_path(s: CctvSnapshot) -> Optional[str]:
    """截圖檔的實際路徑；檔案已不在（或路徑跑出 uploads）回 None。"""
    root = os.path.realpath(UPLOAD_DIR)
    full = os.path.realpath(os.path.join(UPLOAD_DIR, s.file_path))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    return full


# ---------------------------------------------------------------------------
# 戰情室警示
# ---------------------------------------------------------------------------
def alerts(db: Session, site_id: Optional[int] = None, min_severity: int = 2,
           day: Optional[date] = None) -> dict:
    """戰情室用：每個畫面「最新一張已判讀截圖」上、嚴重度達門檻的危害。

    只看每個畫面最新的一張，不累計整天：09:00 拍到的廢料堆，15:30 那張
    已經清掉了，牆上就不該還在警示。看板可切換工地，選到的不是截圖的工地
    就回空清單（截圖只設定了一個工地）。
    """
    site = snap_site_code()
    empty = {"site_code": site, "items": [], "snapshots": [], "cameras": []}
    if site_id is not None:
        st = db.get(Site, site_id)
        if st is None or (st.code or "").strip() != site:
            return empty
    day = day or date.today()
    lo = datetime.combine(day, dtime.min)
    snaps = (db.query(CctvSnapshot)
             .filter(CctvSnapshot.site_code == site,
                     CctvSnapshot.taken_at >= lo,
                     CctvSnapshot.taken_at < lo + timedelta(days=1))
             .order_by(CctvSnapshot.taken_at).all())
    reviews = _latest_reviews(db, [s.id for s in snaps])
    latest: Dict[str, CctvSnapshot] = {}
    for s in snaps:                                     # 依時間排序，後者覆蓋前者
        if s.id in reviews:
            latest[s.camera] = s
    labels = {c["camera"]: c["label"] for c in snap_cameras()}
    # 已經現場查核過的不再警示：屬實的已開缺失（由缺失清單追蹤到結案）、
    # 排除的就是誤判或已不存在
    open_keys = open_confirmed(db)
    items, shots, cams = [], [], []
    for cam, s in latest.items():
        rv = reviews[s.id]
        label = labels.get(cam) or s.camera_label
        # 各畫面最新一張判讀（不分嚴重度）：看板沒有待查核時輪播這些，
        # 讓牆上仍看得到「最近一次判讀是什麼狀況」
        fs = _findings_of(db, rv.id) if rv.usable else []
        cams.append({"snapshot_id": s.id, "camera": cam, "label": label,
                     "taken_at": s.taken_at.strftime("%H:%M"), "usable": rv.usable,
                     "risk_level": rv.risk_level, "scene": rv.scene,
                     "findings": [dict(_finding_dict(f), no=n) for n, f in enumerate(fs, start=1)]})
        if not rv.usable:
            continue
        done = checks_of(db, [f.id for f in fs])
        hit = []
        for n, f in enumerate(fs, start=1):
            if f.severity < min_severity or f.id in done or (cam, f.category) in open_keys:
                continue
            # 畫面描述、推定工項、人數一起帶：缺失清單在本頁放大查核時要看，
            # 不必再跳到監視器頁
            hit.append(dict(_finding_dict(f), no=n, camera=cam, label=label,
                            snapshot_id=s.id, taken_at=s.taken_at.strftime("%H:%M"),
                            scene=rv.scene, work_items=rv.work_items,
                            people_count=rv.people_count, total=len(fs)))
        if hit:
            items += hit
            shots.append({"snapshot_id": s.id, "camera": cam, "label": label,
                          "taken_at": s.taken_at.strftime("%H:%M"),
                          "risk_level": rv.risk_level,
                          "categories": sorted({h["category"] for h in hit}),
                          "count": len(hit)})
    items.sort(key=lambda x: (-x["severity"], x["taken_at"]))
    shots.sort(key=lambda x: (-(x["risk_level"] or 0), x["taken_at"]))
    cams.sort(key=lambda x: x["camera"])
    return {"site_code": site, "items": items, "snapshots": shots, "cameras": cams}


# ---------------------------------------------------------------------------
# 畫好框的截圖（戰情室輪播與查核單共用）
# ---------------------------------------------------------------------------
_BOX_RGB = {3: (229, 57, 53), 2: (255, 152, 0), 1: (67, 160, 71)}


def _num_font(px: int):
    from PIL import ImageFont
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


def annotate_jpeg(path: str, findings: List[CctvHazardFinding],
                  highlight_id: Optional[int] = None, min_severity: int = 1,
                  max_width: int = 1600) -> bytes:
    """在截圖上畫危害框與編號，回傳 JPEG。

    框畫在伺服器端而不是前端疊圖：牆面的畫面是 object-fit:contain、
    查核單是一張圖，前端疊的框對不準也進不了 PDF。
    編號沿用主畫面清單的順序（嚴重度高的在前），所以低於門檻的項目
    不畫框也要佔號。highlight_id 指定時其他框改細灰線，只強調那一項。
    """
    from PIL import Image, ImageDraw
    im = Image.open(path).convert("RGB")
    if im.width > max_width:
        im = im.resize((max_width, round(im.height * max_width / im.width)))
    W, H = im.size
    draw = ImageDraw.Draw(im)
    unit = max(2, round(W / 400))                       # 1600 寬約 4px 線
    font = _num_font(max(14, unit * 7))
    for n, f in enumerate(findings, start=1):
        if f.box_x is None or f.box_w is None or f.severity < min_severity:
            continue
        x1, y1 = float(f.box_x) * W, float(f.box_y) * H
        x2, y2 = x1 + float(f.box_w) * W, y1 + float(f.box_h) * H
        dim = highlight_id is not None and f.id != highlight_id
        rgb = (190, 190, 190) if dim else _BOX_RGB.get(f.severity, (255, 255, 255))
        draw.rectangle([x1, y1, x2, y2], outline=rgb, width=unit if dim else unit * 2)
        tag = str(n)
        tw, th = draw.textbbox((0, 0), tag, font=font)[2:]
        pad = unit * 2
        # 編號放在框的左上外側；貼著畫面上緣時改放框內
        ty = y1 - th - pad * 2 if y1 - th - pad * 2 >= 0 else y1
        draw.rectangle([x1, ty, x1 + tw + pad * 2, ty + th + pad * 2], fill=rgb)
        draw.text((x1 + pad, ty + pad - 1), tag,
                  fill=(0, 0, 0) if dim else (255, 255, 255), font=font)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def annotated_snapshot(db: Session, snapshot_id: int, highlight_id: Optional[int] = None,
                       min_severity: int = 1) -> Optional[bytes]:
    s = db.get(CctvSnapshot, snapshot_id)
    path = image_path(s) if s else None
    if path is None:
        return None
    rv = _latest_reviews(db, [s.id]).get(s.id)
    fs = _findings_of(db, rv.id) if rv else []
    return annotate_jpeg(path, fs, highlight_id=highlight_id, min_severity=min_severity)


# ---------------------------------------------------------------------------
# 查核單
# ---------------------------------------------------------------------------
def report_context(db: Session, finding_id: int) -> Optional[dict]:
    """單一危害項目的查核單資料。

    只接受該截圖「最新判讀」裡的項目：舊版判讀被取代後，它的項目不該再被
    拿去開查核單（編號、框都已經對不上現在畫面上的清單）。
    """
    f = db.get(CctvHazardFinding, finding_id)
    rv = db.get(CctvHazardReview, f.review_id) if f else None
    s = db.get(CctvSnapshot, rv.snapshot_id) if rv else None
    if s is None or _latest_reviews(db, [s.id])[s.id].id != rv.id:
        return None
    fs = _findings_of(db, rv.id)
    no = next(i for i, x in enumerate(fs, start=1) if x.id == f.id)
    site = db.query(Site).filter(Site.code == s.site_code).first()
    labels = {c["camera"]: c["label"] for c in snap_cameras()}
    path = image_path(s)
    return {
        "finding_id": f.id, "no": no, "total": len(fs),
        "site_name": site.name if site else s.site_code,
        "camera": s.camera, "label": labels.get(s.camera) or s.camera_label,
        "taken_at": s.taken_at, "reviewed_at": rv.reviewed_at,
        "people_count": rv.people_count, "scene": rv.scene, "work_items": rv.work_items,
        "finding": _finding_dict(f),
        "others": [dict(_finding_dict(x), no=i) for i, x in enumerate(fs, start=1)
                   if x.id != f.id],
        "image": annotate_jpeg(path, fs, highlight_id=f.id) if path else None,
    }


# ---------------------------------------------------------------------------
# 現場查核：確認屬實 → 開立缺失；誤判／已排除 → 標記排除
# ---------------------------------------------------------------------------
# 初判類別 → 缺失清單的災害類別（沿用自主檢查表的代碼，缺失統計才合得起來）
CATEGORY_HAZARD = {
    "高處墜落": ("FALL", "墜落"),
    "物體飛落": ("FALLING_OBJ", "物體飛落"),
    "起重吊掛": ("MACHINE", "危險機械吊掛"),
    "倒塌崩塌": ("COLLAPSE", "倒塌崩塌"),
    "穿刺": ("PUNCTURE", "穿刺"),
    "感電": ("ELEC", "感電"),
    "火災爆炸": ("FIRE", "火災"),
    "車輛機械": ("COLLISION", "衝撞"),
    "防護具": ("PPE", "門禁與防護具"),
    "物料堆置": ("ENV", "環境整潔"),
    "其他": ("OTHER", "其他"),
}
# 初判嚴重度 → 缺失嚴重度（查核人員可改）
SEVERITY_FINDING = {3: "critical", 2: "major", 1: "minor"}
FINDING_SEVERITIES = ("minor", "major", "critical", "stop_work")
DISPOSITIONS = ("onsite", "scheduled", "proxy", "deduct")


def checks_of(db: Session, ids: List[int]) -> Dict[int, CctvHazardCheck]:
    if not ids:
        return {}
    return {c.cctv_finding_id: c for c in
            db.query(CctvHazardCheck).filter(CctvHazardCheck.cctv_finding_id.in_(ids))}


def check_dict(c: Optional[CctvHazardCheck]) -> Optional[dict]:
    if c is None:
        return None
    return {"status": c.status, "finding_id": c.finding_id,
            "finding_no": f"F{c.finding_id:06d}" if c.finding_id else None,
            "note": c.note, "checker_name": c.checker_name,
            "checked_at": c.checked_at.isoformat(timespec="minutes") if c.checked_at else None}


def open_confirmed(db: Session) -> set:
    """已確認屬實、開出的缺失還沒結案的 (畫面, 類別)。

    同一處危害下一輪截圖會再被判讀出來（新的一筆初判）；缺失已經開了、
    還在改善中，就不要再列成待查核——那會讓同一件事每天冒出好幾次。
    缺失結案後再出現，才算新的。
    """
    rows = (db.query(CctvSnapshot.camera, CctvHazardFinding.category)
            .join(CctvHazardReview, CctvHazardReview.snapshot_id == CctvSnapshot.id)
            .join(CctvHazardFinding, CctvHazardFinding.review_id == CctvHazardReview.id)
            .join(CctvHazardCheck, CctvHazardCheck.cctv_finding_id == CctvHazardFinding.id)
            .join(Finding, Finding.id == CctvHazardCheck.finding_id)
            .filter(CctvHazardCheck.status == "confirmed",
                    ~Finding.status.in_(("verified", "closed"))).all())
    return {(r[0], r[1]) for r in rows}


def handled_today(db: Session, day: Optional[date] = None) -> List[dict]:
    """今天處理過的初判項目（查核頁「今日已處理」）。"""
    day = day or date.today()
    lo = datetime.combine(day, dtime.min)
    rows = (db.query(CctvHazardCheck, CctvHazardFinding, CctvSnapshot)
            .join(CctvHazardFinding, CctvHazardFinding.id == CctvHazardCheck.cctv_finding_id)
            .join(CctvHazardReview, CctvHazardReview.id == CctvHazardFinding.review_id)
            .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
            .filter(CctvHazardCheck.checked_at >= lo,
                    CctvHazardCheck.checked_at < lo + timedelta(days=1))
            .order_by(CctvHazardCheck.checked_at.desc()).all())
    labels = {c["camera"]: c["label"] for c in snap_cameras()}
    return [dict(_finding_dict(f), camera=s.camera, label=labels.get(s.camera) or s.camera_label,
                 snapshot_id=s.id, taken_at=s.taken_at.strftime("%H:%M"), check=check_dict(c))
            for c, f, s in rows]


def _latest_item(db: Session, finding_id: int):
    """初判項目＋所屬截圖；只接受該截圖最新判讀裡的項目。"""
    f = db.get(CctvHazardFinding, finding_id)
    rv = db.get(CctvHazardReview, f.review_id) if f else None
    s = db.get(CctvSnapshot, rv.snapshot_id) if rv else None
    if s is None or _latest_reviews(db, [s.id])[s.id].id != rv.id:
        raise LookupError("查無此項目，或該截圖已重新判讀")
    if db.query(CctvHazardCheck).filter_by(cctv_finding_id=f.id).first():
        raise ValueError("這一項已經處理過了")
    return f, rv, s


def confirm(db: Session, finding_id: int, payload: dict, user: dict) -> Finding:
    """確認屬實：開立正式缺失（地端），截圖帶框存成改善前照片。"""
    f, rv, s = _latest_item(db, finding_id)
    checker = str(payload.get("checker_name") or "").strip()[:64]
    if not checker:
        raise ValueError("請填寫查核人員姓名")
    disp = [d for d in (payload.get("dispositions") or ["onsite"]) if d in DISPOSITIONS]
    if not disp:
        raise ValueError("請至少勾一種處置方式")
    later = "scheduled" in disp or "proxy" in disp
    due = None
    if later:
        try:
            due = date.fromisoformat(payload.get("due_date") or "")
        except ValueError:
            raise ValueError("限期改善或代工要填改善期限")
    sev = payload.get("severity") or SEVERITY_FINDING.get(f.severity, "major")
    if sev not in FINDING_SEVERITIES:
        raise ValueError("嚴重度不正確")
    site = db.query(Site).filter(Site.code == s.site_code).first()
    if site is None:
        raise ValueError(f"找不到工地 {s.site_code}，無法開立缺失")

    # 改善前照片：只強調這一項的帶框截圖，與查核單上的同一張
    photo = None
    path = image_path(s)
    if path:
        fs = _findings_of(db, rv.id)
        photo_dir = os.path.join(UPLOAD_DIR, "photos")
        os.makedirs(photo_dir, exist_ok=True)
        name = f"{datetime.now():%Y%m%d}-cctv-{f.id}.jpg"
        with open(os.path.join(photo_dir, name), "wb") as fp:
            fp.write(annotate_jpeg(path, fs, highlight_id=f.id))
        photo = f"/uploads/photos/{name}"

    code, label = CATEGORY_HAZARD.get(f.category, ("OTHER", "其他"))
    cam_label = {c["camera"]: c["label"] for c in snap_cameras()}.get(s.camera) or s.camera_label
    where = "・".join(x for x in (f"{cam_label}（{s.camera}）" if cam_label else s.camera,
                                  (payload.get("location") or f.location or "").strip()) if x)
    pen = payload.get("penalty")
    fd = Finding(
        site_id=site.id, source="cctv", found_at=s.taken_at, location=where[:128],
        hazard_code=code, hazard_label=label,
        description=(payload.get("description") or f.description).strip(),
        vendor_id=int(payload["vendor_id"]) if payload.get("vendor_id") else None,
        responsible_person=(payload.get("responsible_person") or "").strip()[:64] or None,
        dispositions=",".join(disp), severity=sev,
        action_type="scheduled" if later else "onsite", due_date=due,
        penalty=float(pen) if pen not in (None, "") and "deduct" in disp else None,
        photo_before=photo, created_by=user.get("id"),
    )
    if not later:
        # 與一般開立缺失相同：立即改善＝當場已改善，等安衛人員覆驗
        fd.fixed_at = datetime.now()
        fd.fix_note = (payload.get("fix_note") or "").strip() or "當場改善完成"
        fd.status = "fixed"
    db.add(fd)
    db.flush()
    db.add(CctvHazardCheck(cctv_finding_id=f.id, status="confirmed", finding_id=fd.id,
                           note=(payload.get("note") or "").strip() or None,
                           checker_name=checker, checked_by=user.get("id")))
    db.commit()
    return fd


def dismiss(db: Session, finding_id: int, payload: dict, user: dict) -> None:
    """誤判或現場已排除：記下原因，不開缺失。"""
    f, _, _ = _latest_item(db, finding_id)
    checker = str(payload.get("checker_name") or "").strip()[:64]
    reason = str(payload.get("reason") or "").strip()
    if not checker:
        raise ValueError("請填寫查核人員姓名")
    if not reason:
        raise ValueError("請填寫排除原因")
    db.add(CctvHazardCheck(cctv_finding_id=f.id, status="dismissed", note=reason[:500],
                           checker_name=checker, checked_by=user.get("id")))
    db.commit()
