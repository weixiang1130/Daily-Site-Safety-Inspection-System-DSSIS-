# -*- coding: utf-8 -*-
"""工種判斷固定案例測試：前端 frontend/common.js 的 tradeClass 與後端 app/trade_class.py 兩份都測。

看板「本日出工」的工種欄由 tradeClass 判斷：人員職稱 → 回報的工項 → 施作項目關鍵字。
規則表（TRADE_RULES）有先後順序，改一條可能讓別的案例跑掉，所以改規則後跑這支。
案例取自真實回報的寫法型態，廠商名一律虛構（公開版控）。

用法：python backend/tools/test_trade_class.py
需要 node（找法同 test_form_options.py：NODE_EXE、PATH、%TEMP%\\sot2\\node.exe）；找不到算失敗（結束碼 1；兩份規則的一致性沒驗到），加 --backend-only 才只測後端。
全過結束碼 0；有失敗列出並回 1。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# (廠商欄, 工種欄, 施作項目, 預期工種)
CASES = [
    ("甲工程", "工務2、電班11、水班5、消防4", "2樓配管、3樓拉線", ["水電", "消防"]),
    ("乙工程", "工程師1、水工班5、電工班8、消防水班1", "6F版放樣配管", ["水電", "消防"]),
    ("丙工程", "本籍工程師2、塔吊手1、起重班10、電焊小工3", "A區吊裝", ["鋼構"]),
    ("未標示廠商", "工務1、洗車5、司機7、PC200篩斗1", "B1開挖出土", ["土方"]),
    ("丁工程", "鋼筋工20", "B1F周邊樑綁紮", ["鋼筋"]),
    ("戊工程", "模板", "B1F周邊樑柱施作", ["模板"]),
    ("己工程", "壓送", "6FL-B區 灌漿", ["混凝土"]),
    ("庚工程", "防火批覆", "2F打鋼網", ["防火披覆"]),
    ("辛辛模板", "", "3樓物料整理", ["模板"]),                 # 工項寫在廠商名後面
    ("壬壬輕隔間", "", "2樓輕隔間上下槽鐵施做", ["輕隔間"]),
    ("癸癸連續壁", "", "B1連續壁鋼柱清洗", ["連續壁"]),
    ("子子", "本籍工6、外籍移工2、監火員1", "10樓大舖、11樓大舖", ["鋼構"]),   # 舖／鋪異體字；職稱全是通用人力
    ("甲工程", "", "A棟3F牆筋綁紮", ["鋼筋"]),               # 只有施作項目
    ("乙工程", "", "2F輕隔間配管", ["水電"]),                # 水電排在輕隔間前面
    ("丙工程", "", "4F預留筋放樣", ["鋼筋"]),                # 鋼筋排在放樣前面
    ("丁工程", "", "A棟4F版、A棟3FL柱牆、A棟5F放樣", ["模板"]),  # 放樣是弱類別，有其他類就不列
    ("戊工程", "", "環境整理整頓", ["環境整理"]),
    ("己工程", "", "電梯安全平台施作", ["安全設施"]),
    ("庚工程", "", "8F鋼承鈑收尾", ["鋼構"]),
    ("辛工程", "", "A棟2樓止水墩施作", ["防水"]),
    ("壬移工", "", "", ["通用人力"]),                        # 只寫班別、沒寫施作項目
    ("癸點工", "", "B1F鋼筋綁紮", ["鋼筋"]),                 # 班別有寫做什麼就照做的事
    ("丙工程", "", "5F牆雙面封模、鎖固", ["模板"]),
    ("丁工程", "", "A棟4FL升架", ["鷹架"]),
    ("戊工程", "", "A棟2F穿線", ["水電"]),
    ("己工程", "", "4F鋼線網舖設", ["鋼筋"]),               # 鋼線網是鋼筋，不是防火披覆的鋼網
    ("庚工程", "", "防颱作業", ["防颱整備"]),
    ("辛工程", "", "A棟3FL柱牆 、A棟5F放樣", ["模板"]),      # 頓號前有空白：片段要先去空白再比
    ("壬工程", "", "B棟2F緊結鎖固", ["模板"]),
    ("癸工程", "", "A棟3F柱牆支撐鎖固", ["模板"]),
    ("甲工程", "", "B區 #8 柱腳鎖固", []),                   # 「鎖固」本身不代表模板（鋼構、鷹架也鎖固）
    ("甲工程", "本籍工7", "主樓進料", []),                    # 判斷不出來：畫面退回原文
    ("乙工程", "", "", []),
]

NODE_SCRIPT = r"""
import fs from "node:fs";
const [cj, inp, outp] = process.argv.slice(2);
const src = fs.readFileSync(cj, "utf8");
const a = src.indexOf("/* 以下規則與後端"), b = src.indexOf("/** LINE 回報的廠商對到清單");
const c = src.indexOf("/* ---- 工種判斷"), d = src.indexOf("/* ---- 工種判斷 end");
if (a < 0 || b < a || c < 0 || d < c) { console.error("common.js 找不到區段標記"); process.exit(2); }
const f = new Function(src.slice(a, b) + src.slice(c, d) + "; return { tradeClass };")();
const cases = JSON.parse(fs.readFileSync(inp, "utf8"));
fs.writeFileSync(outp, JSON.stringify(cases.map(([v, t, k]) => f.tradeClass(v, t, k).cats)));
"""


def find_node():
    for c in (os.environ.get("NODE_EXE"), shutil.which("node"),
              os.path.join(os.environ.get("TEMP", ""), "sot2", "node.exe")):
        if c and os.path.isfile(c):
            return c
    return None


def run_python() -> list:
    sys.path.insert(0, os.path.join(REPO, "backend", "onprem"))
    os.environ.setdefault("SAFETYOPS_NO_ENV_FILE", "1")
    from app.trade_class import trade_class
    return [trade_class(v, t, k)["cats"] for v, t, k, _ in CASES]


def report(label: str, got: list) -> int:
    fails = 0
    for (v, t, k, want), cats in zip(CASES, got):
        ok = cats == want
        fails += not ok
        print(("PASS " if ok else "FAIL ") + f"[{label}] {v}｜{t or '（空）'}｜{k or '（空）'} → {'・'.join(cats) or '（未判定）'}"
              + ("" if ok else f"（預期 {'・'.join(want) or '（未判定）'}）"))
    return fails


def main() -> None:
    fails = report("後端", run_python())
    total = len(CASES)
    node = find_node()
    only_backend = "--backend-only" in sys.argv
    if not node or only_backend:
        # 兩份規則的一致性只靠這支把關：沒測到前端不能算通過，除非明講只測後端
        print("SKIP 前端：" + ("--backend-only" if only_backend
                              else "找不到 node（設定 NODE_EXE，或加 --backend-only 只測後端）"))
        print(f"summary: {total - fails} pass, {fails} fail" + ("" if only_backend else "；前端未測，視為失敗"))
        sys.exit(1 if fails or not only_backend else 0)
    with tempfile.TemporaryDirectory() as tmp:
        js, inp, outp = (os.path.join(tmp, n) for n in ("run.mjs", "in.json", "out.json"))
        with open(js, "w", encoding="utf-8") as f:
            f.write(NODE_SCRIPT)
        with open(inp, "w", encoding="utf-8") as f:
            json.dump([c[:3] for c in CASES], f, ensure_ascii=False)
        p = subprocess.run([node, "--no-warnings", js, os.path.join(REPO, "frontend", "common.js"), inp, outp],
                           capture_output=True, text=True, encoding="utf-8")
        if p.returncode:
            print("FAIL node 執行失敗：", p.stderr[-800:])
            sys.exit(1)
        with open(outp, encoding="utf-8") as f:
            got = json.load(f)
    fails += report("前端", got)
    total += len(CASES)
    print(f"summary: {total - fails} pass, {fails} fail")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
