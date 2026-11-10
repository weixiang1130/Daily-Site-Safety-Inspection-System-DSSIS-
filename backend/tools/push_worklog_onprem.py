# -*- coding: utf-8 -*-
"""出工資料庫推送：切換後改推內網（取代 GitHub Actions 每晚推雲端）。

和雲端用同一支 backend/cloud-runner/push_worklog.py（解析規則一致），只差推送目標：
這裡**強制**把目標設成本機的內網服務，不管 .env.onprem 裡的 CLOUD_INGEST_URL 指向哪裡——
排程一打開就推雲端，會和切換後的內網資料各走各的。

- 目標：ONPREM_INGEST_URL；沒設時 http://127.0.0.1:<PORT>/api/v1/ingest/external，
  設了 TLS_CERT_FILE 則用 https://<本機完整電腦名稱>:<PORT>（憑證上的名稱）。名稱不同時請設 ONPREM_INGEST_URL
- 權杖：內網的 WALL_INGEST_TOKEN
- 內網沒開 FORMS_ONPREM 時，推送入口回 404、什麼都不寫——切換前誤開排程也不會出事

排程：backend/scripts/run_push_worklog.cmd，SafetyOps-PushWorklog 每天 00:07。
setup_onprem_host.ps1 以服務帳號註冊、切換前先停用；切換日由 cutover.ps1 啟用。

用法（參數照傳給 push_worklog.py）：
    python backend/tools/push_worklog_onprem.py --dry-run
    python backend/tools/push_worklog_onprem.py            # 最近 14 天
    python backend/tools/push_worklog_onprem.py --all      # 全部歷史
"""
from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "backend" / "cloud-runner"
sys.path.insert(0, str(RUNNER))
sys.path.insert(0, str(ROOT / "backend" / "onprem"))

from app.envfile import ENV_FILE, parse_env  # noqa: E402  只解析檔案，不連資料庫


def main() -> int:
    conf = {}
    if os.environ.get("SAFETYOPS_NO_ENV_FILE") != "1" and ENV_FILE.exists():
        conf = parse_env(ENV_FILE.read_text(encoding="utf-8-sig"))

    def pick(k: str) -> str:
        return (os.environ.get(k) or conf.get(k) or "").strip()

    url = pick("ONPREM_INGEST_URL")
    if not url:
        if pick("TLS_CERT_FILE"):
            # 內部憑證上的名稱是主機名稱，連 127.0.0.1 一定驗不過：改用本機完整電腦名稱
            import socket
            host, scheme = socket.getfqdn(), "https"
        else:
            host, scheme = "127.0.0.1", "http"
        url = f"{scheme}://{host}:{pick('PORT') or '8000'}/api/v1/ingest/external"
    token = pick("WALL_INGEST_TOKEN")
    if not token:
        print("內網的 WALL_INGEST_TOKEN 未設定，無法推送", file=sys.stderr)
        return 1
    os.environ["CLOUD_INGEST_URL"] = url
    os.environ["CLOUD_INGEST_TOKEN"] = token
    print(f"推送目標：內網 {url.rsplit('/', 1)[0]}/worklog")

    script = RUNNER / "push_worklog.py"
    sys.argv[0] = str(script)
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as e:
        # sys.exit("訊息") 的 code 是字串：印出原訊息、回 1，不要讓 int() 再丟一次例外蓋掉原因
        if e.code is None or isinstance(e.code, int):
            return int(e.code or 0)
        print(e.code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
