# -*- coding: utf-8 -*-
"""建置工地看板（報紙版）用的中文字型，放進專案，不再向 Google Fonts 要字型。

為什麼
------
內網常連不到 Google Fonts：看板會改用電腦內建字型，字寬不同，塞滿畫面的高密度版面可能
溢出或被裁切；交接須知也要求字型放進專案（點工系統同一題等資訊處三個月沒答案）。

做法
----
來源是 Windows 11 內建的 Noto Serif TC 可變字型（C:\\Windows\\Fonts\\NotoSerifTC-VF.ttf，
SIL Open Font License，可再散布），不必上網下載。保留粗細軸（400～900），只留看板會用到的字：
ASCII、常用標點、Big5 常用字與次常用字（人名、廠商名的罕用字也涵蓋）。
輸出 frontend/fonts/NotoSerifTC-board.woff2 與授權說明。看板內容是動態的（人名、廠商、工項），
所以不能只取畫面上的字。

拉丁字、數字等寬改用 Windows 內建字型（Segoe UI、Consolas），不另外放字型檔。

用法：python backend/tools/build_board_font.py [--src 字型檔]
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "frontend" / "fonts"
OUT = OUT_DIR / "NotoSerifTC-board.woff2"
DEFAULT_SRC = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "NotoSerifTC-VF.ttf"

LICENSE = """NotoSerifTC-board.woff2
Subset of Noto Serif TC (variable, wght 200–900) by Google / Adobe.
Licensed under the SIL Open Font License, Version 1.1: https://openfontlicense.org
Subset built by backend/tools/build_board_font.py (ASCII, punctuation, Big5 common + secondary).
"""


def repertoire() -> str:
    chars = set(chr(c) for c in range(0x20, 0x7F))
    chars.update("　、。，．・：；？！︰…‥﹐﹑﹒﹔﹕﹖﹗｜—–～〈〉《》「」『』【】〔〕（）［］｛｝"
                 "＋－×÷＝≠≦≧±％＄＃＆＊＠°℃‰→←↑↓▲▼△▽●○◎■□◆◇★☆※〒～／＼"
                 "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ"
                 "ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ⚠✓✗")
    # Big5 常用字（0xA440–0xC67E）＋次常用字（0xC940–0xF9D5）
    for hi in list(range(0xA4, 0xC7)) + list(range(0xC9, 0xFA)):
        for lo in list(range(0x40, 0x7F)) + list(range(0xA1, 0xFF)):
            try:
                chars.add(bytes([hi, lo]).decode("big5"))
            except UnicodeDecodeError:
                pass
    # 前端檔案裡實際寫到的字（標題、標籤）
    for p in (ROOT / "frontend").glob("*.*"):
        if p.suffix in (".html", ".js", ".css"):
            chars.update(p.read_text(encoding="utf-8", errors="ignore"))
    return "".join(c for c in chars if c.isprintable())


def main() -> int:
    ap = argparse.ArgumentParser(description="建置看板中文字型")
    ap.add_argument("--src", default=str(DEFAULT_SRC))
    a = ap.parse_args()
    src = Path(a.src)
    if not src.is_file():
        raise SystemExit(f"找不到 {src}（Windows 11 內建；或用 --src 指定 Noto Serif TC 字型檔）")
    from fontTools import subset
    opts = subset.Options()
    opts.flavor = "woff2"
    opts.layout_features = ["*"]
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    opts.hinting = False
    font = subset.load_font(str(src), opts)
    sub = subset.Subsetter(opts)
    sub.populate(text=repertoire())
    sub.subset(font)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    subset.save_font(font, str(OUT), opts)
    (OUT_DIR / "OFL-NotoSerifTC.txt").write_text(LICENSE, encoding="utf-8")
    print(f"{OUT.relative_to(ROOT)}：{OUT.stat().st_size / 1048576:.1f} MB，{len(font.getGlyphOrder())} 個字形")
    return 0


if __name__ == "__main__":
    sys.exit(main())
