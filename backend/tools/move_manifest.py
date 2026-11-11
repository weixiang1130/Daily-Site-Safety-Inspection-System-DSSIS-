"""搬主機對帳：開發筆電（或舊主機）→ 資訊處主機，「還原 .bak＋複製 uploads」之後逐項對得起來。

為什麼：搬家只搬資料、漏了檔案（或反過來），畫面上是「單據都在、照片／PDF 打不開」，
而且不會有任何錯誤訊息。資訊處交接須知 §3.2：一次匯出、附對帳清單（筆數、檔案數、逐檔雜湊）。

  在舊機器（備份 .bak 之後、停掉收集程式時）：
    python ../tools/move_manifest.py make --out <放 .bak 的資料夾>
      → MANIFEST_<日期時間>.json：各資料表筆數、uploads 每個檔的相對路徑／大小／SHA-256
        （清單含照片檔名，跟 .bak 一起保管、一起遞交，不要放進 repo）

  在新主機（還原、複製完、服務啟動前或後都可）：
    ..\\..\\.venv\\Scripts\\python ../tools/move_manifest.py verify <MANIFEST 路徑>
      → 不合格（結束碼 1）：缺檔、大小或雜湊不符、資料表筆數比清單少、
        資料庫裡的檔案參照（截圖、照片、PDF、簽名）在新主機的 uploads 找不到或是絕對路徑
        資訊：主機多出來的檔與筆數（搬完後新增的資料）

兩邊都照各自的設定檔（.env.onprem）決定資料庫與 uploads 位置（app.db、DATA_DIR）。只讀不寫。
在 backend/onprem 目錄下執行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))

from app.db import UPLOAD_DIR, Base, engine, db_info  # noqa: E402  （import 時載入設定檔）
from sqlalchemy import inspect as sa_inspect, text  # noqa: E402

# 資料庫裡存檔案位置的欄位（表, 欄）：搬完要在新主機的 uploads 找得到
FILE_REFS = (
    ("cctv_snapshots", "file_path"),
    ("findings", "photo_before"),
    ("findings", "photo_after"),
    ("signatures", "image_path"),
    ("inspections", "pdf_path"),
    ("coordinations", "pdf_path"),
    ("form_revisions", "pdf_path"),
)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_files(root: str) -> dict:
    out = {}
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            full = os.path.join(dirpath, n)
            rel = os.path.relpath(full, root).replace("\\", "/")
            out[rel] = {"size": os.path.getsize(full), "sha256": _sha256(full)}
    return out


def table_counts() -> dict:
    have = set(sa_inspect(engine).get_table_names())
    counts = {}
    with engine.connect() as conn:
        for t in Base.metadata.sorted_tables:
            if t.name in have:
                counts[t.name] = conn.execute(text(f"SELECT COUNT(*) FROM {t.name}")).scalar()
    return counts


def _ref_values(raw) -> list[str]:
    s = (raw or "").strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            return [str(x) for x in json.loads(s) if x]
        except ValueError:
            pass
    return [s]


def check_refs(limit: int = 20) -> tuple[int, list[str]]:
    """資料庫的檔案參照逐一對到這台的 uploads。回 (檢查數, 問題清單)。"""
    from app.forms_flow import _upload_abs
    have = set(sa_inspect(engine).get_table_names())
    checked, bad = 0, []
    with engine.connect() as conn:
        for table, col in FILE_REFS:
            if table not in have:
                continue
            cols = {c["name"] for c in sa_inspect(engine).get_columns(table)}
            if col not in cols:
                continue
            rows = conn.execute(text(f"SELECT id, {col} FROM {table} WHERE {col} IS NOT NULL")).all()
            for rid, raw in rows:
                for v in _ref_values(raw):
                    if v.startswith(("http://", "https://")):
                        continue                         # 雲端網址：不在這台的 uploads
                    checked += 1
                    full = _upload_abs(v)
                    if full is None:
                        bad.append(f"{table}#{rid}.{col}：路徑不在 uploads 底下（絕對路徑或跑出資料夾）")
                    elif not os.path.isfile(full):
                        bad.append(f"{table}#{rid}.{col}：檔案不存在（{v}）")
    return checked, bad


def make(out_dir: str) -> None:
    if not os.path.isdir(out_dir):
        raise SystemExit(f"--out 資料夾不存在：{out_dir}")
    repo = os.path.dirname(os.path.dirname(HERE))
    if os.path.realpath(out_dir).startswith(os.path.realpath(repo) + os.sep):
        raise SystemExit("清單含照片檔名，不要放進程式資料夾或 repo：--out 請指到放 .bak 的資料夾")
    files = scan_files(UPLOAD_DIR)
    data = {"made_at": datetime.now().isoformat(timespec="seconds"), "database": db_info(),
            "tables": table_counts(), "files": files,
            "file_bytes": sum(f["size"] for f in files.values())}
    path = os.path.join(out_dir, f"MANIFEST_{datetime.now():%Y%m%d_%H%M%S}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"已寫入 {path}")
    print(f"資料表 {len(data['tables'])} 個、共 {sum(data['tables'].values())} 筆；"
          f"uploads {len(files)} 個檔、{data['file_bytes'] / 1048576:.1f} MB")


def verify(manifest: str) -> int:
    with open(manifest, encoding="utf-8") as f:
        m = json.load(f)
    print(f"清單：{manifest}（{m['made_at']}，來源 {m['database']}）")
    print(f"這台：{db_info()}；uploads {UPLOAD_DIR}")
    fail = []

    here = scan_files(UPLOAD_DIR)
    missing = [p for p in m["files"] if p not in here]
    differ = [p for p, v in m["files"].items() if p in here
              and (here[p]["size"] != v["size"] or here[p]["sha256"] != v["sha256"])]
    extra = [p for p in here if p not in m["files"]]
    print(f"\n[檔案] 清單 {len(m['files'])} 個；這台缺 {len(missing)}、內容不符 {len(differ)}、多出 {len(extra)}（搬完後新增，僅供參考）")
    for p in (missing[:20] + differ[:20]):
        print(f"  ✗ {p}")
    if missing:
        fail.append(f"缺 {len(missing)} 個檔")
    if differ:
        fail.append(f"{len(differ)} 個檔大小或雜湊不符")

    counts = table_counts()
    short = {t: (n, counts.get(t, 0)) for t, n in m["tables"].items() if counts.get(t, 0) < n}
    more = sum(1 for t, n in m["tables"].items() if counts.get(t, 0) > n)
    print(f"\n[資料表] 清單 {len(m['tables'])} 個；筆數比清單少 {len(short)} 個、比清單多 {more} 個（搬完後新增，僅供參考）")
    for t, (want, got) in short.items():
        print(f"  ✗ {t}：清單 {want} 筆、這台 {got} 筆")
    if short:
        fail.append(f"{len(short)} 個資料表筆數不足")

    checked, bad = check_refs()
    print(f"\n[檔案參照] 資料庫裡 {checked} 個檔案位置；找不到 {len(bad)} 個")
    for b in bad[:20]:
        print(f"  ✗ {b}")
    if bad:
        fail.append(f"{len(bad)} 個檔案參照找不到")

    print("\n結果：" + ("不合格——" + "；".join(fail) if fail else "合格（檔案、筆數、參照都對得上）"))
    return 1 if fail else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    mk = sub.add_parser("make", help="在舊機器產生對帳清單")
    mk.add_argument("--out", required=True, help="輸出資料夾（放 .bak 的地方，不要在 repo 裡）")
    vf = sub.add_parser("verify", help="在新主機對帳")
    vf.add_argument("manifest")
    a = ap.parse_args()
    if a.cmd == "make":
        make(a.out)
    else:
        sys.exit(verify(a.manifest))


if __name__ == "__main__":
    main()
