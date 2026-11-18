"""出工回報 → 整理後的廠商與工種（frontend/common.js 的 tradeClass 的後端版）。

看板「本日出工」在瀏覽器即時判斷；出工資料庫（worklog_reports、work_logs）則在寫入時用這份規則
算好存成欄位（vendor_name、trade_class、trade_class_by），統計、匯出、日後分析都直接用。
原文欄位（vendor、trade_summary／trade、tasks）一律不動：vendor 是同步比對的鍵，改了會重複。

**兩份規則要一起改**：common.js 的 TRADE_RULES／TRADE_ROLES／TRADE_GENERIC 與這裡逐條對應。
backend/tools/test_trade_class.py 會把同一批案例丟給兩邊、結果要逐字相同。
改了規則後跑 backend/tools/reclassify_worklog.py --all 把歷史資料重算。

判斷順序（依可信度）：
  1. 工種欄的人員職稱（電班→水電、鋼筋工→鋼筋、起重班→鋼構），照人數多寡排
  2. 廠商名後面或工種欄寫的工項（某某模板、壓送）
  3. 施作項目的關鍵字（逐段比對，取出現最多的一兩類；放樣、整理是弱類別，有其他類就不列）
  都判斷不出來 → 空；只寫班別（某某移工）沒寫施作項目 → 通用人力。
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

from .form_options import js_trim, report_vendor

# JS 的 \d 只認 0-9，這裡一律寫 [0-9]；結尾用 \Z（Python 的 $ 會吃掉結尾換行）
TRADE_RULES: List[Tuple[str, "re.Pattern"]] = [(n, re.compile(p)) for n, p in [
    ("消防", r"消防|撒水|灑水"),
    ("水電", r"水電|機電|配管|拉線|穿線|管線|電管|風管|給排水|排水|臨時電|臨時水|顧管|BOX|弱電|照明|電纜|配線"),
    ("安全設施", r"安全平台|井平台|安全欄杆|欄杆|安全網|護欄|防墜|安衛|安全措施"),
    ("鋼筋", r"鋼筋|綁紮|[^鋼]筋|續接|鎖接|植筋|鋼線網"),
    ("模板", r"模板|模扳|鋁模|拆模|封版|封板|底模|[樑梁柱牆版]模|組模|模組立|封模|單面模|吊模|顧模|側模|緊結|支撐鎖固|[樑梁]版|柱牆\Z|[0-9]F?L?版\Z"),
    ("混凝土", r"澆置|澆築|灌漿|壓送|混凝土|無收縮|灌注|打設"),
    ("鋼構", r"鋼構|吊裝|電焊|電銲|剪力釘|植釘|鋼承|塔吊|螺栓|校正|鋪板|舖板|鋪版|舖版|大鋪|大舖|擋板|[樑梁]安裝|爬升"),
    ("鷹架", r"鷹架|施工架|外架|搭架|改架|架設|升架|昇架|排架|斜籬|壁拉桿|上下設備"),
    ("輕隔間", r"輕隔間|槽鐵"),
    ("泥作", r"泥作|粉光|崁縫|嵌縫|砌|打底|磁磚|貼磚|抹灰"),
    ("防水", r"防水|止水"),
    ("防火披覆", r"防火|鋼網"),
    ("油漆", r"油漆|批土|研磨|塗裝"),
    ("門窗", r"鋁窗|門窗|站窗"),
    ("帷幕", r"帷幕|預埋件"),
    ("電梯", r"電梯"),
    ("連續壁", r"連續壁|劣質打除"),
    ("地盤改良", r"地改|地盤改良"),
    ("土方", r"出土|開挖|篩土|整地|挖掘|內運|土方|破碎"),
    ("防颱整備", r"防颱"),
    ("測量放樣", r"放樣|測量|觀測|標高|畫粉"),
    ("環境整理", r"整理|清潔|整頓|打掃"),
]]
TRADE_ROLES = [(n, re.compile(p)) for n, p in [
    ("消防", r"^消防"),
    ("水電", r"^(電班|電工班|電工|水班|水工班|水電|風管|弱電)"),
    ("鋼筋", r"鋼筋|鎖接工|綁紮"),
    ("鋼構", r"起重|塔吊|電焊|電銲|剪力釘|磨角|植釘|輪型起重機"),
    ("土方", r"^(司機|洗車|PC[0-9]*|篩斗|水車|內運|十輪車|挖土)"),
    ("模板", r"^(模板|木工)"),
    ("泥作", r"^(泥作|泥水)"),
]]
TRADE_GENERIC = re.compile(r"^(工務|工程師|本籍工程師|製圖員|工安|監火員|監火工|本籍工|西工|點工|泰工|工人|勞工|小工)\Z|移工\Z")
TRADE_LABOR = re.compile(r"移工|點工|泰工")
TRADE_WEAK = {"測量放樣", "環境整理"}
_SPLIT_TRADE = re.compile(r"[、，,；;+＋\n]")
_SPLIT_TASKS = re.compile(r"[、，,；;\n]")
_COUNT = re.compile(r"^(.*?)[\s*＊xX×]*([0-9]+)\s*[人名工]?\Z", re.S)

BY_LABEL = {"role": "人員職稱", "work": "回報的工項", "tasks": "施作項目", "labor": "班別（未寫施作項目）",
            "manual": "人工校正"}


def _rule(text: str) -> Optional[str]:
    for name, rx in TRADE_RULES:
        if rx.search(text):
            return name
    return None


def trade_class(vendor, trade_summary, tasks) -> dict:
    """一列出工回報 → {"cats": ["水電", "消防"], "by": "role"|"work"|"tasks"|"labor"|None}。"""
    c = report_vendor(vendor, trade_summary)
    role_n: dict = {}
    loose: List[str] = []
    for part in _SPLIT_TRADE.split(c.get("trade") or ""):
        p = js_trim(part)
        if not p:
            continue
        m = _COUNT.match(p)
        name = js_trim(m.group(1) if m else p)
        n = int(m.group(2)) if m else 0
        if not name or TRADE_GENERIC.search(name):
            continue
        hit = next((k for k, rx in TRADE_ROLES if rx.search(name)), None)
        if hit:
            role_n[hit] = role_n.get(hit, 0) + max(n, 1)
        else:
            loose.append(name)
    if role_n:
        return {"cats": [k for k, _ in sorted(role_n.items(), key=lambda x: -x[1])], "by": "role"}
    work_word = c.get("work") if c.get("work") and c.get("work") != "未標示廠商" else ""
    work = " ".join(x for x in [work_word, *loose] if x)
    w = _rule(js_trim(TRADE_LABOR.sub("", work))) if work else None
    if w:
        return {"cats": [w], "by": "work"}
    count: dict = {}
    for seg in _SPLIT_TASKS.split("" if tasks is None else str(tasks)):
        k = js_trim(seg) and _rule(js_trim(seg))   # 規則有 \Z 結尾：片段前後的空白要先去掉
        if k:
            count[k] = count.get(k, 0) + 1
    if any(k not in TRADE_WEAK for k in count):
        for k in TRADE_WEAK:
            count.pop(k, None)
    if count:
        return {"cats": [k for k, _ in sorted(count.items(), key=lambda x: -x[1])][:2], "by": "tasks"}
    if TRADE_LABOR.search(work) or TRADE_LABOR.search("" if vendor is None else str(vendor)):
        return {"cats": ["通用人力"], "by": "labor"}
    return {"cats": [], "by": None}


def vendor_name(vendor, trade_summary) -> str:
    """看板顯示的廠商名（拆掉黏在後面的工項；沒寫廠商、只寫工項的列為「未標示廠商」）。"""
    c = report_vendor(vendor, trade_summary)
    return (c.get("vendor") or ("未標示廠商" if c.get("work") else vendor) or "")[:64]


def classify_fields(vendor, trade_summary, tasks) -> dict:
    """寫進資料表的三個整理欄位。"""
    k = trade_class(vendor, trade_summary, tasks)
    return {"vendor_name": vendor_name(vendor, trade_summary),
            "trade_class": "・".join(k["cats"])[:64] or None,
            "trade_class_by": k["by"]}
