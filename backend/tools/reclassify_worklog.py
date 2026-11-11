# -*- coding: utf-8 -*-
"""出工資料庫的整理欄位（廠商、工種）回填／重算。

worklog_reports（出工資料庫）與 work_logs（看板當日出工）寫入時會自動算好 vendor_name、trade_class、
trade_class_by（app/db.py 的 _fill_trade_class，規則在 app/trade_class.py）。這支用在：
  - 第一次加上這三欄時，把既有的歷史資料補齊
  - 工種判斷規則改了之後，整批重算（--all）
只寫這三個整理欄位，原文欄（vendor、trade_summary／trade、tasks）一律不動。
要退回：把三欄設回 NULL 即可（UPDATE <表> SET vendor_name=NULL, trade_class=NULL, trade_class_by=NULL）。

用法（在 backend/onprem 目錄下）：
    python ../tools/reclassify_worklog.py              # 只補三欄還是空的列
    python ../tools/reclassify_worklog.py --all        # 全部重算（改規則後）
    python ../tools/reclassify_worklog.py --dry-run    # 只算不寫：印出會改幾筆與工種分布
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))

from sqlalchemy import or_, update  # noqa: E402

from app.db import SessionLocal, WorkLog, WorklogReport, engine, init_db  # noqa: E402
from app.trade_class import classify_fields  # noqa: E402

FIELDS = ("vendor_name", "trade_class", "trade_class_by")


def run(model, trade_attr: str, all_rows: bool, dry: bool) -> None:
    db = SessionLocal()
    q = db.query(model.id, model.vendor, getattr(model, trade_attr), model.tasks,
                 *(getattr(model, f) for f in FIELDS))
    # 人工校正過的（trade_class_by = manual）一律不動
    q = q.filter(or_(model.trade_class_by.is_(None), model.trade_class_by != "manual"))
    if not all_rows:
        q = q.filter(or_(model.vendor_name.is_(None), model.trade_class_by.is_(None)))
    rows = q.all()
    db.close()
    changes, dist, unknown = [], Counter(), 0
    for rid, vendor, trade, tasks, *old in rows:
        new = classify_fields(vendor, trade, tasks)
        dist[new["trade_class"] or "（未判定）"] += 1
        unknown += new["trade_class"] is None
        if tuple(new[f] for f in FIELDS) != tuple(old):
            changes.append({"_id": rid, **{"v_" + f: new[f] for f in FIELDS}})
    name = model.__tablename__
    print(f"{name}：檢查 {len(rows)} 筆，要更新 {len(changes)} 筆，未判定 {unknown} 筆")
    print("  工種分布：" + "、".join(f"{k} {n}" for k, n in dist.most_common()))
    if dry or not changes:
        return
    from sqlalchemy import bindparam
    stmt = (update(model.__table__).where(model.__table__.c.id == bindparam("_id"))
            .values({f: bindparam("v_" + f) for f in FIELDS}))
    # Core 批次寫入：不經 ORM，所以不會觸發寫入前的自動計算（這裡已經算好了）
    with engine.begin() as conn:
        for i in range(0, len(changes), 500):
            conn.execute(stmt, changes[i:i + 500])
    print(f"  已更新 {len(changes)} 筆")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--all", action="store_true", help="全部重算（改規則後）")
    ap.add_argument("--dry-run", action="store_true", help="只算不寫")
    a = ap.parse_args()
    init_db()                      # 第一次跑時把三個欄位加上去
    run(WorklogReport, "trade_summary", a.all, a.dry_run)
    run(WorkLog, "trade", a.all, a.dry_run)


if __name__ == "__main__":
    main()
