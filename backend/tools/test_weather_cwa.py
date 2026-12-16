# -*- coding: utf-8 -*-
"""氣象署鄰近測站（collectors/weather_cwa.py）的解析、防呆與寫入測試。

不連氣象署、不讀正式設定檔。解析與防呆是純函式；寫入與看板標示連測試資料庫 SafetyOps_Test
（只動 device_id 為 cwa-TEST1 的列，跑完刪掉）。

用法（在 backend/onprem 目錄下）：python ../tools/test_weather_cwa.py
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))
os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"
os.environ["MSSQL_DATABASE"] = "SafetyOps_Test"
for k in [k for k in os.environ if k.startswith("CWA_")]:
    del os.environ[k]

from collectors import weather_cwa as wc  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok, name):
    RESULTS.append((bool(ok), name))


NOW = datetime.now().replace(minute=0, second=0, microsecond=0)


def station(sid="TEST1", name="測試", at=None, **we):
    base = {"AirTemperature": 31.5, "RelativeHumidity": 70, "WindSpeed": 2.3,
            "GustInfo": {"PeakGustSpeed": 6.1, "Occurred_at": {"DateTime": "x"}},
            "Now": {"Precipitation": 0.5}, "Weather": "-99"}
    base.update(we)
    return {"StationName": name, "StationId": sid,
            "ObsTime": {"DateTime": (at or NOW).strftime("%Y-%m-%dT%H:%M:%S+08:00")},
            "WeatherElement": base}


def payload(*sts):
    return {"success": "true", "records": {"Station": list(sts)}}


# ---- 解析 ----
p = wc.parse(payload(station()))
check(len(p) == 1 and p[0]["station_id"] == "TEST1" and p[0]["at"] == NOW and p[0]["at"].tzinfo is None,
      "解析：站號、時間（去掉時區，台灣當地時間）")
check(p[0]["metrics"] == {"temperature": 31.5, "humidity": 70, "wind_speed": 2.3, "wind_gust": 6.1, "rain_today": 0.5},
      "解析：溫度、濕度、風速、陣風、今日雨量")
m = wc.parse(payload(station(AirTemperature=-99, WindSpeed="-99", GustInfo={"PeakGustSpeed": -99.0},
                             Now={"Precipitation": "X"})))[0]["metrics"]
check(m == {"humidity": 70}, "缺測：-99、字串 -99、X 都當沒有")
m = wc.parse(payload(station(RelativeHumidity=-99)))[0]["metrics"]
check("temperature" not in m and "humidity" not in m and m.get("wind_speed") == 2.3, "濕度缺測：溫度也不採用（熱指數要兩個一起）")
m = wc.parse(payload(station(AirTemperature=88, WindSpeed=500)))[0]["metrics"]
check("temperature" not in m and "wind_speed" not in m, "超出合理範圍的故障值丟掉")
check(wc.parse({"records": {"Station": [{"StationId": "A"}, {"ObsTime": {"DateTime": "bad"}}]}}) == []
      and wc.parse({}) == [] and wc.parse({"records": None}) == [], "看不懂的測站與空回應不會爆")

# ---- 推導 ----
rows = wc.rows_for(wc.parse(payload(station()))[0])
by = {r["metric"]: r["value"] for r in rows}
check("heat_index" in by and by["heat_index"] > 31.5 and "hazard_level" in by, "依溫濕度推算熱指數與危害等級")
check(all(r["at"] == NOW for r in rows), "推導值沿用觀測時間")

# ---- 設定 ----
check(not wc.configured() and wc.poll_once().startswith("未設定"), "沒設定：跳過、不連網")
os.environ["CWA_API_KEY"] = "KEY-SECRET-123"
os.environ["CWA_STATIONS"] = '["TEST1"]'
try:
    wc.stations()
    check(False, "CWA_STATIONS 格式錯要丟錯")
except ValueError:
    check(True, "CWA_STATIONS 格式錯要丟錯")
os.environ["CWA_STATIONS"] = '{"TEST1":"E2E-CWA"}'

# ---- 連線錯誤訊息不帶授權碼 ----
import requests  # noqa: E402

real_get = requests.Session.get


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b = code, body

    def json(self):
        if self._b is None:
            raise ValueError
        return self._b


def fake_get(code=200, body=None, exc=None):
    def g(self, url, params=None, timeout=None):
        fake_get.last = (url, params)
        if exc:
            raise exc(f"boom {url}?Authorization={params['Authorization']}")
        return Resp(code, body)
    return g


for code, exc, want in ((401, None, "授權碼"), (500, None, "500"), (200, None, "不是 JSON"),
                        (0, requests.ConnectionError, "連不到")):
    requests.Session.get = fake_get(code, None, exc)
    try:
        wc.fetch(["TEST1"])
        check(False, f"錯誤 {want}：應丟錯")
    except RuntimeError as e:
        check(want in str(e) and "KEY-SECRET" not in str(e), f"錯誤訊息（{want}）不帶授權碼")
requests.Session.get = fake_get(200, payload(station()))
wc.fetch(["TEST1", "X2"])
check(fake_get.last[1]["StationId"] == "TEST1,X2" and fake_get.last[0].endswith("/O-A0001-001"),
      "一次查多站、用逐時資料集")

# ---- 試算不寫入 ----
out = wc.poll_once(dry_run=True)
check(out.startswith("[試算，未寫入]") and "temperature=31.5" in out, "試算：印出讀值、不寫入")
requests.Session.get = fake_get(200, payload())
check("查無測站" in wc.poll_once(dry_run=True), "站號查不到：提示查無測站")

# ---- 寫入測試資料庫＋看板標示 ----
try:
    from app.db import DeviceReading, SessionLocal, Site, init_db
    init_db()
    with SessionLocal() as db:
        db.query(DeviceReading).filter(DeviceReading.device_id == "cwa-TEST1").delete()
        if not db.query(Site).filter(Site.code == "E2E-CWA").first():
            db.add(Site(code="E2E-CWA", name="測試氣象參考工地", active=False, sort_order=999))
        db.commit()
    requests.Session.get = fake_get(200, payload(station()))
    first = wc.poll_once()
    again = wc.poll_once()
    check("寫入 7 筆" in first and "寫入 0 筆" in again and "略過 7 筆" in again,
          f"寫入一次、同一時間點不重複寫（{first}／{again}）")
    later = station(at=NOW + timedelta(hours=1), AirTemperature=29.0)
    requests.Session.get = fake_get(200, payload(later))
    check("寫入 7 筆" in wc.poll_once(), "下一個整點有新值才寫")
    from app.main import environment_snapshot
    with SessionLocal() as db:
        env = [s for s in environment_snapshot(db) if s["device_id"] == "cwa-TEST1"]
    check(env and env[0]["reference"] == "氣象署測試站" and env[0]["site_code"] == "E2E-CWA"
          and env[0]["metrics"]["temperature"] == 29.0 and env[0]["metrics"]["wind_speed"] == 2.3,
          "看板環境資料：標出「氣象署○○站」、取最新值")
    check(env and env[0]["levels"].get("wind_speed", 0) == 0 and env[0]["levels"].get("wind_gust", 0) == 0,
          "風速、陣風不分級（只顯示）")
finally:
    requests.Session.get = real_get
    try:
        with SessionLocal() as db:
            db.query(DeviceReading).filter(DeviceReading.device_id == "cwa-TEST1").delete()
            db.commit()
    except Exception:  # noqa: BLE001
        pass

bad = [n for ok, n in RESULTS if not ok]
for ok, n in RESULTS:
    print(("PASS " if ok else "FAIL ") + n)
print(f"summary: {len(RESULTS) - len(bad)} pass, {len(bad)} fail")
sys.exit(1 if bad else 0)
