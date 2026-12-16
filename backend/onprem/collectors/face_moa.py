"""門禁刷臉人數收集程式：mOA 雲考勤（企業內網版）的門禁紀錄。

為什麼有這一支
--------------
有的工務所用的人臉門禁不是 face.py 那種有彙總端點的裝置，而是 mOA 雲考勤系統：
沒有「在場人數」可以直接讀，只能讀當天每一筆刷臉紀錄（進門機、出門機各一台），
由本程式自己算出三個數字寫進 device_readings（與 face.py 同一組指標）：

    headcount_present  在場人數＝今天最後一次刷臉是「進」的人數
    headcount_in       今天進場過的人數（不同人，不是刷臉次數）
    headcount_out      今天出場過的人數（不同人）

在場人數是「最後一次是進」：忘了刷出的人會一直算在場，與門禁設備的在場計數相同。

**個資**：每筆紀錄附姓名與一張現場照片（base64）。本程式只取紀錄編號、員工編號、
時間、進出方向四個欄位計數，姓名、照片一律不寫入、不記錄、不印出。
狀態檔只存員工編號與最後方向（當天用，隔天重置）。

**只准讀**：這套系統的介面有清除人臉、刪員工、對設備下指令等會改資料的方法，
本程式以 READ_ONLY 白名單限制只呼叫登入、登出、查權限與門禁紀錄。

**為什麼寧可不寫也不寫錯**：看板的在場人數會被拿來疏散點名。紀錄去重後的筆數
要和系統回報的總數對得上才寫入；對不上就重翻一次，還是對不上就這輪不寫
（看板一小時內沒有新讀數會自動標舊）。

**帳密錯就停**：登入回「帳號不存在／密碼錯／要驗證碼／企業號未啟用」時記下來，
直到設定檔的網址、帳號、密碼有改才再試——每 5 分鐘一直撞錯密碼會被系統鎖帳號。

介面（由網頁程式推得，系統改版可能變）
--------------------------------------
- POST <網址>/gate/apiHost/web {verCode} → 回 API 位址（主機:埠/kaoqin）與版本
- 之後 POST http://<API 位址>/<版本>/web/<模組>/<方法>，本文 JSON，標頭
  Authorization＝md5(簽名金鑰每字元碼減 1 ＋ 本文)
- 簽名金鑰與 verCode 寫在系統登入頁（/manage/index.html 的 conf），本程式每輪從那裡讀；
  設定檔有 FACE_MOA_SIGN_KEY／FACE_MOA_VERCODE 時以設定為準
- account/login {email, password: md5(密碼)} → id；之後每個請求帶 id（字串），
  並照網頁把 id、companyId、email 放進 cookie
- access/v2/accessRecord {id, userId:0, deviceId:"-1", startDate, endDate, page}
  → 由新到舊、每頁 20 筆；inOutMode 0＝進、1＝出

設定（.env.onprem）
-------------------
    FACE_MOA_URL      系統網址（只取主機與埠，後面的路徑不管）
    FACE_MOA_EMAIL    企業帳號（信箱）
    FACE_MOA_PASS     密碼
    FACE_MOA_SITE     寫到哪個工地代碼（例 BD10）。**沒填就不執行**：先用 --dry-run 確認數字再填
    FACE_MOA_SIGN_KEY （選用）簽名金鑰；預設從登入頁讀
    FACE_MOA_VERCODE  （選用）版本碼；預設從登入頁讀

用法（在 backend/onprem 目錄下執行）
------------------------------------
    python -m collectors.face_moa --dry-run   # 算一輪、只印三個數字，不寫資料庫、不動狀態檔
    python -m collectors.face_moa             # 跑一輪（平常由 face.py 的排程順便呼叫）
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit

try:
    import requests
except ImportError:
    sys.exit("需要 requests 套件，請先執行：pip install requests")

from app.db import BASE_DIR
from app.paths import data_path

from .config import env, load_env, log

TIMEOUT = 20
PAGE = 20
VENDOR = "face-moa"
STATE_FILE = Path(data_path("state/face_moa_state.json", Path(BASE_DIR) / "face_moa_state.json"))
# 只准呼叫這幾個：其他接口有清除人臉、刪除員工、對打卡機下指令等會改資料的動作
READ_ONLY = {"account/login", "account/exit", "admin/permission", "access/v2/accessRecord"}
# 帳密類錯誤：再試只會累計失敗次數
AUTH_FAIL = {"301": "企業號未啟用", "30000": "信箱格式錯誤", "30001": "密碼格式錯誤",
             "30002": "需要圖形驗證碼", "30003": "帳號不存在", "30004": "密碼錯誤"}
IN, OUT = 0, 1


class Skip(Exception):
    """這輪不寫入（訊息會記在日誌）。"""


def configured() -> bool:
    return bool(env("FACE_MOA_URL") and env("FACE_MOA_EMAIL") and env("FACE_MOA_PASS"))


def _fingerprint() -> str:
    """設定的指紋：帳密改了就解除「帳密錯誤暫停」。只存雜湊，不存密碼。"""
    raw = "\n".join((env("FACE_MOA_URL") or "", env("FACE_MOA_EMAIL") or "", env("FACE_MOA_PASS") or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


class Client:
    """一輪一個連線：登入 → 查詢 → 登出。"""

    def __init__(self, url: str):
        u = urlsplit(url.strip())
        if not u.netloc:
            raise Skip("FACE_MOA_URL 格式不對（要有主機與埠）")
        self.base = f"{u.scheme or 'http'}://{u.netloc}"
        self.http = requests.Session()
        self.prefix, self.ver = self._web_conf()
        self.api = None
        self.sid = None

    def _web_conf(self):
        key, ver = env("FACE_MOA_SIGN_KEY"), env("FACE_MOA_VERCODE")
        if not (key and ver):
            r = self.http.get(f"{self.base}/manage/index.html", timeout=TIMEOUT)
            r.raise_for_status()
            page = r.content.decode("utf-8", "ignore")
            mk = re.search(r'\bkey\s*:\s*"([^"]+)"', page)
            mv = re.search(r'\bverCode\s*:\s*(\d+)', page)
            if not (mk and mv):
                raise Skip("登入頁找不到簽名金鑰或版本碼（系統可能改版），請設 FACE_MOA_SIGN_KEY／FACE_MOA_VERCODE")
            key, ver = key or mk.group(1), ver or mv.group(1)
        return "".join(chr(ord(c) - 1) for c in key), int(ver)

    def _post(self, url: str, payload: dict) -> dict:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        auth = hashlib.md5((self.prefix + body).encode("utf-8")).hexdigest()
        r = self.http.post(url, data=body.encode("utf-8"), timeout=TIMEOUT,
                           headers={"Authorization": auth, "Content-Type": "application/json; charset=utf-8"})
        r.raise_for_status()
        return r.json()

    def call(self, path: str, payload: dict) -> dict:
        if path not in READ_ONLY:
            raise RuntimeError(f"不允許呼叫 {path}")
        time.sleep(0.3)                     # 代碼 3＝請求太頻繁
        return self._post(f"{self.api}/{path}", payload)

    def login(self, email: str, password: str) -> None:
        gate = self._post(f"{self.base}/gate/apiHost/web", {"verCode": self.ver})
        if str(gate.get("code")) != "0" or not gate.get("apiHost"):
            raise Skip(f"初始化失敗 code={gate.get('code')}（4＝簽名錯，系統可能改版）")
        self.api = f"http://{gate['apiHost']}/{gate['apiVer']}/web"
        res = self.call("account/login", {"email": email,
                                          "password": hashlib.md5(password.encode("utf-8")).hexdigest()})
        code = str(res.get("code"))
        if code in AUTH_FAIL:
            raise AuthFail(code)
        if code != "0" or res.get("id") is None:
            raise Skip(f"登入失敗 code={code}")
        self.sid = str(res["id"])
        host = urlsplit(self.api).hostname
        for k, v in (("id", self.sid), ("companyId", self.sid), ("email", email)):
            self.http.cookies.set(k, v, domain=host, path="/")
        # 照網頁登入後的順序：查版本 → 查權限（少了這兩步，之後的查詢會回「登入已失效」）
        self._post(f"{self.base}/gate/version/web", {"companyId": self.sid, "verCode": self.ver})
        self.call("admin/permission", {"id": self.sid})

    def logout(self) -> None:
        if self.sid:
            try:
                self.call("account/exit", {"id": self.sid})
            except Exception:                   # noqa: BLE001  登出失敗不影響結果
                pass

    def page(self, start: int, end: int, page: int) -> dict:
        res = self.call("access/v2/accessRecord", {"id": self.sid, "userId": 0, "deviceId": "-1",
                                                   "startDate": start, "endDate": end, "page": page})
        code = str(res.get("code"))
        if code != "0":
            raise Skip(f"讀門禁紀錄失敗 code={code}")
        return res


class AuthFail(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _slim(x: dict) -> Optional[tuple]:
    """(紀錄編號, 員工編號, 時間字串, 進出) ——只留計數要用的四個欄位。"""
    try:
        rid = int(x.get("id"))
    except (TypeError, ValueError):
        return None
    mode = x.get("inOutMode")
    return (rid, x.get("staffId"), str(x.get("time") or ""), mode if mode in (IN, OUT) else None)


def scan(fetch, start: int, end: int, stop_at: int = 0) -> tuple:
    """由新到舊翻頁，回 (新紀錄 {id: slim}, 系統回報的總數範圍 (最小, 最大))。

    stop_at＞0：翻到含有編號 ≤ stop_at 的頁就停（之前讀過的部分）。
    翻頁上限＝總數／20 再多兩頁：系統偶爾會整頁重複回傳，不能靠「回滿 20 筆就再翻」。
    """
    recs: Dict[int, tuple] = {}
    totals = []
    page = 0
    limit = None
    while True:
        res = fetch(start, end, page)
        lst = res.get("list") or []
        try:
            totals.append(int(res.get("total")))
        except (TypeError, ValueError):
            pass
        if totals and limit is None:
            limit = math.ceil(max(totals) / PAGE) + 2
        older = False
        for x in lst:
            s = _slim(x)
            if s is None:
                continue
            if stop_at and s[0] <= stop_at:
                older = True
                continue
            recs.setdefault(s[0], s)
        page += 1
        if older or len(lst) < PAGE or (limit is not None and page >= limit) or page >= 500:
            break
    return recs, (min(totals) if totals else None, max(totals) if totals else None)


def tally(recs) -> dict:
    """recs：slim 紀錄。回三個數字與異常筆數。依紀錄編號排序（編號依刷臉先後遞增）。"""
    last: Dict[object, int] = {}
    ins, outs = set(), set()
    no_staff = 0
    for rid, staff, _t, mode in sorted(recs, key=lambda r: r[0]):
        if staff in (None, "", 0) or mode is None:
            no_staff += 1
            continue
        last[staff] = mode
        (ins if mode == IN else outs).add(staff)
    return {"present": sum(1 for m in last.values() if m == IN),
            "in": len(ins), "out": len(outs), "skipped": no_staff, "people": len(last)}


def collect(client_factory, state: dict, today: date) -> tuple:
    """算今天的三個數字。回 (結果 dict, 新狀態 dict)。狀態只放當天的編號與最後方向。"""
    day0 = int(datetime(today.year, today.month, today.day).timestamp())
    day1 = day0 + 86399
    day = today.isoformat()
    cli = client_factory()
    try:
        cli.login(env("FACE_MOA_EMAIL"), env("FACE_MOA_PASS"))
        same_day = state.get("day") == day and isinstance(state.get("recs"), list)
        old = {int(r[0]): tuple(r) for r in state.get("recs", [])} if same_day else {}
        stop = max(old) if old else 0
        new, (tmin, tmax) = scan(cli.page, day0, day1, stop_at=stop)
        merged = {**old, **new}
        if tmax is not None and not (tmin <= len(merged) <= tmax):
            # 增量對不上（中間有紀錄被刪、或之前漏讀）：整天重翻
            merged, (tmin, tmax) = scan(cli.page, day0, day1)
            if tmax is not None and not (tmin <= len(merged) <= tmax):
                merged, (tmin, tmax) = scan(cli.page, day0, day1)
                if tmax is not None and not (tmin <= len(merged) <= tmax):
                    raise Skip(f"紀錄筆數對不上（讀到 {len(merged)}，系統回報 {tmin}～{tmax}），本輪不寫入")
    finally:
        cli.logout()
    res = tally(merged.values())
    res["records"] = len(merged)
    new_state = {"day": day, "recs": [list(r[:2]) + [None, r[3]] for r in merged.values()]}
    return res, new_state


def write_counts(site: str, res: dict) -> None:
    from app.db import DeviceReading, SessionLocal, Site
    now = datetime.now()
    db = SessionLocal()
    try:
        site_id = next((s.id for s in db.query(Site).filter(Site.code == site)), None)
        for metric, val in (("headcount_in", res["in"]), ("headcount_out", res["out"]),
                            ("headcount_present", res["present"])):
            row = (db.query(DeviceReading)
                   .filter(DeviceReading.vendor_code == VENDOR, DeviceReading.site_code == site,
                           DeviceReading.metric == metric).first())
            if row:
                row.value_num, row.reading_at, row.site_id = val, now, site_id
            else:
                db.add(DeviceReading(site_id=site_id, site_code=site, vendor_code=VENDOR,
                                     device_type="people", device_id=site, metric=metric,
                                     value_num=val, reading_at=now, raw_payload=None))
        db.commit()
    finally:
        db.close()


def poll_once(dry_run: bool = False) -> str:
    if not configured():
        return "未設定 FACE_MOA_URL／FACE_MOA_EMAIL／FACE_MOA_PASS，已跳過"
    site = (env("FACE_MOA_SITE") or "").strip()
    if not site and not dry_run:
        return "未設定 FACE_MOA_SITE，未執行（先用 --dry-run 確認數字，再填要寫入的工地代碼）"
    state = _load_state()
    fp = _fingerprint()
    blocked = state.get("auth_fail")
    if blocked and blocked.get("fp") == fp:
        return (f"上次登入失敗（{AUTH_FAIL.get(blocked.get('code'), blocked.get('code'))}，"
                f"{blocked.get('at')}），設定沒改前不再嘗試，免得帳號被鎖")
    try:
        res, new_state = collect(lambda: Client(env("FACE_MOA_URL")), state, date.today())
    except AuthFail as e:
        if not dry_run:
            state["auth_fail"] = {"fp": fp, "code": e.code, "at": datetime.now().strftime("%m/%d %H:%M")}
            _save_state(state)
        return f"登入失敗：{AUTH_FAIL.get(e.code, e.code)}；設定檔的帳密改好之前不再嘗試"
    except Skip as e:
        return str(e)
    msg = (f"在場{res['present']}／進{res['in']}／出{res['out']}"
           f"（今天 {res['records']} 筆、{res['people']} 人"
           + (f"，{res['skipped']} 筆沒有員工編號或方向，未計" if res["skipped"] else "") + "）")
    if dry_run:
        return f"[試算，未寫入] {msg}"
    write_counts(site, res)
    _save_state(new_state)
    return f"{site} {msg}"


def main() -> None:
    load_env()
    dry = "--dry-run" in sys.argv
    if not dry:
        from app.db import init_db
        init_db()
    try:
        log(poll_once(dry_run=dry))
    except Exception as e:                              # noqa: BLE001
        # 錯誤訊息可能含主機位址：只記型別
        log(f"本輪失敗：{type(e).__name__}")


if __name__ == "__main__":
    main()
