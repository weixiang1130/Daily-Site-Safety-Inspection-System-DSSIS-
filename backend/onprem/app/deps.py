# -*- coding: utf-8 -*-
"""各 API 模組共用的相依：資料庫連線、登入檢查。

放在獨立模組，而不是 main.py：搬自雲端的路由分在 forms_flow、form_options_api、
worklog_api、admin_api 幾個檔，它們若從 main 匯入，會跟 main 匯入它們形成循環。
"""
import os

from fastapi import HTTPException, Request

from .auth import current_user, require_role
from .db import SessionLocal

STAFF_ROLES = ("safety", "manager", "admin")   # 職安以上：改內容、作廢、覆驗、排除


def forms_onprem() -> bool:
    """填報是否已搬回內網（切換日才設 FORMS_ONPREM=true；測試站有設）。

    沒設時內網的單據是 sync_forms 從雲端同步來的副本，正本在雲端：
    在內網簽核、修改、作廢、改系統資料，下一輪同步不會補回，兩邊就對不上了。
    """
    return os.environ.get("FORMS_ONPREM", "").strip().lower() == "true"


def need_forms_onprem():
    """搬自雲端的寫入路由專用：切換前一律 404，不只是把畫面入口藏起來。"""
    if not forms_onprem():
        raise HTTPException(status_code=404, detail="此功能在內網尚未開放")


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
