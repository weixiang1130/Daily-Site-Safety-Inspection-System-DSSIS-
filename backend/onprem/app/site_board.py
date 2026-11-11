"""工地自行維護的看板設定；雲端為已連線檢視器的唯一設定來源。"""
import json

# 看板「監視器初判」格開機後的預設：alerts＝待查核的判讀截圖、live＝監視畫面即時輪播
CCTV_MODES = ("alerts", "live")
import re
from datetime import date
from urllib.parse import urlparse


def validate_config(value):
    if not isinstance(value, dict):
        raise ValueError("設定格式錯誤")
    out = {}
    fields = {
        "contacts": (12, {"role": 32, "name": 64, "phone": 40}),
        "schedule": (24, {"start": 5, "end": 5, "label": 40}),
        "announcements": (20, {"title": 80, "body": 600, "source": 100,
                                "url": 500, "start_date": 10, "end_date": 10}),
    }
    occupied = set()
    for key, (limit, columns) in fields.items():
        rows = value.get(key, [])
        if not isinstance(rows, list) or len(rows) > limit:
            raise ValueError(f"{key} 筆數超過上限或格式錯誤")
        out[key] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("欄位格式錯誤")
            cleaned = {}
            for field, size in columns.items():
                text = row.get(field, "")
                if not isinstance(text, str) or len(text.strip()) > size:
                    raise ValueError(f"{field} 格式或長度錯誤")
                cleaned[field] = text.strip()
            if key == "contacts" and not all(cleaned[k] for k in ("role", "name", "phone")):
                raise ValueError("聯絡人職務、姓名與電話必填")
            if key == "schedule":
                if not cleaned["label"]:
                    raise ValueError("作業名稱必填")
                times = []
                for field in ("start", "end"):
                    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cleaned[field]):
                        raise ValueError("時間請使用 HH:MM")
                    h, m = map(int, cleaned[field].split(":"))
                    times.append(h * 60 + m)
                start, end = times
                if start == end:
                    raise ValueError("開始與結束時間不可相同")
                minutes = set(range(start, end)) if end > start else set(range(start, 1440)) | set(range(end))
                if occupied & minutes:
                    raise ValueError("作業時段不可重疊")
                occupied |= minutes
            if key == "announcements":
                if not cleaned["title"] or not cleaned["body"]:
                    raise ValueError("公告標題與內容必填")
                for field in ("start_date", "end_date"):
                    if cleaned[field]:
                        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned[field]):
                            raise ValueError("公告日期格式錯誤")
                        date.fromisoformat(cleaned[field])
                if cleaned["start_date"] and cleaned["end_date"] and cleaned["end_date"] < cleaned["start_date"]:
                    raise ValueError("公告結束日期不可早於開始日期")
                if cleaned["url"]:
                    u = urlparse(cleaned["url"])
                    if u.scheme != "https" or not u.hostname or u.username or u.password:
                        raise ValueError("來源網址須為 HTTPS 且不可含帳密")
            out[key].append(cleaned)
    out["schedule"].sort(key=lambda x: x["start"])

    # 無災害紀錄的起算設定。天數自起算日逐日累計，但「從哪一天起算」
    # 與「起算前已累計的天數」系統無從得知，由工地填。
    safety = value.get("safety") or {}
    if not isinstance(safety, dict):
        raise ValueError("無災害設定格式錯誤")
    start = safety.get("start_date", "")
    days = safety.get("base_days", "")
    if not isinstance(start, str) or not isinstance(days, str):
        raise ValueError("無災害設定格式錯誤")
    start, days = start.strip(), days.strip()
    if start:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
            raise ValueError("無災害起算日格式錯誤")
        date.fromisoformat(start)
    if days and not re.fullmatch(r"\d{1,7}", days):
        raise ValueError("起算前累計天數請填整數")
    out["safety"] = {"start_date": start, "base_days": days}
    return out


# ---------------------------------------------------------------------------
# 地端覆寫（sites.board_local）：只改內網看板的某一區塊，不動雲端那份
#
# board_config 每次同步整包以雲端為準。直接改地端的 board_config 會在下次同步被洗掉；
# 用「整份設定誰的時間新」來擋也不行——雲端只要改了別的區塊（公告），就會連同它那份舊的
# 聯絡人一起蓋回來。所以覆寫另外存、分區塊，並記下覆寫當時雲端那一區塊的內容（base）：
#   雲端那一區塊仍等於 base（雲端沒動過它）→ 套用覆寫
#   雲端那一區塊已不同（雲端後來改了它）    → 以雲端為準，覆寫在下次同步時清掉
# 不比時間，所以與主機時區無關。
# ---------------------------------------------------------------------------
LOCAL_SECTIONS = ("contacts", "schedule", "announcements", "safety")
_DEFAULTS = {"contacts": [], "schedule": [], "announcements": [],
             "safety": {"start_date": "", "base_days": ""}}


def _same(a, b) -> bool:
    return json.dumps(a, ensure_ascii=False, sort_keys=True) == json.dumps(b, ensure_ascii=False, sort_keys=True)


def load_config(raw) -> dict:
    """board_config（JSON 字串或 dict）→ 補齊各區塊預設值的 dict。壞掉的 JSON 當空設定。"""
    try:
        config = json.loads(raw) if isinstance(raw, str) and raw else dict(raw or {})
    except (ValueError, TypeError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    for key, default in _DEFAULTS.items():
        config.setdefault(key, json.loads(json.dumps(default)))
    return config


def load_local(raw) -> dict:
    try:
        local = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}
    return {k: v for k, v in local.items()
            if k in LOCAL_SECTIONS and isinstance(v, dict) and "value" in v} if isinstance(local, dict) else {}


def apply_local(config: dict, board_local) -> list:
    """把還有效的地端覆寫套進 config（就地改），回傳套用了哪些區塊。"""
    applied = []
    for section, item in load_local(board_local).items():
        if _same(config.get(section), item.get("base")):
            config[section] = item["value"]
            applied.append(section)
    return applied


def prune_local(cloud_config, board_local):
    """同步後整理：雲端已改過的區塊，覆寫作廢。回傳新的 board_local（沒有剩下的就 None）。"""
    local = load_local(board_local)
    if not local:
        return None
    config = load_config(cloud_config)
    keep = {s: item for s, item in local.items() if _same(config.get(s), item.get("base"))}
    return json.dumps(keep, ensure_ascii=False) if keep else None


def board_payload(site):
    config = load_config(site.board_config)
    local_sections = apply_local(config, getattr(site, "board_local", None))
    return {"site_id": site.id, "site_code": site.code, "site_name": site.name,
            "revision": site.board_revision or 0, "config": config,
            "local_sections": local_sections,          # 這些區塊目前顯示的是地端覆寫
            "cctv_mode": site.board_cctv_mode or "alerts"}
