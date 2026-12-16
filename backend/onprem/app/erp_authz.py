# -*- coding: utf-8 -*-
"""公司 AD 帳號登入後，依人員資料與 ERP 專案權限自動決定角色與工地。

身分鏈三段，任一段失敗就擋（fail-closed，連不上也不放行）：
  ① 認證：Windows 已驗證 AD 帳號（auth.py／winauth.py）
  ② 人員：AD 帳號 → 工號、姓名、部門、是否在職
         有設人資 API（HRAPI_URL＋HRAPI_KEY）就用它；沒設就查 ERP 庫的人員表
         （Budget.dbo.UserData，同一個唯讀帳號查得到）
  ③ 授權：部門清單＋ERP 權限檢視表（BI.dbo.vw_Acumatica_Permission，以工號查）
         → 角色＋工地

判定（第一個命中為準）：
  1. 部門逐字符合 AUTH_ADMIN_DEPTS            → admin（全部工地）
  2. 本系統工地對應的 ERP 專案上，角色依 AUTH_ROLE_MAP 換算，取權限最高的一個：
       Safety（職安）→ safety、Director（工地主任）→ manager、Engineer（工地工程師）→ engineer
  3. 都沒有 → 拒絕

ERP 專案代碼 → 本系統工地代碼用 AUTH_PROJECT_SITES 對應（例 {"131G":"BD04"}）。
一個人對到多個工地時，主場站與同一個工務所的工地（PRIMARY_SITE_CODE、BUILDING_LABELS、CCTV_SNAP_SITE）
優先（同一個工務所的工地本來就互通，群裡取權限最高的、同分才主場站）；角色一律是「那個工地」上的角色，
不會把別的專案的工地主任權限帶到工務所來。
users.site_id 只有一個欄位，而依工地隔離（app/site_scope.py）之後它決定這個人看得到哪些工地：
先取權限最高的話，掛主場站工程師、別的專案工地主任的人會被綁到別的專案，主場站整個看不到（2026-11-13 改）。

手動開通（ad_users add，password_hash＝"!ad"）一律優先於自動判定，用來處理例外
（例如現場職安在 ERP 只掛 Engineer、要手動升成 safety）。
自動判定的帳號存 "!ad-auto"，每次登入重新判定、更新角色與工地；被手動停用的不會被自動打開。
"""
import json
import os
import uuid

ROLE_RANK = {"engineer": 1, "inspector": 1, "manager": 2, "safety": 2, "admin": 3}
DEFAULT_ROLE_MAP = {"Safety": "safety", "Director": "manager", "Engineer": "engineer"}


class ErpUnavailable(Exception):
    """人員資料或 ERP 權限查不到（連線失敗、設定不完整）。一律擋下，不放行。"""


class Decision(dict):
    """判定結果與過程（給 /api/whoami 與失敗頁說明卡在哪一段）。
    鍵：account, emp_no, name, dept, on_job, source, erp, unmapped, role, site_code, stopped_at, reason"""


# ---------------------------------------------------------------- 設定
def _json_env(key: str, default):
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        print(f"[authz] {key} 不是合法 JSON，忽略")
        return default


def configured() -> bool:
    return bool(os.environ.get("ERP_DB_SERVER", "").strip() and os.environ.get("ERP_DB_USER", "").strip())


def project_sites() -> dict:
    return {str(k).strip().upper(): str(v).strip() for k, v in _json_env("AUTH_PROJECT_SITES", {}).items()}


def role_map() -> dict:
    return _json_env("AUTH_ROLE_MAP", DEFAULT_ROLE_MAP)


def admin_depts() -> set:
    # 逐字比對（只去頭尾空白）：全半形差一字就對不上，拒絕時失敗頁會顯示實際部門字串
    return {d.strip() for d in os.environ.get("AUTH_ADMIN_DEPTS", "").split(",") if d.strip()}


# ---------------------------------------------------------------- 資料來源
def _odbc_value(v: str) -> str:
    # 連線字串的值用 {} 包起來，密碼裡的 ; = 才不會被拆開；} 要寫成 }}
    return "{" + v.replace("}", "}}") + "}"


def _password() -> str:
    """ERP 唯讀帳號密碼。

    - 正式主機（APP_ENV 不是 development）：**只讀設定檔的 ERP_DB_PASS**。資訊處只用一個設定檔、
      不用環境變數；帳號是資訊處另發的服務帳號，密碼由資訊處保管輪替。設定檔用 NTFS 權限限制
      只有服務帳號與管理員讀得到（setup_onprem_host.ps1 -ServiceAccount 會設）。
      主機上殘留的 FINOPS_PWD 不採用，否則會靜靜蓋掉設定檔的密碼（守衛另外警告）。
    - 開發筆電：維持 Windows 使用者變數 FINOPS_PWD（與 FinOps 查詢共用的個人唯讀帳號），
      沒有才讀 ERP_DB_PASS。2026-08 外洩是因為密碼出現在命令列——防的是命令列、腳本與 git。"""
    from .config_guard import app_env
    if app_env() != "development":
        return os.environ.get("ERP_DB_PASS", "")
    return os.environ.get("FINOPS_PWD", "") or os.environ.get("ERP_DB_PASS", "")


def _connect():
    # 人資 API 模式也會走到這裡（權限檢視表只在 ERP）：設定不全要回「連不上」，不能丟 KeyError 變成 500
    if not configured():
        raise ErpUnavailable("未設定 ERP 資料庫連線（ERP_DB_SERVER／ERP_DB_USER）")
    if not _password():
        raise ErpUnavailable("找不到 ERP 唯讀帳號密碼（正式主機：設定檔 ERP_DB_PASS；開發筆電：Windows 使用者變數 FINOPS_PWD）")
    import pyodbc
    drivers = pyodbc.drivers()
    drv = os.environ.get("ERP_DB_DRIVER", "").strip() or next(
        (d for d in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server") if d in drivers), "SQL Server")
    # 預設驗證伺服器憑證：權限判定靠這條連線，若有人冒充 ERP 資料庫回假角色，就能自封管理員。
    # 伺服器用自簽憑證時，優先用 ERP_DB_SERVER_CERT 釘選那張憑證（ODBC Driver 18.1 以上）；
    # 真的只能略過驗證才設 ERP_DB_TRUST_CERT=yes（測試環境用，正式環境不要）。
    tls = "Encrypt=yes;"
    pinned = os.environ.get("ERP_DB_SERVER_CERT", "").strip()
    if pinned:
        tls += f"ServerCertificate={_odbc_value(pinned)};"
    elif os.environ.get("ERP_DB_TRUST_CERT", "").strip().lower() in ("yes", "true", "1"):
        tls += "TrustServerCertificate=yes;"
    else:
        tls += "TrustServerCertificate=no;"
    cs = (f"DRIVER={{{drv}}};SERVER={os.environ['ERP_DB_SERVER'].strip()};"
          f"UID={_odbc_value(os.environ['ERP_DB_USER'].strip())};PWD={_odbc_value(_password())};"
          "Database=BI;" + tls)
    try:
        conn = pyodbc.connect(cs, timeout=8)        # 這個只管登入逾時
    except pyodbc.Error as e:
        raise ErpUnavailable(f"連不上 ERP 資料庫（{type(e).__name__}）")
    conn.timeout = 10                               # 查詢逾時：ERP 卡住時登入不能跟著一直轉
    return conn


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "y", "yes")


def lookup_employee(account: str):
    """AD 帳號 → {emp_no, name, dept, on_job, source}；查無此人回 None。"""
    if os.environ.get("HRAPI_URL", "").strip() and os.environ.get("HRAPI_KEY", "").strip():
        return _lookup_hrapi(account)
    conn = _connect()
    try:
        row = conn.cursor().execute(
            "SELECT LTRIM(RTRIM(Id)), Name, DepName, Enabled FROM Budget.dbo.UserData "
            "WHERE LOWER(LTRIM(RTRIM(ADAccount))) = ?", account.lower()).fetchone()
    except Exception as e:
        raise ErpUnavailable(f"人員資料查詢失敗（{type(e).__name__}）")
    finally:
        conn.close()
    if not row:
        return None
    return {"emp_no": row[0], "name": (row[1] or "").strip(), "dept": (row[2] or "").strip(),
            "on_job": bool(row[3]), "source": "ERP 人員表"}


def _lookup_hrapi(account: str):
    """規格書 §6：POST GetEmployeeByAD。必須後端呼叫（金鑰不給前端）。"""
    import urllib.request
    from datetime import date, datetime
    body = json.dumps({"system": os.environ.get("HRAPI_SYSTEM", "").strip(),
                       "apiKey": os.environ["HRAPI_KEY"].strip(),
                       "sessionId": f"safetyops-{uuid.uuid4().hex[:12]}",
                       "id": account}).encode()
    req = urllib.request.Request(os.environ["HRAPI_URL"].strip(), data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        raise ErpUnavailable(f"人資 API 呼叫失敗（{type(e).__name__}）")
    if not data.get("status"):
        raise ErpUnavailable(f"人資 API 回報錯誤：{str(data.get('message') or '')[:80]}")
    rows = data.get("data") or []
    if not rows:
        return None
    # 回傳的那筆必須正是這個 AD 帳號：萬一人資 API 是模糊／前綴比對，才不會把人對到別的員工
    matches = [r for r in rows if str(r.get("adaccount") or "").strip().lower() == account.lower()]
    if len(matches) != 1:
        raise ErpUnavailable("人資 API 回傳的帳號與查詢的不符（或有多筆），已擋下")
    d = matches[0]
    on_job = _truthy(d.get("isOnJob"))
    leave = str(d.get("leaveDate") or "")[:10]
    if on_job and leave:
        try:
            ld = datetime.strptime(leave, "%Y-%m-%d").date()
            # 1990 年以前當作沒填的哨兵值；未來日期＝預告離職，到那天前仍可用
            if ld.year >= 1990 and ld <= date.today():
                on_job = False
        except ValueError:
            pass
    return {"emp_no": str(d.get("userId") or "").strip(), "name": str(d.get("userName") or "").strip(),
            "dept": str(d.get("deptName") or "").strip(), "on_job": on_job, "source": "人資 API"}


def erp_roles(emp_no: str, roles: list) -> list:
    """工號在 ERP 的 (專案代碼, 角色) 清單，只取 roles 內的角色。"""
    if not roles:
        return []
    conn = _connect()
    try:
        rows = conn.cursor().execute(
            "SELECT DISTINCT LTRIM(RTRIM(ProjectID)), RoleName FROM BI.dbo.vw_Acumatica_Permission "
            f"WHERE LTRIM(RTRIM(UserID)) = ? AND RoleName IN ({','.join('?' * len(roles))})",
            emp_no, *roles).fetchall()
    except Exception as e:
        raise ErpUnavailable(f"ERP 權限查詢失敗（{type(e).__name__}）")
    finally:
        conn.close()
    return [(str(p).upper(), str(r)) for p, r in rows]


# ---------------------------------------------------------------- 判定
def decide(account: str, primary_site: str = "") -> Decision:
    """依人員資料與 ERP 權限判定。連不上丟 ErpUnavailable；判定結果（含拒絕）放在 Decision。"""
    d = Decision(account=account, emp_no="", name="", dept="", on_job=None, source="",
                 erp=[], unmapped=[], role=None, site_code=None, stopped_at=None, reason="")
    emp = lookup_employee(account)
    if not emp:
        d.update(stopped_at="人員", reason="查無這個公司帳號的員工資料，請洽資訊單位")
        return d
    d.update(emp)
    if not emp["on_job"]:
        d.update(stopped_at="人員", reason="人員資料顯示已離職或帳號停用")
        return d
    if emp["dept"] in admin_depts():
        d.update(role="admin", site_code=None, reason=f"部門「{emp['dept']}」在管理員部門清單")
        return d

    rmap = role_map()
    psites = project_sites()
    pairs = erp_roles(emp["emp_no"], list(rmap)) if emp["emp_no"] else []
    d["erp"] = [f"{p}:{r}" for p, r in pairs]
    from . import projects
    from .site_scope import project_codes
    # 有工務所的工地優先；兩個工務所都有角色時，前面的工務所優先（第一個＝原本的三個鍵）——
    # 不然另一個工務所的角色較高就會把人從原本的工務所改綁過去，原本的工地全部看不到
    # （與 2026-11-13「主場站工程師兼別處主任仍綁主場站」同一個原則）。其次權限高低、是否主場站
    home = project_codes() | ({primary_site} if primary_site else set())
    heads = set(projects.primaries()) | ({primary_site} if primary_site else set())
    order = {c: i for i, g in enumerate(projects.groups()) for c in g["sites"]}
    if primary_site:
        order.setdefault(primary_site, 0)
    best = None   # (是否在工務所, 工務所先後, 權限高低, 是否主場站, 工地代碼, 角色)
    for proj, erp_role in pairs:
        site = psites.get(proj)
        if not site:
            if proj not in d["unmapped"]:
                d["unmapped"].append(proj)
            continue
        role = rmap.get(erp_role)
        if role not in ROLE_RANK:
            continue
        cand = (site in home, -order.get(site, len(order)), ROLE_RANK[role], site in heads, site, role)
        if best is None or cand[:4] > best[:4]:
            best = cand
    # 總部幕僚可能掛上百個專案：清單只留前 30 筆，避免失敗頁與日誌被洗版
    if len(d["unmapped"]) > 30:
        d["unmapped"] = d["unmapped"][:30] + [f"…共 {len(d['unmapped'])} 個"]
    if len(d["erp"]) > 30:
        d["erp"] = d["erp"][:30] + [f"…共 {len(d['erp'])} 筆"]
    if not best:
        d.update(stopped_at="授權",
                 reason="ERP 在本系統的工地沒有可用的角色（職安、工地主任、工地工程師），請洽職安管理單位")
        return d
    d.update(role=best[5], site_code=best[4], reason=f"ERP 角色換算為 {best[5]}（工地 {best[4]}）")
    return d
