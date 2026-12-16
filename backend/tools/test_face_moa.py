# -*- coding: utf-8 -*-
"""考勤門禁人數（collectors/face_moa.py）的計數與防呆測試。

用假的考勤系統（不連網、不連資料庫、不讀設定檔）測：
進出進、只有出、整頁重複、總數對不上不寫入、增量讀取、跨日重置、帳密錯誤後不再嘗試、
只准呼叫唯讀接口。

用法（在 backend/onprem 目錄下）：python ../tools/test_face_moa.py
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))
os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"
for k in [k for k in os.environ if k.startswith("FACE_MOA_")]:
    del os.environ[k]

from collectors import face_moa as fm  # noqa: E402

RESULTS: list[tuple[bool, str]] = []
TMP = Path(tempfile.mkdtemp(prefix="face_moa_test_"))
fm.STATE_FILE = TMP / "state.json"
WRITTEN: list = []
fm.write_counts = lambda site, res: WRITTEN.append((site, dict(res)))


def check(ok, name):
    RESULTS.append((bool(ok), name))


def rec(rid, staff, mode, hhmm="08:00"):
    return {"id": rid, "staffId": staff, "staffName": "某人", "logPhoto": "x" * 50,
            "time": f"2027-01-15 {hhmm}:00", "inOutMode": mode}


class FakeClient:
    """records：由舊到新；回傳時照系統由新到舊、每頁 20 筆。dup_pages：這幾頁改回第 0 頁的內容。"""
    calls: list = []

    def __init__(self, records, total=None, dup_pages=(), auth_code="0"):
        self.records, self.total, self.dup, self.auth = records, total, set(dup_pages), auth_code
        self.logged_out = False

    def login(self, email, password):
        FakeClient.calls.append("account/login")
        if self.auth != "0":
            raise fm.AuthFail(self.auth)

    def logout(self):
        self.logged_out = True

    def page(self, start, end, page):
        FakeClient.calls.append("access/v2/accessRecord")
        newest = list(reversed(self.records))
        p = 0 if page in self.dup else page
        lst = newest[p * 20:(p + 1) * 20]
        return {"code": 0, "total": len(self.records) if self.total is None else self.total, "list": lst}


def run(records, state=None, **kw):
    cli = FakeClient(records, **kw)
    res, st = fm.collect(lambda: cli, state or {}, date(2027, 1, 15))
    return res, st, cli


# 1. 進出進：最後是進＝在場；只有出：不在場但算出場人數
res, st, cli = run([rec(1, 101, 0), rec(2, 101, 1), rec(3, 101, 0),
                    rec(4, 102, 1),
                    rec(5, 103, 0), rec(6, 103, 1)])
check(res["present"] == 1, "進出進算在場、只有出與進出不算在場")
check(res["in"] == 2 and res["out"] == 3, f"進場／出場是不同人數（得 進{res['in']} 出{res['out']}）")
check(cli.logged_out, "算完會登出")
check(st["day"] == "2027-01-15" and len(st["recs"]) == 6, "狀態記當天紀錄")
check(all(r[2] is None for r in st["recs"]), "狀態不存時間以外的多餘欄位（時間也不存）")
check("某人" not in str(st), "狀態不含姓名")

# 2. 沒有員工編號或方向的紀錄不計
res, *_ = run([rec(1, 101, 0), rec(2, None, 0), rec(3, 104, 9)])
check(res["present"] == 1 and res["skipped"] == 2, "沒有員工編號或方向的紀錄不計、另計筆數")

# 3. 多頁：45 筆三頁
many = [rec(i, 200 + i, 0) for i in range(1, 46)]
res, *_ = run(many)
check(res["records"] == 45 and res["present"] == 45, "三頁 45 筆全讀到")

# 4. 整頁重複：第 1 頁回傳第 0 頁的內容 → 去重後少 20 筆、對不上總數 → 不寫
try:
    run(many, dup_pages={1})
    check(False, "整頁重複時要拒絕寫入")
except fm.Skip as e:
    check("對不上" in str(e), "整頁重複、去重後對不上總數 → 本輪不寫入")

# 5. 系統回報總數比讀到的多（有紀錄漏讀）→ 不寫
try:
    run(many, total=60)
    check(False, "總數對不上要拒絕寫入")
except fm.Skip:
    check(True, "總數對不上 → 本輪不寫入")

# 6. 增量：上一輪讀到 45 筆，這輪多 3 筆，只翻第一頁
_, st0, _ = run(many)
more = many + [rec(46, 201, 1), rec(47, 202, 1), rec(48, 999, 0)]
FakeClient.calls.clear()
res, st1, _ = run(more, state=st0)
pages = FakeClient.calls.count("access/v2/accessRecord")
check(pages == 1, f"增量只翻到上次讀過的地方（翻了 {pages} 頁）")
check(res["records"] == 48 and res["present"] == 44, f"增量合併後人數正確（在場 {res['present']}）")

# 7. 跨日：狀態是昨天的就整天重讀
st_old = dict(st1, day="2027-01-14")
FakeClient.calls.clear()
res, st2, _ = run(many, state=st_old)
check(res["records"] == 45 and st2["day"] == "2027-01-15", "跨日不沿用昨天的紀錄")

# 8. 增量對不上（中間有紀錄被刪）→ 自動整天重讀，數字以重讀為準
pruned = [r for r in more if r["id"] != 10]
res, *_ = run(pruned, state=st1)
check(res["records"] == 47, "增量對不上會整天重讀")


# 9. poll_once：沒設工地代碼不執行、不登入
os.environ.update({"FACE_MOA_URL": "http://127.0.0.1:1", "FACE_MOA_EMAIL": "a@b.test", "FACE_MOA_PASS": "x"})
FakeClient.calls.clear()
msg = fm.poll_once()
check("FACE_MOA_SITE" in msg and not FakeClient.calls, "沒設 FACE_MOA_SITE 不執行、不登入")

# 10. 帳密錯誤：記下來，設定沒改前不再登入；改了才再試
os.environ["FACE_MOA_SITE"] = "TS99"
fm.Client = lambda url: FakeClient(many, auth_code="30004")
msg1 = fm.poll_once()
FakeClient.calls.clear()
msg2 = fm.poll_once()
check("密碼錯誤" in msg1 and "不再嘗試" in msg2 and not FakeClient.calls, "密碼錯誤後不再登入")
os.environ["FACE_MOA_PASS"] = "y"
fm.Client = lambda url: FakeClient(many)
WRITTEN.clear()
msg3 = fm.poll_once()
check(WRITTEN and WRITTEN[0][0] == "TS99" and "在場45" in msg3, f"帳密改了會再試並寫入（{msg3}）")
check("auth_fail" not in fm._load_state(), "成功後清掉登入失敗紀錄")

# 11. 試算不寫入、不動狀態
WRITTEN.clear()
before = fm.STATE_FILE.read_text(encoding="utf-8")
msg4 = fm.poll_once(dry_run=True)
check(not WRITTEN and "試算" in msg4 and fm.STATE_FILE.read_text(encoding="utf-8") == before, "--dry-run 不寫資料庫、不動狀態")

# 12. 唯讀白名單（用真的 Client，不連網：在送出前就擋下）
import importlib  # noqa: E402
real = importlib.reload(fm)
cli = object.__new__(real.Client)
cli.api = "http://127.0.0.1:1"
try:
    cli.call("device/cleanFace", {})
    check(False, "白名單外的接口要拒絕")
except RuntimeError:
    check(True, "白名單外的接口（例 device/cleanFace）一律拒絕")
check(real.READ_ONLY == {"account/login", "account/exit", "admin/permission", "access/v2/accessRecord"},
      "白名單只有登入、登出、權限、門禁紀錄")

bad = [n for ok, n in RESULTS if not ok]
for ok, n in RESULTS:
    print(("PASS " if ok else "FAIL ") + n)
print(f"\n{len(RESULTS) - len(bad)}／{len(RESULTS)} 通過")
sys.exit(1 if bad else 0)
