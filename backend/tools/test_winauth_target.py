# -*- coding: utf-8 -*-
"""Windows 自動登入的驗證目標檢查（app/winauth.py 的 target_ok），純函式、不連資料庫、不做 NTLM 握手。

防中繼的規則：
- 主機要是這台的名稱（電腦名稱、完整網域名稱、WINAUTH_HOSTS）
- localhost 只收來自本機的連線（共用主機上的同事可能被騙去開別人的本機埠）
- 埠號要是本服務實際收到請求的埠或 WINAUTH_PORTS；沒帶埠號視為 80（https 為 443），一樣要符合

    cd backend/onprem
    python ../tools/test_winauth_target.py
結束碼 0＝全過。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "onprem"))
os.environ["WINAUTH_HOSTS"] = "safety-host,safety-host.corp.example"
os.environ.pop("WINAUTH_PORTS", None)

from app.winauth import target_ok  # noqa: E402

CASES = [
    # (目標, 用戶端位址, 服務的埠, 預期, 說明)
    ("HTTP/safety-host:8000", "10.0.0.5", 8000, True, "電腦名稱＋本服務的埠"),
    ("HTTP/SAFETY-HOST.corp.example:8000", "10.0.0.5", 8000, True, "完整網域名稱（不分大小寫）"),
    ("HTTP/safety-host", "10.0.0.5", 8000, False, "沒帶埠號＝80，服務在 8000（同主機有人開 80 再轉送）"),
    ("HTTP/localhost", "127.0.0.1", 8000, False, "本機 localhost 沒帶埠號＝80，不是本服務"),
    ("HTTP/safety-host", "10.0.0.5", 80, True, "服務本來就在 80、網址不寫埠號"),
    ("HTTP/safety-host:8888", "10.0.0.5", 8000, False, "同一台主機的別的埠（中繼）"),
    ("HTTP/attacker-pc:8000", "10.0.0.5", 8000, False, "別台電腦的名稱（中繼）"),
    ("cifs/safety-host", "10.0.0.5", 8000, False, "不是 HTTP 服務"),
    ("", "10.0.0.5", 8000, False, "沒寫目標"),
    ("HTTP/localhost:8000", "127.0.0.1", 8000, True, "本機開 localhost"),
    ("HTTP/localhost:8000", "::ffff:127.0.0.1", 8000, True, "雙堆疊監聽下的本機 IPv4"),
    ("HTTP/localhost:8000", "::1", 8000, True, "本機 IPv6"),
    ("HTTP/localhost:8000", "10.0.0.7", 8000, False, "localhost 但連線來自別台（共用主機的本機埠中繼）"),
    ("HTTP/localhost:8888", "127.0.0.1", 8000, False, "本機但別的埠"),
    ("HTTP/[::1]:8000", "::1", 8000, True, "IPv6 字面值"),
    ("HTTP/safety-host:abc", "10.0.0.5", 8000, False, "埠號不是數字"),
]


def main() -> int:
    fails = 0
    for target, client, port, want, why in CASES:
        got = target_ok(target, client, port)
        print(("PASS " if got == want else "FAIL ") + f"{why}：{target!r} 從 {client} → {got}")
        fails += got != want
    os.environ["WINAUTH_PORTS"] = "8443"
    got = target_ok("HTTP/safety-host:8443", "10.0.0.5", 8000)
    print(("PASS " if got else "FAIL ") + "反向代理對外用 8443：設 WINAUTH_PORTS 後照收")
    fails += not got
    os.environ["WINAUTH_PORTS"] = "443"
    got = target_ok("HTTP/safety-host", "10.0.0.5", 8000, tls=True)
    print(("PASS " if got else "FAIL ") + "反向代理對外用 https 預設埠：WINAUTH_PORTS=443 後不帶埠號照收")
    fails += not got
    print(f"summary: {len(CASES) + 2 - fails} pass, {fails} fail")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
