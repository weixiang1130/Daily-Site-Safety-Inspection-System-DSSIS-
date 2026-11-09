# -*- coding: utf-8 -*-
"""各 API 模組共用的相依：資料庫連線、登入檢查。

放在獨立模組，而不是 main.py：搬自雲端的路由分在 forms_flow、form_options_api、
worklog_api、admin_api 幾個檔，它們若從 main 匯入，會跟 main 匯入它們形成循環。
"""
from fastapi import HTTPException, Request

from .auth import current_user, require_role
from .db import SessionLocal

STAFF_ROLES = ("safety", "manager", "admin")   # 職安以上：改內容、作廢、覆驗、排除


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def need_login(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="請先登入")
    return user


def need_role(request: Request, *roles):
    """登入且角色符合（admin 一律通過），否則 403。"""
    user = need_login(request)
    if not require_role(user, *roles):
        raise HTTPException(status_code=403, detail="權限不足")
    return user
