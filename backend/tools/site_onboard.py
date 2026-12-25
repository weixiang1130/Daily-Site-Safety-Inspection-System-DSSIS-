# -*- coding: utf-8 -*-
"""新工地（工務所）開辦工具：查串接狀態、複製看板設定、把各種來源加進設定檔。

接一個新工務所要動監視器、門禁、氣象、出工、列控表、看板六種東西，設定鍵各自一種 JSON 格式。
這支把它們收成固定的幾個指令；照 docs/新工地串接開辦.md 的順序做。

用法（在 backend/onprem 目錄下，用跑服務的那個 Python）：

  查狀態（只讀，不連設備，不印網址帳密）
    python ../tools/site_onboard.py status [主場站代碼]

  看板：把某工地目前看板的區塊複製成另一個工地的地端覆寫（預設只複製作業循環）
    python ../tools/site_onboard.py copy-board BD04 BD20 [--sections schedule,contacts]

  加進設定檔（每次寫入前自動備份；網址、帳密在終端機逐項輸入，密碼不顯示、不寫進指令列）
    python ../tools/site_onboard.py add-project   BD20 [--site BD21:B棟 ...]   # 新工務所（分棟才加 --site）
    python ../tools/site_onboard.py add-cctv      BD20 --name G1 --channels 3,5,9 [--label 3=大門 ...]
    python ../tools/site_onboard.py add-weather   BD20 --mac 測站MAC          # 同一個氣象平台帳號的測站
    python ../tools/site_onboard.py add-cwa       BD20 --station 站號          # 沒有自己測站：借氣象署測站
    python ../tools/site_onboard.py set-worklog   BD20                         # LINE 出工試算表網址
    python ../tools/site_onboard.py set-face-moa  BD20                         # 考勤雲門禁（目前只支援一組）
    python ../tools/site_onboard.py add-access    BD20 --keyword 門禁地點關鍵字
  共用參數：--dry-run 只說會改哪些鍵；--backup-dir 備份放哪（預設設定檔旁的 config_backups）

寫入後：PROJECTS、CCTV_SNAP_SOURCES 要重開服務才生效；其他由收集排程下一輪自己讀。
本工具不會連到任何設備；接好後過一輪排程再跑 status 看有沒有資料進來。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MARK = {"ok": "正常", "warn": "要看", "unset": "未設定", "missing": "缺", "error": "錯誤"}


# ---------------------------------------------------------------------------
# 設定檔編輯：只動指定的那幾行，其他行（註解、順序、BOM、換行）原樣保留
# ---------------------------------------------------------------------------
def copy_acl(src: Path, dst: Path) -> bool:
    """把 src 的存取權限套到 dst，回傳有沒有套成功。

    Windows 的新檔吃所在資料夾的權限，不會帶上原檔單獨收緊的那一份（正式主機的設定檔只給
    管理員與服務帳號讀），備份因此可能比原檔好讀。cutover.ps1 的 Backup-EnvFile 是同一件事。"""
    if os.name != "nt":
        return True
    try:
        import win32security as ws
        sd = ws.GetNamedSecurityInfo(str(src), ws.SE_FILE_OBJECT, ws.DACL_SECURITY_INFORMATION)
        what = ws.DACL_SECURITY_INFORMATION
        if sd.GetSecurityDescriptorControl()[0] & ws.SE_DACL_PROTECTED:   # 原檔不繼承資料夾，備份也不繼承
            what |= ws.PROTECTED_DACL_SECURITY_INFORMATION
        ws.SetNamedSecurityInfo(str(dst), ws.SE_FILE_OBJECT, what, None, None, sd.GetSecurityDescriptorDacl(), None)
        return True
    except Exception:                               # noqa: BLE001（沒裝 pywin32、沒有權限都一樣：提示就好）
        return False


class EnvFile:
    def __init__(self, path: Path):
        self.path = path
        raw = path.read_bytes() if path.exists() else b""
        self.bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig")
        self.nl = "\r\n" if "\r\n" in text else "\n"
        self.lines = text.splitlines()
        self.original = text
        self.changed: list = []

    def get(self, key: str) -> str:
        val = ""
        for ln in self.lines:                       # 與 envfile.parse_env 同規則：重複鍵取最後一個
            s = ln.strip()
            if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == key:
                val = s.split("=", 1)[1].strip()
        return val

    def set(self, key: str, value: str) -> None:
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} 的值不能換行")
        idx = [i for i, ln in enumerate(self.lines)
               if ln.strip() and not ln.strip().startswith("#") and "=" in ln
               and ln.split("=", 1)[0].strip() == key]
        if idx:
            for i in idx[:-1]:                      # 重複的舊行改成註解，免得之後看錯行
                self.lines[i] = "# （重複，已停用）" + self.lines[i]
            self.lines[idx[-1]] = f"{key}={value}"
        else:
            if self.lines and self.lines[-1].strip():
                self.lines.append("")
            self.lines.append(f"{key}={value}")
        self.changed.append(key)

    def text(self) -> str:
        return self.nl.join(self.lines) + self.nl

    def save(self, backup_dir: Path) -> Path:
        backup_dir.mkdir(parents=True, exist_ok=True)
        bak = backup_dir / f"{self.path.name}.{datetime.now():%Y%m%d_%H%M%S}.bak"
        if self.path.exists():
            # 先建空檔、套好權限再寫內容：備份含帳密，不能有一刻是資料夾那種較寬的權限
            bak.touch()
            if not copy_acl(self.path, bak):
                print(f"注意：備份 {bak} 套不上設定檔原本的存取權限，裡面有帳密，請手動限制或刪除", file=sys.stderr)
            shutil.copyfile(self.path, bak)
            shutil.copystat(self.path, bak)
        # 直接覆寫原檔、不用「寫暫存檔再換名」：換名會讓設定檔改吃資料夾的權限，
        # 資訊處替設定檔單獨收緊的存取權限（ACL）會被洗掉。中途失敗有上面的備份可還原
        with open(self.path, "r+b" if self.path.exists() else "wb") as f:
            f.write((b"\xef\xbb\xbf" if self.bom else b"") + self.text().encode("utf-8"))
            f.truncate()
        return bak


def validate(text: str) -> list:
    """把一份設定內容套進環境變數，用系統自己的解析檢查一遍。回傳問題清單（不含設定值）。"""
    from app.envfile import parse_env
    new = parse_env(text)
    saved = {k: os.environ.get(k) for k in set(new) | set(os.environ)}
    os.environ.update(new)
    problems = []
    try:
        from app import cctv, config_guard, projects
        problems += projects.config_errors()
        try:
            cctv.snap_sources()
        except Exception as e:                      # noqa: BLE001
            problems.append(f"CCTV_SNAP_SOURCES 解析失敗：{type(e).__name__} {str(e)[:120]}")
        for key in ("WEATHER_SITE_MAP", "ACCESS_SITE_MAP", "CWA_STATIONS"):
            if new.get(key):
                try:
                    if not isinstance(json.loads(new[key]), dict):
                        raise ValueError
                except ValueError:
                    problems.append(f"{key} 不是 JSON 物件")
        warn: list = []
        config_guard._site_office_checks(warn)      # 工務所、監視器工地、氣象署測站的一致性
        problems += [w for w in warn if not w.startswith("CWA_API_KEY 與 CWA_STATIONS")]
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return problems


def _json(ef: EnvFile, key: str, default):
    raw = ef.get(key)
    if not raw:
        return default
    try:
        v = json.loads(raw)
    except ValueError:
        sys.exit(f"設定檔的 {key} 不是合法 JSON，請先手動修好（本工具不覆蓋看不懂的設定）")
    if type(v) is not type(default):
        sys.exit(f"設定檔的 {key} 格式不是預期的{'清單' if isinstance(default, list) else '物件'}")
    return v


def _dump(v) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _ask(label: str, secret: bool = False) -> str:
    v = (getpass.getpass(f"{label}（輸入時不顯示）：") if secret else input(f"{label}：")).strip()
    if not v:
        sys.exit(f"沒有輸入{label}，未寫入任何東西")
    return v


def _code(c: str) -> str:
    c = c.strip()
    if not CODE_RE.match(c):
        sys.exit(f"工地代碼 {c!r} 格式不對（英數、底線、減號，32 字內）")
    return c


# ---------------------------------------------------------------------------
# 各指令
# ---------------------------------------------------------------------------
def cmd_status(a) -> None:
    from app.db import SessionLocal
    from app.site_onboarding import status
    with SessionLocal() as db:
        data = status(db, only=a.code)
    if not data["projects"]:
        print("沒有工務所（PRIMARY_SITE_CODE／PROJECTS 都沒設）" if not a.code else f"沒有主場站是 {a.code} 的工務所")
        return
    for p in data["projects"]:
        print(f"\n== {p['primary']} {p['name']}（{'、'.join(p['sites'])}）　{p['ready']}/{p['total']} 項正常")
        for it in p["items"]:
            extra = "　".join(x for x in (it.get("last") and f"最後 {it['last']}", it.get("count")) if x)
            print(f"  [{MARK[it['state']]}] {it['label']}：{it['detail']}" + (f"　{extra}" if extra else ""))
            for c in (it.get("configured") or [])[:12]:
                print(f"        - {c}")


def cmd_copy_board(a) -> None:
    from app.db import SessionLocal, Site
    from app.site_onboarding import copy_board
    sections = [s.strip() for s in a.sections.split(",") if s.strip()]
    with SessionLocal() as db:
        dst = db.query(Site).filter(Site.code == a.dst).first()
        before = dst.board_local if dst else None
        if a.dry_run:
            print(f"[試算] 會把 {a.src} 看板的 {'、'.join(sections)} 存成 {a.dst} 的地端覆寫")
            return
        try:
            res = copy_board(db, a.src, a.dst, sections, force=a.force)
        except ValueError as e:
            sys.exit(f"沒有複製：{e}")
    backup_dir(a).mkdir(parents=True, exist_ok=True)
    restore = backup_dir(a) / f"看板覆寫_{a.dst}_還原_{datetime.now():%Y%m%d_%H%M%S}.sql"
    val = "NULL" if before is None else "N'" + before.replace("'", "''") + "'"
    restore.write_text(f"-- 還原 {a.dst} 複製看板前的地端覆寫（{datetime.now():%Y-%m-%d %H:%M}）\n"
                       f"UPDATE sites SET board_local={val} WHERE code=N'{a.dst}';\n", encoding="utf-8")
    print(f"已把 {a.src} 的 {'、'.join(res['sections'])} 存成 {a.dst} 的看板地端覆寫（不必重開服務）")
    print(f"還原 SQL：{restore}")


def _write(a, ef: EnvFile, note: str) -> None:
    # 只擋「這次改出來的」問題：原本就有的警告（例如別的工務所沒設好）不該讓人什麼都加不進去
    before = set(validate(ef.original))
    problems = [x for x in validate(ef.text()) if x not in before]
    if problems:
        print("改完的設定有問題，未寫入：")
        for p in problems:
            print("  - " + p)
        sys.exit(1)
    if a.dry_run:
        print(f"[試算] 會改：{'、'.join(dict.fromkeys(ef.changed))}（{note}）；檢查通過，未寫入")
        return
    bak = ef.save(backup_dir(a))
    from app.site_onboarding import APP_KEYS
    need_restart = sorted(set(ef.changed) & APP_KEYS)
    print(f"已寫入 {'、'.join(dict.fromkeys(ef.changed))}（{note}）")
    print(f"備份：{bak}")
    print("要重開服務才生效：" + "、".join(need_restart) if need_restart
          else "收集排程下一輪就會讀到，不必重開服務（工地串接狀態頁要重開服務後才會列出這項設定；"
               "以本工具的 status 為準）")


def cmd_add_project(a, ef: EnvFile) -> None:
    primary = _code(a.code)
    taken = {ef.get("PRIMARY_SITE_CODE"), ef.get("CCTV_SNAP_SITE")}
    taken |= {x.partition(":")[0].strip() for x in ef.get("BUILDING_LABELS").split(",")}
    for p_, ss in _json(ef, "PROJECTS", {}).items():
        taken |= {p_} | set(ss if isinstance(ss, (dict, list)) else [])
    if primary in taken:
        sys.exit(f"{primary} 已經在某個工務所裡了")
    sites = {}
    for s in a.site or []:
        c, _, label = s.partition(":")
        sites[_code(c)] = label.strip()[:32]
    obj = _json(ef, "PROJECTS", {})
    obj[primary] = sites
    ef.set("PROJECTS", _dump(obj))
    _write(a, ef, f"新增工務所 {primary}" + (f"，含 {'、'.join(sites)}" if sites else "（不分棟）"))


def cmd_add_cctv(a, ef: EnvFile) -> None:
    site = _code(a.code)
    name = a.name.strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", name):
        sys.exit("--name 是主機代號（英數，例 G1），會組成畫面代號 G1-3")
    try:
        channels = [int(c) for c in a.channels.split(",") if c.strip()]
    except ValueError:
        sys.exit("--channels 要是逗號分隔的頻道號碼，例 3,5,9")
    labels = {}
    for lb in a.label or []:
        ch, _, text = lb.partition("=")
        if not ch.strip().isdigit() or int(ch) not in channels or not text.strip():
            sys.exit(f"--label {lb!r} 格式要是 頻道=位置說明，且頻道要在 --channels 裡")
        labels[str(int(ch))] = text.strip()[:64]
    srcs = _json(ef, "CCTV_SNAP_SOURCES", [])
    if a.dry_run:
        url, user, pw = "http://dry-run", "dry", "dry"
    else:
        print("監視器主機（NVR）連線資料——只存進設定檔，不會顯示或記錄：")
        url = _ask("網址（例 http://位址:埠）")
        user = _ask("帳號（要有這些頻道的即時預覽權限）")
        pw = _ask("密碼", secret=True)
    srcs.append({"name": name, "site": site, "url": url, "user": user, "password": pw,
                 "channels": channels, **({"labels": labels} if labels else {})})
    ef.set("CCTV_SNAP_SOURCES", _dump(srcs))
    _write(a, ef, f"{site} 加 {len(channels)} 個畫面 {'、'.join(f'{name}-{c}' for c in channels)}")


def _map_add(a, ef: EnvFile, key: str, k: str, note: str) -> None:
    site = _code(a.code)
    m = _json(ef, key, {})
    if k in m and m[k] != site:
        sys.exit(f"{key} 裡這一項已對應到 {m[k]}，要改請手動處理")
    m[k] = site
    ef.set(key, _dump(m))
    _write(a, ef, note)


def cmd_add_weather(a, ef: EnvFile) -> None:
    if not ef.get("WEATHER_API_URL"):
        sys.exit("設定檔沒有 WEATHER_API_URL（第一個氣象平台帳號）；測站在另一個帳號時請照範本設 WEATHER_SOURCES")
    _map_add(a, ef, "WEATHER_SITE_MAP", a.mac.strip(), f"測站對應到 {a.code}")


def cmd_add_cwa(a, ef: EnvFile) -> None:
    if not ef.get("CWA_API_KEY"):
        if a.dry_run:
            ef.set("CWA_API_KEY", "dry-run")
        else:
            print("還沒有氣象署授權碼（opendata.cwa.gov.tw 會員申請）：")
            ef.set("CWA_API_KEY", _ask("授權碼", secret=True))
    st = a.station.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{4,8}", st):
        sys.exit("--station 是氣象署站號，例 C0A9X0（查 https://hdps.cwa.gov.tw/static/state.html）")
    _map_add(a, ef, "CWA_STATIONS", st, f"{a.code} 借用氣象署測站 {st} 當參考")


def cmd_add_access(a, ef: EnvFile) -> None:
    if not ef.get("ACCESS_DB_HOST"):
        sys.exit("設定檔沒有 ACCESS_DB_HOST：門禁資料庫還沒接，先照部署手冊設好第一組")
    _map_add(a, ef, "ACCESS_SITE_MAP", a.keyword.strip(), f"門禁地點關鍵字對應到 {a.code}")


def cmd_set_worklog(a, ef: EnvFile) -> None:
    site = _code(a.code)
    primaries = {ef.get("PRIMARY_SITE_CODE")} | set(_json(ef, "PROJECTS", {}))
    if site not in primaries:
        sys.exit(f"{site} 不是主場站：每個工務所只有一份 LINE 出工，掛在主場站（先 add-project）")
    key = "WORKLOG_SHEET_URL" if site == ef.get("PRIMARY_SITE_CODE") else f"WORKLOG_URL_{site}"
    url = "https://dry-run" if a.dry_run else _ask(f"{site} 的 LINE 出工試算表 CSV 網址（含通行碼，不顯示）", secret=True)
    if not url.startswith("http"):
        sys.exit("網址要以 http 開頭，未寫入")
    ef.set(key, url)
    _write(a, ef, f"{site} 的 LINE 出工來源")


def cmd_set_face_moa(a, ef: EnvFile) -> None:
    site = _code(a.code)
    old = ef.get("FACE_MOA_SITE")
    if old and old != site and not a.force:
        sys.exit(f"考勤雲門禁目前接的是 {old}（只支援一組）；確定要換成 {site} 再加 --force")
    if not a.dry_run:
        print("考勤雲門禁的企業帳號——只存進設定檔，不會顯示或記錄：")
        ef.set("FACE_MOA_URL", _ask("網址（例 http://位址:埠）"))
        ef.set("FACE_MOA_EMAIL", _ask("企業帳號信箱"))
        ef.set("FACE_MOA_PASS", _ask("密碼", secret=True))
    ef.set("FACE_MOA_SITE", site)
    _write(a, ef, f"考勤雲門禁寫入 {site}（先跑 python -m collectors.face_moa --dry-run 確認人數）")


def backup_dir(a) -> Path:
    if a.backup_dir:
        return Path(a.backup_dir)
    from app.envfile import ENV_FILE
    return ENV_FILE.parent / "config_backups"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def p(name, fn, code_help="主場站或工地代碼"):
        sp = sub.add_parser(name)
        sp.set_defaults(fn=fn)
        if code_help:
            sp.add_argument("code", help=code_help)
        sp.add_argument("--dry-run", action="store_true")
        sp.add_argument("--backup-dir")
        return sp

    s = sub.add_parser("status")
    s.add_argument("code", nargs="?")
    s.set_defaults(fn=cmd_status)
    c = p("copy-board", cmd_copy_board, None)
    c.add_argument("src")
    c.add_argument("dst")
    c.add_argument("--sections", default="schedule")
    c.add_argument("--force", action="store_true", help="目標已經有內容也蓋掉")
    p("add-project", cmd_add_project).add_argument("--site", action="append", help="工地代碼:棟別，可重複")
    cc = p("add-cctv", cmd_add_cctv)
    cc.add_argument("--name", required=True)
    cc.add_argument("--channels", required=True)
    cc.add_argument("--label", action="append")
    p("add-weather", cmd_add_weather).add_argument("--mac", required=True)
    p("add-cwa", cmd_add_cwa).add_argument("--station", required=True)
    p("add-access", cmd_add_access).add_argument("--keyword", required=True)
    p("set-worklog", cmd_set_worklog)
    p("set-face-moa", cmd_set_face_moa).add_argument("--force", action="store_true")
    a = ap.parse_args()

    from app.envfile import ENV_FILE, load_env
    load_env()
    if a.fn in (cmd_status, cmd_copy_board):
        a.fn(a)
        return
    if os.environ.get("SAFETYOPS_NO_ENV_FILE") == "1" and not os.environ.get("SITE_ONBOARD_ENV_FILE"):
        sys.exit("目前設定為不讀設定檔（SAFETYOPS_NO_ENV_FILE=1），不寫入")
    path = Path(os.environ.get("SITE_ONBOARD_ENV_FILE") or ENV_FILE)   # 測試用：指定別的檔
    if not path.exists():
        sys.exit(f"找不到設定檔 {path.name}")
    a.fn(a, EnvFile(path))


if __name__ == "__main__":
    main()
