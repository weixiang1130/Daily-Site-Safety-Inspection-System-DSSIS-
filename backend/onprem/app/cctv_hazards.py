"""監視器判讀的資料組裝與現場查核（/api/cctv-hazards/*）。

監視器頁回答兩個問題，並排對照：
  - 依今天的出工與列控表工項，**應該**注意哪些危害（與工地看板同一套 hazards_section）
  - 監視器畫面上**實際看到**哪些危害（cctv_hazard_findings）
兩邊不一致本身就是資訊：畫面看到、工項推不出來的（例如車斗載人），多半是計畫外的狀況。

判讀由桌面版排程寫入（backend/tools/cctv_review.py）。同一張圖若有多個判讀規則
版本，一律取最新判讀的那一筆。這裡另外負責：
  - 戰情室與缺失清單共用的「待查核」清單 alerts()
  - 畫好框的截圖 annotate_jpeg()（看板、縮圖、查核單共用，含快取）
  - 查核單資料 report_context()
  - 現場查核 confirm()（確認屬實→開立缺失）／dismiss()（排除），會寫入資料庫與照片檔

待查核的規則（改這裡要同步改 docs/監視器危害辨識.md）
----------------------------------------------------
1. 每個畫面取「最新一張**看得清楚**（usable）的已判讀截圖」，範圍是近 ALERT_WINDOW_DAYS
   天——看不清楚的那張不代表危害已排除；跨午夜、週末也不能讓未處理的項目消失。
2. 嚴重度未達門檻、或這一項本身已查核過的，不列。
3. 同一處危害每輪截圖都會被再判讀一次（固定物照樣列），每輪是新的一筆。要不要再列，
   看「先前已處理過的同一處危害」：同畫面、同類別、位置重疊（框 IoU ≥ MATCH_IOU，
   或兩邊都沒有框），而且新的一筆不比當時嚴重。
     - 確認屬實、開出的缺失仍在「改善中」（open）→ 不再列（缺失清單在追）。
       已「立即改善」（fixed，待覆驗）的不壓：說已改好又被拍到，正是要再看的。
     - 排除（誤判／已排除）→ DISMISS_HOURS 小時內不再列。
   同一張截圖裡的其他項目不受影響（只壓「之後的判讀」）。被壓掉的數量照樣回報。
"""

from __future__ import annotations

import io
import os
import threading
from collections import OrderedDict
from datetime import date, datetime, time as dtime, timedelta
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .cctv import snap_cameras, snap_site_code
from .db import (UPLOAD_DIR, CctvHazardCheck, CctvHazardFinding, CctvHazardReview,
                 CctvSnapshot, Finding, Site)

SEVERITY = {1: "低", 2: "中", 3: "高"}
ALERT_WINDOW_DAYS = 4          # 待查核往回找幾天（涵蓋週末加一天假日）
MATCH_IOU = 0.3                # 兩個框重疊多少算「同一處」
DISMISS_HOURS = 24             # 排除後多久內，同一處不再列入待查核


def snapshot_site(db: Session, snapshot_id: int) -> Optional[str]:
    """截圖屬於哪個工地（路由用來檢查看的人有沒有權限）。"""
    row = db.query(CctvSnapshot.site_code).filter(CctvSnapshot.id == snapshot_id).first()
    return row[0] if row else None


def finding_site(db: Session, finding_id: int) -> Optional[str]:
    """初判項目屬於哪個工地（不管是不是最新判讀；只用來檢查權限）。"""
    row = (db.query(CctvSnapshot.site_code)
           .join(CctvHazardReview, CctvHazardReview.snapshot_id == CctvSnapshot.id)
           .join(CctvHazardFinding, CctvHazardFinding.review_id == CctvHazardReview.id)
           .filter(CctvHazardFinding.id == finding_id).first())
    return row[0] if row else None


def _labels(site: Optional[str] = None) -> Dict[str, Optional[str]]:
    """畫面代號 → 位置說明。site＝只列這個工地的畫面（畫面卡片清單一定要帶，否則會列出別的工務所的畫面）。"""
    return {c["camera"]: c["label"] for c in snap_cameras(site)}


def _latest_reviews(db: Session, snap_ids: List[int]) -> Dict[int, CctvHazardReview]:
    """每張圖最新的一筆判讀。"""
    out: Dict[int, CctvHazardReview] = {}
    if not snap_ids:
        return out
    rows = (db.query(CctvHazardReview)
            .filter(CctvHazardReview.snapshot_id.in_(snap_ids))
            .order_by(CctvHazardReview.reviewed_at, CctvHazardReview.id).all())
    for r in rows:                                      # 依時間排序，後者覆蓋前者
        out[r.snapshot_id] = r
    return out


def _findings_by_review(db: Session, review_ids: List[int]) -> Dict[int, List[CctvHazardFinding]]:
    """多筆判讀的危害一次撈齊，排序與監視器頁清單相同——編號 1、2、3 才對得起來。"""
    out: Dict[int, List[CctvHazardFinding]] = {}
    if not review_ids:
        return out
    for f in (db.query(CctvHazardFinding)
              .filter(CctvHazardFinding.review_id.in_(review_ids))
              .order_by(CctvHazardFinding.severity.desc(), CctvHazardFinding.id)):
        out.setdefault(f.review_id, []).append(f)
    return out


def _findings_of(db: Session, review_id: int) -> List[CctvHazardFinding]:
    return _findings_by_review(db, [review_id]).get(review_id, [])


def _box(f) -> Optional[Tuple[float, float, float, float]]:
    if f.box_x is None or f.box_w is None:
        return None
    return (float(f.box_x), float(f.box_y), float(f.box_w), float(f.box_h))


def _finding_dict(f: CctvHazardFinding) -> dict:
    return {"id": f.id, "category": f.category, "severity": f.severity,
            "severity_label": SEVERITY.get(f.severity, "?"),
            "description": f.description, "location": f.location,
            "suggestion": f.suggestion, "basis": f.basis,
            # 畫面框（比例）：[左, 上, 寬, 高]；沒有框的危害為 None
            "box": list(_box(f)) if _box(f) else None}


def image_path(s: CctvSnapshot) -> Optional[str]:
    """截圖檔的實際路徑；檔案已不在（或路徑跑出 uploads）回 None。"""
    root = os.path.realpath(UPLOAD_DIR)
    full = os.path.realpath(os.path.join(UPLOAD_DIR, s.file_path))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    return full


# ---------------------------------------------------------------------------
# 監視器頁
# ---------------------------------------------------------------------------
def overview(db: Session, day: date, expected: list, full: bool = True,
             site: Optional[str] = None) -> dict:
    """site＝哪個工地的監視器（每個工務所各自一組）；不給＝第一個工務所的。"""
    site = site or snap_site_code()
    lo = datetime.combine(day, dtime.min)
    hi = lo + timedelta(days=1)
    snaps = (db.query(CctvSnapshot)
             .filter(CctvSnapshot.site_code == site,
                     CctvSnapshot.taken_at >= lo, CctvSnapshot.taken_at < hi)
             .order_by(CctvSnapshot.taken_at).all())
    reviews = _latest_reviews(db, [s.id for s in snaps])
    findings = _findings_by_review(db, [r.id for r in reviews.values()])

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

    # 畫面卡片：依設定順序、只列這個工地的畫面；設定拿掉的畫面若今天有圖也照樣列在後面
    labels = _labels(site)
    order = list(labels)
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
            # usable 一起帶：無法判讀（risk_level 為 null）不能畫成綠色「無明顯危害」
            "history": [{"id": s.id, "taken_at": s.taken_at.strftime("%H:%M"),
                         "risk_level": reviews[s.id].risk_level if s.id in reviews else None,
                         "usable": reviews[s.id].usable if s.id in reviews else None,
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
    done_checks = checks_of(db, [h["id"] for h in high])
    for h in high:
        h["check"] = check_dict(done_checks.get(h["id"]), full)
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


def snapshot_detail(db: Session, snapshot_id: int, full: bool = True) -> Optional[dict]:
    s = db.get(CctvSnapshot, snapshot_id)
    if s is None:
        return None
    rv = _latest_reviews(db, [s.id]).get(s.id)
    fs = _findings_of(db, rv.id) if rv else []
    done = checks_of(db, [f.id for f in fs])
    return {
        "id": s.id, "camera": s.camera, "label": _labels().get(s.camera) or s.camera_label,
        "taken_at": s.taken_at.isoformat(timespec="seconds"),
        "reviewed": rv is not None,
        "usable": rv.usable if rv else None,
        "risk_level": rv.risk_level if rv else None,
        "scene": rv.scene if rv else None,
        "work_items": rv.work_items if rv else None,
        "people_count": rv.people_count if rv else None,
        "prompt_version": rv.prompt_version if rv else None,
        "findings": [dict(_finding_dict(f), check=check_dict(done.get(f.id), full)) for f in fs],
    }


# ---------------------------------------------------------------------------
# 待查核（戰情室警示、缺失清單、首頁共用）
# ---------------------------------------------------------------------------
def _iou(a, b) -> float:
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0.0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def _same_place(f, ref_box, ref_category: str) -> bool:
    if f.category != ref_category:
        return False
    fb = _box(f)
    if fb is None or ref_box is None:
        return fb is None and ref_box is None
    return _iou(fb, ref_box) >= MATCH_IOU


def _suppressors(db: Session, cameras: List[str]) -> Dict[str, list]:
    """先前已處理、仍有效的同一處危害：(review_id, 類別, 框, 嚴重度)，依畫面分組。"""
    out: Dict[str, list] = {}
    if not cameras:
        return out
    base = (db.query(CctvHazardCheck, CctvHazardFinding, CctvSnapshot.camera)
            .join(CctvHazardFinding, CctvHazardFinding.id == CctvHazardCheck.cctv_finding_id)
            .join(CctvHazardReview, CctvHazardReview.id == CctvHazardFinding.review_id)
            .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
            .filter(CctvSnapshot.camera.in_(cameras)))
    # 確認屬實、缺失仍在改善中（未改好）
    confirmed = (base.join(Finding, Finding.id == CctvHazardCheck.finding_id)
                 .filter(CctvHazardCheck.status == "confirmed", Finding.status == "open"))
    # 排除：時效內
    dismissed = base.filter(CctvHazardCheck.status == "dismissed",
                            CctvHazardCheck.checked_at >= datetime.now() - timedelta(hours=DISMISS_HOURS))
    for _, f, cam in list(confirmed) + list(dismissed):
        out.setdefault(cam, []).append((f.review_id, f.category, _box(f), f.severity))
    return out


def _item_dict(f, n: int, total: int, s: CctvSnapshot, rv: CctvHazardReview, label) -> dict:
    return dict(_finding_dict(f), no=n, total=total, camera=s.camera, label=label,
                site_code=s.site_code,
                snapshot_id=s.id, taken_at=s.taken_at.strftime("%H:%M"),
                taken_date=s.taken_at.date().isoformat(),
                # 畫面描述、推定工項、人數一起帶：缺失清單在本頁放大查核時要看
                scene=rv.scene, work_items=rv.work_items, people_count=rv.people_count,
                # 開立缺失時預選的嚴重度（查核人員可改）
                finding_severity=SEVERITY_FINDING.get(f.severity, "major"))


def alerts(db: Session, site_id: Optional[int] = None, min_severity: int = 2,
           site: Optional[str] = None) -> dict:
    """待查核清單與各畫面最新判讀。規則見模組說明。

    site＝哪個工地的監視器（不給＝第一個工務所的）。看板可切換工地，
    site_id 指到的不是這個監視器工地就回空清單。
    """
    site = site or snap_site_code()
    empty = {"site_code": site, "items": [], "cameras": [], "suppressed": 0}
    if site_id is not None:
        st = db.get(Site, site_id)
        if st is None or (st.code or "").strip() != site:
            return empty
    lo = datetime.combine(date.today() - timedelta(days=ALERT_WINDOW_DAYS - 1), dtime.min)
    snaps = (db.query(CctvSnapshot)
             .filter(CctvSnapshot.site_code == site, CctvSnapshot.taken_at >= lo)
             .order_by(CctvSnapshot.taken_at).all())
    reviews = _latest_reviews(db, [s.id for s in snaps])
    latest_any: Dict[str, CctvSnapshot] = {}
    latest_ok: Dict[str, CctvSnapshot] = {}
    for s in snaps:                                     # 依時間排序，後者覆蓋前者
        rv = reviews.get(s.id)
        if rv is None:
            continue
        latest_any[s.camera] = s
        if rv.usable:
            latest_ok[s.camera] = s
    picked = {s.id for s in latest_any.values()} | {s.id for s in latest_ok.values()}
    findings = _findings_by_review(db, [reviews[i].id for i in picked])
    labels = _labels()

    # 各畫面最新一張判讀（不分嚴重度、含看不清楚的）：看板沒有待查核時輪播這些
    cams = []
    for cam, s in sorted(latest_any.items()):
        rv = reviews[s.id]
        fs = findings.get(rv.id, []) if rv.usable else []
        cams.append({"snapshot_id": s.id, "camera": cam, "label": labels.get(cam) or s.camera_label,
                     "taken_at": s.taken_at.strftime("%H:%M"),
                     "taken_date": s.taken_at.date().isoformat(), "usable": rv.usable,
                     "risk_level": rv.risk_level, "scene": rv.scene,
                     "findings": [dict(_finding_dict(f), no=n) for n, f in enumerate(fs, start=1)]})

    all_ids = [f.id for s in latest_ok.values() for f in findings.get(reviews[s.id].id, [])]
    done = checks_of(db, all_ids)
    sup = _suppressors(db, list(latest_ok))
    items, suppressed = [], 0
    for cam, s in latest_ok.items():
        rv = reviews[s.id]
        fs = findings.get(rv.id, [])
        label = labels.get(cam) or s.camera_label
        for n, f in enumerate(fs, start=1):
            if f.severity < min_severity or f.id in done:
                continue
            if any(rid != rv.id and f.severity <= sev and _same_place(f, box, cat)
                   for rid, cat, box, sev in sup.get(cam, [])):
                suppressed += 1
                continue
            items.append(_item_dict(f, n, len(fs), s, rv, label))
    items.sort(key=lambda x: (-x["severity"], x["taken_date"], x["taken_at"]))
    return {"site_code": site, "items": items, "cameras": cams, "suppressed": suppressed}


def item_detail(db: Session, finding_id: int, full: bool = True) -> Optional[dict]:
    """單一初判項目（缺失清單從監視器頁連過來時用，不限於待查核清單）。"""
    hit = _resolve(db, finding_id)
    if hit is None:
        return None
    f, rv, s = hit
    fs = _findings_of(db, rv.id)
    n = next(i for i, x in enumerate(fs, start=1) if x.id == f.id)
    out = _item_dict(f, n, len(fs), s, rv, _labels().get(s.camera) or s.camera_label)
    out["check"] = check_dict(checks_of(db, [f.id]).get(f.id), full)
    return out


# ---------------------------------------------------------------------------
# 畫好框的截圖（看板輪播、縮圖、查核單共用）
# ---------------------------------------------------------------------------
_BOX_RGB = {3: (229, 57, 53), 2: (255, 152, 0), 1: (67, 160, 71)}
DRAW_VERSION = "2"              # 畫法改了就加一號，舊的 ETag 自動失效
_cache: "OrderedDict[str, bytes]" = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_MAX = 64


@lru_cache(maxsize=16)
def _num_font(px: int):
    from PIL import ImageFont
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


def _cache_get(key: str) -> Optional[bytes]:
    with _cache_lock:
        data = _cache.get(key)
        if data is not None:
            _cache.move_to_end(key)
        return data


def _cache_put(key: str, data: bytes) -> None:
    with _cache_lock:
        _cache[key] = data
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)


def _clamp_width(width: Optional[int], default: int = 1600) -> int:
    return max(160, min(int(width or default), 1920))


def annotate_jpeg(path: str, findings: List[CctvHazardFinding],
                  highlight_id: Optional[int] = None, min_severity: int = 1,
                  max_width: int = 1600) -> bytes:
    """在截圖上畫危害框與編號，回傳 JPEG。

    框畫在伺服器端而不是前端疊圖：牆面的畫面是 object-fit:contain、
    查核單是一張圖，前端疊的框對不準也進不了 PDF。
    編號沿用監視器頁清單的順序（嚴重度高的在前），所以低於門檻的項目
    不畫框也要佔號。highlight_id 指定時其他框改細灰線，只強調那一項。
    """
    from PIL import Image, ImageDraw
    with Image.open(path) as src:
        # 縮圖時在 JPEG 解碼階段就先縮小，比解完整張再縮快很多
        src.draft("RGB", (max_width, max_width))
        im = src.convert("RGB")
    if im.width > max_width:
        im = im.resize((max_width, round(im.height * max_width / im.width)))
    W, H = im.size
    draw = ImageDraw.Draw(im)
    unit = max(1, round(W / 400))                       # 1600 寬約 4px 線
    font = _num_font(max(11, unit * 7))
    for n, f in enumerate(findings, start=1):
        box = _box(f)
        if box is None or f.severity < min_severity:
            continue
        x1, y1 = box[0] * W, box[1] * H
        x2, y2 = x1 + box[2] * W, y1 + box[3] * H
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
    # 縮圖不必高畫質：480 寬 q78 約 30KB，1600 寬 q85 約 400KB
    im.save(buf, "JPEG", quality=85 if W >= 1200 else 78, optimize=W < 1200)
    return buf.getvalue()


def annotated_etag(db: Session, snapshot_id: int, highlight_id: Optional[int],
                   min_severity: int, width: int) -> Optional[Tuple[str, CctvSnapshot, Optional[CctvHazardReview]]]:
    """算 ETag 只要兩個小查詢、不碰影像：瀏覽器帶 If-None-Match 時直接回 304。

    重判一定會產生新的判讀（id 變），框跟著變，ETag 也跟著變。
    """
    s = db.get(CctvSnapshot, snapshot_id)
    if s is None:
        return None
    rv = _latest_reviews(db, [s.id]).get(s.id)
    tag = f'"{s.id}-{rv.id if rv else 0}-{highlight_id or 0}-{min_severity}-{width}-{DRAW_VERSION}"'
    return tag, s, rv


def annotated_bytes(db: Session, tag: str, s: CctvSnapshot, rv: Optional[CctvHazardReview],
                    highlight_id: Optional[int], min_severity: int, width: int) -> Optional[bytes]:
    data = _cache_get(tag)
    if data is not None:
        return data
    path = image_path(s)
    if path is None:
        return None
    fs = _findings_of(db, rv.id) if rv else []
    data = annotate_jpeg(path, fs, highlight_id=highlight_id, min_severity=min_severity,
                         max_width=width)
    _cache_put(tag, data)
    return data


def resized_original(s: CctvSnapshot, width: int) -> Optional[Tuple[str, bytes]]:
    """監視器頁卡片用的縮小原圖（框由前端疊，比例座標照樣對得準）。"""
    path = image_path(s)
    if path is None:
        return None
    tag = f'"img-{s.id}-{width}-{int(os.path.getmtime(path))}"'
    data = _cache_get(tag)
    if data is None:
        from PIL import Image
        with Image.open(path) as src:
            src.draft("RGB", (width, width))
            im = src.convert("RGB")
        if im.width > width:
            im = im.resize((width, round(im.height * width / im.width)))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80, optimize=True)
        data = buf.getvalue()
        _cache_put(tag, data)
    return tag, data


# ---------------------------------------------------------------------------
# 查核單
# ---------------------------------------------------------------------------
def _resolve(db: Session, finding_id: int):
    """項目 → 判讀 → 截圖；只接受該截圖「最新判讀」裡的項目，否則回 None。

    舊版判讀被取代後，它的項目不該再被拿去開查核單或開缺失（編號、框都已經
    對不上現在畫面上的清單）。
    """
    f = db.get(CctvHazardFinding, finding_id)
    rv = db.get(CctvHazardReview, f.review_id) if f else None
    s = db.get(CctvSnapshot, rv.snapshot_id) if rv else None
    if s is None or _latest_reviews(db, [s.id])[s.id].id != rv.id:
        return None
    return f, rv, s


def report_context(db: Session, finding_id: int) -> Optional[dict]:
    """單一危害項目的查核單資料。已經查核過的，帶出查核結果與缺失單號。"""
    hit = _resolve(db, finding_id)
    if hit is None:
        return None
    f, rv, s = hit
    fs = _findings_of(db, rv.id)
    no = next(i for i, x in enumerate(fs, start=1) if x.id == f.id)
    site = db.query(Site).filter(Site.code == s.site_code).first()
    path = image_path(s)
    chk = checks_of(db, [f.id]).get(f.id)
    return {
        "finding_id": f.id, "no": no, "total": len(fs),
        "site_name": site.name if site else s.site_code,
        "camera": s.camera, "label": _labels().get(s.camera) or s.camera_label,
        "taken_at": s.taken_at, "reviewed_at": rv.reviewed_at,
        "people_count": rv.people_count, "scene": rv.scene, "work_items": rv.work_items,
        "finding": _finding_dict(f),
        "others": [dict(_finding_dict(x), no=i) for i, x in enumerate(fs, start=1)
                   if x.id != f.id],
        # PDF 印 180mm 寬，1200 寬就夠清楚（約 170 DPI），檔案小一半
        "image": annotate_jpeg(path, fs, highlight_id=f.id, max_width=1200) if path else None,
        "check": check_dict(chk, True),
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
# 初判嚴重度 → 缺失嚴重度（開立時預選，查核人員可改）
SEVERITY_FINDING = {3: "critical", 2: "major", 1: "minor"}
FINDING_SEVERITIES = ("minor", "major", "critical", "stop_work")
DISPOSITIONS = ("onsite", "scheduled", "proxy", "deduct")
CHECK_ROLES = ("safety", "manager", "admin")    # 可以「排除」的角色（比照缺失覆驗）


def checks_of(db: Session, ids: List[int]) -> Dict[int, CctvHazardCheck]:
    if not ids:
        return {}
    return {c.cctv_finding_id: c for c in
            db.query(CctvHazardCheck).filter(CctvHazardCheck.cctv_finding_id.in_(ids))}


def check_dict(c: Optional[CctvHazardCheck], full: bool = True) -> Optional[dict]:
    """查核結果。full=False（內網免登入的看板、監視器頁）不帶查核人姓名與排除原因。"""
    if c is None:
        return None
    out = {"status": c.status, "finding_id": c.finding_id,
           "finding_no": f"F{c.finding_id:06d}" if c.finding_id else None,
           "checked_at": c.checked_at.isoformat(timespec="minutes") if c.checked_at else None}
    if full:
        out.update(note=c.note, checker_name=c.checker_name)
    return out


def handled_today(db: Session, site_id: Optional[int] = None,
                  site: Optional[str] = None) -> List[dict]:
    """今天處理過的初判項目（缺失清單「今日已處理」）。工地篩選與待查核一致。"""
    site = site or snap_site_code()
    if site_id is not None:
        st = db.get(Site, site_id)
        if st is None or (st.code or "").strip() != site:
            return []
    lo = datetime.combine(date.today(), dtime.min)
    rows = (db.query(CctvHazardCheck, CctvHazardFinding, CctvSnapshot)
            .join(CctvHazardFinding, CctvHazardFinding.id == CctvHazardCheck.cctv_finding_id)
            .join(CctvHazardReview, CctvHazardReview.id == CctvHazardFinding.review_id)
            .join(CctvSnapshot, CctvSnapshot.id == CctvHazardReview.snapshot_id)
            .filter(CctvSnapshot.site_code == site,
                    CctvHazardCheck.checked_at >= lo,
                    CctvHazardCheck.checked_at < lo + timedelta(days=1))
            .order_by(CctvHazardCheck.checked_at.desc()).all())
    labels = _labels()
    return [dict(_finding_dict(f), camera=s.camera, label=labels.get(s.camera) or s.camera_label,
                 snapshot_id=s.id, taken_at=s.taken_at.strftime("%H:%M"), check=check_dict(c))
            for c, f, s in rows]


def _open_item(db: Session, finding_id: int):
    hit = _resolve(db, finding_id)
    if hit is None:
        raise LookupError("查無此項目，或該截圖已重新判讀")
    f = hit[0]
    if db.query(CctvHazardCheck).filter_by(cctv_finding_id=f.id).first():
        raise ValueError("這一項已經處理過了")
    return hit


def _checker(payload: dict) -> str:
    checker = str(payload.get("checker_name") or "").strip()[:64]
    if not checker:
        raise ValueError("請填寫查核人員姓名")
    return checker


def confirm(db: Session, finding_id: int, payload: dict, user: dict) -> Finding:
    """確認屬實：開立正式缺失（地端），帶框截圖存成改善前照片。"""
    f, rv, s = _open_item(db, finding_id)
    checker = _checker(payload)
    # 處置不給預設：預設「立即改善」會讓缺失一開出來就是「待複驗」，
    # 而查核人員往往只是確認危害還在
    disp = [d for d in (payload.get("dispositions") or []) if d in DISPOSITIONS]
    if not disp:
        raise ValueError("請至少勾一種處置方式")
    # 與 forms_flow._disposition_of、雲端 dispositionOf 同一條規則：只有勾「立即改善」
    # （可另加扣款）才算改善完成；只勾扣款是還沒改善，一樣是改善中
    later = "scheduled" in disp or "proxy" in disp
    onsite = "onsite" in disp and not later
    due = None
    if later:
        try:
            due = date.fromisoformat(payload.get("due_date") or "")
        except ValueError:
            raise ValueError("限期改善或代工要填改善期限")
    # 改善說明與照片只在立即改善時收：畫面上那一欄只有勾立即改善才出現，
    # 先勾再取消時殘留的值不能讓「沒改善」的缺失帶著改善紀錄
    fix_note = (payload.get("fix_note") or "").strip() if onsite else ""
    photo_after = ((payload.get("photo_after") or "").strip() or None) if onsite else None
    if onsite and not fix_note and not photo_after:
        raise ValueError("立即改善請填改善說明或附改善後照片，覆驗才有依據")
    sev = payload.get("severity") or SEVERITY_FINDING.get(f.severity, "major")
    if sev not in FINDING_SEVERITIES:
        raise ValueError("嚴重度不正確")
    site = db.query(Site).filter(Site.code == s.site_code).first()
    if site is None:
        raise ValueError(f"找不到工地 {s.site_code}，無法開立缺失")
    try:
        vendor_id = int(payload["vendor_id"]) if payload.get("vendor_id") else None
        pen = payload.get("penalty")
        penalty = float(pen) if pen not in (None, "") and "deduct" in disp else None
    except (TypeError, ValueError):
        raise ValueError("廠商或扣款金額格式不正確")

    code, label = CATEGORY_HAZARD.get(f.category, ("OTHER", "其他"))
    cam_label = _labels().get(s.camera) or s.camera_label
    where = "・".join(x for x in (f"{cam_label}（{s.camera}）" if cam_label else s.camera,
                                  (payload.get("location") or f.location or "").strip()) if x)
    fd = Finding(
        site_id=site.id, source="cctv", found_at=s.taken_at, location=where[:128],
        hazard_code=code, hazard_label=label,
        description=(payload.get("description") or f.description).strip(),
        vendor_id=vendor_id,
        responsible_person=(payload.get("responsible_person") or "").strip()[:64] or None,
        dispositions=",".join(disp), severity=sev,
        action_type="onsite" if onsite else "scheduled", due_date=due, penalty=penalty,
        photo_after=photo_after, created_by=user.get("id"),
    )
    if onsite:
        fd.mark_fixed_onsite(fix_note or "當場改善完成（見改善後照片）")
    db.add(fd)
    photo_file = None
    try:
        db.flush()
        db.add(CctvHazardCheck(cctv_finding_id=f.id, status="confirmed", finding_id=fd.id,
                               note=(payload.get("note") or "").strip() or None,
                               checker_name=checker, checked_by=user.get("id")))
        db.flush()                                      # 唯一鍵先在這裡擋下重複送出
        # 改善前照片：只強調這一項的帶框截圖，與查核單上的同一張。
        # 寫檔放在資料都通過之後；commit 失敗就把檔案刪掉，不留孤兒檔
        path = image_path(s)
        if path:
            photo_dir = os.path.join(UPLOAD_DIR, "photos")
            os.makedirs(photo_dir, exist_ok=True)
            name = f"{datetime.now():%Y%m%d}-cctv-{f.id}.jpg"
            photo_file = os.path.join(photo_dir, name)
            with open(photo_file, "wb") as fp:
                fp.write(annotate_jpeg(path, _findings_of(db, rv.id), highlight_id=f.id))
            fd.photo_before = f"/uploads/photos/{name}"
        db.commit()
    except IntegrityError:
        db.rollback()
        if photo_file and os.path.exists(photo_file):
            os.remove(photo_file)
        raise ValueError("這一項已經處理過了")
    except Exception:
        db.rollback()
        if photo_file and os.path.exists(photo_file):
            os.remove(photo_file)
        raise
    return fd


def dismiss(db: Session, finding_id: int, payload: dict, user: dict) -> None:
    """誤判或現場已排除：記下原因，不開缺失。同一處 DISMISS_HOURS 小時內不再列入待查核。"""
    f, _, _ = _open_item(db, finding_id)
    checker = _checker(payload)
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        raise ValueError("請填寫排除原因")
    db.add(CctvHazardCheck(cctv_finding_id=f.id, status="dismissed", note=reason[:500],
                           checker_name=checker, checked_by=user.get("id")))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ValueError("這一項已經處理過了")
