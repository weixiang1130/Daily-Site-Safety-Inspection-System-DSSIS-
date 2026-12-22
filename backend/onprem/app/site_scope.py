# -*- coding: utf-8 -*-
"""依工地隔離：誰看得到、改得到哪些工地的資料（2026-11-13 決定）。

規則
- 管理員（admin）不限工地；在登入時或版頭選了工務所（cookie，見 auth.current_user）時只看那個工務所。
- 其他角色（職安、主管、工程師、檢查人員）只看得到、只改得到自己綁的工地（users.site_id；
  AD 自動判定時是 ERP 主場站）。沒綁工地的非管理員什麼都看不到。
- **同一個工務所的工地互通**（使用者 2026-11-13 選定）：綁在工務所任一工地的人，工務所的每個工地都看得到、
  改得到——同一塊工地的不同棟（住宅棟、商辦棟）共用一個工務所、一個戰情室、一份 LINE 出工回報。
  工務所的設定見 app/projects.py（第一組＝PRIMARY_SITE_CODE＋BUILDING_LABELS＋CCTV_SNAP_SITE，其他在 PROJECTS）。
- **工務所之間各自獨立**（2026-12-16 拆出第二個工務所）：一個人只看得到自己的工務所；兩邊都要看就開通成管理員。
  不在任何工務所裡的工地也各自獨立。
- 工務所共用的來源（LINE 出工、門禁、列控表、測站、監視器）只給該工務所的人。
  沒設任何工務所（單一工地的部署、測試站）時不限。
- 看板專用帳號（BOARD_ACCOUNTS）與一般帳號同一套規則。
- 內網免登入模式（PUBLIC_DASHBOARD）的匿名看板維持全部可看（那個模式本來就是公開，config_guard 會警告）；
  只有標明 anonymous_all 的看板、監視器路由才適用，其他路由照樣要登入。

找不到或無權看都回 404（不洩漏別的工地有這筆資料）。
"""
from __future__ import annotations

import time
from typing import FrozenSet, Optional

from fastapi import HTTPException

from . import projects

ADMIN = "admin"
NOTHING: FrozenSet[int] = frozenset()

_cache: dict = {"at": 0.0, "codes": None, "ids": None, "by_id": {}}
_TTL = 60          # 秒：工地主檔很少變，看板與監視器每幾秒就打一次，不必每次查


def project_codes() -> set:
    """所有工務所涵蓋的工地代碼。空集合＝沒有分組（單一工地部署、測試站）。"""
    return projects.all_codes()


def _sites(force: bool = False) -> tuple:
    """({sites.id: 同工務所的 sites.id 集合}, {sites.id: code})，快取 60 秒。
    force＝快取裡沒有這個人綁的工地（剛新增的工地）：立刻重讀，不讓新工地的人等一分鐘才看得到。"""
    now = time.time()
    key = tuple((g["primary"], tuple(g["sites"])) for g in projects.groups())
    if force or _cache["codes"] != key or now - _cache["at"] > _TTL:
        from .db import SessionLocal, Site
        with SessionLocal() as db:
            rows = db.query(Site.id, Site.code).all()
        id_of = {c: i for i, c in rows if c}
        group_ids = {}
        for g in projects.groups():
            ids = frozenset(id_of[c] for c in g["sites"] if c in id_of)
            for i in ids:
                group_ids[i] = ids
        _cache.update(at=now, codes=key, by_id={i: c for i, c in rows}, ids=group_ids)
    return _cache["ids"], _cache["by_id"]


def scope(user, anonymous_all: bool = False) -> Optional[FrozenSet[int]]:
    """None＝不限工地；否則＝看得到的 sites.id 集合（空集合＝什麼都看不到）。"""
    if not user:
        return None if anonymous_all else NOTHING
    if user.get("role") == ADMIN:
        return _view_scope(user.get("view_project"))
    sid = int(user.get("site_id") or 0)
    if not sid:
        return NOTHING
    group_ids, by_id = _sites()
    if sid not in by_id:
        group_ids, by_id = _sites(force=True)
    return group_ids.get(sid) or frozenset({sid})


def _view_scope(code: Optional[str]) -> Optional[FrozenSet[int]]:
    """管理員選了工務所（版頭切換）：只看那個工務所的工地；沒選＝不限。"""
    if not code:
        return None
    _, by_id = _sites()
    codes = projects.codes_of(code)
    ids = frozenset(i for i, c in by_id.items() if c in codes)
    return ids or None


def unrestricted(user) -> bool:
    """管理員而且沒選工務所＝不限工地（直接放行的捷徑用這個，不要只看角色）。"""
    return bool(user) and user.get("role") == ADMIN and not user.get("view_project")


def allowed(user, site_id, anonymous_all: bool = False) -> bool:
    s = scope(user, anonymous_all)
    if s is None:
        return True
    try:
        return site_id is not None and int(site_id) in s
    except (TypeError, ValueError):
        return False


def need_site(user, site_id, what: str = "資料", anonymous_all: bool = False) -> None:
    """不是這個人看得到的工地 → 404。"""
    if not allowed(user, site_id, anonymous_all):
        raise HTTPException(status_code=404, detail=f"查無此{what}")


def condition(column, user, anonymous_all: bool = False) -> tuple:
    """查詢條件（放進 .filter(*…)）：管理員沒有條件，其他人限看得到的工地。"""
    s = scope(user, anonymous_all)
    if s is None:
        return ()
    return (column.in_(sorted(s)),) if s else (column == -1,)


def filter_site(q, column, user, anonymous_all: bool = False):
    """查詢加上工地條件（管理員不加）。"""
    return q.filter(*condition(column, user, anonymous_all))


def site_codes(db, user, anonymous_all: bool = False) -> Optional[FrozenSet[str]]:
    """看得到的工地代碼：None＝不限；空集合＝沒有。"""
    s = scope(user, anonymous_all)
    if s is None:
        return None
    _, by_id = _sites()
    return frozenset(by_id[i] for i in s if by_id.get(i))


def filter_code(q, column, db, user, anonymous_all: bool = False):
    """以工地代碼存的資料（出工資料庫、設備讀數）加上工地條件。"""
    codes = site_codes(db, user, anonymous_all)
    if codes is None:
        return q
    return q.filter(column.in_(sorted(codes))) if codes else q.filter(column == "\x00never")


def sees_project(db, user, anonymous_all: bool = False, code: Optional[str] = None) -> bool:
    """看不看得到工務所共用的資料（LINE 出工、門禁、列控表、監視器）。
    code＝哪個工地的工務所（例如監視器截圖所在的工地）；不給＝任何一個工務所都算。"""
    codes = site_codes(db, user, anonymous_all)
    if codes is None:
        return True
    if not codes:
        return False          # 沒綁工地（或綁的工地沒有代碼）的非管理員：什麼都看不到，沒設工務所也一樣
    proj = project_codes()
    if not proj:
        return True
    return bool(codes & (projects.codes_of(code) if code else proj))


def site_in_project(site) -> bool:
    """這個工地是不是某個工務所的工地（看板上要不要放出工、門禁、列控表）。"""
    codes = project_codes()
    return not codes or bool(site is not None and site.code and site.code in codes)
