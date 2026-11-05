"""監視器截圖的危害判讀——資料進出工具（判讀本身由桌面版排程做）。

本機沒有 API 金鑰，判讀由桌面版的排程任務執行：任務照
backend/tools/cctv_review_prompt.md 的步驟，用這支工具取得待判讀清單、
自己看圖、把結果寫成 JSON 再交回來入庫。這支工具只負責「資料」：
  - 哪些圖還沒判讀（以判讀規則版本區分，改版後舊圖可重跑）
  - 當天 LINE 出工回報摘要（判讀參考，也存進資料庫供日後重現）
  - 驗證判讀結果、由危害類別帶出法規依據（法條不讓模型自己寫，避免編造）
  - 當天摘要（排程回報用）

用法（在 backend/onprem 目錄下執行）
  python ../tools/cctv_review.py pending [--date 2026-11-05] [--limit 60]
  python ../tools/cctv_review.py record <結果.json>
  python ../tools/cctv_review.py summary [--date 2026-11-05]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time as dtime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ONPREM = os.path.join(os.path.dirname(HERE), "onprem")
sys.path.insert(0, ONPREM)

from app.envfile import load_env  # noqa: E402

load_env()

from app.cctv import snap_site_code  # noqa: E402
from app.db import (  # noqa: E402
    UPLOAD_DIR, CctvHazardCheck, CctvHazardFinding, CctvHazardReview, CctvSnapshot,
    SessionLocal, WorkLog, init_db,
)
from app.work_hazards import GUIDE, guide_of  # noqa: E402

# 判讀規則版本：cctv_review_prompt.md 的判讀標準有實質修改時加一號。
# 同一張圖每個版本各判一次，舊版判讀保留，可比對改版前後的差異。
PROMPT_VERSION = "v2"    # v2：每項危害加畫面框 box（2026-11-05）
REVIEWER = "排程判讀"

# 待判讀往回找幾天：排程只在桌面版 app 開著、上班時間跑，某天下午沒開或傍晚才開機，
# 當天剩下的截圖要在之後補判，不能因為「已經不是今天」就永遠停在待判讀。
LOOKBACK_DAYS = 3

# 危害類別＝工地看板與缺失統計共用的詞彙（work_hazards.GUIDE）＋「其他」。
# 不讓模型自創類別：自由文字的類別無法統計。
CATEGORIES = list(GUIDE.keys()) + ["其他"]
SEVERITY = {1: "低", 2: "中", 3: "高"}


def _day_range(d: date):
    return datetime.combine(d, dtime.min), datetime.combine(d + timedelta(days=1), dtime.min)


def work_context(d: date) -> str:
    """當天 LINE 出工回報摘要（本機 work_logs，收集程式每 15 分鐘更新）。

    只放判讀用得到的欄位：棟別、廠商、人數、工種、施作項目。
    出工＝當天投入的人力，不代表畫面當下在場（2026-10-30 檢討會）。
    人數未知（None）的照列——與工地看板 worklog_section 同一規則，只排除更正為 0 的。
    """
    with SessionLocal() as s:
        rows = (s.query(WorkLog).filter(WorkLog.report_date == d)
                .order_by(WorkLog.building, WorkLog.vendor).all())
    lines = []
    for r in rows:
        if r.headcount == 0:
            continue
        parts = [r.building or "未註明棟別", r.vendor,
                 f"{r.headcount}人" if r.headcount is not None else "人數未回報"]
        if r.trade:
            parts.append(f"工種：{r.trade}")
        if r.tasks:
            parts.append(f"施作：{' '.join(r.tasks.split())[:120]}")
        lines.append("｜".join(parts))
    return "\n".join(lines) if lines else "（當天尚無出工回報）"


# ---------------------------------------------------------------------------
# pending：待判讀清單
# ---------------------------------------------------------------------------
def _checked_snapshot_ids(s):
    """已有項目被現場查核過（確認或排除）的截圖：不再重判。

    重判會產生新的危害項目，查核紀錄掛在舊項目上——已排除的誤判會以新項目
    回到待查核，已印出的查核單編號也會對不上。
    """
    return (s.query(CctvHazardReview.snapshot_id)
            .join(CctvHazardFinding, CctvHazardFinding.review_id == CctvHazardReview.id)
            .join(CctvHazardCheck, CctvHazardCheck.cctv_finding_id == CctvHazardFinding.id))


def cmd_pending(d: date, limit: int) -> dict:
    lo, _ = _day_range(d - timedelta(days=LOOKBACK_DAYS - 1))
    _, hi = _day_range(d)
    with SessionLocal() as s:
        reviewed = s.query(CctvHazardReview.snapshot_id).filter(
            CctvHazardReview.prompt_version == PROMPT_VERSION)
        snaps = (s.query(CctvSnapshot)
                 .filter(CctvSnapshot.site_code == snap_site_code(),
                         CctvSnapshot.taken_at >= lo, CctvSnapshot.taken_at < hi,
                         ~CctvSnapshot.id.in_(reviewed),
                         ~CctvSnapshot.id.in_(_checked_snapshot_ids(s)))
                 .order_by(CctvSnapshot.taken_at, CctvSnapshot.camera)
                 .limit(limit).all())
    items, dates = [], []
    for sn in snaps:
        path = os.path.normpath(os.path.join(UPLOAD_DIR, sn.file_path))
        if not os.path.exists(path):
            continue                                    # 檔案已依保留天數刪除
        day = sn.taken_at.date().isoformat()
        if day not in dates:
            dates.append(day)
        items.append({"snapshot_id": sn.id, "camera": sn.camera, "camera_label": sn.camera_label,
                      "taken_at": sn.taken_at.strftime("%Y-%m-%d %H:%M:%S"),
                      "work_date": day, "image_path": path})
    return {
        "date": d.isoformat(), "site_code": snap_site_code(), "prompt_version": PROMPT_VERSION,
        "categories": CATEGORIES,
        "category_guide": {k: [m["text"] for m in v] for k, v in GUIDE.items()},
        # 依截圖日期查對應那天的出工（補判前幾天的圖時，要看那一天的出工）
        "work_context": {day: work_context(date.fromisoformat(day)) for day in dates},
        "pending": items,
    }


# ---------------------------------------------------------------------------
# record：寫回判讀結果
# ---------------------------------------------------------------------------
def _int(v, lo, hi, name):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必須是整數：{v!r}")
    if not lo <= n <= hi:
        raise ValueError(f"{name} 必須在 {lo}～{hi}：{n}")
    return n


def _bool(v, sid) -> bool:
    """JSON 布林或常見字串。不能用 bool()：bool("false") 是 True。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
        return v.strip().lower() in ("true", "1", "yes")
    if v in (0, 1):
        return bool(v)
    raise ValueError(f"snapshot {sid}：usable 必須是 true 或 false：{v!r}")


def _box(raw, sid) -> dict:
    """危害框 [左, 上, 右, 下]（占圖寬高比例 0～1）→ box_x/y/w/h。沒給就全部留空。

    用比例而不是像素：模型看到的圖可能被縮過，像素座標對不回原圖；比例不受影響。
    """
    empty = {"box_x": None, "box_y": None, "box_w": None, "box_h": None}
    if raw in (None, [], ""):
        return empty
    try:
        x1, y1, x2, y2 = (float(v) for v in raw)
    except (TypeError, ValueError):
        raise ValueError(f"snapshot {sid}：box 必須是 [左, 上, 右, 下] 四個 0～1 的數字：{raw!r}")
    x1, x2 = sorted((min(max(x1, 0.0), 1.0), min(max(x2, 0.0), 1.0)))
    y1, y2 = sorted((min(max(y1, 0.0), 1.0), min(max(y2, 0.0), 1.0)))
    if x2 - x1 < 0.005 or y2 - y1 < 0.005:
        raise ValueError(f"snapshot {sid}：box 太小或寬高為 0：{raw!r}")
    return {"box_x": round(x1, 4), "box_y": round(y1, 4),
            "box_w": round(x2 - x1, 4), "box_h": round(y2 - y1, 4)}


def cmd_record(path: str) -> str:
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    # 判讀來源一律記「排程判讀」：結果會給現場看，不顯示也不保存模型名稱
    reviewer = REVIEWER
    results = data["results"]

    # 先全部驗證，再一次寫入：寫到一半才發現第 20 筆格式錯，前 19 筆已入庫，
    # 重跑時又會因唯一鍵撞在前 19 筆
    clean = []
    for r in results:
        sid = int(r["snapshot_id"])
        usable = _bool(r.get("usable", True), sid)
        hz = []
        for h in (r.get("hazards") or []) if usable else []:
            cat = h.get("category")
            if cat not in CATEGORIES:
                raise ValueError(f"snapshot {sid}：類別「{cat}」不在清單內 {CATEGORIES}")
            desc = (h.get("description") or "").strip()
            if not desc:
                raise ValueError(f"snapshot {sid}：危害缺 description")
            hz.append({"category": cat, "severity": _int(h.get("severity"), 1, 3, "severity"),
                       "description": desc, "location": (h.get("location") or "")[:128] or None,
                       "suggestion": (h.get("suggestion") or "").strip() or None,
                       **_box(h.get("box"), sid)})
        risk = None
        if usable:
            # 沒給或給 null 都以危害的最高嚴重度為準（get 的預設值擋不住 null）
            raw = r.get("risk_level")
            risk = _int(raw if raw is not None else max([h["severity"] for h in hz], default=0),
                        0, 3, "risk_level")
            if hz and risk == 0:
                risk = max(h["severity"] for h in hz)   # 列了危害卻說無風險：以最高嚴重度為準
        people = r.get("people_count")
        clean.append((sid, usable, r, hz, risk,
                      None if people is None else _int(people, 0, 999, "people_count")))

    saved = 0
    with SessionLocal() as s:
        # 同版本重判會覆蓋舊結果；但舊結果若已有項目被現場查核過，覆蓋會讓查核紀錄
        # 失去對象（資料庫外鍵也會擋），整批退回並說清楚，不寫到一半
        for sid, *_ in clean:
            old = (s.query(CctvHazardReview)
                   .filter_by(snapshot_id=sid, prompt_version=PROMPT_VERSION).first())
            if old is not None and (s.query(CctvHazardCheck)
                                    .join(CctvHazardFinding,
                                          CctvHazardFinding.id == CctvHazardCheck.cctv_finding_id)
                                    .filter(CctvHazardFinding.review_id == old.id).first()):
                raise ValueError(f"snapshot {sid} 已有項目經現場查核，不能覆蓋重判；"
                                 "請從結果 JSON 拿掉這一張再重送")
        ctx_cache = {}
        for sid, usable, r, hz, risk, people in clean:
            sn = s.get(CctvSnapshot, sid)
            if sn is None:
                raise ValueError(f"找不到 snapshot {sid}")
            old = (s.query(CctvHazardReview)
                   .filter_by(snapshot_id=sid, prompt_version=PROMPT_VERSION).first())
            if old is not None:                         # 同版本重判：以新結果取代
                s.query(CctvHazardFinding).filter_by(review_id=old.id).delete()
                s.delete(old)
                s.flush()
            d = sn.taken_at.date()
            if d not in ctx_cache:
                ctx_cache[d] = work_context(d)
            rv = CctvHazardReview(
                snapshot_id=sid, prompt_version=PROMPT_VERSION, reviewer=reviewer,
                reviewed_at=datetime.now(), usable=usable,
                scene=r.get("scene"), work_items=r.get("work_items"),
                people_count=people, risk_level=risk,
                work_context=ctx_cache[d], result_json=json.dumps(r, ensure_ascii=False))
            s.add(rv)
            s.flush()
            for h in hz:
                basis = "、".join(dict.fromkeys(m["basis"] for m in guide_of(h["category"]))) or None
                s.add(CctvHazardFinding(review_id=rv.id, basis=basis, **h))
            saved += 1
        s.commit()
    return f"已寫入 {saved} 筆判讀（規則 {PROMPT_VERSION}）"


# ---------------------------------------------------------------------------
# summary：當天摘要（排程回報用）
# ---------------------------------------------------------------------------
def cmd_summary(d: date) -> str:
    """與網頁同一規則：每張圖取最新一筆判讀（任何版本）。"""
    lo, hi = _day_range(d)
    with SessionLocal() as s:
        snaps = (s.query(CctvSnapshot)
                 .filter(CctvSnapshot.site_code == snap_site_code(),
                         CctvSnapshot.taken_at >= lo, CctvSnapshot.taken_at < hi)
                 .order_by(CctvSnapshot.taken_at, CctvSnapshot.camera).all())
        latest = {}
        if snaps:
            for rv in (s.query(CctvHazardReview)
                       .filter(CctvHazardReview.snapshot_id.in_([x.id for x in snaps]))
                       .order_by(CctvHazardReview.reviewed_at, CctvHazardReview.id)):
                latest[rv.snapshot_id] = rv
        fs_by = {}
        if latest:
            for f in (s.query(CctvHazardFinding)
                      .filter(CctvHazardFinding.review_id.in_([r.id for r in latest.values()]))
                      .order_by(CctvHazardFinding.severity.desc())):
                fs_by.setdefault(f.review_id, []).append(f)
        rows = [(sn, latest.get(sn.id), fs_by.get(latest[sn.id].id, []) if sn.id in latest else [])
                for sn in snaps]
    findings = [f for _, _, fs in rows for f in fs]
    lines = [f"{d} 監視器截圖 {len(rows)} 張，已判讀 {len(latest)} 張，危害 {len(findings)} 項"]
    by_cat = {}
    for f in findings:
        by_cat.setdefault(f.category, [0, 0])
        by_cat[f.category][0] += 1
        by_cat[f.category][1] = max(by_cat[f.category][1], f.severity)
    for cat, (n, sev) in sorted(by_cat.items(), key=lambda x: (-x[1][1], -x[1][0])):
        lines.append(f"  {cat}：{n} 項（最高 {SEVERITY[sev]}）")
    for sn, _, fs in rows:
        for f in fs:
            if f.severity >= 3:
                lines.append(f"  [高] {sn.taken_at:%H:%M} {sn.camera} {f.category}：{f.description}")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["pending", "record", "summary"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--limit", type=int, default=60)
    a = ap.parse_args()
    init_db()
    d = date.fromisoformat(a.date)
    if a.cmd == "pending":
        print(json.dumps(cmd_pending(d, a.limit), ensure_ascii=False, indent=1))
    elif a.cmd == "record":
        if not a.file:
            ap.error("record 需要結果 JSON 檔路徑")
        print(cmd_record(a.file))
    else:
        print(cmd_summary(d))


if __name__ == "__main__":
    main()
