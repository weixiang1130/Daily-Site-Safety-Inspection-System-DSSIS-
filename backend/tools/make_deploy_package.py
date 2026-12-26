# -*- coding: utf-8 -*-
"""打交付資訊處的部署包：完整包（第一次）或差異包（之後每次），並產生 MIS02 草稿。

照資訊處的過版流程（docs/資訊處部署手冊.md、交接須知 §4）：
- **從 git 的某個 commit 打包**（git archive），不從工作資料夾複製——沒 commit 的東西不會混進去
- **只放內網要用的檔案**（雲端、工地檢視器、簡報都不放）
- **永遠不放設定檔**（.env.onprem 由資訊處手動維護）；打包後再檢查一次，混進去就失敗
- 差異包只放「基準 commit 之後新增或修改」的檔案，照原路徑；刪除的檔寫進 MIS02 請資訊處刪
- 每個包都帶 VERSION.txt（commit、日期），/health 會回報，資訊處與我方都看得到線上是哪一版
- .cmd 一律 CRLF、.ps1 保留 BOM（git archive 依 .gitattributes 輸出，打包後逐檔檢查）

輸出到工作資料夾的 交付_資訊處/（repo 外面，repo 只放可公開的東西；--out 可改）：
    SafetyOps_完整包_<日期>_<commit>.zip
    SafetyOps_差異包_<基準>_<commit>.zip
    MIS02_<種類>_<日期>_<commit>.md ← 草稿（與同種類的包成對）：二、五、七 要人工補，其餘自動帶。
        重打包時沿用上一份（還沒送出、同種類；差異包要同基準）補寫過的二、四、五、七與六的本次功能，
        一、三與通用驗證重新產生；上一版之後的提交、設定鍵與 db.py 的變動會標「待補」「待確認」，
        送出前要清光（搜尋 待補、待確認、請補、請改寫 都沒有才算好）

用法：
    python backend/tools/make_deploy_package.py --full                     # 第一次：完整包（HEAD）
    python backend/tools/make_deploy_package.py --base <已部署 commit>      # 之後：差異包
    python backend/tools/make_deploy_package.py --full --ref <commit>      # 指定版本
    加 --why "功能盤點修正"：取代舊包的原因寫進帳本
同一批還沒送出的包只留一個：重打時同種類的舊包與它的 MIS02 改名「已取代_…」移進
交付_資訊處/已交付歸檔/，在那裡的 README.md 帳本一版記一列，並依交付資料夾現況重寫「目前待送」一行
（不用再手改；同一版重打只覆蓋、不記列）。部署確認後在帳本記上線日期，下次的 --base 從帳本查。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import re
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT.parent / "交付_資訊處"

# 內網要用的檔案（目錄以 / 結尾）。新增內網功能用到新檔案時要加在這裡
INCLUDE = [
    "backend/onprem/",
    "backend/scripts/",
    "backend/tools/backup_db.py",
    "backend/tools/move_manifest.py",
    "backend/tools/verify_install.py",
    "backend/tools/push_worklog_onprem.py",
    "backend/tools/migrate_cloud.py",
    "backend/tools/reclassify_worklog.py",
    "backend/tools/board_local.py",
    "backend/tools/site_onboard.py",
    "backend/tools/cctv_review.py",
    "backend/tools/cctv_review_prompt.md",
    "backend/tools/make_deploy_package.py",
    "backend/cloud-runner/_bootstrap.py",
    "backend/cloud-runner/push_worklog.py",
    "backend/data/forms.json",
    # 表單 PDF 嵌入的中文字型在 backend/onprem/assets/fonts/（上面 backend/onprem/ 已涵蓋；
    # 少了會退回 MSung-Light，字不嵌入、罕用字缺字）。部署包不放 backend/cloud/ 的任何東西
    "frontend/",
    ".env.onprem.example",
    "docs/資訊處部署手冊.md",
    "docs/地端正式部署評估.md",
    "docs/監視器危害辨識.md",
    "docs/新工地串接開辦.md",
    "docs/搬回內網進度.md",
    # 上面幾份文件內嵌的圖（示範資料的畫面、架構圖），少了會變破圖
    "docs/畫面/",
    "docs/架構圖/",
]
# 就算在 INCLUDE 範圍內也不放
EXCLUDE = re.compile(r"(^|/)(\.env\.onprem$|連線設定\.env$|.*\.local\.[^/]+$|Dockerfile$|site_runner\.py$)")
FORBIDDEN = re.compile(r"(^|/)(\.env\.onprem|連線設定\.env)$|\.local\.|\.bak$|(^|/)uploads/")


def git(*args: str) -> str:
    # core.quotepath=false：中文檔名（docs/資訊處部署手冊.md）不要被轉成 "è…" 八進位跳脫
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=ROOT, check=True, capture_output=True,
                          text=True, encoding="utf-8").stdout


def wanted(path: str, include=None) -> bool:
    if EXCLUDE.search(path):
        return False
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in (include or INCLUDE))


def include_at(ref: str):
    """某版本的交付範圍（那一版本工具裡的 INCLUDE）。工具還不存在的舊版回 None。"""
    import ast
    try:
        src = git("show", f"{ref}:backend/tools/make_deploy_package.py")
    except subprocess.CalledProcessError:
        return None
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "INCLUDE" for t in node.targets):
            return ast.literal_eval(node.value)
    return None


def files_at(ref: str, include=None) -> list[str]:
    """某版本裡要交付的檔。交付範圍用「那一版」工具的 INCLUDE（打舊版本的包時才不會套到新範圍）。"""
    inc = include or include_at(ref) or INCLUDE
    return [p for p in git("ls-tree", "-r", "--name-only", ref).splitlines() if wanted(p, inc)]


def changes(base: str, ref: str) -> tuple[list[str], list[str]]:
    """差異包要放的檔（新增／修改）與要請資訊處刪的檔。

    除了內容有變的，還要比對兩版的交付範圍：基準之後才加進 INCLUDE 的檔，就算內容沒變，
    資訊處手上也沒有，要放進包；從 INCLUDE 拿掉的檔，資訊處手上還有，要列為刪除。
    （只看 git diff 的話這兩種都會漏——等於少做了一次「疊包驗證」。）"""
    new_inc = include_at(ref) or INCLUDE
    out = git("diff", "--name-status", "--no-renames", f"{base}..{ref}")
    am, deleted = set(), set()
    for line in out.splitlines():
        st, path = line.split("\t", 1)
        if not wanted(path, new_inc):
            continue
        (deleted if st.startswith("D") else am).add(path)
    old_inc = include_at(base)
    now = set(files_at(ref, new_inc))
    if old_inc is None:
        am |= now                    # 基準早於這支工具：當成第一次，全部放
    else:
        before = {p for p in git("ls-tree", "-r", "--name-only", base).splitlines() if wanted(p, old_inc)}
        am |= now - before           # 新進交付範圍的檔
        deleted |= before - now      # 退出交付範圍、或已刪除的檔
    return sorted(am), sorted(deleted - am)


def env_keys(ref: str) -> dict:
    """某版範本裡的設定鍵（含註解掉的 # KEY=），用來比對設定檔異動。"""
    try:
        text = git("show", f"{ref}:.env.onprem.example")
    except subprocess.CalledProcessError:
        return {}
    keys = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(#\s*)?([A-Z][A-Z0-9_]+)\s*=(.*)$", line)
        if m:
            keys.setdefault(m.group(2), ("範本為註解範例" if m.group(1) else "範本值") + "：" + m.group(3).strip())
    return keys


def norm_hash(data: bytes) -> str:
    """統一換行後的 SHA-256：git 裡是 LF、包裡與主機上可能是 CRLF（core.autocrlf、.cmd 轉 CRLF），
    直接比雜湊會全部不一致。verify_install.py 用同一套算法。"""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def file_list(ref: str) -> str:
    """這一版**完整**交付範圍的檔案清單與雜湊（FILES.sha256）。完整包、差異包都帶完整清單：
    資訊處疊完差異包後跑 verify_install.py，就能確認整個程式資料夾＝這一版（疊包驗證）。"""
    paths = files_at(ref)
    raw = subprocess.run(["git", "archive", "--format=zip", ref, "--", *paths], cwd=ROOT,
                         check=True, capture_output=True).stdout
    src = zipfile.ZipFile(io.BytesIO(raw))
    head = git("rev-parse", "--short", ref).strip()
    lines = [f"# 職安填報系統 {head} 完整交付範圍（統一換行後 SHA-256）。verify_install.py 比對用，不要手改"]
    for info in sorted(src.infolist(), key=lambda i: i.filename):
        if not info.is_dir():
            lines.append(f"{norm_hash(src.read(info))}  {info.filename}")
    return "\n".join(lines) + "\n"


def build_zip(ref: str, paths: list[str], dest: Path, version: str) -> None:
    raw = subprocess.run(["git", "archive", "--format=zip", ref, "--", *paths], cwd=ROOT,
                         check=True, capture_output=True).stdout
    src = zipfile.ZipFile(io.BytesIO(raw))
    problems = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            if info.is_dir():
                continue
            if FORBIDDEN.search(info.filename):
                problems.append(f"不該進包的檔案：{info.filename}")
            data = src.read(info)
            if info.filename.endswith(".cmd") and b"\n" in data and b"\r\n" not in data:
                data = data.replace(b"\n", b"\r\n")
            if info.filename.endswith(".ps1") and not data.startswith(b"\xef\xbb\xbf"):
                problems.append(f".ps1 少了 BOM（PowerShell 5.1 會把中文讀成亂碼）：{info.filename}")
            z.writestr(info.filename, data)
        z.writestr("VERSION.txt", version)
        z.writestr("FILES.sha256", file_list(ref))
    if problems:
        dest.unlink(missing_ok=True)
        raise SystemExit("打包中止：\n  " + "\n  ".join(problems))


LEDGER_HEAD = ("# 已交付歸檔帳本\n\n資訊處手上有哪一版、下次打包的基準（`make_deploy_package.py --base`），從這裡查。\n"
               "送出後在「狀態」補上送出日期；資訊處部署、我方驗收（/health 的 version）後補上上線日期。\n\n"
               "| 內容 | 版本與基準 | 狀態 |\n|---|---|---|\n")
PENDING_MARK = "**目前待送**"
_PKG_RX = re.compile(r"^SafetyOps_(完整包|差異包)_([0-9a-f]+|\d{8})_([0-9a-f]+)\.zip$")
_MIS_RX = re.compile(r"^MIS02_(完整包|差異包)_\d{8}_([0-9a-f]+)\.md$")


def _ledger() -> Path:
    arc = OUT / "已交付歸檔"
    arc.mkdir(exist_ok=True)
    led = arc / "README.md"
    if not led.exists():
        led.write_text(LEDGER_HEAD, encoding="utf-8")
    return led


def _pending() -> list[tuple[str, str, str, Path, Path | None]]:
    """交付資料夾裡現有的包（種類、基準或日期、commit、包、配對的 MIS02）。包與 MIS02 以種類＋commit 配對。"""
    notes = {}
    for m in filter(None, (_MIS_RX.match(p.name) for p in OUT.glob("MIS02_*.md"))):
        notes[(m.group(1), m.group(2))] = OUT / m.group(0)
    out = []
    for m in filter(None, (_PKG_RX.match(p.name) for p in sorted(OUT.glob("SafetyOps_*.zip")))):
        kind, mid, head = m.groups()
        out.append((kind, mid, head, OUT / m.group(0), notes.get((kind, head))))
    return out


def _desc(kind: str, mid: str, head: str) -> str:
    return f"完整包 {head}" if kind == "完整包" else f"差異包 {mid}→{head}"


def _write_ledger(new_rows: list[str]) -> None:
    """一版一列插在表格最後一列之後；「目前待送」一行依交付資料夾現況重寫（不靠人工改）。"""
    led = _ledger()
    lines = led.read_text(encoding="utf-8").splitlines()
    last = max((i for i, ln in enumerate(lines) if ln.startswith("|")), default=len(lines) - 1)
    lines[last + 1:last + 1] = new_rows
    items = []
    for kind, mid, head, pkg, note in _pending():
        what = "首次部署用的完整包" if kind == "完整包" else f"差異包，基準 {mid}"
        pair = f"`{pkg.name}`＋`{note.name}`" if note else f"`{pkg.name}`（**缺 MIS02**）"
        items.append(f"{pair}（{what}，尚未送出）")
    pending = (f"{PENDING_MARK}（在上一層 `交付_資訊處/`）：" + ("；".join(items) if items else "無") + "。")
    idx = next((i for i, ln in enumerate(lines) if ln.startswith(PENDING_MARK)), None)
    if idx is None:
        lines[last + 1 + len(new_rows):last + 1 + len(new_rows)] = ["", pending]
    else:
        lines[idx] = pending
    led.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _to_archive(f: Path, arc: Path) -> str:
    """改名「已取代_」移進歸檔；歸檔裡已有同名檔（同一版重打又被取代）時加時間，不蓋掉舊的。"""
    dest = arc / ("已取代_" + f.name)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}_{datetime.now():%H%M%S}{dest.suffix}")
    f.replace(dest)
    return dest.name


def supersede(kind: str, keep: Path, note: Path, head: str, why: str = "") -> None:
    """同類舊包與它的 MIS02 一起改名「已取代_」移進 已交付歸檔/，帳本一版記一列，並重寫「目前待送」。
    同一批只留一個包，資訊處才不會套錯。只動同一類（完整包／差異包）——另一類待送的包連同它的
    MIS02 原封不動。舊格式的 MIS02（MIS02_<日期>_<commit>.md）不會被自動歸檔。"""
    arc = _ledger().parent
    rows, seen = [], set()
    for k, mid, old, pkg, mnote in _pending():
        if k != kind or pkg == keep:
            continue
        files = [f for f in (pkg, mnote) if f is not None and f != note]
        names = "、".join(_to_archive(f, arc) for f in files)
        seen.update(files)
        rows.append(f"| {names} | {_desc(k, mid, old)} | 未送出即被 {head} {kind}取代"
                    f"（{(why + '，') if why else ''}{datetime.now():%Y-%m-%d}） |")
    # 包已不在、只剩 MIS02 的（例如手動刪了包）也一併收走
    for p in OUT.glob(f"MIS02_{kind}_*.md"):
        if p != note and p not in seen:
            rows.append(f"| {_to_archive(p, arc)} | — | 包已不在，MIS02 被 {head} {kind}取代時一併歸檔（{datetime.now():%Y-%m-%d}） |")
    _write_ledger(rows)


def mis02(ref: str, base: str | None, am: list[str], deleted: list[str], pkg: Path) -> str:
    head = git("rev-parse", "--short", ref).strip()
    log = git("log", "--format=- %s（%h）", f"{base}..{ref}" if base else "-20", "--", *INCLUDE).strip()
    old, new = (env_keys(base) if base else {}), env_keys(ref)
    added = [k for k in new if k not in old] if base else []
    removed = [k for k in old if k not in new] if base else []
    py = [p for p in am + deleted if p.endswith(".py")]
    fe = [p for p in am if p.startswith("frontend/")]
    # 完整包把每個檔都算「新增」，不能拿 db.py 在不在包裡判斷有沒有資料庫異動（首次部署另有說明）
    db = [p for p in am if p.endswith("app/db.py")] if base else []
    lines = [
        f"# MIS02 更新說明（草稿，{datetime.now():%Y-%m-%d}）",
        "",
        "> 自動產生的部分已填好；**二、五、七要人工補寫**，送出前把本行刪掉。",
        "",
        "## 一、更新標的",
        f"- 系統：職安填報系統（內網）｜環境：□ 測試 □ 正式",
        f"- 版本：{'完整包' if not base else '差異包'}，基準 {base or '（首次部署）'} → {head}",
        f"- 交付檔：`{pkg.name}`（內含 VERSION.txt，部署後 /health 的 version 應為 {head}）",
        "",
        "## 二、本次更新內容（逐項：改什麼 → 為什麼 → 使用者看得到的差別）",
        "（以下是 commit 標題，請改寫成使用者看得懂的說明）",
        log or "- （無）",
        "",
        "## 三、異動檔案清單",
        f"- 新增／修改 {len(am)} 個：照原路徑覆蓋",
        *[f"  - {p}" for p in am[:200]],
        *(["  - …（其餘見壓縮檔）"] if len(am) > 200 else []),
        f"- 刪除 {len(deleted)} 個：**請資訊處手動刪除**（差異包無法表達刪除）",
        *[f"  - {p}" for p in deleted],
        "- 是否需要重新編譯：**不需要**（Python，不編譯）",
        f"- 是否需要重啟服務：{'**需要**（有 .py 異動）：重啟排程 SafetyOps-Server' if py or not base else '不需要（只動前端或文件）'}",
        f"- 前端：{'有異動，靜態檔版本戳自動更新（?v=），部署後請使用者按 F5' if fe else '無異動'}",
        "",
        "## 四、設定檔異動  本次 " + ("■ 有 □ 無" if (added or removed) else "□ 有 ■ 無"),
        "（設定檔 .env.onprem 由資訊處手動維護，交付包不含設定檔）",
        *[f"- 新增 `{k}`（{new[k]}）：要不要設、不設會怎樣見部署手冊「五、設定鍵」與範本該鍵說明" for k in added],
        *[f"- 刪除 `{k}`：可從設定檔移除，留著也不影響" for k in removed],
        *(["- 本次無設定異動"] if not (added or removed) else []),
        "",
        "## 五、資料庫異動  本次 " + ("首次部署" if not base else "■ 有 □ 無（請補）" if db else "□ 有 ■ 無"),
        ("- 首次部署：資料庫由系統負責人提供的 .bak 還原（部署手冊第四節第 3、5 步），還原後請 DBA 以管理帳號"
         "在 backend\\onprem 執行一次 init_db（服務帳號平時只有讀寫權限）；搬遷對帳用 move_manifest.py verify" if not base
         else "- app/db.py 有異動：服務啟動時 init_db 會自動建立新表、補欄位（可重複執行）；服務帳號只有讀寫權限時"
              "請 DBA 先以管理帳號執行一次 init_db（部署手冊第四節第 3 步）。部署前先備份資料庫（backup_db.py）。"
              "不可逆的變更另外說明" if db else "- 本次無資料庫異動"),
        "",
        "## 六、部署後驗證",
        "- 在程式資料夾的 backend\\onprem 執行 `..\\..\\.venv\\Scripts\\python ..\\tools\\verify_install.py`："
        f"結果「一致」＝整個程式資料夾就是 {head}（缺檔、內容不同、上一版殘留的檔都會列出）",
        "- 開 http://<主機>:8000/health：ok=true、version 為本版、config_warnings 與上次相同或更少、schema_problems 為 0",
        "- 開 /api/whoami（登入後）：身分、角色、工地正確",
        "- 首頁看得到畫面；F12 → Network 的 .css／.js 帶新的 ?v=；主控台沒有錯誤",
        "- 本次功能：（請補具體步驟與預期結果）",
        "",
        "## 七、風險與回復",
        "- 影響範圍：（請補）",
        "- 回復：停 SafetyOps 排程與服務 → 程式資料夾除 .env.onprem、.venv 外換回上一版（完整包或部署前備份）→ 啟動，"
        "/health 的 version 為上一版（步驟見部署手冊「回退到上一版」）",
        ("- 資料庫：首次部署，回退＝改回原系統（見部署手冊第十二節）" if not base
         else "- 資料庫：本版有異動，但只增不減（加表、加欄位），舊版程式可直接使用，不必還原；不可逆的異動請在此另寫（請確認）"
         if db else "- 資料庫：本版無異動，回退不必動資料庫"),
        "",
    ]
    return "\n".join(lines)


# ---- 重打包時沿用上一份 MIS02 人工補寫的段落 ----
_SEC_NO = "一二三四五六七"
_HINTS = ("請改寫成使用者看得懂的說明", "（請補")    # 產生器自己留的提示：還在＝那一段沒補過
_FEATURE = "- 本次功能"                             # 六：這一行以前是通用驗證（每版重新產生），以後是人工補的
DRAFT_STATUS = "草稿（二、五、七要人工補）"


def _sections(text: str) -> dict | None:
    """MIS02 拆成 {前, 一…七}。章節不齊或順序不對回 None（結構被改過，不能自動沿用）。"""
    parts = re.split(r"(?m)^(?=## )", text)
    if len(parts) != 8 or any(not p.startswith(f"## {n}、") for n, p in zip(_SEC_NO, parts[1:])):
        return None
    return dict(zip("前" + _SEC_NO, parts))


def _feature_split(sec: str) -> tuple[str, str] | None:
    lines = sec.splitlines(keepends=True)
    i = next((i for i, ln in enumerate(lines) if ln.startswith(_FEATURE)), None)
    return None if i is None else ("".join(lines[:i]), "".join(lines[i:]))


def previous_note(kind: str, base: str | None, note: Path) -> Path | None:
    """還沒送出的同種類 MIS02（含同版重打時即將被覆蓋的那一份）。差異包要基準相同才算——
    基準不同時「相對於基準改了什麼」整個不一樣，沿用反而誤導。"""
    # 基準先看配對的包的檔名（SafetyOps_差異包_<基準>_<commit>.zip，不會被人改到）；
    # 包已不在才讀 MIS02 內文的「版本」那一行
    zip_base = {head: mid for k, mid, head, _pkg, _note in _pending() if k == kind}
    cands = []
    for p in OUT.glob(f"MIS02_{kind}_*.md"):
        m = _MIS_RX.match(p.name)
        if not m:
            continue
        if base:
            b = zip_base.get(m.group(2))
            if b is None:
                v = re.search(r"(?m)^- 版本：\W*差異包\W*，基準 (\S+) → ", p.read_text(encoding="utf-8"))
                b = v.group(1) if v else None
            if b != base:
                continue
        cands.append(p)
    if note in cands:
        return note
    return max(cands, key=lambda p: p.stat().st_mtime, default=None)


def _pristine(prev: Path, base: str | None) -> str | None:
    """上一份 MIS02 剛產生時（還沒人補寫）的樣子：用同一支產生器、以上一份的版本重算一次。
    拿來判斷哪一段真的被人改過——四、五、七有產生器算出來、沒有提示字的行（設定鍵、資料庫有無異動、
    回退要不要動資料庫），兩版之間這些行變了，不能當成「有人補寫」而把舊的沿用下去。算不出來回 None。"""
    old_head = _MIS_RX.match(prev.name).group(2)
    try:
        am, dl = changes(base, old_head) if base else (files_at(old_head), [])
        return mis02(old_head, base, am, dl, OUT / "pristine.zip")
    except Exception:                               # noqa: BLE001  上一版已不在歷史上等
        return None


def carry_over(fresh: str, prev: Path, ref: str, pristine: str | None = None) -> tuple[str, str, bool]:
    """把上一份 MIS02 人工補寫的段落帶進新草稿。回（內容、給人看的一句狀態、有沒有帶不過來的人工內容）。

    重打包會重新產生 MIS02，補寫過的內容不帶過來就得每次重補（2026-11-11 一天重打六次）。
    - 一、三與六的通用驗證一律重新產生（版本、檔數、檔案清單每版不同）
    - 二、四、五、七整段（含標題列）、六從「本次功能」起：被人改過就沿用。
      「被人改過」＝和上一份剛產生時的原樣（pristine，見 _pristine）不同；補到一半（提示字還在）也算。
      算不出原樣時退回舊規則：留著產生器的提示或與新草稿相同＝沒補過；同一版重打時與新草稿不同就算改過
    - 沿用的內容可能已經過時，**不能看起來像對過了**：檔頭註明沿用自哪一份；上一版之後的提交列在二的
      「待補」；設定範本的鍵、app/db.py 在兩版之間有變時，在四、五（db.py 也包括七的回退說明）加「待確認」。
      送出前這些記號要清光
    """
    old_head = _MIS_RX.match(prev.name).group(2)
    old, new = _sections(prev.read_text(encoding="utf-8")), _sections(fresh)
    if old is None or new is None:
        return fresh, f"{DRAFT_STATUS}；`{prev.name}` 的章節結構改過，無法自動沿用", True
    orig = _sections(pristine) if pristine else None

    def hinted(text: str) -> bool:
        # 「> 」開頭的是待補／待確認記號（裡面有 commit 標題），不算產生器的提示
        return any(h in ln for ln in text.splitlines() if not ln.startswith(">") for h in _HINTS)

    try:
        same = git("rev-parse", old_head).strip() == git("rev-parse", ref).strip()
    except subprocess.CalledProcessError:
        same = False

    def manual(o: str, f: str, p: str | None) -> bool:
        if p is not None:
            # 和上一份剛產生時的原樣比：不一樣才是人改過（產生器算出來的行在兩版之間變了，不算）
            return o.strip() != p.strip()
        # 算不出原樣時：同一版重打，新草稿就是原樣；不同版只能靠提示字判斷
        return o.strip() != f.strip() and (same or not hinted(o))

    kept, carried, lost = dict(new), [], False
    for n in "二四五七":
        if manual(old[n], new[n], orig[n] if orig else None):
            kept[n] = old[n]
            carried.append(n)
    o6, n6 = _feature_split(old["六"]), _feature_split(new["六"])
    p6 = _feature_split(orig["六"]) if orig else None
    if o6 is None:
        lost = old["六"].strip() != new["六"].strip()       # 找不到「本次功能」那一行：整段改過，帶不過來
    elif manual(o6[1], n6[1], p6[1] if p6 else None):
        kept["六"] = n6[0] + o6[1]
        carried.append("六")
    if not carried:
        return fresh, DRAFT_STATUS + ("；上一份的第六節結構改過，無法自動沿用" if lost else ""), lost
    carried.sort(key=_SEC_NO.index)

    # 上一版之後多了什麼：新提交、設定鍵、資料庫結構
    log, add, rem, db, known = [], [], [], False, True
    try:
        git("merge-base", "--is-ancestor", old_head, ref)
        log = git("log", "--format=- %s（%h）", f"{old_head}..{ref}", "--", *INCLUDE).strip().splitlines()
        ko, kn = env_keys(old_head), env_keys(ref)
        add, rem = [k for k in kn if k not in ko], [k for k in ko if k not in kn]
        db = bool(git("diff", "--name-only", f"{old_head}..{ref}", "--", "backend/onprem/app/db.py").strip())
    except subprocess.CalledProcessError:
        known = False                                       # 上一版不在這一版的歷史上（或 commit 已不存在）

    def append(n: str, block: list[str]) -> None:
        kept[n] = kept[n].rstrip("\n") + "\n\n" + "\n".join(block) + "\n"

    marks = 0
    if log and "二" in carried:
        append("二", [f"> **待補（{old_head} 之後新增 {len(log)} 個提交；併入上面的說明後刪掉這一段）**",
                      *[f"> {ln}" for ln in log]])
        marks += 1
    if (add or rem) and "四" in carried:
        what = "；".join(x for x in ("新增 " + "、".join(f"`{k}`" for k in add) if add else "",
                                    "刪除 " + "、".join(f"`{k}`" for k in rem) if rem else "") if x)
        append("四", [f"> **待確認（設定範本的鍵在 {old_head} 之後有變：{what}；對過這一段後刪掉本行）**"])
        marks += 1
    if db and "五" in carried:
        append("五", [f"> **待確認（app/db.py 在 {old_head} 之後有異動；對過這一段的資料表與欄位說明後刪掉本行）**"])
        marks += 1
    if db and "七" in carried:
        append("七", [f"> **待確認（app/db.py 在 {old_head} 之後有異動；對過這一段「資料庫」的回退說明後刪掉本行）**"])
        marks += 1

    names = "、".join(carried)
    # 還要人工補的：沒沿用到的二、五、七，以及沿用了但提示還留著（補到一半）的
    missing = "、".join(n for n in _SEC_NO if (n in "二五七" and n not in carried) or (n in carried and hinted(kept[n])))
    if not known:
        todo = f"**待確認：{old_head} 不在這一版的歷史上，列不出兩版之間的差別，沿用的段落要整份對過。**"
    elif log:
        todo = (f"{old_head} 之後新增 {len(log)} 個提交：標「待補」「待確認」的地方（{marks} 處）要處理，"
                "六的本次功能與七也要對過有沒有要加的。")
    elif same:
        todo = f"與上一份同一版（{old_head}），沒有新的提交。"
    else:
        todo = f"{old_head} 之後交付範圍內沒有新的提交。"
    head_note = (f"> 沿用 `{prev.name}` 補寫的 {names}，其餘自動重新產生。{todo}"
                 + (f"**{missing} 仍要人工補寫。**" if missing else "")
                 + "送出前勾選「一、更新標的」的環境（測試／正式），並刪掉本行。")
    pre = kept["前"].splitlines()
    kept["前"] = "\n".join(head_note if ln.startswith("> ") else ln for ln in pre)
    text = "\n\n".join(kept[k].strip("\n") for k in "前" + _SEC_NO) + "\n"
    status = f"沿用 {prev.name} 補寫的 {names}"
    if not known:
        status += "；列不出兩版差別，要整份對過"
    elif log:
        status += f"；{old_head} 之後新增 {len(log)} 個提交，待補／待確認 {marks} 處"
    else:
        status += "；同一版，沒有新的提交" if same else f"；{old_head} 之後交付範圍內沒有新的提交"
    if missing:
        status += f"；{missing} 仍要人工補"
    if lost:
        status += "；上一份的第六節結構改過，沒帶過來"
    return text, status, lost


def main() -> int:
    ap = argparse.ArgumentParser(description="打交付資訊處的部署包")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--full", action="store_true", help="完整包（第一次部署）")
    g.add_argument("--base", help="差異包：已部署的基準 commit")
    ap.add_argument("--ref", default="HEAD", help="要打包的 commit（預設 HEAD）")
    ap.add_argument("--out", help="輸出資料夾（預設 repo 外的 交付_資訊處/）")
    ap.add_argument("--why", help="這版取代舊包的原因（寫進帳本，例：功能盤點修正）")
    args = ap.parse_args()
    global OUT
    if args.out:
        OUT = Path(args.out).resolve()

    if git("status", "--porcelain", "--", *INCLUDE).strip():
        print("注意：交付範圍內有未提交的變更，**不會**進包（包只看 commit）", file=sys.stderr)
    head = git("rev-parse", "--short", args.ref).strip()
    when = git("log", "-1", "--format=%cd", "--date=format:%Y-%m-%d %H:%M", args.ref).strip()
    version = f"{head}\n提交時間 {when}\n打包時間 {datetime.now():%Y-%m-%d %H:%M}\n"
    OUT.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d")
    if args.full:
        paths, deleted = files_at(args.ref), []
        kind = "完整包"
        pkg = OUT / f"SafetyOps_{kind}_{stamp}_{head}.zip"
    else:
        base = git("rev-parse", "--short", args.base).strip()
        paths, deleted = changes(base, args.ref)
        kind = "差異包"
        pkg = OUT / f"SafetyOps_{kind}_{base}_{head}.zip"
        if not paths and not deleted:
            print("基準之後交付範圍內沒有異動，不打包")
            return 0
    if paths:
        build_zip(args.ref, paths, pkg, version)
    else:
        with zipfile.ZipFile(pkg, "w") as z:
            z.writestr("VERSION.txt", version)
            z.writestr("FILES.sha256", file_list(args.ref))
    # MIS02 檔名帶種類，與它的包成對（舊格式 MIS02_<日期>_<commit>.md 不會被自動歸檔）
    note = OUT / f"MIS02_{kind}_{stamp}_{head}.md"
    text, status = mis02(args.ref, None if args.full else base, paths, deleted, pkg), DRAFT_STATUS
    # 先讀上一份再寫：同版重打時上一份就是即將被覆蓋的這個檔
    prev = previous_note(kind, None if args.full else base, note)
    if prev is not None:
        text, status, lost = carry_over(text, prev, args.ref, _pristine(prev, None if args.full else base))
    if note.exists() and note.read_text(encoding="utf-8") != text:
        # 同名的 MIS02（同一天同一版重打）一定是重新產生、不是沿用全部：一、三、檔頭等一律重算，
        # 人在那幾段改的（例如勾好的環境）或帶不過來的內容，蓋掉前先另存一份進歸檔
        saved = _to_archive(note, _ledger().parent)
        _write_ledger([f"| {saved} | {_desc(kind, stamp if args.full else base, head)} | "
                       f"同版重打前的原檔另存（{datetime.now():%Y-%m-%d}） |"])
        status += f"；重打前的原檔另存為 已交付歸檔/{saved}"
    note.write_text(text, encoding="utf-8")
    supersede(kind, pkg, note, head, args.why or "")
    print(f"{kind}：{pkg.name}（{len(paths)} 個檔案，{pkg.stat().st_size / 1048576:.1f} MB）")
    if deleted:
        print(f"刪除 {len(deleted)} 個檔案，已寫進 MIS02")
    print(f"MIS02：{note.name}——{status}")
    print(f"資料夾：{OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
