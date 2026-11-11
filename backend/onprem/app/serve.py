# -*- coding: utf-8 -*-
"""啟動地端伺服器（backend/scripts/run_server.cmd 呼叫）。

.env.onprem 有設 TLS_CERT_FILE、TLS_KEY_FILE 就走 HTTPS，否則跟以前一樣是 HTTP。
用這支而不是直接在 .cmd 裡呼叫 uvicorn：.cmd 讀不到 .env.onprem，憑證路徑只寫在一處。

HTTPS 的用途：
- 帳號密碼登入時，AD 密碼不會在網路上明文傳送；
- Windows 自動登入會加上通道綁定（見 app/winauth.py），驗證只能用在這條連線。
憑證請用資訊單位的內部 CA 簽發（主體別名要含主機電腦名稱），同事的瀏覽器才不會跳警告。
"""
import os
import socket
import sys

from .envfile import load_env


def listen_sockets(host: str, port: int) -> list:
    """建立監聽 socket，IPv4 與 IPv6 都聽。

    為什麼：Windows 把 localhost 與電腦名稱先解析成 IPv6（::1、fe80::…），只聽 IPv4 時每條新連線都要先等
    IPv6 連不上再退回 IPv4，**每次約 2 秒**（2026-11-11 實測：localhost／電腦名稱 2.3 秒、127.0.0.1 0.2 秒）。
    Windows 自動登入一定要用電腦名稱或 localhost 開（IP 不行），所以每個人開站都會卡這 2 秒。
      - HOST=0.0.0.0（預設）→ 一個 IPv6 雙堆疊 socket（"::"，同時收 IPv4）
      - HOST=127.0.0.1／localhost → 127.0.0.1 與 ::1 各一個（只聽本機）
      - 其他（指定某張網卡的 IPv4／IPv6）→ 照設定只聽那一個
    這台沒有 IPv6 時退回只聽 IPv4，行為與以前相同。"""
    if host in ("0.0.0.0", "", "::"):
        if socket.has_dualstack_ipv6():
            try:
                return [socket.create_server(("::", port), family=socket.AF_INET6, dualstack_ipv6=True)]
            except OSError as e:
                print(f"[serve] IPv6 雙堆疊監聽失敗，只聽 IPv4：{e}", flush=True)
        return [socket.create_server(("0.0.0.0", port))]
    if host in ("127.0.0.1", "localhost"):
        socks = [socket.create_server(("127.0.0.1", port))]
        try:
            socks.append(socket.create_server(("::1", port), family=socket.AF_INET6))
        except OSError as e:
            print(f"[serve] ::1 監聽失敗，只聽 127.0.0.1：{e}", flush=True)
        return socks
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    return [socket.create_server((host, port), family=fam)]


def main():
    load_env()
    # 上線組態守衛：印設定摘要；非開發環境的危險組態拒絕啟動（見 app/config_guard.py）
    from .config_guard import enforce
    enforce(lambda m: print(m, flush=True))
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    cert = os.environ.get("TLS_CERT_FILE", "").strip()
    key = os.environ.get("TLS_KEY_FILE", "").strip()
    opts = {}
    if cert or key:
        if not (cert and key and os.path.isfile(cert) and os.path.isfile(key)):
            sys.exit("[serve] TLS_CERT_FILE／TLS_KEY_FILE 要兩個都設、檔案都要存在")
        opts = {"ssl_certfile": cert, "ssl_keyfile": key}
        # 走 HTTPS 時 session cookie 只在 HTTPS 送出
        os.environ.setdefault("HTTPS_ONLY", "true")
        print(f"[serve] HTTPS，埠 {port}")
    else:
        print(f"[serve] HTTP，埠 {port}")

    import uvicorn
    try:
        socks = listen_sockets(host, port)
    except OSError as e:
        sys.exit(f"[serve] 無法監聽 {host}:{port}（埠被占用或位址不存在）：{e}")
    print("[serve] 監聽 " + "、".join(
        f"[{s.getsockname()[0]}]:{port}" if s.family == socket.AF_INET6 else f"{s.getsockname()[0]}:{port}"
        for s in socks) + ("（IPv4＋IPv6 雙堆疊）" if len(socks) == 1 and socks[0].family == socket.AF_INET6 else ""),
        flush=True)
    # 前面有 IIS 等本機反向代理時（HOST=127.0.0.1），代理可能從 ::1 連進來（localhost 先解析成 IPv6）；
    # uvicorn 預設只信任 127.0.0.1 送來的 X-Forwarded-*，::1 與雙堆疊下的 ::ffff:127.0.0.1 要一起列
    uvicorn.Server(uvicorn.Config("app.main:app", host=host, port=port,
                                  forwarded_allow_ips="127.0.0.1,::1,::ffff:127.0.0.1", **opts)).run(sockets=socks)


if __name__ == "__main__":
    main()
