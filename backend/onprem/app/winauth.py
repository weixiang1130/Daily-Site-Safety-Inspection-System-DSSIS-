# -*- coding: utf-8 -*-
"""Windows 自動登入（NTLM）：打開網頁就用目前登入 Windows 的公司帳號登入，不用打密碼。

為什麼不照公司 SSO 規格書走「導向 SSO → 帶 token 導回」
-------------------------------------------------------
實測 SSO 導回的 token 只是 base64 的 JSON，沒有簽章、AccessToken 是空的。
任何人自己組一個 token、把 UserId 換成別人的帳號，就能冒名登入，伺服器無從分辨。
公司 SSO 本身就是 NTLM 驗證，所以這裡讓本機伺服器自己跟瀏覽器做 NTLM：
使用體驗一樣（自動登入），但身分是 Windows 驗證過的，偽造不了。

為什麼用 NTLM 而不是 Negotiate（Kerberos）
------------------------------------------
伺服器是用個人帳號跑的，不是電腦帳號或註冊過 SPN 的服務帳號，解不開瀏覽器拿到的
Kerberos 票證；宣告 Negotiate 時瀏覽器會先選 Kerberos、失敗後不會退回。
正式環境若改用服務帳號並請資訊單位註冊 HTTP SPN，才能改成 Negotiate。

NTLM 是「同一條連線上三次來回」：
  1. 瀏覽器 GET，伺服器回 401 + WWW-Authenticate: NTLM
  2. 瀏覽器送 Type 1（協商），伺服器回 401 + Type 2（挑戰）
  3. 瀏覽器送 Type 3（回應），伺服器驗證成功
第 2、3 步之間的驗證狀態綁在那條 TCP 連線上，所以用 (IP, 埠) 當鍵暫存。
前面若加了反向代理（IIS／nginx），代理要設定成保持連線對應，否則握手會斷。

防中繼（NTLM relay）
-------------------
NTLM 只證明「這份回應對得上伺服器發的挑戰」，不證明是誰送來的。內網的攻擊者可以誘使
同事電腦向他驗證（LLMNR／WPAD 毒化、文件裡的 \\\\攻擊者\\x 網路路徑），再把驗證原封轉給
本機，就拿到那位同事的登入。兩道檢查擋這件事：
  1. 目標服務名稱（SPN）：瀏覽器在驗證裡寫明「我要登入的是 HTTP/<這台主機>」，
     而且受 NTLMv2 簽章保護、改不掉。被轉送的驗證寫的是 cifs/攻擊者 或 HTTP/攻擊者，
     不在允許清單就拒絕。允許清單預設為本機電腦名稱與完整網域名稱；要用其他名稱
     （例如資訊單位另設的 DNS 別名）才設 WINAUTH_HOSTS。localhost 只收來自本機的連線
     （共用主機上的同事可能被騙去開別人的本機埠）；埠號要是本服務的埠——沒帶埠號視為
     80／443，一樣要符合，前面有反向代理、對外用別的埠（含 80／443）時設 WINAUTH_PORTS。
  2. 通道綁定（Extended Protection）：伺服器走 HTTPS（設了 TLS_CERT_FILE）時，
     把憑證雜湊交給 Windows 比對，驗證只能用在這條 TLS 連線上。

直接用 ctypes 呼叫 Windows 的 SSPI（secur32.dll），不經 pywin32 的 sspi 模組：
那條路回傳時間戳時會載入 win32timezone → win32api，這台 Anaconda 的 pywin32
DLL 版本不一致、win32api 載不起來（LogonUser 不受影響）。ctypes 沒有這個相依。
"""
import base64
import ctypes
import hashlib
import os
import socket
import threading
import time
from ctypes import wintypes

PENDING_TTL = 30        # 秒：Type 2 送出後等 Type 3 的上限
PENDING_MAX = 500       # 同時進行中的握手上限，避免被灌爆記憶體

SECPKG_CRED_INBOUND = 1
SECPKG_CRED_OUTBOUND = 2
SECURITY_NATIVE_DREP = 0x10
SECBUFFER_TOKEN = 2
SECBUFFER_CHANNEL_BINDINGS = 14
SECPKG_ATTR_NAMES = 1
SECPKG_ATTR_CLIENT_SPECIFIED_TARGET = 27
SEC_E_OK = 0
SEC_I_CONTINUE_NEEDED = 0x00090312
MAX_TOKEN = 12288


class SecHandle(ctypes.Structure):
    _fields_ = [("dwLower", ctypes.c_size_t), ("dwUpper", ctypes.c_size_t)]


class SecBuffer(ctypes.Structure):
    _fields_ = [("cbBuffer", wintypes.ULONG), ("BufferType", wintypes.ULONG),
                ("pvBuffer", ctypes.c_void_p)]


class SecBufferDesc(ctypes.Structure):
    _fields_ = [("ulVersion", wintypes.ULONG), ("cBuffers", wintypes.ULONG),
                ("pBuffers", ctypes.POINTER(SecBuffer))]


_secur32 = None


def _lib():
    global _secur32
    if _secur32 is None:
        lib = ctypes.WinDLL("secur32")
        for fn in ("AcquireCredentialsHandleW", "AcceptSecurityContext",
                   "InitializeSecurityContextW", "QueryContextAttributesW",
                   "DeleteSecurityContext", "FreeCredentialsHandle", "FreeContextBuffer"):
            getattr(lib, fn).restype = ctypes.c_long
        _secur32 = lib
    return _secur32


def _hex(rc: int) -> str:
    return f"0x{rc & 0xFFFFFFFF:08X}"


def acquire_credentials(inbound=True) -> SecHandle:
    """inbound＝伺服器端（驗證別人）；outbound＝用者端（以目前 Windows 帳號送出，測試用）。"""
    cred = SecHandle()
    expiry = ctypes.c_longlong()
    rc = _lib().AcquireCredentialsHandleW(
        None, ctypes.c_wchar_p("NTLM"),
        SECPKG_CRED_INBOUND if inbound else SECPKG_CRED_OUTBOUND,
        None, None, None, None, ctypes.byref(cred), ctypes.byref(expiry))
    if rc != SEC_E_OK:
        raise OSError(f"AcquireCredentialsHandle 失敗 {_hex(rc)}")
    return cred


def in_desc(data: bytes, bindings: bytes = b""):
    """輸入 token（有的話再加通道綁定）的 SecBufferDesc。
    第二個回傳值要留著，免得緩衝區被回收。"""
    parts = [(SECBUFFER_TOKEN, data)]
    if bindings:
        parts.append((SECBUFFER_CHANNEL_BINDINGS, bindings))
    arr = (SecBuffer * len(parts))()
    keep = [arr]
    for i, (kind, blob) in enumerate(parts):
        buf = ctypes.create_string_buffer(blob, len(blob))
        keep.append(buf)
        arr[i] = SecBuffer(len(blob), kind, ctypes.cast(buf, ctypes.c_void_p))
    return SecBufferDesc(0, len(parts), arr), keep


def channel_bindings(cert_der: bytes) -> bytes:
    """RFC 5929 tls-server-end-point：伺服器憑證的雜湊，包成 SEC_CHANNEL_BINDINGS。
    雜湊演算法跟著憑證簽章走；MD5／SHA-1 簽章的憑證一律用 SHA-256。"""
    algo = "sha256"
    try:
        from cryptography import x509
        h = x509.load_der_x509_certificate(cert_der).signature_hash_algorithm
        if h is not None and h.name in ("sha384", "sha512"):
            algo = h.name
    except Exception:
        pass
    app = b"tls-server-end-point:" + hashlib.new(algo, cert_der).digest()
    # 表頭 8 個 ULONG：位址欄位都不用，最後兩個是應用資料的長度與位移（緊接表頭之後）
    header = b"\x00" * 24 + len(app).to_bytes(4, "little") + (32).to_bytes(4, "little")
    return header + app


def server_bindings() -> bytes:
    """設了 TLS_CERT_FILE 就回本機憑證的通道綁定，否則回空。"""
    path = os.environ.get("TLS_CERT_FILE", "").strip()
    if not path:
        return b""
    import ssl
    with open(path, encoding="ascii", errors="ignore") as f:
        pem = f.read()
    start = pem.index("-----BEGIN CERTIFICATE-----")
    end = pem.index("-----END CERTIFICATE-----", start) + len("-----END CERTIFICATE-----")
    return channel_bindings(ssl.PEM_cert_to_DER_cert(pem[start:end]))


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def allowed_hosts() -> set:
    """可接受的主機名稱（小寫）。不含 localhost：每一台電腦的 localhost 都是它自己，
    這個名稱證明不了瀏覽器要連的是這台——見 target_ok。"""
    hosts = [h.strip() for h in os.environ.get("WINAUTH_HOSTS", "").split(",") if h.strip()]
    if not hosts:
        hosts = [os.environ.get("COMPUTERNAME", ""), socket.gethostname(), socket.getfqdn()]
    return {h.lower() for h in hosts if h and h.lower() != "localhost"}


def allowed_ports(server_port) -> set:
    """可接受的埠號：本服務實際監聽的埠，加上 WINAUTH_PORTS（前面有反向代理、對外用別的埠時才設）。"""
    ports = {str(server_port)} if server_port else set()
    ports |= {p.strip() for p in os.environ.get("WINAUTH_PORTS", "").split(",") if p.strip().isdigit()}
    return ports


def target_ok(target: str, client_host: str = "", server_port=None, tls: bool = False) -> bool:
    """瀏覽器簽進驗證資料的目標服務名稱（HTTP/主機[:埠]），是不是指向這個服務。

    中繼（relay）的驗證，目標是受害者實際開的那個網址——攻擊者的主機或攻擊者開的埠，所以：
    - 主機要是這台的名稱（電腦名稱、完整網域名稱或 WINAUTH_HOSTS）。
      localhost 只在連線本身也來自這台（本機開 http://localhost:8000）時才收：在多人共用的
      Windows 主機上，別人可以在那台開一個本機埠，騙同一台的同事點 http://localhost:<埠>，
      再把驗證轉送過來——那種連線來自共用主機的位址，不是本機。
    - 埠號要是本服務收到這個請求的埠或 WINAUTH_PORTS。瀏覽器開預設埠時不寫埠號，所以沒帶埠號＝
      http 的 80／https 的 443，一樣要在允許的埠裡：服務跑在 8000 時，同一台主機上有人自己開 80、
      騙人開 http://<主機>/ 再轉送過來，簽的是不帶埠號的 HTTP/<主機>，不能因為沒寫埠號就放行。
    """
    t = (target or "").strip().lower()
    if not t.startswith("http/"):
        return False
    host, port = t[5:], ""
    if host.startswith("["):                            # IPv6 字面值 [::1]:8000
        host, _, rest = host[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif ":" in host:
        host, port = host.rsplit(":", 1)
    if not port:
        port = "443" if tls else "80"
    if not port.isdigit() or port not in allowed_ports(server_port):
        return False
    if host in LOOPBACK:
        client = (client_host or "").lower()
        if client.startswith("::ffff:"):               # 雙堆疊監聽時 IPv4 來源長這樣
            client = client[7:]
        return client in LOOPBACK
    return host in allowed_hosts()


def out_desc():
    buf = ctypes.create_string_buffer(MAX_TOKEN)
    sb = SecBuffer(MAX_TOKEN, SECBUFFER_TOKEN, ctypes.cast(buf, ctypes.c_void_p))
    return SecBufferDesc(0, 1, ctypes.pointer(sb)), (buf, sb)


class ServerContext:
    """一次伺服器端 NTLM 握手。"""

    def __init__(self, cred: SecHandle, bindings: bytes = b""):
        self.cred = cred
        self.bindings = bindings
        self.ctx = SecHandle()
        self.started = False

    def accept(self, token: bytes):
        """回傳 (完成與否, 要回給瀏覽器的 token bytes)。失敗丟 OSError。"""
        idesc, _keep_in = in_desc(token, self.bindings)
        odesc, keep_out = out_desc()
        attrs = wintypes.ULONG()
        expiry = ctypes.c_longlong()
        rc = _lib().AcceptSecurityContext(
            ctypes.byref(self.cred), ctypes.byref(self.ctx) if self.started else None,
            ctypes.byref(idesc), 0, SECURITY_NATIVE_DREP, ctypes.byref(self.ctx),
            ctypes.byref(odesc), ctypes.byref(attrs), ctypes.byref(expiry))
        if rc not in (SEC_E_OK, SEC_I_CONTINUE_NEEDED):
            raise OSError(_hex(rc))
        self.started = True
        sb = keep_out[1]
        return rc == SEC_E_OK, ctypes.string_at(sb.pvBuffer, sb.cbBuffer)

    def _query_str(self, attr: int) -> str:
        p = ctypes.c_wchar_p()
        rc = _lib().QueryContextAttributesW(ctypes.byref(self.ctx), attr, ctypes.byref(p))
        if rc != SEC_E_OK:
            raise OSError(f"QueryContextAttributes({attr}) 失敗 {_hex(rc)}")
        try:
            return p.value or ""
        finally:
            _lib().FreeContextBuffer(p)

    def user_name(self) -> str:
        """驗證完成後取得「網域\\帳號」。"""
        return self._query_str(SECPKG_ATTR_NAMES)

    def client_target(self) -> str:
        """用戶端宣告要登入的服務名稱（如 HTTP/主機名稱）。沒有就回空字串。"""
        try:
            return self._query_str(SECPKG_ATTR_CLIENT_SPECIFIED_TARGET)
        except OSError:
            return ""

    def close(self):
        if self.started:
            _lib().DeleteSecurityContext(ctypes.byref(self.ctx))
            self.started = False


class SecWinntAuthIdentity(ctypes.Structure):
    _fields_ = [("User", ctypes.c_wchar_p), ("UserLength", wintypes.ULONG),
                ("Domain", ctypes.c_wchar_p), ("DomainLength", wintypes.ULONG),
                ("Password", ctypes.c_wchar_p), ("PasswordLength", wintypes.ULONG),
                ("Flags", wintypes.ULONG)]


SEC_WINNT_AUTH_IDENTITY_UNICODE = 2


class BerVal(ctypes.Structure):
    _fields_ = [("bv_len", wintypes.ULONG), ("bv_val", ctypes.c_void_p)]


LDAP_AUTH_NEGOTIATE = 0x0486
LDAP_OPT_PROTOCOL_VERSION = 0x11
LDAP_OPT_SIGN = 0x95
LDAP_OPT_ENCRYPT = 0x96
LDAP_INVALID_CREDENTIALS = 49
WHOAMI_OID = "1.3.6.1.4.1.4203.1.11.3"
_wldap = None


def _ldap_lib():
    global _wldap
    if _wldap is None:
        lib = ctypes.WinDLL("wldap32")
        lib.ldap_initW.restype = ctypes.c_void_p
        lib.ldap_initW.argtypes = [ctypes.c_wchar_p, wintypes.ULONG]
        lib.ldap_set_optionW.restype = wintypes.ULONG
        lib.ldap_set_optionW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.ldap_bind_sW.restype = wintypes.ULONG
        lib.ldap_bind_sW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, wintypes.ULONG]
        lib.ldap_extended_operation_sW.restype = wintypes.ULONG
        lib.ldap_extended_operation_sW.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(ctypes.POINTER(BerVal))]
        lib.ldap_unbind.argtypes = [ctypes.c_void_p]
        lib.ber_bvfree.argtypes = [ctypes.POINTER(BerVal)]
        lib.ldap_memfreeW.argtypes = [ctypes.c_wchar_p]
        _wldap = lib
    return _wldap


def ldap_verify(dns_domain: str, user: str, domain: str, password: str = None) -> str:
    """把帳號密碼交給公司網域控制站（DC）驗證（LDAP Negotiate bind，簽章＋加密），
    成功回 DC 認定的身分（「網域\\帳號」），帳密錯丟 PermissionError，其他錯誤丟 OSError。

    為什麼用這條：本機的 LogonUser／SSPI 都算「登入這台電腦」，會被本機群組原則
    （不給一般使用者網路登入）擋下；交給 DC 驗證就不受這台電腦的原則影響。
    password 為 None 時用目前登入者身分（只給測試用）。"""
    lib = _ldap_lib()
    ld = lib.ldap_initW(dns_domain, 389)
    if not ld:
        raise OSError("ldap_init 失敗")
    try:
        on = ctypes.c_void_p(1)
        ver = wintypes.ULONG(3)
        lib.ldap_set_optionW(ld, LDAP_OPT_PROTOCOL_VERSION, ctypes.byref(ver))
        lib.ldap_set_optionW(ld, LDAP_OPT_SIGN, ctypes.byref(on))
        lib.ldap_set_optionW(ld, LDAP_OPT_ENCRYPT, ctypes.byref(on))
        ident = None
        if password is not None:
            if not password:
                raise PermissionError("空密碼")
            ident = SecWinntAuthIdentity(user, len(user), domain or "", len(domain or ""),
                                         password, len(password), SEC_WINNT_AUTH_IDENTITY_UNICODE)
        rc = lib.ldap_bind_sW(ld, None, ctypes.byref(ident) if ident else None, LDAP_AUTH_NEGOTIATE)
        if rc == LDAP_INVALID_CREDENTIALS:
            raise PermissionError("帳號或密碼錯誤")
        if rc != 0:
            raise OSError(f"LDAP bind 失敗（{rc}）")
        # 問 DC「我現在是誰」，確認綁定的確實是這個帳號（不是匿名或 Guest）
        oid = ctypes.c_wchar_p()
        data = ctypes.POINTER(BerVal)()
        rc = lib.ldap_extended_operation_sW(ld, WHOAMI_OID, None, None, None,
                                            ctypes.byref(oid), ctypes.byref(data))
        if rc != 0 or not data:
            raise OSError(f"LDAP whoami 失敗（{rc}）")
        try:
            raw = ctypes.string_at(data.contents.bv_val, data.contents.bv_len).decode("utf-8", "replace")
        finally:
            lib.ber_bvfree(data)
            if oid:
                lib.ldap_memfreeW(oid)
        return raw[2:] if raw.startswith("u:") else raw
    finally:
        lib.ldap_unbind(ld)


_cred = None
_bindings_cache = None
_pending: dict = {}     # (ip, port) → (建立時間, ServerContext)
_lock = threading.Lock()


class WinAuthError(Exception):
    """persistent=True：這台電腦／這個網址再試也一樣（Windows 驗證被拒、驗證目標不符），登入頁會記住、
    之後直接顯示帳密登入；False：這一次的狀況（握手中斷、同時登入太多），下次開頁照常再試自動登入。"""

    def __init__(self, msg: str, persistent: bool = False):
        super().__init__(msg)
        self.persistent = persistent


def _bindings() -> bytes:
    global _bindings_cache
    if _bindings_cache is None:
        _bindings_cache = server_bindings()
    return _bindings_cache


def _msg_type(raw: bytes) -> int:
    if len(raw) < 12 or raw[:8] != b"NTLMSSP\x00":
        return 0
    return int.from_bytes(raw[8:12], "little")


def _sweep(now: float):
    for k in [k for k, (t, _) in _pending.items() if now - t > PENDING_TTL]:
        _pending.pop(k)[1].close()


def step(conn_key, header: str, tls: bool = False, server_port=None):
    """處理一次 Authorization 標頭。

    conn_key：(用戶端 IP, 埠)，握手狀態綁在這條連線上；IP 也用來判斷 localhost 目標（見 target_ok）。
    tls：這個請求是不是走 HTTPS（是的話加通道綁定）。
    server_port：本服務實際收到這個請求的埠（比對驗證目標裡的埠號）。
    回傳 ("challenge", 要放進 WWW-Authenticate 的值) 或 ("done", "網域\\帳號")。
    標頭格式不對、驗證失敗丟 WinAuthError。
    """
    global _cred
    scheme, _, data = (header or "").partition(" ")
    if scheme.lower() not in ("ntlm", "negotiate") or not data.strip():
        raise WinAuthError("缺少 NTLM 驗證資料")
    try:
        raw = base64.b64decode(data.strip(), validate=True)
    except ValueError:
        raise WinAuthError("NTLM 驗證資料格式錯誤")
    kind = _msg_type(raw)
    now = time.time()

    with _lock:
        _sweep(now)
        if _cred is None:
            _cred = acquire_credentials(inbound=True)
        if kind == 1:
            if len(_pending) >= PENDING_MAX:
                raise WinAuthError("同時登入的人太多，請稍後再試")
            old = _pending.pop(conn_key, None)
            if old:
                old[1].close()
            sc = ServerContext(_cred, _bindings() if tls else b"")
            _pending[conn_key] = (now, sc)
        elif kind == 3:
            entry = _pending.pop(conn_key, None)
            if not entry:
                raise WinAuthError("NTLM 握手中斷（連線沒有保持），請重新整理")
            sc = entry[1]
        else:
            raise WinAuthError("不支援的 NTLM 訊息")

    try:
        done, out = sc.accept(raw)
    except OSError as e:
        sc.close()
        with _lock:
            _pending.pop(conn_key, None)
        raise WinAuthError(f"Windows 驗證失敗（{e}）", persistent=True)

    if kind == 1:
        return "challenge", "NTLM " + base64.b64encode(out).decode()
    try:
        if not done:
            raise WinAuthError("Windows 驗證未完成")
        target = sc.client_target()
        if not target_ok(target, str(conn_key[0]) if conn_key else "", server_port, tls):
            # 被轉送（中繼）的驗證，目標會是 cifs/攻擊者、HTTP/攻擊者；沒寫目標的也不收
            print(f"[auth] Windows 自動登入拒絕：驗證目標 {target or '（未提供）'} 不是本機")
            raise WinAuthError("驗證目標不是這台主機，已拒絕。請直接開本系統的網址登入", persistent=True)
        return "done", sc.user_name()
    finally:
        sc.close()
