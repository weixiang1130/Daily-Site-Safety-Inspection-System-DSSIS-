# -*- coding: utf-8 -*-
"""工務所（多組）：哪些工地共用一個戰情室、一份 LINE 出工、一組監視器與測站（2026-12-16 起可多組）。

一個工務所＝一個主場站＋同一塊工地的其他棟。工務所之間彼此獨立：看板只帶出自己工務所的
出工、在場人數、列控表、測站與監視器；依工地隔離（site_scope）也以工務所為界。

設定（.env.onprem，單一設定檔）
--------------------------------
第一個工務所沿用原本的三個鍵（資訊處手上的設定與部署手冊不必改）：
    PRIMARY_SITE_CODE   主場站，例 BD04
    BUILDING_LABELS     各棟工地代碼與棟別，例 BD04:辦公棟,BD05:住宅棟
    CCTV_SNAP_SITE      監視器所在工地（不設＝主場站）

其他工務所加在 PROJECTS（JSON 物件；鍵＝主場站代碼，值＝{工地代碼: 棟別}）：
    PROJECTS={"BD10":{}}                              不分棟：只有 BD10 一個工地
    PROJECTS={"BD20":{"BD20":"A棟","BD21":"B棟"}}     分棟：棟別標籤同 BUILDING_LABELS
主場站一定算在自己的工務所裡；同一個工地代碼只會屬於第一個列到它的工務所。

都沒設（單一工地部署、測試站、工地檢視器）＝沒有分組：共用資料不依工地過濾，與 2026-11 以前相同。
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Optional, Set

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _pairs(raw: str) -> Dict[str, str]:
    """「代碼:標籤,代碼:標籤」→ dict（與 BUILDING_LABELS 同一條解析規則）。"""
    out: Dict[str, str] = {}
    for pair in (raw or "").split(","):
        key, _, value = pair.partition(":")
        if key.strip() and value.strip():
            out[key.strip()] = value.strip()
    return out


def config_errors() -> List[str]:
    """PROJECTS 格式問題（給 config_guard）。格式錯的那一組略過，不讓整個服務起不來。"""
    raw = _env("PROJECTS")
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except ValueError:
        return ["PROJECTS 不是合法的 JSON：其他工務所全部不會生效"]
    if not isinstance(obj, dict):
        return ["PROJECTS 應為 JSON 物件 {\"主場站代碼\": {\"工地代碼\": \"棟別\"}}"]
    errs = []
    for primary, sites in obj.items():
        if not CODE_RE.match(str(primary)):
            errs.append(f"PROJECTS 的主場站代碼 {primary!r} 格式不對，已略過")
        elif not isinstance(sites, (dict, list)):
            errs.append(f"PROJECTS 的 {primary} 應為 {{工地代碼: 棟別}}，已略過")
    return errs


def groups() -> List[dict]:
    """[{primary, sites: {代碼: 棟別或空字串}}]，依設定順序；第一組是原本的三個鍵。"""
    out: List[dict] = []
    taken: Set[str] = set()

    def add(primary: str, sites: Dict[str, str]):
        sites = {c: l for c, l in sites.items() if c not in taken}
        if primary in taken:
            # 主場站已屬於前一個工務所：不能拿別組的主場站當自己的（看板在場人數、測站會帶出別組的），
            # 改用自己工地的第一個；守衛（config_guard）另有警告
            primary = ""
        if primary:
            sites = {primary: sites.get(primary, ""), **{c: l for c, l in sites.items() if c != primary}}
        if not sites:
            return
        taken.update(sites)
        out.append({"primary": primary or next(iter(sites)), "sites": sites})

    legacy = dict(_pairs(_env("BUILDING_LABELS")))
    primary = _env("PRIMARY_SITE_CODE")
    snap = _env("CCTV_SNAP_SITE")
    if snap and snap not in legacy:
        legacy[snap] = ""
    if primary or legacy:
        add(primary, legacy)

    raw = _env("PROJECTS")
    if raw:
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = {}
        if isinstance(obj, dict):
            for p, sites in obj.items():
                p = str(p).strip()
                if not CODE_RE.match(p):
                    continue
                if isinstance(sites, list):
                    sites = {str(c).strip(): "" for c in sites}
                if not isinstance(sites, dict):
                    continue
                clean = {str(c).strip(): str(l or "").strip()[:32] for c, l in sites.items()
                         if CODE_RE.match(str(c).strip())}
                add(p, clean)
    return out


def configured() -> bool:
    return bool(groups())


def all_codes() -> Set[str]:
    """所有工務所涵蓋的工地代碼。空集合＝沒有分組。"""
    return {c for g in groups() for c in g["sites"]}


def group_of(code: Optional[str]) -> Optional[dict]:
    for g in groups():
        if code and code in g["sites"]:
            return g
    return None


def codes_of(code: Optional[str]) -> Set[str]:
    """這個工地所屬工務所的全部代碼；不在任何工務所＝只有自己。"""
    g = group_of(code)
    return set(g["sites"]) if g else ({code} if code else set())


def scope_codes(code: Optional[str]) -> Optional[Set[str]]:
    """共用資料（出工、在場人數、列控表、測站、監視器）要用哪些工地代碼過濾：
    None＝沒有分組、不過濾（單一工地部署）；否則＝這個工地的工務所。"""
    return codes_of(code) if configured() else None


def primary_of(code: Optional[str]) -> Optional[str]:
    g = group_of(code)
    return g["primary"] if g else code


def primaries() -> List[str]:
    return [g["primary"] for g in groups()]


def first_primary() -> str:
    """第一個工務所的主場站：PRIMARY_SITE_CODE，沒設就取 BUILDING_LABELS 的第一個工地。
    收集程式、資料回填、監視器預設工地都用它，免得只設了棟別的舊設定寫進沒有工地的資料。"""
    return _env("PRIMARY_SITE_CODE") or next(iter(primaries()), "")


def labels() -> Dict[str, str]:
    """全部工務所的「工地代碼 → 棟別」（只列有棟別的）。"""
    return {c: l for g in groups() for c, l in g["sites"].items() if l}


def labels_of(code: Optional[str]) -> List[str]:
    """這個工地的工務所有哪些棟別（填報棟別選單、出工訊息的棟別比對）；不分棟＝空清單。"""
    g = group_of(code)
    if not g:
        return []
    return list(dict.fromkeys(l for l in g["sites"].values() if l))


def public() -> List[dict]:
    """給前端（/api/branding）：工務所清單，不含任何帳密或位址。"""
    return [{"primary": g["primary"], "sites": dict(g["sites"])} for g in groups()]
