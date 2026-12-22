# -*- coding: utf-8 -*-
"""身分驗證。

兩種模式（環境變數 AUTH_MODE）：

local（預設）：帳號 + 密碼（PBKDF2-SHA256）。雲端、工地檢視器、測試都用這個。
ad：地端在公司內網時，用公司 AD 帳號密碼登入。
    - 密碼交給 Windows 的 LogonUser 驗證（主機必須已加入公司網域），
      本系統不存、不記錄 AD 密碼。
    - **AD 只負責「是不是本人」，權限仍看 users 表**：AD 驗證過、但 users 表
      沒有這個帳號 → 擋下，請職安管理單位開通（角色與工地必須由人指定，
      不能 AD 一驗過就自動給權限）。
    - users 表裡有本機密碼的帳號（例如 admin）照舊可用本機密碼登入，
      當 AD 連不到時的備援。只走 AD 的帳號 password_hash 存 AD_PASSWORD_MARK。

session 存在簽章 cookie，與驗證方式無關。
"""
import hashlib
import hmac
import os
import secrets

from fastapi import Request
from sqlalchemy import func

from .db import SessionLocal, Site, User

AUTH_MODE = (os.environ.get("AUTH_MODE") or "local").strip().lower()
if AUTH_MODE not in ("local", "ad"):
    print(f"[auth] 警告：AUTH_MODE={AUTH_MODE!r} 無法辨識，改用 local。")
    AUTH_MODE = "local"
# 網域名稱不寫在程式碼裡：預設用主機自己所在的網域（服務帳號登入時也是同一個），
# 要指定別的網域才設 AD_DOMAIN。
AD_DOMAIN = (os.environ.get("AD_DOMAIN") or os.environ.get("USERDOMAIN") or "").strip()
# 只走 AD 的帳號在 password_hash 存這個值。開頭是 "!"，verify_password 永遠不成立，
# 所以不會被本機密碼登入；同步用的系統帳號也用 "!" 開頭，但不是這個值，AD 也登不進去。
AD_PASSWORD_MARK = "!ad"
# 依 ERP 自動判定開通的帳號（app/erp_authz.py）：每次登入重新判定角色與工地
AD_AUTO_MARK = "!ad-auto"


class LoginError(Exception):
    """要把具體原因告訴使用者的登入失敗（帳號鎖定、密碼過期、未開通…）。
    一般的帳密錯誤不用這個，統一回「帳號或密碼錯誤」，不透露帳號存不存在。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

ITERATIONS = 120_000
SESSION_COOKIE = "safety_session"
# 未設定時用「每次啟動隨機產生」的金鑰，而不是固定的預設字串。
# 固定預設值印在公開 repo 裡，等於任何人都能偽造 session（含 admin）——
# 「忘記設定」的失敗模式必須是 session 重啟後失效（麻煩但安全），
# 不能是門戶大開。正式部署仍應設定 SECRET_KEY，讓 session 跨重啟存活。
SECRET_KEY = os.environ.get("SECRET_KEY") or ""
if not SECRET_KEY:
    import secrets as _secrets
    SECRET_KEY = _secrets.token_hex(32)
    print("[auth] 警告：未設定 SECRET_KEY，已改用本次啟動的隨機金鑰。"
          "重啟後所有登入將失效；正式環境請務必設定。")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iters))
    return hmac.compare_digest(dk.hex(), digest)


def normalize_account(raw: str) -> str:
    """使用者可能輸入 帳號、網域\\帳號 或 帳號@網域，一律取出帳號本身、轉小寫。"""
    s = (raw or "").strip()
    if "\\" in s:
        s = s.rsplit("\\", 1)[1]
    if "@" in s:
        s = s.split("@", 1)[0]
    return s.lower()


# 帳密錯、帳號鎖定／停用／過期一律回同一句話：LogonUser 在密碼錯時也會回報這些帳號狀態，
# 分開講的話，沒登入的人就能拿來探測某帳號存不存在、是否被鎖。實際原因只寫伺服器日誌。
LOGIN_FAILED_MSG = "帳號或密碼錯誤。若確定密碼正確，帳號可能被鎖定、停用或密碼過期，請洽資訊單位"
# 跟帳號無關、可以照實說的錯誤（連不到網域）
_AD_ERRORS = {
    1311: (503, "連不到公司網域，請稍後再試；急用請改用本機帳號"),
    1355: (503, "連不到公司網域，請稍後再試；急用請改用本機帳號"),
}
# 只寫進日誌、方便查修的帳號狀態
_AD_STATE_LOG = {1909: "已鎖定", 1330: "密碼過期", 1907: "須變更密碼", 1331: "已停用",
                 1793: "帳號過期", 1327: "登入限制", 1328: "非允許時段", 1326: "帳密錯誤"}


def _logon_user(account: str, domain: str, password: str) -> None:
    """呼叫 Windows LogonUser 驗證 AD 帳密，成功就回 None，失敗丟 pywintypes.error。
    獨立成一個函式，測試時才能替換掉、不必真的打網域。"""
    import win32security  # 只有 ad 模式、只有 Windows 才需要 pywin32

    handle = win32security.LogonUser(
        account, domain or None, password,
        win32security.LOGON32_LOGON_NETWORK,  # 只驗證身分，不需要特殊權限
        win32security.LOGON32_PROVIDER_DEFAULT)
    handle.Close()


def ad_verify(account: str, password: str) -> bool:
    """AD 帳密對不對。帳密錯回 False；鎖定、過期、連不到網域等丟 LoginError。"""
    try:
        import pywintypes
    except ImportError:
        raise LoginError(503, "這台主機無法使用公司帳號登入（缺少 pywin32）")
    try:
        _logon_user(account, AD_DOMAIN, password)
        return True
    except pywintypes.error as e:
        code = e.winerror
        if code == 1385:
            # 1385＝這台電腦不給這個帳號「網路登入」（群組原則常見）。密碼其實已驗過才會
            # 走到這個錯誤，但不能就此放行——改交給公司網域控制站驗一次（見 winauth.ldap_verify）。
            # 本機的 SSPI 驗證一樣算登入這台電腦，實測同樣被擋（0x8009030C），所以不用。
            return _dc_verify(account, password)
        print(f"[auth] AD 登入失敗：{account}（代碼 {code}{'，' + _AD_STATE_LOG[code] if code in _AD_STATE_LOG else ''}）")
        if code in _AD_ERRORS:
            status, msg = _AD_ERRORS[code]
            raise LoginError(status, msg)
        return False


# 網域控制站用的網域完整名稱：預設取主機所在網域，要指定才設 AD_DNS_DOMAIN
AD_DNS_DOMAIN = (os.environ.get("AD_DNS_DOMAIN") or os.environ.get("USERDNSDOMAIN") or "").strip()


def _dc_verify(account: str, password: str) -> bool:
    from . import winauth
    if not AD_DNS_DOMAIN:
        raise LoginError(503, "無法連到公司網域控制站（未設定 AD_DNS_DOMAIN）")
    try:
        name = winauth.ldap_verify(AD_DNS_DOMAIN, account, AD_DOMAIN, password)
    except PermissionError:
        print(f"[auth] AD 登入失敗（網域控制站）：{account}（帳密錯誤）")
        return False
    except OSError as e:
        print(f"[auth] AD 登入失敗（網域控制站）：{account}（{e}）")
        raise LoginError(503, "連不到公司網域，請稍後再試；急用請改用本機帳號")
    # 網域控制站認定的身分必須正是「公司網域\這個帳號」：防止匿名或 Guest
    if name.lower() != f"{AD_DOMAIN}\\{account}".lower():
        print(f"[auth] AD 登入拒絕（網域控制站）：{account} 驗證出的身分是 {name}")
        return False
    return True


def _local_hash(user) -> bool:
    return bool(user.password_hash) and not user.password_hash.startswith("!")


def authenticate(username: str, password: str):
    """驗證帳密，成功回 User，帳密錯回 None，其他原因丟 LoginError。"""
    if not password:
        return None
    db = SessionLocal()
    try:
        # 注意：布林欄位請用 == True，不要用 .is_(True)。
        # .is_(True) 在 SQL Server 會編譯成 `IS 1`，T-SQL 不支援此語法。
        if AUTH_MODE != "ad":
            user = db.query(User).filter(
                User.username == username, User.active == True).first()  # noqa: E712
            if user and verify_password(password, user.password_hash):
                return user
            return None

        account = normalize_account(username)
        if not account:
            return None
        user = db.query(User).filter(func.lower(User.username) == account).first()
        # 本機密碼優先：admin 等本機帳號不是 AD 帳號，AD 連不到時也還能登入
        if user and user.active and _local_hash(user) and verify_password(password, user.password_hash):
            return user
        if not ad_verify(account, password):
            return None
        return _ad_account_user(db, user, account)
    finally:
        db.close()


def _ad_account_user(db, user, account: str):
    """AD 已確認是本人之後，對到本系統的帳號。密碼登入與 Windows 自動登入共用這條規則。

    1. 手動開通（"!ad"）優先：照 users 表的角色與工地。
    2. 其餘依 ERP 自動判定（app/erp_authz.py），通過就建立或更新帳號（"!ad-auto"）。
    本機帳號（例如 admin）、系統帳號不接受 AD 身分：否則網域裡剛好有同名帳號的人，
    就能拿自己的 AD 身分登入成那個本機帳號。
    """
    if user and user.password_hash not in (AD_PASSWORD_MARK, AD_AUTO_MARK):
        raise LoginError(403, "這個帳號不是公司帳號登入，請改用帳號密碼")
    if user and not user.active:
        raise LoginError(403, "本系統帳號已停用，請洽職安管理單位")
    if user and user.password_hash == AD_PASSWORD_MARK:
        return user

    from . import erp_authz
    # 角色與工地一定要查 ERP 權限檢視表；人資 API 只補人員資料，單有它判定不了
    if not erp_authz.configured():
        print(f"[auth] AD 驗證通過但未開通：{account}")
        raise LoginError(403, "公司帳號驗證成功，但尚未開通本系統，請洽職安管理單位")
    primary = os.environ.get("PRIMARY_SITE_CODE", "").strip()
    try:
        dec = erp_authz.decide(account, primary)
    except erp_authz.ErpUnavailable as e:
        print(f"[auth] 權限判定失敗（擋下）：{account}：{e}")
        raise LoginError(503, "暫時無法查詢人員與權限資料，請稍後再試；急用請洽職安管理單位")
    if not dec["role"]:
        print(f"[auth] 權限判定拒絕：{account} 停在{dec['stopped_at']}："
              f"部門={dec['dept']!r} ERP={dec['erp']} 未對應專案={dec['unmapped']}")
        hint = f"（人員資料部門：{dec['dept']}）" if dec["dept"] else ""
        raise LoginError(403, dec["reason"] + hint)

    site_id = None
    if dec["site_code"]:
        site = db.query(Site).filter(Site.code == dec["site_code"], Site.active == True).first()  # noqa: E712
        if not site:
            print(f"[auth] AUTH_PROJECT_SITES 指到不存在或停用的工地：{dec['site_code']}")
            raise LoginError(403, f"工地 {dec['site_code']} 不在本系統，請洽職安管理單位")
        site_id = site.id
    if not user:
        user = User(username=account, active=True)
        db.add(user)
    user.password_hash = AD_AUTO_MARK
    user.display_name = (dec["name"] or account)[:64]
    user.employee_no = (dec["emp_no"] or None) and dec["emp_no"][:32]
    user.role = dec["role"]
    user.site_id = site_id
    db.commit()
    db.refresh(user)
    print(f"[auth] 自動判定：{account} → {dec['role']}／{dec['site_code'] or '全部工地'}（{dec['source']}）")
    return user


def diagnose_ad_account(account: str) -> dict:
    """只診斷、不寫入：AD 已確認是本人之後，照 _ad_account_user 同一套規則走一遍，回報每段結果。
    給 /api/whoami/windows（登不進去的人也能看卡在哪）與查修用；不建帳號、不改角色、不開 session。"""
    from . import erp_authz
    account = normalize_account(account)
    out = {"account": account, "stage_person": None, "stage_role": None,
           "result": "會被擋下", "role": None, "site_code": None, "reason": ""}
    db = SessionLocal()
    try:
        user = db.query(User).filter(func.lower(User.username) == account).first()
        if user and user.password_hash not in (AD_PASSWORD_MARK, AD_AUTO_MARK):
            out["reason"] = "同名的是本機帳號，不接受公司帳號登入（請改用該帳號的本機密碼）"
            return out
        if user and not user.active:
            out["reason"] = "本系統帳號已停用（ad_users enable 可重新啟用）"
            return out
        if user and user.password_hash == AD_PASSWORD_MARK:
            site = db.get(Site, user.site_id) if user.site_id else None
            out.update(result="可登入", role=user.role, site_code=site.code if site else None,
                       stage_role="手動開通（優先於 ERP）", reason="手動開通的帳號")
            return out
        if not erp_authz.configured():
            out["reason"] = "沒設 ERP 連線，只有手動開通的帳號進得去"
            return out
        try:
            dec = erp_authz.decide(account, os.environ.get("PRIMARY_SITE_CODE", "").strip())
        except erp_authz.ErpUnavailable as e:
            out["reason"] = f"ERP 連不上（登入會回 503）：{e}"
            return out
        out["stage_person"] = {k: dec[k] for k in ("source", "emp_no", "name", "dept", "on_job")}
        out["stage_role"] = {k: dec[k] for k in ("erp", "unmapped", "stopped_at")}
        out["reason"] = dec["reason"]
        if not dec["role"]:
            return out
        if dec["site_code"] and not db.query(Site).filter(
                Site.code == dec["site_code"], Site.active == True).first():  # noqa: E712
            out["reason"] = f"判定的工地 {dec['site_code']} 不在本系統或已停用（AUTH_PROJECT_SITES）"
            return out
        out.update(result="可登入", role=dec["role"], site_code=dec["site_code"])
        return out
    finally:
        db.close()


def user_for_ad_account(account: str):
    """Windows 自動登入用：AD 帳號已由 Windows 驗證過，找出（或依 ERP 建立）本系統帳號。"""
    account = normalize_account(account)
    db = SessionLocal()
    try:
        user = db.query(User).filter(func.lower(User.username) == account).first()
        return _ad_account_user(db, user, account)
    finally:
        db.close()


VIEW_PROJECT_COOKIE = "sops_project"


def current_user(request: Request):
    """回傳目前登入者（dict），未登入回 None。

    管理員可以在登入時、版頭選「現在看哪個工務所」（2026-12-16，長官在兩個工務所之間切換）：
    選擇存在瀏覽器 cookie（頁面、圖片、PDF、CSV 下載都會自動帶上），這裡讀進來放在
    view_project，site_scope 據此把管理員當成那個工務所的人。值不是設定裡的工務所（或「全部」）
    就當沒選＝不限工地。只影響看的範圍，不改角色；回傳的是副本，不動登入資料本身。"""
    user = request.session.get("user")
    if user and user.get("role") == "admin":
        vp = (request.cookies.get(VIEW_PROJECT_COOKIE) or "").strip()
        if vp:
            from . import projects
            if vp in projects.primaries():
                return {**user, "view_project": vp}
    return user


def require_role(user, *roles) -> bool:
    if not user:
        return False
    if not roles:
        return True
    return user.get("role") in roles or user.get("role") == "admin"
