"""監視器截圖的危害判讀——資料進出工具（判讀本身由桌面版排程做）。

本機沒有 API 金鑰，判讀由桌面版的排程任務執行：任務照
backend/tools/cctv_review_prompt.md 的步驟，用這支工具取得待判讀清單、
自己看圖、把結果寫成 JSON 再交回來入庫。這支工具只負責「資料」：
  - 哪些圖還沒判讀（以判讀規則版本區分，改版後舊圖可重跑）
  - 當天 LINE 出工回報摘要（判讀參考，也存進資料庫供日後重現）
  - 驗證判讀結果、由危害類別帶出法規依據（法條不讓模型自己寫，避免編造）
  - 當天摘要（排程回報用）
規則都在 backend/onprem/app/cctv_review_core.py（主機的遠端入口共用同一份）。

兩種模式（指令完全相同，桌面版排程不用改）
  - 本機（預設）：程式、資料庫、截圖都在這台（開發筆電）。直接讀寫本機資料庫。
  - 遠端：設定檔有 CCTV_REVIEW_SERVER（例 https://主機名稱:8000）與 CCTV_REVIEW_TOKEN 時，
    改連資訊處主機的 /api/cctv-review/*：清單與摘要從主機取、截圖下載到暫存資料夾
    （%TEMP%\\safetyops_cctv_review，pending 的 image_path 指向這裡）、結果交回主機。
    遠端模式**完全不碰本機資料庫**。主機用內部憑證時，CCTV_REVIEW_CA_FILE 指向那張憑證檔。

用法（在 backend/onprem 目錄下執行）
  python ../tools/cctv_review.py pending [--date 2026-11-05] [--limit 60]
  python ../tools/cctv_review.py record <結果.json>
  python ../tools/cctv_review.py summary [--date 2026-11-05]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
ONPREM = os.path.join(os.path.dirname(HERE), "onprem")
sys.path.insert(0, ONPREM)

from app.envfile import env, load_env  # noqa: E402

load_env()


# ---------------------------------------------------------------------------
# 遠端模式（不 import app.db：設定沒生效時也不會誤寫本機資料庫）
# ---------------------------------------------------------------------------
class Remote:
    def __init__(self, server: str):
        import requests
        token = (env("CCTV_REVIEW_TOKEN") or "").strip()
        if not token:
            raise SystemExit("設定檔有 CCTV_REVIEW_SERVER 卻沒有 CCTV_REVIEW_TOKEN（向主機管理者取得）")
        self.base = server.rstrip("/")
        self.http = requests.Session()
        self.http.headers["Authorization"] = f"Bearer {token}"
        ca = (env("CCTV_REVIEW_CA_FILE") or "").strip()
        self.http.verify = ca or True

    def _get(self, path: str, **params):
        r = self.http.get(self.base + path, params=params, timeout=60)
        self._check(r)
        return r

    @staticmethod
    def _check(r) -> None:
        if r.status_code == 404 and "/api/cctv-review/" in r.url:
            raise SystemExit("主機沒有開放判讀入口（主機設定檔沒設 CCTV_REVIEW_TOKEN 或監視器截圖）")
        if r.status_code == 401:
            raise SystemExit("判讀權杖驗證失敗：CCTV_REVIEW_TOKEN 與主機不一致")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:300]
            raise SystemExit(f"主機回應 {r.status_code}：{detail}")

    def pending(self, d: date, limit: int) -> dict:
        data = self._get("/api/cctv-review/pending", date=d.isoformat(), limit=limit).json()
        # 每次重建暫存資料夾：只留這一批的圖，不累積
        folder = os.path.join(tempfile.gettempdir(), "safetyops_cctv_review")
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder, exist_ok=True)
        for it in data["pending"]:
            sid = int(it["snapshot_id"])
            path = os.path.join(folder, f"{sid}.jpg")
            with open(path, "wb") as f:
                f.write(self._get(f"/api/cctv-review/image/{sid}").content)
            it["image_path"] = path
        return data

    def record(self, data: dict) -> str:
        r = self.http.post(self.base + "/api/cctv-review/record", json=data, timeout=120)
        self._check(r)
        return r.json()["message"]

    def summary(self, d: date) -> str:
        return self._get("/api/cctv-review/summary", date=d.isoformat()).text


# ---------------------------------------------------------------------------
# 本機模式
# ---------------------------------------------------------------------------
class Local:
    def __init__(self):
        from app import cctv_review_core as core
        from app.db import init_db
        init_db()
        self.core = core

    def pending(self, d: date, limit: int) -> dict:
        data = self.core.pending(d, limit)
        for it in data["pending"]:
            it["image_path"] = self.core.local_image_path(it["snapshot_id"])
        return data

    def record(self, data: dict) -> str:
        return self.core.record(data)

    def summary(self, d: date) -> str:
        return self.core.summary(d)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["pending", "record", "summary"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--date", default=date.today().isoformat())
    ap.add_argument("--limit", type=int, default=60)
    a = ap.parse_args()
    server = (env("CCTV_REVIEW_SERVER") or "").strip()
    src = Remote(server) if server else Local()
    d = date.fromisoformat(a.date)
    if a.cmd == "pending":
        print(json.dumps(src.pending(d, a.limit), ensure_ascii=False, indent=1))
    elif a.cmd == "record":
        if not a.file:
            ap.error("record 需要結果 JSON 檔路徑")
        with open(a.file, encoding="utf-8-sig") as f:
            print(src.record(json.load(f)))
    else:
        print(src.summary(d))


if __name__ == "__main__":
    main()
