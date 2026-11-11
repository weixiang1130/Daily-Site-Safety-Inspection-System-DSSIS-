# -*- coding: utf-8 -*-
"""看板設定的地端覆寫（app/site_board.py 的 apply_local／prune_local）測試。

要守住的行為：只改內網看板某一區塊（緊急連絡人）之後——
  - 雲端同步整包帶回舊設定：內網仍顯示覆寫的內容
  - 雲端改了別的區塊（公告）：覆寫仍有效（舊做法「整份比時間」在這裡會把聯絡人洗回舊的）
  - 雲端改了同一區塊：以雲端為準，覆寫在同步時作廢
純函式，不連資料庫。名稱全是虛構。

用法（在 backend/onprem 目錄下）：python ../tools/test_board_local.py
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))

from app.site_board import apply_local, board_payload, load_config, load_local, prune_local  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok, name):
    RESULTS.append((bool(ok), name))


OLD = [{"role": "鄰近醫院", "name": "甲醫院", "phone": "02-0000-0001"}]
NEW = [{"role": "鄰近醫院", "name": "乙醫院", "phone": "02-0000-0002"},
       {"role": "鄰近醫院", "name": "丙醫院", "phone": "02-0000-0003"}]
LOCAL = json.dumps({"contacts": {"value": NEW, "base": OLD, "at": "2027-01-01T08:00:00+08:00"}}, ensure_ascii=False)


class FakeSite:
    id, code, name, board_revision, board_cctv_mode = 1, "T01", "測試工地", 3, None

    def __init__(self, config, local):
        self.board_config = json.dumps(config, ensure_ascii=False) if config is not None else None
        self.board_local = local


def names(cfg):
    return [c["name"] for c in cfg["contacts"]]


def main() -> None:
    cloud = {"contacts": OLD, "announcements": [], "schedule": [], "updated_at": "2026-12-01T09:00"}

    p = board_payload(FakeSite(cloud, LOCAL))
    check(names(p["config"]) == ["乙醫院", "丙醫院"] and p["local_sections"] == ["contacts"],
          "雲端沒動聯絡人：看板顯示覆寫、local_sections 標出來")
    check(prune_local(json.dumps(cloud, ensure_ascii=False), LOCAL) is not None, "同步後覆寫保留")

    later = dict(cloud, announcements=[{"title": "停電公告", "body": "週六停電"}], updated_at="2027-02-01T09:00")
    p = board_payload(FakeSite(later, LOCAL))
    check(names(p["config"]) == ["乙醫院", "丙醫院"] and len(p["config"]["announcements"]) == 1,
          "雲端之後只改公告（時間比覆寫新）：聯絡人仍是覆寫、公告是雲端新的")
    check(prune_local(later, LOCAL) is not None, "雲端只改公告：覆寫不作廢")

    changed = dict(cloud, contacts=[{"role": "鄰近醫院", "name": "丁醫院", "phone": "02-0000-0004"}])
    p = board_payload(FakeSite(changed, LOCAL))
    check(names(p["config"]) == ["丁醫院"] and p["local_sections"] == [], "雲端改了聯絡人：以雲端為準")
    check(prune_local(changed, LOCAL) is None, "雲端改了聯絡人：同步時覆寫作廢")

    p = board_payload(FakeSite(dict(cloud, contacts=NEW), LOCAL))
    check(names(p["config"]) == ["乙醫院", "丙醫院"], "設定本身已是新內容（搬遷前的狀態）：內容正確")

    two = json.dumps({"contacts": {"value": NEW, "base": OLD},
                      "schedule": {"value": [{"start": "08:00", "end": "09:00", "label": "晨會"}], "base": []}},
                     ensure_ascii=False)
    kept = load_local(prune_local(changed, two))
    check(list(kept) == ["schedule"], "兩個區塊各自判斷：聯絡人作廢、作業循環保留")

    p = board_payload(FakeSite(cloud, None))
    check(names(p["config"]) == ["甲醫院"] and p["local_sections"] == [], "沒有覆寫：照雲端")
    p = board_payload(FakeSite(None, LOCAL))
    check(p["config"]["contacts"] == [] and p["config"]["safety"] == {"start_date": "", "base_days": ""},
          "沒有設定：補預設值，覆寫的 base 對不上不套用")
    for bad in ("{壞掉", "[]", '{"contacts": "x"}', '{"other": {"value": 1}}', '{"contacts": {"base": []}}'):
        c = load_config(cloud)
        check(apply_local(c, bad) == [] and names(c) == ["甲醫院"] and prune_local(cloud, bad) is None,
              f"壞掉或不認得的覆寫不套用也不報錯：{bad[:12]}")
    check(load_config("{壞掉")["contacts"] == [] and load_config(123 if False else None)["schedule"] == [],
          "壞掉的設定當空設定")
    base_reordered = json.dumps({"contacts": {"value": NEW, "base": [{"phone": "02-0000-0001", "name": "甲醫院", "role": "鄰近醫院"}]}},
                                ensure_ascii=False)
    check(apply_local(load_config(cloud), base_reordered) == ["contacts"], "比對內容不受欄位順序影響")

    for ok, name in RESULTS:
        print(("PASS " if ok else "FAIL ") + name)
    fails = sum(1 for ok, _ in RESULTS if not ok)
    print(f"summary: {len(RESULTS) - fails} pass, {fails} fail")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
