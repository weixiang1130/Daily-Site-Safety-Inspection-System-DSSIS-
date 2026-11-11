"""時間邊界測試：半夜、午休、下班、月底跨月、跨年、閏年、週六日。

為什麼：開發時都在白天、月中測，上線後才遇到「跨年那天日期少一年」「午休拍到空場」這類錯。
資訊處交接測試須知 §3.7。只測純函式（固定的「現在時間」），不連資料庫、不讀正式設定檔。

用法（在 backend/onprem 目錄下）：python ../tools/test_time_edges.py
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, time as dtime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))
os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"          # 不讀 .env.onprem：結果不受各機器設定影響
os.environ.update({"CCTV_SNAP_HOURS": "07:30-17:00", "CCTV_SNAP_BREAK": "12:00-13:00",
                   "CCTV_SNAP_PER_DAY": "6", "CCTV_SNAP_WEEKDAYS": "1-6",
                   "SECRET_KEY": "time-edge-test", "PRIMARY_SITE_CODE": "T01"})

from collectors import cctv_snapshot as snap  # noqa: E402
from collectors.worklog import parse_report_date  # noqa: E402
from app.cctv_review_core import _day_range  # noqa: E402
from app.db import Finding  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok: bool, name: str) -> None:
    RESULTS.append((bool(ok), name))


# ---------------------------------------------------------------- 監視器截圖時段
def t_cctv() -> None:
    sat, sun = date(2026, 11, 14), date(2026, 11, 15)
    check(snap.plan(sun) == [], "截圖：週日不拍")
    for d, label in ((sat, "週六"), (date(2026, 11, 30), "月底"), (date(2026, 12, 31), "跨年前一天"),
                     (date(2027, 1, 1), "元旦（週五，照週間規則拍）"), (date(2028, 2, 29), "閏日")):
        slots = snap.plan(d)
        ok = len(slots) == 6 and all(s.date() == d for s in slots)
        inside = all(snap.in_window(s) for s in slots)
        tail_ok = all(not (dtime(11, 50) <= s.time() < dtime(13, 0)) and s.time() < dtime(16, 50) for s in slots)
        check(ok and inside and tail_ok and slots == sorted(slots), f"截圖：{label} 6 個時點都在上班時段、避開午休與下班前最後一個間隔")
        check(snap.plan(d) == slots, f"截圖：{label} 同一天時點固定（重跑不變）")
    check(snap.plan(sat) != snap.plan(date(2026, 11, 21)), "截圖：不同天時點不同")
    edges = {(0, 0): False, (7, 29): False, (7, 30): True, (11, 59): True, (12, 0): False,
             (12, 59): False, (13, 0): True, (16, 59): True, (17, 0): False, (23, 59): False}
    bad = [f"{h:02d}:{m:02d}" for (h, m), want in edges.items()
           if snap.in_window(datetime(2026, 11, 30, h, m)) != want]
    check(not bad, "截圖：可拍時段邊界（半夜、7:30、午休 12:00–13:00、17:00）" + (f" 錯在 {bad}" if bad else ""))


# ---------------------------------------------------------------- 出工回報日期
def t_worklog() -> None:
    cases = [
        ("115/12/31 出工回報", date(2027, 1, 1), date(2026, 12, 31), "民國年跨年"),
        ("12/31 出工回報", date(2027, 1, 1), date(2026, 12, 31), "沒寫年：1/1 收到 12/31 是去年"),
        ("1/1 出工回報", date(2026, 12, 31), date(2027, 1, 1), "沒寫年：12/31 收到 1/1 是明年"),
        ("2/29 出工回報", date(2028, 3, 1), date(2028, 2, 29), "沒寫年：閏日"),
        ("117/2/29 出工回報", date(2028, 3, 1), date(2028, 2, 29), "民國年閏日"),
        ("11/30 出工回報", date(2026, 12, 1), date(2026, 11, 30), "沒寫年：跨月"),
    ]
    for text, recv, want, label in cases:
        got = parse_report_date(text, recv)
        check(got == want, f"出工日期：{label}（得 {got}）")
    got = parse_report_date("115/2/30 出工回報", date(2026, 3, 1))
    check(got is not None and got <= date(2026, 3, 1), f"出工日期：不存在的日期不當掉、退回接收日附近（得 {got}）")


# ---------------------------------------------------------------- 缺失逾期
def t_overdue() -> None:
    today = date.today()

    def f(due, status="open", action="scheduled"):
        return Finding(status=status, action_type=action, due_date=due)
    check(not f(today).is_overdue, "逾期：期限當天不算逾期")
    check(f(today - timedelta(days=1)).is_overdue, "逾期：期限前一天（跨日後）算逾期")
    check(not f(today - timedelta(days=30), status="verified").is_overdue, "逾期：已複驗不算")
    check(not f(today - timedelta(days=30), action="onsite").is_overdue, "逾期：立即改善不算")
    check(not f(None).is_overdue, "逾期：沒有期限不算")


# ---------------------------------------------------------------- 日區間、趨勢
def t_ranges() -> None:
    for d in (date(2026, 11, 30), date(2026, 12, 31), date(2028, 2, 28), date(2028, 2, 29)):
        lo, hi = _day_range(d)
        check(lo == datetime.combine(d, dtime.min) and hi == datetime.combine(d + timedelta(days=1), dtime.min)
              and (hi - lo) == timedelta(days=1), f"判讀日區間：{d} 跨日正確")
    # 首頁近 14 日趨勢：跨年時 14 個日期連續、最後一天是今天
    from app.main import finding_breakdown
    tr = finding_breakdown([], date(2027, 1, 3))["trend"]
    days = [r["date"] for r in tr]
    check(len(days) == 14 and days[0] == "2026-12-21" and days[-1] == "2027-01-03",
          f"首頁趨勢：跨年 14 天（{days[0]}～{days[-1]}）")


def main() -> None:
    for fn in (t_cctv, t_worklog, t_overdue, t_ranges):
        try:
            fn()
        except Exception as e:                       # noqa: BLE001
            check(False, f"{fn.__name__} 例外：{type(e).__name__}: {e}")
    for ok, name in RESULTS:
        print(("PASS " if ok else "FAIL ") + name)
    fails = sum(1 for ok, _ in RESULTS if not ok)
    print(f"summary: {len(RESULTS) - fails} pass, {fails} fail")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
