"""Один PDF за запуск. На входе параметры и байты, на выходе файл или текст."""

import json
import os
import re
import sys
from contextlib import redirect_stdout
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

LIB = Path(__file__).resolve().with_name("pdf_lib")
sys.path.insert(0, str(LIB))

import pymupdf as pdf

TEXT_LIMIT = 100_000
TESSDATA = os.environ.get("TESSDATA_PREFIX", str(LIB / "tessdata"))


class Notice(Exception):
    """Понятное сообщение пользователю без технических подробностей."""


def font_path(bold=False, italic=False, serif=False):
    index = int(bold) + 2 * int(italic)
    if os.name == "nt":
        name = ("times" if serif else "arial") + ("", "bd", "i", "bi")[index]
        return Path(os.environ["WINDIR"]) / "Fonts" / (name + ".ttf")
    if sys.platform == "darwin":
        name = ("Times New Roman" if serif else "Arial") + ("", " Bold", " Italic", " Bold Italic")[index]
        return Path("/System/Library/Fonts/Supplemental") / (name + ".ttf")
    name = "DejaVuSans" + ("", "-Bold", "-Oblique", "-BoldOblique")[index]
    return Path("/usr/share/fonts/truetype/dejavu") / (name + ".ttf")


def create(content):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, TableStyle

    if not content.strip() or len(content) > TEXT_LIMIT or content.lstrip().startswith(("%PDF-", "JVBERi0")):
        raise Notice("Нужен текст для PDF объёмом до 100 000 символов.")
    for bold, name in enumerate(("Body", "Strong")):
        pdfmetrics.registerFont(TTFont(name, str(font_path(bold))))
    pdfmetrics.registerFontFamily("Body", normal="Body", bold="Strong")
    content = content.translate(str.maketrans({"\ufe0f": None, "\u2011": "-", "\u202f": " ", "\u2009": " "}))
    glyphs = pdfmetrics.getFont("Body").face.charToGlyph
    if any(ord(c) not in glyphs for c in set(content) if not c.isspace()):
        raise Notice("В тексте есть символы, которых нет в шрифте PDF. Попробуйте без эмодзи и спецсимволов.")

    navy, teal = "#16334B", "#086C72"
    body = ParagraphStyle("body", fontName="Body", fontSize=11, leading=16, spaceAfter=6,
                          textColor="#203445", allowOrphans=0, allowWidows=0)
    headings = [ParagraphStyle("h", parent=body, fontName="Strong", fontSize=size, leading=size * 1.25,
                               textColor=navy if size == 23 else teal, keepWithNext=True, spaceBefore=10,
                               spaceAfter=9) for size in (23, 16, 13)]
    item = ParagraphStyle("item", parent=body, leftIndent=25, bulletIndent=3, bulletFontName="Body",
                          bulletColor=teal, bulletFontSize=10, spaceAfter=4)
    cell = ParagraphStyle("cell", parent=body, fontSize=10, leading=13, spaceAfter=0)
    header = ParagraphStyle("header", parent=cell, fontName="Strong", textColor="#ffffff")

    def paragraph(text, style, bullet=None):
        # Разрешаем только жирный шрифт. Ссылки, теги и пути из модели остаются текстом.
        markup = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", escape(text))
        return Paragraph(markup, style, bulletText=bullet)

    def footer(canvas, doc):
        canvas.setStrokeColor(colors.HexColor("#CCDDE3"))
        canvas.line(48, 47, A4[0] - 48, 47)
        canvas.setFillColor(colors.HexColor("#486474"))
        canvas.setFont("Body", 9)
        canvas.drawRightString(A4[0] - 48, 30, f"Страница {doc.page}")

    result = BytesIO()
    doc = SimpleDocTemplate(result, pagesize=A4, leftMargin=42, rightMargin=42,
                            topMargin=46, bottomMargin=60, title="Документ", author="Chatik")
    story = []
    lines = [line.strip() for line in content.splitlines()]
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line:
            continue
        if line.startswith("|") and line.endswith("|") and line.count("|") >= 2:
            rows = []
            while True:
                parts = [s.strip() for s in line[1:-1].split("|")]
                if not rows or not all(re.fullmatch(r":?-{2,}:?", s) for s in parts):
                    if len(parts) > 8 or rows and len(parts) != len(rows[0]):
                        raise Notice("Разделите широкую таблицу на части до 8 столбцов и проверьте число ячеек.")
                    rows.append([paragraph(s, cell if rows else header) for s in parts])
                if i == len(lines) or not re.fullmatch(r"\|.*\|", lines[i]):
                    break
                line = lines[i]
                i += 1
            width = (doc.width - 12) / len(rows[0])
            story.append(LongTable(rows, colWidths=[width] * len(rows[0]), repeatRows=1, splitInRow=1,
                                   spaceBefore=5, spaceAfter=12, style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), navy),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), ["#EFF5F7", "#FAFCFD"]),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ])))
        elif match := re.match(r"^(#{1,3})\s+(.+)", line):
            story.append(paragraph(match[2], headings[len(match[1]) - 1]))
        elif match := re.match(r"^([-*•]|\d{1,3}[.)])\s+(.+)", line):
            story.append(paragraph(match[2], item, match[1] if match[1][0].isdigit() else "•"))
        else:
            story.append(paragraph(line, body))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return result.getvalue()


def text_page(page, budget):
    tp = page.get_textpage()
    text = tp.extractText()
    scan = not text.strip() or "\ufffd" in text
    mixed = any(pdf.Rect(info["bbox"]).get_area() > page.rect.get_area() * .25
                for info in page.get_image_info())
    if not (scan or mixed):
        return tp, False
    if len(budget) >= 12:
        raise Notice("За раз можно распознать до 12 страниц. Пришлите нужную часть PDF.")
    budget.add(page.number)
    dpi = min(220, int(72 * 3600 / max(page.rect.width, page.rect.height)))
    if dpi < 40:
        raise Notice("Страница слишком велика для распознавания. Пришлите уменьшенную копию.")
    tp = page.get_textpage_ocr(language="rus+eng", tessdata=TESSDATA, dpi=dpi, full=scan)
    return tp, True


def read(doc):
    pages, budget = [], set()
    length = 0
    for page in doc:
        tp, ocr = text_page(page, budget)
        text = page.get_text("text", textpage=tp, sort=True).strip()
        length += len(text)
        if length > TEXT_LIMIT:
            raise Notice("В PDF больше 100 000 символов. Пришлите нужную часть.")
        pages.append({"page": page.number + 1, "text": text, "ocr": ocr})
    return json.dumps(pages, ensure_ascii=False).encode()


def replacement(lines, old, new):
    hits = []
    for line in lines:
        chars = [(c, s) for s in line["spans"] for c in s["chars"]]
        text = "".join(c["c"] for c, _ in chars)
        start = text.find(old)
        if start < 0:
            continue
        if hits or text.find(old, start + 1) >= 0:
            raise Notice("Фрагмент встречается несколько раз. Уточните место, добавив соседние слова.")
        original = chars[start:start + len(old)]
        style = original[0][1]
        if line["dir"] != (1., 0.) or any(s["font"] != style["font"] for _, s in original):
            raise Notice("Здесь разное начертание или поворот текста. Уточните более короткий фрагмент.")
        hits.append((original, style))
    if not hits:
        raise Notice("Точного совпадения на странице нет. Укажите номер и исходный текст в пределах одной строки.")
    original, style = hits[0]
    area = pdf.Rect(original[0][0]["bbox"]) | pdf.Rect(original[-1][0]["bbox"])
    scan = style["font"] == "GlyphLessFont"
    flags = 0 if scan else style["flags"]
    font = font_path(flags & 16 != 0, flags & 2 != 0, flags & 4 != 0)
    face = pdf.Font(fontfile=str(font))
    if any(not face.has_glyph(ord(c)) for c in new):
        raise Notice("Шрифт не поддерживает символы замены. Попробуйте другой текст.")
    size = style["size"]
    width = face.text_length(new, fontsize=size)
    if width > area.width:
        size *= area.width / width
    if size < style["size"] * .8:
        raise Notice("Замена не помещается на прежнем месте. Сократите текст или попросите новую вёрстку.")
    origin = pdf.Point(original[0][0]["origin"])
    if scan:
        origin.y = area.y1 - area.height * .12
    return area, scan, dict(point=origin, text=new, fontsize=size, fontname="Chatik" + font.stem.replace(" ", ""),
                            fontfile=str(font), color=pdf.sRGB_to_pdf(style["color"]))


def snapshot(page):
    from PIL import Image
    scale = min(2, 2200 / max(page.rect.width, page.rect.height))
    matrix = pdf.Matrix(scale, scale)
    pixels = page.get_pixmap(matrix=matrix)
    return Image.frombytes("RGB", (pixels.width, pixels.height), pixels.samples), page.rotation_matrix * matrix


def edit(doc, changes):
    from PIL import ImageChops, ImageDraw
    if doc.get_sigflags() > 0 or any(w.field_type == pdf.PDF_WIDGET_TYPE_SIGNATURE for p in doc for w in p.widgets()):
        raise Notice("В PDF есть поле подписи. Для правок пришлите исходную копию без подписи.")
    if len(changes) > 40:
        raise Notice("Укажите до 40 точечных замен за раз.")
    by_page, budget = {}, set()
    for change in changes:
        number, old, new = change["page"], change["old"], change["new"]
        if (type(number) is not int or not 1 <= number <= len(doc) or not old.strip()
                or not old.isprintable() or not new.isprintable() or max(len(old), len(new)) > 500):
            raise Notice("Проверьте номер страницы и укажите короткую замену в пределах одной строки.")
        by_page.setdefault(number - 1, []).append((old, new))
    for index, pairs in by_page.items():
        page = doc[index]
        if next(page.annots(types=[pdf.PDF_ANNOT_REDACT]), None):
            raise Notice("В документе есть незавершённые правки. Сначала сохраните их в отдельной копии.")
        tp, _ = text_page(page, budget)
        lines = [line for b in tp.extractRAWDICT()["blocks"] for line in b.get("lines", [])]
        before, matrix = snapshot(page)
        edits = [replacement(lines, old, new) for old, new in pairs]
        for i, (rect, scan, _) in enumerate(edits):
            if any(rect.intersects(other[0]) for other in edits[:i]):
                raise Notice("Замены пересекаются. Объедините их в одну правку.")
            # Удаляем символы, а не закрашиваем текст поверх исходного слоя.
            inset = 0 if scan else rect.height * .35
            page.add_redact_annot(rect + (0, inset, 0, -inset), fill=(1, 1, 1) if scan else False)
        page.apply_redactions(images=2 if any(e[1] for e in edits) else 0, graphics=0)
        for _, _, params in edits:
            if params["text"] and not page.insert_text(**params):
                raise Notice("Не удалось вставить текст на прежнее место. Попросите новую вёрстку.")
        after, _ = snapshot(page)
        diff = ImageChops.difference(before, after)
        draw = ImageDraw.Draw(diff)
        for rect, _, _ in edits:
            draw.rectangle(tuple((rect * matrix) + (-2, -2, 2, 2)), fill=0)
        if diff.getbbox():
            raise Notice("Правка затрагивает соседние элементы. Уточните фрагмент или попросите новую вёрстку.")
    return doc.tobytes(garbage=4, deflate=True)


def process(params, data):
    mode = params["mode"]
    if mode == "create":
        return create(params["content"])
    if b"%PDF-" not in data[:1024]:
        raise Notice("Файл не похож на PDF. Проверьте вложение.")
    with pdf.open(stream=data, filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass or doc.is_encrypted:
            raise Notice("Пришлите PDF без пароля.")
        if not 1 <= len(doc) <= 80:
            raise Notice("Пришлите PDF от 1 до 80 страниц.")
        if mode == "read":
            return read(doc)
        if mode == "edit":
            return edit(doc, params["edits"])
        if mode == "photo":
            number = params["page"]
            if type(number) is not int or not 1 <= number <= len(doc):
                raise Notice("Такой страницы в PDF нет. Уточните номер.")
            page = doc[number - 1]
            scale = 2200 / max(page.rect.width, page.rect.height)
            return page.get_pixmap(matrix=pdf.Matrix(scale, scale)).tobytes("jpeg", jpg_quality=90)
        raise ValueError


if __name__ == "__main__":
    pdf.TOOLS.mupdf_display_errors(False)
    pdf.TOOLS.mupdf_display_warnings(False)
    try:
        with redirect_stdout(sys.stderr):
            output = process(json.loads(sys.stdin.buffer.readline()), sys.stdin.buffer.read())
        if len(output) > 50 * 1024 * 1024:
            raise Notice("Результат больше 50 МБ. Пришлите часть документа.")
        sys.stdout.buffer.write(output)
    except Notice as error:
        sys.stdout.buffer.write(str(error).encode())
        sys.exit(3)
