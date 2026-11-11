"""監聽 socket 測試（app/serve.py listen_sockets）：各種 HOST 設定實際接得到 IPv4／IPv6 連線。

為什麼：只聽 IPv4 時，Windows 用 localhost／電腦名稱連線每條都要多等約 2 秒（先試 IPv6）。
e2e 經 run_test_server.cmd → app.serve 走 127.0.0.1＋::1 這一種；這支補 0.0.0.0（雙堆疊）與指定位址。

用法（在 backend/onprem 目錄下）：python ../tools/test_serve_listen.py
全過結束碼 0；有失敗列出並回 1。不需要資料庫。
"""
from __future__ import annotations

import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "onprem"))

from app.serve import listen_sockets  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(ok, name):
    RESULTS.append((bool(ok), name))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def connects(family, addr, port) -> bool:
    try:
        with socket.socket(family, socket.SOCK_STREAM) as c:
            c.settimeout(2)
            c.connect((addr, port))
        return True
    except OSError:
        return False


def main() -> None:
    port = free_port()
    socks = listen_sockets("0.0.0.0", port)
    try:
        if socket.has_dualstack_ipv6():
            check(len(socks) == 1 and socks[0].family == socket.AF_INET6, "HOST=0.0.0.0：一個 IPv6 雙堆疊 socket")
            check(connects(socket.AF_INET6, "::1", port), "HOST=0.0.0.0：IPv6（::1）連得到")
        else:
            check(len(socks) == 1 and socks[0].family == socket.AF_INET, "HOST=0.0.0.0：沒有 IPv6 時退回只聽 IPv4")
        check(connects(socket.AF_INET, "127.0.0.1", port), "HOST=0.0.0.0：IPv4（127.0.0.1）連得到")
    finally:
        for s in socks:
            s.close()

    port = free_port()
    socks = listen_sockets("127.0.0.1", port)
    try:
        fams = sorted(s.getsockname()[0] for s in socks)
        check(fams in (["127.0.0.1", "::1"], ["127.0.0.1"]), f"HOST=127.0.0.1：只聽本機（{fams}）")
        check(connects(socket.AF_INET, "127.0.0.1", port), "HOST=127.0.0.1：IPv4 本機連得到")
        if "::1" in fams:
            check(connects(socket.AF_INET6, "::1", port), "HOST=127.0.0.1：IPv6 本機（::1）連得到")
        check(all(s.getsockname()[0] in ("127.0.0.1", "::1") for s in socks), "HOST=127.0.0.1：沒有聽其他網卡")
    finally:
        for s in socks:
            s.close()

    port = free_port()
    socks = listen_sockets("127.0.0.1", port)
    for s in socks:
        s.close()
    try:
        busy = socket.create_server(("127.0.0.1", port))
        try:
            listen_sockets("127.0.0.1", port)
            check(False, "埠被占用時丟 OSError（serve.py 轉成清楚的錯誤訊息）")
        except OSError:
            check(True, "埠被占用時丟 OSError（serve.py 轉成清楚的錯誤訊息）")
        finally:
            busy.close()
    except OSError:
        pass

    for ok, name in RESULTS:
        print(("PASS " if ok else "FAIL ") + name)
    fails = sum(1 for ok, _ in RESULTS if not ok)
    print(f"summary: {len(RESULTS) - fails} pass, {fails} fail")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
