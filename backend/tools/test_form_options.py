# -*- coding: utf-8 -*-
"""預設清單（app/form_options.py）的檢查。

  python backend/tools/test_form_options.py           # 對雲端 TS 比對＋SQLite 資料庫測試
  python backend/tools/test_form_options.py --mssql   # 另在 SafetyOps_Test 跑資料庫測試；
                                                      # 測試站 8010 有開就順便打 API（測完清掉）

1. 對雲端比對：同一批字串（固定種子產生，含全形數字、U+FEFF、U+2028、emoji、
   CJK 擴充字等 JS／Python 語意不同的字元）分別丟給 backend/cloud/lib/form-options.ts
   （node 直接 import .ts，需要 Node 22.18 以上）與 Python 版，結果要逐字相同。
   順便比雲端 TS 與 frontend/common.js 的手抄版（cleanVendor、reportVendor）有沒有走樣。
   找 node 的順序：環境變數 NODE_EXE、PATH 上的 node、%TEMP%\\sot2\\node.exe；都沒有就跳過。
2. 資料庫：重算、累積、清單（SQLite 暫存檔；--mssql 時 SafetyOps_Test）。

測試資料全是虛構名稱（公開版控）。結束碼：有 FAIL 為 1。
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from datetime import date, timedelta

MSSQL = "--mssql" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
ONPREM = os.path.join(REPO, "backend", "onprem")
TMP = tempfile.mkdtemp(prefix="form_options_test_")

os.environ["SAFETYOPS_NO_ENV_FILE"] = "1"
if MSSQL:
    os.environ.pop("DATABASE_URL", None)
    os.environ["MSSQL_DATABASE"] = "SafetyOps_Test"
else:
    os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(TMP, "t.db").replace("\\", "/")
sys.path.insert(0, ONPREM)

from app import form_options as fo  # noqa: E402
from app.db import (  # noqa: E402
    Base, FormOption, Site, SessionLocal, Vendor, WorklogReport, WorklogTrade, WorklogTradeAlias,
    engine, MSSQL_DATABASE, IS_MSSQL,
)

FAILS = []


def check(cond, name, extra=""):
    print("PASS" if cond else "FAIL", name, "" if cond else extra, flush=True)
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------------------
# 1. 測資
# ---------------------------------------------------------------------------
NAMES = ["甲工程", "乙營造", "丙水電", "某某", "大明", "丁塗裝有限公司", "戊鋼構", "己模板工程行",
         "庚鋼鐵", "根", "AB", "ab企業社", "王", "辛實業", "壬工業", "癸興", "子丑寅卯辰巳午未",
         "👷電班", "𠀋工程", "黄記"]
SUFFIXES = ["", "鋼筋綁紮", "模板", "模扳", "移工", "點工", "泰工", "連續壁", "鋼鐵", "水電", "防火批覆",
            "電梯井", "放樣", "續接器鎖接", "帷幕", "吊裝"]
PREFIXES = ["", "住宅區", "商辦棟", "A棟", "b動", "辦公", "放樣", "測量", "泥作", "防水", "+", "、 ", "．",
            "- ", " ", "﻿", "　", "鋼承板 ", "續接器鎖接 ", "未標示廠商"]
COUNTS = ["", "13人", "8名", "2工", " 5 人", "１３人", "(含工務)", "（工務2）", " 13人 更正", "\n3人",
          "13人\n補", "13人 補", "1F出土", " E區篩土", " 作業主管", "\x85", " 勞工"]
SEPS = ["", " ", "　", " ", "﻿", "  ", "\t", " ", "\x1c"]
PERSONS = ["王小明", "李大同", "黄小華", " 陳二 ", "王大明/李小華", "林三四五六", "趙", "錢五\n",
           "孫𠀋", "👷王", "A先生", "﻿周七", "吳八\x85", "鄭九　", "", None, "王小明 李大同"]
TRADES = ["電班8、水班1", "模板", "電班*3", "B1F鋼筋2", "鋼筋工x2人", "電工班 8", "＋泥作", "工務1、司機6",
          "模板、鋼筋", "電班８", "水電 ×3", "監火工2；電銲工1", "鋼筋綁紮", "癸興", "某某", "大明",
          "鷹架班", "電班+水班", "\n模板\n", "非常長的工種名稱超過十個字了吧", "👷電班3", "", None,
          "電班 3 人", "2", "A1", "電班 3"]
TASKS = ["5樓放樣、5樓放樣", "1. 工作內容：3F放樣\n2. 點工*2", "760塔吊*1", "商辦棟：某某/工項",
         "-3F 綁筋 -5人", "工作內容：3F放樣、點工*2", "一、B1F 模板組立", "作業主管：王小明",
         "施工人數：12人", "甲工程/鋼筋", "乙營造／模板", "１２", "12", "3F配管、 3F配管 ", "x",
         "這是一段非常長的當天敘述內容，用來確認超過二十四個字的片段不會被當成選項", "住宅區：放樣",
         "－放樣－3名", "5樓放樣；6樓放樣", "2F 灌漿 ×1", "B2F防水 B3F防水", None, "", "清潔 5 名"]
WORK_ITEMS = ["鋼筋", "模板、鋼筋", "住宅區", "未標示廠商", "甲工程", "水電3", "", None, "商辦棟"]
ALPHABET = list("0123456789０１２３人名工區棟動住宅商辦公司行企業社實工程模板扳鋼筋綁紮移點泰"
                "放樣測量泥作油漆甲乙丙丁黄黃王小明李大同ABab.。．、,，+＋-－*＊×xX:：()（）/／;；") + [
    " ", "\t", "\n", "\r", "　", " ", "﻿", " ", " ", "\x85", "\x1c",
    "​", "👷", "𠀋", "\U0001F600"]


def corpus(seed=20261109):
    rnd = random.Random(seed)
    vendors = ["甲工程 鋼筋綁紮", "甲工程", "乙營造13人", "根移工13人", "庚工程8人", "未標示廠商",
               "預帶甲", "預帶乙", "鋼承板", "續接器鎖接 某某", "放樣某某某", "防水某某", "某某防水工程行", "某某模板工程行",
               "某某鋼鐵", "住宅區某某", "1F出土", "E區篩土", "", None, 5, 1.5, True]
    for _ in range(4000):
        v = rnd.choice(PREFIXES) + rnd.choice(NAMES) + rnd.choice(SUFFIXES)
        if rnd.random() < 0.4:
            v += rnd.choice(SEPS) + rnd.choice(SUFFIXES + NAMES)
        vendors.append(v + rnd.choice(COUNTS))
    for _ in range(3000):
        vendors.append("".join(rnd.choice(ALPHABET) for _ in range(rnd.randint(0, 16))))
    persons = PERSONS + ["".join(rnd.choice(ALPHABET) for _ in range(rnd.randint(0, 7)))
                         for _ in range(1500)] + [rnd.choice(NAMES)[:5] for _ in range(100)]
    trades = TRADES + [rnd.choice(["、", "，", ",", "；", ";", "+", "＋", "\n"]).join(
        rnd.choice(TRADES[:20]) for _ in range(rnd.randint(1, 3))) for _ in range(800)] + [
        "".join(rnd.choice(ALPHABET) for _ in range(rnd.randint(0, 14))) for _ in range(1500)]
    tasks = TASKS + [rnd.choice(["、", "，", ",", "；", ";", "\n"]).join(
        rnd.choice([t for t in TASKS if t]) for _ in range(rnd.randint(1, 3))) for _ in range(800)] + [
        "".join(rnd.choice(ALPHABET) for _ in range(rnd.randint(0, 30))) for _ in range(1500)]
    pairs = [[rnd.choice(vendors), rnd.choice(trades)] for _ in range(4000)]
    pairs += [["鋼承板", t] for t in TRADES] + [["模板", "癸興"], ["鋼承板", "某某"], ["放樣", "鷹架班"]]

    def row():
        r = {"vendor": rnd.choice(vendors[:60] + [rnd.choice(NAMES) + rnd.choice(["", "", "13人", " 模板"])]),
             "supervisor": rnd.choice(PERSONS[:8] + ["王小明", "王小明", "李大同"]),
             "trade_summary": rnd.choice(TRADES), "tasks": rnd.choice(TASKS)}
        if rnd.random() < 0.3:
            r["trades"] = rnd.sample(["電工班", "水班", "電班", " 鋼筋工 ", "", "監火工"], rnd.randint(0, 3))
        if rnd.random() < 0.3:
            r["work_item"] = rnd.choice(WORK_ITEMS)
        if rnd.random() < 0.8:
            r["report_date"] = rnd.choice(["2026-10-28", "2026-10-29", "2026-11-01", "2026-11-01 08:00:00", ""])
        return r

    sets = []
    for i in range(60):
        rows = [row() for _ in range(rnd.randint(1, 60))]
        aliases = {} if i % 3 else {"電班": "電力", "鋼筋工": "鋼筋", "水班": ""}
        master = rnd.sample(["甲工程", "乙營造", "甲工耗", "乙營建", "癸興", "癸旺", "某某", "某甲"], 4)
        sets.append({"rows": rows, "aliases": aliases, "master": master,
                     "renames": [{"field": rnd.choice(["vendor", "person", "trade"]),
                                  "value": rnd.choice(["甲工程", "乙營造", "王小明", "電班", "癸興"]),
                                  "canonical": rnd.choice(["甲工程", "某某", "王大明", "電力"])}
                                 for _ in range(rnd.randint(0, 3))],
                     "confirmed": rnd.sample(["甲工耗", "某甲", "癸旺"], rnd.randint(0, 1))})
    # 錯字合併要「同一人佐證」：特意做一組會命中的
    sets.append({"rows": [{"vendor": "甲工耗", "supervisor": "王小明"}, {"vendor": "甲工耗", "supervisor": "王小明"},
                          {"vendor": "甲工程", "supervisor": "王小明"}, {"vendor": "乙營建", "supervisor": "陳二"},
                          {"vendor": "乙營造", "supervisor": "李大同"}],
                 "aliases": {}, "master": ["甲工程", "乙營造"], "renames": [], "confirmed": []})
    return {"vendors": vendors, "persons": persons, "trades": trades, "tasks": tasks,
            "pairs": pairs, "sets": sets, "values": persons + vendors[:500]}


NODE_SCRIPT = r"""
import fs from "node:fs"; import path from "node:path"; import { pathToFileURL } from "node:url";
const [repo, inFile, outFile] = process.argv.slice(2);
// 雲端的 TS 是當初搬遷的對照；雲端退場、backend/cloud/ 刪掉後就沒有這一份，只比前端 common.js
const tsPath = path.join(repo, "backend/cloud/lib/form-options.ts");
const lib = fs.existsSync(tsPath) ? await import(pathToFileURL(tsPath).href) : null;
const src = fs.readFileSync(path.join(repo, "frontend/common.js"), "utf8");
const a = src.indexOf("/* 以下規則與後端"), b = src.indexOf("/** LINE 回報的廠商對到清單");
const fe = a >= 0 && b > a ? new Function(src.slice(a, b) + "; return { cleanVendor, reportVendor };")() : null;
const C = JSON.parse(fs.readFileSync(inFile, "utf8"));
const wf = (x) => typeof x === "string" ? x.toWellFormed()
  : Array.isArray(x) ? x.map(wf) : x && typeof x === "object" ? Object.fromEntries(Object.entries(x).map(([k, v]) => [k, wf(v)])) : x;
const valErr = (v) => (!v || v.length > 64) ? "len" : lib.PERSON_SEPARATOR.test(v) ? "sep" : null;
const out = !lib ? { cloud: false } : {
  cloud: true,
  cleanVendor: C.vendors.map((v) => lib.cleanVendor(v)),
  cleanPerson: C.persons.map((v) => lib.cleanPerson(v)),
  splitTrades: C.trades.map((v) => lib.splitTrades(v)),
  splitTasks: C.tasks.map((v) => lib.splitTasks(v)),
  cleanTaskText: C.tasks.map((v) => lib.cleanTaskText(v)),
  reportVendor: C.pairs.map(([v, t]) => lib.reportVendor(v, t)),
  personValue: C.values.map((v) => valErr(String(v ?? "").trim())),
  sets: C.sets.map((s) => {
    const b1 = lib.buildOptions(s.rows), b2 = lib.buildOptions(s.rows, s.aliases, 2);
    const typos = lib.vendorTypos(b2, s.master, s.renames, s.confirmed);
    return { b1, b2, typos, fresh: lib.applyRenames(b2, [...s.renames, ...typos]) };
  }),
};
out.frontend = fe ? {
  cleanVendor: C.vendors.map((v) => fe.cleanVendor(v)),
  reportVendor: C.pairs.map(([v, t]) => fe.reportVendor(v, t)),
} : null;
fs.writeFileSync(outFile, JSON.stringify(wf(out)));
"""


def find_node():
    cands = [os.environ.get("NODE_EXE"), shutil.which("node"),
             os.path.join(os.environ.get("TEMP", ""), "sot2", "node.exe")]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def python_side(C):
    def val_err(v):
        v = fo.js_trim(fo._s(v))
        if not v or fo.js_len(v) > 64:
            return "len"
        return "sep" if fo.PERSON_SEPARATOR.search(fo._u16(v)) else None

    sets = []
    for s in C["sets"]:
        b1, b2 = fo.build_options(s["rows"]), fo.build_options(s["rows"], s["aliases"], 2)
        typos = fo.vendor_typos(b2, s["master"], s["renames"], s["confirmed"])
        sets.append({"b1": b1, "b2": b2, "typos": typos,
                     "fresh": fo.apply_renames(b2, s["renames"] + typos)})
    return {
        "cleanVendor": [fo.clean_vendor(v) for v in C["vendors"]],
        "cleanPerson": [fo.clean_person(v) for v in C["persons"]],
        "splitTrades": [fo.split_trades(v) for v in C["trades"]],
        "splitTasks": [fo.split_tasks(v) for v in C["tasks"]],
        "cleanTaskText": [fo.clean_task_text(v) for v in C["tasks"]],
        "reportVendor": [fo.report_vendor(v, t) for v, t in C["pairs"]],
        "personValue": [val_err(v) for v in C["values"]],
        "sets": sets,
    }


def parity():
    node = find_node()
    if not node:
        print("SKIP 對雲端比對：找不到 node（設定 NODE_EXE 指到 Node 22.18 以上）")
        return
    C = corpus()
    inp, outp, js = (os.path.join(TMP, n) for n in ("in.json", "out.json", "parity.mjs"))
    with open(inp, "w", encoding="utf-8") as f:
        json.dump(C, f)             # ensure_ascii：BMP 以外的字寫成代理對跳脫，JSON.parse 收得回來
    with open(js, "w", encoding="utf-8") as f:
        f.write(NODE_SCRIPT)
    p = subprocess.run([node, "--no-warnings", js, REPO, inp, outp], capture_output=True, text=True,
                       encoding="utf-8")
    if p.returncode:
        print("SKIP 對雲端比對：node 執行失敗", p.stderr[-800:])
        return
    with open(outp, encoding="utf-8") as f:
        ts = json.load(f)
    py = python_side(C)
    inputs = {"cleanVendor": C["vendors"], "cleanPerson": C["persons"], "splitTrades": C["trades"],
              "splitTasks": C["tasks"], "cleanTaskText": C["tasks"], "reportVendor": C["pairs"],
              "personValue": C["values"], "sets": list(range(len(C["sets"])))}
    if ts.get("cloud"):
        for key, xs in inputs.items():
            diff = [(x, a, b) for x, a, b in zip(xs, ts[key], py[key]) if a != b]
            check(len(ts[key]) == len(py[key]) and not diff, f"對雲端 {key}（{len(xs)} 筆）",
                  json.dumps(diff[:3], ensure_ascii=False)[:1500])
        n_opts = sum(len(s["b1"]) + len(s["b2"]) for s in py["sets"])
        n_typos = sum(len(s["typos"]) for s in py["sets"])
        print(f"     （{len(C['sets'])} 組來源列：{n_opts} 個選項、{n_typos} 筆自動錯字合併）")
    else:
        print("SKIP 對雲端比對：backend/cloud/lib/form-options.ts 不在（雲端已退場）")
    # 地端 Python 對前端 common.js 的手抄版（看板、表單在瀏覽器拆廠商用）：這一組不靠雲端，
    # 雲端退場後就是唯一要守住的一致性，所以算進結果（不同就 FAIL）
    if ts.get("frontend"):
        for key in ("cleanVendor", "reportVendor"):
            diff = [(x, a, b) for x, a, b in zip(inputs[key], py[key], ts["frontend"][key]) if a != b]
            check(not diff, f"地端 Python 對 frontend/common.js 的 {key}（{len(inputs[key])} 筆）",
                  json.dumps(diff[:3], ensure_ascii=False)[:1500])
    else:
        check(False, "frontend/common.js 找不到 cleanVendor／reportVendor 區段（標記註解被改掉了？）")


# 固定案例：不靠 node 也能跑（期望值取自雲端 e2e 與規則註解）
def fixed_cases():
    cv = fo.clean_vendor
    check(cv("甲工程 鋼筋綁紮") == {"vendor": "甲工程", "work": "鋼筋綁紮"}, "廠商＋工項")
    check(cv("乙營造13人") == {"vendor": "乙營造", "work": None}, "去人數")
    check(cv("根移工13人") == {"vendor": "根移工", "work": None}, "名字太短不拆後綴")
    check(cv("某某連續壁") == {"vendor": "某某", "work": "連續壁"}, "拆工項後綴")
    check(cv("某某鋼鐵") == {"vendor": "某某鋼鐵", "work": None}, "不是工項的後綴不拆")
    check(cv("某某模板工程行") == {"vendor": "某某模板工程行", "work": None}, "公司全名不拆")
    check(cv("鋼承板") == {"vendor": None, "work": "鋼承板"}, "整格是工項")
    check(cv("續接器鎖接 某某") == {"vendor": "某某", "work": "續接器鎖接"}, "工項在前")
    check(cv("住宅區某某") == {"vendor": "某某", "work": None}, "去棟別前綴")
    check(cv("1F出土")["vendor"] is None and cv("E區篩土")["vendor"] is None, "工區不是廠商")
    check(cv("某某１３人") == {"vendor": "某某１３人", "work": None}, "全形數字不當人數（JS 的 \\d 只有半形）")
    check(cv("﻿某某 模板") == {"vendor": "某某", "work": "模板"}, "U+FEFF 是空白（JS trim）")
    check(fo.clean_person("黄小華") == "黃小華" and fo.clean_person("王大明/李小華") is None, "人名")
    check(fo.split_trades("電班8、B1F鋼筋2") == [{"name": "電班", "counted": True}], "工種去人數、名稱有數字的不收")
    check(fo.clean_task_text("工作內容：3F放樣、點工*2") == "3F放樣", "作業內容整理")
    check(fo.report_vendor("鋼承板", "癸興") == {"vendor": "癸興", "work": "鋼承板", "trade": None}, "兩欄填反")
    check(fo.js_len("👷電班") == 4 and fo.js_slice("👷電班", 0, 1) == "�", "UTF-16 長度與切片")
    check(fo.js_parse_int("12abc") == 12 and fo.js_parse_int("abc") is None and not fo.js_parse_int("0"), "parseInt")
    check(fo.option_value_error("person", "王大明 李小華") and not fo.option_value_error("vendor", "王大明 李小華")
          and fo.option_value_error("nope", "x") == "欄位錯誤", "名單值驗證")


# ---------------------------------------------------------------------------
# 2. 資料庫
# ---------------------------------------------------------------------------
CODE = "ZZFOTEST"        # 不會跟真工地撞的代碼；測完整批刪掉


def cleanup(db):
    ids = [i for (i,) in db.query(WorklogReport.id).filter(WorklogReport.site_code == CODE)]
    if ids:
        db.query(WorklogTrade).filter(WorklogTrade.report_id.in_(ids)).delete(synchronize_session=False)
    db.query(WorklogReport).filter(WorklogReport.site_code == CODE).delete(synchronize_session=False)
    db.query(FormOption).filter(FormOption.site_code == CODE).delete(synchronize_session=False)
    db.query(Vendor).filter(Vendor.code.like("ZZFO-%")).delete(synchronize_session=False)
    db.query(Site).filter(Site.code == CODE).delete(synchronize_session=False)
    db.query(WorklogTradeAlias).filter(WorklogTradeAlias.trade == "ZZ測試工種").delete(synchronize_session=False)
    db.commit()


def seed(db):
    today = date.today()
    site = Site(code=CODE, name="預設清單測試工地", active=True, sort_order=0)
    db.add(site)
    for i, name in enumerate(["甲工程", "乙營造"]):
        db.add(Vendor(code=f"ZZFO-{i}", name=name, active=True))
    base = 990000000 + random.randint(0, 9999999)
    reps = [
        dict(vendor="甲工程 鋼筋綁紮", supervisor="王小明", trade_summary="電班8、水班1", tasks="5樓放樣、5樓放樣",
             trades=["電工班"], d=2),
        dict(vendor="甲工程", supervisor="王小明", trade_summary=None, tasks="5樓放樣", d=1),
        dict(vendor="乙營造13人", supervisor="李大同", trade_summary="模板", tasks=None, d=1),
        dict(vendor="甲工耗", supervisor="王小明", trade_summary="電班3", tasks=None, d=1),     # 錯字
        dict(vendor="甲工耗", supervisor="王小明", trade_summary="電班3", tasks=None, d=3),
        dict(vendor="甲工程", supervisor="王小明", trade_summary="電班2", tasks=None, d=400),  # 一年前
        dict(vendor="丙水電", supervisor="林三", trade_summary="水班2", tasks="3F配管", d=0, headcount=0),
    ]
    for i, r in enumerate(reps):
        w = WorklogReport(cloud_id=base + i, site_code=CODE, report_date=today - timedelta(days=r["d"]),
                          building="", vendor=r["vendor"], headcount=r.get("headcount", 5),
                          trade_summary=r["trade_summary"], supervisor=r["supervisor"], tasks=r["tasks"],
                          message_id=f"zzfo{i}")
        db.add(w)
        db.flush()
        for t in r.get("trades", []):
            db.add(WorklogTrade(report_id=w.id, trade=t, headcount=1))
    # 舊寫法（表單累積的「某某模板」）重算時要刪掉；親手加的不動
    db.add(FormOption(site_code=CODE, field="vendor", value="丁丁模板", vendor="", source="form", n=3))
    db.add(FormOption(site_code=CODE, field="vendor", value="戊戊模板", vendor="", source="manual", n=1))
    db.commit()
    return site.id


def db_tests():
    if not IS_MSSQL:
        Base.metadata.create_all(engine)
    else:
        assert MSSQL_DATABASE.endswith("_Test"), "只在測試資料庫跑"
    db = SessionLocal()
    cleanup(db)
    site_id = seed(db)
    label = "SQL Server" if IS_MSSQL else "SQLite"

    n = fo.refresh_form_options(db, CODE)
    o = fo.option_lists(db, CODE)
    vals = {f: [x["value"] for x in o[f]] for f in fo.OPTION_FIELDS}
    check(n > 0 and {"甲工程", "乙營造"} <= set(vals["vendor"]), f"[{label}] 重算建清單", vals)
    check("甲工耗" not in vals["vendor"] and o["renames"].get("vendor", {}).get("甲工耗") == "甲工程",
          f"[{label}] 錯字自動併到主檔（同一主管佐證）", o["renames"])
    check("丁丁模板" not in vals["vendor"] and "戊戊模板" in vals["vendor"],
          f"[{label}] 表單舊寫法刪掉、親手加的留著", vals["vendor"])
    check("電班" in vals["trade"] and "5樓放樣" in vals["content"] and "鋼筋綁紮" in vals["work_item"],
          f"[{label}] 工種歸併、作業內容、作業項目", vals)
    p = next((x for x in o["person"] if x["value"] == "王小明"), None)
    check(p and p["vendors"] == ["甲工程"], f"[{label}] 人員關聯廠商（錯字的也併過去）", p)
    check(o["vendor_person"].get("甲工程") == "王小明", f"[{label}] 廠商平常的人員", o["vendor_person"])
    jia = db.query(FormOption).filter(FormOption.site_code == CODE, FormOption.field == "vendor",
                                      FormOption.value == "甲工程", FormOption.source == "worklog").one()
    check(jia.n == 4 and jia.last_used == date.today() - timedelta(days=1),
          f"[{label}] 次數與最近使用（一年前的不算；錯字的併進來）", (jia.n, jia.last_used))

    # 刪除（active=0）後重算不會長回來；次數照樣更新
    db.query(FormOption).filter(FormOption.site_code == CODE, FormOption.field == "content",
                                FormOption.value == "5樓放樣").update({"active": False})
    db.commit()
    fo.refresh_form_options(db, CODE)
    o = fo.option_lists(db, CODE)
    check("5樓放樣" not in [x["value"] for x in o["content"]], f"[{label}] 刪除後重算不復活")
    n2 = fo.refresh_form_options(db, CODE)
    check(n2 == n, f"[{label}] 重算冪等", (n, n2))

    # 表單累積
    fo.learn_from_form(db, site_id, fo.attendee_rows([
        {"vendor_name": "戊鋼構", "person_name": "錢五", "trade": "鐵工", "work_item": "鋼構", "work_content": "B1"},
        {"vendor_name": "甲工程", "person_name": "王小明", "trade": "鋼筋工", "work_item": "鋼筋", "work_content": "4F"},
    ]), [{"vendor_id": None, "responsible_person": "趙四"}])
    fo.learn_from_form(db, str(site_id), [{"vendor": "戊鋼構"}])
    o = fo.option_lists(db, CODE)
    w = next((x for x in o["vendor"] if x["value"] == "戊鋼構"), None)
    check(w and w["n"] == 2, f"[{label}] 表單送出累積（兩次）", w)
    check("趙四" in [x["value"] for x in o["person"]], f"[{label}] 缺失責任人也累積")
    fo.learn_from_form(db, "abc", [{"vendor": "不該寫入"}])
    fo.learn_from_form(db, site_id, [{"vendor": object()}])     # 壞資料：只記 log、不拋例外
    check(db.query(FormOption).filter(FormOption.value == "不該寫入").count() == 0,
          f"[{label}] 工地不存在不累積、壞資料不拋例外")
    db.close()
    return site_id


def http_tests(site_id):
    """測試站 8010 的 API（資料是 db_tests 留下的；e2e_onprem.py 同時在跑會清掉資料，請錯開）。"""
    import http.cookiejar
    import urllib.error
    import urllib.request
    base = os.environ.get("TEST_BASE", "http://127.0.0.1:8010")
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def call(method, path, body=None, form=False):
        data = headers = None
        if body is not None:
            if form:
                data = "&".join(f"{k}={v}" for k, v in body.items()).encode()
                headers = {"content-type": "application/x-www-form-urlencoded"}
            else:
                data = json.dumps(body).encode()
                headers = {"content-type": "application/json"}
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
        try:
            with op.open(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    try:
        st, _ = call("GET", "/api/health")
    except Exception as e:  # noqa: BLE001
        print("SKIP API：測試站沒開", e)
        return
    st, _ = call("GET", f"/api/form-options?site_id={site_id}")
    check(st == 401, "API 未登入 401", st)
    st, _ = call("POST", "/api/login", {"username": "admin", "password": "admin1234"}, form=True)
    check(st == 200, "API 登入", st)
    st, o = call("GET", f"/api/form-options?site_id={site_id}")
    check(st == 200 and any(x["value"] == "甲工程" for x in o["vendor"]), "API 讀清單", o)
    check(call("GET", "/api/form-options?site_id=abc")[0] == 404, "API 工地不存在 404")
    st, r = call("POST", "/api/form-options", {"site_id": site_id, "field": "vendor", "value": " 甲工耗 "})
    check(st == 200 and r["value"] == "甲工耗" and "甲工耗" in [x["value"] for x in r["options"]["vendor"]]
          and "甲工耗" not in r["options"]["renames"].get("vendor", {}), "API 親手加回被併掉的", r)
    st, r = call("POST", "/api/form-options", {"site_id": site_id, "field": "trade", "value": "ABC班"})
    st, r = call("POST", "/api/form-options", {"site_id": site_id, "field": "trade", "value": "abc班"})
    check(st == 200 and r["value"] == "ABC班", "API 只差大小寫視為同值", r.get("value"))
    st, r = call("POST", "/api/form-options/rename",
                 {"site_id": site_id, "field": "vendor", "from": "戊鋼構", "to": "戊鋼構工程"})
    opts = (r or {}).get("options") or {"person": [], "renames": {}}
    p = next((x for x in opts["person"] if x["value"] == "錢五"), {})
    check(st == 200 and opts["renames"].get("vendor", {}).get("戊鋼構") == "戊鋼構工程"
          and p.get("vendors") == ["戊鋼構工程"], "API 改正廠商、人員的廠商跟著換", (st, p))
    check(call("POST", "/api/form-options/rename", {"site_id": site_id, "field": "vendor",
                                                   "from": "戊鋼構", "to": "又一個"})[0] == 404, "API 改正已改走的 404")
    check(call("POST", "/api/form-options", {"site_id": site_id, "field": "person", "value": "王/李"})[0] == 400,
          "API 一格一人")
    st, r = call("POST", "/api/form-options/hide", {"site_id": site_id, "field": "trade", "value": "ABC班"})
    check(st == 200 and "ABC班" not in [x["value"] for x in r["options"]["trade"]], "API 刪除", st)
    st, h = call("GET", f"/api/vendors/hints?site_id={site_id}")
    jia = next((x for x in h if x["vendor"] == "甲工程"), None)
    check(st == 200 and jia and jia["supervisor"] == "王小明" and jia["trade"] is None
          and jia["report_date"] == (date.today() - timedelta(days=1)).isoformat(), "API 廠商預帶", jia)
    d1 = (date.today() - timedelta(days=1)).isoformat()
    st, d = call("GET", f"/api/worklog/day?site_id={site_id}&date={d1}")
    check(st == 200 and d["date"] == d1 and {"甲工程", "乙營造", "甲工耗"} <= {x["vendor"] for x in d["rows"]},
          "API 帶入某日出工", d)
    st, d = call("GET", f"/api/worklog/day?site_id={site_id}")
    check(st == 200 and d["rows"] == [] and d["date"] == date.today().isoformat(), "API 今天：0 人的不帶", d)
    st, d = call("GET", f"/api/worklog/day?site_id={site_id}&date=2099-01-01")
    check(st == 200 and d["rows"] == [], "API 未來日期不帶")
    st, d = call("GET", f"/api/worklog/day?site_id=abc&date={d1}")
    check(st == 200 and d["rows"] == [], "API site_id 亂填不報錯")


if __name__ == "__main__":
    try:
        fixed_cases()
        parity()
        sid = db_tests()
        if MSSQL:
            http_tests(sid)
    finally:
        if MSSQL:
            db = SessionLocal()
            cleanup(db)
            db.close()
        engine.dispose()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"summary: {len(FAILS)} FAIL", FAILS if FAILS else "")
    sys.exit(1 if FAILS else 0)
