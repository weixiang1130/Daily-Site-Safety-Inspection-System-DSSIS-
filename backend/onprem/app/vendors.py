# -*- coding: utf-8 -*-
"""廠商主檔：找同名、建新的。填報頁與系統管理頁共用，代碼編法與擋重複才會一致
（雲端對應 api.mts 的 vendorsNamed／createVendor，改一邊要一起改）。"""
import uuid

from .db import Vendor


def vendors_named(db, name: str) -> list:
    """同名廠商：忽略大小寫與前後空白。停用的排後面，填報才會對到還在用的那一筆。"""
    key = name.strip().lower()
    hits = [v for v in db.query(Vendor).all() if (v.name or "").strip().lower() == key]
    return sorted(hits, key=lambda v: (not v.active, v.id))


def create_vendor(db, name: str) -> Vendor:
    """建立廠商，代碼依編號產生（V001、V002…）。"""
    v = Vendor(code=f"TMP-{uuid.uuid4().hex[:12]}", name=name, active=True)
    db.add(v)
    db.commit()
    v.code = f"V{v.id:03d}"
    db.commit()
    return v
