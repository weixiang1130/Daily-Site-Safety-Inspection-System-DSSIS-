"""低溫提醒：工地測站氣溫偏低時的分級與建議措施（地端版）。

為什麼要有
----------
看板原本只有熱危害。職業安全衛生法第 6 條第 1 項把「高溫、低溫」並列為雇主應防止的危害，
寒流時工地的風險不只是冷：高處、鋼構、外架有風，體感遠低於氣溫；寒冷誘發心血管疾病；
手凍僵握力下降、加上結霜濕滑，墜落與滾落風險升高。

分級依據（**參考值，不是法定分級**）
----------------------------------
職安法規沒有像《高氣溫作業熱危害預防指引》那樣的低溫分級。門檻借用中央氣象署
「低溫特報」燈號（平地氣溫；2026-11 查證）：
  黃（寒冷）     ：最低氣溫 10°C 以下
  橙（非常寒冷） ：最低氣溫 6°C 以下，或 10°C 以下且連續 24 小時 12°C 以下
  紅（嚴寒）     ：連續 24 小時 6°C 以下
氣象署的燈號是對「平地最低氣溫」的預報；這裡套在工地測站的實測值上，所以牆上一律寫
「測站參考值」，不冒充氣象署特報。門檻不可四捨五入（10.0 是黃、10.1 不是）。

「連續 24 小時」要有足夠的讀數才判：近 24 小時最早一筆要早於 20 小時前、且至少 12 筆，
否則只依現值判（測站斷線一整晚時，不能拿剩下幾筆就說「整天都很冷」）。

風寒（體感）溫度
----------------
測站有風速（wind_speed，m/s）時才算，用國際通用的風寒指數公式（美國國家氣象局／加拿大
環境部 2001 年版）：氣溫 10°C 以下、風速 4.8 km/h 以上才適用。目前的測站沒有風速，
這一欄就不出現；措施裡的強風提醒照列，由現場判斷。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Iterable, List, Optional, Tuple

YELLOW, ORANGE, RED = 10.0, 6.0, 6.0          # °C
ORANGE_24H_MAX = 12.0                         # 橙燈的另一個條件：連續 24 小時都在 12°C 以下
MIN_SPAN = timedelta(hours=20)                # 「連續 24 小時」最少要涵蓋的時間
MIN_POINTS = 12

_NAME = {1: "寒冷（黃）", 2: "非常寒冷（橙）", 3: "嚴寒（紅）"}
_PRINCIPLE = {
    1: "氣溫偏低：注意保暖、熱飲與濕滑，高風險勞工作業前確認健康狀況",
    2: "持續低溫：調整作業時段、縮短連續戶外作業，強風時暫停高處與吊裝",
    3: "嚴寒：減少非必要戶外作業，指派專人巡視失溫徵兆，必要時由主管評估停工",
}
# 各級都要做的（牆上取冒號前當標題、第一個逗號前當內容）
_BASE = [
    "保暖防風：提醒勞工穿著保暖、防風衣物，手套維持手部握力",
    "熱飲與休息處：休息處所保暖並提供熱飲，避免久站風口",
    "濕滑結霜：作業前檢查地面、施工架踏板、鋼構面，有濕滑或結霜先處理",
    "高風險勞工：高血壓、心血管疾病等勞工作業前確認健康，胸悶、頭暈立即停止作業",
]
_LEVEL2 = [
    "調整時段：避開清晨與夜間最低溫時段，縮短連續戶外作業、增加輪替",
    "強風高處：高處、吊裝、外架作業加強風況確認，強風時暫停作業",
]
_LEVEL3 = [
    "減少戶外：減少非必要戶外作業，必要時由主管評估停工",
    "失溫徵兆：指派專人巡視，留意顫抖、意識混亂、動作不協調",
]
_ADDED = {1: _BASE, 2: _LEVEL2, 3: _LEVEL3}
# 牆面卡片只放得下兩條：各級最要緊的
_FOCUS = {1: [_BASE[0], _BASE[2]], 2: [_LEVEL2[1], _LEVEL2[0]], 3: [_LEVEL3[0], _LEVEL3[1]]}

BASIS = ("參考中央氣象署低溫特報燈號門檻（平地氣溫）；職業安全衛生法第6條（防止低溫引起之危害）。"
         "本數值為工地固定測站的即時參考值，非氣象署特報；高處與迎風處體感更低。")


def wind_chill_c(temp_c: Optional[float], wind_ms: Optional[float]) -> Optional[float]:
    """風寒溫度（°C）。不在公式適用範圍（氣溫 > 10°C 或風速 < 4.8 km/h）回 None。"""
    if temp_c is None or wind_ms is None:
        return None
    v = wind_ms * 3.6
    if temp_c > 10 or v < 4.8:
        return None
    p = v ** 0.16
    return round(13.12 + 0.6215 * temp_c - 11.37 * p + 0.3965 * temp_c * p, 1)


def _span_max(history: Iterable[Tuple[datetime, float]], now: datetime) -> Optional[float]:
    """近 24 小時的最高氣溫；讀數涵蓋不足時回 None（不判「連續 24 小時」的條件）。"""
    pts = [(t, v) for t, v in history if v is not None and now - timedelta(hours=24) <= t <= now]
    if len(pts) < MIN_POINTS or now - min(t for t, _ in pts) < MIN_SPAN:
        return None
    return max(v for _, v in pts)


def cold_level(temp_c: Optional[float], max_24h: Optional[float]) -> int:
    """0 不冷｜1 黃｜2 橙｜3 紅。max_24h 為 None 時只依現值判。"""
    if temp_c is None:
        return 0
    if max_24h is not None and max_24h <= RED:
        return 3
    if temp_c <= ORANGE or (temp_c <= YELLOW and max_24h is not None and max_24h <= ORANGE_24H_MAX):
        return 2
    return 1 if temp_c <= YELLOW else 0


def cold_guidance(temp_c, history: Iterable[Tuple[datetime, float]] = (),
                  wind_ms=None, now: Optional[datetime] = None) -> Optional[dict]:
    """測站氣溫 → 低溫提醒。不冷（> 10°C）或沒有氣溫回 None，牆上就不出現這張卡。"""
    if temp_c is None:
        return None
    now = now or datetime.now()
    max_24h = _span_max(history, now)
    level = cold_level(float(temp_c), max_24h)
    if level == 0:
        return None
    measures: List[str] = []
    for i in range(1, level + 1):
        measures.extend(_ADDED[i])
    return {
        "level": level,
        "name": _NAME[level],
        "value": float(temp_c),
        "unit": "°C",
        "max_24h": max_24h,
        "wind_chill": wind_chill_c(float(temp_c), wind_ms),
        "principle": _PRINCIPLE[level],
        "measures": measures,
        "focus": _FOCUS[level],
        "basis": BASIS,
    }
