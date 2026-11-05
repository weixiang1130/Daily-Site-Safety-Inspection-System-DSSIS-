"""監視器取像（地端直連）。

為什麼地端版比雲端版簡單得多
----------------------------
雲端版（backend/cloud/lib/cctv.ts）要靠一支常駐程式在公司網路內取像、再推到
雲端儲存區，因為監視器主機對來源 IP 有限制：同一時刻由公司網路取像正常
（401 挑戰 → 200），由 Netlify 卻在第一次請求就被回 403，而 Netlify 函式
沒有固定的對外 IP 可以加白名單。

地端伺服器本來就在公司網路內，直接取像即可。推送程式、儲存區、
權杖驗證這一整條路都不需要了——這也是把戰情室搬回地端的好處之一。

設定見 .env.onprem.example 的 CAM_* 區塊。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Dict, List, Optional, Tuple

from .envfile import env

# 取像逾時。實測一張約 380 KB，正常一兩秒內完成；設上限是為了避免主機沒回應時
# 把 API 的工作執行緒卡住——大螢幕會整個停住，不只是監視器那一格。
TIMEOUT = 15

# 快取秒數。牆上可能同時開好幾個瀏覽器，各自定時更新；沒有快取的話，
# 更新頻率會直接乘上瀏覽器數量打到 NVR。錄影主機的取像能力有限，
# 打太兇會影響到它本來的錄影工作。
CACHE_SEC = 5

_cache: Dict[int, Tuple[float, bytes]] = {}
_lock = threading.Lock()


def channels() -> List[int]:
    """要顯示的頻道。未設定時回空清單，代表停用監視器功能。"""
    out = []
    for part in env("CAM_CHANNELS").split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def enabled() -> bool:
    return bool(env("CAM_URL") and channels())


def snapshot(channel: int) -> bytes:
    """取一張畫面。失敗時丟出例外，由呼叫端決定怎麼呈現。"""
    if channel not in channels():
        # 不接受任意頻道：這個值來自網址，放行等於讓外部隨意掃描 NVR 的頻道
        raise ValueError(f"頻道 {channel} 不在允許清單內")

    now = time.time()
    with _lock:
        hit = _cache.get(channel)
        if hit and now - hit[0] < CACHE_SEC:
            return hit[1]

    # 取像放在鎖外面：一次取像要一兩秒，若在鎖內，另一個頻道的請求會被
    # 無謂地擋住。同一頻道同時進來兩個請求最多就是多取一次，可以接受。
    content = fetch_jpeg(env("CAM_URL"), channel, env("CAM_USER"), env("CAM_PASS"))

    with _lock:
        _cache[channel] = (time.time(), content)
    return content


def fetch_jpeg(base_url: str, channel: int, user: str, password: str,
               timeout: int = TIMEOUT) -> bytes:
    """向 NVR 取一張畫面，不快取、不檢查允許清單（呼叫端自己把關）。

    牆面即時畫面（snapshot）與隨機截圖收集程式（collectors/cctv_snapshot.py）
    共用這一份：驗證方式與「回 200 卻不是影像」的判斷只寫一次。
    """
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
        # 有些機型驗證失敗仍回 200，內容卻是錯誤訊息。照放行的話，
        # 牆上只會出現一格破圖，查不出原因。
        raise RuntimeError(f"回傳非影像內容（{ctype}）：{r.content[:80]!r}")
    if len(r.content) < 1024:
        raise RuntimeError(f"影像過小（{len(r.content)} 位元組），可能不是有效畫面")
    return r.content


def cached_age(channel: int) -> Optional[int]:
    """目前快取影像的秒數，供前端顯示「幾秒前」。沒有快取時回 None。"""
    with _lock:
        hit = _cache.get(channel)
    return int(time.time() - hit[0]) if hit else None


# ---------------------------------------------------------------------------
# 隨機截圖的畫面設定（CCTV_SNAP_SOURCES）。收集程式 collectors/cctv_snapshot.py
# 與危害主畫面（app/cctv_hazards.py）共用這一份解析。
# ---------------------------------------------------------------------------
def snap_site_code() -> str:
    return env("CCTV_SNAP_SITE") or env("PRIMARY_SITE_CODE") or "SITE"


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
            "labels": {int(k): v for k, v in (s.get("labels") or {}).items()},
        })
    return out


def snap_cameras() -> List[dict]:
    """設定中的畫面清單（不含網址帳密），依設定順序：[{camera, label}]。"""
    return [{"camera": f"{s['name']}-{ch}", "label": s["labels"].get(ch)}
            for s in snap_sources() for ch in s["channels"]]


# ---------------------------------------------------------------------------
# 即時畫面（frontend/cctv-hazards.html 的「即時畫面」頁籤；舊網址 cctv-live.html 轉址過去）：隨機截圖那幾個畫面的即時取像。
#
# 與上面牆面用的 snapshot() 分開：那支只認 CAM_URL 一台主機的頻道編號，
# 這裡的畫面跨兩台主機，以「主機名-頻道」（A-9）識別。不是串流影片，是定時
# 取靜態畫面——NVR 的串流要另外轉檔，取像則是現成的 snapshot.cgi。
# ---------------------------------------------------------------------------
LIVE_CACHE_SEC = 3
_live_cache: Dict[str, Tuple[float, bytes]] = {}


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
                img = fetch_jpeg(s["url"], ch, s["user"], s["password"])
                at = time.time()
                with _lock:
                    _live_cache[camera] = (at, img)
                return img, at
    # 不接受任意畫面：這個值來自網址，放行等於讓外部掃描 NVR 的頻道
    raise ValueError(f"畫面 {camera} 不在設定內")
