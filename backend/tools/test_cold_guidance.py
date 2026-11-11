# -*- coding: utf-8 -*-
"""低溫提醒（app/cold_guidance.py）的門檻與「連續 24 小時」判斷測試。

門檻借自中央氣象署低溫特報燈號：黃 ≤10°C；橙 ≤6°C，或 ≤10°C 且連續 24 小時 ≤12°C；紅 連續 24 小時 ≤6°C。
不可四捨五入、讀數不足 20 小時不判「連續 24 小時」。純函式，不連資料庫、不讀設定檔。

用法（在 backend/onprem 目錄下）：python ../tools/test_cold_guidance.py
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))
os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"

from app.cold_guidance import cold_guidance, cold_level, wind_chill_c  # noqa: E402

NOW = datetime(2027, 1, 15, 7, 0)
RESULTS: list[tuple[bool, str]] = []


def check(ok, name):
    RESULTS.append((bool(ok), name))


def hist(hours: float, temp: float, step_min: int = 15):
    """從 NOW 往回 hours 小時、每 step_min 分鐘一筆、溫度固定。"""
    n = int(hours * 60 / step_min)
    return [(NOW - timedelta(minutes=step_min * i), temp) for i in range(n + 1)]


def lv(temp, history=()):
    g = cold_guidance(temp, history, now=NOW)
    return g["level"] if g else 0


def main() -> None:
    # 現值門檻（不可四捨五入）
    check(lv(10.1) == 0, "10.1°C：不冷，沒有卡片")
    check(lv(10.0) == 1, "10.0°C：黃（寒冷）")
    check(lv(6.1) == 1, "6.1°C、沒有 24 小時資料：黃")
    check(lv(6.0) == 2, "6.0°C：橙（非常寒冷）")
    check(lv(None) == 0 and cold_guidance(None) is None, "沒有氣溫：沒有卡片")
    check(lv(25) == 0, "25°C：沒有卡片")

    # 連續 24 小時
    check(lv(9, hist(24, 11.5)) == 2, "9°C 且 24 小時都在 12°C 以下：橙")
    check(lv(9, hist(24, 12.5)) == 1, "9°C 但 24 小時內有 12.5°C：黃")
    check(lv(5, hist(24, 5.5)) == 3, "24 小時都在 6°C 以下：紅")
    check(lv(5, hist(24, 6.5)) == 2, "5°C 但 24 小時內有 6.5°C：橙")
    check(lv(5, hist(10, 5.0)) == 2, "只有 10 小時讀數：不判連續 24 小時，依現值 5°C 為橙")
    check(lv(9, hist(10, 11.0)) == 1, "只有 10 小時讀數：不判 12°C 條件，依現值為黃")
    few = [(NOW - timedelta(hours=h), 5.0) for h in (0, 8, 16, 21)]
    check(lv(5, few) == 2, "涵蓋 21 小時但只有 4 筆：讀數不足，不判紅")
    old = hist(24, 5.0) + [(NOW - timedelta(hours=30), 15.0)]
    check(lv(5, old) == 3, "24 小時以前的高溫不算：紅")

    # 直接呼叫分級函式
    check(cold_level(9, 12.0) == 2 and cold_level(9, 12.1) == 1, "12°C 條件含等於、不含 12.1")
    check(cold_level(7, 6.0) == 3, "24 小時最高 6.0°C：紅")

    # 內容
    g = cold_guidance(5, hist(24, 5.5), now=NOW)
    check(g and g["name"] == "嚴寒（紅）" and len(g["focus"]) == 2 and g["max_24h"] == 5.5, "紅燈內容：名稱、兩條重點、24 小時最高")
    check(g and len(g["measures"]) == 8, "紅燈措施＝黃 4＋橙 2＋紅 2")
    check(g and "AI" not in "".join(g["measures"] + g["focus"]) and "測站參考值" not in g["name"], "措施文字不出現 AI")
    check("非氣象署特報" in (g or {}).get("basis", ""), "依據寫明是測站參考值、非氣象署特報")

    # 風寒溫度
    check(wind_chill_c(5, None) is None, "沒有風速：不算風寒")
    check(wind_chill_c(12, 10) is None, "12°C：超出公式適用範圍")
    check(wind_chill_c(5, 1.0) is None, "風速 3.6 km/h：低於 4.8 km/h 不適用")
    wc = wind_chill_c(5, 10)            # 36 km/h → 約 -0.1°C（國家氣象局對照表）
    check(wc is not None and -0.6 <= wc <= 0.4, f"5°C、10 m/s：風寒約 0°C（得 {wc}）")
    check(cold_guidance(5, (), 10, now=NOW)["wind_chill"] == wc, "有風速時卡片帶風寒溫度")

    for ok, name in RESULTS:
        print(("PASS " if ok else "FAIL ") + name)
    fails = sum(1 for ok, _ in RESULTS if not ok)
    print(f"summary: {len(RESULTS) - fails} pass, {fails} fail")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
