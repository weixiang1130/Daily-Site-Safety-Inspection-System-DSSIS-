"""監視器取像與隨機截圖的畫面設定（地端直連 NVR）。

為什麼在地端
------------
監視器主機對來源 IP 有限制：由公司網路取像正常（401 挑戰 → 200），由 Netlify
卻在第一次請求就被回 403，而 Netlify 函式沒有固定的對外 IP 可以加白名單。
地端伺服器本來就在公司網路內，直接取像即可。

用途：隨機截圖（collectors/cctv_snapshot.py），以及工地看板「監視器初判」格切到
「即時畫面」時的定時取像（live_snapshot，只限隨機截圖設定中的那幾個畫面）。
舊的整台 NVR 頻道輪播（CAM_URL＋CAM_CHANNELS、/api/cctv/snapshot）已於 2026-11-05 移除。

設定見 .env.onprem.example 的 CCTV_SNAP_* 區塊；CAM_USER／CAM_PASS 是畫面設定
沒填帳密時的預設值。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Dict, List, Tuple

from .envfile import env

# 取像逾時。實測一張約 380 KB，正常一兩秒內完成；設上限是為了避免主機沒回應時
# 把收集程式卡住。
TIMEOUT = 15


def fetch_jpeg(base_url: str, channel: int, user: str, password: str,
               timeout: int = TIMEOUT) -> bytes:
    """向 NVR 取一張畫面，不快取、不檢查允許清單（呼叫端自己把關）。"""
    import requests
    from requests.auth import HTTPDigestAuth

    r = requests.get(
        f"{base_url.rstrip('/')}/cgi-bin/snapshot.cgi",
        params={"channel": channel},
        auth=HTTPDigestAuth(user, password),
        timeout=timeout,
    )
    r.raise_for_status()

    ctype = r.headers.get("content-type", "")
    if not ctype.startswith("image/"):
        # 有些機型驗證失敗仍回 200，內容卻是錯誤訊息。照收的話會存下一張破圖。
        raise RuntimeError(f"回傳非影像內容（{ctype}）：{r.content[:80]!r}")
    if len(r.content) < 1024:
        raise RuntimeError(f"影像過小（{len(r.content)} 位元組），可能不是有效畫面")
    return r.content


# ---------------------------------------------------------------------------
# 隨機截圖的畫面設定（CCTV_SNAP_SOURCES）。收集程式 collectors/cctv_snapshot.py、
# 判讀工具 tools/cctv_review.py 與 app/cctv_hazards.py 共用這一份解析。
# ---------------------------------------------------------------------------
def snap_site_code() -> str:
    return env("CCTV_SNAP_SITE") or env("PRIMARY_SITE_CODE") or "SITE"


def snap_configured() -> bool:
    """有沒有設定隨機截圖。沒設定的地端主機與工地檢視器，監視器功能整個不出現。"""
    return bool(env("CCTV_SNAP_SOURCES"))


def snap_sources() -> List[dict]:
    """解析 CCTV_SNAP_SOURCES。格式錯直接丟例外——默默當成沒設定的話，
    排程每 10 分鐘空轉、一張圖都沒有，卻沒有任何錯誤訊息。"""
    raw = env("CCTV_SNAP_SOURCES")
    if not raw:
        return []
    out = []
    for s in json.loads(raw):
        out.append({
            "name": str(s["name"]),
            "url": s["url"],
            "user": s.get("user") or env("CAM_USER"),
            "password": s.get("password") or env("CAM_PASS"),
            "channels": [int(c) for c in s["channels"]],
            # 截斷到資料表欄位長度（cctv_snapshots.camera_label 是 64 字）
            "labels": {int(k): str(v)[:64] for k, v in (s.get("labels") or {}).items()},
        })
    return out


def snap_cameras() -> List[dict]:
    """設定中的畫面清單（不含網址帳密），依設定順序：[{camera, label}]。"""
    return [{"camera": f"{s['name']}-{ch}", "label": s["labels"].get(ch)}
            for s in snap_sources() for ch in s["channels"]]


# ---------------------------------------------------------------------------
# 即時畫面（工地看板「監視器初判」格切到「即時畫面」時用）
#
# 不是串流影片，是定時取靜態畫面——NVR 的串流要另外轉檔，取像則是現成的
# snapshot.cgi。伺服器端快取 3 秒：牆上可能同時開好幾個瀏覽器，沒有快取的話
# 取像頻率會乘上瀏覽器數量打到 NVR，影響它本來的錄影工作。
# ---------------------------------------------------------------------------
LIVE_CACHE_SEC = 3
_live_cache: Dict[str, Tuple[float, bytes]] = {}
_lock = threading.Lock()


def live_snapshot(camera: str) -> Tuple[bytes, float]:
    """取即時畫面，回傳 (影像, 取像時間 epoch)。只接受設定中的畫面。"""
    for s in snap_sources():
        for ch in s["channels"]:
            if f"{s['name']}-{ch}" == camera:
                now = time.time()
                with _lock:
                    hit = _live_cache.get(camera)
                    if hit and now - hit[0] < LIVE_CACHE_SEC:
                        return hit[1], hit[0]
                # 取像放在鎖外：一次一兩秒，不該擋住其他畫面的請求
                img = fetch_jpeg(s["url"], ch, s["user"], s["password"])
                at = time.time()
                with _lock:
                    _live_cache[camera] = (at, img)
                return img, at
    # 不接受任意畫面：這個值來自網址，放行等於讓外部掃描 NVR 的頻道
    raise ValueError(f"畫面 {camera} 不在設定內")
