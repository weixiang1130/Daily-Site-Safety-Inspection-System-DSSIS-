# -*- coding: utf-8 -*-
"""填報預設清單：把 LINE 出工回報與表單內容清理成可選的選項。

搬自雲端 backend/cloud/lib/form-options.ts（規則一字不改），加上 api.mts 的
siteCodeOf、learnFromForm、optionLists、optionValueError。雲端改規則時兩邊要同步，
backend/tools/test_form_options.py 會拿雲端 TS 跑同一批字串比對。

回報是人打的，原文不能直接當選項：廠商欄常帶人數或工項（「某某移工13人」「某某
鋼筋綁紮」）、也會混進棟別；同一工種有多種寫法；施作項目混著機具清單。規則只處理
寫法，不寫死任何廠商或人名（公開版控）。規則抓不到的，現場可從選單移除。

與 JavaScript 對齊的細節（逐字搬規則時最容易走樣的地方）：
  - JS 的 \\s、trim() 含 U+FEFF、不含 U+001C～001F／U+0085，與 Python 不同 → 用 _WS 明列
  - JS 的 \\d 只有 0～9，Python 會連全形數字一起吃 → 一律寫 [0-9]
  - JS 不加 m 旗標的 $ 只比字串結尾，Python 的 $ 在結尾換行前也成立 → 一律 \\Z
  - JS 的 . 不跨 \\r、U+2028、U+2029 → _DOT
  - JS 字串長度、slice、search 都以 UTF-16 碼元計（emoji 算 2），正規式沒有 u 旗標
    也是逐碼元比 → 規則一律在「展開成 UTF-16 碼元」的字串上跑（_u16），輸出再收回（_c16）
  - JS 的 Set／Map 照插入順序 → 用 dict 保序，輸出順序與雲端相同

規則：清單各工地各一份；廠商、人員只能從清單選，作業項目、內容是建議；刪除＝active=0、
改正＝canonical，重算不會讓它們長回來；改正不回頭改舊單；自動錯字合併只在「不在主檔、
與主檔某家只差一字、主管是同一人」時做，現場親手加的（source='manual'）不動。
"""
import logging
import re
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from .db import FormOption, Site, Vendor, WorklogReport, WorklogTrade, WorklogTradeAlias

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# JavaScript 字串語意
# ---------------------------------------------------------------------------
# ECMAScript WhiteSpace＋LineTerminator（\s 與 trim() 共用這一份）
_WS = "\t\n\x0b\x0c\r \xa0  -     　﻿"
_WS_CHARS = ("\t\n\x0b\x0c\r \xa0 " + "".join(chr(c) for c in range(0x2000, 0x200B))
             + "    　﻿")
_S = f"[{_WS}]"
_NS = f"[^{_WS}]"
_DOT = "[^\n\r  ]"
_D = "[0-9]"


def _jstr(x) -> str:
    """JS 的 String(x)。None 對應 null。"""
    if x is None:
        return "null"
    if x is True:
        return "true"
    if x is False:
        return "false"
    if isinstance(x, int):
        return str(x)
    if isinstance(x, float):
        if x != x:
            return "NaN"
        if x in (float("inf"), float("-inf")):
            return "Infinity" if x > 0 else "-Infinity"
        return str(int(x)) if x.is_integer() and abs(x) < 1e21 else repr(x)
    if isinstance(x, (list, tuple)):
        return ",".join("" if e is None else _jstr(e) for e in x)
    return str(x)


def _s(raw) -> str:
    """JS 的 String(raw ?? "")。"""
    return "" if raw is None else _jstr(raw)


def _u16(s: str) -> str:
    """展開成 UTF-16 碼元（BMP 以外拆成代理對），讓長度、切片、正規式都與 JS 相同。"""
    if all(ord(c) < 0x10000 for c in s):
        return s
    out = []
    for c in s:
        o = ord(c)
        if o < 0x10000:
            out.append(c)
        else:
            o -= 0x10000
            out.append(chr(0xD800 + (o >> 10)))
            out.append(chr(0xDC00 + (o & 0x3FF)))
    return "".join(out)


def _c16(s):
    """_u16 的反向：代理對收回成一個字；落單的代理（JS 切片切到一半）換成 U+FFFD，
    與 node-postgres 寫入資料庫時的處理相同。None 原樣回傳。"""
    if s is None or all(ord(c) < 0xD800 or ord(c) > 0xDFFF for c in s):
        return s
    return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def js_len(s: str) -> int:
    """JS 的 s.length（UTF-16 碼元數）。"""
    return len(_u16(s))


def js_trim(s: str) -> str:
    return s.strip(_WS_CHARS)


def js_slice(s: str, start: int, end: int | None = None) -> str:
    """JS 的 s.slice(start, end)，以 UTF-16 碼元計。"""
    return _c16(_u16(s)[start:end])


def js_parse_int(raw) -> int | None:
    """JS 的 parseInt(String(raw), 10)；NaN 回 None。超出 int 範圍的不會是任何 id，也回 None。"""
    m = re.match(f"{_S}*([+-]?)({_D}+)", _s(raw))
    if not m:
        return None
    n = int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
    return n if abs(n) <= 2**31 - 1 else None


def _js_number_id(raw) -> int | None:
    """Number(raw) 當 id 用：非零整數才回傳（0、NaN、小數一律 None）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        n = raw
    else:
        t = js_trim(_s(raw))
        if not re.fullmatch(r"[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?", t):
            return None
        n = float(t)
    if n != n or n in (float("inf"), float("-inf")) or n != int(n) or not n:
        return None
    n = int(n)
    return n if abs(n) <= 2**31 - 1 else None


# ---------------------------------------------------------------------------
# 清理規則（form-options.ts）
# ---------------------------------------------------------------------------
# 欄位：vendor 廠商、trade 職種、person 人員、work_item 作業項目、content 作業內容
OPTION_FIELDS = ["vendor", "trade", "person", "work_item", "content"]

# 回報沒寫廠商時的標記，與地端解析器（collectors/worklog.py）相同。
UNNAMED_VENDOR = "未標示廠商"

# 同工種的不同寫法。worklog_trade_aliases（人工維護）優先於這份。
TRADE_ALIASES = {
    "電工班": "電班", "水工班": "水班", "電銲工": "電焊工", "電銲小工": "電焊小工", "監火工": "監火員",
}

_AREA_PREFIX = re.compile(r"^(住宅|商辦|辦公|[A-Za-z][棟動])(區|棟)?")
_AREA_ONLY = re.compile(r"^(住宅|商辦|辦公)(區|棟)?\Z")
_NOT_A_NAME = re.compile(r"作業主管|勞工|劳工|工人|更正|修正")
# 回報者把工項填在廠商欄。只比整格：「某某模板」「某某鷹架」是正常的廠商名。
_WORK_TERM = re.compile(r"^(鋼承板|續接器鎖接|續接器|輕隔間|連續壁|鋼筋綁紮|模板|鷹架|放樣|粉光|防火批覆|壓送|植釘|地改|未標示廠商)\Z")
# 廠商名後面接的工項或班別：「某某連續壁」「某某移工」。沒有這些字的是另一家
# （「某某鋼鐵」不能拆成某某）。前端 common.js 的 cleanVendor 用同一份。
_WORK_SUFFIX = re.compile(r"鋼承板|續接器|輕隔間|連續壁|電梯井|綁紮|模板|模扳|鷹架|放樣|粉光|防火|壓送|植釘|地改|水電|帷幕|配管|吊裝|泥作|油漆|防水|機電|鋼筋|鋼構|監控|移工|點工|泰工")
# 工項黏在廠商名前面（「放樣某某」）。
_WORK_PREFIX = re.compile(f"^(放樣|測量|泥作|油漆|防水)(?={_NS}{{2}})")
# 公司全名不拆：主檔的「某某模板工程行」就是登記名稱。
_COMPANY_TAIL = re.compile(r"(公司|工程行|企業社?|實業|工業)\Z")

_PARENS = re.compile(r"[（(][^）)]*[）)]")
_HEADCOUNT_TAIL = re.compile(f"{_S}*{_D}+{_S}*[人名工]{_DOT}*\\Z")
_LEAD_PUNCT = re.compile(f"^[{_WS}.。．、,，+＋\\-]+")
_SPLIT_FIRST = re.compile(f"^({_NS}+){_S}+({_DOT}+)\\Z")
_NOT_VENDOR = re.compile(f"{_D}|[A-Za-z]區|區\\Z")


def _clean_vendor16(s: str):
    s = _PARENS.sub(" ", s)                        # 「(含工務)」
    s = _HEADCOUNT_TAIL.sub("", s, count=1)        # 「13人」
    s = _LEAD_PUNCT.sub("", s, count=1)            # 打字時多的標點
    s = _AREA_PREFIX.sub("", s, count=1)           # 「住宅區某某」：棟別寫在廠商前面
    s = js_trim(s)
    m = _SPLIT_FIRST.match(s)
    vendor = m.group(1) if m else s
    work = js_trim(m.group(2)) if m else None
    if _WORK_TERM.search(vendor):                  # 「續接器鎖接 某某」：工項在前；沒寫廠商就只留工項
        if not work:
            return None, vendor
        vendor, work = work, vendor
    pre = _WORK_PREFIX.search(vendor)
    if pre and not work:
        work = pre.group(1)
        vendor = vendor[len(pre.group(1)):]
    if _COMPANY_TAIL.search(vendor):
        cut = -1
    else:                                          # 廠商名至少兩個字
        hit = _WORK_SUFFIX.search(vendor[2:])
        cut = hit.start() if hit else -1
    if cut >= 0:
        work = " ".join(x for x in (vendor[cut + 2:].replace("模扳", "模板", 1), work) if x)
        vendor = vendor[:cut + 2]
    # 含數字或「區」的是工區與工項（1F出土、E區篩土），不是廠商
    if (len(vendor) < 2 or len(vendor) > 8 or _NOT_VENDOR.search(vendor)
            or _AREA_PREFIX.search(vendor) or _NOT_A_NAME.search(s)):
        return None, None
    return vendor, work


def clean_vendor(raw) -> dict:
    """回報廠商欄 → {"vendor": 廠商, "work": 順帶寫在後面的工項}。不像廠商名回 vendor=None。"""
    vendor, work = _clean_vendor16(_u16(_s(raw)))
    return {"vendor": _c16(vendor), "work": _c16(work)}


_PERSON = re.compile(r"^[一-鿿]{2,5}\Z")


def clean_person(raw) -> str | None:
    """人名：2～5 個中文字才收，異體字統一（黄→黃）。"""
    s = js_trim(_u16(_s(raw))).replace("黄", "黃")
    return _c16(s) if _PERSON.search(s) else None


_TRADE_SPLIT = re.compile(r"[、，,；;+＋\n]")
_TRADE_COUNT = re.compile(f"[{_WS}*＊xX×]*{_D}+{_S}*[人名工]?\\Z")
_HAS_DIGIT_STAR = re.compile(r"[0-9]|\*")


def split_trades(raw) -> list[dict]:
    """工種摘要「電班8、水班1」→ [{"name", "counted"}]。counted=False 的多半是作業類別（模板）。"""
    out = []
    for part in _TRADE_SPLIT.split(_u16(_s(raw))):
        p = js_trim(part)
        name = js_trim(_TRADE_COUNT.sub("", p, count=1))
        if 2 <= len(name) <= 10 and not _HAS_DIGIT_STAR.search(name):
            out.append({"name": _c16(name), "counted": name != p})
    return out


_TRADE_LIKE = re.compile(r"[工班]\Z")


def report_vendor(raw, trade_summary) -> dict:
    """回報一列 → 廠商、工項、工種。廠商欄填工項時，廠商常寫在工種欄（兩欄填反）：
    工種欄只有一個沒寫人數、也不像工種的名稱才敢認定。"""
    c = clean_vendor(raw)
    vendor, work = c["vendor"], c["work"]
    parts = split_trades(trade_summary)
    swapped = (not vendor and work and len(parts) == 1 and not parts[0]["counted"]
               and not _WORK_SUFFIX.search(_u16(parts[0]["name"]))
               and not _TRADE_LIKE.search(_u16(parts[0]["name"])))
    if swapped:
        return {"vendor": parts[0]["name"], "work": work, "trade": None}
    return {"vendor": vendor, "work": work,
            "trade": None if trade_summary is None else _jstr(trade_summary)}


_TIDY_NUM = re.compile(f"^[{_D[1:-1]}一二三四五六七八九十]+[.、．)）]{_S}*")
_TIDY_LABEL = re.compile(f"^(工作內容|作業內容|作業項目|施工項目|施作項目)?[:：]{_S}*")
_TIDY_DASH = re.compile(f"^[-－]+{_S}*")
_TIDY_COUNT = re.compile(f"[-－]{_S}*{_D}+{_S}*[人名]\\Z")


def _tidy_task(part: str) -> str:
    """一段施作項目的整理：去掉編號、欄位標籤（「工作內容：」）、開頭的連字號、結尾的人數。"""
    p = js_trim(part)
    p = _TIDY_NUM.sub("", p, count=1)
    p = _TIDY_LABEL.sub("", p, count=1)
    p = _TIDY_DASH.sub("", p, count=1)
    p = _TIDY_COUNT.sub("", p, count=1)
    return js_trim(p)


_TASK_EQUIP = re.compile(f"[*＊×]{_S}*{_D}")
_TASK_PEOPLE = re.compile(f"[：:]{_S}*{_D}*{_S}*人")
_TASK_COUNT = re.compile(f"{_D}+{_S}*[人名]\\Z")
_TASK_WORKER = re.compile(r"點工|作業主管")
_TASK_NUMBER = re.compile(f"^{_D}+\\Z")
_TASK_OTHER_AREA = re.compile(r"^(住宅|商辦|辦公)(區|棟)?[:：]")


def _is_task(p: str) -> bool:
    """是作業內容，不是機具清單（760塔吊*1）、人數行或別棟別家的回報（「商辦棟：某某/工項」）。"""
    if len(p) < 2:
        return False
    if _TASK_EQUIP.search(p) or _TASK_PEOPLE.search(p) or _TASK_COUNT.search(p):
        return False
    if _TASK_WORKER.search(p) or _TASK_NUMBER.search(p):
        return False
    return not _TASK_OTHER_AREA.search(p)


_TASK_SPLIT = re.compile(r"[、，,；;\n]")


def clean_task_text(raw) -> str:
    """施作項目原文 → 帶進表單的作業內容。"""
    parts = (_tidy_task(p) for p in _TASK_SPLIT.split(_u16(_s(raw))))
    return _c16("、".join(p for p in parts if _is_task(p)))


def split_tasks(raw) -> list[str]:
    """施作項目 → 可當選項的片段（太長的是當天敘述，不當選項）。"""
    parts = (_tidy_task(p) for p in _TASK_SPLIT.split(_u16(_s(raw))))
    return [_c16(p) for p in parts if _is_task(p) and len(p) <= 24]


def build_options(rows: list[dict], aliases: dict | None = None, min_content: int = 1) -> list[dict]:
    """來源列 → 去重計數的選項 [{field, value, vendor, n, last_used}]。

    來源列的鍵：vendor 廠商、supervisor 人員、trade_summary、trades（逐工種明細）、
    tasks 作業內容、work_item 表單直接填的作業項目、report_date。
    min_content：作業內容至少出現幾次才收（單次多半是當天敘述）；大於 1 時廠商也篩：
    只出現一次又長的名稱多半是打字或工項，不是廠商。"""
    aliases = aliases or {}
    seen = {clean_vendor(r.get("vendor"))["vendor"] for r in rows}
    opts: dict[tuple, dict] = {}

    def add(field, value, vendor, last):
        o = opts.get((field, value, vendor))
        if o:
            o["n"] += 1
            if last and (not o["last_used"] or last > o["last_used"]):
                o["last_used"] = last
        else:
            opts[(field, value, vendor)] = {"field": field, "value": value, "vendor": vendor,
                                            "n": 1, "last_used": last}

    def trade(t):
        return aliases.get(t) or TRADE_ALIASES.get(t) or t

    for r in rows:
        c = clean_vendor(r.get("vendor"))
        vendor, work = c["vendor"], c["work"]
        parts = split_trades(r.get("trade_summary"))
        # 廠商欄填了工項時，廠商常寫在工種欄（兩欄填反）：只有一個名稱才敢認定
        if (not vendor and work and len(parts) == 1 and not parts[0]["counted"]
                and parts[0]["name"] in seen):
            vendor = parts[0]["name"]
            parts = []
        v = vendor or ""
        rd = r.get("report_date")
        last = js_slice(_jstr(rd), 0, 10) if rd else None
        if vendor:
            add("vendor", vendor, "", last)
        person = clean_person(r.get("supervisor"))
        if person:
            add("person", person, v, last)

        names = [js_trim(_jstr(t)) for t in (r.get("trades") or [])]
        names = [t for t in names if t] + [p["name"] for p in parts]
        for t in dict.fromkeys(trade(t) for t in names):
            add("trade", t, v, last)
        # 沒寫人數的摘要是作業類別（模板、鋼筋綁紮）；廠商欄順帶的工項同理
        works = dict.fromkeys(p["name"] for p in parts if not p["counted"])
        if work:
            works[work] = None
        for w in split_trades(r.get("work_item")):
            works[w["name"]] = None
        for w in works:
            add("work_item", w, v, last)
        for t in dict.fromkeys(split_tasks(r.get("tasks"))):
            add("content", t, v, last)

    content_total: dict[str, int] = {}
    for o in opts.values():
        if o["field"] == "content":
            content_total[o["value"]] = content_total.get(o["value"], 0) + o["n"]
    vendor_names = [o["value"] for o in opts.values() if o["field"] == "vendor"]

    def keep(o):
        if o["field"] == "content":
            # 「某某/工項」是一則回報列好幾家的格式，不是作業內容
            if any(o["value"].startswith(f"{n}/") or o["value"].startswith(f"{n}／")
                   for n in vendor_names):
                return False
            return content_total.get(o["value"], 0) >= min_content
        if o["field"] == "vendor":
            return min_content <= 1 or o["n"] >= 2 or js_len(o["value"]) <= 3
        if o["field"] == "work_item":
            return (not _AREA_ONLY.search(_u16(o["value"])) and o["value"] not in vendor_names
                    and o["value"] != UNNAMED_VENDOR)
        return True

    return [o for o in opts.values() if keep(o)]


def _one_off(a: str, b: str) -> bool:
    """JS：a.length === b.length && [...a].filter((c, i) => c !== b[i]).length === 1
    （長度比碼元、逐字比的是 a 的字元對 b 的碼元，照搬）。"""
    a16, b16 = _u16(a), _u16(b)
    if len(a16) != len(b16):
        return False
    return sum(1 for i, c in enumerate(a) if i >= len(b16) or c != b16[i]) == 1


def vendor_typos(opts: list[dict], master: list[str], renames: list[dict],
                 confirmed: list[str] | None = None) -> list[dict]:
    """廠商主檔對照出的錯字：不在主檔、跟主檔某家只差一個字，而且回報的主管是同一人。
    只差一字不夠：兩個字的名字很容易只差一字卻是不同廠商，所以一定要有同一人佐證。
    現場改過的（renames 有提到）與親手新增的（confirmed）不動，以人為準。"""
    moved = [r for r in renames if r["field"] == "vendor"]
    renamed_away = {r["value"] for r in moved}
    touched = renamed_away | {r["canonical"] for r in moved} | set(confirmed or [])

    def people_of(v):
        return {o["value"] for o in opts if o["field"] == "person" and o["vendor"] == v}

    out = []
    for o in opts:
        if o["field"] != "vendor" or o["value"] in master or o["value"] in touched:
            continue
        people = people_of(o["value"])
        hits = [m for m in master if m not in renamed_away and _one_off(o["value"], m)
                and any(p in people for p in people_of(m))]
        if len(hits) == 1:
            out.append({"field": "vendor", "value": o["value"], "canonical": hits[0]})
    return out


# 人員一格一個人：「王大明/李小華」統計時無法歸到個人。
PERSON_SEPARATOR = re.compile(f"[\\/／、,，;；{_WS}]")


def apply_renames(opts: list[dict], renames: list[dict]) -> list[dict]:
    """套用改正：舊值換成新值，換完同鍵的合併。"""
    to = {(r["field"], r["value"]): r["canonical"] for r in renames}
    vendor_to = {r["value"]: r["canonical"] for r in renames if r["field"] == "vendor"}
    out: dict[tuple, dict] = {}
    for o in opts:
        value = to.get((o["field"], o["value"]))
        value = o["value"] if value is None else value
        vendor = vendor_to.get(o["vendor"])
        vendor = o["vendor"] if vendor is None else vendor
        key = (o["field"], value, vendor)
        hit = out.get(key)
        if hit:
            hit["n"] += o["n"]
            if o["last_used"] and (not hit["last_used"] or o["last_used"] > hit["last_used"]):
                hit["last_used"] = o["last_used"]
        else:
            out[key] = dict(o, value=value, vendor=vendor)
    return list(out.values())


def option_value_error(field, value: str) -> str | None:
    """名單值的驗證，新增與改正共用。回錯誤訊息，沒問題回 None。"""
    if _jstr(field) not in OPTION_FIELDS:
        return "欄位錯誤"
    if not value or js_len(value) > 64:
        return "內容請在 1～64 字以內"
    if field == "person" and PERSON_SEPARATOR.search(_u16(value)):
        return "一格只能填一個人名，請分開新增"
    return None


def attendee_rows(attendees: list[dict] | None) -> list[dict]:
    """協議表的參加人員 → build_options 的來源列（api.mts 的 attendeeRows）。"""
    return [{"vendor": a.get("vendor_name"), "supervisor": a.get("person_name"),
             "trade_summary": a.get("trade"), "work_item": a.get("work_item"),
             "tasks": a.get("work_content")} for a in (attendees or [])]


# ---------------------------------------------------------------------------
# 資料庫
#
# 雲端是 PostgreSQL 的 INSERT ... ON CONFLICT 與 json_to_recordset；這裡一律先讀出
# 該工地的列、在 Python 比對（文字比對與雲端一樣逐字，不受 SQL Server 預設定序的
# 不分大小寫影響），再逐列 update／insert。SQL Server、SQLite 都能跑。
# ---------------------------------------------------------------------------
def site_code_of(db: Session, site_id) -> str | None:
    """工地 id → 工地代碼（出工資料與預設清單用代碼分工地）。parseInt 語意：「12abc」→ 12。"""
    n = js_parse_int(_s(site_id))
    if not n:
        return None
    site = db.get(Site, n)
    return site.code if site else None


def _as_date(v) -> date | None:
    return date.fromisoformat(v) if v else None


def _now() -> datetime:
    return datetime.now()


def refresh_form_options(db: Session, site_code: str) -> int:
    """依近一年出工回報重算某工地的 worklog 選項，回傳選項筆數。

    已移除的（active=False）留著，每晚重算才不會把它加回來；清理規則改變後不再產生的
    舊列刪掉。成功時自行 commit；失敗時 rollback 後拋出（呼叫端請先 commit 出工資料，
    並像雲端一樣包 try：重算失敗不影響出工資料）。"""
    try:
        return _refresh(db, site_code)
    except Exception:
        db.rollback()
        raise


def _refresh(db: Session, code: str) -> int:
    since = date.today() - timedelta(days=365)
    reports = [r for r in db.query(
        WorklogReport.id, WorklogReport.site_code, WorklogReport.vendor, WorklogReport.supervisor,
        WorklogReport.trade_summary, WorklogReport.tasks, WorklogReport.report_date,
    ).filter(WorklogReport.site_code == code, WorklogReport.report_date >= since)
     .order_by(WorklogReport.id) if r.site_code == code]
    trades: dict[int, list[str]] = {}
    for rid, t in (db.query(WorklogTrade.report_id, WorklogTrade.trade)
                   .join(WorklogReport, WorklogReport.id == WorklogTrade.report_id)
                   .filter(WorklogReport.site_code == code, WorklogReport.report_date >= since)
                   .order_by(WorklogTrade.report_id, WorklogTrade.trade)):
        trades.setdefault(rid, []).append(t)
    rows = [{"vendor": r.vendor, "supervisor": r.supervisor, "trade_summary": r.trade_summary,
             "tasks": r.tasks, "report_date": r.report_date.isoformat() if r.report_date else None,
             "trades": trades.get(r.id)} for r in reports]
    aliases = {a.trade: a.trade_group for a in db.query(WorklogTradeAlias)}

    mine = db.query(FormOption).filter(FormOption.site_code == code).order_by(FormOption.id).all()
    mine = [o for o in mine if o.site_code == code]
    renames = [{"field": f, "value": v, "canonical": c} for f, v, c in dict.fromkeys(
        (o.field, o.value, o.canonical) for o in mine if o.canonical is not None)]
    master = [name for (name,) in db.query(Vendor.name).filter(Vendor.active == True)]  # noqa: E712

    # 表單累積的舊寫法（「某某模板」）已拆成廠商＋工項，不再是選項；現場親手加的不動
    learned = [o for o in mine if o.field == "vendor" and o.source == "form" and o.canonical is None]
    for value in dict.fromkeys(o.value for o in learned):
        cleaned = clean_vendor(value)["vendor"]
        if cleaned and cleaned != value:
            for o in learned:
                if o.value == value:
                    db.delete(o)
    built = build_options(rows, aliases, 2)
    # 被併掉後現場又親手加回來的不是錯字，不能每晚再併一次
    confirmed = list(dict.fromkeys(o.value for o in mine if o.field == "vendor"
                                   and o.source == "manual" and o.active))
    typos = vendor_typos(built, master, renames, confirmed)
    fresh = apply_renames(built, renames + typos)

    # 只刪「新清單沒有的」（而且只刪還在清單上的），其餘 upsert
    keys = {(f["field"], f["value"], f["vendor"]) for f in fresh}
    existing = {}
    for o in mine:
        if o.source != "worklog":
            continue
        if o.active and (o.field, o.value, o.vendor) not in keys:
            db.delete(o)
        else:
            existing[(o.field, o.value, o.vendor)] = o
    db.flush()                       # 先刪後插：同一鍵（錯字列）刪掉再建，要分兩次送出
    now = _now()
    for f in fresh:
        o = existing.get((f["field"], f["value"], f["vendor"]))
        if o:
            o.n, o.last_used, o.updated_at = f["n"], _as_date(f["last_used"]), now
        else:
            db.add(FormOption(site_code=code, field=f["field"], value=f["value"], vendor=f["vendor"],
                              source="worklog", n=f["n"], last_used=_as_date(f["last_used"]),
                              active=True, updated_at=now))
    # 錯字記成「已改正」，跟現場按 ✎ 同一種紀錄：LINE 帶入也會換名，現場可再改回來
    for t in typos:
        o = existing.get(("vendor", t["value"], ""))
        if o:
            o.active, o.canonical, o.updated_at = False, t["canonical"], now
        else:
            o = FormOption(site_code=code, field="vendor", value=t["value"], vendor="",
                           source="worklog", n=0, active=False, canonical=t["canonical"],
                           updated_at=now)
            db.add(o)
            existing[("vendor", t["value"], "")] = o
    db.commit()
    return len(fresh)


def learn_form_options(db: Session, site_code: str, rows: list[dict]) -> None:
    """表單送出時累加使用次數：清單會跟著現場實際填的內容長。不 commit。"""
    opts = build_options(rows)
    if not opts:
        return
    today = date.today()
    values = list({o["value"] for o in opts})
    have = {}
    for i in range(0, len(values), 500):         # SQL Server 一句最多 2100 個參數
        for o in db.query(FormOption).filter(FormOption.site_code == site_code,
                                             FormOption.source == "form",
                                             FormOption.value.in_(values[i:i + 500])):
            if o.site_code == site_code:
                have[(o.field, o.value, o.vendor)] = o
    now = _now()
    for x in opts:
        o = have.get((x["field"], x["value"], x["vendor"]))
        if o:
            o.n, o.last_used, o.updated_at = o.n + x["n"], today, now
        else:
            db.add(FormOption(site_code=site_code, field=x["field"], value=x["value"],
                              vendor=x["vendor"], source="form", n=x["n"], last_used=today,
                              active=True, updated_at=now))


def learn_from_form(db: Session, site_id, rows: list[dict], findings: list[dict] | None = None) -> None:
    """現場實際填的內容累積進預設清單（api.mts 的 learnFromForm）。

    rows：來源列（巡檢單傳 [{"vendor": 廠商名}]，協議表傳 attendee_rows(attendees)）；
    findings：缺失（取 vendor_id 對應的廠商名與 responsible_person）。
    請在單據 commit 之後呼叫。在 SAVEPOINT 裡寫、成功就 commit；學不成只記 log、
    不拋例外，也不會動到呼叫端尚未送出的變更——學不成不該讓已存好的單據送出失敗。"""
    try:
        with db.begin_nested():
            code = site_code_of(db, site_id)
            if not code:
                return
            findings = findings or []
            ids = list(dict.fromkeys(i for i in (_js_number_id(f.get("vendor_id")) for f in findings) if i))
            names = ({v.id: v.name for v in db.query(Vendor).filter(Vendor.id.in_(ids))}
                     if ids else {})
            learn_form_options(db, code, list(rows or []) + [{
                "vendor": names.get(_js_number_id(f.get("vendor_id"))),
                "supervisor": f.get("responsible_person"),
            } for f in findings])
        db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning("[form-options] 累積失敗：%s", e)
        print(f"[form-options] 累積失敗：{e}")


def option_lists(db: Session, code: str) -> dict:
    """某工地的完整清單＋改正對照（舊值→新值，今日名單帶入時用）＋每家廠商常見人員。"""
    out: dict = {f: [] for f in OPTION_FIELDS}
    rows = [o for o in db.query(FormOption.site_code, FormOption.field, FormOption.value,
                                FormOption.vendor, FormOption.n, FormOption.last_used,
                                FormOption.active, FormOption.canonical)
            .filter(FormOption.site_code == code).order_by(FormOption.id) if o.site_code == code]
    groups: dict[tuple, dict] = {}
    for o in rows:
        g = groups.setdefault((o.field, o.value), {"active": True, "n": 0, "last": None, "vendors": set()})
        g["active"] = g["active"] and bool(o.active)
        g["n"] += o.n or 0
        if o.last_used and (g["last"] is None or o.last_used > g["last"]):
            g["last"] = o.last_used
        if o.vendor != "":
            g["vendors"].add(o.vendor)
    # 排序：次數多的在前、最近用過的在前（沒用過的最後）、再依名稱
    listed = sorted(((k, g) for k, g in groups.items() if g["active"]),
                    key=lambda kg: (-kg[1]["n"], -(kg[1]["last"].toordinal() if kg[1]["last"] else 0),
                                    kg[0][1]))
    for (field, value), g in listed:
        if field in out:
            out[field].append({"value": value, "n": g["n"], "vendors": sorted(g["vendors"])})
    renames: dict[str, dict] = {}
    for o in rows:
        if o.canonical is not None:
            renames.setdefault(o.field, {})[o.value] = o.canonical
    out["renames"] = renames
    # 每家廠商最常出現的人員：LINE 當天沒寫主管時預帶。清單的 n 是跨廠商合計，不能拿來比
    people = {o["value"] for o in out["person"]}
    by_vendor: dict[tuple, int] = {}
    for o in rows:
        if o.field == "person" and o.vendor != "" and o.active:
            by_vendor[(o.vendor, o.value)] = by_vendor.get((o.vendor, o.value), 0) + (o.n or 0)
    usual: dict[str, str] = {}
    for (vendor, value), _n in sorted(by_vendor.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0][1])):
        if value in people and vendor not in usual:
            usual[vendor] = value
    out["vendor_person"] = usual
    return out
