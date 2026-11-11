# -*- coding: utf-8 -*-
"""一次性搬遷：雲端（Netlify Postgres＋Netlify Blobs）→ 地端（SQL Server＋上傳資料夾）。

雲端退場前把整個資料庫與檔案（缺失照片、手寫簽名、表單 PDF）搬進地端。
可以重複執行：資料以 cloud_id／自然鍵 upsert，檔案以 sha256 比對、已存在就跳過，
所以正式切換前一天先跑一次，切換當下再跑一次補差額即可。

用法（在專案根目錄執行）
------------------------
    # 先看計畫：各表筆數、要搬幾個檔、多大。不寫資料庫、不寫檔案
    python backend/tools/migrate_cloud.py --dry-run

    # 搬進測試資料庫（預設 SafetyOps_Test、上傳資料夾 %TEMP%\\safetyops_test\\uploads）
    python backend/tools/migrate_cloud.py --target-db SafetyOps_Migrate --create-db \\
        --upload-dir %TEMP%\\safetyops_migrate\\uploads

    # 本機測試：檔案改從資料夾讀（資料夾內的相對路徑＝blob key，如 photos/20261103-xxx.jpg）
    python backend/tools/migrate_cloud.py --source-blobs-dir D:\\blobs_fixture ...

    # 正式：一定要明講，而且要自己指定上傳資料夾
    python backend/tools/migrate_cloud.py --target-db SafetyOps --i-mean-production \\
        --upload-dir C:\\...\\backend\\onprem\\uploads

最後一定印出驗證報告：各表雲端筆數 vs 地端筆數、檔案應有／實有、
指向不存在檔案的資料列。有任何缺漏時結束碼為 2。

帳密來源（不接受命令列參數、不寫進任何檔案）
--------------------------------------------
先讀行程環境變數，沒有再讀 Windows 使用者環境變數（HKCU\\Environment，
設完不必重開終端機）：

    NETLIFY_DATABASE_URL   雲端 Postgres 連線字串（Netlify 站台 → Site configuration →
                           Environment variables，Netlify DB 擴充自動建立的那一個）
    NETLIFY_SITE_ID        站台 ID（Site configuration → General → Site details →
                           Site information 的「Site ID」／Project ID）
    NETLIFY_BLOBS_TOKEN    Netlify 個人存取權杖（右上頭像 → User settings →
                           Applications → Personal access tokens → New access token）。
                           搬完就到同一頁撤銷。

雲端連線一律唯讀（set_session(readonly=True)），本工具不會改雲端任何東西。

Netlify Blobs 怎麼在函式外讀
----------------------------
@netlify/blobs（v8，本站用的版本）在函式外以 getStore({name, siteID, token}) 存取時，
走的就是下面這組 HTTP API（見 netlify/primitives 的 packages/blobs/src/client.ts、
store.ts、util.ts）：

    儲存區名稱      getStore("safety-files") 在 API 上叫 "site:safety-files"
                   （SITE_STORE_PREFIX = "site:"；預覽部署的 "deploy:<id>" 不搬）
    讀一個 blob     GET https://api.netlify.com/api/v1/blobs/{site_id}/{store}/{key}
                   Authorization: Bearer <token>
                   Accept: application/json;type=signed-url
                   → 200 {"url": "<簽章網址>"}，再對簽章網址 GET（不帶權杖）取內容；404＝不存在
    列出 blob       GET https://api.netlify.com/api/v1/blobs/{site_id}/{store}?prefix=&cursor=
                   → {"blobs": [{"key", "etag", ...}], "directories": [], "next_cursor"}
    中繼資料        HEAD 同一網址，標頭 netlify-blobs-metadata（"b64;" + base64 JSON）

這層包在 BlobSource 介面後面（get/list），本機測試換成 FolderBlobs，
日後 API 變了也只改 NetlifyBlobsApi 一個類別。

路徑對應（雲端 → 地端）
-----------------------
雲端檔案都在一個 Blobs 儲存區 safety-files，資料庫存的是：
    findings.photo_before/after  換行分隔的 "/api/file/photos/<名>"
    signatures.image_key         "/api/file/signatures/<名>"
    inspections/coordinations/form_revisions.pdf_key   "pdf/INSP-000123[-rN].pdf"（不帶前綴）
    form_revisions.snapshot      修改前內容的 JSON，裡面同樣有上面三種路徑
地端：
    photos/<名>      → <upload-dir>/photos/<名>，欄位值 "/uploads/photos/<名>"
                       （與 /api/upload/photo、/uploads/{subpath} 同一套）
    signatures/<名>  → <upload-dir>/signatures/<名>，image_path 存檔案路徑
    pdf/<名>         → <upload-dir>/pdf/cloud/<名>，pdf_path 存檔案路徑
                       另放 cloud/ 子資料夾：雲端 PDF 以雲端 id 命名（INSP-000003.pdf），
                       地端 id 不同，同名放一起遲早蓋到地端自己產的檔
    其他 key         → <upload-dir>/cloud/<key>（僅 --include-orphans 時才搬）
image_path／pdf_path 的寫法比照 app：上傳資料夾在 backend/onprem 底下就存相對
backend/onprem 的路徑（"uploads/signatures/x.png"），不在就存絕對路徑——app 讀取時是
os.path.join(BASE_DIR, 值)，兩種都讀得到。雲端時期的 id（F000123、INSP-000003）
在地端會換成地端流水號，cloud_id 欄保留雲端 id。

地端沒有對應欄位的雲端資料（例如出工回報的 LINE 原文 raw、回報人 reporter）
另存成 JSONL 到 --archive-dir（預設 %LOCALAPPDATA%\\SafetyOps\\cloud_archive\\<資料庫名>），
不放進上傳資料夾（那裡登入者都讀得到），也不准放在專案資料夾裡（公開 repo）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator, Optional
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

ONPREM_DIR = Path(__file__).resolve().parents[1] / "onprem"
REPO_ROOT = Path(__file__).resolve().parents[2]
TZ = ZoneInfo("Asia/Taipei")
FILE_PREFIX = "/api/file/"
NOTE_URL_RE = re.compile(r"/api/file/[^\s、；，,()（）]+")   # 自由文字裡的檔案網址
ORPHAN = object()   # doc_key 對不到地端單據
MANIFEST_NAME = ".migrate_manifest.json"
STORE_NAME = "site:safety-files"

# 搬遷順序（外鍵依賴）。device_readings 刻意不搬：雲端那張表是地端收集程式自己推上去的，
# 地端本來就有原始資料，而且沒有 cloud_id 可對帳。
TABLES = ["sites", "vendors", "users", "form_templates", "form_items",
          "inspections", "coordinations", "inspection_results", "coordination_attendees",
          "findings", "signatures", "form_revisions", "form_options",
          "worklog_reports", "worklog_trades", "worklog_trade_aliases", "worklog_rejects"]
SKIPPED_TABLES = {"device_readings": "地端收集程式推上雲端的副本，地端已有原始資料；地端表無 cloud_id 可對帳"}
# 雲端欄名 → 地端欄名
RENAMED = {"pdf_key": "pdf_path", "image_key": "image_path"}


# ==========================================================================
# 設定與安全檢查（必須在 import app.db 之前完成：它在 import 時就讀環境變數）
# ==========================================================================
def secret(name: str) -> str:
    """環境變數，沒有就讀 Windows 使用者變數（設完不必重開終端機）。"""
    v = os.environ.get(name)
    if v:
        return v
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                return str(winreg.QueryValueEx(k, name)[0] or "")
        except OSError:
            return ""
    return ""


def parse_args(argv=None):
    tmp = os.environ.get("TEMP") or os.environ.get("TMP") or "."
    ap = argparse.ArgumentParser(description="雲端 → 地端一次性搬遷（可重複執行）")
    ap.add_argument("--target-db", default="SafetyOps_Test",
                    help="地端資料庫名稱（預設 SafetyOps_Test）。SafetyOps 需另加 --i-mean-production")
    ap.add_argument("--i-mean-production", action="store_true", help="允許寫入正式資料庫 SafetyOps")
    ap.add_argument("--mssql-server", default=os.environ.get("MSSQL_SERVER") or r"(localdb)\MSSQLLocalDB")
    ap.add_argument("--create-db", action="store_true", help="目標資料庫不存在時建立")
    ap.add_argument("--upload-dir", default=None,
                    help=r"地端上傳資料夾（預設 %%TEMP%%\safetyops_test\uploads；正式必須指定）")
    ap.add_argument("--archive-dir", default=None,
                    help=r"地端沒有欄位的雲端資料另存處（預設 %%LOCALAPPDATA%%\SafetyOps\cloud_archive\<db>）")
    ap.add_argument("--source-blobs-dir", default=None, help="檔案改從本機資料夾讀（測試用）")
    ap.add_argument("--blobs-store", default=STORE_NAME, help=f"Blobs 儲存區 API 名稱（預設 {STORE_NAME}）")
    ap.add_argument("--include-orphans", action="store_true",
                    help="資料庫沒引用的 blob（舊版照片、brand/ 等，wallboard/ 快取除外）也搬：photos/、signatures/ 照常對應，其他放 <upload-dir>/cloud/")
    ap.add_argument("--workers", type=int, default=8, help="同時下載數（預設 8）")
    ap.add_argument("--probe", type=int, default=20, help="dry-run 時來源不給大小就抽樣下載幾個檔估算（預設 20，0＝不抽樣）")
    ap.add_argument("--dry-run", action="store_true", help="只印計畫，不寫資料庫、不寫檔案")
    a = ap.parse_args(argv)

    if a.target_db.strip().lower() == "safetyops" and not a.i_mean_production:
        ap.error("目標是正式資料庫 SafetyOps：確定要寫入請加 --i-mean-production")
    if a.i_mean_production and not a.upload_dir:
        ap.error("寫入正式資料庫時必須以 --upload-dir 明確指定上傳資料夾")
    a.upload_dir = os.path.realpath(os.path.expandvars(
        a.upload_dir or os.path.join(tmp, "safetyops_test", "uploads")))
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    a.archive_dir = os.path.abspath(os.path.expandvars(
        a.archive_dir or os.path.join(base, "SafetyOps", "cloud_archive", a.target_db)))
    if _inside(a.archive_dir, str(REPO_ROOT)):
        ap.error("--archive-dir 不可在專案資料夾內（公開 repo，原文含人名）")
    return a


def _inside(path: str, root: str, resolve: bool = True) -> bool:
    """path 是否在 root 底下。resolve=False 只做字面比對：搬檔時多條執行緒同時建資料夾，
    對尚未建好的路徑做 realpath 結果不穩定（實測偶發誤判越界）；key 已先經 safe_key
    擋掉 ..、反斜線與磁碟代號，字面比對就足夠。"""
    f = os.path.realpath if resolve else os.path.normpath
    p, r = os.path.normcase(f(path)), os.path.normcase(f(root))
    return p == r or p.startswith(r.rstrip("\\/") + os.sep)


def configure_env(a) -> None:
    for k in ("DATABASE_URL", "DB_BACKEND"):
        if os.environ.pop(k, None):
            print(f"[注意] 已忽略環境變數 {k}：本工具只依 --target-db 決定目標")
    os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"       # 不讀 .env.onprem（裡面指的是正式庫）
    os.environ["MSSQL_DATABASE"] = a.target_db
    os.environ["MSSQL_SERVER"] = a.mssql_server
    os.environ["UPLOAD_DIR"] = a.upload_dir
    sys.path.insert(0, str(ONPREM_DIR))


# ==========================================================================
# 檔案來源
# ==========================================================================
class BlobSource:
    """雲端檔案來源。key 是 Blobs 的 key（如 photos/20261103-xxx.jpg）。"""
    label = "?"

    def get(self, key: str) -> Optional[bytes]:
        raise NotImplementedError

    def list(self, prefix: str = "") -> Iterator[tuple]:
        """逐一產生 (key, size 或 None)。"""
        raise NotImplementedError


class FolderBlobs(BlobSource):
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.label = f"本機資料夾 {self.root}"
        if not os.path.isdir(self.root):
            raise SystemExit(f"--source-blobs-dir 不存在：{self.root}")

    def _path(self, key: str) -> Optional[str]:
        p = os.path.realpath(os.path.join(self.root, key))
        return p if _inside(p, self.root) else None

    def get(self, key):
        p = self._path(key)
        if not p or not os.path.isfile(p):
            return None
        with open(p, "rb") as f:
            return f.read()

    def list(self, prefix=""):
        for dirpath, _dirs, files in os.walk(self.root):
            for n in files:
                full = os.path.join(dirpath, n)
                key = os.path.relpath(full, self.root).replace("\\", "/")
                if key.startswith(prefix):
                    yield key, os.path.getsize(full)


class NetlifyBlobsApi(BlobSource):
    API = "https://api.netlify.com/api/v1/blobs"
    SIGNED = "application/json;type=signed-url"

    def __init__(self, site_id: str, token: str, store: str, api: Optional[str] = None):
        import requests
        self.s = requests.Session()
        self.plain = requests.Session()            # 簽章網址不可帶 Netlify 權杖
        self.s.headers["authorization"] = f"Bearer {token}"
        # api 只給測試用（NETLIFY_BLOBS_API_URL 指向本機假伺服器），正式一律 api.netlify.com
        self.base = f"{(api or self.API).rstrip('/')}/{quote(site_id, safe='')}/{quote(store, safe=':')}"
        self.label = f"Netlify Blobs（儲存區 {store}）"

    def _req(self, method, url, **kw):
        for attempt in range(4):
            try:
                r = self.s.request(method, url, timeout=60, **kw)
            except Exception:                       # noqa: BLE001  網路抖動：重試
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
                continue
            if r.status_code == 401 or r.status_code == 403:
                raise SystemExit("Netlify Blobs 權杖被拒（401/403）：檢查 NETLIFY_BLOBS_TOKEN 與 NETLIFY_SITE_ID")
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            return r
        return r

    def get(self, key):
        r = self._req("GET", f"{self.base}/{quote(key, safe='/')}", headers={"accept": self.SIGNED})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        if "json" in (r.headers.get("content-type") or ""):
            url = r.json().get("url")
            if url:
                for attempt in range(4):
                    d = self.plain.get(url, timeout=120)
                    if d.status_code == 404:
                        return None
                    if d.ok:
                        return d.content
                    time.sleep(2 ** attempt)
                d.raise_for_status()
        return r.content                            # 沒走簽章網址就直接是內容

    def list(self, prefix=""):
        cursor = None
        while True:
            params = {"prefix": prefix} if prefix else {}
            if cursor:
                params["cursor"] = cursor
            r = self._req("GET", self.base, params=params)
            if r.status_code == 404:
                return
            r.raise_for_status()
            page = r.json()
            for b in page.get("blobs") or []:
                if b.get("key"):
                    yield b["key"], b.get("size")
            cursor = page.get("next_cursor")
            if not cursor:
                return


# ==========================================================================
# 路徑對應
# ==========================================================================
def safe_key(key: str) -> Optional[str]:
    k = (key or "").strip()
    if not k or "\\" in k or k.startswith("/") or ":" in k:
        return None
    parts = k.split("/")
    if any(p in ("", ".", "..") for p in parts) or len(parts) < 2:
        return None
    return k


def key_from_ref(ref: str) -> Optional[str]:
    """'/api/file/photos/x.jpg' 或 'pdf/INSP-1.pdf' → blob key；看不懂的回 None。"""
    s = (ref or "").strip()
    if s.startswith(FILE_PREFIX):
        s = s[len(FILE_PREFIX):]
    return safe_key(s)


def disk_rel(key: str) -> str:
    """blob key → 相對上傳資料夾的路徑（正斜線）。"""
    folder, rest = key.split("/", 1)
    if folder in ("photos", "signatures"):
        return key
    if folder == "pdf":
        return "pdf/cloud/" + rest
    return "cloud/" + key


class PathMap:
    def __init__(self, upload_dir: str, base_dir: str):
        self.upload_dir, self.base_dir = upload_dir, base_dir
        self.referenced: dict = {}        # key → 第一個引用處（表.cloud_id）
        self.unmapped: list = []          # 看不懂的路徑（原樣保留）

    def full(self, key: str) -> str:
        return os.path.join(self.upload_dir, *disk_rel(key).split("/"))

    def _ref(self, key, where):
        self.referenced.setdefault(key, where)

    def url(self, ref: str, where: str) -> str:
        """照片欄位的一行 → '/uploads/...'。"""
        key = key_from_ref(ref) if (ref or "").strip().startswith(FILE_PREFIX) else None
        if not key:
            if (ref or "").strip():
                self.unmapped.append((where, ref))
            return ref
        self._ref(key, where)
        return "/uploads/" + disk_rel(key)

    def note_urls(self, value: Optional[str], where: str) -> Optional[str]:
        """自由文字裡的檔案網址（覆驗退回時雲端把前次改善照片的網址串進 review_note，
        photo_after 清空）：一併搬檔並改寫成地端網址，否則這些照片會被當成孤兒不搬。"""
        if not value or FILE_PREFIX not in value:
            return value
        return NOTE_URL_RE.sub(lambda m: self.url(m.group(0), where), str(value))

    def lines(self, value: Optional[str], where: str) -> Optional[str]:
        if value is None:
            return None
        return "\n".join(self.url(s.strip(), where) if s.strip() else s
                         for s in str(value).split("\n"))

    def file_path(self, ref: Optional[str], where: str) -> Optional[str]:
        """image_path／pdf_path：寫法比照 app（見模組說明）。"""
        if not ref:
            return ref
        key = key_from_ref(ref)
        if not key:
            self.unmapped.append((where, ref))
            return ref
        self._ref(key, where)
        full = self.full(key)
        if _inside(full, self.base_dir, resolve=False):
            return os.path.relpath(full, self.base_dir).replace("\\", "/")
        return full.replace("\\", "/")

    def snapshot(self, obj, where: str, parent_key: str = ""):
        """修改紀錄快照裡的檔案路徑一併改寫（舊版簽名圖只有快照引用它）。"""
        if isinstance(obj, dict):
            return {k: self.snapshot(v, where, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.snapshot(v, where, parent_key) for v in obj]
        if isinstance(obj, str):
            if parent_key == "pdf_key":
                return self.file_path(obj, where)
            if parent_key == "image_key":
                return self.file_path(obj, where)
            if FILE_PREFIX in obj:
                return self.lines(obj, where)
        return obj

    def resolve_db_value(self, value: str, photo: bool) -> str:
        """地端欄位值 → app 實際會去讀的檔案位置（驗證用）。"""
        if photo:
            return os.path.join(self.upload_dir, *value[len("/uploads/"):].split("/"))
        return os.path.join(self.base_dir, value)


# ==========================================================================
# 小工具
# ==========================================================================
def local_dt(v):
    """TIMESTAMPTZ → 台北時間（無時區）。TIMESTAMP（出工資料庫）本來就是台北時間，原樣。"""
    if isinstance(v, datetime) and v.tzinfo is not None:
        return v.astimezone(TZ).replace(tzinfo=None)
    return v


def jtext(v):
    if v is None or isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, default=str)


def slot_key_of(key: str) -> str:
    """與 forms_flow 同一條簽名格 key 規則（app.db.slot_key_of；app.db 在 main() 才載入）。"""
    from app.db import slot_key_of as rule
    return rule(key)


def slots_local(v):
    """sign_slots 裡每格的 key 照地端規則改寫，與 signatures.slot_key 對得上。
    雲端 key 是「供應商：」加廠商全名、不限長；地端欄位只有 48，長的會改成前段＋雜湊。"""
    if v is None:
        return v
    try:
        data = json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return v
    if not isinstance(data, list):
        return v
    return [{**x, "key": slot_key_of(str(x["key"]))} if isinstance(x, dict) and x.get("key") else x
            for x in data]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha(path: str) -> Optional[str]:
    if not os.path.isfile(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: Optional[float]) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def mask_dsn(dsn: str) -> str:
    try:
        u = urlsplit(dsn)
        return f"{u.hostname or '?'}{':' + str(u.port) if u.port else ''}{u.path or ''}"
    except ValueError:
        return "（無法解析）"


# ==========================================================================
# 雲端讀取
# ==========================================================================
def read_cloud(dsn: str) -> dict:
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        raise SystemExit("需要 psycopg2：conda install -c conda-forge psycopg2（或 pip install psycopg2-binary）")
    conn = psycopg2.connect(dsn, connect_timeout=30)
    conn.set_session(readonly=True)
    data = {}
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
            have = {r["table_name"] for r in cur.fetchall()}
            for t in TABLES + list(SKIPPED_TABLES):
                if t not in have:
                    data[t] = []
                    continue
                cur.execute(f"SELECT * FROM {t}")
                rows = [dict(r) for r in cur.fetchall()]
                for r in rows:
                    for k, v in r.items():
                        r[k] = local_dt(v)
                data[t] = rows
    finally:
        conn.close()
    for t in data:            # 依 id 排，輸出穩定
        if data[t] and "id" in data[t][0]:
            data[t].sort(key=lambda r: r["id"])
    return data


# ==========================================================================
# 地端寫入
# ==========================================================================
class Writer:
    def __init__(self, conn, tables, pm: PathMap, archive: list):
        self.c, self.T, self.pm, self.archive = conn, tables, pm, archive
        self.stats = {}                 # 表 → {"insert","update","skip"}
        self.cut = {}                   # 表.欄 → 截斷筆數
        self.notes = []
        self.maps = {}                  # 表 → {雲端 id: 地端 id}

    def bump(self, t, kind, n=1):
        self.stats.setdefault(t, {"insert": 0, "update": 0, "skip": 0})[kind] += n

    def fit(self, t: str, values: dict) -> dict:
        """依地端欄寬截斷（雲端是 TEXT 不限長度），截了幾筆記下來。"""
        tbl = self.T[t]
        out = {}
        for k, v in values.items():
            n = getattr(tbl.c[k].type, "length", None)
            if n and isinstance(v, str):
                from app.db import cut_nvarchar          # 已在 main() 載入，這裡只是取用
                cut = cut_nvarchar(v, n)                 # NVARCHAR 以 UTF-16 計：emoji 算 2
                if cut != v:
                    v = cut
                    self.cut[f"{t}.{k}"] = self.cut.get(f"{t}.{k}", 0) + 1
            out[k] = v
        return out

    def keep_extra(self, t: str, row: dict, ident, handled: Iterable[str] = ()):
        """地端沒有對應欄位、但雲端有值的資料另存（見模組說明）。"""
        cols = {c.name for c in self.T[t].columns} | set(RENAMED) | {"id"} | set(handled)
        extra = {k: v for k, v in row.items() if k not in cols and v not in (None, "")}
        if extra:
            self.archive.append({"table": t, "cloud_key": ident,
                                 "columns": {k: (v if isinstance(v, (str, int, float, bool, list, dict))
                                                 else str(v)) for k, v in extra.items()}})

    def existing(self, t: str, *cols) -> dict:
        from sqlalchemy import select
        tbl = self.T[t]
        key_cols = [tbl.c[c] for c in cols]
        out = {}
        for r in self.c.execute(select(tbl.c.id, *key_cols)):
            k = tuple(r[1:]) if len(cols) > 1 else r[1]
            if k is not None:
                out[k] = r[0]
        return out

    def put(self, t: str, local_id: Optional[int], values: dict) -> int:
        from sqlalchemy import insert, update
        tbl = self.T[t]
        values = self.fit(t, values)
        if local_id is None:
            res = self.c.execute(insert(tbl).values(**values))
            self.bump(t, "insert")
            return res.inserted_primary_key[0]
        self.c.execute(update(tbl).where(tbl.c.id == local_id).values(**values))
        self.bump(t, "update")
        return local_id

    def insert_many(self, t: str, rows: list):
        from sqlalchemy import insert
        for r in rows:
            self.c.execute(insert(self.T[t]).values(**self.fit(t, r)))
        self.bump(t, "insert", len(rows))

    def delete_children(self, t: str, col: str, parent_ids: list):
        from sqlalchemy import delete
        tbl = self.T[t]
        for i in range(0, len(parent_ids), 500):
            self.c.execute(delete(tbl).where(tbl.c[col].in_(parent_ids[i:i + 500])))


def placeholder_user(w: Writer) -> int:
    """同 collectors/sync_forms.sync_user_id：雲端帳號對不到時的佔位帳號（無法登入）。"""
    from sqlalchemy import insert, select
    u = w.T["users"]
    r = w.c.execute(select(u.c.id).where(u.c.username == "cloud-sync")).first()
    if r:
        return r[0]
    return w.c.execute(insert(u).values(
        username="cloud-sync", password_hash="!雲端同步專用，無法登入",
        display_name="雲端同步", role="system", active=False)).inserted_primary_key[0]


def migrate_rows(w: Writer, data: dict) -> None:
    from app.trade_class import classify_fields   # 已在 main() 載入設定之後才 import
    pm = w.pm
    lower = lambda s: (s or "").lower()   # noqa: E731  sites/vendors/users 的唯一鍵是不分大小寫定序

    # ---- 主檔：以 code／username 比對 ----
    for t in ("sites", "vendors"):
        have = {lower(k): v for k, v in w.existing(t, "code").items()}
        m = w.maps[t] = {}
        for r in data[t]:
            vals = {"code": r["code"], "name": r["name"], "active": r.get("active", True)}
            if t == "sites":
                vals.update(department=r.get("department"), sort_order=r.get("sort_order") or 0)
                if "board_config" in r:
                    vals.update(board_config=r.get("board_config"), board_revision=r.get("board_revision") or 0)
            m[r["id"]] = w.put(t, have.get(lower(r["code"])), vals)
            have[lower(r["code"])] = m[r["id"]]
            w.keep_extra(t, r, r["code"])

    have = {lower(k): v for k, v in w.existing("users", "username").items()}
    m = w.maps["users"] = {}
    kept = []
    for r in data["users"]:
        hit = have.get(lower(r["username"]))
        if hit:                         # 地端已有同名帳號（AD 或手動開的）：不動密碼與角色
            m[r["id"]] = hit
            w.bump("users", "skip")
            kept.append(r["username"])
            continue
        m[r["id"]] = have[lower(r["username"])] = w.put("users", None, {
            "username": r["username"], "password_hash": r["password_hash"],
            "display_name": r["display_name"], "employee_no": r.get("employee_no"),
            "role": r.get("role") or "inspector", "site_id": w.maps["sites"].get(r.get("site_id")),
            "active": r.get("active", True)})
    if kept:
        w.notes.append(f"users：{len(kept)} 個帳號地端已存在，沿用地端設定（密碼／角色不覆蓋）："
                       + "、".join(kept[:20]) + ("…" if len(kept) > 20 else ""))
    ph = placeholder_user(w)
    user = lambda cid: w.maps["users"].get(cid) if cid is not None else None  # noqa: E731

    # ---- 表單模板：form_code／(form_code, seq) ----
    from sqlalchemy import insert, select, update
    ft = w.T["form_templates"]
    codes = {r[0] for r in w.c.execute(select(ft.c.form_code))}
    for r in data["form_templates"]:
        vals = {k: r.get(k) for k in ("title", "short_name", "form_type", "item_count", "active")}
        vals = w.fit("form_templates", vals)
        if r["form_code"] in codes:
            w.c.execute(update(ft).where(ft.c.form_code == r["form_code"]).values(**vals))
            w.bump("form_templates", "update")
        else:
            w.c.execute(insert(ft).values(form_code=r["form_code"], **vals))
            w.bump("form_templates", "insert")
    have = w.existing("form_items", "form_code", "seq")
    m = w.maps["form_items"] = {}
    for r in data["form_items"]:
        k = (r["form_code"], r["seq"])
        m[r["id"]] = w.put("form_items", have.get(k), {
            "form_code": r["form_code"], "seq": r["seq"], "category": r.get("category"),
            "hazard_code": r.get("hazard_code"), "hazard_label": r.get("hazard_label"), "text": r["text"]})

    site = lambda cid: w.maps["sites"][cid]  # noqa: E731  雲端外鍵保證存在
    fails = {}
    for r in data["inspection_results"]:
        if r.get("result") == "fail":
            fails[r["inspection_id"]] = fails.get(r["inspection_id"], 0) + 1
    att = {}
    for r in data["coordination_attendees"]:
        att[r["coordination_id"]] = att.get(r["coordination_id"], 0) + 1

    # ---- 表單：cloud_id ----
    have = w.existing("inspections", "cloud_id")
    m = w.maps["inspections"] = {}
    for r in data["inspections"]:
        where = f"inspections#{r['id']}"
        m[r["id"]] = w.put("inspections", have.get(r["id"]), {
            "cloud_id": r["id"], "site_id": site(r["site_id"]), "building": r.get("building"),
            "form_code": r["form_code"], "inspect_date": r["inspect_date"], "location": r.get("location"),
            "vendor_name": r.get("vendor_name"), "weather": r.get("weather"),
            "inspector_id": user(r.get("inspector_id")) or ph, "inspector_name": r.get("inspector_name"),
            "status": r.get("status"), "submitted_at": r.get("submitted_at"), "approved_at": r.get("approved_at"),
            "pdf_path": pm.file_path(r.get("pdf_key"), where), "created_at": r.get("created_at"),
            "fail_count": fails.get(r["id"], 0), "sign_slots": jtext(slots_local(r.get("sign_slots"))),
            "revision": r.get("revision") or 0, "updated_at": r.get("updated_at")})
        w.keep_extra("inspections", r, r["id"])

    have = w.existing("coordinations", "cloud_id")
    m = w.maps["coordinations"] = {}
    for r in data["coordinations"]:
        where = f"coordinations#{r['id']}"
        m[r["id"]] = w.put("coordinations", have.get(r["id"]), {
            "cloud_id": r["id"], "site_id": site(r["site_id"]), "building": r.get("building"),
            "meeting_date": r["meeting_date"], "work_date": r["work_date"], "weather": r.get("weather"),
            "recorder_name": r.get("recorder_name"), "agreement_text": r.get("agreement_text"),
            "patrol_text": r.get("patrol_text"), "handling_text": r.get("handling_text"),
            "status": r.get("status"), "submitted_at": r.get("submitted_at"),
            "pdf_path": pm.file_path(r.get("pdf_key"), where), "created_by": user(r.get("created_by")),
            "created_at": r.get("created_at"), "attendee_count": att.get(r["id"], 0),
            "sign_slots": jtext(slots_local(r.get("sign_slots"))), "revision": r.get("revision") or 0,
            "updated_at": r.get("updated_at")})
        w.keep_extra("coordinations", r, r["id"])

    # ---- 子表：每張單整組替換（沒有 cloud_id，逐筆對不起來）----
    insp_ids, coord_ids = list(w.maps["inspections"].values()), list(w.maps["coordinations"].values())
    w.delete_children("inspection_results", "inspection_id", insp_ids)
    w.insert_many("inspection_results", [{
        "inspection_id": w.maps["inspections"][r["inspection_id"]],
        "item_id": w.maps["form_items"][r["item_id"]], "day": r.get("day"),
        "result": r["result"], "remark": r.get("remark")} for r in data["inspection_results"]])
    w.delete_children("coordination_attendees", "coordination_id", coord_ids)
    w.insert_many("coordination_attendees", [{
        "coordination_id": w.maps["coordinations"][r["coordination_id"]],
        "work_item": r.get("work_item"), "vendor_id": w.maps["vendors"].get(r.get("vendor_id")),
        "vendor_name": r.get("vendor_name"), "trade": r.get("trade"), "person_name": r.get("person_name"),
        "employee_no": r.get("employee_no"), "work_content": r.get("work_content")}
        for r in data["coordination_attendees"]])

    # ---- 缺失：cloud_id ----
    have = w.existing("findings", "cloud_id")
    m = w.maps["findings"] = {}
    for r in data["findings"]:
        where = f"findings#{r['id']}"
        m[r["id"]] = w.put("findings", have.get(r["id"]), {
            "cloud_id": r["id"], "site_id": site(r["site_id"]), "building": r.get("building"),
            "inspection_id": w.maps["inspections"].get(r.get("inspection_id")),
            "coordination_id": w.maps["coordinations"].get(r.get("coordination_id")),
            "item_id": w.maps["form_items"].get(r.get("item_id")), "source": r.get("source"),
            "found_at": r.get("found_at"), "location": r.get("location"), "hazard_code": r.get("hazard_code"),
            "hazard_label": r.get("hazard_label"), "description": r.get("description") or "",
            "vendor_id": w.maps["vendors"].get(r.get("vendor_id")),
            "responsible_person": r.get("responsible_person"), "dispositions": r.get("dispositions"),
            "review_note": pm.note_urls(r.get("review_note"), where), "severity": r.get("severity"),
            "action_type": r.get("action_type"), "due_date": r.get("due_date"), "fixed_at": r.get("fixed_at"),
            "fix_note": r.get("fix_note"), "verifier_id": user(r.get("verifier_id")),
            "verified_at": r.get("verified_at"), "status": r.get("status"), "penalty": r.get("penalty"),
            "photo_before": pm.lines(r.get("photo_before"), where),
            "photo_after": pm.lines(r.get("photo_after"), where),
            "created_by": user(r.get("created_by")), "created_at": r.get("created_at"),
            "updated_at": r.get("updated_at")})
        w.keep_extra("findings", r, r["id"])

    # ---- 簽名：每張單整組替換；doc_key 換成地端 id ----
    def doc_key_local(dk: Optional[str]) -> Optional[str]:
        """雲端 doc_key → 地端。對不到地端單據（雲端已刪的單）回 ORPHAN：
        原樣保留雲端 id 會掛到地端同號的另一張單，或撞 (doc_key, rev) 唯一鍵讓整批回滾。"""
        if not dk or ":" not in dk:
            return dk
        kind, cid = dk.split(":", 1)
        mm = w.maps.get(kind + "s", {})
        try:
            return f"{kind}:{mm[int(cid)]}" if int(cid) in mm else ORPHAN
        except ValueError:
            return ORPHAN

    def archive_orphan(t: str, r: dict):
        w.archive.append({"table": t, "cloud_key": r["id"], "orphan": True,
                          "columns": {k: (v if isinstance(v, (str, int, float, bool, list, dict)) else str(v))
                                      for k, v in r.items() if v not in (None, "")}})
        w.bump(t, "skip")

    st = w.T["signatures"]
    from sqlalchemy import delete, or_
    for i in range(0, max(len(insp_ids), len(coord_ids)), 500):
        w.c.execute(delete(st).where(or_(st.c.inspection_id.in_(insp_ids[i:i + 500] or [-1]),
                                         st.c.coordination_id.in_(coord_ids[i:i + 500] or [-1]))))
    seen, rows = set(), []
    for r in data["signatures"]:
        where = f"signatures#{r['id']}"
        dk = doc_key_local(r.get("doc_key"))
        if dk is ORPHAN:
            w.notes.append(f"{where}：所屬單據在雲端已刪除，簽名不搬（另存 JSONL）")
            archive_orphan("signatures", r)
            continue
        # 與 forms_flow 同一條規則（db.slot_key_of）：sign_slots 的 key 也照這條改寫
        slot = slot_key_of(r["slot_key"]) if r.get("slot_key") else None
        if dk and slot:
            k = (dk, slot)
            if k in seen:
                w.notes.append(f"signatures#{r['id']}：簽名格名稱截到 48 字後與同單另一格相同，略過")
                w.bump("signatures", "skip")
                continue
            seen.add(k)
        rows.append({
            "inspection_id": w.maps["inspections"].get(r.get("inspection_id")),
            "coordination_id": w.maps["coordinations"].get(r.get("coordination_id")),
            "role": r["role"], "signer_id": user(r.get("signer_id")), "signer_name": r["signer_name"],
            "image_path": pm.file_path(r["image_key"], where), "signed_at": r.get("signed_at"),
            "signed_ip": r.get("signed_ip"), "doc_key": dk, "slot_key": slot, "image_hash": r.get("image_hash")})
        w.keep_extra("signatures", r, r["id"])
    w.insert_many("signatures", rows)

    # ---- 修改紀錄：(地端 doc_key, rev) ----
    have = w.existing("form_revisions", "doc_key", "rev")
    for r in data["form_revisions"]:
        where = f"form_revisions#{r['id']}"
        dk = doc_key_local(r["doc_key"])
        if dk is ORPHAN:
            w.notes.append(f"{where}：所屬單據在雲端已刪除，修改紀錄不搬（另存 JSONL）")
            archive_orphan("form_revisions", r)
            continue
        snap = r.get("snapshot")
        if isinstance(snap, str):
            try:
                snap = json.loads(snap)
            except ValueError:
                pass
        w.put("form_revisions", have.get((dk, r["rev"])), {
            "doc_key": dk, "rev": r["rev"], "reason": r["reason"], "edited_by": user(r.get("edited_by")),
            "edited_name": r.get("edited_name"), "snapshot": jtext(pm.snapshot(snap, where)),
            "pdf_path": pm.file_path(r.get("pdf_key"), where), "created_at": r.get("created_at")})
        w.keep_extra("form_revisions", r, r["id"])

    # ---- 預設清單：五欄唯一鍵（二進位定序，Python 字串比對即精確）----
    keys = ("site_code", "field", "value", "vendor", "source")
    have = w.existing("form_options", *keys)
    done = set()
    for r in data["form_options"]:
        vals = w.fit("form_options", {k: r.get(k) if r.get(k) is not None else "" for k in keys})
        k = tuple(vals[c] for c in keys)
        if k in done:
            w.notes.append(f"form_options#{r['id']}：截斷後與另一筆同鍵，略過")
            w.bump("form_options", "skip")
            continue
        done.add(k)
        w.put("form_options", have.get(k), {**vals, "n": r.get("n") or 0, "last_used": r.get("last_used"),
                                              "active": r.get("active", True), "canonical": r.get("canonical"),
                                              "updated_at": r.get("updated_at")})

    # ---- 出工資料庫：與 sync_forms.sync_worklog_once 同一套規則 ----
    have = w.existing("worklog_reports", "cloud_id")
    m = w.maps["worklog_reports"] = {}
    for r in data["worklog_reports"]:
        m[r["id"]] = w.put("worklog_reports", have.get(r["id"]), {
            "cloud_id": r["id"], "site_code": r.get("site_code") or None, "report_date": r["report_date"],
            "building": r.get("building") or "", "vendor": r.get("vendor") or "",
            "headcount": r.get("headcount"), "trade_summary": r.get("trade_summary"),
            "supervisor": r.get("supervisor"), "tasks": r.get("tasks"), "reported_at": r.get("reported_at"),
            "message_id": r.get("message_id"), "reporter": r.get("reporter"), "raw": r.get("raw"),
            "updated_at": r.get("updated_at"), "synced_at": datetime.now(),
            # 整理欄位（廠商、工種）：這裡是 Core 寫入，不經 ORM 的自動填寫，要自己算
            **classify_fields(r.get("vendor") or "", r.get("trade_summary"), r.get("tasks"))})
        w.keep_extra("worklog_reports", r, r["id"])
    w.delete_children("worklog_trades", "report_id", list(m.values()))
    merged = {}
    for r in data["worklog_trades"]:
        k = (m[r["report_id"]], str(r["trade"])[:32])
        if len(str(r["trade"])) > 32:
            w.cut["worklog_trades.trade"] = w.cut.get("worklog_trades.trade", 0) + 1
        merged[k] = merged.get(k, 0) + int(r["headcount"])
    w.insert_many("worklog_trades", [{"report_id": a, "trade": b, "headcount": n} for (a, b), n in merged.items()])

    for t, pk, cols in (("worklog_trade_aliases", "trade", ("trade_group",)),
                        ("worklog_rejects", "message_id", ("site_code", "reported_at", "reporter", "raw"))):
        tbl = w.T[t]
        n = tbl.c[pk].type.length
        have = {r[0] for r in w.c.execute(select(tbl.c[pk]))}
        for r in data[t]:
            k = str(r[pk])[:n]
            vals = w.fit(t, {c: (r.get(c) or None) if c == "site_code" else r.get(c) for c in cols})
            if k in have:
                w.c.execute(update(tbl).where(tbl.c[pk] == k).values(**vals))
                w.bump(t, "update")
            else:
                w.c.execute(insert(tbl).values(**{pk: k}, **vals))
                w.bump(t, "insert")
                have.add(k)
            w.keep_extra(t, r, r[pk])


# ==========================================================================
# 檔案搬移
# ==========================================================================
def load_manifest(upload_dir: str) -> dict:
    p = os.path.join(upload_dir, MANIFEST_NAME)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_manifest(upload_dir: str, man: dict) -> None:
    p = os.path.join(upload_dir, MANIFEST_NAME)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=0, sort_keys=True)
    os.replace(tmp, p)


def copy_files(src: BlobSource, pm: PathMap, keys: list, workers: int) -> dict:
    """搬檔。回傳 {"copied","skipped","missing","conflict","bytes","errors"}。"""
    man = load_manifest(pm.upload_dir)
    res = {"copied": 0, "skipped": 0, "missing": [], "conflict": [], "errors": [], "bytes": 0}

    def one(key):
        full = pm.full(key)
        if not _inside(full, pm.upload_dir, resolve=False):
            return key, "error", "路徑越界", 0
        rec = man.get(key)
        if rec and os.path.isfile(full) and file_sha(full) == rec.get("sha256"):
            return key, "skipped", rec["sha256"], 0
        try:
            data = src.get(key)
        except SystemExit:
            raise
        except Exception as e:                      # noqa: BLE001
            return key, "error", f"{type(e).__name__}: {e}", 0
        if data is None:
            return key, "missing", None, 0
        h = sha256(data)
        if os.path.isfile(full):
            if file_sha(full) == h:
                return key, "skipped", h, 0
            return key, "conflict", h, 0          # 同路徑已有不同內容：不覆蓋，報出來
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, full)
        return key, "copied", h, len(data)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i, (key, kind, info, n) in enumerate(ex.map(one, keys), 1):
            if kind in ("copied", "skipped"):
                res[kind] += 1
                man[key] = {"sha256": info, "path": disk_rel(key)}
                res["bytes"] += n
            elif kind == "missing":
                res["missing"].append(key)
            elif kind == "conflict":
                res["conflict"].append(key)
            else:
                res["errors"].append((key, info))
            if i % 200 == 0:
                print(f"  檔案 {i}/{len(keys)}…")
                save_manifest(pm.upload_dir, man)
    save_manifest(pm.upload_dir, man)
    return res


# ==========================================================================
# 驗證
# ==========================================================================
def verify(engine, T, data: dict, pm: PathMap, keys: list) -> int:
    from sqlalchemy import func, select
    problems = 0
    print("\n==== 驗證報告 ====")
    print(f"{'資料表':<24}{'雲端':>8}{'地端(對應)':>12}{'地端(全部)':>12}  結果")
    with engine.connect() as c:
        def count(t, where=None):
            q = select(func.count()).select_from(T[t])
            return c.execute(q.where(where) if where is not None else q).scalar()

        def by_cloud(t):
            ids = {r["id"] for r in data[t]}
            got = {r[0] for r in c.execute(select(T[t].c.cloud_id).where(T[t].c.cloud_id.isnot(None)))}
            return len(ids & got), len(got - ids)

        def by_key(t, col, cloud_vals, ci=False):
            norm = (lambda s: (s or "").lower()) if ci else (lambda s: s)
            got = {norm(r[0]) for r in c.execute(select(T[t].c[col]))}
            return sum(1 for v in cloud_vals if norm(v) in got)

        def children(t, col, parent_t):
            pids = {r[0] for r in c.execute(select(T[parent_t].c.id).where(T[parent_t].c.cloud_id.isnot(None)))}
            n = 0
            for r in c.execute(select(T[t].c[col])):
                n += r[0] in pids
            return n

        # 所屬單據在雲端已刪除的簽名與修改紀錄：搬遷時另存 JSONL、不進地端，不算缺漏
        cloud_ids = {k: {r["id"] for r in data[k + "s"]} for k in ("inspection", "coordination")}

        def orphan(r) -> bool:
            dk = r.get("doc_key") or ""
            if ":" not in dk:
                return False
            kind, cid = dk.split(":", 1)
            try:
                return int(cid) not in cloud_ids.get(kind, set())
            except ValueError:
                return True

        extra_local = {}
        orphans = {}
        for t in TABLES:
            cloud = len(data[t])
            if t in ("signatures", "form_revisions"):
                orphans[t] = sum(orphan(r) for r in data[t])
                cloud -= orphans[t]
            if t in ("inspections", "coordinations", "findings", "worklog_reports"):
                matched, extra_local[t] = by_cloud(t)
            elif t in ("sites", "vendors"):
                matched = by_key(t, "code", [r["code"] for r in data[t]], ci=True)
            elif t == "users":
                matched = by_key(t, "username", [r["username"] for r in data[t]], ci=True)
            elif t == "form_templates":
                matched = by_key(t, "form_code", [r["form_code"] for r in data[t]])
            elif t == "form_items":
                got = {(r[0], r[1]) for r in c.execute(select(T[t].c.form_code, T[t].c.seq))}
                matched = sum((r["form_code"], r["seq"]) in got for r in data[t])
            elif t == "inspection_results":
                matched = children(t, "inspection_id", "inspections")
            elif t == "coordination_attendees":
                matched = children(t, "coordination_id", "coordinations")
            elif t == "signatures":
                matched = children(t, "inspection_id", "inspections") + children(t, "coordination_id", "coordinations")
            elif t == "worklog_trades":
                matched = children(t, "report_id", "worklog_reports")
                cloud = len({(r["report_id"], str(r["trade"])[:32]) for r in data[t]})   # 截斷後合併
            elif t == "form_revisions":
                got = {(r[0], r[1]) for r in c.execute(select(T[t].c.doc_key, T[t].c.rev))}
                matched = 0
                for r in data[t]:
                    if orphan(r):
                        continue
                    kind, cid = r["doc_key"].split(":", 1)
                    lid = c.execute(select(T[kind + "s"].c.id).where(T[kind + "s"].c.cloud_id == int(cid))).scalar()
                    matched += (f"{kind}:{lid}", r["rev"]) in got
            elif t == "form_options":
                keys5 = ("site_code", "field", "value", "vendor", "source")
                got = {tuple(r) for r in c.execute(select(*[T[t].c[k] for k in keys5]))}
                lens = [T[t].c[k].type.length for k in keys5]
                want = {tuple((str(r.get(k) or ""))[:n] for k, n in zip(keys5, lens)) for r in data[t]}
                cloud, matched = len(want), len(want & got)
            else:
                pk = "trade" if t == "worklog_trade_aliases" else "message_id"
                matched = by_key(t, pk, [str(r[pk])[:T[t].c[pk].type.length] for r in data[t]])
            total = count(t)
            ok = matched == cloud
            problems += not ok
            print(f"{t:<24}{cloud:>8}{matched:>12}{total:>12}  {'OK' if ok else '不符'}")
        for t, why in SKIPPED_TABLES.items():
            print(f"{t:<24}{len(data.get(t, [])):>8}{'-':>12}{'-':>12}  未搬：{why}")
        for t, n in orphans.items():
            if n:
                print(f"  ※ {t}：{n} 筆所屬單據在雲端已刪除，未搬（另存 JSONL，不算缺漏）")
        for t, n in extra_local.items():
            if n:
                print(f"  ※ {t}：地端有 {n} 筆 cloud_id 在雲端已不存在（雲端刪除的，未動）")

        # 檔案
        present = [k for k in keys if os.path.isfile(pm.full(k))]
        print(f"\n檔案：應有 {len(keys)}，實有 {len(present)}，缺 {len(keys) - len(present)}")
        problems += len(keys) != len(present)

        # 指向不存在檔案的資料列（以地端資料庫實際存的值、照 app 的讀法解析）
        broken = []
        for t, cols in (("findings", ("photo_before", "photo_after")),):
            for r in c.execute(select(T[t].c.cloud_id, *[T[t].c[x] for x in cols]).where(T[t].c.cloud_id.isnot(None))):
                for col, v in zip(cols, r[1:]):
                    for line in (v or "").split("\n"):
                        s = line.strip()
                        if s.startswith("/uploads/") and not os.path.isfile(pm.resolve_db_value(s, True)):
                            broken.append((t, r[0], col, s))
        for t, col in (("inspections", "pdf_path"), ("coordinations", "pdf_path")):
            for cid, v in c.execute(select(T[t].c.cloud_id, T[t].c[col]).where(T[t].c.cloud_id.isnot(None))):
                if v and not os.path.isfile(pm.resolve_db_value(v, False)):
                    broken.append((t, cid, col, v))
        sig, ins, co = T["signatures"], T["inspections"], T["coordinations"]
        for sid, v, ic, cc in c.execute(
                select(sig.c.id, sig.c.image_path, ins.c.cloud_id, co.c.cloud_id)
                .select_from(sig.outerjoin(ins, ins.c.id == sig.c.inspection_id)
                             .outerjoin(co, co.c.id == sig.c.coordination_id))
                .where((ins.c.cloud_id.isnot(None)) | (co.c.cloud_id.isnot(None)))):
            if v and not os.path.isfile(pm.resolve_db_value(v, False)):
                broken.append(("signatures", f"local#{sid}（單 {'inspection' if ic else 'coordination'}:{ic or cc}）",
                               "image_path", v))
        fr = T["form_revisions"]
        for rid, dk, v in c.execute(select(fr.c.id, fr.c.doc_key, fr.c.pdf_path)):
            if v and not os.path.isfile(pm.resolve_db_value(v, False)):
                broken.append(("form_revisions", f"local#{rid}（{dk}）", "pdf_path", v))
        print(f"指向不存在檔案的欄位：{len(broken)}")
        for b in broken[:50]:
            print(f"  {b[0]} {b[1]} {b[2]} → {b[3]}")
        if len(broken) > 50:
            print(f"  …另 {len(broken) - 50} 筆")
        problems += bool(broken)
    return problems


# ==========================================================================
# 主程式
# ==========================================================================
def main(argv=None) -> int:
    a = parse_args(argv)
    configure_env(a)

    dsn = secret("NETLIFY_DATABASE_URL")
    if not dsn:
        raise SystemExit("未設定 NETLIFY_DATABASE_URL（Windows 使用者環境變數）")
    if a.source_blobs_dir:
        src: BlobSource = FolderBlobs(a.source_blobs_dir)
    else:
        site_id, token = secret("NETLIFY_SITE_ID"), secret("NETLIFY_BLOBS_TOKEN")
        if not site_id or not token:
            raise SystemExit("未設定 NETLIFY_SITE_ID／NETLIFY_BLOBS_TOKEN（或改用 --source-blobs-dir）")
        src = NetlifyBlobsApi(site_id, token, a.blobs_store, os.environ.get("NETLIFY_BLOBS_API_URL"))

    from app import db as appdb                  # 環境變數設好之後才 import
    if not appdb.IS_MSSQL or appdb.MSSQL_DATABASE != a.target_db:
        raise SystemExit(f"內部檢查失敗：app.db 指向 {appdb.db_info()}，不是 {a.target_db}")

    print(f"來源資料庫：{mask_dsn(dsn)}（唯讀）")
    print(f"來源檔案：{src.label}")
    print(f"目標：SQL Server {a.mssql_server} / {a.target_db}")
    print(f"上傳資料夾：{a.upload_dir}")
    print(f"另存資料夾：{a.archive_dir}")

    t0 = time.time()
    data = read_cloud(dsn)
    print(f"讀取雲端資料庫 {time.time() - t0:.1f} 秒")

    # 先在記憶體走一遍對應，取得所有被引用的檔案（dry-run 也要）
    pm = PathMap(a.upload_dir, appdb.BASE_DIR)
    for t in ("inspections", "coordinations"):
        for r in data[t]:
            pm.file_path(r.get("pdf_key"), f"{t}#{r['id']}")
    for r in data["findings"]:
        pm.lines(r.get("photo_before"), f"findings#{r['id']}")
        pm.lines(r.get("photo_after"), f"findings#{r['id']}")
        pm.note_urls(r.get("review_note"), f"findings#{r['id']}")
    for r in data["signatures"]:
        pm.file_path(r.get("image_key"), f"signatures#{r['id']}")
    for r in data["form_revisions"]:
        pm.file_path(r.get("pdf_key"), f"form_revisions#{r['id']}")
        snap = r.get("snapshot")
        pm.snapshot(json.loads(snap) if isinstance(snap, str) else snap, f"form_revisions#{r['id']}")
    keys = sorted(pm.referenced)

    listing = {}
    try:
        for k, size in src.list():
            listing[k] = size
    except SystemExit:
        raise
    except Exception as e:                          # noqa: BLE001  列不出來不影響搬資料，只少了孤兒統計
        print(f"[注意] 無法列出來源檔案（{e}），略過孤兒統計")
        listing = None
    orphans = []
    if listing is not None:
        orphans = sorted(k for k in listing if k not in pm.referenced and safe_key(k)
                         and not k.startswith("wallboard/"))

    # ---- 計畫 ----
    print("\n==== 計畫 ====")
    for t in TABLES:
        print(f"  {t:<24}{len(data[t]):>8} 筆")
    for t in SKIPPED_TABLES:
        print(f"  {t:<24}{len(data.get(t, [])):>8} 筆（不搬）")
    by_folder = {}
    for k in keys:
        by_folder.setdefault(k.split("/", 1)[0], []).append(k)
    size_known = listing is not None and all(listing.get(k) is not None for k in keys if k in listing)
    total = sum(listing.get(k) or 0 for k in keys) if listing is not None else None
    for f, ks in sorted(by_folder.items()):
        sz = sum(listing.get(k) or 0 for k in ks) if listing is not None else None
        print(f"  檔案 {f:<12}{len(ks):>6} 個  {human(sz) if size_known else '大小未知'}")
    if listing is not None:
        absent = [k for k in keys if k not in listing]
        print(f"  被引用但來源沒有的檔案：{len(absent)}")
        for k in absent[:20]:
            print(f"    {k}（{pm.referenced[k]}）")
        if orphans:
            osz = sum(listing.get(k) or 0 for k in orphans)
            tops = {}
            for k in orphans:
                tops[k.split("/", 1)[0]] = tops.get(k.split("/", 1)[0], 0) + 1
            print(f"  資料庫沒引用的檔案：{len(orphans)} 個 {human(osz) if size_known else ''}"
                  f"（{'、'.join(f'{k} {v}' for k, v in sorted(tops.items()))}）"
                  f"{'，將一併搬移' if a.include_orphans else '，不搬（--include-orphans 可搬）'}")
    already = sum(1 for k in keys if os.path.isfile(pm.full(k)))
    print(f"  目標已有：{already}/{len(keys)}")
    if pm.unmapped:
        print(f"  看不懂、原樣保留的路徑：{len(pm.unmapped)}")
        for w_, ref in pm.unmapped[:10]:
            print(f"    {w_}: {ref!r}")
    n_files = len(keys) + (len(orphans) if a.include_orphans else 0)
    if total is not None and size_known:
        # 每檔兩次往返（API 取簽章網址＋下載），8 條並行；頻寬保守抓 2 MB/s
        est = (n_files * 0.6) / max(1, a.workers) + (total / (2 * 1024 * 1024))
        print(f"  預估檔案搬移時間：約 {est / 60:.1f} 分（{n_files} 檔 × 0.6 秒 ÷ {a.workers} 並行 ＋ "
              f"{human(total)} ÷ 2 MB/s）")
    elif a.dry_run and keys and a.probe:
        # Blobs 列表不給大小：抽樣下載幾個（只放記憶體）量平均大小與單檔耗時，再外推
        import random
        sample = random.Random(0).sample(keys, min(a.probe, len(keys)))
        t2, got = time.time(), [src.get(k) for k in sample]
        sec = (time.time() - t2) / len(sample)
        sizes = [len(b) for b in got if b is not None]
        avg = sum(sizes) / len(sizes) if sizes else 0
        print(f"  抽樣 {len(sample)} 檔：平均 {human(avg)}、單檔 {sec:.2f} 秒 → 估計總量 {human(avg * n_files)}，"
              f"約 {n_files * sec / max(1, a.workers) / 60:.1f} 分（{a.workers} 並行）")
    if a.dry_run:
        print("\n（--dry-run：沒有寫入任何東西）")
        return 0

    # ---- 目標資料庫 ----
    ensure_db(a)
    appdb.init_db()
    os.makedirs(a.upload_dir, exist_ok=True)

    print("\n==== 搬檔 ====")
    t1 = time.time()
    todo = keys + (orphans if a.include_orphans else [])
    fres = copy_files(src, pm, todo, a.workers)
    dt = time.time() - t1
    print(f"新增 {fres['copied']}、已存在 {fres['skipped']}、來源沒有 {len(fres['missing'])}、"
          f"同路徑內容不同（未覆蓋）{len(fres['conflict'])}、錯誤 {len(fres['errors'])}；"
          f"{human(fres['bytes'])}，{dt:.1f} 秒")
    for k in fres["conflict"][:20]:
        print(f"  內容不同：{k}")
    for k, e in fres["errors"][:20]:
        print(f"  錯誤：{k}：{e}")

    print("\n==== 寫入資料庫 ====")
    from sqlalchemy import create_engine
    # 自己開一條連線、不用 fast_executemany：修改紀錄的快照是長 JSON，
    # pyodbc 的 fast_executemany 遇 NVARCHAR(MAX) 容易截斷或吃光記憶體
    engine = create_engine(appdb.DATABASE_URL, pool_pre_ping=True)
    T = {t: appdb.Base.metadata.tables[t] for t in TABLES}
    archive = []
    pm2 = PathMap(a.upload_dir, appdb.BASE_DIR)
    with engine.begin() as conn:                   # 整批一個交易：失敗全部回滾，重跑即可
        w = Writer(conn, T, pm2, archive)
        migrate_rows(w, data)
    print(f"{'資料表':<24}{'新增':>6}{'更新':>6}{'略過':>6}")
    for t in TABLES:
        s = w.stats.get(t, {"insert": 0, "update": 0, "skip": 0})
        print(f"{t:<24}{s['insert']:>6}{s['update']:>6}{s['skip']:>6}")
    for k, n in sorted(w.cut.items()):
        print(f"  截斷：{k} {n} 筆（地端欄寬較窄）")
    for n in w.notes:
        print(f"  {n}")

    if archive:
        os.makedirs(a.archive_dir, exist_ok=True)
        p = os.path.join(a.archive_dir, "cloud_only_columns.jsonl")
        with open(p, "w", encoding="utf-8") as f:
            for rec in archive:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        cols = {}
        for rec in archive:
            for c in rec["columns"]:
                cols[f"{rec['table']}.{c}"] = cols.get(f"{rec['table']}.{c}", 0) + 1
        print(f"  地端沒有的欄位另存 {len(archive)} 筆 → {p}")
        for k, n in sorted(cols.items()):
            print(f"    {k}: {n}")

    problems = verify(engine, T, data, pm2, keys)
    print(f"\n總耗時 {time.time() - t0:.1f} 秒。{'全部相符' if not problems else f'有 {problems} 項需要看'}")
    return 2 if problems else 0


def ensure_db(a) -> None:
    import pyodbc
    from app import db as appdb
    cs = (f"DRIVER={{{appdb.MSSQL_DRIVER}}};SERVER={a.mssql_server};DATABASE=master;"
          "Trusted_Connection=yes;TrustServerCertificate=yes;")
    with pyodbc.connect(cs, autocommit=True) as c:
        exists = c.execute("SELECT 1 FROM sys.databases WHERE name = ?", a.target_db).fetchone()
        if exists:
            return
        if not a.create_db:
            raise SystemExit(f"目標資料庫 {a.target_db} 不存在（要建立請加 --create-db）")
        name = a.target_db.replace("]", "]]")
        c.execute(f"CREATE DATABASE [{name}]")
        print(f"已建立資料庫 {a.target_db}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
