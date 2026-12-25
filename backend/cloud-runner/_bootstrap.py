# -*- coding: utf-8 -*-
"""cloud-runner 各腳本共用的啟動設定。**必須在 import app.* 之前 import。**

- 時區：全系統時間戳慣例是「台北時間、無時區註記」。GitHub 的主機跑 UTC，
  不在程式裡釘住的話時間會慢 8 小時、台北早上的「今天」會查到前一天。
- 資料庫：收集程式與模型都在 backend/onprem 底下，import 時就會依環境變數
  建立資料庫連線——一律指向用完即丟的暫存 SQLite，絕不連任何正式庫。
- 錯誤訊息遮蔽：公開 repo 的 Actions 日誌任何人可讀，requests 的錯誤字串含
  完整請求網址（出工試算表網址等同資料存取權），印出前一律隱去網址。
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta

# 只在 POSIX 設 TZ：Windows 的 C 執行庫看不懂「Asia/Taipei」這種寫法，會把
# 它當成 UTC——本機（本來就是台北時區）反而被改錯 8 小時。Windows 沿用系統
# 時區，偏移不對時由 check_timezone 警告。
if hasattr(time, "tzset"):
    os.environ["TZ"] = "Asia/Taipei"
    time.tzset()

ONPREM = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "onprem"))
if ONPREM not in sys.path:
    sys.path.insert(0, ONPREM)

TMP_DB = os.path.join(tempfile.gettempdir(),
                      f"cloud-runner-{os.getpid()}-{int(time.time())}.db")
os.environ["DB_BACKEND"] = "sqlite"
os.environ["DATABASE_URL"] = "sqlite:///" + TMP_DB.replace("\\", "/")

_URL = re.compile(r"https?://[^\s）)」]+")
# 連線層的錯誤（網域解析失敗、逾時、連線被拒）只帶「with url: /macros/s/…/exec?token=…」，沒有網域，
# 上面那條遮不到；但出工來源光有這段路徑與通行碼就能下載。另外兩條是同一段路徑、參數單獨出現時的保險
_BARE_URL = [
    (re.compile(r"(with url: )\S+"), r"\1<網址已隱藏>"),
    (re.compile(r"/(?:macros|spreadsheets)/[^\s）)」\"']+"), "<網址已隱藏>"),
    (re.compile(r"\b(token|authorization|user_content_key)=[^\s&）)」\"']+", re.I), r"\1=<已隱藏>"),
]


def redact(msg) -> str:
    """隱去網址（含只剩路徑、參數的片段）。GitHub 只遮蔽與 Secret 完全相同的字串，轉換過的網址遮不到。"""
    s = _URL.sub("<網址已隱藏>", str(msg))
    for rx, to in _BARE_URL:
        s = rx.sub(to, s)
    return s


def utf8_stdio() -> None:
    """輸出一律 UTF-8：Windows 本機 stdout 預設 cp950，遇到中文會整支炸掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def check_timezone() -> None:
    offset = datetime.now().astimezone().utcoffset()
    if offset != timedelta(hours=8):
        print(f"[警告] 目前時區偏移 {offset}，不是台北（+08:00）——時間戳與"
              f"「今天」的判定會錯。請以 TZ=Asia/Taipei 執行。", file=sys.stderr)


def cloud_endpoint(name: str) -> str:
    """由 CLOUD_INGEST_URL（…/api/v1/ingest/external）推出同層的其他推送端點，
    例如 cloud_endpoint("worklog") → …/api/v1/ingest/worklog，不必多設一個變數。"""
    base = (os.environ.get("CLOUD_INGEST_URL") or "").strip().rstrip("/")
    return base.rsplit("/", 1)[0] + "/" + name if base else ""


def is_transient(exc: BaseException) -> bool:
    """連不上、逾時、對方 5xx／429——過一會兒通常自己好，不值得寄信。

    權杖錯（401／403）、網址失效（404）、試算表進垃圾桶、解析錯、缺設定
    都不算：那些不會自己好，要人處理，照樣讓工作流程轉紅寄信。

    SSL 錯誤（憑證過期、自簽憑證）雖然是 ConnectionError 的子類別，但不會自己好，
    當成暫時性就永遠只留黃色註記、沒人知道——所以排除。
    """
    import requests
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        return code >= 500 or code == 429
    return False


def annotate(level: str, title: str, msg: str) -> None:
    """GitHub Actions 註記：顯示在執行摘要頁與通知信，**不必登入就看得到**
    （完整日誌要登入）。level 為 warning 或 error；內容一律先隱去網址。"""
    clean = redact(msg).replace("%", "%25").replace("\r", "").replace("\n", " ")
    print(f"::{level} title={title}::{clean}", flush=True)


def report_failure(scope: str, msg: str, transient: bool, hint: str = "") -> int:
    """收集或推送失敗的統一回報。暫時性：黃色註記、回 0（不算失敗、不寄信）；
    其餘：紅色註記、回 1（呼叫端據此以非 0 結束，Actions 轉紅寄信）。
    scope 例：「工地看板：微型氣象站」「出工資料庫：BD10」。"""
    if transient:
        annotate("warning", f"{scope}暫時連不上", msg + hint)
        return 0
    annotate("error", f"{scope}需要處理", msg)
    return 1


def remove_tmp_db() -> None:
    try:
        from app.db import engine
        engine.dispose()            # 先釋放連線，Windows 才刪得掉檔案
    except Exception:               # noqa: BLE001
        pass
    try:
        os.remove(TMP_DB)
    except OSError:
        pass
