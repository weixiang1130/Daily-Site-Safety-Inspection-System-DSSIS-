# -*- coding: utf-8 -*-
"""新工地開辦工具（backend/tools/site_onboard.py）與串接狀態（app/site_onboarding.py）的測試。

設定檔寫入：在暫存資料夾放一份假設定檔（含 BOM、CRLF、註解），用 SITE_ONBOARD_ENV_FILE 指過去，
不碰正式設定檔。串接狀態與複製看板連測試資料庫 SafetyOps_Test（只動 E2E-OB* 工地，跑完清掉）。

用法（在 backend/onprem 目錄下）：python ../tools/test_site_onboard.py
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ONPREM = HERE.parent / "onprem"
sys.path.insert(0, str(ONPREM))
os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"
os.environ["MSSQL_DATABASE"] = "SafetyOps_Test"
for k in [k for k in os.environ if k.startswith(("CCTV_", "PROJECTS", "PRIMARY_SITE", "BUILDING_LABELS", "CWA_",
                                                 "WEATHER_", "FACE_", "ACCESS_", "WORKLOG_"))]:
    del os.environ[k]

RESULTS: list = []
TMP = Path(tempfile.mkdtemp(prefix="site_onboard_test_"))
SECRET = "PW-SECRET-987"


def check(ok, name):
    RESULTS.append((bool(ok), name))


def run(*args, env_file=None):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "SITE_ONBOARD_ENV_FILE": str(env_file or ENVF)}
    p = subprocess.run([sys.executable, "-X", "utf8", str(HERE / "site_onboard.py"), *args,
                        "--backup-dir", str(TMP / "bak")],
                       cwd=str(ONPREM), env=env, capture_output=True, text=True, encoding="utf-8",
                       stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout + p.stderr


ENVF = TMP / ".env.onprem"
ORIG = ("# 測試設定\r\nPRIMARY_SITE_CODE=E2E-OB1\r\nBUILDING_LABELS=E2E-OB1:A棟\r\n"
        f"CAM_PASS={SECRET}\r\n"
        "CCTV_SNAP_SOURCES=[{\"name\":\"T1\",\"site\":\"E2E-OB1\",\"url\":\"http://x\",\"channels\":[1]}]\r\n"
        "WEATHER_API_URL=http://w\r\n# 結尾註解\r\n")
ENVF.write_bytes(b"\xef\xbb\xbf" + ORIG.encode("utf-8"))


def text():
    return ENVF.read_bytes()


def dacl(p) -> str:
    """檔案的存取權限（SDDL 字串）；D:P 開頭＝不繼承資料夾。"""
    import win32security as ws
    sd = ws.GetNamedSecurityInfo(str(p), ws.SE_FILE_OBJECT, ws.DACL_SECURITY_INFORMATION)
    return ws.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, ws.SDDL_REVISION_1, ws.DACL_SECURITY_INFORMATION)


if os.name == "nt":        # 比照正式主機：設定檔不繼承資料夾的權限，只給管理員與自己（setup_onprem_host.ps1）
    subprocess.run(["icacls", str(ENVF), "/inheritance:r", "/grant:r", "*S-1-5-32-544:F",
                    f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}:F"], capture_output=True, check=True)


# ---- 新增工務所 ----
code, out = run("add-project", "E2E-OB2", "--dry-run")
check(code == 0 and "[試算]" in out and text() == b"\xef\xbb\xbf" + ORIG.encode("utf-8"), "試算不寫入")
code, out = run("add-project", "E2E-OB2")
raw = text()
check(code == 0 and raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw and "# 結尾註解" in raw.decode("utf-8-sig"),
      f"寫入後保留 BOM、CRLF、註解（{out.strip()[:80]}）")
check('PROJECTS={"E2E-OB2":{}}' in raw.decode("utf-8-sig"), "PROJECTS 新增不分棟的工務所")
check("重開服務" in out and "PROJECTS" in out, "提示要重開服務")
baks = list((TMP / "bak").glob("*.bak"))
check(len(baks) == 1 and baks[0].read_bytes() == b"\xef\xbb\xbf" + ORIG.encode("utf-8"), "寫入前備份原檔")
if os.name == "nt":
    check(dacl(ENVF).startswith("D:P") and dacl(baks[0]) == dacl(ENVF), "備份沿用設定檔收緊過的存取權限")
    check(dacl(ENVF).startswith("D:P") and "套不上" not in out, "寫入後設定檔的權限不變、沒有誤報")
code, out = run("add-project", "E2E-OB1")
check(code != 0 and "已經在某個工務所" in out, "已在工務所裡的代碼不能再加")
code, out = run("add-project", "E2E-OB3", "--site", "E2E-OB4:B棟")
check(code == 0 and '"E2E-OB3":{"E2E-OB4":"B棟"}' in text().decode("utf-8-sig"), "分棟工務所")

# ---- 監視器：畫面代號重複要擋；成功的不印帳密 ----
code, out = run("add-cctv", "E2E-OB2", "--name", "T1", "--channels", "1", "--dry-run")
check(code != 0 and "重複" in out, "畫面代號重複就不寫入")
code, out = run("add-cctv", "E2E-OB2", "--name", "T2", "--channels", "3,5", "--label", "3=大門", "--dry-run")
check(code == 0 and "T2-3" in out and "[試算]" in out, "監視器試算")
code, out = run("add-cctv", "E2E-OB2", "--name", "T2", "--channels", "3", "--label", "9=錯", "--dry-run")
check(code != 0, "標籤的頻道不在清單裡要擋")
code, out = run("add-cctv", "E2E-OB2", "--name", "T2", "--channels", "3")   # 沒有終端機可輸入：要中止
check(code != 0, "沒輸入連線資料就中止")
check("T2" not in text().decode("utf-8-sig"), "中止時設定檔沒被改")

# ---- 氣象：同一個平台帳號加測站、借氣象署測站 ----
code, out = run("add-weather", "E2E-OB2", "--mac", "AA:BB")
check(code == 0 and 'WEATHER_SITE_MAP={"AA:BB":"E2E-OB2"}' in text().decode("utf-8-sig"), "加微型氣象站對應")
code, out = run("add-weather", "E2E-OB3", "--mac", "AA:BB")
check(code != 0 and "已對應到 E2E-OB2" in out, "同一台測站不能對應兩個工地")
code, out = run("add-cwa", "E2E-OB2", "--station", "C0XX10", "--dry-run")
check(code == 0 and "CWA_API_KEY" in out, "借氣象署測站（試算）：沒有授權碼會一併要求")

# ---- 設定看不懂就不動 ----
bad = TMP / "bad.env"
bad.write_text("PRIMARY_SITE_CODE=E2E-OB1\nPROJECTS={壞掉\n", encoding="utf-8")
code, out = run("add-project", "E2E-OB9", env_file=bad)
check(code != 0 and "不是合法 JSON" in out and "壞掉" in bad.read_text(encoding="utf-8"), "看不懂的設定不覆蓋")

# ---- 全部輸出都沒有密碼 ----
allout = "".join(run("add-weather", "E2E-OB3", "--mac", "CC", "--dry-run")[1] for _ in range(1))
check(SECRET not in allout and SECRET not in out, "輸出不含設定裡的密碼")

# ---- 串接狀態與複製看板（測試資料庫） ----
os.environ.update({"PRIMARY_SITE_CODE": "E2E-OB1", "PROJECTS": '{"E2E-OB2":{}}',
                   "CCTV_SNAP_SOURCES": json.dumps([{"name": "T9", "site": "E2E-OB2", "url": "http://h",
                                                     "user": "u", "password": SECRET, "channels": [2],
                                                     "labels": {"2": "吊掛區"}}]),
                   "CWA_API_KEY": "k", "CWA_STATIONS": '{"C0XX10":"E2E-OB2"}'})
from app.db import CctvSnapshot, SessionLocal, Site, init_db  # noqa: E402
from app import site_onboarding as so  # noqa: E402
from datetime import datetime  # noqa: E402
init_db()
try:
    with SessionLocal() as db:
        for c in ("E2E-OB1", "E2E-OB2"):
            if not db.query(Site).filter(Site.code == c).first():
                db.add(Site(code=c, name=f"開辦測試{c}", active=True, sort_order=998))
        db.commit()
        src = db.query(Site).filter(Site.code == "E2E-OB1").one()
        src.board_config = json.dumps({"schedule": [{"start": "08:00", "end": "08:30", "label": "安全早會"}]},
                                      ensure_ascii=False)
        db.query(Site).filter(Site.code == "E2E-OB2").one().board_local = None
        db.query(CctvSnapshot).filter(CctvSnapshot.site_code == "E2E-OB2").delete()
        db.add(CctvSnapshot(site_code="E2E-OB2", camera="T9-2", slot=0, taken_at=datetime.now(), file_path="x.jpg"))
        db.commit()
        st = so.status(db, only="E2E-OB2")
    p = st["projects"][0] if st["projects"] else {}
    items = {it["key"]: it for it in p.get("items", [])}
    check(p.get("primary") == "E2E-OB2" and len(st["projects"]) == 1, "只看指定的工務所")
    check(items.get("cctv", {}).get("state") == "ok" and items["cctv"]["configured"] == ["T9-2 吊掛區"],
          "監視器：列出畫面代號與位置、今天有截圖＝正常")
    check(items.get("env", {}).get("state") == "warn" and "氣象署" in items["env"]["configured"][0],
          "氣象：借氣象署測站、還沒資料＝要看")
    check(items.get("worklog", {}).get("state") == "unset" and items.get("board", {}).get("state") == "unset",
          "出工、看板未設定")
    blob = json.dumps(st, ensure_ascii=False, default=str)
    check(SECRET not in blob and "http://h" not in blob, "狀態結果不含網址與密碼")

    with SessionLocal() as db:
        res = so.copy_board(db, "E2E-OB1", "E2E-OB2", ["schedule"])
        st = so.status(db, only="E2E-OB2")
    board = {it["key"]: it for it in st["projects"][0]["items"]}["board"]
    check(res["previous"] is None and board["state"] == "ok" and board["local"], "複製看板作業循環：存成地端覆寫")
    try:
        with SessionLocal() as db:
            so.copy_board(db, "E2E-OB2", "E2E-OB2", ["schedule"])
        check(False, "同一個工地不能複製給自己")
    except ValueError:
        check(True, "同一個工地不能複製給自己")
    code, out = run("copy-board", "E2E-OB1", "E2E-OB2")
    check(code != 0 and "已經有內容" in out, "目標已有作業循環：沒加 --force 不蓋掉")
    try:
        with SessionLocal() as db:
            so.copy_board(db, "E2E-OB2", "E2E-OB1", ["contacts"], force=True)
        check(False, "來源是空的不複製")
    except ValueError as e:
        check("是空的" in str(e), "來源是空的不複製")
    code, out = run("copy-board", "E2E-OB1", "E2E-OB2", "--force")
    sqls = list((TMP / "bak").glob("看板覆寫_E2E-OB2_還原_*.sql"))
    check(code == 0 and sqls and "board_local=N'" in sqls[0].read_text(encoding="utf-8"),
          "指令複製看板：留下還原 SQL（還原成複製前的覆寫）")
finally:
    with SessionLocal() as db:
        db.query(CctvSnapshot).filter(CctvSnapshot.site_code == "E2E-OB2").delete()
        for c in ("E2E-OB1", "E2E-OB2"):
            s = db.query(Site).filter(Site.code == c).first()
            if s:
                s.board_local, s.active = None, False
        db.commit()

bad_ = [n for ok, n in RESULTS if not ok]
for ok, n in RESULTS:
    print(("PASS " if ok else "FAIL ") + n)
print(f"summary: {len(RESULTS) - len(bad_)} pass, {len(bad_)} fail")
sys.exit(1 if bad_ else 0)
