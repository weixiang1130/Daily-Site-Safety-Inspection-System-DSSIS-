"""監視器截圖的 AI 危害辨識——資料進出工具（判讀本身由 Claude 做）。

本機沒有 API 金鑰，判讀由 Claude 桌面版的排程任務執行：任務照
backend/tools/cctv_review_prompt.md 的步驟，用這支工具取得待判讀清單、
自己看圖、把結果寫成 JSON 再交回來入庫。這支工具只負責「資料」：
  - 哪些圖還沒判讀（以判讀規則版本區分，改版後舊圖可重跑）
  - 當天 LINE 出工回報摘要（判讀參考，也存進資料庫供日後重現）
  - 驗證判讀結果、由危害類別帶出法規依據（法條不讓模型自己寫，避免編造）
  - 產出每日 HTML 報告（圖＋判讀）

用法（在 backend/onprem 目錄下執行）
  python ../tools/cctv_review.py pending [--date 2026-11-05] [--limit 40]
  python ../tools/cctv_review.py record <結果.json>
  python ../tools/cctv_review.py report [--date 2026-11-05]
  python ../tools/cctv_review.py summary [--date 2026-11-05]
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
from datetime import date, datetime, time as dtime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ONPREM = os.path.join(os.path.dirname(HERE), "onprem")
sys.path.insert(0, ONPREM)

from app.envfile import env, load_env  # noqa: E402

load_env()

from app.db import (  # noqa: E402
    BASE_DIR, CctvHazardFinding, CctvHazardReview, CctvSnapshot, SessionLocal, WorkLog, init_db,
)
from app.work_hazards import GUIDE, guide_of  # noqa: E402

UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")

# 判讀規則版本：cctv_review_prompt.md 的判讀標準有實質修改時加一號。
# 同一張圖每個版本各判一次，舊版判讀保留，可比對改版前後的差異。
PROMPT_VERSION = "v2"    # v2：每項危害加畫面框 box（2026-11-05）
REVIEWER = "排程判讀"

# 危害類別＝工地看板與缺失統計共用的詞彙（work_hazards.GUIDE）＋「其他」。
# 不讓模型自創類別：自由文字的類別無法統計。
CATEGORIES = list(GUIDE.keys()) + ["其他"]
SEVERITY = {1: "低", 2: "中", 3: "高"}
RISK = {0: "無明顯危害", 1: "低", 2: "中", 3: "高"}


def site_code() -> str:
    return env("CCTV_SNAP_SITE") or env("PRIMARY_SITE_CODE") or "SITE"


def _day_range(d: date):
    return datetime.combine(d, dtime.min), datetime.combine(d + timedelta(days=1), dtime.min)


def work_context(d: date) -> str:
    """當天 LINE 出工回報摘要（本機 work_logs，收集程式每 15 分鐘更新）。

    只放判讀用得到的欄位：棟別、廠商、人數、工種、施作項目。
    出工＝當天投入的人力，不代表畫面當下在場（2026-10-30 檢討會）。
    """
    with SessionLocal() as s:
        rows = (s.query(WorkLog).filter(WorkLog.report_date == d)
                .order_by(WorkLog.building, WorkLog.vendor).all())
    lines = []
    for r in rows:
        if not r.headcount:
            continue
        parts = [r.building or "未註明棟別", r.vendor, f"{r.headcount}人"]
        if r.trade:
            parts.append(f"工種：{r.trade}")
        if r.tasks:
            parts.append(f"施作：{' '.join(r.tasks.split())[:120]}")
        lines.append("｜".join(parts))
    return "\n".join(lines) if lines else "（當天尚無出工回報）"


# ---------------------------------------------------------------------------
# pending：待判讀清單
# ---------------------------------------------------------------------------
def cmd_pending(d: date, limit: int) -> dict:
    lo, hi = _day_range(d)
    with SessionLocal() as s:
        reviewed = s.query(CctvHazardReview.snapshot_id).filter(
            CctvHazardReview.prompt_version == PROMPT_VERSION)
        snaps = (s.query(CctvSnapshot)
                 .filter(CctvSnapshot.site_code == site_code(),
                         CctvSnapshot.taken_at >= lo, CctvSnapshot.taken_at < hi,
                         ~CctvSnapshot.id.in_(reviewed))
                 .order_by(CctvSnapshot.taken_at, CctvSnapshot.camera)
                 .limit(limit).all())
    items = []
    for sn in snaps:
        path = os.path.normpath(os.path.join(UPLOAD_DIR, sn.file_path))
        if not os.path.exists(path):
            continue                                    # 檔案已依保留天數刪除
        items.append({"snapshot_id": sn.id, "camera": sn.camera, "camera_label": sn.camera_label,
                      "taken_at": sn.taken_at.strftime("%Y-%m-%d %H:%M:%S"), "image_path": path})
    return {
        "date": d.isoformat(), "site_code": site_code(), "prompt_version": PROMPT_VERSION,
        "categories": CATEGORIES,
        "category_guide": {k: [m["text"] for m in v] for k, v in GUIDE.items()},
        "work_context": work_context(d),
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
        usable = bool(r.get("usable", True))
        hz = []
        for h in r.get("hazards") or []:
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
        risk = _int(r.get("risk_level", max([h["severity"] for h in hz], default=0)), 0, 3, "risk_level")
        if hz and risk == 0:
            risk = max(h["severity"] for h in hz)       # 列了危害卻說無風險：以最高嚴重度為準
        clean.append((sid, usable, r, hz, risk))

    saved = 0
    with SessionLocal() as s:
        ctx_cache = {}
        for sid, usable, r, hz, risk in clean:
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
                people_count=(None if r.get("people_count") is None
                              else _int(r["people_count"], 0, 999, "people_count")),
                risk_level=risk if usable else None,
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
# summary／report
# ---------------------------------------------------------------------------
def _day_rows(d: date):
    lo, hi = _day_range(d)
    with SessionLocal() as s:
        snaps = (s.query(CctvSnapshot)
                 .filter(CctvSnapshot.site_code == site_code(),
                         CctvSnapshot.taken_at >= lo, CctvSnapshot.taken_at < hi)
                 .order_by(CctvSnapshot.taken_at, CctvSnapshot.camera).all())
        out = []
        for sn in snaps:
            rv = (s.query(CctvHazardReview)
                  .filter_by(snapshot_id=sn.id, prompt_version=PROMPT_VERSION).first())
            fs = (s.query(CctvHazardFinding).filter_by(review_id=rv.id)
                  .order_by(CctvHazardFinding.severity.desc()).all()) if rv else []
            out.append((sn, rv, fs))
    return out


def cmd_summary(d: date) -> str:
    rows = _day_rows(d)
    reviewed = [r for r in rows if r[1]]
    findings = [f for _, _, fs in rows for f in fs]
    lines = [f"{d} 監視器截圖 {len(rows)} 張，已判讀 {len(reviewed)} 張，危害 {len(findings)} 項"]
    by_cat = {}
    for f in findings:
        by_cat.setdefault(f.category, [0, 0])
        by_cat[f.category][0] += 1
        by_cat[f.category][1] = max(by_cat[f.category][1], f.severity)
    for cat, (n, sev) in sorted(by_cat.items(), key=lambda x: (-x[1][1], -x[1][0])):
        lines.append(f"  {cat}：{n} 項（最高 {SEVERITY[sev]}）")
    high = [(sn, f) for sn, _, fs in rows for f in fs if f.severity >= 3]
    for sn, f in high:
        lines.append(f"  [高] {sn.taken_at:%H:%M} {sn.camera} {f.category}：{f.description}")
    return "\n".join(lines)


_CSS = """
body{font-family:"Noto Sans TC","Microsoft JhengHei",sans-serif;margin:24px;color:#222;background:#fafafa}
h1{font-size:22px} .meta{color:#666;font-size:13px}
.card{background:#fff;border:1px solid #ddd;border-radius:8px;margin:16px 0;display:flex;gap:16px;padding:12px}
.card img{width:520px;max-width:45vw;border-radius:4px;cursor:zoom-in}
.info{flex:1;font-size:14px;line-height:1.6}
.r0{border-left:6px solid #9e9e9e}.r1{border-left:6px solid #4caf50}
.r2{border-left:6px solid #ff9800}.r3{border-left:6px solid #e53935}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;color:#fff;margin-right:6px}
.s1{background:#4caf50}.s2{background:#ff9800}.s3{background:#e53935}
li{margin-bottom:6px} .basis{color:#666;font-size:12px}
pre{white-space:pre-wrap;background:#f3f3f3;padding:8px;font-size:12px}
@media(max-width:900px){.card{flex-direction:column}.card img{width:100%;max-width:100%}}
"""


def cmd_report(d: date) -> str:
    rows = _day_rows(d)
    out_dir = os.path.join(UPLOAD_DIR, "cctv", site_code(), d.isoformat())
    os.makedirs(out_dir, exist_ok=True)
    e = html.escape
    parts = [f"<!doctype html><meta charset='utf-8'><title>{d} 監視器危害辨識</title>",
             f"<style>{_CSS}</style>",
             f"<h1>{d} 監視器危害辨識（{e(site_code())}）</h1>",
             f"<p class='meta'>初判結果，供安衛人員複核；非缺失紀錄。判讀規則 {PROMPT_VERSION}。</p>",
             f"<pre>{e(cmd_summary(d))}</pre>",
             f"<details><summary>當天出工回報</summary><pre>{e(work_context(d))}</pre></details>"]
    for sn, rv, fs in rows:
        img = os.path.relpath(os.path.join(UPLOAD_DIR, sn.file_path), out_dir).replace("\\", "/")
        risk = rv.risk_level if rv and rv.risk_level is not None else 0
        parts.append(f"<div class='card r{risk if rv else 0}'>")
        parts.append(f"<a href='{e(img)}' target='_blank'><img src='{e(img)}' loading='lazy'></a>")
        parts.append("<div class='info'>")
        label = f"（{e(sn.camera_label)}）" if sn.camera_label else ""
        parts.append(f"<b>{sn.taken_at:%H:%M:%S}　畫面 {e(sn.camera)}{label}</b><br>")
        if not rv:
            parts.append("<i>尚未判讀</i>")
        elif not rv.usable:
            parts.append(f"<i>畫面無法判讀：{e(rv.scene or '')}</i>")
        else:
            parts.append(f"風險：<b>{RISK.get(risk, '?')}</b>　人數：{rv.people_count if rv.people_count is not None else '?'}<br>")
            parts.append(f"畫面：{e(rv.scene or '')}<br>推定工項：{e(rv.work_items or '')}")
            if fs:
                parts.append("<ul>")
                for f in fs:
                    loc = f"〔{e(f.location)}〕" if f.location else ""
                    sug = f"<br>建議：{e(f.suggestion)}" if f.suggestion else ""
                    bas = f"<br><span class='basis'>依據：{e(f.basis)}</span>" if f.basis else ""
                    parts.append(f"<li><span class='tag s{f.severity}'>{SEVERITY[f.severity]}</span>"
                                 f"<b>{e(f.category)}</b>{loc} {e(f.description)}{sug}{bas}</li>")
                parts.append("</ul>")
            else:
                parts.append("<p>未見明顯危害。</p>")
        parts.append("</div></div>")
    path = os.path.join(out_dir, "report.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["pending", "record", "report", "summary"])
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
    elif a.cmd == "report":
        print(cmd_report(d))
    else:
        print(cmd_summary(d))


if __name__ == "__main__":
    main()
