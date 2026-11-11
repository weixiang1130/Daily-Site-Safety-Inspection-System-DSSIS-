# -*- coding: utf-8 -*-
"""寫入操作日誌：每個會改資料的請求記一行——誰、做了什麼、哪張單、結果，**不記內容**。

為什麼：出事時（缺失被誤結案、單被作廢、看板設定被改）要查得到是誰、何時、從哪台電腦做的。
資訊處交接須知 §2.2「每個寫入動作記一行日誌」。

- 記什麼：時間、來源 IP、帳號（工號）、角色、方法與路徑（不含查詢字串）、狀態碼、
  回應裡的單號（finding_id 等，新增的單路徑上沒有編號）。
- 不記：請求內容、查詢字串、標頭、密碼、權杖、照片。登入失敗只記「失敗」與狀態碼（帳號另見 [auth]）。
- 範圍：/api/ 底下所有非 GET 請求；滑鼠鍵盤活動回報（/api/activity）不算。
- 位置：日誌資料夾（DATA_DIR\\logs，見 app/paths.log_dir）的 audit.log，一行一筆、tab 分隔，
  保存比照截圖與表單（工程結束後三年）。寫檔失敗只印一行警告，**絕不讓請求跟著失敗**。

必須排在 SessionMiddleware 裡面（main.py 先 add 它、再 add SessionMiddleware），才讀得到登入者。
"""
from __future__ import annotations

import json
import os
import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from .paths import log_dir

SKIP = {"/api/activity"}
# 沒有登入者時（權杖入口）標示來源，不記權杖本身
TOKEN_SOURCES = (("/api/cctv-review/", "判讀電腦（權杖）"),
                 ("/api/v1/ingest/", "推送程式（權杖）"))
# 回應裡代表「動到哪張單」的鍵（新增的單路徑上沒有編號）
ID_KEYS = ("finding_id", "no", "inspection_id", "coordination_id", "id", "site_id", "vendor_id")
MAX_SCAN = 64 * 1024            # 只看小的 JSON 回應

_lock = threading.Lock()
_warned = False


def _path() -> str:
    return os.path.join(log_dir(), "audit.log")


def _who(user: dict | None, path: str) -> tuple[str, str]:
    if user:
        name = user.get("username") or "?"
        emp = user.get("employee_no")
        return (f"{name}（{emp}）" if emp else name), (user.get("role") or "")
    for prefix, label in TOKEN_SOURCES:
        if path.startswith(prefix):
            return label, ""
    return "（未登入）", ""


def _clean(v) -> str:
    return str(v).replace("\t", " ").replace("\r", " ").replace("\n", " ")[:120]


def write(fields: list) -> None:
    global _warned
    line = "\t".join(_clean(f) for f in fields) + "\n"
    try:
        os.makedirs(log_dir(), exist_ok=True)
        with _lock, open(_path(), "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:                       # noqa: BLE001
        if not _warned:
            print(f"[audit] 無法寫入操作日誌 {_path()}：{e}（之後不再重複提示）", flush=True)
            _warned = True


def _refs(body: bytes) -> str:
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    out = []
    for k in ID_KEYS:
        v = data.get(k)
        if v not in (None, "", [], {}) and not isinstance(v, (dict, list)):
            out.append(f"{k}={v}")
    return " ".join(out)


class AuditLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if request.method in ("GET", "HEAD", "OPTIONS") or not path.startswith("/api/") or path in SKIP:
            return await call_next(request)
        sess = request.scope.get("session")
        before = dict(sess["user"]) if sess is not None and sess.get("user") else None
        response = await call_next(request)
        after = sess.get("user") if sess is not None else None
        user = before or after                   # 登入：之前沒有、之後才有；登出：之前有、之後清掉
        refs = ""
        ctype = response.headers.get("content-type", "")
        if (ctype.startswith("application/json") and not response.headers.get("content-encoding")
                and int(response.headers.get("content-length") or 0) <= MAX_SCAN):
            body = b"".join([chunk async for chunk in response.body_iterator])
            refs = _refs(body) if response.status_code < 400 else ""
            fresh = Response(content=body, status_code=response.status_code, background=response.background)
            fresh.raw_headers = response.raw_headers   # 原樣保留（含重複的 set-cookie）
            response = fresh
        if path == "/api/login":
            refs = "成功" if response.status_code < 400 else "失敗"
            if response.status_code >= 400:
                user = None
        who, role = _who(user, path)
        client = request.client.host if request.client else "?"
        client = client[7:] if client.startswith("::ffff:") else client   # 雙堆疊監聽時 IPv4 長這樣
        write([time.strftime("%Y-%m-%d %H:%M:%S"), client, who, role,
               f"{request.method} {path}", response.status_code, refs])
        return response
