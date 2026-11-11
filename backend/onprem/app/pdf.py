# -*- coding: utf-8 -*-
"""PDF 產出（存查用）。

表單、改善紀錄嵌入 Noto Sans TC（子集，缺字逐字改用備用字型，見 _esc_chars）；
監視器查核單與找不到字型檔時用 reportlab 內建的 CID 字型 MSung-Light（不嵌入）。
"""
import os
from datetime import date, datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import (
    Flowable, Image, KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
    TableStyle,
)

from .db import UPLOAD_DIR

FONT = "MSung-Light"
pdfmetrics.registerFont(UnicodeCIDFont(FONT))

PDF_DIR = os.path.join(UPLOAD_DIR, "pdf")
os.makedirs(PDF_DIR, exist_ok=True)

RESULT_LABEL = {"pass": "合格", "fail": "不合格", "na": "不適用"}

title_style = ParagraphStyle("t", fontName=FONT, fontSize=15, leading=20,
                             alignment=1, spaceAfter=4)
sub_style = ParagraphStyle("s", fontName=FONT, fontSize=9, leading=13, alignment=1,
                           textColor=colors.HexColor("#555555"))
cell = ParagraphStyle("c", fontName=FONT, fontSize=8, leading=11)
cell_c = ParagraphStyle("cc", fontName=FONT, fontSize=8, leading=11, alignment=1)
head = ParagraphStyle("h", fontName=FONT, fontSize=8.5, leading=11, alignment=1)
body = ParagraphStyle("b", fontName=FONT, fontSize=9, leading=14)
h2 = ParagraphStyle("h2", fontName=FONT, fontSize=10.5, leading=15, spaceBefore=8,
                    spaceAfter=3)


# --------------------------------------------------------------------------
# 自主檢查表、協議巡視表、缺失改善紀錄（對照雲端 backend/cloud/lib/pdf.ts）
#
# 輸入一律是整理好的 dict（由 forms_flow 從資料庫組出），輸出 PDF 位元組；
# 存不存檔、存到哪由呼叫端決定（缺失改善紀錄是按需產生、不存檔）。
# --------------------------------------------------------------------------
def _register_form_font() -> str:
    """表單 PDF 用 Noto Sans TC（嵌入、reportlab 自行子集化）。字型檔在地端自己的
    backend/onprem/assets/fonts/（2026-11-11 起不再讀 backend/cloud/ 底下那一份）。

    MSung-Light 是不嵌入的 CID 字型，靠看的那台電腦有沒有對應字型：實測 PyMuPDF
    整份畫成亂碼，✓ 等符號也不保證有。字型檔不在就退回 MSung-Light，PDF 照樣產得出來。
    """
    from reportlab.pdfbase.ttfonts import TTFont
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "assets", "fonts", "NotoSansTC-Regular.ttf")
    try:
        pdfmetrics.registerFont(TTFont("NotoSansTC", path))
        return "NotoSansTC"
    except Exception as e:                  # noqa: BLE001
        print(f"[pdf] 載入 {path} 失敗，表單 PDF 改用 {FONT}：{e}")
        return FONT


FFONT = _register_form_font()
_FFONT_CHARS = (set(pdfmetrics.getFont(FFONT).face.charToGlyph)
                if FFONT != FONT else None)
_missing_chars: set = set()


# 備用字型：Noto Sans TC 那支是替雲端精簡過的子集（約 5,600 字，只有 Big5 常用字），
# 「瑋、婕、翊、斌、鈺」這類次常用的人名用字都不在裡面。缺的字逐字改用備用字型，
# 不能畫成 □：簽核 PDF 是存查文件，姓名少一個字就是錯的。
# 優先順序：PDF_FALLBACK_FONT 指定的 TTF／TTC → Windows 內建微軟正黑體（可嵌入）→ MSung-Light
# （不嵌入的 CID 字型，涵蓋整個 Big5，但要看的那台電腦有對應字型才畫得出來）。
_WIN_FONTS = os.path.join(os.environ.get("WINDIR") or r"C:\Windows", "Fonts")
_ALT_FONT_CANDIDATES = (
    os.environ.get("PDF_FALLBACK_FONT", "").strip(),
    os.path.join(_WIN_FONTS, "msjh.ttc"),
    os.path.join(_WIN_FONTS, "msjh.ttf"),
)
_alt = None   # (字型名, 收錄的碼位；None＝MSung-Light 不查)，第一次遇到缺字才載入


def _alt_font():
    global _alt
    if _alt is None:
        from reportlab.pdfbase.ttfonts import TTFont
        _alt = (FONT, None)
        for path in _ALT_FONT_CANDIDATES:
            if not path or not os.path.isfile(path):
                continue
            try:
                kw = {"subfontIndex": 0} if path.lower().endswith(".ttc") else {}
                pdfmetrics.registerFont(TTFont("PdfFallback", path, **kw))
                _alt = ("PdfFallback", set(pdfmetrics.getFont("PdfFallback").face.charToGlyph))
                break
            except Exception as e:          # noqa: BLE001
                print(f"[pdf] 備用字型 {path} 載入失敗：{e}")
    return _alt


def _esc_chars(s: str) -> str:
    """逐字跳脫成 Paragraph 標記：主字型有的字照原樣，沒有的包上備用字型，
    兩邊都沒有才畫成 □ 並記下（安全紀錄少一個字卻沒人發現是最糟的情況）。"""
    from html import escape
    out = []
    for ch in s:
        if ch == "\n":
            out.append("<br/>")
        elif ord(ch) in _FFONT_CHARS:
            out.append(escape(ch, quote=False))
        elif ch.isspace():
            out.append(" ")
        else:
            name, chars = _alt_font()
            if chars is None or ord(ch) in chars:
                out.append(f'<font name="{name}">{escape(ch, quote=False)}</font>')
            else:
                out.append("□")
                _missing_chars.add(ch)
    return "".join(out)


INK = colors.HexColor("#171412")
MUTED = colors.HexColor("#6b665c")
LINE_C = colors.HexColor("#b8b3a8")
HEAD_BG = colors.HexColor("#edebe3")
FAIL_BG = colors.HexColor("#faebe8")
ACCENT = colors.HexColor("#24384a")

CONTENT_W = A4[0] - 30 * mm

f_title = ParagraphStyle("ft", fontName=FFONT, fontSize=15, leading=20, textColor=INK)
f_sub = ParagraphStyle("fs", fontName=FFONT, fontSize=8, leading=11, textColor=MUTED, spaceAfter=4)
f_cell = ParagraphStyle("fc", fontName=FFONT, fontSize=8, leading=10.8, textColor=INK)
f_cell_c = ParagraphStyle("fcc", parent=f_cell, alignment=1)
f_head = ParagraphStyle("fh", fontName=FFONT, fontSize=8, leading=10.8, textColor=MUTED)
f_body = ParagraphStyle("fb", fontName=FFONT, fontSize=9, leading=13, textColor=INK)
f_small = ParagraphStyle("fsm", fontName=FFONT, fontSize=7.5, leading=10, textColor=MUTED)
f_h2 = ParagraphStyle("fh2", fontName=FFONT, fontSize=10.5, leading=14, textColor=INK)

STATUS_LABEL = {"open": "改善中", "fixed": "待複驗", "verified": "已複驗", "closed": "已結案"}
MAX_PNG_PIXELS = 4000 * 4000


def _esc(s) -> str:
    """使用者輸入進 Paragraph 前要跳脫：含 < 或 & 的內容會讓整份 PDF 產不出來。"""
    from html import escape
    s = str(s if s is not None else "")
    if _FFONT_CHARS is None:                # 主字型就是 MSung-Light：不必逐字檢查
        return escape(s, quote=False).replace("\n", "<br/>")
    return _esc_chars(s)


def _p(s, style=f_cell) -> Paragraph:
    return Paragraph(_esc(s), style)


def _zh_date(d) -> str:
    """與雲端 toLocaleDateString('zh-TW') 相同：2026/11/9。"""
    if not d:
        return "－"
    if isinstance(d, str):
        try:
            d = date.fromisoformat(d[:10])
        except ValueError:
            return d
    return f"{d.year}/{d.month}/{d.day}"


def _zh_time(d) -> str:
    """與雲端 toLocaleString('zh-TW', hour12:false) 相同：2026/11/9 14:03:05。"""
    if not d:
        return "－"
    if isinstance(d, str):
        try:
            d = datetime.fromisoformat(d)
        except ValueError:
            return d
    return f"{d.year}/{d.month}/{d.day} {d:%H:%M:%S}"


def image_kind(b: bytes):
    """只放 JPEG 與 PNG（WebP 不行），看檔頭判斷不信副檔名。PNG 依檔頭尺寸擋解壓炸彈。"""
    if not b or len(b) < 4:
        return None
    if b[0] == 0xFF and b[1] == 0xD8:
        return "jpg"
    if len(b) >= 24 and b[:4] == b"\x89PNG":
        w = int.from_bytes(b[16:20], "big")
        h = int.from_bytes(b[20:24], "big")
        return "png" if w * h <= MAX_PNG_PIXELS else None
    return None


def _fit_image(data: bytes, max_w: float, max_h: float, upscale: bool = True):
    """位元組 → 等比縮放的 Image；讀不了回 None（不能讓整份 PDF 產不出來）。"""
    from io import BytesIO
    from reportlab.lib.utils import ImageReader
    try:
        # 先完整解碼一次：讀檔頭量得到尺寸，不代表整張圖讀得完。截斷或損壞的 PNG／JPEG
        # 要到 doc.build 畫圖時才炸，那時整份 PDF 都產不出來（搬遷來的舊檔就遇過）
        from PIL import Image as _PIL
        with _PIL.open(BytesIO(data)) as probe:
            if probe.width * probe.height > MAX_PNG_PIXELS:
                # 檔案小、像素極大的 JPEG（12000×12000 只有 2 MB）完整解碼要 400 多 MB，
                # 每產一次 PDF 就吃一次。PNG 在 image_kind 已擋；JPEG 用 DCT 縮小解碼，
                # 再存成適合印的大小（A4 半頁用不到 2400 px）
                if probe.format != "JPEG":
                    return None
                probe.draft("RGB", (2400, 2400))
                probe.thumbnail((2400, 2400))
                buf = BytesIO()
                probe.convert("RGB").save(buf, "JPEG", quality=85)
                data = buf.getvalue()
            else:
                probe.load()
        iw, ih = ImageReader(BytesIO(data)).getSize()
        k = min(max_w / iw, max_h / ih)
        if not upscale:
            k = min(k, 1)
        img = Image(BytesIO(data), width=iw * k, height=ih * k)
        img.hAlign = "CENTER"
        return img
    except Exception:                       # noqa: BLE001
        return None


def action_text(x: dict) -> str:
    """缺失處置（可複選）：立即改善／限期改善（期限）／代工／扣款（金額）。舊資料依 action_type。"""
    raw = x.get("dispositions") or x.get("action_type") or "onsite"
    d = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    d = [str(v).strip() for v in d]
    due = x.get("due_date")
    out = []
    if "onsite" in d:
        out.append("立即改善")
    if "scheduled" in d:
        out.append(f"限期改善（{_zh_date(due)}前）" if due else "限期改善")
    if "proxy" in d:
        out.append(f"代工（{_zh_date(due)}前）" if due and "scheduled" not in d else "代工")
    if "deduct" in d:
        pen = x.get("penalty")
        out.append(f"扣款 {float(pen):,.0f} 元" if pen else "扣款")
    return "、".join(out) or "立即改善"


def _grid(extra=()):
    return TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, LINE_C),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        *extra,
    ])


def _table(widths, rows, highlight=()):
    """rows[0] 為表頭（底色、灰字），換頁時重印表頭。"""
    data = [[_p(c, f_head) for c in rows[0]]] + [
        [c if isinstance(c, Flowable) else _p(c) for c in r] for r in rows[1:]]
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(_grid([("BACKGROUND", (0, 0), (-1, 0), HEAD_BG)]
                     + [("BACKGROUND", (0, i), (-1, i), FAIL_BG) for i in highlight]))
    return t


def _meta(widths, rows):
    """基本資料表：奇數欄是標籤。"""
    data = [[_p(c, f_head if i % 2 == 0 else f_cell) for i, c in enumerate(r)] for r in rows]
    t = Table(data, colWidths=widths)
    t.setStyle(_grid())
    return t


def _heading(s):
    """區段標題：左側一道品牌色短線（字型沒有 ▍，用框線畫）。"""
    t = Table([[Paragraph(_esc(s), f_h2)]], colWidths=[CONTENT_W])
    t.setStyle(TableStyle([
        ("LINEBEFORE", (0, 0), (0, 0), 2.5, ACCENT),
        ("LEFTPADDING", (0, 0), (0, 0), 6), ("RIGHTPADDING", (0, 0), (0, 0), 0),
        ("TOPPADDING", (0, 0), (0, 0), 0), ("BOTTOMPADDING", (0, 0), (0, 0), 0),
    ]))
    t.spaceBefore, t.spaceAfter = 8, 4
    return t


def _signatures(sigs: list) -> list:
    """簽名格：每列最多 4 格；每格角色、簽名圖（或未簽）、本人填的姓名、簽署時間。"""
    out = [_heading("簽核")]
    if not sigs:
        return out + [Paragraph("（尚未簽核）", ParagraphStyle("m", parent=f_body, textColor=MUTED))]
    per = min(len(sigs), 4)
    w = CONTENT_W / per
    rows = []
    for i in range(0, len(sigs), per):
        row = []
        for s in sigs[i:i + per]:
            cell = [_p(s.get("role") or "", f_head)]
            img = _fit_image(s["image"], w - 16, 28, upscale=False) if s.get("image") else None
            if img is not None:
                cell.append(img)
            elif s.get("unsigned"):
                cell.append(Paragraph("未簽", ParagraphStyle("u", parent=f_body, fontSize=10,
                                                            textColor=MUTED, spaceBefore=6)))
            else:
                cell.append(Spacer(1, 28))
            # 現場共用帳號時 signer_name 只是帳號名，不印；新流程的姓名是本人填的（printed_name）
            if s.get("printed_name"):
                cell.append(_p(s["printed_name"], f_head))
            cell.append(_p(s.get("signed_at") or "", f_small))
            row.append(cell)
        row += [""] * (per - len(row))
        rows.append(row)
    t = Table(rows, colWidths=[w] * per, rowHeights=[76] * len(rows))
    t.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, LINE_C),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    out.append(t)
    return out


def _photos(groups: list) -> list:
    """缺失照片附頁：有改善後照片時前後對照（兩欄），只有改善前時一列三張。"""
    groups = [g for g in groups or [] if g["before"] or g["after"] or g["broken"] or g["skipped"]]
    if not groups:
        return []
    out = [PageBreak(), _heading("缺失照片")]
    gap = 8
    for g in groups:
        paired = bool(g["after"])
        cols = 2 if paired else 3
        w = (CONTENT_W - gap * (cols - 1)) / cols
        h = w * 0.75
        cells = []
        if paired:
            for i in range(max(len(g["before"]), len(g["after"]))):
                cells.append((f"改善前 {i + 1}", g["before"][i]) if i < len(g["before"]) else None)
                cells.append((f"改善後 {i + 1}", g["after"][i]) if i < len(g["after"]) else None)
        else:
            cells = [(f"改善前 {i + 1}", b) for i, b in enumerate(g["before"])]
        block = [_p(f"{g['no']}　{g['text'] or ''}", f_body)]
        if g.get("sub"):
            block.append(_p(g["sub"], f_small))
        rows = []
        for i in range(0, len(cells), cols):
            row = []
            for c in cells[i:i + cols]:
                if c is None:
                    row.append("")
                    continue
                img = _fit_image(c[1], w - 2, h - 2)
                row.append([_p(c[0], f_small),
                            img if img is not None else _p("照片無法顯示", f_small)])
            row += [""] * (cols - len(row))
            rows.append(row)
        if rows:
            t = Table(rows, colWidths=[w + gap] * (cols - 1) + [w], rowHeights=[h + 16] * len(rows))
            t.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-2, -1), gap),
                ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))
            # 標題不和第一列照片分在兩頁
            out.append(KeepTogether(block + [t]))
        else:
            out += block
        if g["broken"]:
            out.append(_p(f"另有 {g['broken']} 張照片無法顯示，請至系統查看。", f_small))
        if g["skipped"]:
            out.append(_p(f"另有 {g['skipped']} 張照片超過這份 PDF 的容量未放入，請至系統查看。", f_small))
        out.append(Spacer(1, 8))
    return out


def _footer_canvas(note: str):
    """頁尾「本文件由…產出」與「第 i / N 頁」：總頁數要等全部排完才知道，存檔前補畫。"""
    from reportlab.pdfgen.canvas import Canvas
    stamp = _zh_time(datetime.now())

    class _C(Canvas):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for i, st in enumerate(self._pages, 1):
                self.__dict__.update(st)
                self.setFont(FFONT, 7)
                self.setFillColor(MUTED)
                self.drawString(15 * mm, 10 * mm, f"本文件由職安填報系統於 {stamp} 產出，{note}")
                self.drawRightString(A4[0] - 15 * mm, 10 * mm, f"第 {i} / {total} 頁")
                super().showPage()
            super().save()

    return _C


def _render(title: str, story: list, note: str = "電子簽名紀錄存於系統資料庫") -> bytes:
    from io import BytesIO
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=18 * mm, title=title,
                            producer="職安填報系統")
    doc.build(story, canvasmaker=_footer_canvas(note))
    if _missing_chars:
        print(f"[pdf] {title}：字型未收錄 {''.join(sorted(_missing_chars))}，已畫成 □")
        _missing_chars.clear()
    return buf.getvalue()


def _doc_no(prefix: str, id_: int, revision) -> str:
    return f"單號 {prefix}-{int(id_):06d}" + (f"（修改第 {revision} 次）" if revision else "")


def _hr():
    t = Table([[""]], colWidths=[CONTENT_W], rowHeights=[2])
    t.setStyle(TableStyle([("LINEABOVE", (0, 0), (-1, 0), 0.6, LINE_C)]))
    return t


def build_inspection_pdf(insp: dict, results: list, findings: list, sigs: list,
                         photos: list = ()) -> bytes:
    """自主檢查表 PDF。insp：id/form_title/site_name/building/inspect_date/location/weather/
    inspector_name/submitted_at/vendor_name/revision。"""
    site = f"{insp['site_name']}（{insp['building']}）" if insp.get("building") else insp["site_name"]
    meta = [
        # 兩張建照、同一塊工地：工程名稱後標註棟別，存查文件才分得出是哪一棟
        ["工程名稱", site, "檢查日期", _zh_date(insp.get("inspect_date"))],
        ["檢查地點", insp.get("location") or "－", "天氣", insp.get("weather") or "－"],
        ["檢查人員", insp.get("inspector_name") or "", "提交時間", _zh_time(insp.get("submitted_at"))],
    ]
    if insp.get("vendor_name"):
        meta.append(["受檢廠商", insp["vendor_name"], "", ""])
    story = [Paragraph(_esc(insp["form_title"]), f_title),
             Paragraph(_esc(_doc_no("INSP", insp["id"], insp.get("revision"))), f_sub), _hr(),
             _meta([24 * mm, 70 * mm, 21 * mm, CONTENT_W - 115 * mm], meta),
             _heading("檢查結果")]
    rows = [["類別", "檢查項目", "合格", "不合格", "查驗結果／改善措施"]]
    hl = []
    for i, r in enumerate(results, 1):
        res = r.get("result")
        rows.append([r.get("category") or "", f"{r.get('seq')}. {r.get('text') or ''}",
                     _p("✓" if res == "pass" else ("－" if res == "na" else ""), f_cell_c),
                     _p("✓" if res == "fail" else "", f_cell_c), r.get("remark") or ""])
        if res == "fail":
            hl.append(i)
    story.append(_table([19 * mm, 75 * mm, 11 * mm, 13 * mm, CONTENT_W - 118 * mm], rows, hl))
    if findings:
        story.append(_heading("本次開立缺失"))
        f = [["缺失單號", "災害類別", "缺失內容", "責任廠商／人", "改善方式", "狀態"]]
        for x in findings:
            f.append([f"F{x['id']:06d}", x.get("hazard_label") or "", x.get("description") or "",
                      f"{x.get('vendor_name') or ''}／{x.get('responsible_person') or ''}",
                      action_text(x), STATUS_LABEL.get(x.get("status"), x.get("status") or "")])
        story.append(_table([19 * mm, 18 * mm, 53 * mm, 32 * mm, 30 * mm, CONTENT_W - 152 * mm], f))
    story += _signatures(sigs)
    story += _photos(photos)
    return _render(insp["form_title"], story)


def build_coordination_pdf(co: dict, attendees: list, findings: list, sigs: list,
                           photos: list = ()) -> bytes:
    """每日協議、巡視及處理紀錄表 PDF。"""
    title = "每日協議、巡視及處理紀錄表"
    site = f"{co['site_name']}（{co['building']}）" if co.get("building") else co["site_name"]
    story = [Paragraph(title, f_title),
             Paragraph(_esc(_doc_no("COORD", co["id"], co.get("revision"))), f_sub), _hr(),
             # 紀錄人員必須進 PDF：共用帳號下，少了填表人就答不出「這張表是誰填的」
             _meta([22 * mm, 50 * mm, 22 * mm, 34 * mm, 20 * mm, CONTENT_W - 148 * mm], [
                 ["工程名稱", site, "開會日期", _zh_date(co.get("meeting_date")),
                  "作業日期", _zh_date(co.get("work_date"))],
                 ["紀錄人員", co.get("recorder_name") or "—", "提交時間",
                  _zh_time(co.get("submitted_at")), "", ""],
             ]),
             _heading("參加協議人員")]
    a = [["作業項目", "供應商", "職種", "參加協議人員", "作業內容"]]
    for x in attendees:
        a.append([x.get("work_item") or "", x.get("vendor_name") or "", x.get("trade") or "",
                  (x.get("person_name") or "") + (f"（{x['employee_no']}）" if x.get("employee_no") else ""),
                  x.get("work_content") or ""])
    story.append(_table([32 * mm, 28 * mm, 21 * mm, 39 * mm, CONTENT_W - 120 * mm], a))
    story += [_heading("一、協議事項（應具體指明何處、何事、何人）"),
              _p(co.get("agreement_text") or "－", f_body), _heading("二、巡視結果")]
    if findings:
        f = [["項次", "災害類別", "缺失內容", "責任廠商／人", "改善方式"]]
        for i, x in enumerate(findings, 1):
            f.append([str(i), x.get("hazard_label") or "", x.get("description") or "",
                      f"{x.get('vendor_name') or ''}／{x.get('responsible_person') or ''}",
                      action_text(x)])
        story.append(_table([11 * mm, 20 * mm, 64 * mm, 39 * mm, CONTENT_W - 134 * mm], f))
    else:
        story.append(_p(co.get("patrol_text") or "本日巡視未發現缺失。", f_body))
    story += [_heading("三、處理情形（說明停止作業、扣款及要求改善情形）"),
              _p(co.get("handling_text") or "－", f_body)]
    story += _signatures(sigs)
    story += _photos(photos)
    return _render(title, story)


def build_finding_report_pdf(filter_text: str, findings: list, photos: list) -> bytes:
    """缺失改善紀錄：簽核 PDF 完成後內容固定，之後補的改善照片在這份看。按需產生，不存檔。"""
    import re as _re
    story = [Paragraph("缺失改善紀錄", f_title),
             _p(f"{filter_text}　共 {len(findings)} 筆", f_sub), _hr()]
    if findings:
        rows = [["缺失單號", "發現時間", "棟別", "缺失內容", "責任廠商／人", "改善方式", "改善說明", "狀態"]]
        for x in findings:
            # 覆驗紀錄裡的舊照片是系統路徑，印出來沒有意義
            review = _re.sub(r"；?前次改善照片：\S+", "", x.get("review_note") or "")
            rows.append([
                f"F{x['id']:06d}", _zh_date(x.get("found_at")), x.get("building") or x.get("site") or "",
                x.get("description") or "",
                "／".join(v for v in (x.get("vendor"), x.get("responsible_person")) if v),
                action_text(x), "\n".join(v for v in (x.get("fix_note"), review) if v),
                STATUS_LABEL.get(x.get("status"), x.get("status") or ""),
            ])
        story.append(_table([18 * mm, 18 * mm, 15 * mm, 46 * mm, 25 * mm, 21 * mm, 22 * mm,
                             CONTENT_W - 165 * mm], rows))
    else:
        story.append(Paragraph("這個條件沒有缺失。", ParagraphStyle("m", parent=f_body, textColor=MUTED)))
    story += _photos(photos)
    return _render("缺失改善紀錄", story, "僅供查閱，簽核版本以各單據 PDF 為準")


# ==========================================================================
# 監視器畫面危害查核單
# ==========================================================================
def _cctv_footer(canvas, doc):
    # 與自主檢查表不同：這張單沒有電子簽名，是印出來到現場查核、手寫簽名
    canvas.saveState()
    canvas.setFont(FONT, 7.5)
    canvas.setFillColor(colors.HexColor("#777777"))
    canvas.drawString(15 * mm, 10 * mm,
                      f"本查核單依監視器畫面初判於 {datetime.now():%Y-%m-%d %H:%M} 產出，"
                      f"內容須經現場查核確認；簽名以紙本為準")
    canvas.drawRightString(195 * mm, 10 * mm, f"第 {doc.page} 頁")
    canvas.restoreState()


SEVERITY_TEXT = {3: "高（可能立即造成重傷或死亡）", 2: "中（有明確缺失、有人暴露）",
                 1: "低（環境缺失，暫時無人暴露）"}


def build_cctv_check_pdf(ctx: dict) -> bytes:
    """產出單一危害項目的查核單，回傳 PDF 位元組（不落地存檔）。

    ctx 由 cctv_hazards.report_context() 組好。這是「查核單」不是缺失單：
    畫面初判要有人到現場確認，屬實才由查核人員依一般流程開立缺失，
    所以處置、責任廠商、簽名都留白給現場手寫（第一階段：列印→簽名→掃描）。
    """
    from html import escape as e
    from io import BytesIO

    f = ctx["finding"]
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=18 * mm,
        title=f"監視器畫面危害查核單 CV-{ctx['finding_id']:06d}",
    )
    grid = [("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
    shade = colors.HexColor("#f2f2f2")

    story = [
        Paragraph("監視器畫面危害查核單", title_style),
        Paragraph(f"單號 CV-{ctx['finding_id']:06d}", sub_style),
        Spacer(1, 5),
    ]

    cam = f"{ctx['label']}（{ctx['camera']}）" if ctx.get("label") else ctx["camera"]
    people = "－" if ctx.get("people_count") is None else f"約 {ctx['people_count']} 人"
    meta = [
        [Paragraph("<b>工程名稱</b>", cell), Paragraph(e(ctx["site_name"]), cell),
         Paragraph("<b>畫面位置</b>", cell), Paragraph(e(cam), cell)],
        [Paragraph("<b>拍攝時間</b>", cell), Paragraph(f"{ctx['taken_at']:%Y-%m-%d %H:%M:%S}", cell),
         Paragraph("<b>初判時間</b>", cell),
         Paragraph(f"{ctx['reviewed_at']:%Y-%m-%d %H:%M}" if ctx.get("reviewed_at") else "－", cell)],
        [Paragraph("<b>畫面人數</b>", cell), Paragraph(people, cell),
         Paragraph("<b>推定工項</b>", cell), Paragraph(e(ctx.get("work_items") or "－"), cell)],
    ]
    mt = Table(meta, colWidths=[22 * mm, 68 * mm, 22 * mm, 68 * mm])
    mt.setStyle(TableStyle(grid + [("BACKGROUND", (0, 0), (0, -1), shade),
                                   ("BACKGROUND", (2, 0), (2, -1), shade)]))
    story += [mt, Spacer(1, 6)]

    if ctx.get("image"):
        img = Image(BytesIO(ctx["image"]), width=180 * mm, height=101 * mm, kind="proportional")
        cap = Paragraph(f"畫面中標號 {ctx['no']} 的框為本查核項目"
                        + ("；灰色框為同畫面其他初判項目" if ctx.get("others") else ""), sub_style)
        story += [img, cap, Spacer(1, 6)]
    else:
        story += [Paragraph("（截圖檔已依保留天數刪除，僅留文字紀錄）", body), Spacer(1, 6)]

    sev = f.get("severity") or 1
    hz = [
        [Paragraph("<b>危害類別</b>", cell), Paragraph(f"{e(f['category'])}（標號 {ctx['no']}）", cell),
         Paragraph("<b>嚴重度</b>", cell), Paragraph(SEVERITY_TEXT.get(sev, str(sev)), cell)],
        [Paragraph("<b>位置</b>", cell), Paragraph(e(f.get("location") or "－"), cell), "", ""],
        [Paragraph("<b>狀況描述</b>", cell), Paragraph(e(f["description"]), cell), "", ""],
        [Paragraph("<b>改善建議</b>", cell), Paragraph(e(f.get("suggestion") or "－"), cell), "", ""],
        [Paragraph("<b>法規依據</b>", cell), Paragraph(e(f.get("basis") or "－"), cell), "", ""],
    ]
    ht = Table(hz, colWidths=[22 * mm, 68 * mm, 22 * mm, 68 * mm])
    ht.setStyle(TableStyle(grid + [
        ("BACKGROUND", (0, 0), (0, -1), shade), ("BACKGROUND", (2, 0), (2, 0), shade),
        ("SPAN", (1, 1), (3, 1)), ("SPAN", (1, 2), (3, 2)),
        ("SPAN", (1, 3), (3, 3)), ("SPAN", (1, 4), (3, 4)),
        ("BACKGROUND", (3, 0), (3, 0), colors.HexColor(
            {3: "#fdecec", 2: "#fff4e0"}.get(sev, "#eef7ee"))),
    ]))
    story += [KeepTogether([Paragraph("<b>一、初判內容</b>", h2), ht])]

    if ctx.get("scene"):
        story.append(Paragraph(f"畫面描述：{e(ctx['scene'])}", body))
    if ctx.get("others"):
        story.append(Paragraph("同畫面其他初判項目：" + "；".join(
            f"{o['no']}. {e(o['category'])}（{o['severity_label']}）{e(o['description'])}"
            for o in ctx["others"]), body))

    # 二、現場查核（手寫）。已在系統查核過的帶出結果與缺失單號，不必再手抄
    box, yes = "□", "■"
    line = "＿＿＿＿＿＿＿＿＿＿"
    chk = ctx.get("check") or {}
    confirmed, dismissed = chk.get("status") == "confirmed", chk.get("status") == "dismissed"
    when = (chk.get("checked_at") or "").replace("T", " ")
    check_time = (f"{e(when)}（系統紀錄，查核人：{e(chk.get('checker_name') or '')}）" if chk
                  else "＿＿＿年＿＿月＿＿日　＿＿時＿＿分")
    result = (f"{yes if confirmed else box} 屬實　　{box} 部分屬實　　"
              f"{yes if dismissed else box} 現場已排除／不成立"
              + (f"（說明：{e(chk.get('note') or '')}）" if dismissed and chk.get("note")
                 else f"（說明：{line}{line}）"))
    issued = (f"{box} 否　　{yes} 是（缺失單號：{e(chk.get('finding_no') or '')}）" if confirmed
              else f"{yes if dismissed else box} 否　　{box} 是（缺失單號：{line}）")
    check = [
        [Paragraph("<b>查核時間</b>", cell),
         Paragraph(check_time, cell),
         Paragraph("<b>查核地點</b>", cell), Paragraph("", cell)],
        [Paragraph("<b>查核結果</b>", cell),
         Paragraph(result, cell), "", ""],
        [Paragraph("<b>責任廠商</b>", cell), Paragraph("", cell),
         Paragraph("<b>責任人</b>", cell), Paragraph("", cell)],
        [Paragraph("<b>處置方式</b><br/>（可複選）", cell),
         Paragraph(f"{box} 立即改善　　{box} 限期改善（＿＿月＿＿日前）　　"
                   f"{box} 代工　　{box} 扣款", cell), "", ""],
        [Paragraph("<b>是否開立缺失</b>", cell),
         Paragraph(issued, cell), "", ""],
        [Paragraph("<b>改善情形</b>", cell), Paragraph("", cell), "", ""],
        [Paragraph("<b>改善後照片</b>", cell),
         Paragraph("（黏貼或另附；照片上傳不等於改善完成，須經安衛人員覆驗）", sub_style), "", ""],
    ]
    ct = Table(check, colWidths=[22 * mm, 68 * mm, 22 * mm, 68 * mm],
               rowHeights=[10 * mm, 12 * mm, 10 * mm, 10 * mm, 9 * mm, 20 * mm, 38 * mm])
    ct.setStyle(TableStyle(grid + [
        ("BACKGROUND", (0, 0), (0, -1), shade), ("BACKGROUND", (2, 0), (2, 0), shade),
        ("BACKGROUND", (2, 2), (2, 2), shade),
        ("SPAN", (1, 1), (3, 1)), ("SPAN", (1, 3), (3, 3)), ("SPAN", (1, 4), (3, 4)),
        ("SPAN", (1, 5), (3, 5)), ("SPAN", (1, 6), (3, 6)),
        ("VALIGN", (1, 5), (3, 6), "TOP"),
    ]))
    story += [KeepTogether([Paragraph("<b>二、現場查核（由查核人員填寫）</b>", h2), ct])]

    # 三、簽名（集中在最後，列印後手寫）
    roles = ["查核人員", "責任廠商", "安衛人員覆驗", "工地主任"]
    sig = Table([[Paragraph(r, head) for r in roles],
                 [""] * len(roles),
                 [Paragraph("日期：　　／　　", cell_c)] * len(roles)],
                colWidths=[45 * mm] * len(roles), rowHeights=[7 * mm, 18 * mm, 7 * mm])
    sig.setStyle(TableStyle(grid + [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee"))]))
    story += [KeepTogether([Paragraph("<b>三、簽名</b>", h2), sig])]

    doc.build(story, onFirstPage=_cctv_footer, onLaterPages=_cctv_footer)
    return buf.getvalue()
