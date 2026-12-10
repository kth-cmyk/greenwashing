# -*- coding: utf-8 -*-
"""검증 입력 파일에서 텍스트를 추출한다.

지원 형식:
  TXT, CSV, MD, PDF, HTML/HTM, DOCX, XLSX, JPG/PNG/TIFF/WEBP
PDF는 engine.extract_pdf를 재사용한다. 외부 패키지는 이미 프로젝트에 있는
lxml, openpyxl, Pillow, pytesseract만 쓴다.
"""

import io
import os
import re
import shutil
import zipfile

import job_control
import ocr_runner

MAX_TEXT_CHARS = 200000


class InputError(Exception):
    """입력 형식/추출 오류. code는 API 응답에 그대로 쓴다."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self):
        return {"code": self.code, "error": self.message}


def _clean_text(text):
    text = (text or "").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        line = " ".join(line.split())
        if line:
            lines.append(line)
    return "\n".join(lines)


def _truncate(text):
    if len(text) <= MAX_TEXT_CHARS:
        return text, False
    return text[:MAX_TEXT_CHARS].rstrip() + "\n\n[텍스트가 길어 앞부분만 사용했습니다]", True


def decode_text(raw):
    for enc in ("utf-8-sig", "utf-8", "euc-kr", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _decode_html(raw):
    candidates = []
    match = re.search(rb"charset\s*=\s*[\"']?([A-Za-z0-9._-]+)", raw[:8192], re.I)
    if match:
        candidates.append(match.group(1).decode("ascii", "ignore"))
    candidates.extend(["utf-8-sig", "utf-8", "euc-kr", "cp949"])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="ignore")


_SKIP_TAGS = {
    "script", "style", "noscript", "svg", "canvas", "iframe", "template",
    "nav", "footer", "aside", "object", "embed", "map", "header", "menu",
    "button", "select", "option", "input", "form",
}
_CHROME_WORDS = (
    "menu", "gnb", "lnb", "snb", "breadcrumb", "pagination", "paging",
    "swiper", "skip", "cookie", "sub_visual", "btn_open", "btn_close",
)
_BLOCK_TAGS = {
    "address", "article", "blockquote", "dd", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "ol", "p", "pre", "section", "table", "tbody",
    "td", "tfoot", "th", "thead", "tr", "ul",
}


def _tag(node):
    return node.tag.lower() if isinstance(node.tag, str) else ""


def _table_text(node):
    rows = []
    for row in node.iter("tr"):
        cells = []
        for cell in row:
            if _tag(cell) not in ("td", "th"):
                continue
            value = _node_text(cell, table_mode=True)
            if value:
                cells.append(value)
        if cells:
            rows.append(" | ".join(cells))
    return "\n".join(rows)


def _is_chrome(node):
    ident = " ".join((node.get("id") or "", node.get("class") or "")).lower()
    return any(word in ident for word in _CHROME_WORDS)


def _node_text(node, table_mode=False):
    if not isinstance(node.tag, str):
        return ""
    tag = _tag(node)
    if tag in _SKIP_TAGS or _is_chrome(node):
        return ""
    if tag == "br":
        return "\n"
    if tag == "table":
        return _table_text(node)

    parts = []
    if node.text:
        parts.append(node.text)
    for child in node:
        child_tag = _tag(child)
        child_text = _node_text(child, table_mode=table_mode or tag in ("td", "th"))
        if child_text:
            if not table_mode and child_tag in _BLOCK_TAGS and parts:
                parts.append("\n")
            parts.append(child_text)
            if not table_mode and child_tag in _BLOCK_TAGS:
                parts.append("\n")
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def extract_html_bytes(raw):
    from lxml import html as lxml_html

    text = _decode_html(raw)
    try:
        doc = lxml_html.document_fromstring(text)
    except Exception:
        try:
            doc = lxml_html.fromstring(text)
        except Exception as error:
            raise InputError("html_error", "HTML을 해석하지 못했습니다: {}".format(error))

    for node in list(doc.iter()):
        if _tag(node) in _SKIP_TAGS:
            try:
                node.drop_tree()
            except Exception:
                pass

    title = ""
    if doc.find(".//title") is not None:
        title = _clean_text(doc.findtext(".//title") or "")
    if not title:
        for tag in ("h1", "h2"):
            node = doc.find(".//" + tag)
            if node is not None:
                title = _clean_text(_node_text(node))
                if title:
                    break

    body = doc.find(".//body")
    content = _node_text(body if body is not None else doc)
    content = _clean_text(content)
    content, truncated = _truncate(content)
    warnings = []
    if truncated:
        warnings.append("HTML이 길어 앞 200,000자만 사용했습니다.")
    return {
        "text": content,
        "title": title,
        "method": "html",
        "chars": len(content),
        "truncated": truncated,
        "warnings": warnings,
    }


def extract_docx_bytes(raw):
    from lxml import etree

    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    qn = lambda name: "{%s}%s" % (ns["w"], name)

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as book:
            info = book.getinfo("word/document.xml")
            if info.file_size > 20 * 1024 * 1024:
                raise InputError("docx_error", "DOCX 본문이 너무 큽니다.")
            xml = book.read("word/document.xml")
    except InputError:
        raise
    except Exception as error:
        raise InputError("docx_error", "DOCX를 해석하지 못했습니다: {}".format(error))

    try:
        root = etree.fromstring(xml)
    except Exception as error:
        raise InputError("docx_error", "DOCX 본문 XML을 읽지 못했습니다: {}".format(error))

    body = root.find("w:body", ns)
    if body is None:
        raise InputError("docx_error", "DOCX 본문이 없습니다.")

    def paragraph_text(node):
        return _clean_text("".join(t.text or "" for t in node.iter(qn("t"))))

    lines = []
    for child in body:
        tag = child.tag
        if tag == qn("p"):
            value = paragraph_text(child)
            if value:
                lines.append(value)
        elif tag == qn("tbl"):
            for row in child.iter(qn("tr")):
                cells = []
                for cell in row.findall(qn("tc")):
                    parts = [paragraph_text(p) for p in cell.findall(qn("p"))]
                    value = " ".join([p for p in parts if p])
                    if value:
                        cells.append(value)
                if cells:
                    lines.append(" | ".join(cells))

    text, truncated = _truncate(_clean_text("\n".join(lines)))
    if not text:
        raise InputError("no_text", "DOCX에서 텍스트를 찾지 못했습니다.")
    warnings = ["DOCX가 길어 앞 200,000자만 사용했습니다."] if truncated else []
    return {
        "text": text, "title": "", "method": "docx", "chars": len(text),
        "truncated": truncated, "warnings": warnings,
    }


def extract_xlsx_bytes(raw):
    from openpyxl import load_workbook

    try:
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as error:
        raise InputError("xlsx_error", "XLSX를 해석하지 못했습니다: {}".format(error))

    lines = []
    total = 0
    truncated = False
    try:
        for sheet in book.worksheets:
            lines.append("[시트] {}".format(sheet.title))
            for index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                if index > 5000:
                    lines.append("[행 5,000개까지만 사용]")
                    truncated = True
                    break
                cells = []
                for value in row:
                    if value is None:
                        continue
                    value = " ".join(str(value).split())
                    if value:
                        cells.append(value)
                if cells:
                    line = " | ".join(cells)
                    lines.append(line)
                    total += len(line) + 1
                    if total >= MAX_TEXT_CHARS:
                        truncated = True
                        break
            if truncated:
                break
    finally:
        book.close()

    text, cut = _truncate(_clean_text("\n".join(lines)))
    if not text:
        raise InputError("no_text", "XLSX에서 텍스트를 찾지 못했습니다.")
    warnings = ["XLSX가 길어 일부만 사용했습니다."] if (truncated or cut) else []
    return {
        "text": text, "title": "", "method": "xlsx", "chars": len(text),
        "truncated": truncated or cut, "warnings": warnings,
    }


def _find_tesseract():
    found = shutil.which("tesseract")
    if found:
        return found
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
            os.path.join(here, "tesseract", "tesseract.exe"),
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
            "/usr/bin/tesseract"):
        if os.path.exists(candidate):
            return candidate
    return None


def _ocr_image(img):
    here = os.path.dirname(os.path.abspath(__file__))
    tessdata = os.path.join(here, "tessdata")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    try:
        job_control.raise_if_cancelled()
        text = ocr_runner.run(
            buf.getvalue(), tessdata, job_id=job_control.current_job())
        job_control.raise_if_cancelled()
        return text
    except job_control.Cancelled:
        raise
    except ocr_runner.OcrUnavailable:
        raise InputError("ocr_unavailable", "OCR 엔진(Tesseract)을 찾지 못했습니다.")
    except Exception as error:
        raise InputError("image_ocr_error", "이미지 OCR에 실패했습니다: {}".format(error))


def extract_image_bytes(raw, allow_ocr=True):
    from PIL import Image, ImageOps

    if not allow_ocr:
        raise InputError("ocr_unavailable", "이미지 검증에는 OCR이 필요합니다. OCR 옵션을 켜 주세요.")
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
    except Exception as error:
        raise InputError("image_ocr_error", "이미지를 열지 못했습니다: {}".format(error))

    if max(img.size) > 4000:
        ratio = 4000.0 / max(img.size)
        img = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))))

    text = _clean_text(_ocr_image(img))
    text, truncated = _truncate(text)
    if not text:
        raise InputError("no_text", "이미지에서 텍스트를 찾지 못했습니다.")
    warnings = ["이미지 OCR 결과는 정확도가 낮을 수 있습니다."]
    if truncated:
        warnings.append("OCR 결과가 길어 앞 200,000자만 사용했습니다.")
    return {
        "text": text, "title": "", "method": "image_ocr", "chars": len(text),
        "truncated": truncated, "warnings": warnings,
    }


def extract_pdf_bytes(raw, allow_ocr=True):
    import engine

    try:
        engine.check_pdf_limits(raw)
    except engine.PdfLimitError as error:
        raise InputError(error.code, error.message)
    except job_control.Cancelled:
        raise
    except Exception:
        # 쪽수 사전 확인 실패는 기존 PDF 해석 오류 안내로 넘긴다.
        pass

    try:
        info = engine.extract_pdf(raw, allow_ocr=allow_ocr)
    except job_control.Cancelled:
        raise
    except Exception as error:
        raise InputError("pdf_error", "PDF를 해석하는 중 오류가 발생했습니다: {}".format(error))
    text = info.get("text") or ""
    if not text.strip():
        if info.get("method") == "ocr":
            raise InputError("pdf_no_text", "OCR로도 PDF 텍스트를 읽지 못했습니다.")
        if not allow_ocr:
            raise InputError("ocr_unavailable", "텍스트가 없는 PDF입니다. OCR 옵션을 켜 주세요.")
        raise InputError("ocr_unavailable", "스캔 이미지 PDF입니다. OCR 엔진(Tesseract)이 필요합니다.")
    text, truncated = _truncate(_clean_text(text))
    total_pages = int(info.get("pages") or 0)
    text_pages = info.get("text_pages")
    if text_pages is None:
        text_pages = min(total_pages, engine.MAX_PDF_PAGES)
    text_pages = int(text_pages or 0)
    ocr_pages = int(info.get("ocr_pages") or 0)

    # 사전 확인과 실제 추출 결과가 다를 때도 잘라서 처리하지 않고 차단한다.
    if info.get("method") == "text":
        if len(raw) > engine.MAX_PDF_BYTES:
            error = engine.pdf_size_error(True, len(raw))
            raise InputError(error.code, error.message)
        if total_pages > engine.MAX_PDF_PAGES:
            error = engine.pdf_limit_error(True, total_pages)
            raise InputError(error.code, error.message)
    if info.get("method") == "ocr":
        if len(raw) > engine.MAX_SCAN_BYTES:
            error = engine.pdf_size_error(False, len(raw))
            raise InputError(error.code, error.message)
        if total_pages > engine.MAX_OCR_PAGES:
            error = engine.pdf_limit_error(False, total_pages)
            raise InputError(error.code, error.message)

    warnings = []
    if total_pages > text_pages:
        warnings.append(
            "PDF 전체 {}쪽 중 앞 {}쪽만 사용했습니다.".format(total_pages, text_pages))
    if info.get("method") == "ocr":
        warnings.append("스캔 PDF를 OCR로 읽었습니다. 인식 오류가 있을 수 있습니다.")
        if total_pages > ocr_pages:
            warnings.append(
                "스캔 PDF 전체 {}쪽 중 OCR은 {}쪽까지만 처리했습니다.".format(
                    total_pages, ocr_pages))
    if truncated:
        warnings.append("PDF 텍스트가 길어 앞 200,000자만 사용했습니다.")
    return {
        "text": text, "title": "", "method": info.get("method", "text"),
        "pages": total_pages, "text_pages": text_pages, "ocr_pages": ocr_pages,
        "page_truncated": bool(total_pages > text_pages or (
            info.get("method") == "ocr" and total_pages > ocr_pages)),
        "chars": len(text), "truncated": truncated, "warnings": warnings,
    }


_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp")
_TEXT_EXTS = (".txt", ".csv", ".md", ".json", ".xml", ".rtf", ".log", ".tsv")
_UNSUPPORTED_CONVERT = (".hwp", ".hwpx", ".doc", ".xls", ".ppt", ".pptx", ".zip")


def extract_any(raw, filename="", content_type="", allow_ocr=True):
    """파일 바이트 → {text, title, method, chars, truncated, warnings, ...}."""
    job_control.raise_if_cancelled()
    name = (filename or "").lower()
    ctype = (content_type or "").lower()

    if name.endswith(".pdf") or raw[:4] == b"%PDF":
        return extract_pdf_bytes(raw, allow_ocr=allow_ocr)
    if name.endswith((".html", ".htm")) or "text/html" in ctype:
        return extract_html_bytes(raw)
    if name.endswith(".docx") or "wordprocessingml" in ctype:
        return extract_docx_bytes(raw)
    if name.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in ctype:
        return extract_xlsx_bytes(raw)
    if name.endswith(_IMAGE_EXTS) or ctype.startswith("image/"):
        return extract_image_bytes(raw, allow_ocr=allow_ocr)
    if name.endswith(_TEXT_EXTS) or ctype.startswith("text/") or ctype in (
            "application/csv", "application/json", "application/xml"):
        text = _clean_text(decode_text(raw))
        if not text:
            raise InputError("no_text", "파일에서 텍스트를 찾지 못했습니다.")
        text, truncated = _truncate(text)
        return {
            "text": text, "title": "", "method": "text", "chars": len(text),
            "truncated": truncated,
            "warnings": ["파일이 길어 앞 200,000자만 사용했습니다."] if truncated else [],
        }
    if raw[:2] == b"PK" and (not name or ctype in (
            "", "application/octet-stream", "application/zip")):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as book:
                names = set(book.namelist())
            if "word/document.xml" in names:
                return extract_docx_bytes(raw)
            if "xl/workbook.xml" in names:
                return extract_xlsx_bytes(raw)
        except Exception:
            pass
    if name.endswith(_UNSUPPORTED_CONVERT):
        raise InputError(
            "unsupported_type",
            "{} 형식은 직접 지원하지 않습니다. PDF 또는 TXT로 변환해 주세요.".format(
                os.path.splitext(name)[1].upper()))
    if not name:
        text = _clean_text(decode_text(raw))
        if text and "\x00" not in text:
            text, truncated = _truncate(text)
            return {
                "text": text, "title": "", "method": "text", "chars": len(text),
                "truncated": truncated,
                "warnings": ["파일이 길어 앞 200,000자만 사용했습니다."] if truncated else [],
            }
    raise InputError(
        "unsupported_type",
        "지원하지 않는 형식입니다. TXT·CSV·MD·PDF·HTML·DOCX·XLSX·이미지를 올려주세요.")
