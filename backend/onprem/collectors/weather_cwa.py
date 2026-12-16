"""中央氣象署開放資料的鄰近測站當工地的「參考氣象」（2026-12-16，給還沒有自己微型氣象站的工務所）。

工地自己的微型氣象站（collectors/weather.py）量的是工地現場；這支取的是氣象署幾公里內的測站，
所以只拿來看「熱不熱、濕不濕、風大不大、有沒有下雨」：
  - 寫成跟微型氣象站一樣的環境資料（device_type env），看板的溫濕度、熱指數、低溫提醒直接可用
  - 來源記在 raw_payload（source＝cwa、測站名稱），看板依此標「參考：氣象署○○站」，不冒充工地實測
  - 粉塵、噪音氣象署沒有，也不能用別處代替：那是工地本身排放、要在工地周界量
  - 風速只顯示、不分級：吊掛停止作業看的是作業現場的瞬間風速，幾公里外的數值不能當判定依據

資料集 O-A0001-001（氣象觀測站－全測站逐時氣象資料）：自動站與有人站都有，每小時一筆。
缺測值是 -99（有時是字串），一律當作沒有。

設定（.env.onprem）：
    CWA_API_KEY      氣象署開放資料平台的會員授權碼（使用者自己申請、自己填，不進版控、不印出）
    CWA_STATIONS     站號對應工地代碼的 JSON，例如 {"C0XXX0":"BD10"}；站號查 https://hdps.cwa.gov.tw/static/state.html
    CWA_API_URL      （選用）預設 https://opendata.cwa.gov.tw

由微型氣象站的排程（SafetyOps-Weather，每 15 分鐘）順帶執行，不必另開排程；
資料每小時才更新一次，已寫過的時間點自動略過。主機要能連外網（opendata.cwa.gov.tw:443）。

手動：python -m collectors.weather_cwa            # 跑一輪並寫入
      python -m collectors.weather_cwa --dry-run  # 只讀不寫，印出讀到的值
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime
from typing import Dict, List, Optional

from .config import env, load_env, log

TIMEOUT = 30
DATASET = "O-A0001-001"
VENDOR = "cwa"

# 讀進來的合理範圍；超出的當故障值丟掉（溫濕度與微型氣象站同一套）
VALID = {
    "temperature": (-10, 60), "humidity": (1, 100),
    "wind_speed": (0, 80), "wind_gust": (0, 100), "rain_today": (0, 2000),
}


def configured() -> bool:
    return bool(env("CWA_API_KEY") and env("CWA_STATIONS"))


def stations() -> Dict[str, str]:
    """站號 → 工地代碼。格式錯丟 ValueError（不要默默當沒設定）。"""
    raw = env("CWA_STATIONS")
    if not raw:
        return {}
    m = json.loads(raw)
    if not isinstance(m, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in m.items()):
        raise ValueError('CWA_STATIONS 要是 {"站號":"工地代碼"} 的 JSON')
    return {k.strip(): v.strip() for k, v in m.items() if k.strip() and v.strip()}


def _num(v) -> Optional[float]:
    """數值或 None：缺測（-99、-999、"X"、空白）一律 None。"""
    if isinstance(v, dict):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x) or x <= -90:
        return None
    return x


def _get(d, *path):
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def parse(payload: dict) -> List[dict]:
    """API 回應 → [{station_id, name, at, metrics:{...}}]。看不懂的測站略過。"""
    out = []
    for st in _get(payload, "records", "Station") or []:
        sid = str(st.get("StationId") or "").strip()
        when = _get(st, "ObsTime", "DateTime")
        if not sid or not when:
            continue
        try:
            at = datetime.fromisoformat(str(when))
        except ValueError:
            continue
        at = at.replace(tzinfo=None)              # 資料庫存台灣當地時間，不帶時區（同其他收集程式）
        we = st.get("WeatherElement") or {}
        raw = {
            "temperature": _num(we.get("AirTemperature")),
            "humidity": _num(we.get("RelativeHumidity")),
            "wind_speed": _num(we.get("WindSpeed")),
            "wind_gust": _num(_get(we, "GustInfo", "PeakGustSpeed")),
            "rain_today": _num(_get(we, "Now", "Precipitation")),
        }
        metrics = {k: v for k, v in raw.items()
                   if v is not None and VALID[k][0] <= v <= VALID[k][1]}
        # 濕度壞了，溫度也不可信（熱指數要兩個一起算）——同微型氣象站的規則
        if "humidity" not in metrics:
            metrics.pop("temperature", None)
        out.append({"station_id": sid, "name": str(st.get("StationName") or sid), "at": at, "metrics": metrics})
    return out


def fetch(ids: List[str]) -> dict:
    """叫一次 API 拿這些站。錯誤訊息不帶網址（授權碼在網址參數裡）。"""
    import requests
    base = (env("CWA_API_URL") or "https://opendata.cwa.gov.tw").rstrip("/")
    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(f"{base}/api/v1/rest/datastore/{DATASET}",
                  params={"Authorization": env("CWA_API_KEY"), "StationId": ",".join(ids), "format": "JSON"},
                  timeout=TIMEOUT)
    except requests.RequestException as e:
        raise RuntimeError(f"連不到氣象署開放資料（{type(e).__name__}）") from None
    if r.status_code == 401:
        raise RuntimeError("氣象署授權碼不對或已失效（401），請確認 CWA_API_KEY")
    if r.status_code != 200:
        raise RuntimeError(f"氣象署回應 {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError("氣象署回應不是 JSON") from None


def rows_for(st: dict) -> List[dict]:
    """一個測站一個時間點要寫的讀值（含依溫濕度推算的熱指數與危害等級）。"""
    from .weather import derive_metrics
    base = [{"metric": k, "value": round(v, 2), "at": st["at"]} for k, v in st["metrics"].items()]
    return base + derive_metrics(base)


def poll_once(dry_run: bool = False) -> str:
    if not configured():
        return "未設定 CWA_API_KEY／CWA_STATIONS，已跳過"
    smap = stations()
    if not smap:
        return "CWA_STATIONS 沒有測站，已跳過"
    got = parse(fetch(sorted(smap)))
    missing = sorted(set(smap) - {g["station_id"] for g in got})
    if dry_run:
        lines = [f"{g['name']}（{g['station_id']}）{g['at']:%m/%d %H:%M} "
                 + "、".join(f"{k}={v}" for k, v in g["metrics"].items()) for g in got]
        return "[試算，未寫入] " + ("；".join(lines) or "沒有讀到資料") + (f"；查無測站 {missing}" if missing else "")

    from app.db import DeviceReading, SessionLocal, Site
    inserted = skipped = 0
    with SessionLocal() as db:
        site_ids = {s.code: s.id for s in db.query(Site).all()}
        for g in got:
            code = smap.get(g["station_id"])
            dev = f"cwa-{g['station_id']}"
            payload = json.dumps({"station": g["name"], "source": VENDOR, "station_id": g["station_id"]},
                                 ensure_ascii=False)
            for r in rows_for(g):
                last = (db.query(DeviceReading.reading_at)
                        .filter(DeviceReading.device_id == dev, DeviceReading.metric == r["metric"])
                        .order_by(DeviceReading.reading_at.desc()).first())
                if last and last[0] and last[0] >= r["at"]:
                    skipped += 1
                    continue
                db.add(DeviceReading(
                    site_id=site_ids.get(code), site_code=code, vendor_code=VENDOR, device_type="env",
                    device_id=dev, metric=r["metric"], value_num=r["value"], reading_at=r["at"],
                    raw_payload=payload))
                inserted += 1
        db.commit()
    names = "、".join(f"{g['name']}→{smap.get(g['station_id'])}" for g in got)
    return (f"氣象署測站 {names or '無'}：寫入 {inserted} 筆、略過 {skipped} 筆（已是最新）"
            + (f"；查無測站 {missing}" if missing else ""))


def main() -> None:
    load_env()
    try:
        log(poll_once(dry_run="--dry-run" in sys.argv))
    except Exception as e:                              # noqa: BLE001
        log(f"氣象署測站本輪失敗：{e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
