# -*- coding: utf-8 -*-
"""程式與資料分開：正式主機的資料根目錄（設定檔的 DATA_DIR）。

正式主機（資訊部部署）把「程式」和「資料」分在兩個地方，升級時整個程式資料夾換掉、
資料不動，也方便資訊部只對資料夾做備份與權限：

    D:\\SafetyOps\\app\\       ← 部署包解開的程式（差異包照原路徑覆蓋）；設定檔 .env.onprem 也在這裡
    D:\\SafetyOps\\data\\      ← 設定檔的 DATA_DIR（資訊處只用設定檔、不用環境變數）
        uploads\\            照片、簽名、PDF、監視器截圖（UPLOAD_DIR）
        state\\              同步進度、雲端呼叫額度等小狀態檔
        logs\\               各排程日誌（launcher 的 _common.cmd 決定）
        backup\\             資料庫每日備份（BACKUP_DIR 沒設時）
        brand\\              公司標誌 brand-*.local.png（不進版控）
        certs\\              HTTPS 憑證（建議位置）

設定檔本身固定在程式根目錄的 .env.onprem：資訊處手動維護、差異包永遠不含它，整包或差異覆蓋都不會動到。
沒設 DATA_DIR（開發筆電、測試站）＝一切照舊：資料在 backend/onprem 底下、日誌在 repo 的 logs\。
個別路徑可再用 UPLOAD_DIR、BACKUP_DIR、LOG_DIR 單獨指定（優先於 DATA_DIR）。
本模組只讀 os.environ，呼叫前設定檔要已載入（app.db 一 import 就會載入）。
"""
from __future__ import annotations

import os
from pathlib import Path

# app/ → onprem/ → backend/ → 程式根目錄（repo 或部署包）
CODE_ROOT = Path(__file__).resolve().parents[3]
ONPREM_DIR = CODE_ROOT / "backend" / "onprem"


def data_root() -> Path | None:
    d = os.environ.get("DATA_DIR", "").strip()
    return Path(d) if d else None


def data_path(sub: str, legacy) -> str:
    """有 DATA_DIR 時回 <資料根目錄>/<sub>，否則回舊位置 legacy（行為不變）。"""
    root = data_root()
    return str(root / sub) if root else str(legacy)


def log_dir() -> str:
    """排程日誌資料夾（backend/scripts/_common.cmd 呼叫）：LOG_DIR → <DATA_DIR>/logs → <程式>/logs。

    由 Python 用 app 同一支 parse_env 讀設定檔，launcher 不自己解析：等號前後的空白、
    記事本存的 BOM、行尾空白，兩邊的理解才會一致（否則日誌和資料會靜靜分在兩個地方）。"""
    from .envfile import load_env
    load_env()
    d = os.environ.get("LOG_DIR", "").strip()
    return d or data_path("logs", CODE_ROOT / "logs")


if __name__ == "__main__":
    print(log_dir())
