# -*- coding: utf-8 -*-
"""資料模型與連線設定。

預設連 SQL Server LocalDB（本機開發），與未來公司內網的 SQL Server 同一種資料庫，
因此開發期間寫的 DDL、查詢、型別行為與正式環境一致，遷移時不需重新驗證。

連線來源（優先序）：
  1. 環境變數 DATABASE_URL —— 直接指定完整連線字串
  2. 環境變數 DB_BACKEND=sqlite —— 退回 SQLite（無 SQL Server 的環境用）
  3. 預設 —— SQL Server LocalDB 的 SafetyOps 資料庫

搬到公司內網時只需設定：
  DATABASE_URL=mssql+pyodbc://user:pw@SRV-DB01/SafetyOps?driver=ODBC+Driver+17+for+SQL+Server

所有中文欄位一律使用 Unicode / UnicodeText，在 SQL Server 上對應 NVARCHAR /
NVARCHAR(MAX)，避免非 Unicode 定序造成中文亂碼。
"""
import os
import urllib.parse
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    Boolean, Column, Date, DateTime, ForeignKey, Index, Integer, Numeric, Unicode,
    UnicodeText, UniqueConstraint, create_engine, text,
)
from sqlalchemy.dialects import mssql
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

# 設定檔一定要在讀連線與路徑之前載入。收集程式是先 import 本模組、main() 才 load_env()——
# 沒有這行，設定檔裡的 MSSQL_SERVER／UPLOAD_DIR 對收集程式無效，正式主機改用 SQL Server Express 時
# 收集程式會靜靜連回 LocalDB。load_env 可重複呼叫；已存在的環境變數優先（測試站、雲端排程不受影響）
from .envfile import load_env  # noqa: E402

load_env()

from .paths import data_path  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 上傳檔（照片、簽名、PDF、監視器截圖）的根目錄。各模組一律從這裡取，不各自拼路徑
# 優先序：UPLOAD_DIR（測試站另指）→ 正式主機 <DATA_DIR>/uploads → 開發機 backend/onprem/uploads
UPLOAD_DIR = os.environ.get("UPLOAD_DIR") or data_path("uploads", os.path.join(BASE_DIR, "uploads"))


def utf16_len(s: str) -> int:
    """SQL Server NVARCHAR(n) 的 n 是 UTF-16 單位：emoji、擴充區漢字（𠮷）一個字算 2。"""
    return len(s.encode("utf-16-le")) // 2


def cut_nvarchar(s: str, n: int) -> str:
    """依 NVARCHAR(n) 截斷，不切開半個字。用 len(s) 截，含 emoji 的值截完仍超長，
    寫入時「String or binary data would be truncated」——填單是 500、搬遷是整批回滾。"""
    if utf16_len(s) <= n:
        return s
    out, used = [], 0
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if used + w > n:
            break
        out.append(ch)
        used += w
    return "".join(out)


SLOT_KEY_LEN = 48   # signatures.slot_key：要進唯一索引，不能改 MAX


def slot_key_of(key: str) -> str:
    """簽名格 key → 存進 signatures.slot_key 與 sign_slots 的值。廠商名太長時改成
    前段＋雜湊：格子名稱（role）照樣完整，key 只是識別。填單、搬遷、簽核比對都用這一個，
    兩邊各截各的就會出現「明明簽了卻顯示未簽、再簽又說被別人簽了」。"""
    import hashlib
    if utf16_len(key) <= SLOT_KEY_LEN:
        return key
    return cut_nvarchar(key, 39) + "#" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]

# --------------------------------------------------------------------------
# 連線字串
# --------------------------------------------------------------------------
MSSQL_SERVER = os.environ.get("MSSQL_SERVER", r"(localdb)\MSSQLLocalDB")
MSSQL_DATABASE = os.environ.get("MSSQL_DATABASE", "SafetyOps")
MSSQL_DRIVER = os.environ.get("MSSQL_DRIVER", "ODBC Driver 17 for SQL Server")


def _localdb_url() -> str:
    odbc = (f"DRIVER={{{MSSQL_DRIVER}}};SERVER={MSSQL_SERVER};"
            f"DATABASE={MSSQL_DATABASE};Trusted_Connection=yes;"
            f"TrustServerCertificate=yes;")
    return "mssql+pyodbc:///?odbc_connect=" + urllib.parse.quote_plus(odbc)


def _sqlite_url() -> str:
    return "sqlite:///" + os.path.join(BASE_DIR, "safety.db").replace("\\", "/")


def _normalize(url: str) -> str:
    """雲端平台常給 postgres:// 開頭的連線字串，SQLAlchemy 2.x 不再接受。"""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


if os.environ.get("DATABASE_URL"):
    DATABASE_URL = _normalize(os.environ["DATABASE_URL"])
elif os.environ.get("DB_BACKEND", "mssql").lower() == "sqlite":
    DATABASE_URL = _sqlite_url()
else:
    DATABASE_URL = _localdb_url()

IS_SQLITE = DATABASE_URL.startswith("sqlite")
IS_MSSQL = DATABASE_URL.startswith("mssql")

_engine_kwargs = {"echo": False, "pool_pre_ping": True}
if IS_SQLITE:
    # timeout：工地檢視器（site_runner）是三條收集執行緒＋API 同進程共用
    # 這一個檔，「更新工項.cmd」還會另開一個程序寫入。預設 5 秒的鎖等待
    # 在首輪全量同步的長交易期間不夠，撞上就是 database is locked、
    # 該輪資料靜默消失。
    _engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
elif IS_MSSQL:
    # pyodbc 批次寫入加速，僅 mssql+pyodbc 支援，其他方言傳入會直接報錯
    _engine_kwargs["fast_executemany"] = True
    # 連線池：預設 5＋10 在 20 人同時操作的壓測裡排隊（CPU 都不到兩成，延遲在等連線）
    _engine_kwargs["pool_size"] = 10
    _engine_kwargs["max_overflow"] = 20

engine = create_engine(DATABASE_URL, **_engine_kwargs)

if IS_SQLITE:
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _sqlite_concurrency(dbapi_conn, _record):
        # WAL 讓「讀」不被「寫」擋住：牆面每分鐘查詢、收集程式隨時寫入，
        # 預設 rollback journal 之下兩者互斥
        dbapi_conn.execute("PRAGMA journal_mode=WAL")
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


# --------------------------------------------------------------------------
# 主檔
# --------------------------------------------------------------------------
class Site(Base):
    """工地。"""
    __tablename__ = "sites"
    id = Column(Integer, primary_key=True)
    code = Column(Unicode(32), unique=True, nullable=False)
    name = Column(Unicode(128), nullable=False)
    active = Column(Boolean, default=True)
    # 事業處。雲端 migration 004 就加了，地端一直沒跟上，而共用前端的工地
    # 下拉是依 department 分組的（frontend/common.js），少了它就分不了組。
    department = Column(Unicode(64))
    sort_order = Column(Integer, nullable=False, default=0)
    board_config = Column(UnicodeText)
    board_revision = Column(Integer, default=0)
    # 工地看板監視器格的預設顯示（alerts／live）。只存在地端、不隨表單同步：
    # 監視器只有地端有，board_config 則以雲端為準、每次同步整包蓋掉，放進去會被洗掉
    board_cctv_mode = Column(Unicode(8))
    # 地端專屬的看板設定覆寫（JSON：{區塊: {"value", "base", "at"}}，見 app/site_board.py apply_local）。
    # board_config 仍整包以雲端為準；只想改內網看板的某一區塊（例如緊急連絡人）時放這裡，
    # 雲端沒動那一區塊就一直套用，雲端之後改了那一區塊才以雲端為準
    board_local = Column(UnicodeText)


class Vendor(Base):
    """責任廠商（供應商 / 協力商）。"""
    __tablename__ = "vendors"
    id = Column(Integer, primary_key=True)
    code = Column(Unicode(32), unique=True, nullable=False)
    name = Column(Unicode(128), nullable=False)
    active = Column(Boolean, default=True)


class User(Base):
    """使用者。原型階段用帳密，日後可換成公司 AD/SSO，只需改 auth.py。"""
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(Unicode(64), unique=True, nullable=False)
    password_hash = Column(Unicode(255), nullable=False)
    display_name = Column(Unicode(64), nullable=False)
    employee_no = Column(Unicode(32))          # 對應門禁系統人員編號，如 EMP-081
    role = Column(Unicode(16), default="inspector")  # inspector/safety/manager/admin
    site_id = Column(Integer, ForeignKey("sites.id"))
    active = Column(Boolean, default=True)
    site = relationship("Site")


# --------------------------------------------------------------------------
# 表單模板（由 backend/data/forms.json 匯入，來源為公司自主檢查表範本）
# --------------------------------------------------------------------------
class FormTemplate(Base):
    __tablename__ = "form_templates"
    form_code = Column(Unicode(8), primary_key=True)
    title = Column(Unicode(128), nullable=False)
    short_name = Column(Unicode(64))
    form_type = Column(Unicode(16))            # single=單次 / monthly=月曆型
    item_count = Column(Integer, default=0)
    active = Column(Boolean, default=True)
    items = relationship("FormItem", back_populates="form",
                         order_by="FormItem.seq", cascade="all, delete-orphan")


class FormItem(Base):
    __tablename__ = "form_items"
    id = Column(Integer, primary_key=True)
    form_code = Column(Unicode(8), ForeignKey("form_templates.form_code"), nullable=False)
    seq = Column(Integer, nullable=False)
    category = Column(Unicode(64))
    hazard_code = Column(Unicode(16))
    hazard_label = Column(Unicode(32))
    text = Column(UnicodeText, nullable=False)
    form = relationship("FormTemplate", back_populates="items")
    __table_args__ = (UniqueConstraint("form_code", "seq", name="uq_form_seq"),)


# --------------------------------------------------------------------------
# 巡檢單
# --------------------------------------------------------------------------
class Inspection(Base):
    __tablename__ = "inspections"
    id = Column(Integer, primary_key=True)
    # 雲端那一筆的 id。表單留在雲端讓工地用手機填報，戰情室在地端，
    # 由 collectors/sync_forms.py 定時抓回來。比對用這個欄位而不是 id——
    # 兩邊各自產生流水號，直接沿用會撞號，把不同的資料蓋掉。
    cloud_id = Column(Integer, index=True)
    site_id = Column(Integer, ForeignKey("sites.id"), nullable=False)
    # 棟別（如辦公棟／住宅棟）。主場站領有兩張建照但實為同一塊工地，
    # 填報不拆成兩個工地，以棟別區分。允許為空：既有資料沒有這個欄位。
    building = Column(Unicode(32))
    form_code = Column(Unicode(8), ForeignKey("form_templates.form_code"), nullable=False)
    inspect_date = Column(Date, nullable=False, default=date.today)
    location = Column(Unicode(128))            # 檢查地點 / 位置編號
    vendor_name = Column(Unicode(64))          # 受檢廠商
    weather = Column(Unicode(16))
    inspector_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    # 實際執行檢查的人。現場共用同一組帳號登入，inspector_id 只能代表
    # 「哪個工地帳號送的」，答不出「這張表是誰檢查的」，而稽核與事故調查
    # 都要問這件事。允許為空：既有資料沒有這個欄位，補值只會是猜測。
    inspector_name = Column(Unicode(64))
    status = Column(Unicode(16), default="draft")   # draft/submitted/approved
    submitted_at = Column(DateTime)
    approved_at = Column(DateTime)
    pdf_path = Column(Unicode(255))
    created_at = Column(DateTime, default=datetime.now)
    # 由雲端同步過來的不符合項數。同步只帶彙總、不帶逐項結果——逐項資料量大，
    # 而牆上只需要「幾項不符合」。本機自己填的表單此欄為空，改由 results 計算。
    fail_count = Column(Integer)
    # 以下三欄對應雲端 migration 013～015，為填報搬回地端預先建好（雲端同步目前不帶）。
    # 簽名格清單（JSON 文字：SQL Server 沒有 JSONB；格式同雲端 sign_slots）
    sign_slots = Column(UnicodeText)
    # 第幾次修改（0＝原版）。修改前的內容存在 form_revisions
    revision = Column(Integer, nullable=False, default=0)
    # 最後異動時間。雲端由觸發器維護，這裡由 ORM 的 onupdate 維護
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        # 「今日/近 N 日、某工地已交哪些巡檢單」是首頁與儀表板最常見的查詢
        Index("ix_inspections_date_site", "inspect_date", "site_id"),
    )

    site = relationship("Site")
    form = relationship("FormTemplate")
    inspector = relationship("User")
    results = relationship("InspectionResult", back_populates="inspection",
                           cascade="all, delete-orphan")
    signatures = relationship("Signature", back_populates="inspection",
                              cascade="all, delete-orphan")
    findings = relationship("Finding", back_populates="inspection")


class InspectionResult(Base):
    __tablename__ = "inspection_results"
    id = Column(Integer, primary_key=True)
    inspection_id = Column(Integer, ForeignKey("inspections.id"), nullable=False)
    item_id = Column(Integer, ForeignKey("form_items.id"), nullable=False)
    day = Column(Integer)                     # 月曆型表單專用：1..31，單次型為 None
    result = Column(Unicode(8), nullable=False)  # pass/fail/na
    remark = Column(UnicodeText)
    inspection = relationship("Inspection", back_populates="results")
    item = relationship("FormItem")


# --------------------------------------------------------------------------
# 缺失單 —— 儀表板核心資料
# --------------------------------------------------------------------------
class Finding(Base):
    __tablename__ = "findings"
    id = Column(Integer, primary_key=True)
    # 雲端那一筆的 id。表單留在雲端讓工地用手機填報，戰情室在地端，
    # 由 collectors/sync_forms.py 定時抓回來。比對用這個欄位而不是 id——
    # 兩邊各自產生流水號，直接沿用會撞號，把不同的資料蓋掉。
    cloud_id = Column(Integer, index=True)
    site_id = Column(Integer, ForeignKey("sites.id"), nullable=False)
    # 棟別，沿用所屬表單（見 Inspection.building 的說明）
    building = Column(Unicode(32))
    inspection_id = Column(Integer, ForeignKey("inspections.id"))
    coordination_id = Column(Integer, ForeignKey("coordinations.id"))
    item_id = Column(Integer, ForeignKey("form_items.id"))
    source = Column(Unicode(24), default="inspection")
    # inspection=自主檢查 / coordination=協議巡視 / daily_report=應變小組日報 /
    # audit=主管抽查 / device=設備自動告警(未來由廠商 API 寫入)
    found_at = Column(DateTime, default=datetime.now)
    location = Column(Unicode(128))
    hazard_code = Column(Unicode(16))
    hazard_label = Column(Unicode(32))
    description = Column(UnicodeText, nullable=False)
    vendor_id = Column(Integer, ForeignKey("vendors.id"))
    responsible_person = Column(Unicode(64))
    dispositions = Column(Unicode(64))                  # 處置方式（可複選，逗號分隔）
    review_note = Column(UnicodeText)                   # 覆驗不通過的紀錄
    severity = Column(Unicode(16), default="minor")     # minor/major/critical/stop_work
    action_type = Column(Unicode(16), default="onsite")  # onsite=當場改善 / scheduled=限期改善
    due_date = Column(Date)
    fixed_at = Column(DateTime)
    fix_note = Column(UnicodeText)
    verifier_id = Column(Integer, ForeignKey("users.id"))
    verified_at = Column(DateTime)
    status = Column(Unicode(16), default="open")   # open/fixed/verified/closed
    penalty = Column(Numeric(12, 2))
    # 多張照片以換行分隔（前端每欄最多 10 張，一張路徑約 40 字）：255 字放不下 7 張以上
    photo_before = Column(UnicodeText)
    photo_after = Column(UnicodeText)
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.now)
    # 最後異動時間（雲端 migration 015；雲端由觸發器維護，這裡由 ORM 維護）
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        # 儀表板主查詢：某區間（+某工地）的缺失
        Index("ix_findings_found_site", "found_at", "site_id"),
        # 未結案 / 逾期追蹤
        Index("ix_findings_status_due", "status", "due_date"),
        # 災害類別分布、廠商缺失排行
        Index("ix_findings_hazard", "hazard_code"),
        Index("ix_findings_vendor", "vendor_id"),
    )

    site = relationship("Site")
    vendor = relationship("Vendor")
    inspection = relationship("Inspection", back_populates="findings")
    coordination = relationship("Coordination", back_populates="findings")
    item = relationship("FormItem")

    @property
    def is_overdue(self) -> bool:
        if self.status in ("verified", "closed"):
            return False
        if self.action_type != "scheduled" or not self.due_date:
            return False
        return self.due_date < date.today()

    def mark_fixed_onsite(self, note: Optional[str] = None) -> None:
        """立即改善＝當場已改善，狀態進「待複驗」等安衛人員覆驗。

        自主檢查、協議巡視、單筆開立、監視器確認屬實四個入口共用這一份，
        規則改了才不會有某個入口沒跟上。
        """
        self.fixed_at = datetime.now()
        self.fix_note = (note or "").strip() or "當場改善完成"
        self.status = "fixed"


# --------------------------------------------------------------------------
# 電子簽名
# --------------------------------------------------------------------------
class Signature(Base):
    __tablename__ = "signatures"
    id = Column(Integer, primary_key=True)
    inspection_id = Column(Integer, ForeignKey("inspections.id"))
    coordination_id = Column(Integer, ForeignKey("coordinations.id"))
    role = Column(Unicode(32), nullable=False)   # 工程專案主管/職安人員/主辦工程師/檢查人員
    signer_id = Column(Integer, ForeignKey("users.id"))
    signer_name = Column(Unicode(64), nullable=False)
    image_path = Column(Unicode(255), nullable=False)   # 手寫簽名 PNG
    signed_at = Column(DateTime, default=datetime.now)
    signed_ip = Column(Unicode(64))
    # 多人簽核（雲端 migration 013）：哪張單（'inspection:12'）的哪一格。
    # 一格只能有一個簽名；舊資料沒有這兩欄，所以唯一索引只管有值的列
    doc_key = Column(Unicode(48))
    slot_key = Column(Unicode(48))
    image_hash = Column(Unicode(64))          # 簽名圖 SHA-256，防同一張圖貼到別格
    inspection = relationship("Inspection", back_populates="signatures")
    coordination = relationship("Coordination", back_populates="signatures")

    __table_args__ = (
        Index("ux_signatures_doc_slot", "doc_key", "slot_key", unique=True,
              mssql_where=text("doc_key IS NOT NULL"),
              sqlite_where=text("doc_key IS NOT NULL")),
    )


# --------------------------------------------------------------------------
# 每日協議、巡視及處理紀錄表
# --------------------------------------------------------------------------
class Coordination(Base):
    __tablename__ = "coordinations"
    id = Column(Integer, primary_key=True)
    # 雲端那一筆的 id。表單留在雲端讓工地用手機填報，戰情室在地端，
    # 由 collectors/sync_forms.py 定時抓回來。比對用這個欄位而不是 id——
    # 兩邊各自產生流水號，直接沿用會撞號，把不同的資料蓋掉。
    cloud_id = Column(Integer, index=True)
    site_id = Column(Integer, ForeignKey("sites.id"), nullable=False)
    # 棟別（見 Inspection.building 的說明）
    building = Column(Unicode(32))
    meeting_date = Column(Date, nullable=False, default=date.today)
    work_date = Column(Date, nullable=False, default=date.today)
    weather = Column(Unicode(16))
    # 同 Inspection.inspector_name，協議表記錄實際填表人
    recorder_name = Column(Unicode(64))
    agreement_text = Column(UnicodeText)      # 一、協議事項
    patrol_text = Column(UnicodeText)         # 二、巡視結果（缺失另立 Finding）
    handling_text = Column(UnicodeText)       # 三、處理情形
    status = Column(Unicode(16), default="draft")
    submitted_at = Column(DateTime)
    pdf_path = Column(Unicode(255))
    created_by = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.now)
    # 同上：由雲端同步過來的出席廠商家數
    attendee_count = Column(Integer)
    # 同 Inspection：多人簽核、修改版次、異動時間
    sign_slots = Column(UnicodeText)
    revision = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    site = relationship("Site")
    attendees = relationship("CoordinationAttendee", back_populates="coordination",
                             cascade="all, delete-orphan")
    signatures = relationship("Signature", back_populates="coordination",
                              cascade="all, delete-orphan")
    findings = relationship("Finding", back_populates="coordination")


class CoordinationAttendee(Base):
    """參加協議人員。未來可由門禁 API 當日進場名單自動帶入。"""
    __tablename__ = "coordination_attendees"
    id = Column(Integer, primary_key=True)
    coordination_id = Column(Integer, ForeignKey("coordinations.id"), nullable=False)
    work_item = Column(Unicode(128))     # 作業項目
    vendor_id = Column(Integer, ForeignKey("vendors.id"))
    vendor_name = Column(Unicode(128))   # 若廠商不在主檔，允許自由填寫
    trade = Column(Unicode(64))          # 職種
    person_name = Column(Unicode(64))
    employee_no = Column(Unicode(32))
    work_content = Column(UnicodeText)
    coordination = relationship("Coordination", back_populates="attendees")


# --------------------------------------------------------------------------
# 設備資料落地表 —— 未來各設備廠商 API 推送進來的資料一律先進這裡
# --------------------------------------------------------------------------
class DeviceReading(Base):
    __tablename__ = "device_readings"
    id = Column(Integer, primary_key=True)
    site_id = Column(Integer, ForeignKey("sites.id"))
    site_code = Column(Unicode(32))
    vendor_code = Column(Unicode(32))     # 設備商甲/設備商乙/設備商丙…
    device_type = Column(Unicode(32))     # access=門禁 / env=環境監測 / cctv_ai=影像辨識
    device_id = Column(Unicode(64))
    metric = Column(Unicode(64))          # headcount_in / pm25 / noise / alarm …
    value_num = Column(Numeric(18, 4))
    value_text = Column(Unicode(255))
    reading_at = Column(DateTime, nullable=False)
    raw_payload = Column(UnicodeText)
    received_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        # 設備資料是高頻寫入、依「工地＋設備類型＋時間」查詢，資料量會遠大於其他表
        Index("ix_device_site_type_time", "site_code", "device_type", "reading_at"),
    )


class WorkLog(Base):
    """本日出工回報——工地看板「本日出工一覽表」的資料來源。

    來源是工務所 LINE 群組的出工回報訊息（經 webhook 落到 Google 試算表，
    collectors/worklog.py 定時抓 CSV 解析）。訊息是自由文字、每家廠商
    寫法不同，解析採啟發式，因此保留 raw 原文供對照與除錯。

    同一天同一棟同一廠商常會重發更正版，以 (report_date, building, vendor)
    為鍵、取最新一則覆蓋——收集程式據此 upsert，不設資料庫唯一鍵：
    解析歧義造成的重複寧可看得到，也不要讓整批寫入炸掉。
    """
    __tablename__ = "work_logs"
    id = Column(Integer, primary_key=True)
    report_date = Column(Date, nullable=False)
    building = Column(Unicode(32))         # 棟別（與填報的棟別同一詞彙）
    vendor = Column(Unicode(64), nullable=False)
    trade = Column(Unicode(128))           # 工種與人數摘要，如「電班9、工務2」
    headcount = Column(Integer)            # 出工人數（出工數優先，否則加總）
    supervisor = Column(Unicode(64))       # 作業主管——訊息有寫才有值
    tasks = Column(UnicodeText)            # 施作項目
    reporter = Column(Unicode(64))         # LINE 回報人
    reported_at = Column(DateTime)         # LINE 訊息時間
    message_id = Column(Unicode(64))       # LINE 訊息 ID，除錯對照用
    raw = Column(UnicodeText)
    fetched_at = Column(DateTime, default=datetime.now)
    # 整理欄位（app/trade_class.py 依原文算出，寫入時自動填；原文欄不動）：
    # 看板顯示的廠商名、判斷出的工種（「水電・消防」）、判斷依據（role／work／tasks／labor；
    # manual＝人工校正，自動重算不動它）
    vendor_name = Column(Unicode(64))
    trade_class = Column(Unicode(64))
    trade_class_by = Column(Unicode(8))
    # 哪個工地的 LINE 群組（2026-12-16 起多個工務所各有一份出工回報）。舊資料啟動時補成主場站
    # （_backfill_worklog_site）；沒設工務所的單一工地部署可為空、看板不依工地過濾
    site_code = Column(Unicode(32))

    __table_args__ = (
        # 看板每分鐘查「今日出工」，月工時統計依日期範圍掃
        Index("ix_worklog_date", "report_date"),
        Index("ix_worklog_site_date", "site_code", "report_date"),
    )


# ---------------------------------------------------------------------------
# 出工資料庫副本（雲端 worklog_* 表的鏡像，供公司內 SQL Server／Power BI 分析）
#
# 正本在雲端（GitHub 每晚寫入，見 docs/出工資料庫.md），這裡由
# collectors/sync_forms.py 在 SYNC_WORKLOG=true 時增量同步下來。與上面看板用
# 的 work_logs 是兩回事：work_logs 是本機收集程式直接寫的「今日工作表」，
# 這四張只由同步寫入、以雲端為準。欄位與雲端同名，分析 SQL 兩邊通用。
# 同步不帶 LINE 原文與回報人：匯出權杖也打包在工地檢視器裡，只給分析需要的欄位。
#
# 搬回內網後改由 /api/v1/ingest/worklog（app/worklog_api.py）直接寫入，這裡成為
# 正本；reporter、raw 只有推送寫入的列才有。推送與同步（SYNC_WORKLOG）二擇一：
# 同步以 cloud_id 對帳，會刪掉地端推送的列（見 WorklogReport.cloud_id）。
# ---------------------------------------------------------------------------
def _exact_key(length: int):
    """主鍵用的文字欄位：SQL Server 上改用二進位定序。

    預設定序（CI_AS）不分大小寫、全半形，還把 emoji、U+FE0F 等字元當成不存在
    ——「電班」與「👷電班」在 SQL Server 眼中相等，雲端 PostgreSQL 卻是兩筆。
    沿用預設定序會在同步時撞主鍵、整批回滾、之後每天卡在同一批。
    """
    return Unicode(length).with_variant(
        mssql.NVARCHAR(length, collation="Latin1_General_100_BIN2"), "mssql")


class WorklogReport(Base):
    __tablename__ = "worklog_reports"
    id = Column(Integer, primary_key=True)
    # 雲端 worklog_reports.id。地端推送新建的列給負數（目前最小值再減一）：
    # 永遠不會撞到雲端的正整數 id，也不必改既有資料庫的 NOT NULL／UNIQUE 約束
    cloud_id = Column(Integer, nullable=False, unique=True)
    site_code = Column(Unicode(32))          # 工地代碼（多工地；舊資料同步後補上）
    report_date = Column(Date, nullable=False)
    building = Column(Unicode(32), nullable=False, default="")
    vendor = Column(Unicode(64), nullable=False)
    headcount = Column(Integer)              # 總人數
    trade_summary = Column(Unicode(128))
    supervisor = Column(Unicode(64))
    tasks = Column(UnicodeText)
    reported_at = Column(DateTime)
    message_id = Column(Unicode(64))
    reporter = Column(Unicode(128))          # 回報人（LINE 顯示名稱；僅推送寫入）
    raw = Column(UnicodeText)                # LINE 原文：解析規則改進時可整批重算（僅推送寫入）
    updated_at = Column(DateTime)            # 最後更新（UTC；同步＝雲端時間，推送＝寫入時間）
    synced_at = Column(DateTime, default=datetime.now)
    # 整理欄位（app/trade_class.py 依原文算出，寫入時自動填；原文欄不動）：
    # 看板顯示的廠商名、判斷出的工種（「水電・消防」）、判斷依據（role／work／tasks／labor）
    vendor_name = Column(Unicode(64))
    trade_class = Column(Unicode(64))
    trade_class_by = Column(Unicode(8))

    __table_args__ = (
        Index("ix_worklog_reports_date", "report_date"),
        Index("ix_worklog_reports_site_date", "site_code", "report_date"),
        Index("ix_worklog_reports_message", "message_id"),
    )


from sqlalchemy import event as _event  # noqa: E402


def _fill_trade_class(_mapper, _conn, obj):
    """出工回報寫入前算好整理欄位（廠商、工種），所有寫入路徑（同步、推送、看板收集）一致。
    規則壞掉也不能擋下寫入：算不出來就留空，之後 reclassify_worklog.py 可補。"""
    if obj.trade_class_by == "manual":          # 人工校正過的工種不重算（要恢復自動：把這欄清成 NULL）
        return
    try:
        from .trade_class import classify_fields
        trade = obj.trade_summary if isinstance(obj, WorklogReport) else obj.trade
        for k, v in classify_fields(obj.vendor, trade, obj.tasks).items():
            setattr(obj, k, v)
    except Exception as e:                      # noqa: BLE001
        print(f"[db] 工種判斷失敗（{obj.__tablename__} {getattr(obj, 'vendor', '')!r}）：{e}")


for _cls in (WorklogReport, WorkLog):
    _event.listen(_cls, "before_insert", _fill_trade_class)
    _event.listen(_cls, "before_update", _fill_trade_class)


class WorklogTrade(Base):
    """工種明細。只有訊息逐項寫了人數的回報才有，加總不一定等於總人數。"""
    __tablename__ = "worklog_trades"
    report_id = Column(Integer, ForeignKey("worklog_reports.id"), primary_key=True)
    trade = Column(_exact_key(32), primary_key=True)  # 原寫法
    headcount = Column(Integer, nullable=False)


class WorklogTradeAlias(Base):
    __tablename__ = "worklog_trade_aliases"
    trade = Column(_exact_key(32), primary_key=True)
    trade_group = Column(Unicode(32), nullable=False)


class WorklogReject(Base):
    __tablename__ = "worklog_rejects"
    message_id = Column(_exact_key(64), primary_key=True)
    site_code = Column(Unicode(32))
    reported_at = Column(DateTime)
    reporter = Column(Unicode(128))          # 以下兩欄僅推送寫入（同步不帶）
    raw = Column(UnicodeText)


# ---------------------------------------------------------------------------
# 填報表單的預設清單與修改紀錄（雲端 migration 012、014）。
# 目前只有雲端在寫；先在地端建好同樣的表，填報搬回地端時直接接手。
# ---------------------------------------------------------------------------
class FormOption(Base):
    """表單下拉選項：廠商、工種、人員、作業項目、作業內容，依工地累積。"""
    __tablename__ = "form_options"
    id = Column(Integer, primary_key=True)
    # 唯一鍵的文字欄用二進位定序（見 _exact_key）：「電班」與「👷電班」要是兩筆
    site_code = Column(_exact_key(32), nullable=False)
    field = Column(_exact_key(16), nullable=False)     # vendor／trade／person／work_item／content
    value = Column(_exact_key(400), nullable=False)
    vendor = Column(_exact_key(64), nullable=False, default="")
    source = Column(_exact_key(16), nullable=False, default="form")
    n = Column(Integer, nullable=False, default=0)     # 使用次數
    last_used = Column(Date)
    active = Column(Boolean, nullable=False, default=True)
    canonical = Column(Unicode(400))                  # 被改正成哪個值
    updated_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint("site_code", "field", "value", "vendor", "source",
                         name="uq_form_options"),
        Index("ix_form_options_site_field", "site_code", "field"),
    )


class FormRevision(Base):
    """表單修改紀錄：每次修改前的完整內容與簽名名單（修改開新版，舊版留存）。"""
    __tablename__ = "form_revisions"
    id = Column(Integer, primary_key=True)
    doc_key = Column(Unicode(48), nullable=False)     # 'inspection:12'／'coordination:12'
    rev = Column(Integer, nullable=False)             # 這次修改後是第幾次修改
    reason = Column(UnicodeText, nullable=False)
    edited_by = Column(Integer, ForeignKey("users.id"))
    edited_name = Column(Unicode(64))
    snapshot = Column(UnicodeText, nullable=False)    # 修改前的完整內容與簽名名單（JSON 文字）
    pdf_path = Column(Unicode(255))                   # 修改前的 PDF（雲端叫 pdf_key）
    created_at = Column(DateTime, nullable=False, default=datetime.now)

    __table_args__ = (
        UniqueConstraint("doc_key", "rev", name="uq_form_revisions_doc"),
    )


# ---------------------------------------------------------------------------
# 氣象歷史（分析用）：微型氣象站每 5 分鐘一列，供「天氣 × 出工／工種」分析累積。
#
# 與上面的 device_readings 分工：device_readings 是戰情室牆面用的即時值
# （每 15 分鐘抓最新一筆，關機期間的資料不會補）；這張由
# collectors/weather_archive.py 每天一次抓「前一天以前的完整日」，
# 漏掉的日子自動補，一列一個時間點、各指標並排，Excel／Power BI 直接可用。
# 每日彙總與出工對照見檢視表 v_weather_daily、v_worklog_weather_daily。
# ---------------------------------------------------------------------------
class WeatherReading(Base):
    __tablename__ = "weather_readings"
    id = Column(Integer, primary_key=True)
    site_code = Column(Unicode(32))                  # WEATHER_SITE_MAP 對應的工地代碼
    device_id = Column(Unicode(64), nullable=False)  # 測站 mac
    reading_at = Column(DateTime, nullable=False)    # 台北時間，5 分鐘一格
    pm25 = Column(Numeric(9, 2))
    pm10 = Column(Numeric(9, 2))
    noise = Column(Numeric(9, 2))                    # dB，即時音壓級
    temperature = Column(Numeric(9, 2))
    humidity = Column(Numeric(9, 2))
    heat_index = Column(Numeric(9, 2))               # 廠商未提供時由溫濕度推算
    hazard_level = Column(Integer)                   # app/hazard.py 自行判定，0~4
    fetched_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint("device_id", "reading_at", name="uq_weather_device_time"),
        Index("ix_weather_site_time", "site_code", "reading_at"),
    )


class WeatherArchiveProgress(Base):
    """每台測站已歸檔到哪一天。測站斷線沒資料的日子也算歸檔過，
    否則每天都會從斷線那天重查一次、越查越多。"""
    __tablename__ = "weather_archive_progress"
    device_id = Column(Unicode(64), primary_key=True)
    site_code = Column(Unicode(32))
    archived_through = Column(Date, nullable=False)
    updated_at = Column(DateTime, default=datetime.now)


class NewsItem(Base):
    """職安新知——看板「安全佈告／宣導」輪播的外部來源。

    collectors/osha_news.py 定時抓職安署網站的新聞稿清單。
    news_id 是對方網站的文章編號，upsert 的比對鍵。
    """
    __tablename__ = "news_items"
    id = Column(Integer, primary_key=True)
    source = Column(Unicode(16), nullable=False, default="osha")
    news_id = Column(Unicode(32), nullable=False)
    title = Column(Unicode(255), nullable=False)
    url = Column(Unicode(300))
    published = Column(Date)
    fetched_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint("source", "news_id", name="uq_news_source_id"),
    )


class PlannedTask(Base):
    """排程工項（列控表）——工地看板「今日作業危害」推危害用的今日工項。

    目前由 backend/tools/import_schedule.py 從各工地的列控表（MS Project 匯出的
    project 工作表）整份匯入，source='schedule'。未來現場改為每日回報
    實際進度時，以 source='daily_report' 寫入即可並存：儀表板可優先取
    日報、沒有日報的日子退回排程，不必改資料結構。

    匯入是整份替換（先刪同 site+source 再寫入）：列控表每月改版，
    逐筆比對新舊版本的工項沒有可靠的鍵——名稱會改、識別碼會重排。
    """
    __tablename__ = "planned_tasks"
    id = Column(Integer, primary_key=True)
    site_id = Column(Integer, ForeignKey("sites.id"))
    site_code = Column(Unicode(32), nullable=False)
    source = Column(Unicode(16), nullable=False, default="schedule")
    task_no = Column(Unicode(16))          # 列控表內的識別碼，僅供對照
    name = Column(Unicode(255), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    outline_level = Column(Integer)
    # 只有葉節點是實際的作業；上層是「基礎工程」這類彙總，掛上牆沒有意義
    is_leaf = Column(Boolean, nullable=False, default=True)
    imported_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        # 儀表板每次載入都查「今日進行中」，依日期範圍掃
        Index("ix_ptask_site_dates", "site_code", "start_date", "end_date"),
    )


# ---------------------------------------------------------------------------
# 監視器隨機截圖與 AI 危害辨識（見 docs/監視器危害辨識.md）
#
# 三張表分開：截圖（事實）／辨識（某一版判讀規則對某張圖的判讀）／危害（逐項）。
# 判讀規則改版時可以對同一批舊圖重跑，不必重新截圖；舊判讀保留對照。
# 判讀是「初判紀錄」，刻意不直接寫進 findings（缺失）——缺失要有人到場確認、
# 有責任廠商與改善追蹤（2026-10-30 檢討會）。到場確認屬實後，在缺失清單按
# 「確認屬實」才開立缺失（cctv_hazard_checks 記錄這個對應）。
# ---------------------------------------------------------------------------
class CctvSnapshot(Base):
    __tablename__ = "cctv_snapshots"
    id = Column(Integer, primary_key=True)
    site_code = Column(Unicode(32), nullable=False)
    camera = Column(Unicode(32), nullable=False)      # 「主機名-頻道」，如 A-9；不存 IP
    camera_label = Column(Unicode(64))                # 畫面位置說明（設定檔有填才有）
    slot = Column(Integer, nullable=False)            # 當天第幾個隨機時段（0 起算）
    taken_at = Column(DateTime, nullable=False)       # 台北時間
    file_path = Column(Unicode(260), nullable=False)  # 相對 uploads/ 的路徑
    bytes = Column(Integer)
    sha256 = Column(Unicode(64))
    created_at = Column(DateTime, default=datetime.now)

    __table_args__ = (
        UniqueConstraint("site_code", "camera", "taken_at", name="uq_cctv_snap"),
        Index("ix_cctv_snap_site_time", "site_code", "taken_at"),
    )


class CctvHazardReview(Base):
    __tablename__ = "cctv_hazard_reviews"
    id = Column(Integer, primary_key=True)
    snapshot_id = Column(Integer, ForeignKey("cctv_snapshots.id"), nullable=False)
    prompt_version = Column(Unicode(16), nullable=False)  # 判讀規則版本（cctv_review.PROMPT_VERSION）
    reviewer = Column(Unicode(64))                  # 判讀來源（固定「排程判讀」，不存模型名稱）
    reviewed_at = Column(DateTime, default=datetime.now)
    usable = Column(Boolean, nullable=False, default=True)  # 畫面看不清／被遮／夜間＝False
    scene = Column(UnicodeText)                     # 畫面描述
    work_items = Column(UnicodeText)                # 推定正在進行的工項
    people_count = Column(Integer)                  # 畫面中可辨識的人數
    risk_level = Column(Integer)                    # 0 無明顯危害、1 低、2 中、3 高
    work_context = Column(UnicodeText)              # 當時餵給判讀的出工回報摘要（可重現）
    result_json = Column(UnicodeText)               # 判讀原始輸出

    __table_args__ = (
        UniqueConstraint("snapshot_id", "prompt_version", name="uq_cctv_review"),
    )


class CctvHazardFinding(Base):
    __tablename__ = "cctv_hazard_findings"
    id = Column(Integer, primary_key=True)
    review_id = Column(Integer, ForeignKey("cctv_hazard_reviews.id"), nullable=False)
    category = Column(Unicode(16), nullable=False)  # work_hazards.GUIDE 的危害類別
    severity = Column(Integer, nullable=False)      # 1 低、2 中、3 高
    description = Column(UnicodeText, nullable=False)  # 看到什麼（具體）
    location = Column(Unicode(128))                 # 畫面中的位置，如「左下鋼梁堆置處」
    suggestion = Column(UnicodeText)                # 建議作為
    basis = Column(Unicode(255))                    # 法規依據，由類別對照 GUIDE 帶出，不由模型自填
    # 危害在畫面中的框（占圖寬高的比例 0～1，左上為原點）。判讀規則 v2 起才有；
    # 看不出明確位置（例如整區雜亂）可以留空，主畫面就只列文字不畫框
    box_x = Column(Numeric(5, 4))
    box_y = Column(Numeric(5, 4))
    box_w = Column(Numeric(5, 4))
    box_h = Column(Numeric(5, 4))

    __table_args__ = (
        Index("ix_cctv_finding_review", "review_id"),
    )


class CctvHazardCheck(Base):
    """監視器初判項目的現場查核結果。

    初判不等於缺失：要有人確認屬實才開立正式缺失（findings，source='cctv'），
    誤判或現場已排除就標記排除。一個初判項目只能處理一次。
    這裡開立的缺失只在地端（沒有 cloud_id），雲端同步不會動到它。
    """
    __tablename__ = "cctv_hazard_checks"
    id = Column(Integer, primary_key=True)
    cctv_finding_id = Column(Integer, ForeignKey("cctv_hazard_findings.id"), nullable=False,
                             unique=True)
    status = Column(Unicode(16), nullable=False)    # confirmed＝屬實已開缺失 / dismissed＝排除
    finding_id = Column(Integer, ForeignKey("findings.id"))  # 開立的缺失
    note = Column(UnicodeText)                      # 排除原因或查核說明
    checker_name = Column(Unicode(64))              # 共用帳號，以填寫的姓名為準
    checked_by = Column(Integer, ForeignKey("users.id"))
    checked_at = Column(DateTime, default=datetime.now)


def _add_missing_columns():
    """替既有資料表補上模型有、資料庫還沒有的欄位。

    create_all() 只建立缺少的「表」，不會替既有的表加欄位，因此舊的資料庫
    升級後會在寫入時直接炸掉。雲端那側有 netlify/database/migrations/，
    地端沒有遷移工具。

    欄位清單直接從模型推導，不另外手工維護一份——手工清單漏掉的欄位不會有
    任何人發現：migration 004 的 sites.department 就是這樣在地端缺了很久，
    而共用前端的工地下拉正是依它分組的。
    """
    from sqlalchemy import inspect as sa_inspect, text
    from sqlalchemy.schema import CreateColumn

    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names())

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue              # create_all 已建好，屆時就含全部欄位
        have = {c["name"] for c in inspector.get_columns(table.name)}
        missing = [c for c in table.columns if c.name not in have]
        if not missing:
            continue

        # 逐欄各自提交：某一欄失敗（例如既有資料違反 NOT NULL）不該讓其他
        # 欄位跟著回滾，也不該讓整個服務起不來。
        for col in missing:
            ddl = CreateColumn(col).compile(engine).string
            # NOT NULL 欄位加到「已有資料」的表時，SQL Server 一定要有 DEFAULT，
            # 否則整句被拒（既有列沒值可填）。模型裡的 default= 是 Python 端預設，
            # 不會出現在 CreateColumn 產生的 DDL 裡，因此這裡自行補上伺服器端
            # 預設值。取不到純量預設值時，退而以可為空的方式加入——欄位存在
            # 但少了 NOT NULL 約束，總比整個欄位加不進去、之後寫入全炸好。
            if not col.nullable:
                lit = _scalar_default_sql(col)
                if lit is not None:
                    ddl += f" DEFAULT {lit}"
                else:
                    ddl = ddl.replace(" NOT NULL", "")
                    print(f"[db] {table.name}.{col.name} 無可用預設值，"
                          "改以可為空方式補上")
            try:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table.name} ADD {ddl}"))
            except Exception as e:                    # noqa: BLE001
                _schema_problem(f"補上欄位 {table.name}.{col.name}", e)


def _scalar_default_sql(col):
    """把欄位的純量預設值轉成可直接放進 DDL 的字面量；取不到時回 None。

    只處理純量常數（default=0、default="draft" 這類）。像 datetime.now 這種
    可呼叫的預設是每列各自求值，沒有單一字面量可放進 ALTER，回 None 由呼叫端
    改以可為空方式處理。
    """
    d = col.default
    if d is None or not getattr(d, "is_scalar", False):
        return None
    val = d.arg
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return "'" + val.replace("'", "''") + "'"
    return None


# 建表與補欄位時的鎖等待上限（毫秒）。
#
# 服務被強制結束時，SQL Server 那端的 session 不會立刻消失，未結束的交易
# 會繼續握著 schema 鎖。下次啟動查系統目錄就被擋住，而預設是**無限等待**——
# 症狀是服務停在「Waiting for application startup」永遠不動，沒有任何錯誤訊息。
# 工作排程器開機自動啟動時遇到這個，牆上就是一片空白而沒有人知道為什麼。
#
# 設上限讓它失敗得快、而且講得出原因。
DDL_LOCK_TIMEOUT_MS = 15000


_INIT_DONE = False
# 啟動時補不上的資料庫結構（欄位、索引、檢視表）。平時服務帳號只給讀寫，新版有資料庫異動時就會補不上：
# 服務照常啟動，但用到缺的欄位的功能會 500。/health 回報筆數，init_db 結束印一段大聲的說明
SCHEMA_PROBLEMS: list[str] = []
INIT_DB_CMD = r'..\..\.venv\Scripts\python -c "from app.db import init_db; init_db()"'


def _schema_problem(what: str, e: Exception) -> None:
    msg = f"{what}：{e}"
    SCHEMA_PROBLEMS.append(what)
    print(f"[db] 無法{msg}")


def _is_permission_error(e: Exception) -> bool:
    t = str(e).lower()
    return "permission" in t or "權限" in t or "(262)" in t or "(1088)" in t or "(3704)" in t


def init_db():
    # 同一進程只做一次。工地檢視器（site_runner）會先自己呼叫一次、
    # FastAPI 的 startup 事件又呼叫一次——建表與補欄位是啟動成本，
    # 不必付兩遍。
    global _INIT_DONE
    if _INIT_DONE:
        return
    _INIT_DONE = True
    if IS_MSSQL:
        from sqlalchemy import event, text as _text

        # 只掛在這一段，不影響服務啟動後的一般查詢——那些查詢慢是慢，
        # 但不該因為短暫的鎖競爭就整個失敗。
        def _set_lock_timeout(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute(f"SET LOCK_TIMEOUT {DDL_LOCK_TIMEOUT_MS}")
            cur.close()

        event.listen(engine, "connect", _set_lock_timeout)
        try:
            _create_schema()
        except Exception as e:                        # noqa: BLE001
            if _is_permission_error(e):
                raise RuntimeError(
                    "資料庫初始化失敗：連線帳號沒有建表權限（這一版要新增資料表）。"
                    f"請 DBA 以管理帳號在 backend\\onprem 執行一次 {INIT_DB_CMD}，"
                    f"或部署期間暫時給服務帳號 db_ddladmin，再重啟服務。原始錯誤：{e}") from e
            raise RuntimeError(
                f"資料庫初始化失敗或在等待鎖時逾時"
                f"（上限 {DDL_LOCK_TIMEOUT_MS} 毫秒）。"
                "常見原因是上一次服務被強制結束，留下未結束的交易握著結構鎖。"
                "處理方式：確認沒有其他行程正在使用這個資料庫，必要時在 "
                "SQL Server 以 KILL 結束殘留的 session 後再啟動。"
                f"原始錯誤：{e}") from e
        finally:
            event.remove(engine, "connect", _set_lock_timeout)
            engine.dispose()      # 收掉帶有 LOCK_TIMEOUT 的連線，不留給後續查詢
    else:
        _create_schema()
    if SCHEMA_PROBLEMS:
        more = " 等" if len(SCHEMA_PROBLEMS) > 8 else ""
        print(f"[db] ===== 資料庫結構有 {len(SCHEMA_PROBLEMS)} 項沒補上：{'、'.join(SCHEMA_PROBLEMS[:8])}{more} =====", flush=True)
        print("[db] 最常見的原因是連線帳號只有讀寫權限，而這一版有資料庫異動（MIS02「五、資料庫異動」）。"
              "服務照常啟動，但用到缺少欄位的功能會出錯（500）。"
              f"處理：請 DBA 以管理帳號在 backend\\onprem 執行一次 {INIT_DB_CMD}，"
              "或暫時給服務帳號 db_ddladmin 後重啟；之後 /health 的 schema_problems 應為 0", flush=True)


def _create_schema():
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _widen_text_columns()
    _add_missing_indexes()
    _backfill_updated_at()
    _backfill_worklog_site()
    _create_views()


def _backfill_worklog_site():
    """work_logs.site_code 是 2026-12-16 補的欄位：之前只收主場站一份 LINE 出工，舊列補成主場站。
    主場站＝projects.first_primary()（PRIMARY_SITE_CODE，沒設就取 BUILDING_LABELS 第一個）；
    兩個都沒設（單一工地部署、工地檢視器）就不補，看板也不依工地過濾。"""
    from sqlalchemy import text as _t
    from . import projects
    primary = projects.first_primary()
    if not primary:
        return
    try:
        with engine.begin() as conn:
            if conn.execute(_t("SELECT 1 FROM work_logs WHERE site_code IS NULL")).first():
                conn.execute(_t("UPDATE work_logs SET site_code = :c WHERE site_code IS NULL"), {"c": primary})
    except Exception as e:                            # noqa: BLE001
        _schema_problem("補 work_logs.site_code", e)


def _backfill_updated_at():
    """updated_at 是後來補的欄位，舊列是空的：以複驗／送出／建立時間補上，排序與增量查詢才可靠。"""
    from sqlalchemy import text as _t
    # init_db 每支收集程式每次都會跑（截圖每 10 分鐘一次）：先看有沒有空的，沒有就不下 UPDATE
    stmts = {
        "findings": "COALESCE(verified_at, fixed_at, created_at)",
        "inspections": "COALESCE(submitted_at, created_at)",
        "coordinations": "COALESCE(submitted_at, created_at)",
    }
    for table, value in stmts.items():
        try:
            with engine.begin() as conn:
                if conn.execute(_t(f"SELECT 1 FROM {table} WHERE updated_at IS NULL")).first():
                    conn.execute(_t(f"UPDATE {table} SET updated_at = {value} WHERE updated_at IS NULL"))
        except Exception as e:                        # noqa: BLE001
            _schema_problem(f"補 {table}.updated_at", e)


# 分析用檢視表（Power BI、Excel 直接連）。只在 SQL Server 建；每次啟動 CREATE OR ALTER，
# 改這裡重啟就生效。依序建立：v_findings_monthly 依賴 v_findings。
# 逾期條件須與 Finding.is_overdue、main.finding_stats 一致——改一邊要一起改。
VIEWS = {
    # 缺失明細：工地、廠商、表單名稱攤平，附狀態中文、是否未結案／逾期、開了幾天
    "v_findings": """
SELECT f.id, 'F' + RIGHT('000000' + CAST(f.id AS varchar(10)), 6) AS finding_no,
       s.code AS site_code, s.name AS site_name, s.department, f.building,
       f.source, CAST(f.found_at AS date) AS found_date, f.found_at,
       f.location, f.hazard_code, f.hazard_label, f.description,
       v.name AS vendor_name, f.responsible_person, f.severity,
       f.action_type, f.dispositions, f.due_date, f.status,
       CASE f.status WHEN 'open' THEN N'改善中' WHEN 'fixed' THEN N'待複驗'
                     WHEN 'verified' THEN N'已複驗' WHEN 'closed' THEN N'已結案'
                     ELSE f.status END AS status_label,
       CASE WHEN f.status IN ('open', 'fixed') THEN 1 ELSE 0 END AS is_unclosed,
       CASE WHEN f.action_type = 'scheduled' AND f.due_date IS NOT NULL
                 AND f.status NOT IN ('verified', 'closed')
                 AND f.due_date < CAST(GETDATE() AS date) THEN 1 ELSE 0 END AS is_overdue,
       DATEDIFF(day, f.found_at, COALESCE(f.verified_at, GETDATE())) AS days_open,
       f.fixed_at, f.fix_note, f.verified_at, f.penalty,
       f.inspection_id, i.form_code, ft.title AS form_title, f.coordination_id,
       f.created_at, f.updated_at
FROM findings f
JOIN sites s ON s.id = f.site_id
LEFT JOIN vendors v ON v.id = f.vendor_id
LEFT JOIN inspections i ON i.id = f.inspection_id
LEFT JOIN form_templates ft ON ft.form_code = i.form_code
""",
    # 缺失月統計：工地 × 月份 × 災害類型，開立數、未結案、逾期、平均結案天數
    "v_findings_monthly": """
SELECT site_code, site_name, DATEFROMPARTS(YEAR(found_date), MONTH(found_date), 1) AS month,
       hazard_code, hazard_label,
       COUNT(*) AS findings, SUM(is_unclosed) AS unclosed, SUM(is_overdue) AS overdue,
       AVG(CASE WHEN status IN ('verified', 'closed') THEN CAST(days_open AS float) END)
           AS avg_days_to_close
FROM v_findings
GROUP BY site_code, site_name, DATEFROMPARTS(YEAR(found_date), MONTH(found_date), 1),
         hazard_code, hazard_label
""",
    # 已填單據：自主檢查表與協議組織紀錄合成一張清單（對應雲端 /api/records）
    "v_records": """
SELECT 'inspection' AS kind, i.id, s.code AS site_code, s.name AS site_name, i.building,
       i.inspect_date AS doc_date, i.form_code, ft.title AS form_title,
       COALESCE(i.inspector_name, u.display_name) AS person,
       i.location, i.vendor_name, i.status, i.revision, i.submitted_at,
       COALESCE(i.fail_count, (SELECT COUNT(*) FROM inspection_results r
                               WHERE r.inspection_id = i.id AND r.result = 'fail')) AS fail_count,
       CAST(NULL AS int) AS attendee_count, i.created_at, i.updated_at
FROM inspections i
JOIN sites s ON s.id = i.site_id
LEFT JOIN form_templates ft ON ft.form_code = i.form_code
LEFT JOIN users u ON u.id = i.inspector_id
UNION ALL
SELECT 'coordination', c.id, s.code, s.name, c.building,
       c.work_date, NULL, N'每日協議、巡視及處理紀錄', c.recorder_name,
       NULL, NULL, c.status, c.revision, c.submitted_at,
       NULL,
       COALESCE(c.attendee_count, (SELECT COUNT(*) FROM coordination_attendees a
                                   WHERE a.coordination_id = c.id)),
       c.created_at, c.updated_at
FROM coordinations c
JOIN sites s ON s.id = c.site_id
""",
    # 出工日彙總：工地 × 日期 × 棟別 × 廠商（工種明細另見 worklog_trades；
    # 只有約四成回報有工種人數，且加總常不等於總人數，兩者分開看）
    "v_worklog_daily": """
SELECT r.site_code, r.report_date, r.building, r.vendor, r.headcount, r.trade_summary,
       r.supervisor, r.tasks, r.vendor_name, r.trade_class,
       (SELECT COUNT(*) FROM worklog_trades t WHERE t.report_id = r.id) AS trade_rows,
       (SELECT SUM(t.headcount) FROM worklog_trades t WHERE t.report_id = r.id) AS trade_headcount
FROM worklog_reports r
""",
}


def _create_views():
    if not IS_MSSQL:
        return
    from sqlalchemy import text as _t
    # init_db 每支收集程式每次都會跑：內容沒變就不重建，免得每 10 分鐘對正在被
    # 查詢的檢視表下一次結構鎖。SQL Server 存的定義是送出的原文
    # （「CREATE OR ALTER」會變成「CREATE」），比對結尾的本文即可
    try:
        with engine.connect() as conn:
            have = dict(conn.execute(_t(
                "SELECT v.name, m.definition FROM sys.views v "
                "JOIN sys.sql_modules m ON m.object_id = v.object_id")).all())
    except Exception:                                 # noqa: BLE001
        have = {}
    for name, body in VIEWS.items():
        if (have.get(name) or "").endswith(body):
            continue
        try:
            with engine.begin() as conn:
                conn.execute(_t(f"CREATE OR ALTER VIEW {name} AS{body}"))
        except Exception as e:                        # noqa: BLE001
            _schema_problem(f"建立檢視表 {name}", e)


def _widen_text_columns():
    """模型改成不限長度（UnicodeText）、但既有資料庫還是 NVARCHAR(n) 的欄位，加寬成 NVARCHAR(MAX)。

    create_all 與 _add_missing_columns 都不會改既有欄位的型別。只有 SQL Server 需要：
    SQLite 本來就不檢查長度。只放寬不縮窄，資料不受影響。
    """
    if not IS_MSSQL:
        return
    from sqlalchemy import UnicodeText as _UT, inspect as sa_inspect, text

    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        want = [c for c in table.columns if isinstance(c.type, _UT)]
        if not want:
            continue
        have = {c["name"]: c["type"] for c in inspector.get_columns(table.name)}
        for col in want:
            t = have.get(col.name)
            if t is None or not getattr(t, "length", None):
                continue                      # 不存在，或已經是 MAX／TEXT
            null = "NULL" if col.nullable else "NOT NULL"
            try:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table.name} ALTER COLUMN {col.name} NVARCHAR(MAX) {null}"))
                print(f"[db] {table.name}.{col.name} 加寬為 NVARCHAR(MAX)（原 {t.length} 字）")
            except Exception as e:            # noqa: BLE001
                _schema_problem(f"加寬欄位 {table.name}.{col.name}", e)


def _add_missing_indexes():
    """替既有資料表補上模型有、資料庫還沒有的索引。

    與 _add_missing_columns 同理：create_all 只替「新建的表」建索引，既有的表
    後來在模型加的索引永遠不會出現（例如 worklog_reports 的工地＋日期索引）。
    """
    from sqlalchemy import inspect as sa_inspect

    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        have = {ix["name"] for ix in inspector.get_indexes(table.name)}
        for ix in table.indexes:
            if ix.name in have:
                continue
            try:
                ix.create(engine)
            except Exception as e:                    # noqa: BLE001
                _schema_problem(f"補上索引 {table.name}.{ix.name}", e)


def db_info() -> str:
    """回傳目前連線的資料庫描述，供啟動訊息與健康檢查使用。"""
    if IS_SQLITE:
        return "SQLite（開發用）"
    if IS_MSSQL:
        if os.environ.get("DATABASE_URL"):
            # 只取主機與資料庫名稱（不含帳號密碼），讓監控與驗收看得出連到哪一個庫
            from sqlalchemy.engine import make_url
            u = make_url(DATABASE_URL)
            odbc = dict(kv.split("=", 1) for kv in (u.query.get("odbc_connect") or "").split(";") if "=" in kv)
            odbc = {k.strip().upper(): v.strip() for k, v in odbc.items()}
            server = odbc.get("SERVER") or u.host or "?"
            name = odbc.get("DATABASE") or u.database or "?"
            return f"SQL Server {server} / {name}（DATABASE_URL）"
        return f"SQL Server {MSSQL_SERVER} / {MSSQL_DATABASE}"
    return DATABASE_URL.split("://", 1)[0] + "（由 DATABASE_URL 指定）"
