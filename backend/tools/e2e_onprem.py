# -*- coding: utf-8 -*-
"""地端端對端驗收測試（雲端 e2e.mjs 的忠實移植）。

用途
    雲端（Netlify）要退場，雲端獨有的 API 一條條搬到地端 FastAPI。這支程式把雲端
    原本的端對端測試（e2e.mjs，157 個檢查）原樣搬過來，改成打一台「正在跑的」地端
    測試站，當作搬遷進度表：PASS 代表那個行為地端已經跟雲端一樣，FAIL 代表還沒搬
    或行為不同，SKIP 代表那一項本來就是雲端專屬（例如雲端的外部推送、增量匯出、
    Netlify 讀取快取），地端切換後不需要。

怎麼跑
    1. 先開測試站（另一個資料庫、另一個上傳資料夾，不會碰正式站）：
         backend\\scripts\\run_test_server.cmd 8010
    2. 執行：
         python backend/tools/e2e_onprem.py [http://127.0.0.1:8010]
       網址也可用環境變數 E2E_BASE_URL 指定。
    輸出每行一個 PASS／FAIL／SKIP，最後一行是 summary。不論結果，結束碼一律 0。

注意：會清空 SafetyOps_Test 的資料
    開跑前會刪除 SafetyOps_Test 裡所有單據、缺失、簽名、修改紀錄、預設清單、出工、
    設備讀數、監視器判讀等資料列（保留 form_templates／form_items／users／sites／
    vendors／worklog_trade_aliases，不刪表）。程式會先確認：
      * pyodbc 連到的 DB_NAME() 必須是 SafetyOps_Test；
      * 測試站 /api/health 回報的資料庫也必須是 SafetyOps_Test；
    任一不符就直接結束、不動任何資料。正式站（8000 埠、SafetyOps 資料庫）不會被碰到。

測試用的照片（雜訊 JPEG）與「解壓炸彈」PNG 會產生在 %TEMP%\\safetyops_test\\e2e_fixtures，
產出的 PDF 存在 %TEMP%\\safetyops_test\\e2e_out，方便人工打開檢查。
"""
import inspect
import json
import os
import re
import struct
import sys
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import pyodbc
import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("E2E_BASE_URL") or "http://127.0.0.1:8010").rstrip("/")
TEST_DB = "SafetyOps_Test"
CONN_STR = ("DRIVER={ODBC Driver 17 for SQL Server};SERVER=(localdb)\\MSSQLLocalDB;"
            f"DATABASE={TEST_DB};Trusted_Connection=yes;")
TMP = os.environ.get("TEMP") or os.environ.get("TMP") or "."
FIX_DIR = os.path.join(TMP, "safetyops_test", "e2e_fixtures")
OUT_DIR = os.path.join(TMP, "safetyops_test", "e2e_out")
TPE = timezone(timedelta(hours=8))
MiB = 1024 * 1024

SKIP_EXTERNAL = "雲端專屬：資料來自 /api/v1/ingest/external（今日回報快取），地端切換後由地端自己收集"
SKIP_EXPORT = "雲端專屬：/api/v1/export 增量匯出是給地端同步用的，切換後地端直接讀自己的資料庫"
SKIP_CACHE = "雲端專屬：x-read-cache 是 Netlify Blobs 讀取快取的回應標頭"


# ---------------------------------------------------------------------------
# 輸出與計數
# ---------------------------------------------------------------------------
LOG = []           # [(status, name)]


def _fmt(extra):
    try:
        if callable(extra):
            extra = extra()
    except Exception as e:  # noqa: BLE001
        return f"<extra error: {e!r}>"

    def conv(o):
        if isinstance(o, R):
            return {"status": o.status, "data": conv(o.data)}
        if isinstance(o, (bytes, bytearray)):
            return f"<{len(o)} bytes>"
        if isinstance(o, dict):
            return {str(k): conv(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [conv(v) for v in o]
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        return o
    try:
        s = json.dumps(conv(extra), ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        s = repr(extra)
    return s if len(s) <= 400 else s[:400] + "…"


def ok(name, cond, extra=""):
    """cond 可以是值或無參數函式；函式丟例外＝FAIL（相當於 JS 那行直接爆掉）。"""
    try:
        passed = bool(cond() if callable(cond) else cond)
        err = None
    except Exception as e:  # noqa: BLE001
        passed, err = False, e
    LOG.append(("PASS" if passed else "FAIL", name))
    if passed:
        print("PASS", name, flush=True)
    elif err is not None:
        print("FAIL", name, f"<{type(err).__name__}: {err}>", _fmt(extra), flush=True)
    else:
        print("FAIL", name, _fmt(extra), flush=True)


def skip(name, reason):
    LOG.append(("SKIP", name))
    print("SKIP", name, reason, flush=True)


def info(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------------------
# JS 語意的小工具
# ---------------------------------------------------------------------------
def g(o, *ks):
    """相當於 JS 的 o?.a?.b：任何一層不存在就回 None，不丟例外。"""
    for k in ks:
        if isinstance(k, int) and isinstance(o, list):
            if -len(o) <= k < len(o):
                o = o[k]
            else:
                return None
        elif isinstance(o, dict) and k in o:
            o = o[k]
        else:
            return None
    return o


def arr(x):
    """JS 對 undefined 呼叫 .some/.length 會丟例外；這裡同樣丟。"""
    if not isinstance(x, list):
        raise TypeError(f"not an array: {_fmt(x)[:120]}")
    return x


def obj(x):
    """JS 對 undefined／null 取屬性會丟例外；這裡同樣丟。"""
    if not isinstance(x, dict):
        raise TypeError(f"not an object: {_fmt(x)[:120]}")
    return x


def find(lst, pred):
    for x in arr(lst):
        try:
            if pred(x):
                return x
        except Exception:  # noqa: BLE001
            pass
    return None


def some(lst, pred):
    return find(lst, pred) is not None


def osome(lst, pred):
    """lst?.some(...)：lst 不存在就是 falsy。"""
    return lst is not None and some(lst, pred)


def ofind(lst, pred):
    return None if lst is None else find(lst, pred)


def jeq(a, b):
    """JS ===：true 不等於 1。"""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def is_null(o, k):
    """o?.k === null：屬性要存在且值為 null（不存在是 undefined，不算）。"""
    return isinstance(o, dict) and k in o and o[k] is None


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def blen(x):
    return len(x) if isinstance(x, (bytes, bytearray)) else None


def is_pdf(r):
    return r.status == 200 and isinstance(r.data, (bytes, bytearray)) and bytes(r.data[:4]) == b"%PDF"


def rows_or(d):
    """(r.data.rows || r.data)"""
    v = g(d, "rows")
    return v if v else d


def tpe_today():
    return datetime.now(TPE).date()


# ---------------------------------------------------------------------------
# HTTP：rawCall／call（與雲端測試同語意）
# ---------------------------------------------------------------------------
class R:
    def __init__(self, status, data, headers=None):
        self.status, self.data, self.headers = status, data, headers or {}


def new_session():
    s = requests.Session()
    s.trust_env = False          # 不走公司 proxy
    return s


ADMIN = new_session()
S = ADMIN                        # 目前使用的「cookie」


def _parse(res):
    ct = res.headers.get("content-type", "")
    if "json" in ct:
        try:
            return res.json()
        except ValueError:
            return res.content
    return res.content


def raw_call(method, p, body=None, headers=None, sess=None):
    if not isinstance(p, str) or not p.startswith("/"):
        return R(0, None)        # JS 會打到 http://xundefined，一樣拿不到東西
    h = {"content-type": "application/json", **(headers or {})}
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    res = (sess or S).request(method, BASE + p, data=data, headers=h, timeout=600)
    return R(res.status_code, _parse(res), res.headers)


_REV_RE = re.compile(r"^/api/(?:sign|edit)/(inspection|coordination)/(\d+)")


def call(method, p, body=None, headers=None):
    m = _REV_RE.match(p) if isinstance(p, str) else None
    if method == "POST" and m and body is not None and "revision" not in body:
        d = raw_call("GET", f"/api/sign/{m.group(1)}/{m.group(2)}").data
        rev = g(d, "revision")
        body = {"revision": 0 if rev is None else rev,
                **({"reason": "測試作廢"} if p.endswith("/void") else {}), **body}
    return raw_call(method, p, body, headers)


def anon(method, p):
    """沒有 cookie 的請求（handler(new Request(...)) 不帶 cookie）。"""
    return raw_call(method, p, None, None, sess=new_session())


def login(sess, username, password):
    res = sess.post(BASE + "/api/login", data={"username": username, "password": password}, timeout=60)
    return R(res.status_code, _parse(res), res.headers)


def upload(path, name="a.jpg", salt=b""):
    # salt 接在 JPEG 結尾標記之後（解碼器會忽略）：讓同一張圖每次上傳內容都不同。
    # reportlab 會把位元組相同的圖只嵌一次，不加的話「容量內的照片」量不到容量
    with open(path, "rb") as f:
        res = S.post(BASE + "/api/upload/photo", files={"file": (name, f.read() + salt)}, timeout=120)
    return g(_parse(res), "path")


def distinct_jpeg(src, i):
    """同一張底圖蓋一個不同顏色的方塊另存：畫面真的不同。
    reportlab 會把「解碼後畫面相同」的圖只嵌一次（只在檔尾加字沒用），
    雲端 pdf-lib 則每張都嵌；不這樣做量不到 PDF 的照片容量上限。"""
    from PIL import Image as _PILImage
    out = os.path.join(os.path.dirname(src), f"pv{i}.jpg")
    if not os.path.exists(out):
        im = _PILImage.open(src).convert("RGB")
        im.paste(((i * 37) % 256, (i * 91) % 256, (i * 53) % 256), (0, 0, 64, 64))
        im.save(out, quality=95)
    return out


# ---------------------------------------------------------------------------
# 簽名圖：真的 PNG，每個 seed 內容不同（與雲端測試同公式）
# ---------------------------------------------------------------------------
def _chunk(t, d):
    td = t + d
    return struct.pack(">I", len(d)) + td + struct.pack(">I", zlib.crc32(td) & 0xFFFFFFFF)


def png(seed):
    w, h = 40, 16
    raw = bytearray((w * 4 + 1) * h)
    for y in range(h):
        for x in range(w):
            o = y * (w * 4 + 1) + 1 + x * 4
            raw[o + 3] = 0 if (x * (seed + 1) * 7 + y * seed) % 97 < 40 else 255
    ih = struct.pack(">II", w, h) + bytes([8, 6, 0, 0, 0])
    import base64
    data = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ih) + _chunk(b"IDAT", zlib.compress(bytes(raw))) \
        + _chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(data).decode()


# ---------------------------------------------------------------------------
# 照片測試檔（雲端測試的 ph/ 資料夾已不在，這裡自己產）
# ---------------------------------------------------------------------------
def fixtures():
    os.makedirs(FIX_DIR, exist_ok=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    from PIL import Image
    for i in range(4):
        p = os.path.join(FIX_DIR, f"p{i}.jpg")
        if not os.path.exists(p):
            w, h = (1400, 1150) if i < 3 else (400, 300)      # 前三張約 1.8 MiB 的雜訊照片
            Image.frombytes("RGB", (w, h), os.urandom(w * h * 3)).save(p, "JPEG", quality=95)
    bomb = os.path.join(FIX_DIR, "bomb.png")
    if not os.path.exists(bomb):
        # 20000×20000 灰階全黑：檔案只有幾百 KB，解壓後 400 MB
        w = h = 20000
        z = zlib.compressobj(9)
        row = b"\x00" * (w + 1)
        parts = []
        for _ in range(h):
            parts.append(z.compress(row))
        parts.append(z.flush())
        ih = struct.pack(">II", w, h) + bytes([8, 0, 0, 0, 0])
        with open(bomb, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ih) + _chunk(b"IDAT", b"".join(parts))
                    + _chunk(b"IEND", b""))
    return [os.path.join(FIX_DIR, f"p{i}.jpg") for i in range(4)], bomb


def save_out(name, data):
    if isinstance(data, (bytes, bytearray)):
        with open(os.path.join(OUT_DIR, name), "wb") as f:
            f.write(data)


# ---------------------------------------------------------------------------
# 資料庫
# ---------------------------------------------------------------------------
DB = None


def q(sql, *params):
    cur = DB.cursor()
    cur.execute(sql, *params)
    if cur.description is None:
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def q1(sql, *params):
    rows = q(sql, *params)
    return rows[0] if rows else None


def ex(sql, *params):
    DB.cursor().execute(sql, *params)


# 外鍵安全的刪除順序（子表先刪）。保留 form_templates／form_items／users／sites／vendors／
# worklog_trade_aliases。
WIPE_ORDER = [
    "cctv_hazard_checks", "cctv_hazard_findings", "cctv_hazard_reviews", "cctv_snapshots",
    "signatures", "inspection_results", "findings", "coordination_attendees",
    "coordinations", "inspections", "form_revisions", "form_options",
    "worklog_trades", "worklog_reports", "worklog_rejects", "work_logs",
    "device_readings", "weather_readings", "weather_archive_progress", "news_items",
    "planned_tasks",
]


def reset():
    # 上次若在改名測試中途中斷，先把表名改回來
    if q1("SELECT OBJECT_ID('coordination_attendees_x') AS x")["x"] and \
            not q1("SELECT OBJECT_ID('coordination_attendees') AS x")["x"]:
        ex("EXEC sp_rename 'coordination_attendees_x', 'coordination_attendees'")
    existing = {r["name"] for r in q("SELECT name FROM sys.tables")}
    for t in WIPE_ORDER:
        if t in existing:
            ex(f"DELETE FROM [{t}]")
    known = set(WIPE_ORDER) | {"form_templates", "form_items", "users", "sites", "vendors",
                               "worklog_trade_aliases"}
    extra = sorted(existing - known)
    if extra:
        info("# 未清除（不認得的表）:", ", ".join(extra))
    # 雲端測試會讀 SITE-A／SITE-B（雲端的種子資料），地端種子也有；缺就補
    for code, name in (("SITE-A", "示範工地 A"), ("SITE-B", "示範工地 B")):
        ex("IF NOT EXISTS (SELECT 1 FROM sites WHERE code=?) "
           "INSERT INTO sites (code, name, active, sort_order) VALUES (?, ?, 1, 0)", code, code, name)


# ---------------------------------------------------------------------------
# 分段執行：一段出錯，該段剩下的檢查一律記 FAIL，接著跑下一段
# ---------------------------------------------------------------------------
_NAME_RE = re.compile(r"\b(?:ok|skip|same)\(\s*\"([^\"]+)\"")
CTX = {}


def section(fn):
    global S
    names = _NAME_RE.findall(inspect.getsource(fn))
    start = len(LOG)
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        done = [n for _, n in LOG[start:]]
        remaining = list(names)
        for n in done:
            if n in remaining:
                remaining.remove(n)
        msg = f"<section {fn.__name__} aborted: {type(e).__name__}: {e}>"
        for n in remaining:
            LOG.append(("FAIL", n))
            print("FAIL", n, msg, flush=True)
    finally:
        S = ADMIN
    return fn


# ===========================================================================
# 測試本體（順序、名稱、條件對應 e2e.mjs）
# ===========================================================================
H = {"authorization": "Bearer t0ken"}


def s01_login():
    r = login(ADMIN, "admin", "admin1234")
    ok("登入", lambda: r.status == 200, r)
    ex("IF NOT EXISTS (SELECT 1 FROM sites WHERE code='BD04') "
       "INSERT INTO sites (code, name, active, sort_order) VALUES ('BD04', N'測試工地', 1, 0)")
    CTX["site"] = q1("SELECT id FROM sites WHERE code='BD04'")["id"]
    CTX["form"] = q1("SELECT TOP 1 form_code FROM form_templates ORDER BY form_code")["form_code"]
    CTX["item"] = q1("SELECT TOP 1 id FROM form_items WHERE form_code=? ORDER BY id", CTX["form"])["id"]


def s02_worklog_push():
    site = CTX["site"]
    r = call("POST", "/api/v1/ingest/worklog", {
        "reports": [
            {"site_code": "BD04", "report_date": "2026-10-28", "vendor": "甲工程 鋼筋綁紮", "supervisor": "王小明",
             "trade_summary": "電班8、水班1", "tasks": "5樓放樣、5樓放樣", "message_id": "m1",
             "trades": [{"trade": "電工班", "headcount": 8}]},
            {"site_code": "BD04", "report_date": "2026-10-29", "vendor": "甲工程", "supervisor": "王小明",
             "tasks": "5樓放樣", "message_id": "m2"},
            {"site_code": "BD04", "report_date": "2026-10-29", "vendor": "乙營造13人", "supervisor": "李大同",
             "trade_summary": "模板", "message_id": "m3"},
        ], "rejects": [], "owned": [
            {"site_code": "BD04", "report_date": "2026-10-28", "vendor": "甲工程 鋼筋綁紮", "message_id": "m1", "building": ""},
            {"site_code": "BD04", "report_date": "2026-10-29", "vendor": "甲工程", "message_id": "m2", "building": ""},
            {"site_code": "BD04", "report_date": "2026-10-29", "vendor": "乙營造13人", "message_id": "m3", "building": ""},
        ]}, H)
    ok("推送出工", lambda: r.status == 200, r)
    # 寫入時自動算整理欄位（app/trade_class.py）：人員職稱優先於廠商名後面的工項、只寫施作項目的照關鍵字
    wl = {x["message_id"]: x for x in q("SELECT message_id, vendor_name, trade_class, trade_class_by "
                                       "FROM worklog_reports WHERE message_id IN ('m1','m2','m3')")}
    ok("出工整理欄位自動填", lambda: (g(wl.get("m1"), "vendor_name"), g(wl.get("m1"), "trade_class"),
                                g(wl.get("m2"), "trade_class"), g(wl.get("m3"), "vendor_name"),
                                g(wl.get("m3"), "trade_class_by"))
       == ("甲工程", "水電", "測量放樣", "乙營造", "role"), lambda: wl)
    r = call("GET", f"/api/form-options?site_id={site}")
    ok("推送後清單已建立", lambda: osome(g(r.data, "vendor"), lambda o: g(o, "value") == "甲工程")
       and some(g(r.data, "vendor"), lambda o: g(o, "value") == "乙營造"), lambda: g(r.data, "vendor"))
    ok("人員關聯廠商", lambda: "甲工程" in (g(ofind(g(r.data, "person"), lambda o: g(o, "value") == "王小明"),
                                          "vendors") or ""), lambda: g(r.data, "person"))
    ok("工種歸併", lambda: osome(g(r.data, "trade"), lambda o: g(o, "value") == "電班"), lambda: g(r.data, "trade"))
    if isinstance(r.data, dict):
        info("清單:", json.dumps({k: ([g(o, "value") for o in v] if isinstance(v, list) else v)
                                 for k, v in r.data.items()}, ensure_ascii=False))

    r = call("POST", "/api/form-options", {"site_id": site, "field": "person", "value": "王大明/李小華"})
    ok("人名分隔符後端也擋", lambda: r.status == 400, r)
    r = call("POST", "/api/form-options", {"site_id": site, "field": "person", "value": "新人員", "vendor": "甲工程"})
    ok("新增回完整清單", lambda: r.status == 200 and some(r.data["options"]["person"], lambda o: o["value"] == "新人員"), r)
    r = call("POST", "/api/form-options/rename", {"site_id": site, "field": "person", "from": "新人員", "to": "王小明"})
    ok("改正", lambda: r.status == 200 and not some(r.data["options"]["person"], lambda o: o["value"] == "新人員")
       and g(r.data, "options", "renames", "person", "新人員") == "王小明", r)
    r = call("POST", "/api/form-options/rename", {"site_id": site, "field": "person", "from": "沒有這人", "to": "某某"})
    ok("改正不存在回 404", lambda: r.status == 404, r)
    r = call("POST", "/api/form-options/hide", {"site_id": site, "field": "vendor", "value": "不存在"})
    ok("刪除冪等", lambda: r.status == 200, r)


def s03_coordination_signing():
    global S
    site = CTX["site"]
    r = call("POST", "/api/coordinations", {
        "site_id": site, "building": "辦公棟", "meeting_date": "2026-10-30", "work_date": "2026-10-30", "weather": "晴",
        "recorder_name": "紀錄員", "agreement_text": "1. 測試協議", "handling_text": "", "signing": True,
        "attendees": [
            {"work_item": "鋼筋", "vendor_name": "甲工程", "trade": "鋼筋工", "person_name": "王小明", "work_content": "4F"},
            {"work_item": "鋼筋", "vendor_name": "甲工程", "trade": "鋼筋工", "person_name": "陳二", "work_content": "5F"},
            {"work_item": "模板", "vendor_name": "乙營造", "trade": "模板", "person_name": "", "work_content": "3F"},
            {"work_item": "水電", "vendor_name": "丙水電", "trade": "水班", "person_name": "林三", "work_content": "2F"},
            {"work_item": "油漆", "vendor_name": "丁塗裝", "trade": "油漆", "person_name": "趙四", "work_content": "1F"},
            {"work_item": "鋼構", "vendor_name": "戊鋼構", "trade": "鐵工", "person_name": "錢五", "work_content": "B1"},
        ],
        "findings": [{"description": "電線未架高", "hazard_code": "ELEC", "hazard_label": "感電", "severity": "minor",
                      "dispositions": ["scheduled", "deduct"], "penalty": 2000, "due_date": "2026-11-02",
                      "responsible_person": "王小明"}],
    })
    ok("協議表進入簽核", lambda: r.status == 200 and g(r.data, "sign_url"), r)
    cid = g(r.data, "coordination_id")
    base = f"/api/sign/coordination/{cid}"
    CTX["cid"], CTX["base"] = cid, base
    d = call("GET", base).data
    ok("狀態簽核中、尚無 PDF", lambda: g(d, "status") == "signing" and not g(d, "pdf_url"), d)
    ok("3 角色＋5 家廠商＝8 格", lambda: len(arr(g(d, "slots"))) == 8
       and len([s for s in d["slots"] if (g(s, "role") or "").startswith("供應商")]) == 5, lambda: g(d, "slots"))
    ok("廠商格帶入負責人", lambda: g(find(g(d, "slots"), lambda s: s["role"] == "供應商：甲工程"), "name") == "王小明",
       lambda: g(d, "slots"))
    ok("該家沒填人員時留空", lambda: is_null(find(g(d, "slots"), lambda s: s["role"] == "供應商：乙營造"), "name"),
       lambda: g(d, "slots"))
    ok("完成前沒有 PDF", lambda: call("GET", f"/api/coordinations/{cid}/pdf").status == 404)
    ok("沒人簽不能完成", lambda: call("POST", f"{base}/finish", {}).status == 400)

    def slot(i):
        return g(d, "slots", i, "key")
    r = call("POST", f"{base}/sign", {"slot_key": slot(0), "signer_name": "", "image": png(1)})
    ok("沒填姓名擋下", lambda: r.status == 400, r)
    r = call("POST", f"{base}/sign", {"slot_key": "亂填的格子", "signer_name": "某", "image": png(1)})
    ok("不存在的格子擋下", lambda: r.status == 400, r)
    r = call("POST", f"{base}/sign", {"slot_key": slot(0), "signer_name": "主管甲", "image": png(1)})
    ok("第一格簽名", lambda: r.status == 200, r)
    r = call("POST", f"{base}/sign", {"slot_key": slot(1), "signer_name": "職安乙", "image": png(1)})
    ok("同一張簽名圖不能代表別格", lambda: r.status == 409 and "完全相同" in r.data["detail"], r)
    r = call("POST", f"{base}/sign", {"slot_key": slot(0), "signer_name": "別人", "image": png(2)})
    ok("同一格不能簽兩次", lambda: r.status == 409, r)

    # 暫存跳出：換一個工作階段接著簽
    p = call("GET", "/api/sign/pending").data
    ok("待簽清單看得到進度", lambda: some(p, lambda x: x["id"] == cid and jeq(x["signed"], 1) and jeq(x["total"], 8)), p)
    S = new_session()
    ok("未登入不能看", lambda: call("GET", base).status == 401)
    S = ADMIN
    r = call("POST", f"{base}/sign", {"slot_key": slot(1), "signer_name": "職安乙", "image": png(2)})
    ok("下一位接著簽", lambda: r.status == 200, r)
    r = call("POST", f"{base}/sign", {"slot_key": slot(3), "signer_name": "王小明", "image": png(3)})
    ok("廠商簽名", lambda: r.status == 200, r)
    r = call("POST", f"{base}/undo", {"slot_key": slot(1)})
    ok("重簽：清掉一格", lambda: r.status == 200, r)
    r = call("POST", f"{base}/sign", {"slot_key": slot(1), "signer_name": "職安乙", "image": png(4)})
    ok("重簽", lambda: r.status == 200, r)
    for i in range(4, 8):
        call("POST", f"{base}/sign", {"slot_key": slot(i), "signer_name": f"廠商{i}", "image": png(i + 5)})
    r = call("POST", f"{base}/finish", {})
    ok("完成（施工組未簽）", lambda: r.status == 200 and g(r.data, "pdf_url"), r)
    d = call("GET", base).data
    ok("狀態已送出", lambda: g(d, "status") == "submitted" and g(d, "pdf_url"), d)
    r = call("GET", g(d, "pdf_url"))
    ok("PDF 產生", lambda: is_pdf(r), r.status)
    save_out("coord.pdf", r.data)
    ok("完成後不能再簽", lambda: call("POST", f"{base}/sign", {"slot_key": slot(2), "signer_name": "遲到",
                                                          "image": png(30)}).status == 409)
    ok("完成後離開待簽", lambda: not some(call("GET", "/api/sign/pending").data, lambda x: x["id"] == cid))


def s04_inspection_void():
    site, form, item = CTX["site"], CTX["form"], CTX["item"]
    r = call("POST", "/api/inspections", {
        "site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30", "location": "B2",
        "inspector_name": "林小美", "weather": "晴", "signing": True,
        "results": [{"item_id": item, "result": "fail", "remark": None}],
        "findings": [{"item_id": item, "description": "開口未設護欄", "hazard_code": "FALL", "hazard_label": "墜落",
                      "severity": "minor", "dispositions": ["onsite"]}],
    })
    ok("巡檢單進入簽核", lambda: r.status == 200 and g(r.data, "sign_url"), r)
    iid = g(r.data, "inspection_id")
    d = call("GET", f"/api/sign/inspection/{iid}").data
    ok("巡檢 5 格、檢查人員帶姓名", lambda: len(arr(g(d, "slots"))) == 5 and g(d, "slots", 0, "name") == "林小美",
       lambda: g(d, "slots"))
    # 檢查日寫死在 2026-10-30，查詢預設只看近 30 天：帶起日，測試不會隨時間過期
    r = call("GET", f"/api/records?q={quote('開口')}&from=2026-10-01")
    ok("查詢看得到簽核中", lambda: some(r.data["rows"], lambda x: x["id"] == iid and x["status"] == "signing"), r.data)
    r = call("POST", f"/api/sign/inspection/{iid}/void", {})
    ok("作廢", lambda: r.status == 200, r)
    ok("作廢連缺失移除", lambda: iid is not None and
       q1("SELECT COUNT(*) AS n FROM findings WHERE inspection_id=?", iid)["n"] == 0)
    r = call("GET", f"/api/records?q={quote('開口')}")
    ok("作廢後查不到", lambda: not some(r.data["rows"], lambda x: x["id"] == iid), r.data)


def s05_legacy_flow():
    site = CTX["site"]
    r = call("POST", "/api/coordinations", {"site_id": site, "building": "辦公棟", "work_date": "2026-10-30",
                                            "recorder_name": "舊", "attendees": [], "findings": [],
                                            "signatures": [{"role": "職安人員", "signer_name": "x", "image": png(40)}]})
    ok("舊流程相容", lambda: r.status == 200 and g(r.data, "pdf_url"), r)
    ok("舊流程 PDF", lambda: call("GET", g(r.data, "pdf_url")).status == 200)


def s06_learning():
    o = call("GET", f"/api/form-options?site_id={CTX['site']}").data
    ok("協議表廠商累積進清單", lambda: some(o["vendor"], lambda x: x["value"] == "戊鋼構"), lambda: g(o, "vendor"))


def s07_worklog_day():
    site = CTX["site"]
    today_iso = tpe_today().isoformat()
    call("POST", "/api/v1/ingest/external", {"generated_at": "2026-10-30T09:00", "worklog": {
        "date": today_iso, "total": 3, "rows": [{"building": "", "vendor": "根移工13人", "trade": None, "headcount": 13,
                                                 "supervisor": None, "tasks": "x"}]}}, H)
    call("GET", f"/api/worklog/day?site_id={site}")
    skip("今日回報廠商已清理", SKIP_EXTERNAL)
    other = q1("SELECT id FROM sites WHERE code='SITE-A'")["id"]
    r = call("GET", f"/api/worklog/day?site_id={other}")
    ok("其他工地尚無資料", lambda: len(arr(r.data["rows"])) == 0, r.data)
    call("POST", "/api/v1/ingest/external", {"generated_at": "2026-10-30T09:30", "worklog_sites": {"SITE-A": {
        "date": today_iso, "rows": [{"building": "", "vendor": "庚工程8人", "trade": None, "headcount": 8,
                                     "supervisor": None, "tasks": "工作內容：3F放樣、點工*2"}]}}}, H)
    skip("其他工地讀到今日回報", SKIP_EXTERNAL)
    skip("主場站不受影響", SKIP_EXTERNAL)
    call("POST", "/api/v1/ingest/external", {"generated_at": "2026-10-30T10:00", "worklog_sites": {}}, H)
    skip("這輪抓不到：保留上一份", SKIP_EXTERNAL)
    call("POST", "/api/v1/ingest/external", {"generated_at": "2026-10-30T10:30", "worklog_sites": {
        "bad code!": {"date": today_iso, "rows": []},
        "SITE-B": {"date": "2020-01-01", "rows": [{"vendor": "舊資料", "tasks": ""}]}}}, H)
    skip("其他工地昨天以前的快取不算今天", SKIP_EXTERNAL)
    skip("看板不外露其他工地名單", SKIP_EXTERNAL + "（沒有其他工地的快取，檢查會恆真）")
    res = anon("GET", f"/api/worklog/day?site_id={other}")
    ok("未登入不能讀回報", lambda: res.status == 401, res.status)
    r = call("GET", f"/api/worklog/day?site_id={site}&date=2026-10-29")
    ok("補填：讀當天歷史回報", lambda: g(r.data, "date") == "2026-10-29"
       and some(r.data["rows"], lambda x: x["vendor"] == "甲工程") and some(r.data["rows"], lambda x: x["vendor"] == "乙營造"),
       r.data)
    ok("補填：不混入今天的快取", lambda: all(g(x, "vendor") != "根移工" for x in arr(r.data["rows"])), r.data)
    r2 = call("GET", f"/api/worklog/day?site_id={site}&date=2099-01-01")
    ok("未來日期不帶", lambda: len(arr(r2.data["rows"])) == 0, r2.data)
    r3 = call("GET", f"/api/worklog/day?site_id={site}&date=2026-10-01")
    ok("沒回報的日子是空的", lambda: len(arr(r3.data["rows"])) == 0, r3.data)
    ok("廠商平常的人員", lambda: g(call("GET", f"/api/form-options?site_id={site}").data, "vendor_person", "甲工程")
       == "王小明", "vendor_person")


def s08_edit_coordination():
    site, cid, base = CTX["site"], CTX["cid"], CTX["base"]
    e = call("GET", f"/api/edit/coordination/{cid}").data
    ok("帶回完整內容", lambda: len(arr(g(e, "attendees"))) == 6 and len(arr(g(e, "findings"))) == 1
       and "deduct" in e["findings"][0]["dispositions"], e)
    fid = g(e, "findings", 0, "id")
    q1("SELECT pdf_path FROM coordinations WHERE id=?", cid)        # oldPdf（雲端 pdf_key）
    body = {"site_id": site, "building": "住宅棟", "meeting_date": g(e, "meeting_date"), "work_date": g(e, "work_date"),
            "weather": "陰", "recorder_name": "紀錄員", "agreement_text": "1. 修改後的協議", "handling_text": "",
            "attendees": [{"work_item": "鋼筋", "vendor_name": "甲工程", "trade": "鋼筋工", "person_name": "王小明", "work_content": "4F"},
                          {"work_item": "新工", "vendor_name": "己新廠商", "trade": "雜工", "person_name": "孫六", "work_content": "1F"}],
            "findings": [{"id": fid, "description": "電線未架高（修正）", "hazard_code": "ELEC", "hazard_label": "感電",
                          "severity": "major", "dispositions": ["onsite"], "responsible_person": "王小明"},
                         {"description": "新增缺失", "hazard_code": "FALL", "hazard_label": "墜落", "severity": "minor",
                          "dispositions": ["scheduled"], "due_date": "2026-11-05"}]}
    ok("修改原因必填", lambda: call("POST", f"/api/edit/coordination/{cid}", body).status == 400)
    r = call("POST", f"/api/edit/coordination/{cid}", {**body, "reason": "協議事項寫錯"})
    ok("修改成功", lambda: r.status == 200 and jeq(g(r.data, "revision"), 1), r)
    d = call("GET", base).data
    ok("回到簽核中、簽名清空", lambda: g(d, "status") == "signing" and all(not g(s, "signed") for s in arr(g(d, "slots"))), d)
    ok("簽名格依新名單重算", lambda: len(arr(g(d, "slots"))) == 5 and some(d["slots"], lambda s: s["role"] == "供應商：己新廠商"),
       lambda: g(d, "slots"))
    ok("內容已更新", lambda: g(d, "agreement_text") == "1. 修改後的協議" and g(d, "building") == "住宅棟", d)
    ok("修改紀錄", lambda: len(arr(g(d, "revisions"))) == 1 and d["revisions"][0]["reason"] == "協議事項寫錯"
       and g(d, "revisions", 0, "pdf_url"), lambda: g(d, "revisions"))
    ok("目前版本 PDF 下架，等重新簽核", lambda: not g(d, "pdf_url")
       and call("GET", f"/api/coordinations/{cid}/pdf").status == 404)
    r = call("GET", g(d, "revisions", 0, "pdf_url"))
    ok("修改前 PDF 還開得到", lambda: is_pdf(r), r.status)
    fs2 = q("SELECT id, description, severity, status, dispositions FROM findings WHERE coordination_id=? ORDER BY id", cid)
    ok("既有缺失保留單號並更新", lambda: len(fs2) == 2 and fs2[0]["id"] == fid and "修正" in fs2[0]["description"]
       and fs2[0]["status"] == "fixed", fs2)
    ok("新缺失開新單", lambda: fs2[1]["status"] == "open", fs2)
    row = q1("SELECT TOP 1 snapshot FROM form_revisions WHERE doc_key=? ORDER BY id", f"coordination:{cid}")
    snap = json.loads(row["snapshot"]) if row else None
    ok("舊內容與舊簽名名單存在快照", lambda: len(snap["attendees"]) == 6 and len(snap["signatures"]) == 7
       and snap["agreement_text"] == "1. 測試協議",
       lambda: {"a": len(g(snap, "attendees") or []), "s": len(g(snap, "signatures") or [])})
    call("POST", f"{base}/sign", {"slot_key": g(d, "slots", 0, "key"), "signer_name": "主管甲", "image": png(1)})
    ok("舊簽名圖不影響新版（雜湊隨簽名清空）", lambda: call("POST", f"{base}/sign", {
        "slot_key": g(d, "slots", 1, "key"), "signer_name": "職安乙", "image": png(2)}).status == 200)
    r = call("POST", f"{base}/finish", {})
    ok("第二版完成", lambda: r.status == 200, r)
    r = call("GET", g(r.data, "pdf_url"))
    save_out("coord2.pdf", r.data)


def s09_closed_finding_edit():
    site, form, item = CTX["site"], CTX["form"], CTX["item"]
    r = call("POST", "/api/inspections", {
        "site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30", "location": "B3",
        "inspector_name": "林小美", "signing": True, "results": [{"item_id": item, "result": "fail"}],
        "findings": [{"item_id": item, "description": "原缺失", "hazard_code": "FALL", "hazard_label": "墜落",
                      "severity": "minor", "dispositions": ["onsite"]}]})
    i2, f2 = g(r.data, "inspection_id"), g(r.data, "finding_ids", 0)
    call("POST", f"/api/findings/{f2}/verify", {})
    ok("先結案", lambda: q1("SELECT status FROM findings WHERE id=?", f2)["status"] == "closed")
    e = call("GET", f"/api/edit/inspection/{i2}").data
    ok("巡檢單帶回", lambda: len(arr(e["results"])) == 1 and e["findings"][0]["item_id"] == item, e)
    r = call("POST", f"/api/edit/inspection/{i2}", {
        "reason": "地點寫錯", "site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30",
        "location": "B4", "inspector_name": "林小美", "results": [{"item_id": item, "result": "pass"}],
        "findings": [{"id": f2, "item_id": item, "description": "想改已結案的", "dispositions": ["onsite"]}]})
    ok("巡檢單修改", lambda: r.status == 200, r)
    f3 = q1("SELECT description, status FROM findings WHERE id=?", f2)
    ok("已結案缺失不被改動", lambda: f3["description"] == "原缺失" and f3["status"] == "closed", f3)
    ok("巡檢單內容更新", lambda: q1("SELECT location FROM inspections WHERE id=?", i2)["location"] == "B4")
    call("POST", f"/api/sign/inspection/{i2}/void", {})
    r = call("GET", f"/api/edit/inspection/{i2}")
    ok("作廢後不再帶回修改？", lambda: r.status != 200, r.status)
    r = call("POST", f"/api/edit/inspection/{i2}", {"reason": "x"})
    ok("作廢單不能改", lambda: r.status == 409, r)


def s10_pipeline_audit():
    site = CTX["site"]

    def stats():
        return g(call("GET", f"/api/board-data/{site}").data, "stats")

    def truth():
        return call("GET", "/api/findings/summary").data

    def same(name):
        a, b = stats(), truth()
        ok(name, lambda: obj(a).get("findings_today") == obj(b).get("findings_today")
           and a.get("open") == b.get("open") and a.get("overdue") == b.get("overdue"), {"a": a, "b": b})

    yesterday = (tpe_today() - timedelta(days=1)).isoformat()
    before = g(truth(), "findings_today")
    base = {"site_id": site, "building": "住宅棟", "meeting_date": yesterday, "work_date": yesterday, "weather": "晴",
            "recorder_name": "測", "agreement_text": "", "handling_text": "",
            "attendees": [{"work_item": "壓送", "vendor_name": "甲工程", "trade": "壓送", "person_name": "", "work_content": "B1"}]}
    F = {"hazard_code": "FALL", "hazard_label": "墜落", "severity": "minor", "dispositions": ["scheduled"],
         "due_date": "2020-01-01"}
    x = call("POST", "/api/coordinations", {**base, "signing": True,
                                            "findings": [{**F, "description": "補填甲"}, {**F, "description": "補填乙"}]})
    cA = g(x.data, "coordination_id")
    t = truth()
    ok("補填昨天的單算進今日新增", lambda: obj(t).get("findings_today") == before + 2, t)
    same("存單後看板一致")
    eA = call("GET", f"/api/edit/coordination/{cA}").data
    call("POST", f"/api/edit/coordination/{cA}", {**base, "reason": "測", "findings": [
        {**F, "id": g(eA, "findings", 0, "id"), "description": "只留一筆", "dispositions": ["onsite"]}]})
    same("修改後看板跟上")
    call("POST", f"/api/sign/coordination/{cA}/void", {})
    same("作廢後看板跟上")
    t = truth()
    ok("作廢後今日新增扣回", lambda: obj(t).get("findings_today") == before, t)

    # 增量匯出：動作照做（讓資料狀態與雲端測試一致），匯出本身的檢查跳過
    x = call("POST", "/api/coordinations", {**base, "signing": True, "findings": [{**F, "description": "舊缺失"}]})
    cB, fB = g(x.data, "coordination_id"), g(x.data, "finding_ids", 0)
    call("POST", f"/api/findings/{fB}/fix", {"fix_note": "改", "photo_after": None})
    time.sleep(0.02)
    call("POST", f"/api/findings/{fB}/reject", {"reason": "不行"})
    skip("舊缺失退回進增量匯出", SKIP_EXPORT)
    skip("匯出帶責任人處置改善", SKIP_EXPORT)
    time.sleep(0.02)
    call("POST", f"/api/edit/coordination/{cB}", {**base, "reason": "測", "findings": []})
    skip("舊單修改進增量匯出", SKIP_EXPORT)
    skip("刪掉的缺失不在現存清單", SKIP_EXPORT)
    time.sleep(0.02)
    call("POST", f"/api/sign/coordination/{cB}/void", {})
    skip("作廢進增量匯出", SKIP_EXPORT)

    form_code = q1("SELECT TOP 1 form_code FROM form_templates ORDER BY form_code")["form_code"]
    x = call("POST", "/api/inspections", {"site_id": site, "building": "辦公棟", "form_code": form_code,
                                          "inspect_date": yesterday, "inspector_name": "檢查員", "vendor_name": "甲工程",
                                          "signing": True, "results": [], "findings": []})
    iV = g(x.data, "inspection_id")
    if iV is None:
        iV = g(x.data, "id")
    doc = call("GET", f"/api/sign/inspection/{iV}").data
    ok("自主檢查表受檢廠商有簽名格", lambda: some(doc["slots"], lambda s: s["key"] == "供應商：甲工程"), lambda: g(doc, "slots"))
    ee = call("GET", f"/api/edit/inspection/{iV}").data
    ok("修改時帶回受檢廠商", lambda: obj(ee).get("vendor_name") == "甲工程", lambda: g(ee, "vendor_name"))
    call("POST", f"/api/sign/inspection/{iV}/sign", {"slot_key": "供應商：甲工程", "signer_name": "甲", "image": png(9)})
    fin = call("POST", f"/api/sign/inspection/{iV}/finish", {})
    ok("受檢廠商完成簽核", lambda: fin.status == 200, fin.data)


def s11_multi_photo():
    site = CTX["site"]
    two = "/api/file/photos/a.jpg\n/api/file/photos/b.jpg"
    x = call("POST", "/api/coordinations", {
        "site_id": site, "building": "辦公棟", "work_date": "2026-10-30", "meeting_date": "2026-10-30",
        "recorder_name": "測", "signing": True, "attendees": [],
        "findings": [{"description": "多張", "hazard_code": "FALL", "hazard_label": "墜落", "severity": "minor",
                      "dispositions": ["scheduled"], "due_date": "2026-11-10", "photo_before": two}]})
    fid2 = g(x.data, "finding_ids", 0)
    e2 = call("GET", f"/api/edit/coordination/{g(x.data, 'coordination_id')}").data
    ok("多張照片原樣帶回修改", lambda: e2["findings"][0]["photo_before"] == two, lambda: g(e2, "findings", 0, "photo_before"))
    ok("只附多張照片可回報改善", lambda: call("POST", f"/api/findings/{fid2}/fix",
                                         {"fix_note": None, "photo_after": two}).status == 200)
    call("POST", f"/api/findings/{fid2}/reject", {"reason": "不行"})
    row = q1("SELECT review_note FROM findings WHERE id=?", fid2)
    ok("退回紀錄的多張照片不換行", lambda: "a.jpg、/api/file/photos/b.jpg" in row["review_note"]
       and "\n" not in row["review_note"], lambda: g(row, "review_note"))


# ---- 審查修正（雲端測試是一大段，這裡切成幾段，一段爆掉不拖累其他段）
REVIEW_BASE = {}
REVIEW_F = {"description": "審查", "hazard_code": "FALL", "hazard_label": "墜落", "severity": "minor"}


def _review_base():
    if not REVIEW_BASE:
        REVIEW_BASE.update({"site_id": CTX["site"], "building": "辦公棟", "work_date": "2026-10-30",
                            "meeting_date": "2026-10-30", "recorder_name": "測", "signing": True,
                            "attendees": [{"vendor_name": "甲工程", "person_name": "王小明"}]})
    return REVIEW_BASE


def new_co(findings):
    return call("POST", "/api/coordinations", {**_review_base(), "findings": findings}).data


def sign_finish(cid):
    b = f"/api/sign/coordination/{cid}"
    d = call("GET", b).data
    call("POST", f"{b}/sign", {"slot_key": g(d, "slots", 0, "key"), "signer_name": "主管甲",
                               "image": png(70 + (cid if is_int(cid) else 0) % 100)})
    return call("POST", f"{b}/finish", {})


def s12a_pdf_per_revision():
    base = _review_base()
    x = new_co([])
    cid = g(x, "coordination_id")
    sign_finish(cid)
    key0 = g(q1("SELECT pdf_path FROM coordinations WHERE id=?", cid), "pdf_path")
    call("POST", f"/api/edit/coordination/{cid}", {**base, "reason": "改內容", "agreement_text": "第二版", "findings": []})
    sign_finish(cid)
    key1 = g(q1("SELECT pdf_path FROM coordinations WHERE id=?", cid), "pdf_path")
    ok("每版 PDF 各一個檔", lambda: key0 != key1 and key1.endswith("-r1.pdf"), [key0, key1])
    rev0 = q1("SELECT id, pdf_path FROM form_revisions WHERE doc_key=? AND rev=1", f"coordination:{cid}")
    ok("舊版 PDF 還在", lambda: rev0["pdf_path"] == key0 and call("GET", f"/api/revisions/{rev0['id']}/pdf").status == 200)


def s12b_revision_guard():
    base = _review_base()
    x = new_co([])
    cid = g(x, "coordination_id")
    b = f"/api/sign/coordination/{cid}"
    d0 = call("GET", b).data
    call("POST", f"/api/edit/coordination/{cid}", {**base, "reason": "別人改了", "agreement_text": "新內容", "findings": []})
    r = call("POST", f"{b}/sign", {"revision": g(d0, "revision"), "slot_key": g(d0, "slots", 0, "key"),
                                   "signer_name": "舊頁面", "image": png(91)})
    ok("舊頁面不能簽到新內容", lambda: r.status == 409, r)
    ok("同時修改後者被擋", lambda: call("POST", f"/api/edit/coordination/{cid}", {
        **base, "revision": g(d0, "revision"), "reason": "後到", "findings": []}).status == 409)
    ok("舊頁面不能清簽名", lambda: call("POST", f"{b}/undo", {"revision": 99, "slot_key": "x"}).status == 409)
    ok("舊頁面不能完成", lambda: call("POST", f"{b}/finish", {"revision": 99}).status == 409)


def test_user(username, name, role, site_id):
    """測試用的本機帳號（密碼同 admin），角色與工地每次都重設成指定的值。"""
    ex("IF NOT EXISTS (SELECT 1 FROM users WHERE username=?) "
       "INSERT INTO users (username, password_hash, display_name, role, active) "
       "SELECT ?, password_hash, ?, ?, 1 FROM users WHERE username = 'admin'", username, username, name, role)
    ex("UPDATE users SET role=?, site_id=?, active=1 WHERE username=?", role, site_id, username)
    sess = new_session()
    login(sess, username, "admin1234")
    return sess


def worker_session():
    """同一個工地（CTX site）的另一個填報帳號：測「不是自己的單」的權限，不是工地隔離。"""
    return test_user("worker", "別的帳號", "inspector", CTX["site"])


def s12c_void_rules():
    global S
    base, F = _review_base(), REVIEW_F
    x = new_co([{**F, "dispositions": ["onsite"]},
                {**F, "description": "未結案", "dispositions": ["scheduled"], "due_date": "2026-11-10"}])
    cid = g(x, "coordination_id")
    call("POST", f"/api/findings/{g(x, 'finding_ids', 0)}/verify", {})
    worker = worker_session()
    S = worker
    ok("別的帳號不能作廢", lambda: call("POST", f"/api/sign/coordination/{cid}/void", {"reason": "亂按"}).status == 403)
    ok("別的帳號不能修改", lambda: call("POST", f"/api/edit/coordination/{cid}",
                                    {**base, "reason": "亂改", "findings": []}).status == 403)
    S = ADMIN
    ok("作廢原因必填", lambda: call("POST", f"/api/sign/coordination/{cid}/void", {"reason": ""}).status == 400)
    ok("可作廢", lambda: call("POST", f"/api/sign/coordination/{cid}/void", {"reason": "寫錯工地"}).status == 200)
    left = [r["id"] for r in q("SELECT id FROM findings WHERE coordination_id=?", cid)]
    ok("已結案缺失留著、其餘移除", lambda: len(left) == 1 and left[0] == g(x, "finding_ids", 0), left)
    snap = q1("SELECT TOP 1 reason, edited_name, snapshot FROM form_revisions WHERE doc_key=? ORDER BY id",
              f"coordination:{cid}")
    ok("作廢留快照", lambda: snap["reason"] == "作廢：寫錯工地" and len(json.loads(snap["snapshot"])["findings"]) == 2, snap)


def s12d_dispositions():
    base, F = _review_base(), REVIEW_F
    x = new_co([{**F, "dispositions": ["onsite"]},
                {**F, "description": "只扣款", "dispositions": ["deduct"], "penalty": 500},
                {**F, "description": "限期", "dispositions": ["scheduled"], "due_date": "2026-11-10"}])
    cid = g(x, "coordination_id")
    fids = g(x, "finding_ids") or []
    fi = lambda i: fids[i] if i < len(fids) else None  # noqa: E731

    def st(fid):
        return q1("SELECT status, fixed_at, fix_note, photo_after, found_at, review_note FROM findings WHERE id=?", fid)
    ok("只勾扣款不算改善完成", lambda: st(fi(1))["status"] == "open")
    call("POST", f"/api/findings/{fi(0)}/fix", {"fix_note": "處理了", "photo_after": "/api/file/photos/old.jpg"})
    call("POST", f"/api/findings/{fi(0)}/reject", {"reason": "沒改好"})
    f0 = st(fi(0))
    ok("退回清掉改善照片、留在紀錄", lambda: f0["status"] == "open" and f0["photo_after"] is None
       and f0["fix_note"] is None and "old.jpg" in f0["review_note"], f0)
    call("POST", f"/api/findings/{fi(0)}/fix", {"fix_note": "再改一次", "photo_after": None})
    ok("再次回報不沿用被退回的照片", lambda: st(fi(0))["photo_after"] is None)
    call("POST", f"/api/findings/{fi(0)}/reject", {"reason": "還是不行"})
    ed = call("GET", f"/api/edit/coordination/{cid}").data

    def ef(i):
        return dict(g(ed, "findings", i) or {})
    call("POST", f"/api/edit/coordination/{cid}", {**base, "reason": "改錯字", "work_date": "2026-10-28", "findings": [
        {**ef(0), "description": "改錯字"},
        {**ef(1)},
        {**ef(2), "dispositions": ["onsite"], "due_date": None, "fix_note": ""},
        {**F, "description": "補登的", "dispositions": ["scheduled"], "due_date": "2026-11-10"}]})
    f0 = st(fi(0))
    ok("退回的缺失修改後仍是改善中", lambda: f0["status"] == "open" and f0["fixed_at"] is None, f0)
    f2 = st(fi(2))
    ok("改成立即改善補上改善時間", lambda: f2["status"] == "fixed" and f2["fixed_at"] and f2["fix_note"] == "當場改善完成", f2)
    added = q1("SELECT found_at FROM findings WHERE coordination_id=? AND description=N'補登的'", cid)
    # 雲端是 timestamptz 轉 UTC 比日期；地端 found_at 是台北時間的 naive datetime，直接比日期
    ok("修改新增的缺失跟著作業日期", lambda: added["found_at"].isoformat().startswith("2026-10-28"), added)
    call("POST", f"/api/edit/coordination/{cid}", {**base, "reason": "改回", "work_date": "2026-10-28", "findings": [
        {**ef(0), "description": "改錯字"}, {**ef(1)},
        {**ef(2), "id": fi(2), "dispositions": ["scheduled"], "due_date": "2026-11-10", "fix_note": "當場改善完成"}]})
    f3 = st(fi(2))
    ok("改回限期清掉改善完成", lambda: f3["status"] == "open" and f3["fixed_at"] is None and f3["fix_note"] is None, f3)


def s12e_finish_failure():
    x = new_co([])
    cid = g(x, "coordination_id")
    b2 = f"/api/sign/coordination/{cid}"
    d2 = call("GET", b2).data
    call("POST", f"{b2}/sign", {"slot_key": g(d2, "slots", 0, "key"), "signer_name": "主管甲", "image": png(95)})
    ex("SET LOCK_TIMEOUT 15000")
    ex("EXEC sp_rename 'coordination_attendees', 'coordination_attendees_x'")
    try:
        r = raw_call("POST", f"{b2}/finish", {"revision": g(d2, "revision")})
    finally:
        ex("EXEC sp_rename 'coordination_attendees_x', 'coordination_attendees'")
    ok("產檔失敗回錯誤", lambda: r.status >= 500, r.status)
    ok("產檔失敗仍在簽核中", lambda: q1("SELECT status FROM coordinations WHERE id=?", cid)["status"] == "signing")
    ok("再按一次可完成", lambda: call("POST", f"{b2}/finish", {}).status == 200)
    ex("UPDATE coordinations SET pdf_path=NULL WHERE id=?", cid)
    ok("已完成沒 PDF 時補產", lambda: call("GET", f"/api/coordinations/{cid}/pdf").status == 200)


def s12f_export_cursor():
    # 整段打 /api/v1/export（含停用 trigger 改 updated_at 的游標測試），地端切換後不需要
    skip("三張表各自的游標", SKIP_EXPORT)
    skip("游標之後沒有新資料", SKIP_EXPORT)
    skip("沒有新資料游標不動", SKIP_EXPORT)
    skip("舊版單一時間游標仍可用", SKIP_EXPORT)
    skip("同時間的列不會被游標跳過或重複", SKIP_EXPORT)


def s12g_query_and_cache():
    site, form = CTX["site"], CTX["form"]
    ok("records 無效日期不報錯", lambda: call("GET", "/api/records?to=2026-13-45").status == 200)
    g1 = raw_call("GET", "/api/sites")
    g2 = raw_call("GET", "/api/sites")
    skip("沒有寫入時讀存檔", SKIP_CACHE)
    ok("存檔內容相同", lambda: json.dumps(g1.data, ensure_ascii=False, default=str)
       == json.dumps(g2.data, ensure_ascii=False, default=str))
    s1 = raw_call("GET", "/api/findings/summary").data
    call("POST", "/api/inspections", {"site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30",
                                      "inspector_name": "測", "vendor_name": "快取甲", "signing": True, "results": [],
                                      "findings": [{"description": "快取測試", "hazard_code": "OTHER",
                                                    "action_type": "scheduled", "due_date": "2026-11-30"}]})
    g3 = raw_call("GET", "/api/findings/summary")
    # x-read-cache 標頭地端沒有（恆不等於 hit），數字要跟著更新這半仍是有效檢查
    ok("寫入後重查、數字更新", lambda: g3.headers.get("x-read-cache") != "hit"
       and obj(g3.data).get("open") == obj(s1).get("open") + 1, lambda: [s1, g3.data])
    a = anon("GET", "/api/sites")
    ok("沒登入不能讀存檔", lambda: a.status == 401)


def s12h_completed_docs():
    site, form = CTX["site"], CTX["form"]
    call("POST", "/api/inspections", {"site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30",
                                      "inspector_name": "測", "vendor_name": "受檢甲", "signing": True, "results": [],
                                      "findings": []})
    r = call("GET", "/api/records?q=" + quote("受檢甲") + "&from=2026-10-01&to=2026-10-31")
    ok("關鍵字可查受檢廠商", lambda: len(arr(rows_or(r.data))) >= 1, r.data)
    # 已完成的單：列表帶權限與版次，可作廢，作廢後預設不列、選狀態才看得到
    hit = g(rows_or(r.data), 0)
    ok("清單帶權限、版次、工地", lambda: obj(hit).get("can_alter") is True and is_int(hit.get("revision"))
       and hit.get("site"), hit)
    n = call("POST", "/api/inspections", {"site_id": site, "building": "辦公棟", "form_code": form,
                                          "inspect_date": "2026-10-30", "inspector_name": "測", "vendor_name": "作廢甲",
                                          "signing": True, "results": [],
                                          "findings": [{"description": "完成後作廢的缺失", "hazard_code": "OTHER",
                                                        "action_type": "scheduled", "due_date": "2026-11-30"}]})
    nid = g(n.data, "inspection_id")
    b2 = f"/api/sign/inspection/{nid}"
    dd = call("GET", b2).data
    call("POST", f"{b2}/sign", {"slot_key": g(dd, "slots", 0, "key"), "signer_name": "測", "image": png(250)})
    ok("完成", lambda: call("POST", f"{b2}/finish", {}).status == 200)
    qv = quote("作廢甲")

    def lst(extra):
        return g(call("GET", f"/api/records?q={qv}&from=2026-10-01&to=2026-10-31{extra}").data, "rows")
    ok("已完成在清單", lambda: some(lst(""), lambda x: x["id"] == nid and x["status"] == "submitted"))
    ok("工地篩選有效", lambda: len(arr(lst("&site_id=" + str(site + 9999)))) == 0)
    ok("狀態篩選有效", lambda: len(arr(lst("&status=signing"))) == 0)
    ok("已完成的單可作廢", lambda: call("POST", f"{b2}/void", {"reason": "填錯"}).status == 200)
    ok("未結案缺失一起移除", lambda: nid is not None and len(q("SELECT 1 AS x FROM findings WHERE inspection_id=?", nid)) == 0)
    ok("作廢後預設不列", lambda: not some(lst(""), lambda x: x["id"] == nid))
    ok("選已作廢看得到", lambda: some(lst("&status=void"), lambda x: x["id"] == nid and x["pdf_url"]))
    ok("已作廢不能再作廢", lambda: call("POST", f"{b2}/void", {"reason": "再一次"}).status == 409)
    ok("已作廢不能完成", lambda: call("POST", f"{b2}/finish", {}).status == 409)
    ok("作廢前 PDF 留在修改紀錄", lambda: some(call("GET", b2).data["revisions"],
                                         lambda x: x["reason"] == "作廢：填錯" and x["pdf_url"]))
    f = call("POST", "/api/inspections", {"site_id": site, "building": "辦公棟", "form_code": form,
                                          "inspect_date": "2026-10-30", "inspector_name": "測", "vendor_name": "原單甲",
                                          "signing": True, "results": [],
                                          "findings": [{"description": "原單測試", "hazard_code": "OTHER",
                                                        "action_type": "scheduled", "due_date": "2026-11-30"}]})
    fs2 = call("GET", "/api/findings?days=9999").data
    ok("缺失連回原單", lambda: g(find(fs2, lambda x: x["description"] == "原單測試"), "doc_url")
       == f"/static/sign.html?kind=inspection&id={g(f.data, 'inspection_id')}")


def s12i_misc():
    site = CTX["site"]
    ok("site_id 亂填不報錯", lambda: len(arr(call("GET", "/api/worklog/day?site_id=abc&date=2026-10-29").data["rows"])) == 0)
    try:
        call("POST", "/api/v1/ingest/worklog", {"rows": [
            {"site_code": "BD04", "report_date": "2026-10-30", "vendor": "未標示廠商", "trade_summary": "工務1、司機6",
             "headcount": 7, "message_id": "u1"},
        ], "rejects": [], "owned": [{"site_code": "BD04", "report_date": "2026-10-30", "vendor": "未標示廠商",
                                     "message_id": "u1", "building": ""}]}, H)
    except Exception:  # noqa: BLE001
        pass
    r = call("GET", f"/api/worklog/day?site_id={site}&date=2026-10-30")

    def check():
        un = find(r.data["rows"], lambda x: x["trade"] and "工務" in x["trade"])
        return un is None or (is_null(un, "work") and is_null(un, "vendor"))
    ok("未標示廠商不當作業項目", check, lambda: r.data)
    # 親手加回的廠商不再被自動併掉
    opt = call("POST", "/api/form-options", {"site_id": site, "field": "vendor", "value": "親手加"})
    ok("新增記成 manual", lambda: opt.status == 200 and
       len(q("SELECT 1 AS x FROM form_options WHERE value=N'親手加' AND source='manual'")) == 1)


def s13_vendor_hints():
    site = CTX["site"]
    # 地端 worklog_reports.cloud_id 是 NOT NULL UNIQUE（雲端沒有這欄），補負數避免撞到同步來的資料
    ex("""INSERT INTO worklog_reports (cloud_id, site_code, report_date, building, vendor, trade_summary, supervisor,
                                      tasks, headcount, message_id, synced_at)
          VALUES (-900001, 'BD04', DATEADD(day, -1, CAST(SYSDATETIME() AS date)), '', N'預帶甲', N'電班8、B1F鋼筋2', NULL, NULL, 10, 'h1', SYSDATETIME()),
                 (-900002, 'BD04', DATEADD(day, -2, CAST(SYSDATETIME() AS date)), '', N'預帶甲', N'電班3', N'王小明', NULL, 3, 'h2', SYSDATETIME()),
                 (-900003, 'BD04', DATEADD(day, -1, CAST(SYSDATETIME() AS date)), '', N'預帶乙', N'電班3', N'王小明/李大同', NULL, 3, 'h3', SYSDATETIME())""")
    r = call("GET", f"/api/vendors/hints?site_id={site}")
    lst = r.data if isinstance(r.data, list) else []
    ha = ofind(lst, lambda x: x["vendor"] == "預帶甲")
    hb = ofind(lst, lambda x: x["vendor"] == "預帶乙")
    ok("預帶最近一次有寫的主管", lambda: r.status == 200 and isinstance(r.data, list) and g(ha, "supervisor") == "王小明", ha)
    ok("工種去人數且不動名稱裡的數字", lambda: isinstance(r.data, list) and g(ha, "trade") == "電班", ha)
    ok("兩個人名不預帶", lambda: is_null(hb, "supervisor"), hb)


def s14_sign_permissions():
    global S
    site = CTX["site"]
    co = call("POST", "/api/coordinations", {"site_id": site, "building": "辦公棟", "work_date": "2026-10-30",
                                             "meeting_date": "2026-10-30", "recorder_name": "測", "signing": True,
                                             "attendees": [], "findings": []}).data
    b = f"/api/sign/coordination/{g(co, 'coordination_id')}"
    d = call("GET", b).data
    slots = g(d, "slots") or []
    call("POST", f"{b}/sign", {"slot_key": g(slots, 0, "key"), "signer_name": "主管甲", "image": png(201)})
    worker = worker_session()
    S = worker
    ok("別的帳號不能清別人的簽名", lambda: call("POST", f"{b}/undo", {"slot_key": g(slots, 0, "key")}).status == 403)
    ok("別的帳號不能提前完成", lambda: call("POST", f"{b}/finish", {}).status == 403)
    for i in range(1, len(slots)):
        call("POST", f"{b}/sign", {"slot_key": g(slots, i, "key"), "signer_name": f"簽{i}", "image": png(210 + i)})
    ok("自己的簽名可以重簽", lambda: call("POST", f"{b}/undo", {"slot_key": g(slots, 1, "key")}).status == 200)
    call("POST", f"{b}/sign", {"slot_key": g(slots, 1, "key"), "signer_name": "簽1", "image": png(230)})
    ok("全部簽完任何帳號都能完成", lambda: call("POST", f"{b}/finish", {}).status == 200)
    S = ADMIN


def s15_photos_in_pdf():
    site, form = CTX["site"], CTX["form"]
    ph, bomb_file = CTX["fixtures"]
    a, b, c = upload(ph[0]), upload(ph[1]), upload(ph[2])
    bad = upload(ph[3], "x.webp")
    fp = call("POST", "/api/inspections", {
        "site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30", "inspector_name": "測",
        "vendor_name": "照片甲", "signing": True, "results": [], "findings": [
            {"description": "只有改善前", "hazard_code": "OTHER", "action_type": "scheduled", "due_date": "2026-11-30",
             "photo_before": f"{a}\n{b}\n{c}"},
            {"description": "前後都有", "hazard_code": "OTHER", "action_type": "onsite", "photo_before": a,
             "photo_after": f"{b}\n{c}"},
            {"description": "壞檔加不支援", "hazard_code": "OTHER", "action_type": "scheduled", "due_date": "2026-11-30",
             "photo_before": f"{bad}\n/api/file/photos/nope.jpg"},
        ]}).data
    bb = f"/api/sign/inspection/{g(fp, 'inspection_id')}"
    dd = call("GET", bb).data
    call("POST", f"{bb}/sign", {"slot_key": g(dd, "slots", 0, "key"), "signer_name": "測", "image": png(260)})
    t0 = time.time()
    fin = call("POST", f"{bb}/finish", {})
    ok("含照片可完成", lambda: fin.status == 200, fin.data)
    pdf = call("GET", g(fin.data, "pdf_url"))
    ok("含照片 PDF 超過舊上限仍下載得到", lambda: pdf.status == 200 and blen(pdf.data) > 4 * MiB, lambda: blen(pdf.data))
    save_out("photo.pdf", pdf.data)
    info("PDF", blen(pdf.data), "ms", int((time.time() - t0) * 1000))
    rep = call("GET", "/api/findings/report?days=9999")
    ok("改善紀錄含照片", lambda: rep.status == 200 and blen(rep.data) > 4 * MiB, lambda: blen(rep.data))
    save_out("report.pdf", rep.data)
    none = call("GET", "/api/findings/report?days=1&status=closed&site_id=999999")
    ok("沒有缺失也產得出", lambda: none.status == 200 and blen(none.data) > 1000)
    uniq = [upload(distinct_jpeg(ph[0], i)) for i in range(30)]
    js = lambda v: "" if v is None else str(v)  # noqa: E731  Array.join 把 undefined 當空字串
    big = "\n".join(js(u) for u in uniq) + "\n" + f"{uniq[0]}" + "\n" + f"{uniq[1]}"
    fq = call("POST", "/api/inspections", {
        "site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30", "inspector_name": "測",
        "vendor_name": "超量甲", "signing": True, "results": [],
        "findings": [{"description": "超量照片", "hazard_code": "OTHER", "action_type": "scheduled",
                      "due_date": "2026-11-30", "photo_before": big}]}).data
    bq = f"/api/sign/inspection/{g(fq, 'inspection_id')}"
    dq = call("GET", bq).data
    call("POST", f"{bq}/sign", {"slot_key": g(dq, "slots", 0, "key"), "signer_name": "測", "image": png(261)})
    t1 = time.time()
    fq2 = call("POST", f"{bq}/finish", {})
    pq = call("GET", g(fq2.data, "pdf_url"))
    info("超量 PDF", blen(pq.data), "ms", int((time.time() - t1) * 1000))
    ok("超量也不超過串流上限", lambda: blen(pq.data) < 20 * MiB, lambda: blen(pq.data))
    ok("容量內的照片有放進去", lambda: blen(pq.data) > 10 * MiB, lambda: blen(pq.data))
    bomb = upload(bomb_file, "b.png")
    other = "/api/file/signatures/x.png"
    fb = call("POST", "/api/inspections", {
        "site_id": site, "building": "辦公棟", "form_code": form, "inspect_date": "2026-10-30", "inspector_name": "測",
        "vendor_name": "炸彈甲", "signing": True, "results": [],
        "findings": [{"description": "超大PNG", "hazard_code": "OTHER", "action_type": "scheduled",
                      "due_date": "2026-11-30", "photo_before": f"{bomb}\n{other}"}]}).data
    bf = f"/api/sign/inspection/{g(fb, 'inspection_id')}"
    df = call("GET", bf).data
    call("POST", f"{bf}/sign", {"slot_key": g(df, "slots", 0, "key"), "signer_name": "測", "image": png(262)})
    ff = call("POST", f"{bf}/finish", {})
    ok("超大 PNG 不影響完成", lambda: ff.status == 200, ff.data)
    fbp = call("GET", g(ff.data, "pdf_url"))
    ok("超大 PNG 沒有被解壓", lambda: fbp.status == 200 and blen(fbp.data) < 3 * MiB, lambda: blen(fbp.data))
    save_out("bomb.pdf", fbp.data)
    save_out("over.pdf", pq.data)


# ---------------------------------------------------------------------------
# 地端專屬：監視器遠端判讀入口（/api/cctv-review/*，搬到資訊處主機後判讀電腦用）
# 測試站設了假的 CCTV_SNAP_SOURCES 與 CCTV_REVIEW_TOKEN（run_test_server.cmd）
# ---------------------------------------------------------------------------
RH = {"authorization": "Bearer review-t0ken-0123456789abcdef-e2e"}
UPLOAD_TEST = os.path.join(TMP, "safetyops_test", "uploads")


def s16_cctv_review():
    def rc(method, p, body=None, headers=None):
        return raw_call(method, p, body, headers, sess=new_session())

    probe = rc("GET", "/api/cctv-review/pending", headers=RH)
    if probe.status == 404:
        for n in ("判讀入口：無權杖 401", "判讀入口：錯誤權杖 401", "判讀入口：清單只列檔案存在的截圖、不含伺服器路徑",
                  "判讀入口：取圖", "判讀入口：路徑跑出上傳資料夾的截圖 404", "判讀入口：驗證失敗整批不寫",
                  "判讀入口：交回結果寫入、帶出法條", "判讀入口：摘要"):
            skip(n, "這台沒有設 CCTV_SNAP_SOURCES／CCTV_REVIEW_TOKEN（測試站 run_test_server.cmd 有設）")
        return
    ok("判讀入口：無權杖 401", lambda: rc("GET", "/api/cctv-review/pending").status == 401)
    ok("判讀入口：錯誤權杖 401",
       lambda: rc("GET", "/api/cctv-review/pending", headers={"authorization": "Bearer wrong"}).status == 401)

    # 準備截圖：一張真的檔、一張檔案不在、一張路徑想跑出上傳資料夾
    site = os.environ.get("E2E_CCTV_SITE", "BD04")
    day = tpe_today()
    rel = f"cctv/{site}/{day}/e2e_T-1.jpg"
    full = os.path.join(UPLOAD_TEST, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(CTX["fixtures"][0][3], "rb") as f:
        jpg = f.read()
    with open(full, "wb") as f:
        f.write(jpg)
    ids = {}
    for key, path in (("ok", rel), ("missing", f"cctv/{site}/{day}/e2e_missing.jpg"),
                      ("escape", "../../e2e_escape.jpg")):
        ex("INSERT INTO cctv_snapshots (site_code, camera, camera_label, slot, taken_at, file_path, created_at) "
           "VALUES (?, ?, NULL, 0, ?, ?, ?)", site, f"T-{key}", datetime.now(), path, datetime.now())
        ids[key] = q1("SELECT MAX(id) AS id FROM cctv_snapshots")["id"]

    pend = rc("GET", f"/api/cctv-review/pending?date={day}", headers=RH)
    listed = [x.get("snapshot_id") for x in (g(pend.data, "pending") or [])]
    ok("判讀入口：清單只列檔案存在的截圖、不含伺服器路徑",
       lambda: pend.status == 200 and ids["ok"] in listed and ids["missing"] not in listed
       and ids["escape"] not in listed and "image_path" not in json.dumps(pend.data)
       and UPLOAD_TEST.replace("\\", "\\\\") not in json.dumps(pend.data),
       lambda: (pend.status, listed, ids))
    img = rc("GET", f"/api/cctv-review/image/{ids['ok']}", headers=RH)
    ok("判讀入口：取圖", lambda: img.status == 200 and img.data == jpg, lambda: img.status)
    ok("判讀入口：路徑跑出上傳資料夾的截圖 404",
       lambda: rc("GET", f"/api/cctv-review/image/{ids['escape']}", headers=RH).status == 404)

    bad = {"results": [
        {"snapshot_id": ids["ok"], "usable": True, "risk_level": 2,
         "hazards": [{"category": "高處墜落", "severity": 2, "description": "開口邊緣無護欄"}]},
        {"snapshot_id": ids["ok"], "usable": True, "hazards": [{"category": "自創類別", "severity": 1,
                                                                 "description": "x"}]}]}
    rb = rc("POST", "/api/cctv-review/record", bad, headers=RH)
    ok("判讀入口：驗證失敗整批不寫",
       lambda: rb.status == 400 and q1("SELECT COUNT(*) AS n FROM cctv_hazard_reviews WHERE snapshot_id=?",
                                       ids["ok"])["n"] == 0, lambda: (rb.status, rb.data))
    good = {"results": [{"snapshot_id": ids["ok"], "usable": True, "scene": "e2e", "people_count": 1,
                         "hazards": [{"category": "高處墜落", "severity": 3, "description": "開口邊緣無護欄有人作業",
                                      "box": [0.1, 0.2, 0.4, 0.6]}]}]}
    rg = rc("POST", "/api/cctv-review/record", good, headers=RH)
    row = lambda: q1("SELECT f.category, f.severity, f.basis, f.box_w FROM cctv_hazard_findings f "
                     "JOIN cctv_hazard_reviews r ON r.id=f.review_id WHERE r.snapshot_id=?", ids["ok"])
    ok("判讀入口：交回結果寫入、帶出法條",
       lambda: rg.status == 200 and row()["category"] == "高處墜落" and row()["severity"] == 3
       and bool(row()["basis"]) and abs(float(row()["box_w"]) - 0.3) < 1e-6,
       lambda: (rg.status, rg.data, row()))
    sm = rc("GET", f"/api/cctv-review/summary?date={day}", headers=RH)
    ok("判讀入口：摘要", lambda: sm.status == 200 and "高處墜落" in (sm.data.decode("utf-8") if isinstance(
        sm.data, bytes) else str(sm.data)), lambda: sm.data)
    try:
        os.remove(full)
    except OSError:
        pass


def s18_cctv_library():
    """危害資料庫（/api/cctv-hazards/library）：累積的判讀依「同一處」整理、只算最新判讀、
    查核以處計、標出還在不在、可匯出。"""
    names = ["危害資料庫：同畫面同類別框重疊算一處、不重疊另算一處", "危害資料庫：被重判取代的舊版判讀不計",
             "危害資料庫：查核以處計（取最近一次查核、查核後又看到幾次）、可依查核結果篩選",
             "危害資料庫：關鍵字與嚴重度篩選", "危害資料庫：期間只篩看到的處、處編號不變、日期格式錯 400",
             "危害資料庫：持續中／已不見與篩選、排序", "危害資料庫：未登入 401",
             "危害資料庫：匯出 CSV（一次一列、含該處狀態與查核說明）", "危害資料庫：匯出要登入",
             "危害資料庫：確認屬實後帶出缺失單號與狀態、可依屬實篩選"]
    if raw_call("GET", "/api/cctv-hazards/library", sess=ADMIN).status == 404:
        for n in names:
            skip(n, "這台沒有設 CCTV_SNAP_SOURCES（測試站 run_test_server.cmd 有設）")
        return
    site = os.environ.get("E2E_CCTV_SITE", "BD04")
    now = datetime.now().replace(microsecond=0)
    yday = now - timedelta(days=1)

    def snap(at):
        ex("INSERT INTO cctv_snapshots (site_code, camera, camera_label, slot, taken_at, file_path, created_at) "
           "VALUES (?, 'L-1', N'e2e 資料庫', 0, ?, ?, ?)", site, at, f"cctv/{site}/e2e_lib_{at:%Y%m%d%H%M%S}.jpg", at)
        return q1("SELECT MAX(id) AS id FROM cctv_snapshots")["id"]

    def review(sid, ver, at):
        ex("INSERT INTO cctv_hazard_reviews (snapshot_id, prompt_version, reviewer, reviewed_at, usable, risk_level) "
           "VALUES (?, ?, N'排程判讀', ?, 1, 2)", sid, ver, at)
        return q1("SELECT MAX(id) AS id FROM cctv_hazard_reviews")["id"]

    def finding(rid, cat, sev, desc, box):
        ex("INSERT INTO cctv_hazard_findings (review_id, category, severity, description, box_x, box_y, box_w, box_h) "
           "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rid, cat, sev, desc, *box)
        return q1("SELECT MAX(id) AS id FROM cctv_hazard_findings")["id"]

    # 前天只出現一次的外露鋼筋（之後三輪都沒再看到）；同一堆廢料連三輪都被判到（昨天一次、今天兩次，
    # 框略有出入）；今天另一處不重疊；昨天那張另有一筆舊版判讀（已被 v2 取代，不該計數）
    s0 = snap((now - timedelta(days=2)).replace(hour=9, minute=0))
    sr = snap((now - timedelta(days=5)).replace(hour=9, minute=0))
    fr = finding(review(sr, "v2", now - timedelta(days=5)), "物料堆置", 1, "e2e另一側鋼管散置", (0.70, 0.10, 0.20, 0.20))
    s1, s2, s3 = snap(yday.replace(hour=9, minute=0)), snap(now.replace(hour=1, minute=0)), snap(now.replace(hour=2, minute=0))
    fx = finding(review(s0, "v2", now - timedelta(days=2)), "穿刺", 1, "e2e牆腳外露鋼筋", (0.40, 0.40, 0.10, 0.10))
    old = review(s1, "v0", yday - timedelta(hours=1))
    finding(old, "感電", 3, "e2e舊版判讀的項目", (0.1, 0.1, 0.2, 0.2))
    f1 = finding(review(s1, "v2", yday), "物料堆置", 1, "e2e通道旁廢模板堆置", (0.10, 0.50, 0.30, 0.30))
    f2 = finding(review(s2, "v2", now), "物料堆置", 2, "e2e通道旁廢模板堆置變多", (0.12, 0.52, 0.30, 0.30))
    r3 = review(s3, "v2", now)
    finding(r3, "物料堆置", 1, "e2e通道旁廢模板堆置", (0.11, 0.50, 0.30, 0.30))
    f4 = finding(r3, "物料堆置", 1, "e2e另一側鋼管散置", (0.70, 0.10, 0.20, 0.20))
    # 01:00 那張在 01:30 被排除；02:00 又被拍到 → 查核後又看到 1 次
    ex("INSERT INTO cctv_hazard_checks (cctv_finding_id, status, note, checker_name, checked_at) "
       "VALUES (?, 'dismissed', N'e2e已清運', N'e2e查核員', ?)", f2, now.replace(hour=1, minute=30))

    lib = lambda qs="": raw_call("GET", "/api/cctv-hazards/library?camera=L-1" + qs, sess=ADMIN)  # noqa: E731
    r = lib()
    places = lambda x=None: (x or r).data["places"]      # noqa: E731
    keys = lambda x=None: sorted(p["key"] for p in places(x))  # noqa: E731
    one = lambda k, x=None: next(p for p in places(x) if p["key"] == k)  # noqa: E731
    big = lambda: one(f1)                                # noqa: E731
    cat = lambda c: next(x for x in r.data["summary"]["by_category"] if x["category"] == c)  # noqa: E731
    ok(names[0], lambda: r.status == 200 and r.data["total"] == 3 and big()["times"] == 3 and big()["days"] == 2
       and big()["span_days"] == 2 and big()["max_severity"] == 2
       and big()["first_seen"][:10] == yday.date().isoformat()
       and len(big()["sightings"]) == 3 and sorted(p["times"] for p in places()) == [1, 2, 3], lambda: r.data)
    ok(names[1], lambda: not any(c["category"] == "感電" for c in r.data["summary"]["by_category"])
       and "e2e舊版" not in json.dumps(r.data, ensure_ascii=False), lambda: r.data["summary"])
    rd, ru = lib("&status=dismissed"), lib("&status=unchecked")
    ok(names[2], lambda: big()["status"] == "dismissed" and big()["check"]["note"] == "e2e已清運"
       and big()["seen_after"] == 1 and one(fr)["status"] == "unchecked" and one(fr)["check"] is None
       and cat("物料堆置")["dismissed"] == 1 and cat("物料堆置")["unchecked"] == 1 and cat("物料堆置")["places"] == 2
       and r.data["summary"]["confirmed"] == 0 and r.data["summary"]["dismissed"] == 1
       and keys(rd) == [f1] and keys(ru) == sorted([fx, fr])
       and lib("&status=xx").status == 400, lambda: (r.data["summary"], rd.data, ru.data))
    rq, rs = lib("&q=" + quote("鋼管")), lib("&sev=2")
    ok(names[3], lambda: keys(rq) == [fr] and keys(rs) == [f1], lambda: (rq.data, rs.data))
    rt = lib(f"&date_from={now.date().isoformat()}")
    ok(names[4], lambda: keys(rt) == sorted([f1, fr]) and one(f1, rt)["range_times"] == 2
       and one(f1, rt)["times"] == 3 and one(fr, rt)["range_times"] == 1 and one(fr, rt)["times"] == 2
       and rt.data["summary"]["places"] == r.data["summary"]["places"] - 1
       and rt.data["summary"]["new_places"] is not None and r.data["summary"]["new_places"] is None
       and lib("&date_from=2026-13-40").status == 400
       and lib(f"&date_from={now.date().isoformat()}&date_to={yday.date().isoformat()}").status == 400,
       lambda: rt.data)
    ra, rg, rp = lib("&active=active"), lib("&active=gone"), lib("&sort=span")
    ok(names[5], lambda: big()["active"] is True and big()["missed"] == 0 and big()["recurring"] is False
       and one(fr)["active"] is True and one(fr)["recurring"] is True and one(fr)["span_days"] == 6
       and one(fx)["active"] is False and one(fx)["recurring"] is False and one(fx)["missed"] == 3
       and keys(ra) == sorted([f1, fr]) and keys(rg) == [fx]
       and [p["key"] for p in places(rp)] == [fr, f1, fx] and cat("穿刺")["active"] == 0
       and cat("物料堆置")["active"] == 2 and lib("&active=zz").status == 400, lambda: (ra.data, rg.data, rp.data))
    ok(names[6], lambda: anon("GET", "/api/cctv-hazards/library").status == 401)
    cv = raw_call("GET", "/api/cctv-hazards/library.csv?camera=L-1", sess=ADMIN)
    text = lambda: cv.data.decode("utf-8") if isinstance(cv.data, bytes) else str(cv.data)  # noqa: E731
    ok(names[7], lambda: cv.status == 200 and "text/csv" in cv.headers.get("content-type", "")
       and text().startswith("﻿處編號,") and len(text().strip().split("\r\n")) == 7
       and "e2e已清運" in text() and "e2e查核員" in text() and f"P{f1:06d}" in text()
       and ",排除,持續中," in text() and ",未查核,已不見," in text()
       and ",未查核,反覆出現," in text(), lambda: (cv.status, cv.data))
    ok(names[8], lambda: anon("GET", "/api/cctv-hazards/library.csv").status == 401)
    # 走真的「確認屬實」：開出缺失後，這一處要變成屬實，帶出缺失單號與缺失狀態
    cf = raw_call("POST", f"/api/cctv-hazards/finding/{f4}/confirm",
                  {"checker_name": "e2e查核員", "dispositions": ["scheduled"],
                   "due_date": (now.date() + timedelta(days=3)).isoformat()}, sess=ADMIN)
    rc2 = lib("&status=confirmed")
    cv2 = raw_call("GET", "/api/cctv-hazards/library.csv?camera=L-1&status=confirmed", sess=ADMIN)
    line = lambda: next(x for x in cv2.data.decode("utf-8").split("\r\n") if "F0" in x and "鋼管" in x)  # noqa: E731
    ok(names[9], lambda: cf.status == 200 and keys(rc2) == [fr] and places(rc2)[0]["status"] == "confirmed"
       and places(rc2)[0]["check"]["finding_no"] == cf.data["no"]
       and places(rc2)[0]["check"]["finding_status"] == "改善中"
       and ",屬實," + cf.data["no"] + ",改善中," in line() and ",屬實,反覆出現," in line()
       and keys(lib("&status=unchecked")) == [fx], lambda: (cf.status, cf.data, rc2.data))


def s17_today_feed():
    """首頁「今日動態」：今天的事依時間新到舊、欄位齊全、要登入；前面各節今天開／結的缺失要在裡面。"""
    r = raw_call("GET", "/api/today-feed", sess=ADMIN)
    items = lambda: r.data["items"]  # noqa: E731
    ok("今日動態：今天、依時間新到舊、欄位齊全",
       lambda: r.status == 200 and r.data["date"] == tpe_today().isoformat()
       and [x["at"] for x in items()] == sorted((x["at"] for x in items()), reverse=True)
       and all({"time", "kind", "tone", "text"} <= set(x) for x in items()), lambda: (r.status, r.data))
    ok("今日動態：前面測試今天開立／結案的缺失在列",
       lambda: any(x["kind"] in ("open", "fixed", "verified") for x in items()), lambda: r.data)
    ok("今日動態：未登入 401", lambda: anon("GET", "/api/today-feed").status == 401)


def s18b_vendors():
    """系統管理的廠商：依序編號、擋同名、停用；填報對到還在用的那一筆。"""
    add = lambda name, code="": call("POST", "/api/admin/vendors", {"code": code, "name": name})  # noqa: E731
    name = f"E2E廠商{int(time.time())}"
    a = add(name)
    v = (a.data or {}).get("vendor") or {}
    ok("廠商：代碼留空依序編號（跟填報自動建檔同一套）",
       lambda: a.status == 200 and v["code"] == f"V{v['id']:03d}", a.data)
    r = add(f" {name.lower()} ")
    ok("廠商：同名擋下並說是哪一筆", lambda: r.status == 409 and v["code"] in r.data["detail"], r.data)
    ok("廠商：名稱空白不收", add("  ").status == 400)
    b = add(name + "乙", "E2E" + str(int(time.time())))
    bid = b.data["vendor"]["id"]
    ok("廠商：自己填的代碼照用", lambda: b.status == 200 and b.data["vendor"]["code"].startswith("E2E"), b.data)
    r = call("POST", f"/api/admin/vendors/{bid}", {"name": name})
    ok("廠商：不能改成別家的名稱", lambda: r.status == 409 and v["code"] in r.data["detail"], r.data)
    ok("廠商：名稱沒變按儲存照樣成功",
       call("POST", f"/api/admin/vendors/{bid}", {"name": name + "乙"}).status == 200)
    call("POST", f"/api/admin/vendors/{v['id']}", {"active": False})
    ids = lambda: [x["id"] for x in call("GET", "/api/vendors").data]  # noqa: E731
    ok("廠商：停用後不在清單", lambda: v["id"] not in ids() and bid in ids())
    r = add(name)
    ok("廠商：停用過的同名恢復原本那筆，不另建",
       lambda: r.status == 200 and r.data["vendor"]["id"] == v["id"] and v["id"] in ids(), r.data)
    for i in (v["id"], bid):
        call("POST", f"/api/admin/vendors/{i}", {"active": False})


def s19_site_scope():
    """依工地隔離：別的工地的人看不到、改不到這個工地的缺失、單據、PDF、清單、看板與監視器；
    同工地的人照常；沒綁工地的非管理員什麼都沒有。另含 /health、設備讀數、自動登入目標檢查。"""
    global S
    site = CTX["site"]
    ex("IF NOT EXISTS (SELECT 1 FROM sites WHERE code='E2E-OTHER') "
       "INSERT INTO sites (code, name, active, sort_order) VALUES ('E2E-OTHER', N'測試別的工地', 1, 999)")
    other_site = q1("SELECT id FROM sites WHERE code='E2E-OTHER'")["id"]
    # 這個工地（BD04）的一張協議表（直接送出、有 PDF）＋一筆限期缺失
    S = ADMIN
    co = call("POST", "/api/coordinations", {**_review_base(), "findings": [
        {**REVIEW_F, "description": "隔離測試缺失", "dispositions": ["scheduled"], "due_date": "2026-12-31"}]}).data
    cid, fid = g(co, "coordination_id"), g(co, "finding_ids", 0)
    sign_finish(cid)
    key = g(q1("SELECT pdf_path FROM coordinations WHERE id=?", cid), "pdf_path") or ""
    pdf_url = "/uploads/" + key.replace("\\", "/").split("/uploads/")[-1].lstrip("/") if key else ""
    outsider = test_user("outsider", "別工地的人", "safety", other_site)
    mate = worker_session()
    nosite = test_user("nosite", "沒綁工地", "inspector", None)

    def as_(sess, method, p, body=None):
        return raw_call(method, p, body, sess=sess)

    ids = lambda sess: [x["id"] for x in (as_(sess, "GET", "/api/findings?days=3650").data or [])]  # noqa: E731
    ok("隔離：同工地看得到缺失、別的工地看不到", lambda: fid in ids(mate) and fid not in ids(outsider)
       and fid in ids(ADMIN), lambda: (fid, ids(outsider)[:5]))
    ok("隔離：別的工地不能回報改善、覆驗（當作查無此缺失）",
       lambda: as_(outsider, "POST", f"/api/findings/{fid}/fix", {"fix_note": "x"}).status == 404
       and as_(outsider, "POST", f"/api/findings/{fid}/verify", {}).status == 404)
    ok("隔離：不能替別的工地開缺失、填單",
       lambda: as_(outsider, "POST", "/api/findings", {"site_id": site, "description": "x"}).status == 404
       and as_(outsider, "POST", "/api/coordinations", {**_review_base(), "findings": []}).status == 404)
    recs = lambda sess: [r["id"] for r in (g(as_(sess, "GET", "/api/records?from=2000-01-01").data, "rows") or [])
                         if r["kind"] == "coordination"]  # noqa: E731
    ok("隔離：已填單據清單只列自己工地", lambda: cid in recs(mate) and cid not in recs(outsider))
    ok("隔離：別的工地開不了單據、PDF、PDF 檔",
       lambda: as_(outsider, "GET", f"/api/sign/coordination/{cid}").status == 404
       and as_(outsider, "GET", f"/api/coordinations/{cid}/pdf").status == 404
       and as_(outsider, "GET", f"/api/edit/coordination/{cid}").status == 404
       and (not pdf_url or as_(outsider, "GET", pdf_url).status == 404),
       lambda: (as_(outsider, "GET", f"/api/sign/coordination/{cid}").status, pdf_url))
    ok("隔離：同工地開得了 PDF 與 PDF 檔", lambda: as_(mate, "GET", f"/api/coordinations/{cid}/pdf").status == 200
       and (not pdf_url or as_(mate, "GET", pdf_url).status == 200), pdf_url)
    sites = lambda sess: [s["id"] for s in (as_(sess, "GET", "/api/sites").data or [])]  # noqa: E731
    ok("隔離：工地清單只有自己的、沒綁工地的是空的、管理員是全部",
       lambda: sites(outsider) == [other_site] and sites(nosite) == [] and {site, other_site} <= set(sites(ADMIN)))
    ok("隔離：看板只開得了自己工地", lambda: as_(outsider, "GET", f"/api/board-data/{site}").status == 404
       and as_(mate, "GET", f"/api/board-data/{site}").status == 200
       and [s["id"] for s in as_(outsider, "GET", "/api/board-sites").data] == [other_site])
    ok("隔離：別的工地的看板不帶出工務所的出工與門禁",
       lambda: (lambda d: d["worklog"]["rows"] == [] and d["headcount"] is None)(
           as_(outsider, "GET", f"/api/board-data/{other_site}").data))
    ok("隔離：缺失概況只算自己工地", lambda: as_(outsider, "GET", "/api/findings/summary").data["open"]
       == q1("SELECT COUNT(*) n FROM findings WHERE site_id=? AND status IN ('open','fixed')", other_site)["n"])
    ok("隔離：預設清單、帶入出工只限自己工地",
       lambda: as_(outsider, "GET", f"/api/form-options?site_id={site}").status == 404
       and as_(outsider, "GET", f"/api/worklog/day?site_id={site}").data["rows"] == []
       and as_(mate, "GET", f"/api/form-options?site_id={site}").status == 200)
    ok("隔離：監視器是工務所共用，別的工地看不到、本工地看得到",
       lambda: as_(outsider, "GET", "/api/cctv-hazards/library").status == 404
       and as_(mate, "GET", "/api/cctv-hazards/library").status == 200)
    ok("隔離：出工資料庫非管理員只看自己工地",
       lambda: [s["code"] for s in as_(outsider, "GET", "/api/worklog/summary").data["sites"]] in ([], ["E2E-OTHER"]))
    # 同一個工務所的工地互通：測試站要以 BUILDING_LABELS 把另一個工地代碼列進工務所（見 run 說明），
    # 並以環境變數 E2E_GROUP_SITE 告訴這支程式是哪一個代碼；沒設就略過
    group = os.environ.get("E2E_GROUP_SITE", "").strip()
    name = "隔離：同一個工務所的另一棟看得到、改得到，別的工地仍看不到"
    if not group:
        skip(name, "沒設 E2E_GROUP_SITE（測試站要另以 BUILDING_LABELS 列入該工地代碼）")
    else:
        ex("IF NOT EXISTS (SELECT 1 FROM sites WHERE code=?) "
           "INSERT INTO sites (code, name, active, sort_order) VALUES (?, N'測試同工務所另一棟', 1, 998)", group, group)
        gsite = q1("SELECT id FROM sites WHERE code=?", group)["id"]
        bldg2 = test_user("bldg2", "同工務所另一棟", "safety", gsite)
        ok(name, lambda: fid in ids(bldg2) and cid in recs(bldg2)
           and {site, gsite} <= set(sites(bldg2)) and other_site not in sites(bldg2)
           and as_(bldg2, "GET", f"/api/coordinations/{cid}/pdf").status == 200
           and as_(bldg2, "GET", f"/api/board-data/{site}").status == 200
           and as_(bldg2, "GET", "/api/cctv-hazards/library").status == 200
           and as_(mate, "GET", f"/api/board-data/{gsite}").status == 200
           and as_(bldg2, "POST", f"/api/site-board/{site}/cctv-mode", {"mode": "alerts"}).status == 200
           and fid not in ids(outsider),
           lambda: (sites(bldg2), fid in ids(bldg2), cid in recs(bldg2)))
    # 監視器確認時存的照片檔名有規則（日期-cctv-編號）：別的工地的人把檔名寫進自己的缺失，也不能「認領」
    os.makedirs(os.path.join(UPLOAD_TEST, "photos"), exist_ok=True)
    cctv_photo = "20990101-cctv-999999.jpg"
    with open(os.path.join(UPLOAD_TEST, "photos", cctv_photo), "wb") as fh:
        fh.write(bytes([0xFF, 0xD8, 0xFF, 0xE0]) + bytes(64) + bytes([0xFF, 0xD9]))   # 內容不重要，只看能不能開
    claim = as_(outsider, "POST", "/api/findings", {"site_id": other_site, "description": "認領測試",
                                                     "photo_before": f"/uploads/photos/{cctv_photo}"})
    ok("隔離：監視器照片不能靠自己缺失的照片欄認領",
       lambda: claim.status == 200 and as_(outsider, "GET", f"/uploads/photos/{cctv_photo}").status == 404
       and as_(mate, "GET", f"/uploads/photos/{cctv_photo}").status == 200, lambda: claim.status)
    ok("設備讀數要登入", lambda: anon("GET", "/api/v1/device/latest").status == 401
       and raw_call("GET", "/api/v1/device/latest", sess=ADMIN).status == 200)
    ok("健康檢查：資料庫名稱只給已登入的人", lambda: anon("GET", "/api/health").data.get("database") is None
       and TEST_DB in str(raw_call("GET", "/api/health", sess=ADMIN).data.get("database")))
    S = ADMIN


def s20_projects():
    """多個工務所各自獨立（2026-12-16 拆出第二個工務所）：第二個工務所的人看不到第一個的出工、看板、
    監視器截圖與畫面，反之亦然；管理員兩邊都看得到。

    測試站要另外設定（沒設就整段略過）：
      PROJECTS={"E2E-P2":{}}
      CCTV_SNAP_SOURCES 再加一台 {"name":"U","site":"E2E-P2","url":"http://127.0.0.1:9","channels":[1]}
      並以環境變數 E2E_PROJECT2=E2E-P2 告訴這支程式。"""
    global S
    p2 = os.environ.get("E2E_PROJECT2", "").strip()
    name = "工務所：第二個工務所與第一個雙向互不外洩"
    if not p2:
        skip(name, "沒設 E2E_PROJECT2（測試站要另設 PROJECTS 與標 site 的監視器）")
        return
    S = ADMIN
    site = CTX["site"]
    ex("IF NOT EXISTS (SELECT 1 FROM sites WHERE code=?) "
       "INSERT INTO sites (code, name, active, sort_order) VALUES (?, N'測試第二工務所', 1, 997)", p2, p2)
    ex("UPDATE sites SET active=1 WHERE code=?", p2)
    p2site = q1("SELECT id FROM sites WHERE code=?", p2)["id"]
    first = test_user("proj1", "第一工務所的人", "safety", site)
    second = test_user("proj2", "第二工務所的人", "safety", p2site)

    def as_(sess, method, p, body=None):
        return raw_call(method, p, body, sess=sess)

    today = date.today()
    for code, vendor in (("BD04", "E2E甲工務所廠商"), (p2, "E2E乙工務所廠商")):
        ex("INSERT INTO work_logs (report_date, building, vendor, headcount, site_code, fetched_at) "
           "VALUES (?, NULL, ?, 5, ?, ?)", today, vendor, code, datetime.now())
    board = lambda sess, sid: json.dumps(as_(sess, "GET", f"/api/board-data/{sid}").data, ensure_ascii=False)  # noqa: E731
    ok("工務所：看板出工只帶自己工務所的",
       lambda: "E2E甲工務所廠商" in board(first, site) and "E2E乙工務所廠商" not in board(first, site)
       and "E2E乙工務所廠商" in board(second, p2site) and "E2E甲工務所廠商" not in board(second, p2site),
       lambda: (board(second, p2site)[:300],))
    ok("工務所：別的工務所的看板、工地清單開不了",
       lambda: as_(second, "GET", f"/api/board-data/{site}").status == 404
       and as_(first, "GET", f"/api/board-data/{p2site}").status == 404
       and [x["id"] for x in as_(second, "GET", "/api/sites").data] == [p2site]
       and site not in [x["id"] for x in as_(second, "GET", "/api/sites").data])

    # 兩個工地各一張截圖（檔案放在 cctv/<工地>/<日期>/）
    day = today.isoformat()
    with open(CTX["fixtures"][0][3], "rb") as f:
        jpg = f.read()
    snap = {}
    for code, cam in (("BD04", "T-1"), (p2, "U-1")):
        rel = f"cctv/{code}/{day}/e2e_proj_{cam}.jpg"
        full = os.path.join(UPLOAD_TEST, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(jpg)
        ex("INSERT INTO cctv_snapshots (site_code, camera, camera_label, slot, taken_at, file_path, created_at) "
           "VALUES (?, ?, NULL, 0, ?, ?, ?)", code, cam, datetime.now(), rel, datetime.now())
        snap[code] = (q1("SELECT MAX(id) AS id FROM cctv_snapshots")["id"], "/uploads/" + rel)
    st = lambda sess, p: as_(sess, "GET", p).status  # noqa: E731
    ok("工務所：監視器工地清單只有自己的、管理員兩個都有",
       lambda: as_(second, "GET", "/api/branding").data.get("cctv_sites") == [p2]
       and as_(first, "GET", "/api/branding").data.get("cctv_sites") == ["BD04"]
       and {"BD04", p2} <= set(as_(ADMIN, "GET", "/api/branding").data.get("cctv_sites") or [])
       and len(as_(ADMIN, "GET", "/api/branding").data.get("projects") or []) >= 2,
       lambda: as_(second, "GET", "/api/branding").data.get("cctv_sites"))
    ok("工務所：截圖、截圖檔只開得了自己工務所的",
       lambda: st(second, f"/api/cctv-hazards/image/{snap[p2][0]}") == 200
       and st(second, f"/api/cctv-hazards/image/{snap['BD04'][0]}") == 404
       and st(first, f"/api/cctv-hazards/image/{snap['BD04'][0]}") == 200
       and st(first, f"/api/cctv-hazards/image/{snap[p2][0]}") == 404
       and st(second, f"/api/cctv-hazards/snapshot/{snap['BD04'][0]}") == 404
       and st(second, snap[p2][1]) == 200 and st(second, snap["BD04"][1]) == 404
       and st(first, snap["BD04"][1]) == 200 and st(first, snap[p2][1]) == 404,
       lambda: (st(second, f"/api/cctv-hazards/image/{snap[p2][0]}"), st(second, snap[p2][1]),
                st(first, snap[p2][1])))
    ok("工務所：即時畫面、監視器頁、危害資料庫依工地分開",
       lambda: [c["camera"] for c in as_(second, "GET", "/api/cctv/live-cameras").data["cameras"]] == ["U-1"]
       and st(second, "/api/cctv/live-cameras?site=BD04") == 404
       and st(second, "/api/cctv/live/T-1") == 404
       and as_(second, "GET", "/api/cctv-hazards").data.get("site_code") == p2
       and st(second, "/api/cctv-hazards?site=BD04") == 404
       and st(first, f"/api/cctv-hazards/library?site={p2}") == 404
       and st(second, f"/api/cctv-hazards/library?site={p2}") == 200
       and as_(second, "GET", "/api/cctv-hazards/checks").data.get("site_codes") == [p2]
       and {"BD04", p2} <= set(as_(ADMIN, "GET", "/api/cctv-hazards/checks").data.get("site_codes") or []),
       lambda: (as_(second, "GET", "/api/cctv/live-cameras").data, st(second, "/api/cctv/live/T-1")))

    # 以初判項目編號進來的路由（單項、查核單、畫框圖、確認屬實、排除）：別的工務所一律 404
    fids = {}
    for code in ("BD04", p2):
        ex("INSERT INTO cctv_hazard_reviews (snapshot_id, prompt_version, reviewer, reviewed_at, usable, risk_level) "
           "VALUES (?, N'v2', N'排程判讀', ?, 1, 3)", snap[code][0], datetime.now())
        rid = q1("SELECT MAX(id) AS id FROM cctv_hazard_reviews")["id"]
        ex("INSERT INTO cctv_hazard_findings (review_id, category, severity, description, box_x, box_y, box_w, box_h) "
           "VALUES (?, N'墜落', 3, N'e2e工務所隔離', 0.1, 0.1, 0.2, 0.2)", rid)
        fids[code] = q1("SELECT MAX(id) AS id FROM cctv_hazard_findings")["id"]
    fa, fb = fids["BD04"], fids[p2]
    ok("工務所：初判項目、查核單、畫框圖、確認、排除都擋別的工務所",
       lambda: st(second, f"/api/cctv-hazards/item/{fa}") == 404
       and st(second, f"/api/cctv-hazards/finding/{fa}/report.pdf") == 404
       and st(second, f"/api/cctv-hazards/annotated/{snap['BD04'][0]}") == 404
       and as_(second, "POST", f"/api/cctv-hazards/finding/{fa}/confirm", {}).status == 404
       and as_(second, "POST", f"/api/cctv-hazards/finding/{fa}/dismiss", {}).status == 404
       and st(first, f"/api/cctv-hazards/item/{fb}") == 404
       and st(first, f"/api/cctv-hazards/finding/{fb}/report.pdf") == 404
       and as_(first, "POST", f"/api/cctv-hazards/finding/{fb}/dismiss", {}).status == 404
       and st(second, f"/api/cctv-hazards/item/{fb}") == 200
       and st(first, f"/api/cctv-hazards/item/{fa}") == 200
       and some(as_(second, "GET", "/api/cctv-hazards/checks").data["pending"], lambda x: x["id"] == fb)
       and not some(as_(second, "GET", "/api/cctv-hazards/checks").data["pending"], lambda x: x["id"] == fa),
       lambda: (st(second, f"/api/cctv-hazards/item/{fa}"), st(second, f"/api/cctv-hazards/item/{fb}"),
                as_(second, "POST", f"/api/cctv-hazards/finding/{fa}/dismiss", {}).status))

    # 2026-12-16 審查後補的：畫面卡片、首頁動態的排除、合併清單排序、品牌設定、404 不洩漏
    cams = lambda sess: [c["camera"] for c in as_(sess, "GET", "/api/cctv-hazards").data.get("cameras") or []]  # noqa: E731
    ok("工務所：監視器頁的畫面卡片只有自己工地的畫面",
       lambda: cams(second) and all(c.startswith("U-") for c in cams(second))
       and not any(c.startswith("U-") for c in cams(first)),
       lambda: (cams(second), cams(first)))
    ok("工務所：品牌設定的工務所清單只有自己的",
       lambda: [g["primary"] for g in as_(second, "GET", "/api/branding").data.get("projects") or []] == [p2]
       and p2 not in [g["primary"] for g in as_(first, "GET", "/api/branding").data.get("projects") or []],
       lambda: (as_(second, "GET", "/api/branding").data.get("projects"),))
    ok("工務所：別的工務所的項目與不存在的項目回一樣的 404",
       lambda: as_(second, "GET", f"/api/cctv-hazards/item/{fa}").data
       == as_(second, "GET", "/api/cctv-hazards/item/999999999").data
       # 即時畫面的訊息帶畫面代號本身，換掉代號後要一樣
       and json.dumps(as_(second, "GET", "/api/cctv/live/T-1").data, ensure_ascii=False).replace("T-1", "X")
       == json.dumps(as_(second, "GET", "/api/cctv/live/NOPE-9").data, ensure_ascii=False).replace("NOPE-9", "X"),
       lambda: (as_(second, "GET", f"/api/cctv-hazards/item/{fa}").data,
                as_(second, "GET", "/api/cctv-hazards/item/999999999").data))
    sev = [x["severity"] for x in as_(ADMIN, "GET", "/api/cctv-hazards/checks").data["pending"]]
    ok("工務所：管理員的待查核合併後依嚴重度排序", lambda: sev == sorted(sev, reverse=True), lambda: sev)
    ex("INSERT INTO cctv_hazard_checks (cctv_finding_id, status, note, checker_name, checked_at) "
       "VALUES (?, 'dismissed', N'e2e工務所排除', N'e2e查核員', ?)", fa, datetime.now())
    feed = lambda sess: [x["text"] for x in as_(sess, "GET", "/api/today-feed").data["items"]]  # noqa: E731
    ok("工務所：首頁動態的監視器排除只列自己工務所的",
       lambda: not any("排除一項初判" in t for t in feed(second)) and any("排除一項初判" in t for t in feed(first)),
       lambda: [t for t in feed(second) if "監視器" in t])

    # 管理員在版頭切換工務所（cookie sops_project）：選了就只看那個工務所，其他人帶這個 cookie 沒有作用
    boss = test_user("projboss", "長官", "admin", None)

    def view(code):
        boss.cookies.set("sops_project", code, path="/")
        return boss
    ids = lambda sess: [x["id"] for x in as_(sess, "GET", "/api/sites").data]  # noqa: E731
    br = lambda sess: as_(sess, "GET", "/api/branding").data  # noqa: E731
    ok("工務所切換：管理員選第二個工務所就只看那邊（工地、監視器、待查核、看板）",
       lambda: ids(view(p2)) == [p2site]
       and br(view(p2)).get("cctv_sites") == [p2]
       and as_(view(p2), "GET", "/api/cctv-hazards/checks").data.get("site_codes") == [p2]
       and as_(view(p2), "GET", f"/api/board-data/{site}").status == 404
       and as_(view(p2), "GET", f"/api/board-data/{p2site}").status == 200
       and "E2E甲工務所廠商" not in board(view(p2), p2site),
       lambda: (ids(view(p2)), br(view(p2)).get("cctv_sites")))
    ok("工務所切換：選第一個工務所就看不到第二個",
       lambda: p2site not in ids(view("BD04")) and site in ids(view("BD04"))
       and br(view("BD04")).get("cctv_sites") == ["BD04"]
       and as_(view("BD04"), "GET", f"/api/board-data/{p2site}").status == 404,
       lambda: (ids(view("BD04")), br(view("BD04")).get("cctv_sites")))
    ok("工務所切換：選「全部」或亂填的代碼＝不限",
       lambda: {site, p2site} <= set(ids(view("ALL"))) and {site, p2site} <= set(ids(view("ZZZ-NOPE")))
       and {"BD04", p2} <= set(br(view("ALL")).get("cctv_sites") or []),
       lambda: (ids(view("ALL")), ids(view("ZZZ-NOPE"))))
    ok("工務所切換：管理員不論選哪個，切換清單都列全部工務所並帶名稱",
       lambda: {g["primary"] for g in br(view(p2)).get("projects") or []} >= {"BD04", p2}
       and all(g.get("name") for g in br(view(p2)).get("projects") or []),
       lambda: br(view(p2)).get("projects"))

    def foreign(sess):
        sess.cookies.set("sops_project", "BD04", path="/")
        return sess
    ok("工務所切換：非管理員帶這個 cookie 也看不到別的工務所",
       lambda: ids(foreign(second)) == [p2site] and br(foreign(second)).get("cctv_sites") == [p2]
       and as_(foreign(second), "GET", f"/api/board-data/{site}").status == 404,
       lambda: (ids(foreign(second)), br(foreign(second)).get("cctv_sites")))
    S = ADMIN


def s21_site_integrations():
    """工地串接狀態頁（2026-12-16）：只有管理員看得到、不帶網址帳密、跟著首頁選的工務所、複製看板寫地端覆寫。"""
    global S
    p2 = os.environ.get("E2E_PROJECT2", "").strip()
    if not p2:
        skip("工地串接狀態", "沒設 E2E_PROJECT2（同 s20）")
        return
    S = ADMIN
    site = CTX["site"]
    nobody = test_user("integ1", "一般職安", "safety", site)
    boss = test_user("integboss", "管理員", "admin", None)

    def view(code):
        boss.cookies.set("sops_project", code, path="/")
        return boss
    get = lambda sess: raw_call("GET", "/api/site-integrations", sess=sess)  # noqa: E731
    ok("串接狀態：非管理員 403", lambda: get(nobody).status == 403, lambda: get(nobody).status)
    allp = lambda: [p["primary"] for p in get(view("ALL")).data["projects"]]  # noqa: E731
    ok("串接狀態：管理員選「全部」看得到每個工務所、每個七項",
       lambda: {"BD04", p2} <= set(allp())
       and all(len(p["items"]) == 7 for p in get(view("ALL")).data["projects"]), allp)
    ok("串接狀態：選了工務所就只列那一個",
       lambda: [p["primary"] for p in get(view(p2)).data["projects"]] == [p2],
       lambda: [p["primary"] for p in get(view(p2)).data["projects"]])
    blob = lambda: json.dumps(get(view("ALL")).data, ensure_ascii=False)  # noqa: E731
    ok("串接狀態：不帶網址與密碼", lambda: "http://" not in blob() and "password" not in blob().lower(),
       lambda: blob()[:300])
    cam = lambda: next(it for p in get(view(p2)).data["projects"] for it in p["items"] if it["key"] == "cctv")  # noqa: E731
    ok("串接狀態：監視器列出第二個工務所的畫面代號",
       lambda: any(c.startswith("U-1") for c in cam()["configured"]), cam)
    post = lambda sess, body: raw_call("POST", "/api/site-integrations/copy-board", body, sess=sess)  # noqa: E731
    ok("複製看板：非管理員 403", lambda: post(nobody, {"from": "BD04", "to": p2}).status == 403)
    ok("複製看板：同一個工地 400", lambda: post(view("ALL"), {"from": p2, "to": p2}).status == 400)
    ex("UPDATE sites SET board_local=NULL WHERE code=?", p2)
    # 來源要有作業循環（測試庫的 BD04 本來是空的）：暫時放一份地端覆寫，測完還原
    src_local = q1("SELECT board_local FROM sites WHERE code='BD04'")["board_local"]
    src_cfg = json.loads(q1("SELECT board_config FROM sites WHERE code='BD04'")["board_config"] or "{}")
    ex("UPDATE sites SET board_local=? WHERE code='BD04'", json.dumps({"schedule": {
        "value": [{"start": "08:00", "end": "08:30", "label": "e2e安全早會"}],
        "base": src_cfg.get("schedule") or [], "at": "2026-01-01T00:00:00+08:00"}}, ensure_ascii=False))
    r = post(view("ALL"), {"from": "BD04", "to": p2, "sections": ["schedule"]})
    ok("複製看板：寫進目標工地的地端覆寫（雲端那份不動）",
       lambda: r.status == 200 and q1("SELECT board_local FROM sites WHERE code=?", p2)["board_local"],
       lambda: (r.status, r.data))
    ok("複製看板：目標已有內容，沒給 force 不蓋掉",
       lambda: post(view("ALL"), {"from": "BD04", "to": p2, "sections": ["schedule"]}).status == 400)
    ok("複製看板：來源是空的不複製（不把目標洗成空白）",
       lambda: post(view("ALL"), {"from": p2, "to": "BD04", "sections": ["announcements"], "force": True}).status == 400
       or bool(json.loads(q1("SELECT board_config FROM sites WHERE code=?", p2)["board_config"] or "{}")
               .get("announcements")))
    ex("UPDATE sites SET board_local=NULL WHERE code=?", p2)
    ex("UPDATE sites SET board_local=? WHERE code='BD04'", src_local)
    S = ADMIN


SECTIONS = [s01_login, s18b_vendors, s02_worklog_push, s03_coordination_signing, s04_inspection_void, s05_legacy_flow,
            s06_learning, s07_worklog_day, s08_edit_coordination, s09_closed_finding_edit, s10_pipeline_audit,
            s11_multi_photo, s12a_pdf_per_revision, s12b_revision_guard, s12c_void_rules, s12d_dispositions,
            s12e_finish_failure, s12f_export_cursor, s12g_query_and_cache, s12h_completed_docs, s12i_misc,
            s13_vendor_hints, s14_sign_permissions, s15_photos_in_pdf, s16_cctv_review, s18_cctv_library,
            s17_today_feed, s19_site_scope, s20_projects, s21_site_integrations]


def summary(note=""):
    p = sum(1 for s, _ in LOG if s == "PASS")
    f = sum(1 for s, _ in LOG if s == "FAIL")
    k = sum(1 for s, _ in LOG if s == "SKIP")
    print(f"summary: {p} pass, {f} fail, {k} skip" + (f" ({note})" if note else ""), flush=True)


def main():
    global DB
    # 1) 資料庫守門：一定要是測試庫
    # LocalDB 閒置會自動停，第一次連線要等它冷啟動，逾時就再試
    err = None
    for _ in range(3):
        try:
            DB = pyodbc.connect(CONN_STR, autocommit=True, timeout=60)
            name = DB.cursor().execute("SELECT DB_NAME()").fetchone()[0]
            err = None
            break
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(2)
    if err is not None:
        print("ABORT 連不到測試資料庫：", err)
        summary("aborted")
        return
    if name != TEST_DB:
        print(f"ABORT 連到的資料庫是 {name}，不是 {TEST_DB}，不動任何資料")
        summary("aborted")
        return
    # 2) 服務守門：測試站要活著，而且用的也是測試庫。/api/health 只對已登入的人回報資料庫名稱，
    #    先用測試庫的 admin 登入（連到的若不是測試站，這組密碼登不進去，資料庫名稱空白 → 照樣中止）
    try:
        login(ADMIN, "admin", "admin1234")
        h = ADMIN.get(BASE + "/api/health", timeout=15).json()
    except Exception as e:  # noqa: BLE001
        print(f"ABORT 測試站 {BASE} 沒有回應（{type(e).__name__}），不動任何資料")
        summary("aborted")
        return
    if TEST_DB not in str(h.get("database", "")):
        print(f"ABORT {BASE} 用的資料庫是「{h.get('database')}」，不是 {TEST_DB}，不動任何資料")
        summary("aborted")
        return
    info(f"# base={BASE} db={name} server_db={h.get('database')}")
    # 3) 清資料、準備照片檔
    reset()
    CTX["fixtures"] = fixtures()
    info("# reset ok; fixtures:", FIX_DIR, "; pdf out:", OUT_DIR)
    for fn in SECTIONS:
        section(fn)
    info("done")
    summary()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print("ERROR", type(e).__name__, e)
        summary("error")
    sys.exit(0)
