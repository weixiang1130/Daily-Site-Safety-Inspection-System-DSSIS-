# -*- coding: utf-8 -*-
"""表單核心流程：填單、多人分次簽核、修改開新版、作廢、已填單據查詢、PDF。

搬自雲端 backend/cloud/functions/api.mts（createInspection／createCoordination／
handleSign／handleEdit／pendingSigns／servePdf…），行為與回應形狀以雲端為準，
前端（fill／coord／sign／records／findings.html）兩邊共用同一份。

與雲端的差異只在儲存層：
- 檔案放 UPLOAD_DIR（不是 Blobs）。簽名存成 /uploads/signatures/<檔名>、PDF 存成
  pdf/<檔名>（相對 UPLOAD_DIR，與雲端 pdf_key 同形）；讀取時雲端搬來的 /api/file/<key>、
  舊地端的 uploads/<子路徑> 都認得。
- 欄位名：雲端 pdf_key ↔ 地端 pdf_path、image_key ↔ image_path。
- 沒有 ON CONFLICT：唯一索引撞到時 IntegrityError → rollback → 409。
- SQL Server 欄位有長度上限（雲端是 TEXT）：超長值截斷而不是讓整張單 500；
  供應商簽名格的 slot_key 超過 48 字時改成「前段＋雜湊」（格子名稱照樣完整）。

業務規則（與使用者討論定案，改之前先看 docs）：
- 進入簽核（status='signing'）內容就鎖住；每格本人簽，可換裝置接著簽；
  同一份單同一張簽名圖不能簽兩格。
- 有空格提前完成只限填表帳號或職安以上，PDF 該格印「未簽」。
- 修改＝開新版：舊內容、簽名名單、PDF 存進 form_revisions，要填原因，簽名清空重簽。
- 作廢不刪單：要填原因、留快照；未結案缺失一起移除，已結案的留著。
- 簽、清除、完成、作廢、修改都要帶 revision，對不上回 409（STALE_DOC）。
- 完成簽核：先寫 submitted_at → 產 PDF → 才改 submitted（產檔失敗可再按一次）；
  已完成但 PDF 不見，看的時候補產。
"""
import base64
import binascii
import hashlib
import json
import math
import os
import re
import traceback
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import and_, exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import pdf as pdfmod
from . import site_scope
from .db import (
    UPLOAD_DIR, cut_nvarchar, slot_key_of, Coordination, CoordinationAttendee, Finding, FormItem, FormRevision, FormTemplate,
    Inspection, InspectionResult, Signature, Site, User, Vendor,
)
from .deps import STAFF_ROLES, forms_onprem, get_db, need_forms_onprem, need_login

router = APIRouter()

STALE_DOC = "這張單剛被修改過，請重新整理後再操作"
ONSITE_NOTE = "當場改善完成"
COORD_TITLE = "每日協議巡視處理紀錄表"
DISPOSITIONS = ["onsite", "scheduled", "proxy", "deduct"]   # 立即改善／限期改善／代工／扣款
INSPECTION_SIGN_ROLES = ["檢查人員", "作業主管", "職安人員", "主辦工程師", "工程專案主管"]
COORDINATION_SIGN_ROLES = ["工程專案主管", "職安人員", "施工組"]

PDF_PHOTO_BYTES = 12 * 1024 * 1024   # 每份 PDF 的照片總量
PDF_PHOTO_READS = 40                 # 每份 PDF 最多讀幾個檔：照片欄位是使用者送的字串


def fail(status: int, detail: str):
    raise HTTPException(status_code=status, detail=detail)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _nn(v, default):
    """JS 的 v ?? default：只有 None 才換成預設值（空字串保留）。"""
    return default if v is None else v


def _s(v) -> Optional[str]:
    return None if v is None else str(v)


def _num(payload: dict, key: str) -> float:
    """JS 的 Number(b[key])：沒這個欄位是 NaN，null 與空字串是 0。"""
    if key not in payload:
        return math.nan
    v = payload[key]
    if v is None or isinstance(v, bool):
        return float(bool(v))
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip()
    if not t:
        return 0.0
    try:
        return float(t)
    except ValueError:
        return math.nan


def _int_or_none(v) -> Optional[int]:
    """JS 的 v ? Number(v) : null，再取整數。"""
    if not v:
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _fit(obj):
    """SQL Server 的 NVARCHAR(n) 放不下就截斷：雲端是不限長度的 TEXT，同一份前端送來的
    值在地端一超長就是整張單 500、現場白填。"""
    for col in obj.__table__.columns:
        n = getattr(col.type, "length", None)
        v = getattr(obj, col.key, None)
        if n and isinstance(v, str):
            setattr(obj, col.key, cut_nvarchar(v, n))   # NVARCHAR 以 UTF-16 計長度
    return obj


def _parse_date(v, default: Optional[date] = None) -> Optional[date]:
    if not v:
        return default
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        fail(400, "日期格式錯誤")


def _parse_dt(v) -> Optional[datetime]:
    """前端或補登送來的時間 → 本地（台北）naive datetime。帶時區的先換算。"""
    if not v:
        return None
    t = str(v).strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        fail(400, "時間格式錯誤")
    if d.tzinfo is not None:
        d = d.astimezone().replace(tzinfo=None)
    return d


def _date_only(v) -> Optional[str]:
    if not v:
        return None
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return str(v)[:10]


def _minute(v) -> Optional[str]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%dT%H:%M")
    return str(v)[:16]


def _is_iso_date(v) -> bool:
    t = str(v or "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return False
    try:
        date.fromisoformat(t)
        return True
    except ValueError:
        return False


def _building(payload: dict) -> Optional[str]:
    """棟別：資料庫此欄 32 字，超長擋 400（同雲端 buildingTooLong）。"""
    v = str(_nn(payload.get("building"), "")).strip()
    if len(v) > 32:
        fail(400, "棟別長度不可超過 32 字")
    return v or None


def _slots_of(v) -> Optional[list]:
    """sign_slots 是 JSON 文字；沒有（舊單、非簽核流程）回 None。"""
    if v is None or v == "":
        return None
    if isinstance(v, list):
        return v
    try:
        return json.loads(v)
    except ValueError:
        return []


def _can_alter(user: dict, owner) -> bool:
    """改內容與作廢：職安、主管、管理員，或填這張單的帳號。簽名不限。"""
    return user.get("role") in STAFF_ROLES or user.get("id") == owner


def _doc_no(kind: str, id_: int) -> str:
    return f"{'INSP' if kind == 'inspection' else 'COORD'}-{id_:06d}"


def _sign_url(kind: str, id_: int) -> str:
    return f"/static/sign.html?kind={kind}&id={id_}"


# ---------------------------------------------------------------------------
# 檔案
# ---------------------------------------------------------------------------
def _upload_abs(path_or_key) -> Optional[str]:
    """資料庫裡的檔案路徑 → UPLOAD_DIR 底下的實際位置；跑出上傳目錄回 None。

    認得：/uploads/<子路徑>（地端上傳）、/api/file/<key>（雲端搬來）、
    uploads/<子路徑>（舊地端相對專案根目錄）、<key>（pdf/…、signatures/…）。"""
    if not path_or_key:
        return None
    s = str(path_or_key).strip().replace("\\", "/")
    for pre in ("/api/file/", "/uploads/", "uploads/"):
        if s.startswith(pre):
            s = s[len(pre):]
            break
    s = s.lstrip("/")
    if not s:
        return None
    root = os.path.realpath(UPLOAD_DIR)
    full = os.path.realpath(os.path.join(root, s))
    return full if full.startswith(root + os.sep) else None


def _read_bytes(path_or_key) -> Optional[bytes]:
    full = _upload_abs(path_or_key)
    if not full or not os.path.isfile(full):
        return None
    try:
        with open(full, "rb") as f:
            return f.read()
    except OSError:
        return None


def _photo_key(p: str) -> Optional[str]:
    """照片欄位的一行 → photos/… 的相對路徑；不是照片資料夾的一律不讀（同雲端只認 photos/）。"""
    s = str(p or "").strip().replace("\\", "/")
    if "/uploads/" in s:
        s = s[s.rfind("/uploads/") + len("/uploads/"):]
    elif s.startswith("/api/file/"):
        s = s[len("/api/file/"):]
    else:
        return None
    return s if s.startswith("photos/") and ".." not in s.split("/") else None


def _decode_data_url(data_url, png_only: bool = False) -> tuple:
    m = re.match(r"^data:image/(png|jpeg);base64,(.+)$", str(data_url or ""), re.S)
    if not m or (png_only and m.group(1) != "png"):
        fail(400, "簽名格式錯誤")
    try:
        raw = base64.b64decode(m.group(2), validate=False)
    except (binascii.Error, ValueError):
        fail(400, "簽名格式錯誤")
    if not raw:
        fail(400, "簽名格式錯誤")
    return ("png" if m.group(1) == "png" else "jpg"), raw


def _save_signature(ext: str, raw: bytes) -> str:
    folder = os.path.join(UPLOAD_DIR, "signatures")
    os.makedirs(folder, exist_ok=True)
    name = f"{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:12]}.{ext}"
    with open(os.path.join(folder, name), "wb") as f:
        f.write(raw)
    return f"/uploads/signatures/{name}"


def _remove_upload(path_or_key) -> None:
    full = _upload_abs(path_or_key)
    if full and os.path.isfile(full):
        try:
            os.remove(full)
        except OSError:
            pass


def _write_pdf(name: str, data: bytes) -> str:
    """PDF 寫進 UPLOAD_DIR/pdf，回傳 pdf/<檔名>（與雲端 pdf_key 同形）。先寫暫存再換名，
    產到一半的檔不會被讀到。"""
    folder = os.path.join(UPLOAD_DIR, "pdf")
    os.makedirs(folder, exist_ok=True)
    full = os.path.join(folder, name)
    tmp = f"{full}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, full)
    return f"pdf/{name}"


def _pdf_response(data_or_path, name: str):
    headers = {"content-disposition": f'inline; filename="{name}"'}
    if isinstance(data_or_path, bytes):
        return Response(content=data_or_path, media_type="application/pdf", headers=headers)
    return FileResponse(data_or_path, media_type="application/pdf", headers=headers)


def _public_key(path):
    """清單回給瀏覽器的 pdf_key：只給上傳資料夾內的相對路徑。搬遷來的列存的是
    伺服器絕對路徑（C:/Users/…），不能原樣外露；前端只拿它判斷有沒有 PDF。"""
    if not path:
        return None
    p = str(path).replace("\\", "/")
    root = os.path.realpath(UPLOAD_DIR).replace("\\", "/").rstrip("/") + "/"
    full = os.path.realpath(p).replace("\\", "/") if os.path.isabs(p) else p
    if full.startswith(root):
        return full[len(root):]
    return p.rsplit("/", 1)[-1] if os.path.isabs(p) else p


def finding_photos(findings: list, visible=None) -> list:
    """缺失 → PDF 附頁的照片。讀不到或格式不支援的只計數，不能讓整份 PDF 產不出來。
    visible：key → bool，給了就只放這個人看得到的檔。改善紀錄 PDF 依登入者產生，照片欄是使用者填的文字，
    不能讓人把別的工地的照片路徑寫進自己的缺失、再從報表讀出來。單據自己的 PDF 不用帶。"""
    left, reads = PDF_PHOTO_BYTES, PDF_PHOTO_READS
    groups = []
    for f in findings:
        who = "／".join(v for v in (_nn(f.get("vendor_name"), f.get("vendor")),
                                    f.get("responsible_person")) if v)
        g = {"no": f"F{f['id']:06d}", "text": f.get("description"),
             "sub": "　".join(v for v in (f.get("location"), who) if v),
             "before": [], "after": [], "broken": 0, "skipped": 0}
        for which in ("before", "after"):
            keys = []
            for line in str(f.get(f"photo_{which}") or "").split("\n"):
                k = _photo_key(line)
                if k and k not in keys and (visible is None or visible(k)):
                    keys.append(k)
            for k in keys:
                # 一個一個讀，容量用完就不再讀：改善紀錄可能有幾百筆缺失
                if left <= 0 or reads <= 0:
                    g["skipped"] += 1
                    continue
                reads -= 1
                b = _read_bytes(k)
                if not b or not pdfmod.image_kind(b):
                    g["broken"] += 1
                elif len(b) > left:
                    g["skipped"] += 1
                    left = 0
                else:
                    left -= len(b)
                    g[which].append(b)
        groups.append(g)
    return groups


# ---------------------------------------------------------------------------
# 預設清單累積（form_options.learn_from_form，另一個模組；不存在也不能讓單據送不出去）
# ---------------------------------------------------------------------------
def _attendee_rows(attendees) -> list:
    return [{"vendor": a.get("vendor_name"), "supervisor": a.get("person_name"),
             "trade_summary": a.get("trade"), "work_item": a.get("work_item"),
             "tasks": a.get("work_content")} for a in (attendees or []) if isinstance(a, dict)]


def _learn(db: Session, site_id, rows: list, findings) -> None:
    """單據 commit 之後才呼叫。學不成只記 log。"""
    try:
        from .form_options import learn_from_form
    except Exception as e:                  # noqa: BLE001
        print(f"[form-options] 尚無 learn_from_form，略過累積：{e}")
        return
    try:
        learn_from_form(db, site_id, rows, [f for f in (findings or []) if isinstance(f, dict)])
        db.commit()
    except Exception as e:                  # noqa: BLE001
        db.rollback()
        print(f"[form-options] 累積失敗：{e}")


# ---------------------------------------------------------------------------
# 缺失
# ---------------------------------------------------------------------------
def parse_dispositions(v, action_type=None) -> list:
    """處置清單：陣列或逗號字串皆可；舊資料沒有時退回 action_type。"""
    raw = v if isinstance(v, (list, tuple)) else str(_nn(v, "")).split(",")
    raw = [str(x).strip() for x in raw]
    out = [d for d in DISPOSITIONS if d in raw]
    return out or ["scheduled" if action_type == "scheduled" else "onsite"]


def _disposition_of(b: dict):
    """限期改善或代工＝之後才改善：改善中、帶期限。只有立即改善（可另加扣款）才算改善完成。"""
    disp = parse_dispositions(b.get("dispositions"), b.get("action_type"))
    onsite = "onsite" in disp and "scheduled" not in disp and "proxy" not in disp
    pen = _num(b, "penalty")
    penalty = pen if "deduct" in disp and pen > 0 else None
    return disp, onsite, ("onsite" if onsite else "scheduled"), penalty


def insert_finding(db: Session, b: dict, user: dict, site_id=None, inspection_id=None,
                   coordination_id=None) -> int:
    disp, onsite, action, penalty = _disposition_of(b)
    # found_at 可指定（補登紙本紀錄）；沒有就是現在
    found_at = _parse_dt(b.get("found_at")) or datetime.now()
    f = Finding(
        site_id=site_id if site_id is not None else _int_or_none(b.get("site_id")),
        building=str(_nn(b.get("building"), "")).strip() or None,
        inspection_id=inspection_id, coordination_id=coordination_id,
        item_id=_int_or_none(b.get("item_id")), source=_nn(b.get("source"), "inspection"),
        found_at=found_at, location=_s(b.get("location")),
        hazard_code=_s(_nn(b.get("hazard_code"), "OTHER")),
        hazard_label=_s(_nn(b.get("hazard_label"), "其他")),
        description=_s(b.get("description")) or "",
        vendor_id=_int_or_none(b.get("vendor_id")),
        responsible_person=_s(b.get("responsible_person")),
        severity=_s(_nn(b.get("severity"), "minor")), action_type=action,
        dispositions=",".join(disp), penalty=penalty,
        due_date=_parse_date(b.get("due_date")) if not onsite and b.get("due_date") else None,
        fixed_at=found_at if onsite else None,
        fix_note=(b.get("fix_note") or ONSITE_NOTE) if onsite else _s(b.get("fix_note")),
        status="fixed" if onsite else "open",
        photo_before=_s(b.get("photo_before")), photo_after=_s(b.get("photo_after")),
        created_by=user["id"],
    )
    db.add(_fit(f))
    db.flush()
    return f.id


def _doc_findings(db: Session, kind: str, id_: int) -> list:
    """一張單的缺失（PDF 用）：欄位照抄，另帶 vendor_name。"""
    col = Finding.inspection_id if kind == "inspection" else Finding.coordination_id
    rows = (db.query(Finding, Vendor.name).outerjoin(Vendor, Vendor.id == Finding.vendor_id)
            .filter(col == id_).order_by(Finding.id).all())
    out = []
    for f, vname in rows:
        d = {c.key: getattr(f, c.key) for c in Finding.__table__.columns}
        d["vendor_name"] = vname
        out.append(d)
    return out


def shape_finding(f: Finding, site_name, vendor_name) -> dict:
    """缺失清單的一列（同雲端 shapeFinding）。"""
    due = _date_only(f.due_date)
    overdue = (f.action_type == "scheduled" and bool(due)
               and f.status not in ("verified", "closed") and due < date.today().isoformat())
    return {
        "id": f.id, "no": f"F{f.id:06d}", "site": site_name, "site_id": f.site_id,
        "building": f.building, "source": f.source, "found_at": _minute(f.found_at),
        "location": f.location, "hazard_code": f.hazard_code, "hazard_label": f.hazard_label,
        "description": f.description, "vendor": vendor_name,
        "responsible_person": f.responsible_person, "severity": f.severity,
        "action_type": f.action_type,
        "dispositions": parse_dispositions(f.dispositions, f.action_type),
        "penalty": None if f.penalty is None else float(f.penalty),
        "due_date": due, "status": f.status, "overdue": bool(overdue),
        "fix_note": f.fix_note, "fixed_at": _minute(f.fixed_at),
        "verified_at": _minute(f.verified_at), "review_note": f.review_note,
        "photo_before": f.photo_before, "photo_after": f.photo_after,
        "doc_url": (_sign_url("inspection", f.inspection_id) if f.inspection_id
                    else _sign_url("coordination", f.coordination_id) if f.coordination_id
                    else None),
    }


# ---------------------------------------------------------------------------
# 簽名格與簽名
# ---------------------------------------------------------------------------
def _slot_key(key: str) -> str:
    """見 db.slot_key_of（搬遷工具也用同一個）。前端原樣送回 sign_slots 裡的 key。"""
    return slot_key_of(key)


def inspection_slots(inspector: Optional[str], vendor: Optional[str]) -> list:
    """自主檢查表：角色各一格，有填受檢廠商時廠商也簽一格。"""
    slots = [{"key": r, "role": r, "name": inspector if r == "檢查人員" else None}
             for r in INSPECTION_SIGN_ROLES]
    if vendor:
        k = f"供應商：{vendor}"
        slots.append({"key": _slot_key(k), "role": k, "name": None})
    return slots


def coordination_slots(attendees) -> list:
    """協議表：角色各一格，參加協議的廠商各一格，帶入該廠商第一位人員當負責人。"""
    attendees = [a for a in (attendees or []) if isinstance(a, dict)]
    slots = [{"key": r, "role": r, "name": None} for r in COORDINATION_SIGN_ROLES]
    seen = set()
    for a in attendees:
        vendor = str(_nn(a.get("vendor_name"), "")).strip()
        if not vendor or vendor in seen:
            continue
        seen.add(vendor)
        k = f"供應商：{vendor}"
        person = next((x for x in attendees
                       if str(_nn(x.get("vendor_name"), "")).strip() == vendor
                       and str(_nn(x.get("person_name"), "")).strip()), None)
        slots.append({"key": _slot_key(k), "role": k,
                      "name": str(person["person_name"]).strip() if person else None})
    return slots


def _hydrate_signatures(rows: list, slots: Optional[list]) -> list:
    """簽名列 → PDF 用。有簽名格的單：每格都列，沒簽的留「未簽」；舊單只列簽過的。"""
    def one(s, role=None):
        return {"role": role or s.role, "signer_name": s.signer_name,
                "printed_name": s.signer_name if s.slot_key else None,   # 新流程的姓名是本人填的
                "signed_at": pdfmod._zh_time(s.signed_at) if s.signed_at else "",
                "image": _read_bytes(s.image_path)}
    if slots is None:
        return [one(r) for r in rows]
    out = []
    for slot in slots:
        hit = next((r for r in rows if r.slot_key == slot.get("key")), None)
        out.append(one(hit, slot.get("role")) if hit else {
            "role": slot.get("role"), "signer_name": "", "printed_name": slot.get("name") or None,
            "signed_at": "", "image": None, "unsigned": True})
    return out


def _doc_signatures(db: Session, kind: str, id_: int) -> list:
    col = Signature.inspection_id if kind == "inspection" else Signature.coordination_id
    return db.query(Signature).filter(col == id_).order_by(Signature.id).all()


def _parse_signatures(lst) -> list:
    """舊流程（signing 不是 true）送來的簽名先全部驗過，壞一張就整張單不存。"""
    out = []
    for s in lst or []:
        if not isinstance(s, dict):
            fail(400, "簽名格式錯誤")
        out.append((s, *_decode_data_url(s.get("image"))))
    return out


def _save_signatures(db: Session, parsed: list, user: dict, inspection_id=None,
                     coordination_id=None) -> int:
    n = 0
    for s, ext, raw in parsed:
        db.add(_fit(Signature(
            inspection_id=inspection_id, coordination_id=coordination_id,
            role=s.get("role") or "檢查人員", signer_id=user["id"],
            signer_name=s.get("signer_name") or user.get("name") or "",
            image_path=_save_signature(ext, raw))))
        n += 1
    return n


# ---------------------------------------------------------------------------
# PDF 產出
# ---------------------------------------------------------------------------
def render_inspection_pdf(db: Session, id_: int) -> Optional[str]:
    i = db.get(Inspection, id_)
    if not i:
        return None
    site = db.get(Site, i.site_id)
    form = db.get(FormTemplate, i.form_code)
    owner = db.get(User, i.inspector_id)
    insp = {
        "id": i.id, "inspect_date": i.inspect_date, "location": i.location, "weather": i.weather,
        "submitted_at": i.submitted_at, "building": i.building, "revision": i.revision,
        "vendor_name": i.vendor_name, "site_name": site.name if site else "",
        "form_title": form.title if form else i.form_code,
        # 共用帳號下帳號名稱代表不了實際檢查人，以填報時填寫的姓名優先
        "inspector_name": i.inspector_name or (owner.display_name if owner else ""),
    }
    results = [{"seq": it.seq, "category": it.category, "text": it.text, "result": r.result,
                "remark": r.remark}
               for r, it in (db.query(InspectionResult, FormItem)
                             .join(FormItem, FormItem.id == InspectionResult.item_id)
                             .filter(InspectionResult.inspection_id == id_)
                             .order_by(FormItem.seq, InspectionResult.id).all())]
    findings = _doc_findings(db, "inspection", id_)
    sigs = _hydrate_signatures(_doc_signatures(db, "inspection", id_), _slots_of(i.sign_slots))
    data = pdfmod.build_inspection_pdf(insp, results, findings, sigs, finding_photos(findings))
    # 每版一個檔：修改紀錄留著舊版的路徑，重新完成簽核不能蓋掉它
    key = _write_pdf(f"INSP-{id_:06d}{f'-r{i.revision}' if i.revision else ''}.pdf", data)
    i.pdf_path = key
    db.commit()
    return key


def render_coordination_pdf(db: Session, id_: int) -> Optional[str]:
    c = db.get(Coordination, id_)
    if not c:
        return None
    site = db.get(Site, c.site_id)
    co = {k: getattr(c, k) for k in (
        "id", "building", "meeting_date", "work_date", "recorder_name", "submitted_at",
        "agreement_text", "patrol_text", "handling_text", "revision")}
    co["site_name"] = site.name if site else ""
    attendees = [{"work_item": a.work_item, "vendor_name": a.vendor_name or vname, "trade": a.trade,
                  "person_name": a.person_name, "employee_no": a.employee_no,
                  "work_content": a.work_content}
                 for a, vname in (db.query(CoordinationAttendee, Vendor.name)
                                  .outerjoin(Vendor, Vendor.id == CoordinationAttendee.vendor_id)
                                  .filter(CoordinationAttendee.coordination_id == id_)
                                  .order_by(CoordinationAttendee.id).all())]
    findings = _doc_findings(db, "coordination", id_)
    sigs = _hydrate_signatures(_doc_signatures(db, "coordination", id_), _slots_of(c.sign_slots))
    data = pdfmod.build_coordination_pdf(co, attendees, findings, sigs, finding_photos(findings))
    key = _write_pdf(f"COORD-{id_:06d}{f'-r{c.revision}' if c.revision else ''}.pdf", data)
    c.pdf_path = key
    db.commit()
    return key


def _render(db: Session, kind: str, id_: int) -> Optional[str]:
    return (render_inspection_pdf if kind == "inspection" else render_coordination_pdf)(db, id_)


def _serve_pdf_key(key: str):
    full = _upload_abs(key)
    if not full or not os.path.isfile(full):
        fail(404, "PDF 檔案不存在")
    return _pdf_response(full, os.path.basename(full))


def _serve_pdf(db: Session, kind: str, id_: int):
    doc = db.get(Inspection if kind == "inspection" else Coordination, id_)
    key = doc.pdf_path if doc else None
    full = _upload_abs(key) if key else None
    # 已完成但 PDF 沒產成（或檔案不見了）：看的時候補產
    if doc and doc.status == "submitted" and not (full and os.path.isfile(full)):
        try:
            key = _render(db, kind, id_)
        except Exception:                   # noqa: BLE001
            db.rollback()
            traceback.print_exc()
            fail(500, "PDF 產生失敗，請稍後再試")
    if not key:
        fail(404, "PDF 尚未產生")
    return _serve_pdf_key(key)


# ---------------------------------------------------------------------------
# 建立單據
# ---------------------------------------------------------------------------
def _write_results(db: Session, id_: int, results) -> None:
    for r in results or []:
        item_id = _int_or_none(r.get("item_id")) if isinstance(r, dict) else None
        if not item_id:
            fail(400, "檢查項目錯誤")
        db.add(_fit(InspectionResult(
            inspection_id=id_, item_id=item_id, day=_int_or_none(r.get("day")),
            result=r.get("result") or "na", remark=_s(r.get("remark")))))


def _write_attendees(db: Session, id_: int, attendees) -> None:
    for a in attendees or []:
        if not isinstance(a, dict):
            continue
        db.add(_fit(CoordinationAttendee(
            coordination_id=id_, work_item=_s(a.get("work_item")),
            vendor_id=_int_or_none(a.get("vendor_id")), vendor_name=_s(a.get("vendor_name")),
            trade=_s(a.get("trade")), person_name=_s(a.get("person_name")),
            employee_no=_s(a.get("employee_no")), work_content=_s(a.get("work_content")))))


def _scope_cond(column, user) -> tuple:
    """依工地隔離的查詢條件（放進 .filter(*…)）：管理員沒有條件，其他人只限看得到的工地。"""
    return site_scope.condition(column, user)


def _need_doc_site(db: Session, user, kind: str, id_: int) -> None:
    """單據不在這個人看得到的工地 → 404（與查無此單同一句，不洩漏別的工地有這張單）。"""
    if site_scope.scope(user) is None:
        return
    if not site_scope.allowed(user, _doc_site(db, f"{kind}:{id_}")):
        fail(404, "查無此單據")


def _site_id(b: dict, user) -> int:
    """填單的工地。只能填自己綁的工地（管理員不限；site_scope）。"""
    sid = _int_or_none(b.get("site_id"))
    if not sid:
        fail(400, "請選擇工地")
    site_scope.need_site(user, sid, "工地")
    return sid


@router.post("/api/inspections")
def create_inspection(payload: dict = Body(...), db: Session = Depends(get_db),
                      user=Depends(need_login)):
    b = payload
    tpl = db.get(FormTemplate, str(b.get("form_code"))) if b.get("form_code") else None
    if not tpl:
        fail(400, "表單代碼錯誤")
    building = _building(b)
    # signing＝進入多人簽核：內容鎖定、完成簽核才算送出並產生 PDF。
    # 切換前（FORMS_ONPREM 沒開）內網沒有簽核入口：照舊直接送出並產 PDF，
    # 否則單子會停在簽核中、待簽清單又被藏起來，沒人找得回來
    signing = b.get("signing") is True and forms_onprem()
    inspector = str(b.get("inspector_name") or "").strip() or None
    vendor = str(_nn(b.get("vendor_name"), "")).strip()[:64] or None
    sigs = [] if signing else _parse_signatures(b.get("signatures"))
    insp = Inspection(
        site_id=_site_id(b, user), building=building, form_code=tpl.form_code,
        inspect_date=_parse_date(b.get("inspect_date"), date.today()),
        location=_s(b.get("location")), weather=_s(b.get("weather")), inspector_id=user["id"],
        inspector_name=inspector, vendor_name=vendor,
        status="signing" if signing else "submitted",
        submitted_at=None if signing else datetime.now(),
        sign_slots=json.dumps(inspection_slots(inspector, vendor), ensure_ascii=False) if signing else None,
        revision=0,
    )
    db.add(_fit(insp))
    db.flush()
    _write_results(db, insp.id, b.get("results"))
    finding_ids = []
    for f in b.get("findings") or []:
        if not isinstance(f, dict):
            continue
        # 缺失沿用表單的棟別：缺失是在填這張表時發現的，棟別必然相同
        finding_ids.append(insert_finding(
            db, {**f, "source": "inspection", "location": _nn(f.get("location"), insp.location),
                 "building": insp.building},
            user, site_id=insp.site_id, inspection_id=insp.id))
    n_sigs = _save_signatures(db, sigs, user, inspection_id=insp.id)
    db.commit()
    _learn(db, insp.site_id, [{"vendor": vendor}], b.get("findings"))

    if signing:
        return {"ok": True, "inspection_id": insp.id, "finding_ids": finding_ids,
                "sign_url": _sign_url("inspection", insp.id)}
    try:
        key = render_inspection_pdf(db, insp.id)
    except Exception:                       # noqa: BLE001  單已存好；PDF 之後看的時候會補產
        db.rollback()
        traceback.print_exc()
        key = None
    return {"ok": True, "inspection_id": insp.id,
            "pdf_url": f"/api/inspections/{insp.id}/pdf" if key else None,
            "finding_ids": finding_ids, "signatures": n_sigs}


@router.post("/api/coordinations")
def create_coordination(payload: dict = Body(...), db: Session = Depends(get_db),
                        user=Depends(need_login)):
    b = payload
    building = _building(b)
    signing = b.get("signing") is True and forms_onprem()   # 同 create_inspection
    attendees = [a for a in (b.get("attendees") or []) if isinstance(a, dict)]
    sigs = [] if signing else _parse_signatures(b.get("signatures"))
    co = Coordination(
        site_id=_site_id(b, user), building=building,
        meeting_date=_parse_date(b.get("meeting_date"), date.today()),
        work_date=_parse_date(b.get("work_date"), date.today()),
        weather=_s(b.get("weather")), agreement_text=_s(b.get("agreement_text")),
        patrol_text=_s(b.get("patrol_text")), handling_text=_s(b.get("handling_text")),
        recorder_name=str(b.get("recorder_name") or "").strip() or None,
        status="signing" if signing else "submitted",
        submitted_at=None if signing else datetime.now(), created_by=user["id"],
        sign_slots=json.dumps(coordination_slots(attendees), ensure_ascii=False) if signing else None,
        revision=0,
    )
    db.add(_fit(co))
    db.flush()
    _write_attendees(db, co.id, attendees)
    finding_ids = []
    for f in b.get("findings") or []:
        if not isinstance(f, dict):
            continue
        # 補登紙本時，缺失的發現時間預設跟隨該單的作業日期
        d = {"found_at": f"{b['work_date']}T09:00:00+08:00" if b.get("work_date") else None}
        d.update(f)
        d.update(source="coordination", building=co.building)
        finding_ids.append(insert_finding(db, d, user, site_id=co.site_id, coordination_id=co.id))
    _save_signatures(db, sigs, user, coordination_id=co.id)
    db.commit()
    _learn(db, co.site_id, _attendee_rows(attendees), b.get("findings"))

    if signing:
        return {"ok": True, "coordination_id": co.id, "finding_ids": finding_ids,
                "sign_url": _sign_url("coordination", co.id)}
    try:
        render_coordination_pdf(db, co.id)
    except Exception:                       # noqa: BLE001
        db.rollback()
        traceback.print_exc()
    return {"ok": True, "coordination_id": co.id,
            "pdf_url": f"/api/coordinations/{co.id}/pdf", "finding_ids": finding_ids}


# ---------------------------------------------------------------------------
# 清單
# ---------------------------------------------------------------------------
def _counts(db: Session, col, ids: list, *cond) -> dict:
    if not ids:
        return {}
    return dict(db.query(col, func.count()).filter(col.in_(ids), *cond).group_by(col).all())


def _days(v, default: int = 30) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


@router.get("/api/inspections")
def list_inspections(days: Optional[str] = "30", site_id: Optional[str] = None,
                     db: Session = Depends(get_db), user=Depends(need_login)):
    q = (db.query(Inspection, Site.name, FormTemplate.title, User.display_name)
         .join(Site, Site.id == Inspection.site_id)
         .join(FormTemplate, FormTemplate.form_code == Inspection.form_code)
         .join(User, User.id == Inspection.inspector_id)
         .filter(Inspection.inspect_date >= date.today() - timedelta(days=_days(days)),
                 Inspection.status != "void"))
    q = site_scope.filter_site(q, Inspection.site_id, user)
    sid = _int_or_none(site_id)
    if sid:
        q = q.filter(Inspection.site_id == sid)
    rows = q.order_by(Inspection.inspect_date.desc(), Inspection.id.desc()).limit(300).all()
    ids = [i.id for i, *_ in rows]
    items = _counts(db, InspectionResult.inspection_id, ids)
    fails = _counts(db, InspectionResult.inspection_id, ids, InspectionResult.result == "fail")
    return [{
        "id": i.id, "form_code": i.form_code, "inspect_date": _date_only(i.inspect_date),
        "location": i.location, "status": i.status, "pdf_key": _public_key(i.pdf_path), "site": site,
        "site_id": i.site_id, "building": i.building, "form_title": title,
        "inspector": i.inspector_name or uname, "item_count": items.get(i.id, 0),
        "fail_count": fails.get(i.id, 0),
        "pdf_url": f"/api/inspections/{i.id}/pdf" if i.pdf_path else None,
    } for i, site, title, uname in rows]


@router.get("/api/coordinations")
def list_coordinations(days: Optional[str] = "30", db: Session = Depends(get_db),
                       user=Depends(need_login)):
    rows = (site_scope.filter_site(db.query(Coordination, Site.name).join(Site, Site.id == Coordination.site_id),
                                   Coordination.site_id, user)
            .filter(Coordination.work_date >= date.today() - timedelta(days=_days(days)),
                    Coordination.status != "void")
            .order_by(Coordination.work_date.desc(), Coordination.id.desc()).limit(200).all())
    att = _counts(db, CoordinationAttendee.coordination_id, [c.id for c, _ in rows])
    return [{
        "id": c.id, "work_date": _date_only(c.work_date), "status": c.status,
        "pdf_key": _public_key(c.pdf_path), "site_id": c.site_id, "building": c.building, "site": site,
        "attendee_count": att.get(c.id, 0),
        "pdf_url": f"/api/coordinations/{c.id}/pdf" if c.pdf_path else None,
    } for c, site in rows]


def _like_esc(q: str) -> str:
    """LIKE 的 % _ \\ 要跳脫（SQL Server 連 [ 也是萬用字元），配 escape="\\" 用。"""
    return re.sub(r"([\\%_\[])", r"\\\1", q)


def _like(q: str) -> str:
    """包含 q（萬用字元已跳脫），否則輸入「100%」會變成萬用字元。"""
    return "%" + _like_esc(q) + "%"


@router.get("/api/records")
def list_records(request: Request, db: Session = Depends(get_db), user=Depends(need_login)):
    """已填單據：自主檢查表＋協議巡視表合併成一張清單，依日期區間、單別、表單、棟別篩選；
    關鍵字比對填表人、地點、表單名、廠商、參加人員、缺失內容、協議事項。"""
    sp = request.query_params
    to = sp.get("to") if _is_iso_date(sp.get("to")) else date.today().isoformat()
    frm = (sp.get("from") if _is_iso_date(sp.get("from"))
           else (date.fromisoformat(to) - timedelta(days=30)).isoformat())
    d_from, d_to = date.fromisoformat(frm), date.fromisoformat(to)
    kind = sp.get("kind") if sp.get("kind") in ("inspection", "coordination") else ""
    form_code = (sp.get("form_code") or "").strip()
    building = (sp.get("building") or "").strip()
    site_id = _int_or_none(sp.get("site_id"))
    # 沒指定狀態時不列作廢的單，要看才選
    status = sp.get("status") if sp.get("status") in ("signing", "submitted", "void") else ""
    q = (sp.get("q") or "").strip()[:50]
    pat = _like(q) if q else ""

    def like(col):
        return col.ilike(pat, escape="\\")

    def finding_hit(fk):
        return exists().where(and_(
            fk, or_(like(Finding.description), like(Finding.responsible_person),
                    Finding.vendor_id.in_(db.query(Vendor.id).filter(like(Vendor.name))))))

    merged = []
    if kind in ("", "inspection"):
        iq = (db.query(Inspection, Site.name, FormTemplate.title, User.display_name)
              .join(Site, Site.id == Inspection.site_id)
              .join(FormTemplate, FormTemplate.form_code == Inspection.form_code)
              .join(User, User.id == Inspection.inspector_id)
              .filter(Inspection.status == status if status else Inspection.status != "void",
                      Inspection.inspect_date >= d_from, Inspection.inspect_date <= d_to))
        iq = site_scope.filter_site(iq, Inspection.site_id, user)
        if site_id:
            iq = iq.filter(Inspection.site_id == site_id)
        if building:
            iq = iq.filter(Inspection.building == building)
        if form_code:
            iq = iq.filter(Inspection.form_code == form_code)
        if pat:
            iq = iq.filter(or_(like(Inspection.inspector_name), like(Inspection.location),
                               like(Inspection.vendor_name), like(FormTemplate.title),
                               finding_hit(Finding.inspection_id == Inspection.id)))
        rows = iq.order_by(Inspection.inspect_date.desc(), Inspection.id.desc()).limit(201).all()
        ids = [i.id for i, *_ in rows]
        fails = _counts(db, InspectionResult.inspection_id, ids, InspectionResult.result == "fail")
        nf = _counts(db, Finding.inspection_id, ids)
        for i, site, title, uname in rows:
            merged.append((i.inspect_date, i.id, {
                "kind": "inspection", "id": i.id, "date": _date_only(i.inspect_date),
                "building": i.building, "site": site, "title": title, "form_code": i.form_code,
                "person": i.inspector_name or uname, "location": i.location, "status": i.status,
                "revision": i.revision, "can_alter": _can_alter(user, i.inspector_id),
                "no": _doc_no("inspection", i.id), "fail_count": fails.get(i.id, 0),
                "finding_count": nf.get(i.id, 0), "attendee_count": None,
                "pdf_url": f"/api/inspections/{i.id}/pdf" if i.pdf_path else None}))
    if kind in ("", "coordination") and not form_code:
        cq = (db.query(Coordination, Site.name).join(Site, Site.id == Coordination.site_id)
              .filter(Coordination.status == status if status else Coordination.status != "void",
                      Coordination.work_date >= d_from, Coordination.work_date <= d_to))
        cq = site_scope.filter_site(cq, Coordination.site_id, user)
        if site_id:
            cq = cq.filter(Coordination.site_id == site_id)
        if building:
            cq = cq.filter(Coordination.building == building)
        if pat:
            att_hit = exists().where(and_(
                CoordinationAttendee.coordination_id == Coordination.id,
                or_(like(CoordinationAttendee.vendor_name), like(CoordinationAttendee.person_name),
                    like(CoordinationAttendee.work_item), like(CoordinationAttendee.work_content),
                    CoordinationAttendee.vendor_id.in_(db.query(Vendor.id).filter(like(Vendor.name))))))
            cq = cq.filter(or_(like(Coordination.recorder_name), like(Coordination.agreement_text),
                               like(Coordination.handling_text), att_hit,
                               finding_hit(Finding.coordination_id == Coordination.id)))
        rows = cq.order_by(Coordination.work_date.desc(), Coordination.id.desc()).limit(201).all()
        ids = [c.id for c, _ in rows]
        nf = _counts(db, Finding.coordination_id, ids)
        na = _counts(db, CoordinationAttendee.coordination_id, ids)
        for c, site in rows:
            merged.append((c.work_date, c.id, {
                "kind": "coordination", "id": c.id, "date": _date_only(c.work_date),
                "building": c.building, "site": site, "title": COORD_TITLE, "form_code": None,
                "person": c.recorder_name, "location": None, "status": c.status,
                "revision": c.revision, "can_alter": _can_alter(user, c.created_by),
                "no": _doc_no("coordination", c.id), "fail_count": None,
                "finding_count": nf.get(c.id, 0), "attendee_count": na.get(c.id, 0),
                "pdf_url": f"/api/coordinations/{c.id}/pdf" if c.pdf_path else None}))
    merged.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return {"from": frm, "to": to, "truncated": len(merged) > 200,
            "rows": [r for _, _, r in merged[:200]]}


# ---------------------------------------------------------------------------
# 多人分次簽核
# ---------------------------------------------------------------------------
def _load_sign_doc(db: Session, kind: str, id_: int) -> Optional[dict]:
    if kind == "inspection":
        r = (db.query(Inspection, Site.name, FormTemplate.title)
             .join(Site, Site.id == Inspection.site_id)
             .join(FormTemplate, FormTemplate.form_code == Inspection.form_code)
             .filter(Inspection.id == id_).first())
        if not r:
            return None
        i, site, title = r
        return {"id": i.id, "date": i.inspect_date, "building": i.building, "location": i.location,
                "status": i.status, "sign_slots": i.sign_slots, "pdf_key": i.pdf_path,
                "revision": i.revision, "owner": i.inspector_id, "person": i.inspector_name,
                "site": site, "title": title, "no": _doc_no(kind, id_)}
    r = (db.query(Coordination, Site.name).join(Site, Site.id == Coordination.site_id)
         .filter(Coordination.id == id_).first())
    if not r:
        return None
    c, site = r
    return {"id": c.id, "date": c.work_date, "building": c.building, "status": c.status,
            "sign_slots": c.sign_slots, "pdf_key": c.pdf_path, "revision": c.revision,
            "owner": c.created_by, "person": c.recorder_name, "agreement_text": c.agreement_text,
            "handling_text": c.handling_text, "site": site, "title": COORD_TITLE,
            "no": _doc_no(kind, id_)}


def _doc_key(kind: str, id_: int) -> str:
    return f"{kind}:{id_}"


@router.get("/api/sign/pending", dependencies=[Depends(need_forms_onprem)])
def pending_signs(db: Session = Depends(get_db), user=Depends(need_login)):
    ins = (db.query(Inspection, Site.name, FormTemplate.title)
           .join(Site, Site.id == Inspection.site_id)
           .join(FormTemplate, FormTemplate.form_code == Inspection.form_code)
           .filter(Inspection.status == "signing", *_scope_cond(Inspection.site_id, user))
           .order_by(Inspection.created_at.desc()).limit(100).all())
    cos = (db.query(Coordination, Site.name).join(Site, Site.id == Coordination.site_id)
           .filter(Coordination.status == "signing", *_scope_cond(Coordination.site_id, user))
           .order_by(Coordination.created_at.desc()).limit(100).all())
    rows = ([("inspection", i, i.inspect_date, site, title, i.inspector_name) for i, site, title in ins]
            + [("coordination", c, c.work_date, site, COORD_TITLE, c.recorder_name) for c, site in cos])
    rows.sort(key=lambda r: r[1].created_at or datetime.min, reverse=True)
    rows = rows[:100]
    keys = [_doc_key(k, d.id) for k, d, *_ in rows]
    signed = _counts(db, Signature.doc_key, keys)
    return [{
        "kind": k, "id": d.id, "date": _date_only(day), "building": d.building, "site": site,
        "title": title, "person": person, "signed": signed.get(_doc_key(k, d.id), 0),
        "total": len(_slots_of(d.sign_slots) or []), "url": _sign_url(k, d.id),
    } for k, d, day, site, title, person in rows]


def _check_kind(kind: str):
    if kind not in ("inspection", "coordination"):
        fail(404, "Not Found")


@router.api_route("/api/sign/{kind}/{doc_id}", methods=["GET", "POST"], dependencies=[Depends(need_forms_onprem)])
def sign_doc(kind: str, doc_id: int, payload: Optional[dict] = Body(None),
             db: Session = Depends(get_db), user=Depends(need_login), request: Request = None):
    _check_kind(kind)
    return _handle_sign(db, user, kind, doc_id, "", request.method, payload)


@router.api_route("/api/sign/{kind}/{doc_id}/{action}", methods=["GET", "POST"], dependencies=[Depends(need_forms_onprem)])
def sign_action(kind: str, doc_id: int, action: str, payload: Optional[dict] = Body(None),
                db: Session = Depends(get_db), user=Depends(need_login), request: Request = None):
    _check_kind(kind)
    if action not in ("sign", "undo", "finish", "void"):
        fail(404, "Not Found")
    return _handle_sign(db, user, kind, doc_id, action, request.method, payload)


def _handle_sign(db: Session, user: dict, kind: str, id_: int, action: str, method: str,
                 payload: Optional[dict]):
    _need_doc_site(db, user, kind, id_)
    doc = _load_sign_doc(db, kind, id_)
    if not doc:
        fail(404, "查無此單據")
    key = _doc_key(kind, id_)
    slots = _slots_of(doc["sign_slots"]) or []

    if not action and method == "GET":
        sigs = db.query(Signature).filter(Signature.doc_key == key).all()
        col = Finding.inspection_id if kind == "inspection" else Finding.coordination_id
        findings = [{"description": f.description, "responsible_person": f.responsible_person,
                     "vendor": vname}
                    for f, vname in (db.query(Finding, Vendor.name)
                                     .outerjoin(Vendor, Vendor.id == Finding.vendor_id)
                                     .filter(col == id_).order_by(Finding.id).all())]
        attendees = ([{"vendor_name": a.vendor_name, "person_name": a.person_name,
                       "work_content": a.work_content}
                      for a in (db.query(CoordinationAttendee)
                                .filter(CoordinationAttendee.coordination_id == id_)
                                .order_by(CoordinationAttendee.id).all())]
                     if kind == "coordination" else [])
        revisions = (db.query(FormRevision).filter(FormRevision.doc_key == key)
                     .order_by(FormRevision.rev.desc()).all())
        by_slot = {s.slot_key: s for s in sigs}
        return {
            "revisions": [{"rev": r.rev, "reason": r.reason, "edited_name": r.edited_name,
                           "at": _minute(r.created_at),
                           "pdf_url": f"/api/revisions/{r.id}/pdf" if r.pdf_path else None}
                          for r in revisions],
            "kind": kind, "id": id_, "no": doc["no"], "title": doc["title"],
            "date": _date_only(doc["date"]), "site": doc["site"], "revision": doc["revision"],
            "building": doc["building"], "location": doc.get("location"), "person": doc["person"],
            "status": doc["status"], "agreement_text": doc.get("agreement_text"),
            "handling_text": doc.get("handling_text"), "attendees": attendees,
            "findings": findings,
            "pdf_url": f"/api/{kind}s/{id_}/pdf" if doc["pdf_key"] else None,
            "slots": [{**s, "signed": s.get("key") in by_slot,
                       "signer_name": by_slot[s["key"]].signer_name if s.get("key") in by_slot else None,
                       "signed_at": _minute(by_slot[s["key"]].signed_at) if s.get("key") in by_slot else None}
                      for s in slots],
        }
    if method != "POST":
        fail(405, "方法不支援")
    # 已完成的單填錯也要能作廢；其他動作只在簽核中
    voidable = action == "void" and doc["status"] == "submitted"
    if doc["status"] != "signing" and not voidable:
        fail(409, "這張單已完成簽核或已作廢，請重新整理")
    b = payload or {}
    # 頁面開著時內容可能被改過：簽名是對看到的內容負責，舊頁面不能簽到新內容上
    if _num(b, "revision") != doc["revision"]:
        fail(409, STALE_DOC)

    if action == "sign":
        slot = next((s for s in slots if s.get("key") == b.get("slot_key")), None)
        if not slot:
            fail(400, "沒有這個簽名欄")
        name = str(_nn(b.get("signer_name"), "")).strip()
        if not name or len(name) > 32:
            fail(400, "請填寫簽名人姓名")
        image = str(_nn(b.get("image"), ""))
        if not image.startswith("data:image/png;base64,"):
            fail(400, "簽名格式錯誤")
        # 同一份單出現一模一樣的簽名圖，就是同一張圖被重複送出，不是另一個人簽的
        digest = hashlib.sha256(image.encode("utf-8")).hexdigest()
        same = db.query(Signature.role).filter(Signature.doc_key == key,
                                               Signature.image_hash == digest).first()
        if same:
            fail(409, f"這個簽名和「{same[0]}」完全相同，請本人重新簽名")
        ext, raw = _decode_data_url(image, png_only=True)
        path = _save_signature(ext, raw)
        try:
            db.add(_fit(Signature(
                inspection_id=id_ if kind == "inspection" else None,
                coordination_id=id_ if kind == "coordination" else None,
                role=slot["role"], signer_id=user["id"], signer_name=name, image_path=path,
                doc_key=key, slot_key=slot["key"], image_hash=digest)))
            db.commit()
        except IntegrityError:
            db.rollback()
            _remove_upload(path)
            fail(409, "這一格剛被別人簽了，請重新整理")
        return {"ok": True}

    if action == "undo":
        slot_key = str(_nn(b.get("slot_key"), ""))
        sig = db.query(Signature).filter(Signature.doc_key == key, Signature.slot_key == slot_key).first()
        if sig and sig.signer_id != user["id"] and not _can_alter(user, doc["owner"]):
            fail(403, "僅簽名的帳號、填表人、職安人員或主管可清除簽名")
        db.query(Signature).filter(Signature.doc_key == key, Signature.slot_key == slot_key) \
            .delete(synchronize_session=False)
        db.commit()
        return {"ok": True}

    if action == "finish":
        n = db.query(func.count(Signature.id)).filter(Signature.doc_key == key).scalar() or 0
        if not n:
            fail(400, "至少要有一個人簽名才能完成")
        # 全部簽完任何帳號都能按（最後一位可能換裝置）；留空格提前完成會讓 PDF 標未簽，要有權限
        if n < len(slots) and not _can_alter(user, doc["owner"]):
            fail(403, "還有未簽的格子，僅填表人、職安人員或主管可提前完成")
        model = Inspection if kind == "inspection" else Coordination
        # PDF 印提交時間，要先寫；狀態等 PDF 產好才改：產檔失敗，單據還在簽核中，再按一次就好
        # 走 ORM 物件而不是批次 UPDATE：產 PDF 時 db.get 會拿到同一個（已載入的）物件，
        # 批次更新不會改到它，PDF 的提交時間就會印成「－」
        db.get(model, id_).submitted_at = datetime.now()
        db.commit()
        try:
            _render(db, kind, id_)
        except Exception:                   # noqa: BLE001
            db.rollback()
            traceback.print_exc()
            fail(500, "PDF 產生失敗，單據仍在簽核中，請再按一次完成簽核")
        done = db.query(model).filter(model.id == id_, model.status == "signing",
                                      model.revision == doc["revision"]).update(
            {model.status: "submitted", model.updated_at: datetime.now()}, synchronize_session=False)
        db.commit()
        if not done:
            fail(409, STALE_DOC)
        return {"ok": True, "pdf_url": f"/api/{kind}s/{id_}/pdf"}

    if action == "void":
        if not _can_alter(user, doc["owner"]):
            fail(403, "僅填表人、職安人員或主管可作廢")
        reason = str(_nn(b.get("reason"), "")).strip()
        if not reason:
            fail(400, "請填寫作廢原因")
        if len(reason) > 200:
            fail(400, "作廢原因請在 200 字以內")
        # 內容、簽名與缺失整份留進修改紀錄，稽核才查得到作廢了什麼、誰作廢的
        rev = doc["revision"] + 1
        snapshot = _edit_data(db, kind, id_)
        if not _save_revision(db, kind, id_, snapshot, rev, f"作廢：{reason}", user):
            fail(409, STALE_DOC)
        # 這張單開出的缺失一起移除，否則重填後會重複。已結案的經過覆驗，留著不動
        col = Finding.inspection_id if kind == "inspection" else Finding.coordination_id
        db.query(Finding).filter(col == id_, Finding.status != "closed") \
            .delete(synchronize_session=False)
        model = Inspection if kind == "inspection" else Coordination
        db.query(model).filter(model.id == id_).update(
            {model.status: "void", model.revision: rev, model.updated_at: datetime.now()},
            synchronize_session=False)
        db.commit()
        return {"ok": True}
    fail(404, "找不到簽核動作")


# ---------------------------------------------------------------------------
# 修改已填單據：開新版。舊內容、舊簽名、舊 PDF 存進 form_revisions，單據回到簽核中。
# ---------------------------------------------------------------------------
def _edit_data(db: Session, kind: str, id_: int) -> Optional[dict]:
    """單據完整內容：帶回表單用，也是修改前的快照。"""
    col = Finding.inspection_id if kind == "inspection" else Finding.coordination_id
    findings = [{
        "id": f.id, "item_id": f.item_id, "description": f.description,
        "hazard_code": f.hazard_code, "hazard_label": f.hazard_label, "severity": f.severity,
        "location": f.location, "vendor_id": f.vendor_id, "vendor": vname,
        "responsible_person": f.responsible_person, "action_type": f.action_type,
        "dispositions": parse_dispositions(f.dispositions, f.action_type),
        "penalty": None if f.penalty is None else float(f.penalty),
        "due_date": _date_only(f.due_date), "fix_note": f.fix_note,
        "photo_before": f.photo_before, "photo_after": f.photo_after, "status": f.status,
    } for f, vname in (db.query(Finding, Vendor.name)
                       .outerjoin(Vendor, Vendor.id == Finding.vendor_id)
                       .filter(col == id_).order_by(Finding.id).all())]
    if kind == "inspection":
        h = db.get(Inspection, id_)
        if not h:
            return None
        results = [{"item_id": r.item_id, "result": r.result, "remark": r.remark}
                   for r in (db.query(InspectionResult)
                             .filter(InspectionResult.inspection_id == id_)
                             .order_by(InspectionResult.id).all())]
        return {"id": h.id, "site_id": h.site_id, "building": h.building, "form_code": h.form_code,
                "inspect_date": _date_only(h.inspect_date), "location": h.location,
                "weather": h.weather, "inspector_name": h.inspector_name,
                "vendor_name": h.vendor_name, "status": h.status, "revision": h.revision,
                "pdf_key": h.pdf_path, "owner": h.inspector_id,
                "results": results, "findings": findings}
    h = db.get(Coordination, id_)
    if not h:
        return None
    attendees = [{"work_item": a.work_item, "vendor_id": a.vendor_id, "vendor_name": a.vendor_name,
                  "trade": a.trade, "person_name": a.person_name, "employee_no": a.employee_no,
                  "work_content": a.work_content}
                 for a in (db.query(CoordinationAttendee)
                           .filter(CoordinationAttendee.coordination_id == id_)
                           .order_by(CoordinationAttendee.id).all())]
    return {"id": h.id, "site_id": h.site_id, "building": h.building,
            "meeting_date": _date_only(h.meeting_date), "work_date": _date_only(h.work_date),
            "weather": h.weather, "agreement_text": h.agreement_text,
            "handling_text": h.handling_text, "recorder_name": h.recorder_name,
            "status": h.status, "revision": h.revision, "pdf_key": h.pdf_path,
            "owner": h.created_by, "attendees": attendees, "findings": findings}


def _save_revision(db: Session, kind: str, id_: int, data: dict, rev: int, reason: str,
                   user: dict) -> bool:
    """舊內容、舊簽名名單與舊 PDF 存進 form_revisions。回 False＝這一版已經有人先存了。
    必須是這次交易的第一筆寫入：撞唯一索引時整筆 rollback，不能連帶丟掉別的變更。"""
    sigs = [{"role": s.role, "signer_name": s.signer_name,
             "signed_at": s.signed_at.isoformat() if s.signed_at else None,
             "image_key": s.image_path}
            for s in _doc_signatures(db, kind, id_)]
    try:
        db.add(_fit(FormRevision(
            doc_key=_doc_key(kind, id_), rev=rev, reason=reason, edited_by=user["id"],
            edited_name=user.get("name"),
            snapshot=json.dumps({**data, "signatures": sigs}, ensure_ascii=False, default=str),
            pdf_path=data.get("pdf_key"))))
        db.flush()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _sync_findings(db: Session, kind: str, id_: int, lst, user: dict, base: dict) -> None:
    """缺失依 id 對回去，保留單號與改善進度。已結案的不動；表單上拿掉的刪除，新增的開新單。"""
    col = Finding.inspection_id if kind == "inspection" else Finding.coordination_id
    old = {f.id: f for f in db.query(Finding).filter(col == id_).all()}
    keep = set()
    for f in lst or []:
        if not isinstance(f, dict):
            continue
        fid = _int_or_none(f.get("id"))
        prev = old.get(fid) if fid else None
        if not prev:
            d = {"found_at": f"{base['date']}T09:00:00+08:00"}   # 補登的缺失跟著單據日期
            d.update(f)
            d.update(id=None, source=base["source"], building=base["building"],
                     location=_nn(f.get("location"), base.get("location")))
            insert_finding(db, d, user, site_id=base["site_id"],
                           inspection_id=id_ if kind == "inspection" else None,
                           coordination_id=id_ if kind == "coordination" else None)
            continue
        keep.add(prev.id)
        if prev.status == "closed":
            continue
        disp, onsite, action, penalty = _disposition_of(f)
        # 處置從「之後改善」改成「立即改善」就算改善完成；反過來回到改善中。沒換類型維持原狀態：
        # 被覆驗退回的缺失改個錯字，不能跳回待複驗
        changed = (prev.action_type == "onsite") != onsite
        status = prev.status if not changed else ("fixed" if onsite else "open")
        fx = f.get("fix_note")
        note = (_s(fx) if not changed
                else (fx or ONSITE_NOTE) if onsite
                else (None if fx == ONSITE_NOTE else _s(fx)))
        prev.description = _s(f.get("description")) or ""
        prev.hazard_code = _s(_nn(f.get("hazard_code"), "OTHER"))
        prev.hazard_label = _s(_nn(f.get("hazard_label"), "其他"))
        prev.severity = _s(_nn(f.get("severity"), "minor"))
        loc = _nn(f.get("location"), base.get("location"))
        if loc is not None:
            prev.location = _s(loc)
        prev.building = base["building"]
        prev.vendor_id = _int_or_none(f.get("vendor_id"))
        prev.responsible_person = _s(f.get("responsible_person"))
        prev.action_type = action
        prev.dispositions = ",".join(disp)
        prev.penalty = penalty
        prev.due_date = None if onsite else _parse_date(f.get("due_date"))
        prev.fix_note = note
        prev.photo_before = _s(f.get("photo_before"))
        prev.photo_after = _s(f.get("photo_after"))
        prev.status = status
        prev.fixed_at = None if status == "open" else (prev.fixed_at or prev.found_at)
        _fit(prev)
    for o in old.values():
        if o.id not in keep and o.status != "closed":
            db.delete(o)
    db.flush()


@router.api_route("/api/edit/{kind}/{doc_id}", methods=["GET", "POST"], dependencies=[Depends(need_forms_onprem)])
def edit_doc(kind: str, doc_id: int, payload: Optional[dict] = Body(None),
             db: Session = Depends(get_db), user=Depends(need_login), request: Request = None):
    _check_kind(kind)
    _need_doc_site(db, user, kind, doc_id)
    data = _edit_data(db, kind, doc_id)
    if not data:
        fail(404, "查無此單據")
    if data["status"] == "void":
        fail(409, "這張單已作廢，不能修改")
    if request.method == "GET":
        # 搬遷來的列存伺服器絕對路徑，回給瀏覽器前遮掉（同已填單據清單）；
        # 原值留給下面 _save_revision 存舊版
        return {**data, "pdf_key": _public_key(data["pdf_key"])}
    if not _can_alter(user, data["owner"]):
        fail(403, "僅填表人、職安人員或主管可修改")
    b = payload or {}
    if _num(b, "revision") != data["revision"]:
        fail(409, STALE_DOC)
    reason = str(_nn(b.get("reason"), "")).strip()
    if not reason:
        fail(400, "請填寫修改原因")
    if len(reason) > 200:
        fail(400, "修改原因請在 200 字以內")
    building = _building(b)

    # 先存舊版：兩人同時修改時後者在這裡被擋下（同一筆交易，後面任何一步失敗全部還原）
    rev = data["revision"] + 1
    if not _save_revision(db, kind, doc_id, data, rev, reason, user):
        fail(409, STALE_DOC)

    sig_col = Signature.inspection_id if kind == "inspection" else Signature.coordination_id
    if kind == "inspection":
        inspector = str(_nn(b.get("inspector_name"), "")).strip() or None
        vendor = str(_nn(b.get("vendor_name"), "")).strip()[:64] or None
        day = _parse_date(b.get("inspect_date")) or date.fromisoformat(data["inspect_date"])
        h = db.get(Inspection, doc_id)
        h.building, h.inspect_date = building, day
        h.location, h.weather = _s(b.get("location")), _s(b.get("weather"))
        h.inspector_name, h.vendor_name = inspector, vendor
        h.status, h.submitted_at, h.pdf_path = "signing", None, None
        h.sign_slots = json.dumps(inspection_slots(inspector, vendor), ensure_ascii=False)
        h.revision = rev
        _fit(h)
        db.query(Signature).filter(sig_col == doc_id).delete(synchronize_session=False)
        db.query(InspectionResult).filter(InspectionResult.inspection_id == doc_id) \
            .delete(synchronize_session=False)
        _write_results(db, doc_id, b.get("results"))
        _sync_findings(db, kind, doc_id, b.get("findings"), user,
                       {"site_id": data["site_id"], "building": building,
                        "location": _s(b.get("location")), "source": "inspection",
                        "date": day.isoformat()})
        db.commit()
        _learn(db, data["site_id"], [{"vendor": vendor}], b.get("findings"))
    else:
        attendees = [a for a in (b.get("attendees") or []) if isinstance(a, dict)]
        work = _parse_date(b.get("work_date")) or date.fromisoformat(data["work_date"])
        h = db.get(Coordination, doc_id)
        h.building = building
        h.meeting_date = _parse_date(b.get("meeting_date")) or date.fromisoformat(data["meeting_date"])
        h.work_date, h.weather = work, _s(b.get("weather"))
        h.agreement_text, h.handling_text = _s(b.get("agreement_text")), _s(b.get("handling_text"))
        h.recorder_name = str(_nn(b.get("recorder_name"), "")).strip() or None
        h.status, h.submitted_at, h.pdf_path = "signing", None, None
        h.sign_slots = json.dumps(coordination_slots(attendees), ensure_ascii=False)
        h.revision = rev
        _fit(h)
        db.query(Signature).filter(sig_col == doc_id).delete(synchronize_session=False)
        db.query(CoordinationAttendee).filter(CoordinationAttendee.coordination_id == doc_id) \
            .delete(synchronize_session=False)
        _write_attendees(db, doc_id, attendees)
        _sync_findings(db, kind, doc_id, b.get("findings"), user,
                       {"site_id": data["site_id"], "building": building, "source": "coordination",
                        "date": work.isoformat()})
        db.commit()
        _learn(db, data["site_id"], _attendee_rows(attendees), b.get("findings"))
    return {"ok": True, "revision": rev, "sign_url": _sign_url(kind, doc_id)}


# ---------------------------------------------------------------------------
# PDF 取回
# ---------------------------------------------------------------------------
@router.get("/api/inspections/{doc_id}/pdf")
def inspection_pdf(doc_id: int, db: Session = Depends(get_db), user=Depends(need_login)):
    _need_doc_site(db, user, "inspection", doc_id)
    return _serve_pdf(db, "inspection", doc_id)


@router.get("/api/coordinations/{doc_id}/pdf")
def coordination_pdf(doc_id: int, db: Session = Depends(get_db), user=Depends(need_login)):
    _need_doc_site(db, user, "coordination", doc_id)
    return _serve_pdf(db, "coordination", doc_id)


@router.get("/api/revisions/{rev_id}/pdf")
def revision_pdf(rev_id: int, db: Session = Depends(get_db), user=Depends(need_login)):
    r = db.get(FormRevision, rev_id)
    if not r or not r.pdf_path or not site_scope.allowed(user, _doc_site(db, r.doc_key)):
        fail(404, "這一版沒有 PDF")
    return _serve_pdf_key(r.pdf_path)


# ---------------------------------------------------------------------------
# 缺失改善紀錄 PDF（按需產生、不存檔）。篩選條件與 main.list_findings 相同——改一邊要一起改
# ---------------------------------------------------------------------------
@router.get("/api/findings/report")
def findings_report(days: int = 30, site_id: Optional[str] = None, status: Optional[str] = None,
                    overdue: Optional[str] = None, db: Session = Depends(get_db),
                    user=Depends(need_login)):
    q = (db.query(Finding, Site.name, Vendor.name).join(Site, Site.id == Finding.site_id)
         .outerjoin(Vendor, Vendor.id == Finding.vendor_id)
         .filter(Finding.found_at >= datetime.now() - timedelta(days=days)))
    q = site_scope.filter_site(q, Finding.site_id, user)
    sid = _int_or_none(site_id)
    if sid:
        q = q.filter(Finding.site_id == sid)
    if status == "unclosed":
        q = q.filter(Finding.status.in_(("open", "fixed")))
    elif status:
        q = q.filter(Finding.status == status)
    overdue_only = overdue == "true"
    if overdue_only:
        q = q.filter(Finding.action_type == "scheduled", Finding.due_date.isnot(None),
                     ~Finding.status.in_(("verified", "closed")), Finding.due_date < date.today())
    rows = q.order_by(Finding.found_at.desc()).limit(500).all()
    out = [shape_finding(f, site, vname) for f, site, vname in rows]
    # 條件和畫面上的清單相同：看到什麼就匯出什麼
    # 標題的工地：選了工地，看得到才印名稱（不然等於讓人用編號查出別的工地叫什麼）；
    # 沒選時，非管理員印看得到的那幾個工地，不能寫「全部工地」
    scope = site_scope.scope(user)
    if sid:
        shown = [sid] if site_scope.allowed(user, sid) else []
    else:
        shown = sorted(scope) if scope is not None else []
    if shown:
        site = "、".join(n for (n,) in db.query(Site.name).filter(Site.id.in_(shown))
                        .order_by(Site.sort_order, Site.id))
    else:
        site = "" if scope is None and not sid else "（沒有可看的工地）"
    labels = {"unclosed": "未結案", "open": "改善中", "fixed": "待複驗", "closed": "已結案"}
    filt = "　".join(x for x in (
        site or "全部工地", "全部期間" if days >= 3650 else f"近 {days} 日",
        labels.get(status, "") if status else "", "只看逾期" if overdue_only else "") if x)
    data = pdfmod.build_finding_report_pdf(filt, out, finding_photos(out, lambda k: upload_visible(db, user, k)))
    return _pdf_response(data, "findings-report.pdf")


# ---------------------------------------------------------------------------
# 雲端格式的檔案網址 /api/file/<key>：雲端搬來的照片、簽名欄位存的是這種網址，
# 共用的前端照原樣放進 <img src>。對到 UPLOAD_DIR/<key>（地端上傳另走 /uploads/<子路徑>）。
# ---------------------------------------------------------------------------
_FILE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".webp": "image/webp", ".pdf": "application/pdf"}


def _doc_site(db: Session, doc_key: str):
    """'inspection:12'／'coordination:12' → 那張單的 site_id（查不到回 None）。"""
    kind, _, sid = str(doc_key or "").partition(":")
    model = {"inspection": Inspection, "coordination": Coordination}.get(kind)
    if not model or not sid.isdigit():
        return None
    return db.query(model.site_id).filter(model.id == int(sid)).scalar()


def upload_visible(db: Session, user, path_or_key) -> bool:
    """上傳資料夾裡的這個檔，這個人能不能開（依工地隔離，見 site_scope）。管理員一律可以。

    - pdf/：檔名有規則（INSP-000001.pdf），一定要對到單據或修改紀錄、而且是自己工地的
    - cctv/：監視器截圖，工務所共用（同監視器頁）
    - photos/、signatures/：對得到缺失照片、簽名紀錄的，照那筆的工地；
      監視器確認時存的照片（…-cctv-<編號>.jpg）檔名有規則，對不到紀錄就不給。
      其他對不到紀錄的（剛上傳還沒送出、或存在單據內容裡的照片）檔名是隨機 12 碼，
      只有看得到那張單的人拿得到網址，照常給
    - 其他資料夾：只有管理員
    """
    if site_scope.scope(user) is None:
        return True
    full = _upload_abs(path_or_key)
    if not full:
        return False
    root = os.path.realpath(UPLOAD_DIR)
    rel = os.path.relpath(full, root).replace("\\", "/")
    folder, _, name = rel.partition("/")
    # 監視器截圖有日期子資料夾、搬遷來的 PDF 在 pdf/cloud/；其他資料夾只有一層
    if not name or ("/" in name and folder not in ("cctv", "pdf")):
        return False
    if folder == "cctv":
        # cctv/<工地代碼>/<日期>/<檔名>：看截圖所在工地的工務所（看不到別的工務所的截圖）
        return site_scope.sees_project(db, user, code=name.split("/", 1)[0])

    # LIKE 的萬用字元用反斜線跳脫（ESCAPE 子句 SQL Server、SQLite 都認；工地檢視器用 SQLite）
    def like(col, pat):
        return col.like(pat, escape="\\")

    def tail(col):
        """欄位存的路徑以這個檔的「完整相對路徑」結尾。只比檔名的話，搬遷來的 pdf/cloud/INSP-000003.pdf
        會跟地端 pdf/INSP-000003.pdf 對在一起，別的工地的檔就開得了。斜線、反斜線兩種寫法都認。"""
        return or_(col == rel, like(col, "%" + _like_esc("/" + rel)),
                   like(col, "%" + _like_esc("\\" + rel.replace("/", "\\"))))
    if folder == "pdf":
        sites = [s for (s,) in db.query(Inspection.site_id).filter(tail(Inspection.pdf_path))]
        sites += [s for (s,) in db.query(Coordination.site_id).filter(tail(Coordination.pdf_path))]
        sites += [_doc_site(db, k) for (k,) in db.query(FormRevision.doc_key).filter(tail(FormRevision.pdf_path))]
        return any(site_scope.allowed(user, s) for s in sites)
    if folder == "photos":
        # 監視器確認時存的照片檔名有規則（日期-cctv-編號），屬於監視器所在的工務所：一律照工務所判斷，
        # 不看缺失的照片欄——那一欄是使用者自己填的文字，別的工地的人把這個檔名寫進自己的缺失，
        # 就能「認領」別人的照片
        if "-cctv-" in name:
            from .cctv_hazards import finding_site
            m = re.search(r"-cctv-(\d+)\.", name)
            code = finding_site(db, int(m.group(1))) if m else None
            if not code:                  # 對不到初判項目（舊檔、資料已清）：照第一個監視器工地的工務所
                from .cctv import snap_site_code
                code = snap_site_code()
            return site_scope.sees_project(db, user, code=code)
        has = "%" + _like_esc(name) + "%"
        sites = [s for (s,) in db.query(Finding.site_id).filter(
            or_(like(Finding.photo_before, has), like(Finding.photo_after, has)))]
        if sites:
            return any(site_scope.allowed(user, s) for s in sites)
        return True
    if folder == "signatures":
        rows = db.query(Signature.inspection_id, Signature.coordination_id).filter(
            tail(Signature.image_path)).all()
        if not rows:
            return True
        for iid, cid in rows:
            s = (db.query(Inspection.site_id).filter(Inspection.id == iid).scalar() if iid
                 else db.query(Coordination.site_id).filter(Coordination.id == cid).scalar() if cid else None)
            if site_scope.allowed(user, s):
                return True
        return False
    return False


@router.get("/api/file/{key:path}")
def get_file(key: str, db: Session = Depends(get_db), user=Depends(need_login)):
    full = _upload_abs(key)
    if not full or not os.path.isfile(full) or not upload_visible(db, user, key):
        fail(404, "檔案不存在")
    return FileResponse(full, media_type=_FILE_TYPES.get(os.path.splitext(full)[1].lower(),
                                                         "application/octet-stream"),
                        headers={"cache-control": "private, max-age=3600",
                                 "x-content-type-options": "nosniff"})
