# -*- coding: utf-8 -*-
"""系統管理（限管理員）：工地、廠商、本機帳號密碼、刪除「已停用工地」的測試單據。

搬自雲端 api.mts 的 /api/admin/*（見 docs/搬回內網進度.md）。工地、廠商與帳號的
實際名稱都屬公司資料，一律在此以 API 維護，不寫進程式碼或版控。

整個 router 掛管理員檢查；最後一條是 /api/admin/ 底下的萬用路由（回 404），
所以這個 router 必須最後一個 include（main.py 目前是最後）。
"""
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import case
from sqlalchemy.orm import Session

from .auth import AD_AUTO_MARK, AD_PASSWORD_MARK, current_user, hash_password
from .db import (CctvHazardCheck, Coordination, Finding, Inspection, Signature, Site, User,
                 Vendor)
from .deps import get_db, need_forms_onprem, need_login
from .vendors import create_vendor, vendors_named


def _admin_only(request: Request):
    user = need_login(request)
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="僅系統管理員可使用")
    return user


# 切換前正本在雲端：內網改工地、廠商、刪單，下一輪同步不會補回（見 deps.need_forms_onprem）
router = APIRouter(dependencies=[Depends(need_forms_onprem), Depends(_admin_only)])


def _text(v, n: int):
    return None if v is None else str(v).strip()[:n]


def _int(v, label: str):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{label}應為整數")


def _bool(v) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "t", "yes", "on")
    return bool(v)


# ---------------------------------------------------------------------------
# 工地
# ---------------------------------------------------------------------------
@router.get("/api/admin/sites")
def admin_sites(db: Session = Depends(get_db)):
    # 雲端是 ORDER BY department NULLS FIRST；SQL Server 不支援 NULLS FIRST，以 CASE 排
    rows = (db.query(Site)
            .order_by(case((Site.department.is_(None), 0), else_=1), Site.department,
                      Site.sort_order, Site.id).all())
    return [{"id": s.id, "code": s.code, "name": s.name, "department": s.department,
             "sort_order": s.sort_order, "active": bool(s.active)} for s in rows]


@router.post("/api/admin/sites")
def admin_site_upsert(payload: dict = Body(...), db: Session = Depends(get_db)):
    """以代碼 upsert；已存在的代碼會更新名稱、事業處、排序並重新啟用。"""
    code = _text(payload.get("code"), 32)
    name = _text(payload.get("name"), 128)
    if not code or not name:
        raise HTTPException(status_code=400, detail="工地代碼與名稱必填")
    sort_order = _int(payload.get("sort_order") or 0, "排序")
    s = db.query(Site).filter(Site.code == code).first()
    if s is None:
        s = Site(code=code)
        db.add(s)
    s.name = name
    s.department = _text(payload.get("department"), 64) or None
    s.sort_order = sort_order
    s.active = True
    db.commit()
    return {"ok": True, "site": {"id": s.id, "code": s.code, "name": s.name,
                                 "department": s.department}}


@router.api_route("/api/admin/sites/{site_id:int}", methods=["PATCH", "POST"])
def admin_site_update(site_id: int, payload: dict = Body(...), db: Session = Depends(get_db)):
    """只改有給值的欄位（null／未給＝不變，同雲端的 COALESCE）。"""
    s = db.get(Site, site_id)
    if s is None:
        raise HTTPException(status_code=404, detail="查無此工地")
    if payload.get("name") is not None:
        name = _text(payload["name"], 128)
        if not name:
            raise HTTPException(status_code=400, detail="工地名稱不可空白")
        s.name = name
    if payload.get("department") is not None:
        s.department = _text(payload["department"], 64)
    if payload.get("sort_order") is not None:
        s.sort_order = _int(payload["sort_order"], "排序")
    if payload.get("active") is not None:
        s.active = _bool(payload["active"])
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 廠商（清單用一般的 GET /api/vendors）
# ---------------------------------------------------------------------------
@router.post("/api/admin/vendors")
def admin_vendor_upsert(payload: dict = Body(...), db: Session = Depends(get_db)):
    code = _text(payload.get("code"), 32)
    name = _text(payload.get("name"), 128)
    if not name:
        raise HTTPException(status_code=400, detail="廠商名稱不可空白")
    same = next(iter(vendors_named(db, name)), None)
    if same and same.code != code and same.active:
        raise HTTPException(status_code=409,
                            detail=f"「{same.name}」已經有了（{same.code}），不用再新增")
    if not code:                         # 停用過的同一家恢復原本那筆，否則依序編號
        v = same or create_vendor(db, name)
    else:
        v = db.query(Vendor).filter(Vendor.code == code).first()
        if v is None:
            v = Vendor(code=code)
            db.add(v)
        v.name = name
    v.active = True
    db.commit()
    return {"ok": True, "vendor": {"id": v.id, "code": v.code, "name": v.name}}


@router.api_route("/api/admin/vendors/{vendor_id:int}", methods=["PATCH", "POST"])
def admin_vendor_update(vendor_id: int, payload: dict = Body(...),
                        db: Session = Depends(get_db)):
    v = db.get(Vendor, vendor_id)
    if v is None:
        raise HTTPException(status_code=404, detail="查無此廠商")
    if payload.get("name") is not None:
        name = _text(payload["name"], 128)
        if not name:
            raise HTTPException(status_code=400, detail="廠商名稱不可空白")
        # 只在真的改名時擋：已經重複的那幾筆，按儲存不該跳錯誤
        if name.lower() != (v.name or "").strip().lower():
            same = next((x for x in vendors_named(db, name) if x.active and x.id != v.id), None)
            if same:
                raise HTTPException(status_code=409,
                                    detail=f"「{same.name}」已經有了（{same.code}），不能改成同名")
        v.name = name
    if payload.get("active") is not None:
        v.active = _bool(payload["active"])
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 密碼：只有本機帳號有密碼可改
# ---------------------------------------------------------------------------
@router.post("/api/admin/password")
def admin_password(payload: dict = Body(...), db: Session = Depends(get_db)):
    username = str(payload.get("username") or "").strip()
    password = payload.get("password")
    if not username or not isinstance(password, str) or len(password) < 8:
        raise HTTPException(status_code=400, detail="密碼至少 8 碼")
    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise HTTPException(status_code=404, detail="查無此帳號")
    stored = user.password_hash or ""
    if stored in (AD_PASSWORD_MARK, AD_AUTO_MARK):
        # 公司帳號的密碼在 AD，本系統不存；在這裡設本機密碼等於多開一道繞過 AD 的門
        raise HTTPException(status_code=400,
                            detail="這是公司 AD 帳號，密碼由公司網域管理，請於 Windows／公司 AD 變更")
    if stored.startswith("!"):
        raise HTTPException(status_code=400, detail="這是系統帳號，不能設定登入密碼")
    user.password_hash = hash_password(password)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 刪除單據與缺失：只給「清除示範／測試資料」用（tools/purge_demo_data.py），
# **只能刪已停用工地上的資料**。正式工地一律走作廢（單據）或複驗結案（缺失），
# 保留稽核軌跡——業務規則「作廢不真刪」，這裡不能成為繞過它的後門。
# 每刪一筆在服務日誌記一行（誰、刪了哪一筆、哪個工地）。外鍵都沒有 ON DELETE CASCADE，
# 子紀錄先手動清掉；監視器查核紀錄留著、只解除與缺失的連結。
# ---------------------------------------------------------------------------
def _demo_site_only(db: Session, site_id, what: str, request: Request) -> None:
    site = db.get(Site, site_id) if site_id else None
    if site is None or site.active:
        raise HTTPException(409, "只能刪除已停用工地（示範／測試）的資料；正式工地的單據請用作廢、缺失請走覆驗結案")
    user = current_user(request) or {}
    print(f"[admin] 刪除測試資料 {what}（工地 {site.code}）by {user.get('username') or '?'}", flush=True)
def _delete_findings(db: Session, *conds):
    ids = [i for (i,) in db.query(Finding.id).filter(*conds).all()]
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        db.query(CctvHazardCheck).filter(CctvHazardCheck.finding_id.in_(part)) \
            .update({CctvHazardCheck.finding_id: None}, synchronize_session=False)
        db.query(Finding).filter(Finding.id.in_(part)).delete(synchronize_session=False)
    db.flush()


@router.api_route("/api/admin/findings/{fid:int}", methods=["DELETE", "POST"])
def admin_delete_finding(fid: int, request: Request, db: Session = Depends(get_db)):
    f = db.get(Finding, fid)
    if f is None:
        return {"ok": True}                    # 已不存在：冪等
    _demo_site_only(db, f.site_id, f"缺失 #{fid}", request)
    _delete_findings(db, Finding.id == fid)
    db.commit()
    return {"ok": True}


@router.api_route("/api/admin/coordinations/{cid:int}", methods=["DELETE", "POST"])
def admin_delete_coordination(cid: int, request: Request, db: Session = Depends(get_db)):
    c0 = db.get(Coordination, cid)
    if c0 is None:
        return {"ok": True}
    _demo_site_only(db, c0.site_id, f"協議表 #{cid}", request)
    _delete_findings(db, Finding.coordination_id == cid)
    db.query(Signature).filter(Signature.doc_key == f"coordination:{cid}") \
        .delete(synchronize_session=False)
    c = db.get(Coordination, cid)
    if c is not None:
        db.delete(c)               # 出席廠商、簽名隨關聯一起刪
    db.commit()
    return {"ok": True}


@router.api_route("/api/admin/inspections/{iid:int}", methods=["DELETE", "POST"])
def admin_delete_inspection(iid: int, request: Request, db: Session = Depends(get_db)):
    i0 = db.get(Inspection, iid)
    if i0 is None:
        return {"ok": True}
    _demo_site_only(db, i0.site_id, f"自主檢查表 #{iid}", request)
    _delete_findings(db, Finding.inspection_id == iid)
    db.query(Signature).filter(Signature.doc_key == f"inspection:{iid}") \
        .delete(synchronize_session=False)
    i = db.get(Inspection, iid)
    if i is not None:
        db.delete(i)               # 逐項結果、簽名隨關聯一起刪
    db.commit()
    return {"ok": True}


@router.api_route("/api/admin/{rest:path}",
                  methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def admin_not_found(rest: str):
    raise HTTPException(status_code=404, detail=f"找不到管理路由 /api/admin/{rest}")
