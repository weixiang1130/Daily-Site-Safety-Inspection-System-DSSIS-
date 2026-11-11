# -*- coding: utf-8 -*-
"""看板設定的地端覆寫（sites.board_local）：只改內網看板的某一區塊，不動雲端那份。

看板設定（緊急連絡人、作業循環、公告、無災害起算）以雲端為準，每次同步整包帶回；設定檔有
CLOUD_API_URL 時地端的看板管理頁是唯讀。要讓內網看板的某一區塊和雲端不同（例如緊急連絡人換成
鄰近醫院清單），用這支把那一區塊存成地端覆寫：
  - 雲端沒改那一區塊 → 內網看板一直顯示覆寫的內容（雲端改別的區塊不影響）
  - 雲端之後改了那一區塊 → 以雲端為準，覆寫在下次同步時自動作廢
切換到內網填報（不再有 CLOUD_API_URL）後，在看板管理頁存檔一次，覆寫就併進正式設定。
規則在 backend/onprem/app/site_board.py（apply_local／prune_local）。

用法（在 backend/onprem 目錄下）：
    python ../tools/board_local.py show  <工地代碼>
    python ../tools/board_local.py set   <工地代碼> <區塊> <JSON 檔>   # 區塊：contacts／schedule／announcements／safety
    python ../tools/board_local.py clear <工地代碼> [區塊]             # 不給區塊＝全部清掉
JSON 檔內容是那一區塊的值，例如 contacts：[{"role": "鄰近醫院", "name": "某某醫院", "phone": "02-0000-0000"}]
寫入前照看板管理頁同一套規則檢查（必填、長度、筆數上限）。伺服器每次請求都讀資料庫，不必重啟。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))

from app.db import SessionLocal, Site, init_db  # noqa: E402
from app.site_board import (LOCAL_SECTIONS, apply_local, load_config, load_local,  # noqa: E402
                            validate_config)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("show", "set", "clear"))
    ap.add_argument("site_code")
    ap.add_argument("section", nargs="?", choices=LOCAL_SECTIONS)
    ap.add_argument("json_file", nargs="?")
    a = ap.parse_args()
    init_db()                                   # 第一次用時補上 board_local 欄位
    db = SessionLocal()
    site = db.query(Site).filter(Site.code == a.site_code).first()
    if not site:
        sys.exit(f"找不到工地 {a.site_code}")
    cloud = load_config(site.board_config)      # 雲端那一份（覆寫不寫進這裡）
    local = load_local(site.board_local)

    if a.action == "show":
        shown = load_config(site.board_config)
        applied = apply_local(shown, site.board_local)
        for sec, item in local.items():
            state = "套用中" if sec in applied else "未套用（雲端已改過這一區塊，下次同步作廢）"
            n = len(item["value"]) if isinstance(item["value"], list) else 1
            print(f"{sec}：{state}，{n} 筆，設定於 {item.get('at', '?')}")
        if not local:
            print("沒有地端覆寫，看板照雲端設定顯示")
        return

    if a.action == "clear":
        for sec in ([a.section] if a.section else list(local)):
            local.pop(sec, None)
    else:
        if not a.section or not a.json_file:
            sys.exit("set 需要區塊與 JSON 檔")
        with open(a.json_file, encoding="utf-8-sig") as f:
            value = json.load(f)
        try:                                    # 整份一起驗（作業循環重疊、聯絡人必填等）
            cleaned = validate_config({**{k: cloud[k] for k in LOCAL_SECTIONS}, a.section: value})
        except ValueError as e:
            sys.exit(f"內容不合規定：{e}")
        local[a.section] = {"value": cleaned[a.section], "base": cloud[a.section],
                            "at": datetime.now().astimezone().isoformat(timespec="seconds")}
    site.board_local = json.dumps(local, ensure_ascii=False) if local else None
    db.commit()
    print(f"{a.site_code} 地端覆寫：{'、'.join(local) or '（無）'}")


if __name__ == "__main__":
    main()
