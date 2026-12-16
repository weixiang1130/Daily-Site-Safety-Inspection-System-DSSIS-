# -*- coding: utf-8 -*-
"""上線組態守衛：設定錯就大聲講，不要靜默失敗。

地端最常見的問題是服務照常啟動、功能卻不對、也沒有任何錯誤訊息（資訊處交接須知 §2.2）。
serve.py 啟動前呼叫 check()：

- APP_ENV 不是 development（正式、測試主機）時：
  - **危險組態拒絕啟動**：SECRET_KEY 沒設或仍是範本字、資料庫退回 SQLite、資料根目錄沒設
  - **危險組態**另含：設了 ERP 連線卻沒有設定檔的 ERP_DB_PASS（全員查不到權限）；
    AUTH_MODE=ad 卻沒寫 AD_DOMAIN、或 AD_DOMAIN 寫成主機名稱（本機帳號可冒用）
  - **可疑組態印警告、照常啟動**：仍連 LocalDB、只聽本機、沒有 HTTPS、AUTH_MODE 不是 ad、
    看板免登入、沒設備份、內網填報開關沒寫、主機殘留環境變數 FINOPS_PWD、
    監視器沒設定或沒設判讀權杖、AD 模式沒寫 AD_DNS_DOMAIN、主機沒加入網域或加入的網域與 AD_DOMAIN 不同
- 逃生開關 ALLOW_INSECURE_CONFIG=true：危險組態也照常啟動，但每次啟動都點名警告
  （試裝時打開很容易一路帶進正式環境）。
- 判定用「不是 development」而不是「是 production」：取名 Prod、Staging、UAT 都會被檢查。
- APP_ENV 沒設＝development（開發筆電、測試站）：行為與以前完全相同，只印設定摘要。

只讀 os.environ（設定檔已由 envfile.load_env 載入），不印任何密碼。
"""
from __future__ import annotations

import os

PLACEHOLDERS = ("請填入", "change-me", "changeme", "xxx")


def review_token_ok(t: str) -> bool:
    """判讀入口權杖：32 字以上、不是範本字（照抄範本＝入口不開，免得權杖變成公開的範本字）。"""
    t = (t or "").strip()
    return len(t) >= 32 and not any(p in t for p in PLACEHOLDERS)


def _get(k: str) -> str:
    return (os.environ.get(k) or "").strip()


def app_env() -> str:
    return (_get("APP_ENV") or "development").lower()


def domain_join() -> tuple[bool, str] | None:
    """這台主機有沒有加入網域、加入哪個（NetBIOS 名稱）。查不到（非 Windows、API 失敗）回 None。
    Windows 自動登入要靠主機向網域控制站驗證，沒加入網域的主機只認得本機帳號。"""
    try:
        import ctypes
        buf, status = ctypes.c_wchar_p(), ctypes.c_int()
        api = ctypes.windll.netapi32
        if api.NetGetJoinInformation(None, ctypes.byref(buf), ctypes.byref(status)) != 0:
            return None
        name = buf.value or ""
        api.NetApiBufferFree(buf)
        return status.value == 3, name          # 3 = NetSetupDomainName（加入網域）；2 = 只有工作群組
    except Exception:                            # noqa: BLE001
        return None


def _ad_checks(danger: list[str], warn: list[str]) -> None:
    """AUTH_MODE=ad 的網域設定。程式在設定檔沒寫時會改讀「執行服務那個帳號」的 USERDOMAIN／USERDNSDOMAIN：
    開發筆電是本人登入所以剛好對；正式主機由服務帳號在排程下執行，可能抓到主機名稱或抓不到。"""
    ad = _get("AD_DOMAIN")
    host = _get("COMPUTERNAME")
    if not ad:
        danger.append("AUTH_MODE=ad 但設定檔沒有 AD_DOMAIN（公司網域簡稱）：會改用執行帳號的網域，"
                      "服務帳號在排程下可能抓到主機名稱或空值，所有人的 Windows 自動登入都會被判成「不是公司網域帳號」")
    elif host and ad.lower() == host.lower():
        danger.append("AD_DOMAIN 是這台主機的名稱：等於把主機的本機帳號當成公司帳號，"
                      "本機帳號只要與員工同名就能冒用。請填公司網域簡稱")
    if not _get("AD_DNS_DOMAIN"):
        warn.append("AUTH_MODE=ad 但設定檔沒有 AD_DNS_DOMAIN（公司網域完整名稱）：主機群組原則不給網路登入（1385）時，"
                    "帳密登入要改交網域控制站驗證，抓不到網域名稱就回 503")
    joined = domain_join()
    if joined is not None:
        is_domain, name = joined
        if not is_domain:
            warn.append("這台主機沒有加入網域：Windows 自動登入與公司帳密驗證都會失敗。請資訊處把主機加入公司網域")
        elif ad and name and name.lower() != ad.lower():
            warn.append(f"主機加入的網域（{name}）與 AD_DOMAIN 不同：除非兩個網域有信任關係，否則公司帳號驗證不過")


def _listen_text() -> str:
    """與 app/serve.py listen_sockets 同一套：0.0.0.0＝IPv4＋IPv6 雙堆疊，127.0.0.1＝本機 IPv4＋::1。"""
    host, port = _get("HOST") or "0.0.0.0", _get("PORT") or "8000"
    if host in ("0.0.0.0", "::"):
        return f"所有網卡 [::]:{port}（IPv4＋IPv6 雙堆疊；這台沒有 IPv6 時只聽 0.0.0.0）"
    if host in ("127.0.0.1", "localhost"):
        return f"只聽本機 127.0.0.1:{port}＋[::1]:{port}"
    return f"{host}:{port}"


def summary() -> list[str]:
    """啟動時印出的關鍵設定（不含密碼），讓資訊處可以逐項核對。"""
    from .db import MSSQL_DATABASE, MSSQL_SERVER, UPLOAD_DIR, IS_MSSQL, IS_SQLITE
    db = "SQLite" if IS_SQLITE else (f"{MSSQL_SERVER} / {MSSQL_DATABASE}" if IS_MSSQL and not _get("DATABASE_URL")
                                     else "DATABASE_URL")
    return [
        f"環境 APP_ENV={app_env()}",
        f"資料庫 {db}",
        f"資料根目錄 DATA_DIR={_get('DATA_DIR') or '（未設，資料在程式資料夾內）'}",
        f"上傳資料夾 {UPLOAD_DIR}",
        f"備份 {_get('BACKUP_DIR') or (_get('DATA_DIR') and '<DATA_DIR>/backup') or '（未設，不備份）'}",
        f"登入 AUTH_MODE={_get('AUTH_MODE') or 'local'}；內網填報 FORMS_ONPREM={_get('FORMS_ONPREM') or '（未設＝關）'}",
        f"監聽 {_listen_text()}；HTTPS {'有' if _get('TLS_CERT_FILE') else '無'}",
    ]


def check() -> tuple[list[str], list[str]]:
    """回 (危險, 可疑)。development 一律回空。"""
    if app_env() == "development":
        return [], []
    danger, warn = [], []
    sk = _get("SECRET_KEY")
    if not sk or any(p in sk for p in PLACEHOLDERS) or len(sk) < 32:
        danger.append("SECRET_KEY 沒設、太短或仍是範本字：每次重啟所有人都會被登出，且簽章可被猜。"
                      "請設 64 字的隨機字串（python -c \"import secrets;print(secrets.token_hex(32))\"）")
    if _get("DB_BACKEND").lower() == "sqlite" or _get("DATABASE_URL").startswith("sqlite"):
        danger.append("資料庫是 SQLite：正式主機要用 SQL Server（MSSQL_SERVER）")
    if not (_get("DATA_DIR") or _get("UPLOAD_DIR")):
        danger.append("DATA_DIR 沒設：照片、簽名、PDF 會寫進程式資料夾，換版或覆蓋時可能一起被刪。"
                      "請設 DATA_DIR（例 D:\\SafetyOps\\data）")

    if _get("ERP_DB_SERVER") and not _get("ERP_DB_PASS"):
        danger.append("有設 ERP_DB_SERVER 但設定檔沒有 ERP_DB_PASS：正式環境只讀設定檔的密碼，"
                      "所有公司帳號登入都會因查不到 ERP 權限而失敗（只有手動開通的帳號進得去）")

    server = _get("MSSQL_SERVER").lower()
    if not _get("DATABASE_URL") and (not server or "localdb" in server):
        warn.append("資料庫仍是 LocalDB：要有人登入才會啟動，主機登出後服務與排程會靜靜全部失敗。"
                    "正式主機請設 MSSQL_SERVER=.\\SQLEXPRESS 或公司 SQL Server")
    if _get("HOST") in ("127.0.0.1", "localhost"):
        warn.append("只監聽本機（HOST=127.0.0.1）：其他電腦一律連不上。前面有 IIS 反向代理才該這樣設")
    if not _get("TLS_CERT_FILE"):
        warn.append("沒有 HTTPS（TLS_CERT_FILE／TLS_KEY_FILE）：公司帳密登入時密碼在網路上明文傳送")
    if (_get("AUTH_MODE") or "local").lower() != "ad":
        warn.append("AUTH_MODE 不是 ad：用本機帳號登入，不是公司帳號")
    else:
        _ad_checks(danger, warn)
    if _get("PUBLIC_DASHBOARD").lower() == "true":
        warn.append("PUBLIC_DASHBOARD=true：任何連得到這台的人不用登入就看得到看板與缺失")
    if not (_get("BACKUP_DIR") or _get("DATA_DIR")):
        warn.append("沒設備份位置（BACKUP_DIR 或 DATA_DIR）：資料庫沒有每日備份")
    if _get("FINOPS_PWD"):
        warn.append("主機上有環境變數 FINOPS_PWD（開發筆電用）：正式環境不採用，ERP 密碼只讀設定檔的 "
                    "ERP_DB_PASS。請刪掉這個環境變數，免得之後有人以為改它就生效")
    if not _get("CCTV_SNAP_SOURCES"):
        warn.append("CCTV_SNAP_SOURCES 沒設：監視器即時六格、判讀結果、看板的監視器初判整個不出現（不會有錯誤訊息）")
    elif not review_token_ok(_get("CCTV_REVIEW_TOKEN")):
        warn.append("有監視器截圖但沒設 CCTV_REVIEW_TOKEN：截圖照拍，但沒有危害判讀（判讀在系統負責人的電腦上做，"
                    "要靠這個權杖連進來交回結果）。權杖要 32 字以上的隨機字串，範本字不算")
    if not _get("FORMS_ONPREM"):
        warn.append("FORMS_ONPREM 沒寫：內網填報維持關閉（切換日由 cutover.ps1 設定）")
    _site_office_checks(warn)
    return danger, warn


def _site_office_checks(warn: list) -> None:
    """工務所的設定（PRIMARY_SITE_CODE、BUILDING_LABELS、CCTV_SNAP_SITE）決定依工地隔離時誰看得到哪些工地
    （app/site_scope.py）：寫錯不會報錯，只會讓人看不到該看的、或看到不該看的，所以在這裡大聲講。"""
    if not _get("PRIMARY_SITE_CODE"):
        warn.append("PRIMARY_SITE_CODE 沒設：沒有工務所分組——出工、門禁、列控表、監視器對所有工地的人都開放，"
                    "看板主場站也對不到。請填主場站的工地代碼")
    raw = _get("BUILDING_LABELS")
    bad = [p.strip() for p in raw.split(",")
           if p.strip() and (":" not in p or not p.partition(":")[0].strip() or not p.partition(":")[2].strip())]
    if "，" in raw or "：" in raw or bad:
        warn.append("BUILDING_LABELS 格式不對（要半形「工地代碼:棟別」、半形逗號分隔）：寫錯的那一組會被略過，"
                    "那一棟的人就不算同一個工務所。有問題的：" + "、".join(bad or ["含全形標點"]))
    snap = _get("CCTV_SNAP_SITE")
    labels = {p.partition(":")[0].strip() for p in raw.split(",") if ":" in p}
    if snap and snap != _get("PRIMARY_SITE_CODE") and snap not in labels:
        warn.append(f"CCTV_SNAP_SITE={snap} 不是主場站、也不在 BUILDING_LABELS：這個工地會被併進工務所，"
                    "它的人看得到、改得到工務所每個工地的資料。監視器在主場站就不要設這一鍵")
    # 其他工務所（PROJECTS，2026-12-16 起）：格式、重複代碼、監視器畫面
    import json
    from . import projects
    warn.extend(projects.config_errors())
    raw_p = _get("PROJECTS")
    if raw_p:
        try:
            obj = json.loads(raw_p)
        except ValueError:
            obj = {}
        first = set(labels) | {c for c in (_get("PRIMARY_SITE_CODE"), snap) if c}
        seen = set(first)
        for p, sites in (obj.items() if isinstance(obj, dict) else []):
            # 只看字串代碼：清單裡夾了物件或數字（格式寫錯）由 projects.config_errors 提醒，這裡不能讓啟動失敗
            codes = [str(p)] + [str(c) for c in (list(sites) if isinstance(sites, (dict, list)) else [])
                                if isinstance(c, (str, int))]
            dup = [c for c in dict.fromkeys(codes) if c in seen]
            if dup:
                warn.append(f"PROJECTS 的 {p} 與前面的工務所重複列了 {'、'.join(dup)}：重複的代碼只算在第一個工務所")
            seen.update(codes)
    try:
        from . import cctv
        srcs = cctv.snap_sources()
        known = projects.all_codes()
        for st in dict.fromkeys(x["site"] for x in srcs):
            if known and st not in known:
                warn.append(f"CCTV_SNAP_SOURCES 有主機標 site={st}，但 {st} 不在任何工務所：只有管理員看得到它的畫面")
    except Exception as e:                              # noqa: BLE001
        warn.append(f"CCTV_SNAP_SOURCES 讀不出來：{str(e)[:120]}")
    # 氣象署鄰近測站（collectors/weather_cwa.py）：兩個鍵要一起設，站號對應要是 JSON
    key, st_raw = _get("CWA_API_KEY"), _get("CWA_STATIONS")
    if bool(key) != bool(st_raw):
        warn.append("CWA_API_KEY 與 CWA_STATIONS 要一起設：只設一個，氣象署參考測站不會收")
    if st_raw:
        try:
            from collectors import weather_cwa
            known = projects.all_codes()
            for sid, code in weather_cwa.stations().items():
                if known and code not in known:
                    warn.append(f"CWA_STATIONS 的測站 {sid} 對應 {code}，但 {code} 不在任何工務所：看板不會顯示")
        except Exception as e:                          # noqa: BLE001
            warn.append(f"CWA_STATIONS 讀不出來：{str(e)[:120]}")


def enforce(log=print) -> None:
    """serve.py 啟動前呼叫：印摘要；危險組態拒絕啟動（除非開逃生開關）。"""
    for line in summary():
        log(f"[設定] {line}")
    danger, warn = check()
    for w in warn:
        log(f"[上線組態警告] {w}")
    if not danger:
        return
    for d in danger:
        log(f"[上線組態錯誤] {d}")
    if _get("ALLOW_INSECURE_CONFIG").lower() == "true":
        log("[上線組態警告] ALLOW_INSECURE_CONFIG=true：上列錯誤仍照常啟動。試裝結束請立刻拿掉這一行")
        return
    raise SystemExit("[serve] 上線組態有錯誤，拒絕啟動（修正 .env.onprem 後重啟；"
                     "暫時要照常啟動才設 ALLOW_INSECURE_CONFIG=true）")
