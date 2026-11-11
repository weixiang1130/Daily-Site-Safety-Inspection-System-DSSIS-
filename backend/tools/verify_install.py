"""部署後比對：主機上的程式資料夾是不是「就是」這一版（疊包驗證）。

為什麼：/health 的 version 只說明 VERSION.txt 是哪一版——差異包漏疊一包、某個檔沒覆蓋成功、
MIS02 寫了要刪的舊檔沒刪，version 照樣是新的，但程式其實是新舊混在一起。
資訊處交接測試須知 §4、§5：部署後逐檔比對，比之前先統一換行（包裡的 .cmd 是 CRLF、git 是 LF）。

每個部署包（完整包、差異包）都帶 FILES.sha256：該版**完整**交付範圍的每個檔與雜湊。
差異包疊上去後也會換成新版的清單，所以比的永遠是「整個資料夾 vs 這一版」。

用法（主機的程式資料夾，backend\\onprem 目錄下）：
    ..\\..\\.venv\\Scripts\\python ..\\tools\\verify_install.py
結果「一致」結束碼 0；缺檔、內容不同、多出程式檔（上一版殘留）列出並回 1。只讀不寫。
"""
from __future__ import annotations

import hashlib
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIST = os.path.join(ROOT, "FILES.sha256")
# 執行時才產生、或資訊處自己放的：不算多出
IGNORE = re.compile(r"(^|/)(\.venv|__pycache__|logs|uploads|\.git)/|\.pyc$|(^|/)\.env\.onprem(\..*)?$"
                    r"|\.local\.|^VERSION\.txt$|^FILES\.sha256$")
CODE = re.compile(r"\.(py|cmd|ps1|vbs|html|js|css)$")


def norm_hash(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read().replace(b"\r\n", b"\n")).hexdigest()


def main() -> int:
    if not os.path.isfile(LIST):
        print(f"找不到 {LIST}：這個資料夾不是由部署包安裝的，或是 2026-11-11 之前的包（沒有清單）")
        return 1
    want = {}
    head = ""
    with open(LIST, encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                head = head or line.strip("# \n")
                continue
            h, _, p = line.rstrip("\n").partition("  ")
            if p:
                want[p] = h
    ver = os.path.join(ROOT, "VERSION.txt")
    print(f"清單：{head}")
    if os.path.isfile(ver):
        print(f"VERSION.txt：{open(ver, encoding='utf-8').readline().strip()}")

    missing, differ = [], []
    for p, h in want.items():
        full = os.path.join(ROOT, *p.split("/"))
        if not os.path.isfile(full):
            missing.append(p)
        elif norm_hash(full) != h:
            differ.append(p)
    extra_code, extra_other = [], []
    for dirpath, dirs, names in os.walk(ROOT):
        rel_dir = os.path.relpath(dirpath, ROOT).replace("\\", "/")
        dirs[:] = [d for d in dirs if not IGNORE.search(f"{'' if rel_dir == '.' else rel_dir + '/'}{d}/")]
        for n in names:
            rel = n if rel_dir == "." else f"{rel_dir}/{n}"
            if rel in want or IGNORE.search(rel):
                continue
            (extra_code if CODE.search(rel) else extra_other).append(rel)

    print(f"\n清單 {len(want)} 個檔：缺 {len(missing)}、內容不同 {len(differ)}；"
          f"多出程式檔 {len(extra_code)}、多出其他檔 {len(extra_other)}")
    for title, items in (("缺少", missing), ("內容與這一版不同", differ),
                         ("多出的程式檔（上一版殘留？MIS02 要刪的檔請刪掉）", extra_code),
                         ("多出的其他檔（僅供參考）", extra_other)):
        if items:
            print(f"\n[{title}]")
            for p in sorted(items)[:50]:
                print(f"  {p}")
            if len(items) > 50:
                print(f"  …共 {len(items)} 個")
    bad = missing or differ or extra_code
    print("\n結果：" + ("不一致——程式資料夾不是單純的這一版，照上面清單補檔、重新覆蓋或刪除殘留後再比一次"
                       if bad else "一致（整個程式資料夾就是這一版）"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
