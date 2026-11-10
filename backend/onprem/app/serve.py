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
import sys

from .envfile import load_env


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
    uvicorn.run("app.main:app", host=host, port=port, **opts)


if __name__ == "__main__":
    main()
