# -*- coding: utf-8 -*-
"""監視器判讀的遠端入口：讓判讀在別台電腦做、結果寫回這台主機。

搬到資訊處主機後，截圖與資料庫都在主機上，但判讀仍由系統負責人筆電上的 Claude 桌面版排程做
（主機沒有 AI 服務，改用 API 的規劃見 docs/地端正式部署評估.md 第二節）。筆電上的
backend/tools/cctv_review.py 設了 CCTV_REVIEW_SERVER 就改走這裡：

    GET  /api/cctv-review/pending?date=YYYY-MM-DD&limit=60   待判讀清單（不含伺服器路徑）
    GET  /api/cctv-review/image/{snapshot_id}                 截圖原檔
    POST /api/cctv-review/record                              交回判讀結果（{"results": [...]}）
    GET  /api/cctv-review/summary?date=YYYY-MM-DD             當天摘要

驗證：Authorization: Bearer <CCTV_REVIEW_TOKEN>（設定檔；專用，不與出工推送或工地檢視器共用）。
主機沒設 CCTV_REVIEW_TOKEN（或照抄範本字、短於 32 字）或沒設監視器截圖時整組回 404（入口不存在）。
規則與本機模式完全相同（app/cctv_review_core.py）。
"""
from __future__ import annotations

import hmac
import json
import os
import re
from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse

from . import cctv, cctv_review_core as core
from .cctv_hazards import image_path
from .config_guard import review_token_ok
from .db import CctvSnapshot, SessionLocal

router = APIRouter()

MAX_BODY = 5 * 1024 * 1024          # 一批判讀結果最多 5 MB（60 張約數十 KB）


def _auth(request: Request) -> None:
    expected = os.environ.get("CCTV_REVIEW_TOKEN", "").strip()
    if not review_token_ok(expected) or not cctv.snap_configured():
        raise HTTPException(status_code=404, detail="Not Found")
    token = re.sub(r"^Bearer\s+", "", request.headers.get("authorization", ""), flags=re.I).strip()
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        print(f"[cctv-review] 權杖驗證失敗（來源 {(request.client.host if request.client else '?').removeprefix('::ffff:')}）", flush=True)
        raise HTTPException(status_code=401, detail="判讀權杖驗證失敗")


def _day(s: str | None) -> date:
    try:
        return date.fromisoformat(s) if s else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="date 格式要 YYYY-MM-DD")


@router.get("/api/cctv-review/pending")
def review_pending(request: Request, date: str | None = None, limit: int = 60):
    _auth(request)
    return core.pending(_day(date), max(1, min(limit, 200)))


@router.get("/api/cctv-review/image/{snapshot_id:int}")
def review_image(snapshot_id: int, request: Request):
    _auth(request)
    with SessionLocal() as s:
        sn = s.get(CctvSnapshot, snapshot_id)
        path = image_path(sn) if sn else None      # 路徑檢查（不跑出上傳資料夾、檔案存在）
    if not path:
        raise HTTPException(status_code=404, detail="查無此截圖")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/api/cctv-review/record")
async def review_record(request: Request):
    _auth(request)
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="判讀結果太大")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail=f"JSON 格式錯誤：{e}")
    try:
        msg = await run_in_threadpool(core.record, data)
    except (ValueError, KeyError, TypeError) as e:
        # 驗證失敗整批不寫（core.record 先驗證再寫入），訊息原樣回給用戶端修正後重送
        raise HTTPException(status_code=400, detail=f"判讀結果驗證失敗，整批未寫入：{e}")
    print(f"[cctv-review] {msg}", flush=True)
    return {"ok": True, "message": msg}


@router.get("/api/cctv-review/summary", response_class=PlainTextResponse)
def review_summary(request: Request, date: str | None = None):
    _auth(request)
    return core.summary(_day(date))
