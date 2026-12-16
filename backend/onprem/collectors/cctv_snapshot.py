"""監視器隨機截圖——上班時間內隨機時點擷取工作實況，供危害判讀。

流程（見 docs/監視器危害辨識.md）
-------------------------------
1. 本程式由排程每 10 分鐘叫一次。每天的截圖時點事先決定好：把上班時段
   （扣掉午休）等分成 N 段，每段內隨機挑一分鐘——「分層隨機」，保證一天
   拍得到早中晚，又不會被現場摸清規律。
2. 時點到了、而且這個時點還沒拍過，就把設定的所有畫面各拍一張，
   存進 uploads/cctv/<工地>/<日期>/，資料庫 cctv_snapshots 記一筆。
3. 判讀由 backend/tools/cctv_review.py 處理（桌面版排程上班時間每 30 分鐘一次）。

為什麼不直接在時點啟動排程
--------------------------
Windows 排程每天換不同時間要每天重新註冊，筆電關機也補不回來。固定每 10 分
鐘醒來看「有沒有到期還沒拍的時點」，錯過的時點在寬限時間內開機還能補拍。
超過寬限就放棄：下午三點補拍早上九點的時點，拍到的已經不是那個時段的作業。

時點的亂數以「日期＋工地＋SECRET_KEY」為種子：同一天重跑結果相同（才能判斷
某個時點拍過沒），但沒有金鑰的人推不出時點。

只能在公司網路內跑：監視器主機對來源 IP 有限制，雲端取不到（見 app/cctv.py）。

設定（.env.onprem，範本見 .env.onprem.example 的 CCTV_SNAP_* 區塊）
  CCTV_SNAP_SOURCES  JSON 陣列，每台主機 {"name","url","channels",["labels"]}；
                     帳密未寫時沿用 CAM_USER／CAM_PASS
  CCTV_SNAP_SITE     工地代碼，預設 PRIMARY_SITE_CODE
  CCTV_SNAP_PER_DAY  每天幾個時點，預設 6
  CCTV_SNAP_HOURS    上班時段，預設 07:30-17:00
  CCTV_SNAP_BREAK    午休（不拍），預設 12:00-13:00
  CCTV_SNAP_WEEKDAYS 哪幾天拍（1＝週一…7＝週日），預設 1-6
  CCTV_SNAP_GRACE_MIN 錯過時點的補拍寬限分鐘，預設 40
  CCTV_SNAP_KEEP_DAYS 截圖保留天數，0＝不刪（預設）；有設定時至少保留三年
                     （1095 天，2026-10-30 檢討會：紀錄保存到工程結束後三年）

手動：python -m collectors.cctv_snapshot --now    立刻拍一輪（slot＝-1）
      python -m collectors.cctv_snapshot --plan   列出今天的時點
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import sys
from datetime import date, datetime, time as dtime, timedelta
from typing import List, Optional, Tuple

from app.cctv import fetch_jpeg, snap_site_code as site_code, snap_site_codes, snap_sources as sources
from app.db import UPLOAD_DIR, CctvSnapshot, SessionLocal, init_db
from collectors.config import env, load_env, log

SNAP_SUBDIR = "cctv"
RUN_EVERY_MIN = 10              # 排程 SafetyOps-CctvSnapshot 的間隔（setup_onprem_host.ps1）
MIN_KEEP_DAYS = 1095            # 三年


# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
def _hhmm(text: str) -> dtime:
    h, m = text.strip().split(":")
    return dtime(int(h), int(m))


def _range(text: str) -> Tuple[dtime, dtime]:
    a, b = text.split("-")
    return _hhmm(a), _hhmm(b)


def weekdays() -> set:
    spec = env("CCTV_SNAP_WEEKDAYS") or "1-6"
    days = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            days.update(range(int(a), int(b) + 1))
        elif part:
            days.add(int(part))
    return days


# ---------------------------------------------------------------------------
# 當天時點
# ---------------------------------------------------------------------------
def plan(day: date, site: Optional[str] = None) -> List[datetime]:
    """當天的截圖時點（分層隨機）。非拍攝日回空清單。各工地的時點各自隨機（種子含工地代碼）。"""
    if day.isoweekday() not in weekdays():
        return []
    n = int(env("CCTV_SNAP_PER_DAY") or 6)
    start, end = _range(env("CCTV_SNAP_HOURS") or "07:30-17:00")
    b1, b2 = _range(env("CCTV_SNAP_BREAK") or "12:00-13:00")

    def minutes(t: dtime) -> int:
        return t.hour * 60 + t.minute

    # 可拍的分鐘（扣掉午休）攤平成一條線，再等分成 n 段。每段結尾留一個排程間隔：
    # 排程每 10 分鐘才醒一次，時點落在午休或下班前最後幾分鐘，醒來時已經是午休／下班，
    # 拍到的是沒人的空場（見 due_slot 的 in_window）
    tail = RUN_EVERY_MIN
    spans = [(minutes(start), min(minutes(end), minutes(b1)) - tail),
             (max(minutes(start), minutes(b2)), minutes(end) - tail)]
    spans = [(a, b) for a, b in spans if b > a]
    timeline = [m for a, b in spans for m in range(a, b)]
    if not timeline or n <= 0:
        return []

    seed = hashlib.sha256(f"{day.isoformat()}|{site or site_code()}|{env('SECRET_KEY')}".encode()).hexdigest()
    rng = random.Random(seed)
    seg = len(timeline) / n
    out = []
    for i in range(n):
        lo, hi = int(i * seg), max(int((i + 1) * seg) - 1, int(i * seg))
        m = timeline[rng.randint(lo, hi)]
        out.append(datetime.combine(day, dtime(m // 60, m % 60)))
    return out


def in_window(now: datetime) -> bool:
    """現在是不是可拍的時段（上班時段內、不在午休）。"""
    start, end = _range(env("CCTV_SNAP_HOURS") or "07:30-17:00")
    b1, b2 = _range(env("CCTV_SNAP_BREAK") or "12:00-13:00")
    t = now.time()
    return start <= t < end and not (b1 <= t < b2)


def due_slot(now: datetime, site: Optional[str] = None) -> Optional[int]:
    """現在應該拍的時點編號（到期、在寬限內、還沒拍過）。沒有則回 None。

    補拍只在上班時段內：筆電睡過頭、醒來已是午休或下班後，就放棄這個時點。午休拍到的
    空場「看得清楚、沒有危害」，會變成該畫面最新一張判讀，把上午還沒查核的危害從
    看板、缺失清單、首頁擠掉（cctv_hazards.alerts 每個畫面只看最新一張可判讀的）。
    """
    if not in_window(now):
        return None
    grace = timedelta(minutes=int(env("CCTV_SNAP_GRACE_MIN") or 40))
    site = site or site_code()
    slots = plan(now.date(), site)
    with SessionLocal() as s:
        done = {r[0] for r in s.query(CctvSnapshot.slot).filter(
            CctvSnapshot.site_code == site,
            CctvSnapshot.taken_at >= datetime.combine(now.date(), dtime.min),
            CctvSnapshot.taken_at < datetime.combine(now.date() + timedelta(days=1), dtime.min),
        ).distinct()}
    # 只取最近一個到期的：連錯過兩個時點時，一次拍一輪就好，不要連拍兩輪一樣的畫面。
    # 由新往舊找，遇到「已拍過」就停——較新的時點拍過了，較舊的就不必再補
    # （否則下一次執行又會補拍舊時點，十分鐘內連拍兩輪）
    for i in reversed(range(len(slots))):
        if slots[i] > now:
            continue
        if i in done:
            return None
        if now < slots[i] + grace:
            return i
    return None


# ---------------------------------------------------------------------------
# 截圖
# ---------------------------------------------------------------------------
def capture(slot: int, now: Optional[datetime] = None, site: Optional[str] = None) -> str:
    """拍一輪。site＝只拍這個工地的 NVR（各工務所時點不同）；None＝全部（手動 --now）。"""
    srcs = sources(site)
    if not srcs:
        raise RuntimeError("CCTV_SNAP_SOURCES 未設定")
    ok, fail = 0, []
    for src in srcs:
        site = src["site"]
        for ch in src["channels"]:
            cam = f"{src['name']}-{ch}"
            taken = now or datetime.now()
            try:
                img = fetch_jpeg(src["url"], ch, src["user"], src["password"])
            except Exception as e:                      # noqa: BLE001
                # 錯誤訊息不帶網址：主機位址屬於設定，不進日誌以外的地方
                fail.append(f"{cam}：{type(e).__name__} {str(e)[:80]}")
                continue
            taken = taken.replace(microsecond=0)
            rel = os.path.join(SNAP_SUBDIR, site, taken.strftime("%Y-%m-%d"),
                               f"{taken:%H%M%S}_{cam}.jpg")
            full = os.path.join(UPLOAD_DIR, rel)
            # 一台寫入失敗（例如同一秒重複、欄位過長）只記這一台，其他畫面照拍；
            # 沒寫進資料庫的檔案刪掉，不留孤兒檔——但只刪這次自己建的檔
            created = False
            try:
                os.makedirs(os.path.dirname(full), exist_ok=True)
                # "xb"：同一秒同一畫面已有檔（排程與手動補拍撞在一起）就不覆蓋。
                # 用 "wb" 會蓋掉別人已存檔的那張，接著寫資料庫撞唯一鍵、又把檔刪掉
                with open(full, "xb") as f:
                    created = True
                    f.write(img)
                with SessionLocal() as s:
                    s.add(CctvSnapshot(
                        site_code=site, camera=cam, camera_label=src["labels"].get(ch),
                        slot=slot, taken_at=taken, file_path=rel.replace("\\", "/"),
                        bytes=len(img), sha256=hashlib.sha256(img).hexdigest()))
                    s.commit()
            except FileExistsError:
                fail.append(f"{cam}：同一秒已有截圖，略過")
                continue
            except Exception as e:                      # noqa: BLE001
                if created and os.path.exists(full):
                    os.remove(full)
                fail.append(f"{cam}：寫入失敗 {type(e).__name__} {str(e)[:80]}")
                continue
            ok += 1
    msg = f"監視器截圖{'（' + site + '）' if site and len(snap_site_codes()) > 1 else ''} 時點{slot}：成功 {ok} 張"
    if fail:
        msg += f"，失敗 {len(fail)} 張（" + "；".join(fail) + "）"
    return msg


def purge_old(today: date, site: Optional[str] = None) -> Optional[str]:
    """刪除超過保留天數的截圖檔（資料庫紀錄保留，判讀結果仍可查）。"""
    keep = int(env("CCTV_SNAP_KEEP_DAYS") or 0)
    if keep <= 0:
        return None
    # 截圖是初判與查核（含排除）的唯一證據，設得再短也至少保留三年
    keep = max(keep, MIN_KEEP_DAYS)
    root = os.path.join(UPLOAD_DIR, SNAP_SUBDIR, site or site_code())
    if not os.path.isdir(root):
        return None
    cutoff = today - timedelta(days=keep)
    removed = 0
    for name in os.listdir(root):
        try:
            d = date.fromisoformat(name)
        except ValueError:
            continue
        if d < cutoff:
            shutil.rmtree(os.path.join(root, name), ignore_errors=True)
            removed += 1
    return f"已刪除 {removed} 天的舊截圖" if removed else None


def run_once(now: Optional[datetime] = None) -> Optional[str]:
    now = now or datetime.now()
    out = []
    for site in snap_site_codes() or [site_code()]:
        try:
            slot = due_slot(now, site)
            if slot is None:
                continue                                # 沒到期：安靜略過，不寫日誌
            msg = capture(slot, site=site)
            extra = purge_old(now.date(), site)
            out.append(f"{msg}；{extra}" if extra else msg)
        except Exception as e:                          # noqa: BLE001
            # 一個工地的 NVR 掛了不影響其他工地
            out.append(f"監視器截圖（{site}）失敗：{e}")
    return "\n".join(out) or None


def main() -> None:
    load_env()
    init_db()
    args = sys.argv[1:]
    try:
        if "--plan" in args:
            for i, t in enumerate(plan(date.today())):
                print(i, t.strftime("%H:%M"))
            return
        msg = capture(-1) if "--now" in args else run_once()
        if msg:
            log(msg)
    except Exception as e:                              # noqa: BLE001
        log(f"監視器截圖失敗：{e}")


if __name__ == "__main__":
    main()
