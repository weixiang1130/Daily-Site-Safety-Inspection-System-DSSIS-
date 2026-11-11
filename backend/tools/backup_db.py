# -*- coding: utf-8 -*-
"""資料庫每日備份：SQL Server → .bak（含 CHECKSUM），驗證後只保留最近幾份。

為什麼要有這支
--------------
單據、簽名紀錄、缺失、監視器判讀全在 SQL Server（目前是筆電上的 LocalDB），
照片與 PDF 在 uploads/。uploads/ 在 OneDrive 同步資料夾內，硬碟壞了還在；
資料庫卻沒有任何備份——筆電一壞，單據與查核紀錄就沒了。

做什麼
------
1. BACKUP DATABASE … WITH CHECKSUM 到 BACKUP_DIR，檔名帶日期時間
2. RESTORE VERIFYONLY 驗證這份檔案讀得回來；驗證失敗回傳非 0（排程日誌看得到）。
   這一步要 CREATE DATABASE 權限：正式主機的服務帳號只有 db_backupoperator 時會略過並在日誌提示
   （2026-11-11 以同權限帳號實測），讀回驗證改由 DBA 每月 --restore-test
3. 只刪「本工具產生、同一個資料庫」的舊檔，保留最近 BACKUP_KEEP 份（預設 14）

不壓縮：Express 與 LocalDB 不一定支援 WITH COMPRESSION。

備份放哪裡（BACKUP_DIR，必填）
------------------------------
**沒設 BACKUP_DIR（或 DATA_DIR）就不備份**（2026-11-10 決定：開發筆電容量不夠，先不備份，留給正式主機）。
正式主機設成資訊單位有備份的磁碟或網路路徑——目的是「這台機器壞了還救得回來」。
SQL Server Express 以服務帳號寫檔，那個資料夾要給服務帳號寫入權限（LocalDB 則是以登入者寫入）。
一份約等於資料庫大小（2026-11 約 160 MB），保留 BACKUP_KEEP 份要預留對應空間。
**不要放進 repo 資料夾**：.bak 內含真實姓名，repo 是公開的。

用法
----
    python backend/tools/backup_db.py                 # 備份＋驗證＋清舊檔
    python backend/tools/backup_db.py --restore-test  # 另外實際還原到暫存資料庫、比對表數後刪除
    python backend/tools/backup_db.py --list          # 列出目前的備份

排程：backend/scripts/run_backup.cmd。setup_onprem_host.ps1 只在 .env.onprem 有設 BACKUP_DIR 時
註冊 SafetyOps-Backup（每天 12:30；錯過時開機後補跑一次）。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ONPREM = ROOT / "backend" / "onprem"
sys.path.insert(0, str(ONPREM))

from app.envfile import load_env  # noqa: E402

load_env()

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app import db  # noqa: E402



def backup_dir() -> Path:
    d = os.environ.get("BACKUP_DIR", "").strip()
    if not d and os.environ.get("DATA_DIR", "").strip():
        # 正式主機沒另指時放資料根目錄的 backup\（資訊處對整個資料根目錄做異地備份）
        d = os.path.join(os.environ["DATA_DIR"].strip(), "backup")
    if not d:
        raise SystemExit("未設定 BACKUP_DIR，不備份（正式主機在 .env.onprem 設定備份資料夾）")
    p = Path(d).resolve()
    try:
        p.relative_to(ROOT)
    except ValueError:
        return p
    raise SystemExit(f"BACKUP_DIR 不能在 repo 資料夾內（{p}）：備份含真實姓名，repo 是公開的")


def keep_count() -> int:
    try:
        return max(1, int(os.environ.get("BACKUP_KEEP") or 14))
    except ValueError:
        return 14


def connect():
    """回傳 autocommit 的 DB-API 連線：BACKUP／RESTORE 不能包在交易裡。"""
    if not db.IS_MSSQL:
        raise SystemExit("只支援 SQL Server（目前設定不是 mssql）")
    eng = create_engine(db.DATABASE_URL, poolclass=NullPool)
    raw = eng.raw_connection()
    conn = raw.driver_connection
    conn.autocommit = True
    return raw, conn


def run(cur, sql: str, *params):
    """執行並把所有結果集讀完。BACKUP 會回一連串進度訊息，不讀完就提早返回，
    留下一份不完整的 .bak 而且不報錯。"""
    cur.execute(sql, *params)
    while cur.nextset():
        pass


def qname(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def file_re(dbname: str):
    return re.compile(rf"^{re.escape(dbname)}_\d{{8}}_\d{{6}}\.bak$")


def list_backups(folder: Path, dbname: str) -> list[Path]:
    rx = file_re(dbname)
    if not folder.exists():
        return []
    return sorted((p for p in folder.iterdir() if p.is_file() and rx.match(p.name)),
                  key=lambda p: p.name)


def restore_test(cur, dbname: str, bak: Path) -> None:
    """還原到暫存資料庫、比對使用者資料表數量，最後刪除暫存庫。"""
    tmpdb = f"{dbname}_RestoreTest"
    cur.execute("SELECT COUNT(*) FROM sys.tables WHERE is_ms_shipped = 0")
    src_tables = cur.fetchone()[0]
    cur.execute("RESTORE FILELISTONLY FROM DISK = ?", str(bak))
    files = cur.fetchall()
    while cur.nextset():
        pass
    # 暫存庫的檔案放 SQL Server 自己的預設資料夾：還原檔案是 SQL Server 服務寫的，它一定寫得進去。
    # 放這支程式的暫存資料夾的話，SQL Server Express（NT Service\MSSQL$SQLEXPRESS）沒有權限寫入，
    # 還原演練永遠失敗（LocalDB 以登入者執行才剛好寫得進）。DROP DATABASE 會一併刪掉這些檔
    cur.execute("SELECT CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(4000)), "
                "CAST(SERVERPROPERTY('InstanceDefaultLogPath') AS nvarchar(4000))")
    data_dir, log_dir = cur.fetchone()
    if not data_dir:
        raise SystemExit("讀不到 SQL Server 的預設資料夾（InstanceDefaultDataPath），無法做還原測試")
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    moves, params = [], []
    for i, f in enumerate(files):
        logical, ftype = f[0], f[2]
        folder = (log_dir or data_dir) if ftype == "L" else data_dir
        ext = ".ldf" if ftype == "L" else ".mdf"
        moves.append("MOVE ? TO ?")
        params += [logical, os.path.join(folder, f"{tmpdb}_{stamp}_{i}{ext}")]
    run(cur, f"IF DB_ID(?) IS NOT NULL BEGIN ALTER DATABASE {qname(tmpdb)} SET SINGLE_USER "
             f"WITH ROLLBACK IMMEDIATE; DROP DATABASE {qname(tmpdb)}; END", tmpdb)
    try:
        run(cur, f"RESTORE DATABASE {qname(tmpdb)} FROM DISK = ? WITH CHECKSUM, RECOVERY, "
                 + ", ".join(moves), str(bak), *params)
        cur.execute(f"SELECT COUNT(*) FROM {qname(tmpdb)}.sys.tables WHERE is_ms_shipped = 0")
        got = cur.fetchone()[0]
        print(f"還原測試：暫存庫 {tmpdb} 有 {got} 張資料表（來源 {src_tables} 張）")
        if got != src_tables:
            raise SystemExit("還原測試失敗：資料表數量不一致")
    finally:
        run(cur, f"IF DB_ID(?) IS NOT NULL BEGIN ALTER DATABASE {qname(tmpdb)} SET SINGLE_USER "
                 f"WITH ROLLBACK IMMEDIATE; DROP DATABASE {qname(tmpdb)}; END", tmpdb)


def main() -> int:
    ap = argparse.ArgumentParser(description="SQL Server 資料庫備份")
    ap.add_argument("--restore-test", action="store_true", help="另外實際還原到暫存庫驗證")
    ap.add_argument("--list", action="store_true", help="只列出現有備份")
    args = ap.parse_args()

    folder = backup_dir()
    raw, conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT DB_NAME()")
        dbname = cur.fetchone()[0]
        if args.list:
            for p in list_backups(folder, dbname):
                print(f"{p.name}  {p.stat().st_size / 1048576:.1f} MB")
            print(f"資料夾：{folder}")
            return 0

        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = folder / f"{dbname}_{stamp}.bak"
        # 先寫到暫存名，驗證過才改名：備份到一半當機，不會留下一份看起來正常的檔案
        part = bak.with_suffix(".bak.part")
        started = datetime.now()
        verified = True
        try:
            run(cur, f"BACKUP DATABASE {qname(dbname)} TO DISK = ? WITH INIT, FORMAT, CHECKSUM, "
                     f"NAME = ?", str(part), f"SafetyOps {dbname} {stamp}")
            try:
                run(cur, "RESTORE VERIFYONLY FROM DISK = ? WITH CHECKSUM", str(part))
            except Exception as e:                  # noqa: BLE001
                # RESTORE VERIFYONLY 要 CREATE DATABASE 權限（錯誤 262），部署手冊給服務帳號的 db_backupoperator 沒有。
                # 備份本身已 WITH CHECKSUM 逐頁檢查；讀回驗證改由 DBA 定期跑 --restore-test。其他錯誤照常失敗
                if "(262)" not in str(e) and "permission" not in str(e).lower():
                    raise
                verified = False
        except Exception:
            part.unlink(missing_ok=True)
            raise
        part.replace(bak)
        secs = (datetime.now() - started).total_seconds()
        how = "完成並驗證" if verified else "完成（寫入時已逐頁 CHECKSUM）"
        print(f"{started:%Y-%m-%d %H:%M:%S} 備份{how}：{bak.name}"
              f"（{bak.stat().st_size / 1048576:.1f} MB，{secs:.0f} 秒）")
        if not verified:
            print("注意：連線帳號沒有 CREATE DATABASE 權限，略過讀回驗證（RESTORE VERIFYONLY）。"
                  "請 DBA 每月以管理帳號執行一次 backup_db.py --restore-test 實際還原演練")

        if args.restore_test:
            restore_test(cur, dbname, bak)

        olds = list_backups(folder, dbname)[:-keep_count()]
        for p in olds:
            p.unlink()
        if olds:
            print(f"刪除舊備份 {len(olds)} 份，保留最近 {keep_count()} 份")
        print(f"資料夾：{folder}")
        return 0
    finally:
        raw.close()


if __name__ == "__main__":
    sys.exit(main())
