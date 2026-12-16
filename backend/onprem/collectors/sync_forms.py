"""把雲端填報系統的表單資料同步回地端。

為什麼是這個架構
----------------
填報留在雲端：工地是拿手機在現場填，要能從外網進得來。
戰情室搬到地端：大螢幕整天開著、每分鐘更新環境數據與監視器初判，
掛在雲端會持續吃掉方案額度，而這些資料的來源本來就都在公司網路內。

所以雲端只負責收表單，這支程式定時把資料抓回地端，儀表板一律讀地端資料庫。
好處是雲端額度只花在真正的填報上，而且雲端就算暫時連不上，
牆上仍看得到最後一次同步的內容。

比對方式
--------
工地與廠商用 code 比對（本來就是唯一鍵）。表單與缺失用 cloud_id 比對——
兩邊各自產生流水號，直接沿用 id 會撞號，把不同的資料蓋掉。

設定（見 .env.onprem.example）：

    CLOUD_API_URL      雲端站台網址
    CLOUD_SYNC_TOKEN   與站台 SITE_AGENT_TOKEN 相同的權杖
    SYNC_INTERVAL      每輪間隔秒數，預設 43200（12 小時）
    SYNC_WORKLOG       true 時同一輪順便把出工資料庫（worklog_*）拉一份副本。
                       只在中央主機開；工地檢視器不需要，也不該多打雲端。

用法（在 backend/onprem 目錄下執行）：

    python -m collectors.sync_forms            # 跑一輪就結束
    python -m collectors.sync_forms --loop     # 持續執行
    python -m collectors.sync_forms --full     # 忽略同步進度，全部重抓
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    sys.exit("需要 requests 套件，請先執行：pip install requests")

from app.db import (BASE_DIR, Coordination, Finding, Inspection, SessionLocal,
                    Site, User, Vendor, WorklogReject, WorklogReport,
                    WorklogTrade, WorklogTradeAlias, init_db)

from app.paths import data_path
from app.site_board import prune_local

from .cloud_budget import spend
from .config import env, load_env, log

TIMEOUT = 60

# SYNC_INTERVAL 未設定時的預設輪距。工地填報不頻繁，12 小時是文件化的
# 建議節奏（.env.onprem.example）。site_runner 也 import 這個值——
# 兩個進入點各寫一個預設數字的話，改一邊另一邊不會跟上。
DEFAULT_INTERVAL = 43200

# 同步進度存成檔案而不是資料庫欄位：這是這支程式自己的狀態，
# 跟業務資料無關，混進資料表只會讓人以為它有什麼業務意義。
STATE_FILE = Path(data_path("state/sync_state.json", Path(BASE_DIR) / "sync_state.json"))


def _state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        # 進度檔壞掉就當作沒同步過。全部重抓比較慢，但不會漏資料。
        log("同步進度檔讀取失敗，本輪改為全量同步")
        return {}


def read_state() -> Optional[str]:
    return _state().get("since")


def seconds_since_last_sync() -> Optional[float]:
    """距離上次成功同步過了幾秒；沒同步過回 None。

    給「重啟後要不要立刻同步」用。工地檢視器若因故障每十幾秒重啟一次，
    而每次啟動都無條件同步，就會變成對自家雲端額度的攻擊——實測一台
    這樣的機器每月產生約 20 萬次呼叫，是整站正常用量的十倍以上。
    """
    at = _state().get("last_sync_at")
    if not at:
        return None
    try:
        return (datetime.now() - datetime.fromisoformat(at)).total_seconds()
    except ValueError:
        return None


def _write_state(**changes) -> None:
    # 合併寫入：表單與出工資料庫各有自己的游標，整檔覆蓋會把另一個洗掉，
    # 下一輪就變成全量重抓。先寫暫存檔再換名：直接覆寫時檔案有一瞬間是空的，
    # 另一個同時執行的同步讀到空檔會當成沒同步過，再把只剩自己游標的內容寫回去。
    d = _state()
    d.update(changes)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def write_state(since: Optional[str]) -> None:
    if since:
        _write_state(since=since,
                     last_sync_at=datetime.now().isoformat(timespec="seconds"))


SYNC_USER = "cloud-sync"


def sync_user_id(db) -> int:
    """取得（必要時建立）同步用的佔位帳號。

    inspections.inspector_id 不可為空且是外鍵，但地端不做帳號同步——牆上顯示的
    是表單裡填的 inspector_name。隨便填 0 在 SQLite 看起來沒事，到了正式環境的
    SQL Server 會因外鍵限制整批寫不進去。

    帳號本身無法登入：password_hash 填不可能對應到任何密碼的值。
    """
    u = db.query(User).filter(User.username == SYNC_USER).first()
    if not u:
        u = User(username=SYNC_USER, password_hash="!雲端同步專用，無法登入",
                 display_name="雲端同步", role="system", active=False)
        db.add(u)
        db.flush()
    return u.id


def building_of(row) -> Optional[str]:
    """棟別，防禦性截斷到欄位長度（32 字）。

    雲端此欄是無上限的 TEXT，地端是 NVARCHAR(32)。整批同步共用一個
    commit，一筆超長值會讓整批 rollback、進度不推進、之後每輪重抓
    同一批毒資料——牆面從此停止更新。寧可截斷一個標籤，也不能讓
    整條同步鏈停擺。（雲端入口已擋 >32 的寫入，這裡是第二道防線。）
    """
    v = (row.get("building") or "").strip()
    return v[:32] or None


def parse_dt(v) -> Optional[datetime]:
    """雲端回傳的是 ISO 字串（含時區）。地端一律存本地時間。"""
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def parse_date(v) -> Optional[date]:
    dt = parse_dt(v)
    return dt.date() if dt else None


def fetch(since: Optional[str], path: str = "/api/v1/export") -> dict:
    base = env("CLOUD_API_URL").rstrip("/")
    token = env("CLOUD_SYNC_TOKEN")
    if not base or not token:
        raise RuntimeError("未設定 CLOUD_API_URL 或 CLOUD_SYNC_TOKEN")

    # 每日硬上限：不論上游怎麼壞，這台機器每天最多只打固定次數。
    # 2026-09-03 就是「重啟即同步」的迴圈把免費額度燒光的。
    if not spend("sync_forms"):
        raise RuntimeError("今日雲端呼叫已達上限，本輪不同步（保護機制）")

    r = requests.get(
        f"{base}{path}",
        params={"since": since} if since else {},
        headers={"X-Agent-Token": token},
        timeout=TIMEOUT,
    )
    if r.status_code == 401:
        raise RuntimeError("權杖驗證失敗，請確認 CLOUD_SYNC_TOKEN 與站台的 "
                           "SITE_AGENT_TOKEN 相同")
    r.raise_for_status()
    return r.json()


def sync_once(full: bool = False) -> tuple:
    """同步一輪。回傳（訊息, 是否還有未取回的資料）。"""
    since = None if full else read_state()
    data = fetch(since)

    db = SessionLocal()
    counts = {"工地": 0, "廠商": 0, "檢查表": 0, "協議紀錄": 0, "缺失": 0}
    try:
        placeholder_id = sync_user_id(db)
        # --- 參照資料：以 code 比對 ---
        for row in data.get("sites", []):
            site = db.query(Site).filter(Site.code == row["code"]).first()
            if not site:
                site = Site(code=row["code"])
                db.add(site)
                counts["工地"] += 1
            site.name = row["name"]
            site.department = row.get("department")
            site.sort_order = row.get("sort_order") or 0
            site.active = bool(row.get("active", True))
            # 舊雲端尚未部署此欄位時保留本機值；空設定也須同步以傳遞刪除。
            # 只想改內網看板某一區塊（例如緊急連絡人）走地端覆寫 board_local（app/site_board.py）：
            # 這裡照舊整包收雲端的，再把雲端已改過的區塊的覆寫作廢，其餘覆寫繼續有效。
            if "board_config" in row:
                site.board_config = row["board_config"]
                site.board_revision = row.get("board_revision") or 0
                site.board_local = prune_local(site.board_config, site.board_local)

        for row in data.get("vendors", []):
            v = db.query(Vendor).filter(Vendor.code == row["code"]).first()
            if not v:
                v = Vendor(code=row["code"])
                db.add(v)
                counts["廠商"] += 1
            v.name = row["name"]
            v.active = bool(row.get("active", True))
        db.flush()

        site_ids = {s.code: s.id for s in db.query(Site).all()}
        vendor_ids = {v.code: v.id for v in db.query(Vendor).all()}

        def site_id_of(row) -> Optional[int]:
            return site_ids.get(row.get("site_code"))

        # --- 檢查表 ---
        for row in data.get("inspections", []):
            sid = site_id_of(row)
            if sid is None:
                continue          # 工地還沒同步到，下一輪再處理
            obj = (db.query(Inspection)
                   .filter(Inspection.cloud_id == row["id"]).first())
            if not obj:
                obj = Inspection(cloud_id=row["id"], site_id=sid,
                                 form_code=row["form_code"],
                                 inspector_id=placeholder_id)
                db.add(obj)
                counts["檢查表"] += 1
            obj.site_id = sid
            obj.building = building_of(row)
            obj.inspect_date = parse_date(row.get("inspect_date")) or date.today()
            obj.location = row.get("location")
            obj.inspector_name = row.get("inspector_name")
            obj.status = row.get("status") or "submitted"
            obj.submitted_at = parse_dt(row.get("submitted_at"))
            obj.created_at = parse_dt(row.get("created_at")) or datetime.now()
            obj.fail_count = row.get("fail_count")
            if "vendor_name" in row:     # 舊雲端沒有的欄位不洗掉
                obj.vendor_name = _cut(row["vendor_name"], 64)

        # --- 協議紀錄 ---
        for row in data.get("coordinations", []):
            sid = site_id_of(row)
            if sid is None:
                continue
            obj = (db.query(Coordination)
                   .filter(Coordination.cloud_id == row["id"]).first())
            if not obj:
                obj = Coordination(cloud_id=row["id"], site_id=sid)
                db.add(obj)
                counts["協議紀錄"] += 1
            obj.site_id = sid
            obj.building = building_of(row)
            obj.meeting_date = parse_date(row.get("meeting_date")) or date.today()
            obj.work_date = parse_date(row.get("work_date")) or date.today()
            obj.recorder_name = row.get("recorder_name")
            obj.status = row.get("status") or "submitted"
            obj.submitted_at = parse_dt(row.get("submitted_at"))
            obj.created_at = parse_dt(row.get("created_at")) or datetime.now()
            obj.attendee_count = row.get("attendee_count")

        db.flush()
        insp_ids = dict(db.query(Inspection.cloud_id, Inspection.id)
                        .filter(Inspection.cloud_id.isnot(None)).all())
        coord_ids = dict(db.query(Coordination.cloud_id, Coordination.id)
                         .filter(Coordination.cloud_id.isnot(None)).all())

        # --- 缺失（儀表板的主要資料來源）---
        for row in data.get("findings", []):
            sid = site_id_of(row)
            if sid is None:
                continue
            obj = db.query(Finding).filter(Finding.cloud_id == row["id"]).first()
            if not obj:
                obj = Finding(cloud_id=row["id"], site_id=sid, description="")
                db.add(obj)
                counts["缺失"] += 1
            obj.site_id = sid
            obj.building = building_of(row)
            obj.source = row.get("source") or "inspection"
            obj.found_at = parse_dt(row.get("found_at")) or datetime.now()
            obj.location = row.get("location")
            obj.hazard_code = row.get("hazard_code")
            obj.hazard_label = row.get("hazard_label")
            obj.description = row.get("description") or ""
            obj.vendor_id = vendor_ids.get(row.get("vendor_code"))
            obj.severity = row.get("severity") or "minor"
            obj.action_type = row.get("action_type") or "onsite"
            obj.due_date = parse_date(row.get("due_date"))
            obj.fixed_at = parse_dt(row.get("fixed_at"))
            obj.verified_at = parse_dt(row.get("verified_at"))
            obj.status = row.get("status") or "open"
            obj.created_at = parse_dt(row.get("created_at")) or datetime.now()
            # 舊雲端沒有這些欄位：有帶才寫，不要洗成空的
            if "responsible_person" in row:
                obj.responsible_person = _cut(row["responsible_person"], 64)
                obj.dispositions = _cut(row.get("dispositions"), 64)
                obj.fix_note = row.get("fix_note")
                obj.review_note = row.get("review_note")
                obj.penalty = _money(row.get("penalty"))
                obj.inspection_id = insp_ids.get(row.get("inspection_id"))
                obj.coordination_id = coord_ids.get(row.get("coordination_id"))

        # 雲端已刪除的缺失（單據作廢、修改時拿掉的）。空清單或一次要刪過半不動：
        # 比較可能是雲端出狀況，不是真的刪了那麼多
        live = data.get("live_finding_ids")
        if live:
            keep = set(live)
            mine = db.query(Finding).filter(Finding.cloud_id.isnot(None)).all()
            gone = [f for f in mine if f.cloud_id not in keep]
            if len(gone) * 2 > len(mine):
                log(f"雲端缺失比地端少 {len(gone)}／{len(mine)} 筆，過半，本輪不刪")
            else:
                for f in gone:
                    db.delete(f)
                if gone:
                    counts["缺失移除"] = len(gone)

        db.commit()
    finally:
        db.close()

    # 資料成功寫入才推進進度。先推進的話，寫入失敗那一批就永遠補不回來了。
    write_state(data.get("next_since"))

    msg = "、".join(f"{k} 新增 {v}" for k, v in counts.items() if v) or "無新增"
    total = sum(len(data.get(k, [])) for k in
                ("findings", "inspections", "coordinations"))
    msg = f"取得 {total} 筆異動，{msg}"

    # 這一批被上限截斷代表還有更多。但若進度沒有往前推，再抓一次也是同一批，
    # 會變成無窮迴圈——這種情況停下來，由下一輪重試。
    more = bool(data.get("truncated")) and data.get("next_since") != since
    if data.get("truncated"):
        msg += "（達單次上限，尚有未同步的資料）"
    return msg, more


def worklog_enabled() -> bool:
    return (env("SYNC_WORKLOG", "") or "").strip().lower() in ("1", "true", "yes", "on")


def _money(v):
    """雲端的金額是字串（"5000.00"）。要轉成 Decimal 再寫：同一批有的有值、有的是空值時，
    SQL Server 把字串轉 numeric 會溢位（8115），整輪同步失敗——2026-11-19 起每輪都卡在這裡。
    看不懂或超出欄位範圍（numeric(12,2)）的當作沒有。"""
    from decimal import Decimal, InvalidOperation
    if v in (None, ""):
        return None
    try:
        x = Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    return x if abs(x) < Decimal("1e10") else None


def _cut(v, n: int) -> Optional[str]:
    return str(v)[:n] if v else None


def sync_worklog_once(full: bool = False) -> tuple:
    """出工資料庫同步一輪。回傳（訊息, 是否還有未取回的資料）。

    正本在雲端（GitHub 每晚寫入），地端只是副本：以雲端 id（cloud_id）比對，
    不在地端自行判斷「同一天同一廠商」；雲端刪掉的列以最後一頁的 live_ids 對帳刪除。游標是雲端給的「更新時間|id」字串，
    原樣存回、原樣送出，不在地端解析——兩邊時區不同，解析後再格式化容易
    差幾個小時而漏資料。
    """
    since = None if full else _state().get("worklog_since")
    data = fetch(since, "/api/v1/export/worklog")
    reports = data.get("reports", [])

    db = SessionLocal()
    added = removed = 0
    try:
        cloud_ids = [r["id"] for r in reports]
        existing = {}
        # SQL Server 單一查詢的參數上限約 2100，分批查
        for i in range(0, len(cloud_ids), 500):
            for obj in (db.query(WorklogReport)
                        .filter(WorklogReport.cloud_id.in_(cloud_ids[i:i + 500]))):
                existing[obj.cloud_id] = obj

        for row in reports:
            obj = existing.get(row["id"])
            if not obj:
                obj = WorklogReport(cloud_id=row["id"])
                db.add(obj)
                added += 1
            obj.site_code = _cut(row.get("site_code"), 32)
            obj.report_date = parse_date(row.get("report_date"))
            obj.building = (row.get("building") or "")[:32]
            obj.vendor = (row.get("vendor") or "")[:64]
            obj.headcount = row.get("headcount")
            obj.trade_summary = _cut(row.get("trade_summary"), 128)
            obj.supervisor = _cut(row.get("supervisor"), 64)
            obj.tasks = row.get("tasks")
            obj.reported_at = parse_dt(row.get("reported_at"))
            obj.message_id = _cut(row.get("message_id"), 64)
            obj.updated_at = parse_dt(row.get("updated_at"))
            obj.synced_at = datetime.now()
            db.flush()

            # 工種明細整組替換：更正版可能少了某個工種，逐筆 upsert 會殘留舊的。
            # 截斷後同名的合併（雲端欄位不限長度，地端 32 字）。
            db.query(WorklogTrade).filter(
                WorklogTrade.report_id == obj.id).delete(synchronize_session=False)
            merged = {}
            for t in row.get("trades") or []:
                name = str(t.get("trade") or "").strip()[:32]
                if name and isinstance(t.get("headcount"), int):
                    merged[name] = merged.get(name, 0) + t["headcount"]
            for name, hc in merged.items():
                db.add(WorklogTrade(report_id=obj.id, trade=name, headcount=hc))

        # 雲端已刪除的列（同一則訊息改判到別的鍵、被蓋過的舊列）：最後一頁附上
        # 雲端現存的全部 id，不在其中的地端列刪掉。雲端回空清單、或要刪掉超過
        # 一半時不動——那比較像雲端資料庫出事，副本正是這種時候要留著。
        live = data.get("live_ids")
        if live is not None and not data.get("truncated"):
            live = set(live)
            local = dict(db.query(WorklogReport.cloud_id, WorklogReport.id).all())
            stale = [rid for cid, rid in local.items() if cid not in live]
            if stale and (not live or len(stale) * 2 > len(local)):
                log(f"出工資料庫：雲端少了 {len(stale)}／{len(local)} 筆，比例異常，本輪不刪地端副本")
            elif stale:
                for i in range(0, len(stale), 500):
                    part = stale[i:i + 500]
                    db.query(WorklogTrade).filter(
                        WorklogTrade.report_id.in_(part)).delete(synchronize_session=False)
                    db.query(WorklogReport).filter(
                        WorklogReport.id.in_(part)).delete(synchronize_session=False)
                removed = len(stale)

        # 歸類與解析失敗清單筆數少，雲端每次全量給，這裡整批覆蓋
        if "aliases" in data:
            db.query(WorklogTradeAlias).delete(synchronize_session=False)
            aliases = {a["trade"][:32]: a["trade_group"][:32] for a in data["aliases"]}
            for trade, group in aliases.items():
                db.add(WorklogTradeAlias(trade=trade, trade_group=group))
        if "rejects" in data:
            db.query(WorklogReject).delete(synchronize_session=False)
            rejects = {x["message_id"][:64]: x for x in data["rejects"]}
            for mid, x in rejects.items():
                db.add(WorklogReject(message_id=mid, site_code=_cut(x.get("site_code"), 32),
                                     reported_at=parse_dt(x.get("reported_at"))))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    # 與表單同步相同：寫入成功才推進游標
    nxt = data.get("next_since")
    if nxt:
        _write_state(worklog_since=nxt)

    msg = f"出工資料庫：取得 {len(reports)} 筆異動，新增 {added}"
    if removed:
        msg += f"、移除雲端已刪除的 {removed} 筆"
    more = bool(data.get("truncated")) and nxt != since
    if data.get("truncated"):
        msg += "（達單次上限，尚有未同步的資料）"
    return msg, more


def main() -> None:
    load_env()
    # 切換到內網填報之後（FORMS_ONPREM=true），內網才是正本：再從雲端同步會把內網改過的
    # 缺失蓋回雲端舊值、甚至依雲端清單刪掉。排程沒停掉（例如重跑安裝腳本）也不能動資料
    if (env("FORMS_ONPREM", "") or "").strip().lower() == "true":
        log("內網填報已開放（已切換），不再從雲端同步；請停用 SafetyOps-Sync 排程")
        return
    init_db()
    interval = int(env("SYNC_INTERVAL", str(DEFAULT_INTERVAL)) or DEFAULT_INTERVAL)
    loop = "--loop" in sys.argv
    full = "--full" in sys.argv

    wl_full = full
    while True:
        try:
            more = True
            while more:
                msg, more = sync_once(full=full)
                full = False      # 全量只做第一輪
                log(msg)
        except Exception as e:                          # noqa: BLE001
            log(f"本輪失敗：{e}")
        # 出工資料庫接在表單同步之後：雲端資料庫剛被上面那次查詢喚醒，
        # 同一輪多查幾張表不會多一段醒著的時間。獨立 try——出工同步壞掉
        # 不能拖累牆上的缺失資料。
        if worklog_enabled():
            try:
                more = True
                while more:
                    msg, more = sync_worklog_once(full=wl_full)
                    wl_full = False
                    log(msg)
            except Exception as e:                      # noqa: BLE001
                log(f"出工資料庫同步失敗：{e}")
        if not loop:
            return
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("已停止")
