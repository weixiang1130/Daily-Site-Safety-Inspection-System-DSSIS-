# -*- coding: utf-8 -*-
"""開通公司 AD 帳號（AUTH_MODE=ad 時用）。

AD 只驗證「是不是本人」，本系統的角色與工地要在這裡指定，沒開通的 AD 帳號登不進來。
地端沒有帳號管理頁（系統管理頁只在雲端），所以用指令操作：

  cd backend/onprem
  python -m app.ad_users list
  python -m app.ad_users add <AD帳號> <姓名> <角色> [工地代碼] [--emp 工號]
  python -m app.ad_users disable <AD帳號>
  python -m app.ad_users enable <AD帳號>
  python -m app.ad_users check <AD帳號>     # 查自動判定的結果與卡在哪一段（不寫入）
  python -m app.ad_users preview [-v]       # 真人權限預演：ERP 名單逐一判定、彙總（不寫入）

角色：inspector（填報）／engineer／safety（職安）／manager（主管）／admin（管理員）。
帳號已存在（例如原本的本機帳號）時，add 會更新姓名、角色、工地並改成只走 AD，
原本的本機密碼就不能再用。

設定了 ERP 連線（見 app/erp_authz.py）後，大部分人不必手動開通：登入時依 ERP 自動判定。
手動開通（add）一律優先於自動判定，用來處理例外。要讓手動開通的人改回自動判定，
先 disable 再請資訊單位確認 ERP 角色，或直接刪除該列。
"""
import argparse
import sys

from sqlalchemy import func

from .envfile import load_env

load_env()

from .auth import AD_AUTO_MARK, AD_PASSWORD_MARK, normalize_account  # noqa: E402
from .db import SessionLocal, Site, User, init_db  # noqa: E402

ROLES = ("inspector", "engineer", "safety", "manager", "admin")


def cmd_list(db, _args):
    rows = db.query(User).filter(User.role != "system").order_by(User.username).all()
    print(f"{'帳號':<20}{'姓名':<10}{'角色':<11}{'工地':<10}{'登入方式':<8}狀態")
    for u in rows:
        kind = {AD_PASSWORD_MARK: "AD手動", AD_AUTO_MARK: "AD自動"}.get(u.password_hash, "本機密碼")
        site = u.site.code if u.site else ("-" if u.role in ("admin", "system") else "未綁！")
        print(f"{u.username:<20}{u.display_name:<10}{u.role:<11}{site:<10}{kind:<8}"
              f"{'啟用' if u.active else '停用'}")
    if any(u.active and not u.site_id and u.role not in ("admin", "system") for u in rows):
        print("\n「未綁！」的帳號登得進來但什麼都看不到（依工地隔離）：用 add 指定工地代碼重新開通")


def cmd_add(db, a):
    account = normalize_account(a.account)
    if not account:
        sys.exit("AD 帳號不可為空")
    if a.role not in ROLES:
        sys.exit(f"角色只能是：{'、'.join(ROLES)}")
    # 依工地隔離（app/site_scope.py）：非管理員只看得到自己綁的工地，沒綁工地＝登得進來但什麼都看不到
    if a.role != "admin" and not a.site:
        sys.exit("非管理員一定要指定工地代碼（依工地隔離：沒綁工地會什麼都看不到）。"
                 "例：add <帳號> <姓名> safety <工地代碼>")
    site_id = None
    if a.site:
        site = db.query(Site).filter(Site.code == a.site).first()
        if not site:
            sys.exit(f"找不到工地代碼 {a.site}")
        site_id = site.id
    u = db.query(User).filter(func.lower(User.username) == account).first()
    if u and u.role == "system":
        sys.exit(f"{account} 是系統用帳號，不能改成 AD 帳號")
    new = u is None
    if new:
        u = User(username=account)
        db.add(u)
    u.password_hash = AD_PASSWORD_MARK
    u.display_name = a.name
    u.role = a.role
    u.site_id = site_id
    if a.emp is not None:
        u.employee_no = a.emp or None
    u.active = True
    db.commit()
    print(("已開通" if new else "已更新並改為 AD 登入") + f"：{account}（{a.name}／{a.role}）")


def cmd_active(db, a, flag):
    account = normalize_account(a.account)
    u = db.query(User).filter(func.lower(User.username) == account).first()
    if not u or u.role == "system":
        sys.exit(f"找不到帳號 {account}")
    u.active = flag
    db.commit()
    print(("已啟用" if flag else "已停用") + f"：{account}")


def cmd_check(db, a):
    import os
    from . import erp_authz
    account = normalize_account(a.account)
    u = db.query(User).filter(func.lower(User.username) == account).first()
    if u:
        kind = {AD_PASSWORD_MARK: "手動開通（優先，不看 ERP）", AD_AUTO_MARK: "自動判定"}.get(
            u.password_hash, "本機帳號（不接受 AD 登入）")
        print(f"本系統帳號：{u.username}（{kind}；{u.role}；{'啟用' if u.active else '停用'}）")
    else:
        print("本系統帳號：尚無（登入時依 ERP 自動判定）")
    try:
        d = erp_authz.decide(account, os.environ.get("PRIMARY_SITE_CODE", "").strip())
    except erp_authz.ErpUnavailable as e:
        sys.exit(f"無法判定：{e}")
    print(f"人員資料（{d['source'] or '-'}）：工號 {d['emp_no'] or '-'}、部門「{d['dept']}」、"
          f"{'在職' if d['on_job'] else '非在職' if d['on_job'] is False else '-'}")
    print(f"ERP 角色：{', '.join(d['erp']) or '無'}；未對應到本系統工地的專案：{', '.join(d['unmapped']) or '無'}")
    print(f"判定：{d['role'] or '拒絕'}／{d['site_code'] or ('全部工地' if d['role'] else '-')}"
          f"{'（停在' + d['stopped_at'] + '）' if d['stopped_at'] else ''}：{d['reason']}")


def cmd_preview(db, a):
    """真人權限預演（只讀）：ERP 上「本系統工地對應的專案有角色」的人＋管理員部門的人，逐一跑登入時同一套判定，
    彙總會拿到什麼角色。權限設定（AUTH_ADMIN_DEPTS、AUTH_PROJECT_SITES、AUTH_ROLE_MAP）改過、上線驗收時各跑一次：
    點工系統曾因整個工地部門被加進管理員部門、約 20 人變管理員，要拿真實名單跑過才看得出來。
    輸出帳號與部門，不印姓名。"""
    import os
    from collections import Counter, defaultdict
    from . import erp_authz
    psites, rmap, depts = erp_authz.project_sites(), erp_authz.role_map(), erp_authz.admin_depts()
    primary = os.environ.get("PRIMARY_SITE_CODE", "").strip()
    try:
        conn = erp_authz._connect()
    except erp_authz.ErpUnavailable as e:
        sys.exit(f"無法預演：{e}")
    try:
        cur = conn.cursor()
        projs, roles = list(psites), list(rmap)
        emp_nos = set()
        if projs and roles:
            q = lambda n: ",".join("?" * n)  # noqa: E731
            emp_nos = {r[0] for r in cur.execute(
                "SELECT DISTINCT LTRIM(RTRIM(UserID)) FROM BI.dbo.vw_Acumatica_Permission "
                f"WHERE UPPER(LTRIM(RTRIM(ProjectID))) IN ({q(len(projs))}) AND RoleName IN ({q(len(roles))})",
                *projs, *roles).fetchall() if r[0]}
        ad_of = {}
        ids = sorted(emp_nos)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for emp, acct in cur.execute(
                    "SELECT LTRIM(RTRIM(Id)), LTRIM(RTRIM(ADAccount)) FROM Budget.dbo.UserData "
                    f"WHERE LTRIM(RTRIM(Id)) IN ({','.join('?' * len(part))})", *part).fetchall():
                if acct:
                    ad_of[emp] = acct.lower()
        admin_accts = set()
        if depts:
            admin_accts = {r[0].lower() for r in cur.execute(
                "SELECT LTRIM(RTRIM(ADAccount)) FROM Budget.dbo.UserData "
                f"WHERE LTRIM(RTRIM(DepName)) IN ({','.join('?' * len(depts))}) AND Enabled = 1",
                *sorted(depts)).fetchall() if r[0] and r[0].strip()}
    except Exception as e:                       # noqa: BLE001
        sys.exit(f"ERP 名單查詢失敗：{type(e).__name__}: {e}")
    finally:
        conn.close()

    accounts = sorted(set(ad_of.values()) | admin_accts)
    manual = {u.username.lower(): u for u in db.query(User).filter(User.password_hash == AD_PASSWORD_MARK).all()}
    results, by_role, by_site, rejected, admins = {}, Counter(), defaultdict(Counter), [], []
    for n, acct in enumerate(accounts, 1):
        if acct in manual:
            u = manual[acct]
            role, site, why, dept = u.role, (u.site.code if u.site else None), "手動開通", "-"
        else:
            try:
                d = erp_authz.decide(acct, primary)
            except erp_authz.ErpUnavailable as e:
                sys.exit(f"判定中斷（{acct}）：{e}")
            role, site, why, dept = d["role"], d["site_code"], d["reason"], d["dept"]
        results[acct] = (role, site, why, dept)
        if role:
            by_role[role] += 1
            by_site[site or "全部工地"][role] += 1
            if role == "admin":
                admins.append((acct, dept, why))
        else:
            rejected.append((acct, dept, why))
        if n % 25 == 0:
            print(f"  …已判定 {n}/{len(accounts)}", flush=True)

    print(f"\n對象：ERP 本系統工地專案上有角色 {len(emp_nos)} 人（其中 {len(emp_nos) - len(ad_of)} 人在人員表查不到 AD 帳號）、"
          f"管理員部門 {len(admin_accts)} 人；合計 {len(accounts)} 個帳號")
    print(f"設定：管理員部門 {sorted(depts) or '（未設）'}；工地對應 {psites or '（未設）'}；主場站 {primary or '（未設）'}")
    print("\n[判定結果]")
    for r in ("admin", "safety", "manager", "engineer", "inspector"):
        if by_role[r]:
            print(f"  {r:<9}{by_role[r]:>4} 人")
    print(f"  {'拒絕':<8}{len(rejected):>4} 人")
    print("\n[各工地]")
    for s, c in sorted(by_site.items()):
        print(f"  {s:<10}" + "、".join(f"{r} {c[r]}" for r in ("admin", "safety", "manager", "engineer", "inspector") if c[r]))
    print(f"\n[管理員 {len(admins)} 人：請逐一確認都該是管理員]")
    for acct, dept, why in admins:
        print(f"  {acct:<22}{dept}")
    if len(admins) > 15:
        print("  ⚠ 管理員超過 15 人：確認管理員部門清單沒有誤加整個工地或大部門")
    reasons = Counter(why for _, _, why in rejected)
    print(f"\n[拒絕 {len(rejected)} 人的原因]")
    for why, c in reasons.most_common():
        print(f"  {c:>4} 人：{why}")
    if a.verbose:
        for acct, dept, why in rejected:
            print(f"    {acct:<22}{dept}：{why}")
    if manual:
        print(f"\n[手動開通 {len(manual)} 人（優先於 ERP）]")
        for acct, u in sorted(manual.items()):
            print(f"  {acct:<22}{u.role}／{u.site.code if u.site else '全部工地'}{'' if u.active else '（停用）'}")


def main():
    p = argparse.ArgumentParser(description="開通公司 AD 帳號")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="列出帳號")
    ad = sub.add_parser("add", help="開通或更新 AD 帳號")
    ad.add_argument("account", help="AD 帳號（可帶網域，會自動去掉）")
    ad.add_argument("name", help="顯示姓名")
    ad.add_argument("role", help="／".join(ROLES))
    ad.add_argument("site", nargs="?", help="工地代碼（admin 可不填）")
    ad.add_argument("--emp", help="工號")
    ck = sub.add_parser("check", help="查自動判定結果（不寫入）")
    ck.add_argument("account")
    pv = sub.add_parser("preview", help="真人權限預演：ERP 名單逐一判定、彙總（不寫入）")
    pv.add_argument("-v", "--verbose", action="store_true", help="列出每一位被拒絕的帳號")
    for name in ("disable", "enable"):
        sp = sub.add_parser(name, help=("停用" if name == "disable" else "啟用") + "帳號")
        sp.add_argument("account")
    a = p.parse_args()

    init_db()
    db = SessionLocal()
    try:
        if a.cmd == "list":
            cmd_list(db, a)
        elif a.cmd == "add":
            cmd_add(db, a)
        elif a.cmd == "check":
            cmd_check(db, a)
        elif a.cmd == "preview":
            cmd_preview(db, a)
        else:
            cmd_active(db, a, a.cmd == "enable")
    finally:
        db.close()


if __name__ == "__main__":
    main()
