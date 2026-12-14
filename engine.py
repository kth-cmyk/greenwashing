# -*- coding: utf-8 -*-
"""
engine.py — 카탈로그 텍스트 → 광고 주장 추출 → DB(greenwashing.db) 대조 → 판정

- 한·영 이중 언어 주장 사전 (띄어쓰기 무시, PDF 이중문자 복원)
- 제품 식별: 카탈로그 단어로 DB 제품명 검색 (긴 일치 우선 + 최소 일치도)
- 판정: 확인(공식 인증 확인) / 주의(근거 미비·만료) / 경고(근거 없음)
"""

import io
import json
import os
import re
import shutil
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    KST = ZoneInfo("Asia/Seoul")
except Exception:  # tzdata가 없는 환경 (Windows 기본 Python, slim 컨테이너 등)
    KST = timezone(timedelta(hours=9), "KST")

import ingest_config as cfg
import job_control
import ocr_runner
import taxonomy

DB_PATH = "greenwashing.db"
MATCH_THRESHOLD = 0.55   # 이 미만은 제품 일치로 인정하지 않고 '부분 일치 후보'로만 안내

# PDF 처리 한도 — NAS J1900/8GB 실측(2026-12-08, 2분 예산) 기준.
# 텍스트 40쪽 77.9초 → 60쪽 약 100초, 스캔 OCR 200dpi 6쪽 97.1초 / 7쪽 126.6초.
# OCR 렌더링은 400dpi를 쓴다: 200dpi에서는 한글 음절이 뭉개져 오류가 많고
# (실측 CER 0.263 → 400dpi 0.188), NAS에서도 시간 증가는 약 13%뿐이다.
# 스캔 쪽수는 30쪽까지 허용한다(24쪽 카탈로그 전체 처리). 수분이 걸릴 수 있어 취소 버튼을 쓴다.
MAX_PDF_PAGES = 60
MAX_OCR_PAGES = 30
OCR_DPI = 400
MAX_OCR_EDGE_PX = 4800   # 일반 A4(400dpi≈4678px)는 그대로 유지, 포스터급 초대형 캔버스만 안전 축소
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_SCAN_BYTES = 30 * 1024 * 1024


def ocr_workers():
    """동시에 돌릴 OCR 페이지 수. 기본 2, 환경변수로 조정 (1~4)."""
    try:
        value = int(os.environ.get("GREENWASH_OCR_WORKERS", "2"))
    except (TypeError, ValueError):
        value = 2
    return max(1, min(4, value))


def _token_priority(token):
    """제품 후보 토큰 정렬 기준: 한글 우선, 숫자 비중 높은 코드는 뒤로."""
    cleaned = clean(token)
    digit_ratio = sum(ch.isdigit() for ch in cleaned) / max(1, len(cleaned))
    has_korean = any("\uac00" <= ch <= "\ud7a3" for ch in token)
    return (0 if has_korean else 1,
            1 if digit_ratio > 0.5 else 0,
            -len(cleaned))


class PdfLimitError(Exception):
    """업로드 PDF가 처리 한도를 넘었을 때 input_readers가 InputError로 변환한다."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def pdf_limit_error(is_text, total_pages):
    """쪽수 제한 초과 오류를 만든다. 텍스트/스캔에 따라 안내가 다르다."""
    if is_text:
        return PdfLimitError(
            "pdf_too_many_pages",
            "텍스트 PDF는 최대 {}쪽까지 업로드할 수 있습니다. 이 파일은 {}쪽입니다.".format(
                MAX_PDF_PAGES, total_pages))
    return PdfLimitError(
        "scan_pdf_too_many_pages",
        "스캔 PDF는 OCR 기준 최대 {}쪽까지 업로드할 수 있습니다. 이 파일은 {}쪽입니다.".format(
            MAX_OCR_PAGES, total_pages))


def pdf_size_error(is_text, size_bytes):
    """PDF 용량 제한 초과 오류. is_text=False일 때만 스캔 전용 안내를 쓴다."""
    mb = size_bytes / 1048576.0
    if is_text is False:
        return PdfLimitError(
            "scan_pdf_too_large",
            "스캔 PDF는 OCR 기준 최대 {}MB까지 업로드할 수 있습니다. 이 파일은 {:.1f}MB입니다.".format(
                MAX_SCAN_BYTES // 1048576, mb))
    return PdfLimitError(
        "pdf_too_large",
        "PDF는 최대 {}MB까지 업로드할 수 있습니다. 이 파일은 {:.1f}MB입니다.".format(
            MAX_PDF_BYTES // 1048576, mb))


def check_pdf_limits(data):
    """처리 전에 용량과 텍스트/스캔 유형을 빠르게 확인한다.

    - 용량 초과는 차단한다 (텍스트 50MB / 스캔 30MB).
    - 쪽수 초과는 차단하지 않고 앞부분만 분석한다 (호출부가 부분 분석을 경고).
    손상된 PDF는 여기서 막지 않고 기존 extract_pdf의 오류 안내로 넘긴다.
    """
    size = len(data)
    if size > MAX_PDF_BYTES:
        raise pdf_size_error(None, size)

    try:
        import pymupdf
    except ImportError:
        return

    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return
    try:
        total = len(doc)
        if total <= MAX_OCR_PAGES and size <= MAX_SCAN_BYTES:
            return  # 스캔 기준으로도 쪽수·용량이 모두 여유 있다

        # 앞/중간/뒤 페이지를 고르게 샘플링해 텍스트 레이어 유무를 판단한다.
        # 한 장짜리 표지에 텍스트가 있어도 스캔 PDF로 판정하도록 과반수 기준을 쓴다.
        indexes = sorted({0, total // 4, total // 2, (total * 3) // 4, total - 1})
        samples = 0
        text_pages = 0
        for index in indexes:
            try:
                if len(doc[index].get_text("text") or "") >= 20:
                    text_pages += 1
                samples += 1
            except Exception:
                pass
        is_text = samples > 0 and text_pages * 2 > samples

        if not is_text and size > MAX_SCAN_BYTES:
            raise pdf_size_error(False, size)
    finally:
        doc.close()


# 주장 사전: (정규식, 주장 이름, 필요한 공식 근거) — 한국어 + 영어 동시 지원
CLAIM_RULES = [
    (r"무해|무독|해롭지않|인체에안전|유해물질저감|저방출|저독성|환경호르몬|아토피|알러지|NON-?TOXIC|HARMLESS|NON-?HAZARDOUS|LOW-?EMISSION|LOW-?TOXIC",
     "유해물질 무해 주장", "유해물질 안전성 확인"),
    (r"VOCS?|TVOC|LOW-?VOC|ZERO-?VOC",
     "VOC(휘발성유기화합물) 저감 주장", "VOC 배출량 시험/인증"),
    (r"라돈|RADON",
     "라돈 차단/저감 주장", "라돈 저감 시험성적서"),
    (r"포름알데히드|FORMALDEHYDE|HCHO",
     "포름알데히드 저감 주장", "포름알데히드 시험성적서"),
    (r"새집증후군|SICKHOUSE",
     "새집증후군 저감 주장", "실내공기질 시험성적서"),
    (r"공기질개선|실내공기질|INDOORAIRQUALITY|AIRPURIF",
     "공기질 개선 주장", "공기질 개선 시험성적서"),
    (r"저탄소|탄소저감|탄소중립|환경성적표지|환경성적|온실가스감축|온실가스저감|LOW-?CARBON|CARBONFOOTPRINT|CARBONNEUTRAL|GHG|GREENHOUSEGAS|EPD(?!M)|ENVIRONMENTALPRODUCTDECLARATION",
     "저탄소 제품 주장", "환경성적표지 인증"),
    (r"GR인증|우수재활용|GR마크",
     "GR(우수재활용) 인증 주장", "GR 인증번호"),
    (r"HB마크|HB-?MARK|HB인증|HBCERTIFICATION|친환경건축자재단체표준",
     "HB마크 인증 주장", "HB마크 인증정보"),
    (r"녹색건축인증|G-?SEED|GREENBUILDINGCERTIFICATION",
     "녹색건축인증 주장", "녹색건축인증(G-SEED) 정보"),
    (r"환경표지|환경마크|ECO-?LABEL|ENVIRONMENTALLABEL",
     "환경표지 인증 주장", "환경표지 인증"),
    (r"친환경|ECO-?FRIENDLY|GREENPRODUCT|ENVIRONMENTALLYFRIENDLY|WATER-?BASED?",
     "포괄적 친환경 주장", "환경표지/GR 인증"),
    (r"항균|항곰팡이|항바이러스|ANTIBACTERIAL|ANTI-?BACTERIAL|ANTIMOLD|ANTI-?MOLD|MOLD(?!ING|ED)|MILDEW|MOULD(?!ING|ED)|FUNGUS|ANTIFUNGAL|ANTIVIRAL|ANTI-?VIRAL",
     "항균·항곰팡이 주장", "항균·항곰팡이 시험성적서"),
    (r"재활용|재생원료|재생소재|리사이클|자원순환|순환경제|RECYCLED|RECYCLABLE|POST-?CONSUMER|CIRCULARECONOMY",
     "재활용 원료 사용 주장", "재활용 인증(GR)"),
    (r"에너지절감|에너지효율|고효율|에너지성능|제로에너지|NZEB|ZEROENERGY|PASSIVEHOUSE|ENERGY-?SAVING|ENERGY-?EFFICIENT",
     "에너지 절감·고효율 주장", "에너지효율등급 또는 에너지 절감 시험성적서"),
    (r"절수|물절약|WATER-?SAVING",
     "물 절약·절수 주장", "절수 성능 시험성적서"),
]

LANGUAGE_LABEL = {"ko": "한국어", "en": "English", "mixed": "한영 혼합", "unknown": "판별불가"}


# ---------------------------------------------------------------------------
# 정규화 / 언어 판별 / PDF 텍스트
# ---------------------------------------------------------------------------

def clean(s):
    """비교용: 공백과 구두점 제거 + 대문자. DB의 name_match와 같은 규칙."""
    text = re.sub(r"\s+", "", str(s)).upper()
    return "".join(ch for ch in text if ch.isalnum())


def repair_doubled(text):
    """PDF에서 볼드 텍스트가 2중으로 추출된 것을 복원한다 (SSUUPPRROO → SUPRO).

    PDF의 인쇄용 폰트가 겹쳐 찍혀 모든 글자가 두 번 나오는 경우가 있어,
    토큰 전체가 짝수 길이의 2중 반복이면 절반으로 줄인다. 줄바꿈은 보존한다.
    """
    fixed_lines = []
    for line in str(text).splitlines():
        fixed = []
        for tok in line.split():
            if len(tok) >= 6 and len(tok) % 2 == 0 and tok[0::2] == tok[1::2]:
                half = tok[0::2]
                if any(ch.isalpha() for ch in half) and not half.isdigit():
                    fixed.append(half)
                    continue
            fixed.append(tok)
        fixed_lines.append(" ".join(fixed))
    return "\n".join(fixed_lines)


def detect_language(text):
    """텍스트 언어 판별 (한글/라틴 문자 비율)."""
    hangul = sum(1 for ch in str(text) if "가" <= ch <= "힣")
    latin = sum(1 for ch in str(text) if ch.isascii() and ch.isalpha())
    if hangul + latin == 0:
        return "unknown"
    if hangul == 0:
        return "en"
    if latin == 0:
        return "ko"
    ratio = hangul / (hangul + latin)
    if ratio >= 0.30:
        return "ko"
    if ratio <= 0.05:
        return "en"
    return "mixed"


def extract_pdf(data, max_pages=MAX_PDF_PAGES, ocr_max_pages=MAX_OCR_PAGES,
                dpi=OCR_DPI, allow_ocr=True):
    """PDF 바이트 → {text, method, pages, text_pages, ocr_pages}.

    1) PyMuPDF(sort=True)로 빠르게 텍스트 레이어 추출 (미설치·실패 시 pdfplumber 폴백)
    2) 추출 결과가 사실상 없으면 스캔 이미지 PDF로 판정 → OCR 시도
       - Tesseract + pytesseract 필요 (kor+eng). 없으면 method="none"
    """
    pages = []
    total = 0
    used_mupdf = False
    try:
        import pymupdf
        doc = pymupdf.open(stream=data, filetype="pdf")
        try:
            total = len(doc)
            for i in range(min(total, max_pages)):
                job_control.raise_if_cancelled()
                pages.append(doc[i].get_text("text", sort=True) or "")
            used_mupdf = True
        finally:
            doc.close()
    except job_control.Cancelled:
        raise
    except Exception:
        used_mupdf = False

    if not used_mupdf:
        import pdfplumber
        pages = []
        total = 0
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            total = len(pdf.pages)
            for i, page in enumerate(pdf.pages):
                job_control.raise_if_cancelled()
                if i >= max_pages:
                    break
                pages.append(page.extract_text() or "")
    text = "\n".join(pages)
    text_pages = min(total, max_pages)

    cid_matches = re.findall(r"\(cid:\d+\)", text)
    cid_char_len = sum(len(m) for m in cid_matches)
    readable_text = re.sub(r"\(cid:\d+\)", "", text) if cid_matches else text
    cid_ratio = cid_char_len / max(len(text), 1)
    text_per_page = len(readable_text.strip()) / max(len(pages), 1)
    if (text_per_page >= 20 and cid_ratio < 0.25) or not allow_ocr:
        clean_pages = [repair_doubled(p) for p in pages]
        ocr_used = 0
        # 혼합 PDF(예: 1~2쪽은 스캔 인증서 이미지, 3쪽부터는 텍스트 시험결과서)는
        # 앞쪽 1~2쪽의 빈 이미지만 부분 OCR해 인증번호·제품명 누락을 막는다.
        if allow_ocr and len(data) <= MAX_SCAN_BYTES:
            empty_head = [
                idx for idx in range(min(2, len(clean_pages)))
                if len(clean_pages[idx].strip()) < 15
            ]
            if empty_head:
                head_ocr = _ocr_pdf_pages(data, empty_head, dpi)
                if head_ocr:
                    for idx, ocr_txt in zip(empty_head, head_ocr):
                        if ocr_txt and ocr_txt.strip():
                            clean_pages[idx] = repair_doubled(ocr_txt)
                            ocr_used += 1
        return {"text": "\n".join(clean_pages), "method": "text", "pages": total,
                "text_pages": text_pages, "ocr_pages": ocr_used, "page_texts": clean_pages}

    # 스캔 이미지 PDF → OCR 시도 (엔진 미설치 시 method="none")
    job_control.raise_if_cancelled()
    ocr_parts = _ocr_pdf_bytes(data, text_pages, ocr_max_pages, dpi)
    if not ocr_parts or not "".join(ocr_parts).strip():
        return {"text": text, "method": "none", "pages": total,
                "text_pages": text_pages, "ocr_pages": 0, "page_texts": pages}
    ocr_text = repair_doubled("\n".join(ocr_parts))
    return {"text": ocr_text, "method": "ocr", "pages": total,
            "text_pages": text_pages,
            "ocr_pages": min(total, max_pages, ocr_max_pages),
            "page_texts": ocr_parts}


def _ocr_pdf_pages(data, page_indices, dpi):
    """지정된 페이지 번호(0-based)만 그레이스케일 OCR한다. 혼합 PDF의 이미지 표지/인증서용."""
    if not page_indices:
        return []
    try:
        import pymupdf
    except ImportError:
        return None
    local_tessdata = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tessdata")
    job_id = job_control.current_job()
    doc = pymupdf.open(stream=data, filetype="pdf")
    parts = []
    try:
        for page_idx in page_indices:
            job_control.raise_if_cancelled(job_id)
            if page_idx < 0 or page_idx >= len(doc):
                parts.append("")
                continue
            page = doc[page_idx]
            rect = page.rect
            longest = max(float(rect.width), float(rect.height), 1.0)
            scale = min(dpi / 72.0, float(MAX_OCR_EDGE_PX) / longest)
            pix = page.get_pixmap(
                matrix=pymupdf.Matrix(scale, scale),
                colorspace=pymupdf.csGRAY,
            )
            image = pix.tobytes("png")
            try:
                parts.append(ocr_runner.run(image, local_tessdata, 0.15, job_id))
            except ocr_runner.OcrUnavailable:
                return None
            except job_control.Cancelled:
                raise
            except Exception:
                parts.append("")
        return parts
    finally:
        doc.close()


def _ocr_pdf_bytes(data, sample_pages, ocr_max_pages, dpi):
    """PyMuPDF 그레이스케일 스트리밍 렌더 + Tesseract 병렬 OCR. 엔진/패키지 미설치 시 None.

    30쪽을 한 번에 PNG로 쌓지 않고 워커가 1쪽씩 그레이스케일로 렌더링해 즉시 OCR 후 해제한다.
    결과 순서는 페이지 순서대로 유지한다. 작업 큐 자체는 1건만 처리한다.
    """
    try:
        import pymupdf
    except ImportError:
        return None

    import threading

    # 프로젝트 tessdata/ 에 한글 학습 데이터가 있으면 우선 사용
    local_tessdata = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tessdata")
    job_id = job_control.current_job()

    doc = pymupdf.open(stream=data, filetype="pdf")
    render_lock = threading.Lock()
    done_pages = [0]
    try:
        count = min(len(doc), ocr_max_pages, sample_pages or ocr_max_pages)
        if count <= 0:
            return []
        job_control.set_progress(
            job_id, "ocr", 0, count,
            "스캔 PDF {}쪽 OCR을 시작합니다.".format(count))

        def _render_and_ocr(page_idx):
            job_control.raise_if_cancelled(job_id)
            with render_lock:
                job_control.raise_if_cancelled(job_id)
                page = doc[page_idx]
                rect = page.rect
                longest = max(float(rect.width), float(rect.height), 1.0)
                scale = min(dpi / 72.0, float(MAX_OCR_EDGE_PX) / longest)
                pix = page.get_pixmap(
                    matrix=pymupdf.Matrix(scale, scale),
                    colorspace=pymupdf.csGRAY,
                )
                image = pix.tobytes("png")
            text_out = ocr_runner.run(image, local_tessdata, 0.15, job_id)
            with render_lock:
                done_pages[0] += 1
                done_now = done_pages[0]
            job_control.set_progress(
                job_id, "ocr", done_now, count,
                "스캔 PDF OCR 진행 중 ({} / {}쪽)".format(done_now, count))
            return text_out

        workers = ocr_workers()
        if workers <= 1 or count <= 1:
            parts = []
            for i in range(count):
                job_control.raise_if_cancelled(job_id)
                try:
                    parts.append(_render_and_ocr(i))
                except ocr_runner.OcrUnavailable:
                    return None
                except job_control.Cancelled:
                    raise
                except Exception:
                    return None
                job_control.raise_if_cancelled(job_id)
            return parts

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ocr") as executor:
            futures = []
            try:
                for i in range(count):
                    job_control.raise_if_cancelled(job_id)
                    futures.append(executor.submit(_render_and_ocr, i))
                parts = []
                for future in futures:
                    parts.append(future.result())
            except ocr_runner.OcrUnavailable:
                for future in futures:
                    future.cancel()
                return None
            except job_control.Cancelled:
                for future in futures:
                    future.cancel()
                raise
            except Exception:
                for future in futures:
                    future.cancel()
                return None
        job_control.raise_if_cancelled(job_id)
        return parts
    finally:
        doc.close()


def extract_pdf_text(data, max_pages=MAX_PDF_PAGES):
    """하위 호환 래퍼 — 문자열만 필요할 때."""
    return extract_pdf(data, max_pages=max_pages)["text"]



def now():
    """한국 시간(KST) 기준 현재 시각."""
    return datetime.now(KST)


def today():
    """인증 유효기간 판정에 쓰는 한국 시간 기준 날짜."""
    return now().date().isoformat()


# ---------------------------------------------------------------------------
# DB 조회
# ---------------------------------------------------------------------------

class DB:
    def __init__(self, path=DB_PATH):
        self.db_path = path
        self.con = sqlite3.connect(path, timeout=60)
        self.con.row_factory = sqlite3.Row
        self._company_index = None

    def _get_company_index(self):
        """DB 내 전체 업체명(원본 company + company_match)을 4가지 일반화 규칙용으로 색인한다."""
        if self._company_index is not None:
            return self._company_index
        cache_key = None
        if isinstance(self.db_path, str) and self.db_path != ":memory:":
            try:
                st = os.stat(self.db_path)
                cache_key = (os.path.abspath(self.db_path), st.st_mtime_ns, st.st_size)
                cached = _COMPANY_INDEX_CACHE.get(cache_key)
                if cached is not None:
                    self._company_index = cached
                    return cached
            except OSError:
                cache_key = None
        valid_cms = set()
        long_cores = {}    # len >= 4 (또는 비범용 3자) 핵심어 -> set(company_match)
        short_cores = {}   # 2자 또는 범용 3자 핵심어 (법인 표기 동반 시 매칭) -> set(company_match)
        paren_en = {}      # 괄호 영문명 -> set(company_match)
        cm_to_core = {}
        try:
            rows = self.con.execute(
                "SELECT DISTINCT company, company_match FROM products "
                "WHERE company_match IS NOT NULL AND company_match != ''"
            ).fetchall()
        except Exception:
            rows = []

        for row in rows:
            comp = row[0] or ""
            cm = clean(row[1] or "")
            if not cm:
                continue
            valid_cms.add(cm)
            core = _normalize_company_core(comp) or _normalize_company_core(cm)
            if not core:
                continue
            cm_to_core[cm] = core
            # 규칙 1: 법인 표기·공장명 제거 핵심어 색인 (산업 접미사 제거 어근 포함)
            core_forms = [core]
            for suf in ("공업", "산업", "기업", "건재", "건설", "소재"):
                if core.endswith(suf) and len(core) - len(suf) >= 4:
                    core_forms.append(core[:-len(suf)])
            for cf in core_forms:
                if cf in _GENERIC_SHORT_CORES:
                    short_cores.setdefault(cf, set()).add(cm)
                elif len(cf) >= 3:
                    long_cores.setdefault(cf, set()).add(cm)
                elif len(cf) >= 2:
                    short_cores.setdefault(cf, set()).add(cm)
            # 규칙 2: DB 괄호 영문명 자동 분리 색인 (예: 크나우프석고보드(KNAUF GYPSUM) -> KNAUF)
            for en_tok in _extract_parenthetical_en(comp):
                paren_en.setdefault(en_tok, set()).add(cm)

        index = {
            "valid_cms": valid_cms,
            "long_cores": long_cores,
            "short_cores": short_cores,
            "paren_en": paren_en,
            "cm_to_core": cm_to_core,
        }
        self._company_index = index
        if cache_key is not None:
            _COMPANY_INDEX_CACHE[cache_key] = index
        return index

    def company_key(self, value):
        """법인 표기와 공장 접미사를 비교하기 위한 업체 키."""
        core = _normalize_company_core(value)
        if core and not core.startswith("주"):
            return core
        key = clean(value)
        for prefix in ("주식회사", "유한회사", "주"):
            if key.startswith(prefix) and len(key) > len(prefix) + 1:
                key = key[len(prefix):]
                break
        return key

    def same_company_family(self, left, right):
        left_key = self.company_key(left)
        right_key = self.company_key(right)
        if not left_key or not right_key:
            return False
        return left_key.startswith(right_key) or right_key.startswith(left_key)

    def company_roots(self, products):
        """같은 제품명 후보를 법인 단위로 묶는다. 공장 표기가 붙어도 한 업체로 본다."""
        keys = []
        for product in products:
            key = self.company_key(product.get("company_match"))
            if key and key not in keys:
                keys.append(key)
        roots = []
        for key in keys:
            if any(key != other and key.startswith(other) for other in keys):
                continue
            roots.append(key)
        return roots

    def _g2b_hits(self, product, flat):
        raw = product.get("g2b_ids")
        if not raw:
            return 0
        try:
            ids = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return 0
        if not isinstance(ids, list):
            return 0
        hits = 0
        for gid in ids:
            s = str(gid).strip()
            if len(s) == 8 and s.isdigit() and s in flat:
                hits += 1
        return hits

    def _candidate_score(self, product, flat, token, company_ctx=None):
        """제품명, 업체명, 모델명을 함께 보고 일치도를 계산한다."""
        name_m = clean(product.get("name_match") or "")
        if not name_m:
            return 0, [], False
        name_len = len(name_m)
        reasons = []
        context = False

        if name_len >= 4 and name_m in flat:
            score = 1.0
            reasons.append("제품명 전체 일치")
        elif token and token in name_m:
            # 순수 숫자 토큰(예: '1000', '18602')만으로 일부 일치하는 오매칭을 막는다.
            if token.isdigit() and len(token) < 6:
                return 0, [], False
            ratio = len(token) / max(name_len, 1)
            score = min(0.86, max(0.34, ratio * 0.95))
            reasons.append("제품명 일부 일치")
        else:
            return 0, [], False

        company_m = clean(product.get("company_match") or "")
        if _company_matches_flat(company_m, flat, company_ctx=company_ctx, company_raw=product.get("company")):
            score = min(1.0, score + 0.18)
            context = True
            reasons.append("업체명 일치")

        model_m = clean(product.get("model") or "")
        if len(model_m) >= 2 and model_m in flat:
            score = min(1.0, score + 0.10)
            context = True
            reasons.append("모델명 일치")

        spec_m = clean(product.get("spec") or "")
        if len(spec_m) >= 3 and spec_m in flat:
            score = min(1.0, score + 0.08)
            reasons.append("규격 일치")

        g2b_hits = self._g2b_hits(product, flat)
        if g2b_hits >= 2 or (g2b_hits >= 1 and "업체명 일치" in reasons):
            score = min(1.0, score + 0.20)
            context = True
            reasons.append("나라장터 식별번호 일치")

        if name_m.isdigit() and "업체명 일치" not in reasons and "나라장터 식별번호 일치" not in reasons:
            score = min(score, 0.40)
            reasons.append("숫자 제품명, 업체 확인 필요")
        elif name_m.isascii() and name_len <= 5 and not context:
            score = min(score, 0.50)
            reasons.append("짧은 영문 코드, 업체 확인 필요")
        elif name_len <= 3 and not context:
            score = min(score, 0.42)
            reasons.append("짧은 제품명, 업체/모델 확인 필요")
        elif name_len <= 4 and not context and score < 0.99:
            score = min(score, 0.50)
            reasons.append("짧은 제품명, 추가 단서 필요")

        return score, reasons, context

    def find_product(self, text, threshold=MATCH_THRESHOLD):
        """카탈로그 텍스트에서 제품을 식별한다.

        제품명 전체 일치, 업체명/모델명 일치, 짧은 이름의 모호성을 함께 본다.
        동일 제품명이 여러 업체에 있으면 업체 단서가 없는 한 임의로 고르지 않는다.
        """
        flat = clean(text)
        tokens = re.findall(r"[가-힣A-Za-z0-9]{2,}", text)
        tokens = sorted(set(tokens), key=len, reverse=True)
        claim_words = {
            "친환경", "환경표지", "환경성적표지", "저탄소", "탄소중립", "HB마크",
            "GR인증", "VOC", "라돈", "포름알데히드", "항균", "항곰팡이",
            "재활용", "방수", "단열", "흡음", "차음", "난연", "내구",
        }
        useful = [t for t in tokens if clean(t) not in claim_words]
        if not useful:
            useful = tokens

        # 규격·숫자 코드 토큰이 앞을 채우면 실제 제품명 토큰이 후보에서 밀려난다.
        useful.sort(key=_token_priority)

        candidate_map = {}
        candidate_order = []

        def collect(rows, token):
            for r in rows:
                pid = r["id"]
                if pid not in candidate_map:
                    candidate_map[pid] = {"product": dict(r), "tokens": []}
                    candidate_order.append(pid)
                if token not in candidate_map[pid]["tokens"]:
                    candidate_map[pid]["tokens"].append(token)

        # 0) 문서 앞부분(제목·개요)의 토큰·구문은 인덱스(name_match = ?)로 즉시 정확 조회한다.
        #    토큰 길이 정렬·LIMIT 30 때문에 본 제품명(예: 숲으로올인원)이 밀리는 문제를 방지한다.
        head_words = re.findall(r"[가-힣A-Za-z0-9]{2,}", text[:1500])
        head_queries = []
        seen_hq = set()
        for w in head_words[:40]:
            cw = clean(w)
            if len(cw) >= 3 and not cw.isdigit() and cw not in claim_words and cw not in seen_hq:
                seen_hq.add(cw)
                head_queries.append((cw, w))
        for sz in (2, 3):
            for st in range(min(30, max(0, len(head_words) - sz + 1))):
                ph = clean("".join(head_words[st:st + sz]))
                if 4 <= len(ph) <= 30 and not ph.isdigit() and ph not in seen_hq:
                    seen_hq.add(ph)
                    head_queries.append((ph, ph))
        for cq, raw_tok in head_queries[:80]:
            rows = self.con.execute(
                "SELECT * FROM products WHERE name_match = ? LIMIT 50",
                (cq,)).fetchall()
            if rows:
                collect(rows, raw_tok)

        # 1) 문서에 업체명(한글·법인표기·괄호영문·이니셜·사업자번호·수집 영문사전)이 있으면
        #    LIMIT 30으로 자르지 않고 해당 업체의 전체 제품 중 문서와 겹치는 행을 모두 후보에 넣는다.
        seeded_before = set(candidate_map)
        company_ctx = _build_text_company_context(self, text)
        doc_companies = company_ctx["doc_companies"]
        doc_clean_tokens = {
            clean(tok) for tok in tokens
            if len(clean(tok)) >= 3 and not clean(tok).isdigit()
            and clean(tok) not in claim_words
        }
        if doc_companies:
            comp_list = doc_companies[:25]
            placeholders = ",".join("?" for _ in comp_list)
            comp_rows = self.con.execute(
                "SELECT * FROM products WHERE company_match IN (%s)" % placeholders,
                comp_list).fetchall()
            for r in comp_rows:
                nm = clean(r["name_match"] or "")
                if not nm:
                    continue
                matched_tok = None
                if len(nm) >= 3 and nm in flat:
                    matched_tok = nm
                else:
                    for dt in doc_clean_tokens:
                        if len(dt) >= 3 and dt in nm:
                            matched_tok = dt
                            break
                    if matched_tok is None and self._g2b_hits(dict(r), flat) > 0:
                        matched_tok = r["company_match"] or nm
                if matched_tok is not None:
                    collect([r], matched_tok)
        seeded_new = set(candidate_map) - seeded_before

        # 2) 이미 앞부분 제목 정확 일치 + (업체명 일치 또는 긴 고유 제품명)을 찾았다면
        #    불필요한 60회 전체 LIKE 풀스캔을 건너뛰어 속도를 크게 높인다.
        fast_exact_hit = False
        has_company_candidate = any(
            _company_matches_flat(
                clean(candidate_map[p2]["product"].get("company_match") or ""),
                flat, company_ctx=company_ctx,
                company_raw=candidate_map[p2]["product"].get("company"))
            for p2 in candidate_order
        )
        for pid in candidate_order:
            prod = candidate_map[pid]["product"]
            nm = clean(prod.get("name_match") or "")
            if not nm or len(nm) < 4 or nm not in flat[:1200]:
                continue
            cm = clean(prod.get("company_match") or "")
            comp_ok = _company_matches_flat(
                cm, flat, company_ctx=company_ctx, company_raw=prod.get("company"))
            if comp_ok or (not has_company_candidate and len(nm) >= 5 and nm in flat[:80]):
                fast_exact_hit = True
                break

        if not fast_exact_hit:
            for tok in useful[:60]:
                t = clean(tok)
                if len(t) < 2:
                    continue
                rows = self.con.execute(
                    "SELECT * FROM products WHERE name_match LIKE ? LIMIT 30",
                    ("%" + t + "%",)).fetchall()
                if len(t) <= 5:
                    rows += self.con.execute(
                        "SELECT * FROM products WHERE name_match = ? LIMIT 1000",
                        (t,)).fetchall()
                collect(rows, tok)
                if len(candidate_order) >= 800:
                    break

            # 띄어쓰기로 나뉜 제품명은 2~3개 연속 단어를 묶어 다시 찾는다.
            if len(candidate_order) < 200:
                words = re.findall(r"[가-힣A-Za-z0-9]{2,}", text)
                phrases = []
                for size in (3, 2):
                    for start in range(max(0, len(words) - size + 1)):
                        phrase = clean("".join(words[start:start + size]))
                        if len(phrase) < 4 or phrase in phrases:
                            continue
                        digit_ratio = (
                            sum(ch.isdigit() for ch in phrase) / max(1, len(phrase)))
                        if digit_ratio > 0.5:
                            continue
                        phrases.append(phrase)
                phrases.sort(
                    key=lambda p: (any(s in p for s in _COMPANY_SUFFIXES) or "관" in p[-2:],
                                   len(p)),
                    reverse=True)
                for phrase in phrases[:80]:
                    rows = self.con.execute(
                        "SELECT * FROM products WHERE name_match LIKE ? LIMIT 20",
                        ("%" + phrase + "%",)).fetchall()
                    collect(rows, phrase)

            # 업체명으로도 후보를 찾아, 짧거나 흔한 제품명의 누락을 줄인다.
            company_tokens = sorted(
                {token for token in re.findall(r"[가-힣A-Za-z0-9]{3,}", text)},
                key=lambda t: (0 if any(s in t for s in _COMPANY_SUFFIXES) else 1,
                               _token_priority(t)))[:12]
            for token in company_tokens:
                t = clean(token)
                rows = self.con.execute(
                    "SELECT * FROM products WHERE company_match LIKE ? LIMIT 30",
                    ("%" + t + "%",)).fetchall()
                collect(rows, token)

        scored = []
        for pid in candidate_order:
            entry = candidate_map[pid]
            product = entry["product"]
            company_clean = clean(product.get("company_match") or "")
            name_clean = clean(product.get("name_match") or "")
            g2b_hits = self._g2b_hits(product, flat)
            best_score = 0
            best_reasons = []
            best_context = False
            best_query = ""
            def _score_token(tok):
                t = clean(tok)
                score, reasons, context = self._candidate_score(
                    product, flat, t, company_ctx=company_ctx)
                if score <= 0:
                    return 0, reasons, context
                # 업체명 토큰만으로는 특정 제품을 확정하지 않는다. 제품명 전체가
                # 문서에 있거나 모델명/나라장터 식별번호가 맞는 경우가 아니면 임계값 아래로 낮춘다.
                token_is_company = bool(t) and (
                    t in company_clean or company_clean in t)
                if (token_is_company and name_clean not in flat
                        and "모델명 일치" not in reasons
                        and "나라장터 식별번호 일치" not in reasons):
                    score = min(score, threshold - 0.01)
                return score, reasons, context

            trial_tokens = entry["tokens"][:1]
            first_score = _score_token(trial_tokens[0])[0] if trial_tokens else 0
            # 업체명으로 새로 들어온 후보와 첫 토큰 점수가 0인 후보만
            # 제품명 토큰으로 다시 점수를 매긴다. (동종 변형 선택을 흐리지 않기 위해)
            if pid in seeded_new or first_score == 0:
                extra_tokens = []
                for tok2 in tokens:
                    ct2 = clean(tok2)
                    if len(ct2) >= 4 and ct2 in name_clean and tok2 not in entry["tokens"]:
                        extra_tokens.append(tok2)
                        if len(extra_tokens) >= 3:
                            break
                trial_tokens = entry["tokens"] + extra_tokens
            for tok in trial_tokens:
                score, reasons, context = _score_token(tok)
                if score <= 0:
                    continue
                if score > best_score:
                    best_score = score
                    best_reasons = reasons
                    best_context = context
                    best_query = tok
            if best_score > 0:
                in_title = bool(
                    name_clean and len(name_clean) >= 4
                    and name_clean in flat[:45])
                in_head = bool(
                    name_clean and len(name_clean) >= 3
                    and name_clean in flat[:1200])
                freq = flat.count(name_clean) if len(name_clean) >= 3 else 0
                scored.append({
                    "product": product, "query": best_query,
                    "match_score": best_score,
                    "reasons": best_reasons, "context": best_context,
                    "company_hit": "업체명 일치" in best_reasons,
                    "model_hit": "모델명 일치" in best_reasons,
                    "g2b_hits": g2b_hits,
                    "in_title": in_title,
                    "in_head": in_head,
                    "freq": freq,
                })
        if not scored:
            return None, None

        # 업체명/모델명이 문서에 있고 점수가 임계값 이상인 후보를 이름만 맞는 후보보다 우선한다.
        scored.sort(key=lambda x: (
            bool((x["company_hit"] or x["model_hit"])
                 and x["match_score"] >= threshold),
            x["g2b_hits"] > 0 and x["company_hit"],
            x["match_score"],
            x["in_title"],
            x["in_head"],
            min(x["freq"], 20),
            x["g2b_hits"],
            len(clean(x["product"].get("name_match") or "")),
            x["product"].get("n_sources") or 0,
        ), reverse=True)

        doc_company_scored = [x for x in scored if x["company_hit"]]
        candidate_source = (
            doc_company_scored + [x for x in scored if not x["company_hit"]]
            if doc_company_scored else scored
        )
        candidates = []
        seen_ids = set()
        for item in candidate_source:
            pid = item["product"].get("id")
            if pid in seen_ids:
                continue
            seen_ids.add(pid)
            candidates.append({
                "id": pid,
                "name": item["product"].get("name"),
                "company": item["product"].get("company"),
                "category": item["product"].get("category"),
                "score": round(item["match_score"], 3),
                "company_hit": bool(item["company_hit"]),
                "model_hit": bool(item["model_hit"]),
            })
            if len(candidates) >= 5:
                break

        top = scored[0]

        # 문서에 DB 등록 업체명이 명시돼 있는데, 본문에 한 번도 안 나온 타사 제품으로
        # 자동 확정하지 않는다. (유통 카탈로그처럼 본문에 제조사명이 있으면 company_hit=True라 허용)
        if doc_company_scored and not top["company_hit"] and not top["model_hit"]:
            own_top = doc_company_scored[0]
            if own_top["match_score"] >= threshold:
                top = own_top
            else:
                return None, {
                    "product": own_top["product"], "query": own_top["query"],
                    "match_score": round(own_top["match_score"], 3),
                    "ambiguous": False, "candidate_count": len(doc_company_scored),
                    "candidates": candidates,
                }

        same_name = [
            x for x in scored
            if clean(x["product"].get("name_match") or "") == clean(top["product"].get("name_match") or "")
            and x["match_score"] >= top["match_score"] - 0.01
        ]
        for item in same_name:
            item["cert_count"] = self.con.execute(
                "SELECT COUNT(DISTINCT cert_key) FROM certifications "
                "WHERE product_id = ? AND is_current = 1",
                (item["product"]["id"],)).fetchone()[0]
        same_name.sort(key=lambda x: (
            x["company_hit"], x["model_hit"], x["g2b_hits"], x["cert_count"],
            x["product"].get("n_sources") or 0,
        ), reverse=True)
        top = same_name[0]

        # 같은 업체의 후보 중 인증 정보가 비어 있는 조달행이 먼저 잡혔다면,
        # 같은 업체에서 임계값을 넘고 인증 기록이 있는 후보를 우선한다.
        if (top["company_hit"] and top["match_score"] >= threshold
                and top.get("cert_count", 0) == 0):
            same_company_valid = [
                x for x in scored
                if x["company_hit"]
                and x["match_score"] >= max(threshold, top["match_score"] - 0.15)
                and self.same_company_family(
                    x["product"].get("company"), top["product"].get("company"))
            ]
            for item in same_company_valid:
                if "cert_count" not in item:
                    item["cert_count"] = self.con.execute(
                        "SELECT COUNT(DISTINCT cert_key) FROM certifications "
                        "WHERE product_id = ? AND is_current = 1",
                        (item["product"]["id"],)).fetchone()[0]
            certified_same = [x for x in same_company_valid if x["cert_count"] > 0]
            if certified_same:
                certified_same.sort(key=lambda x: (
                    x["g2b_hits"], x["match_score"], x["cert_count"],
                    x["product"].get("n_sources") or 0,
                ), reverse=True)
                top = certified_same[0]

        companies = self.company_roots([x["product"] for x in same_name])
        has_context = any(x["company_hit"] or x["model_hit"] for x in same_name)
        if len(companies) > 1 and not has_context:
            return None, {
                "product": top["product"], "query": top["query"],
                "match_score": round(top["match_score"], 3),
                "ambiguous": True, "candidate_count": len(companies),
                "candidates": candidates,
            }

        best = {
            "product": top["product"], "query": top["query"],
            "match_score": round(top["match_score"], 3),
            "ambiguous": False, "reasons": top["reasons"],
            "candidates": candidates,
        }
        if best["match_score"] >= threshold:
            return best, None
        return None, {
            "product": top["product"], "query": top["query"],
            "match_score": best["match_score"], "ambiguous": False,
            "candidate_count": len(companies),
            "candidates": candidates,
        }

    def product_certs(self, pid):
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM certifications WHERE product_id = ? AND is_current = 1",
            (pid,))]

    def related_certs(self, product):
        """같은 제품명 또는 같은 나라장터 물품식별번호(G2B)를 공유하는 동일 법인 레코드에서 인증을 함께 모은다."""
        name_m = product.get("name_match")
        certs = []
        seen_pids = {product["id"]}
        if name_m:
            rows = self.con.execute(
                "SELECT id, company_match FROM products WHERE name_match = ? AND id != ?",
                (name_m, product["id"])).fetchall()
            for row in rows:
                if self.same_company_family(product.get("company_match"), row["company_match"]):
                    certs.extend(self.product_certs(row["id"]))
                    seen_pids.add(row["id"])
        raw_g2b = product.get("g2b_ids") or ""
        if raw_g2b and raw_g2b not in ("[]", ""):
            try:
                my_g2b = {str(x).strip() for x in json.loads(raw_g2b) if str(x).strip()}
            except Exception:
                my_g2b = set()
            comp_m = product.get("company_match")
            if my_g2b and comp_m:
                rows = self.con.execute(
                    "SELECT id, g2b_ids FROM products "
                    "WHERE company_match = ? AND id != ? "
                    "AND g2b_ids IS NOT NULL AND g2b_ids <> '' AND g2b_ids <> '[]'",
                    (comp_m, product["id"])).fetchall()
                for row in rows:
                    if row["id"] in seen_pids:
                        continue
                    try:
                        other_g2b = {str(x).strip() for x in json.loads(row["g2b_ids"]) if str(x).strip()}
                    except Exception:
                        continue
                    if my_g2b & other_g2b:
                        certs.extend(self.product_certs(row["id"]))
                        seen_pids.add(row["id"])
        return certs

    def product_prices(self, pid):
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM prices WHERE product_id = ? LIMIT 10", (pid,))]

    def product_carbon(self, pid):
        return [dict(r) for r in self.con.execute(
            "SELECT * FROM carbon WHERE product_id = ? LIMIT 10", (pid,))]

    def find_by_cert_no(self, cert_no):
        """인증번호로 제품 검색. 접두사, 하이픈, '호'를 모두 흡수한다."""
        values = cfg.lookup_values(cert_no)
        if not values:
            return None
        marks = ",".join("?" for _ in values)
        rows = self.con.execute(
            "SELECT p.* FROM products p JOIN certifications c ON c.product_id = p.id "
            "WHERE c.cert_match IN ({}) AND c.is_current = 1 "
            "ORDER BY c.is_active DESC, c.cert_end DESC, p.id LIMIT 1".format(marks),
            tuple(values)).fetchall()
        return dict(rows[0]) if rows else None


# ---------------------------------------------------------------------------
# 주장 추출 / 판정
# ---------------------------------------------------------------------------

def extract_claims(text):
    """카탈로그 텍스트에서 주장을 추출하고 분류 정보를 붙인다 (한/영)."""
    flat = clean(text)
    found = []
    for pattern, name, needed in CLAIM_RULES:
        if re.search(pattern, flat, re.IGNORECASE):
            if any(f["claim"] == name for f in found):
                continue
            meta = taxonomy.classify_claim(name)
            found.append({
                "claim": name,
                "needed": meta["needed"] or needed,
                "attributes": meta["attributes"],
                "subcategory": meta["subcategory"],
                "verification": meta["verification"],
            })
    return found


def extract_cert_numbers(text):
    """텍스트에서 인증번호 후보를 뽑는다."""
    out = []
    patterns = [
        r"GR\s?\d{6,}\s?호?",
        r"HB\s?\d{4}\s?[A-Z]\s?\d{2}\s?-\s?\d{2}",
        r"(?:인증번호|cert(?:ificate)?\.?\s*(?:no|number)\.?)\s*[:：]?\s*[A-Z0-9\-]{4,}",
        r"\b\d{4}\s?-?\s?\d{3,}\b",
        r"\b\d{5,6}\b",
    ]
    for pattern in patterns:
        for m in re.finditer(pattern, text, re.I):
            g = m.group(0)
            g = re.sub(r"(?:인증번호|cert(?:ificate)?\.?\s*(?:no|number)\.?)\s*[:：]?", "", g, flags=re.I).strip()
            if g and g not in out:
                out.append(g)
    return out


def _scheme_support(scheme):
    for item in taxonomy.CERT_CATALOG:
        if item["db_scheme"] == scheme:
            return item["support"]
    return taxonomy.SUPPORT_OUT


def _cert_matches_claim(cert, meta):
    scheme = cert.get("scheme")
    if scheme not in meta["schemes"]:
        return False
    cert_type = (cert.get("cert_type") or "").strip()
    reason = (cert.get("cert_reason") or "").strip()
    wanted_type = (meta.get("cert_type") or "").strip()
    if wanted_type and wanted_type not in cert_type and wanted_type not in reason:
        return False
    # HB마크처럼 제도 자체가 VOC·포름알데히드·실내공기질 방출량을 직접 검증하는 경우
    # 인증사유 텍스트에 키워드가 별도 기재되지 않아도 일치로 인정한다.
    if scheme in (meta.get("direct_schemes") or []):
        return True
    keywords = meta.get("reason_keywords") or []
    if keywords:
        haystack = (reason + " " + cert_type).upper()
        if not any(keyword.upper() in haystack for keyword in keywords):
            return False
    return True


def _cert_status(cert, t):
    cancel_date = (cert.get("cancel_date") or "").strip()
    if cancel_date:
        if cancel_date <= t:
            return "cancelled"
    elif cert.get("status") == "cancelled":
        return "cancelled"
    end = (cert.get("cert_end") or "").strip()
    if not end:
        # 효율관리기자재(에너지소비효율등급)는 유효기간 만료제가 아닌 모델 신고·등급제다.
        if cert.get("scheme") == "에너지소비효율":
            return "valid"
        return "unknown"
    if end >= t:
        return "valid"
    return "expired"


def _cert_evidence(cert):
    return {
        "scheme": cert.get("scheme"),
        "cert_no": cert.get("cert_no"),
        "cert_end": cert.get("cert_end"),
        "cert_reason": cert.get("cert_reason"),
        "cert_type": cert.get("cert_type"),
        "cancel_date": cert.get("cancel_date"),
        "cancel_reason": cert.get("cancel_reason"),
    }


def _unable_reason(meta):
    if meta["verification"] == "test":
        return "기능성 주장은 친환경 인증 DB의 검증 범위 밖입니다. 해당 시험성적서가 필요합니다."
    if meta["verification"] == "out":
        return "해당 주장을 뒷받침하는 인증이 현재 DB에 없어 판정할 수 없습니다."
    if meta["verification"] == "unknown":
        return "이 주장의 분류 기준이 아직 정의되지 않아 판정할 수 없습니다."
    return ""


def judge_claims(claims, certs, product_found, as_of=None):
    """각 주장을 DB 인증정보와 대조해 확인/주의/경고/판정 불가로 나눈다."""
    results = []
    t = as_of or today()

    for claim in claims:
        name = claim["claim"]
        meta = taxonomy.classify_claim(name)
        base = {
            "claim": name,
            "needed": claim.get("needed") or meta["needed"],
            "attributes": meta["attributes"],
            "subcategory": meta["subcategory"],
        }

        if meta["verification"] in ("test", "out", "unknown"):
            results.append(dict(base, verdict="판정 불가", reason=_unable_reason(meta), evidence=None))
            continue

        if not product_found:
            results.append(dict(
                base, verdict="판정 불가",
                reason="공식 DB에서 제품을 식별하지 못해 근거 대조 불가",
                evidence=None,
            ))
            continue

        supported_schemes = [
            scheme for scheme in meta["schemes"]
            if _scheme_support(scheme) in (taxonomy.SUPPORT_FULL, taxonomy.SUPPORT_PARTIAL)
        ]
        if not supported_schemes:
            results.append(dict(
                base, verdict="판정 불가",
                reason="요구 인증이 아직 DB에 없어 판정할 수 없습니다.",
                evidence=None,
            ))
            continue

        scheme_certs = [c for c in certs if c.get("scheme") in meta["schemes"]]
        if not scheme_certs:
            if meta.get("partial_missing_verdict") == "판정 불가":
                results.append(dict(
                    base, verdict="판정 불가",
                    reason="에너지소비효율 DB(건축 설비 4개 품목)에서 해당 제품을 찾지 못했습니다. 일반 자재는 별도 시험성적서 확인이 필요합니다.",
                    evidence=None,
                ))
                continue
            results.append(dict(
                base, verdict="경고",
                reason="공식 DB에서 관련 근거(인증/시험성적서)를 찾을 수 없음",
                evidence=None,
            ))
            continue

        matching = [c for c in scheme_certs if _cert_matches_claim(c, meta)]
        if not matching:
            first = scheme_certs[0]
            if meta.get("cert_type"):
                reason = "관련 인증은 있으나 {} 인증이 아님: {} {}".format(
                    meta["cert_type"], first.get("scheme"), first.get("cert_no") or "-")
            elif meta.get("reason_keywords"):
                reason = "관련 인증은 있으나 인증사유에 해당 근거가 없음: {} {} ({})".format(
                    first.get("scheme"), first.get("cert_no") or "-",
                    first.get("cert_reason") or "사유 없음")
            else:
                reason = "관련 인증은 있으나 주장의 요구 조건과 일치하지 않음"
            results.append(dict(base, verdict="주의", reason=reason,
                                evidence=_cert_evidence(first)))
            continue

        valid = [c for c in matching if _cert_status(c, t) == "valid"]
        cancelled = [c for c in matching if _cert_status(c, t) == "cancelled"]
        unknown = [c for c in matching if _cert_status(c, t) == "unknown"]
        expired = [c for c in matching if _cert_status(c, t) == "expired"]

        if valid:
            cert = valid[0]
            if cert.get("scheme") == "에너지소비효율" and not (cert.get("cert_end") or "").strip():
                grade_txt = (cert.get("cert_type") or "").strip()
                reason_txt = "공식 인증 확인: {} {}{}".format(
                    cert.get("scheme"),
                    cert.get("cert_no") or "-",
                    " ({})".format(grade_txt) if grade_txt else "",
                )
            else:
                reason_txt = "공식 인증 확인: {} {} (~{})".format(
                    cert.get("scheme"), cert.get("cert_no") or "-", cert.get("cert_end") or "-")
            results.append(dict(
                base, verdict="확인",
                reason=reason_txt,
                evidence=_cert_evidence(cert),
            ))
        elif cancelled:
            cert = cancelled[0]
            reason = "인증이 취소됨"
            if cert.get("cancel_date"):
                reason += " ({})".format(cert.get("cancel_date"))
            if cert.get("cancel_reason"):
                reason += ": {}".format(cert.get("cancel_reason"))
            results.append(dict(
                base, verdict="경고", reason=reason,
                evidence=_cert_evidence(cert),
            ))
        elif unknown:
            cert = unknown[0]
            results.append(dict(
                base, verdict="주의",
                reason="관련 인증은 있으나 유효기간이 없어 유효성 확인 불가: {} {}".format(
                    cert.get("scheme"), cert.get("cert_no") or "-"),
                evidence=_cert_evidence(cert),
            ))
        else:
            cert = expired[0]
            results.append(dict(
                base, verdict="주의",
                reason="관련 인증은 있으나 유효기간 만료 ({})".format(cert.get("cert_end")),
                evidence=_cert_evidence(cert),
            ))
    return results


_COMPANY_SUFFIXES = ("콘크리트", "산업", "기업", "건재", "소재", "화학", "페인트", "글라스", "시멘트")
_COMPANY_CORES_CACHE = None


def _jamo_seq(token):
    seq = []
    for ch in token:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            s = code - 0xAC00
            seq.append(s // 588)
            seq.append(100 + (s % 588) // 28)
            seq.append(200 + (s % 28))
        else:
            seq.append(1000 + code)
    return seq


def _jamo_distance(a, b):
    ja, jb = _jamo_seq(a), _jamo_seq(b)
    if abs(len(ja) - len(jb)) > 6:
        return 99
    prev = list(range(len(jb) + 1))
    for i, ca in enumerate(ja, 1):
        cur = [i]
        for j, cb in enumerate(jb, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


_COMPANY_ALIASES_CACHE = None
_COMPANY_INDEX_CACHE = {}

_CORP_NOISE_RE = re.compile(
    r"\(주\)|\(유\)|\(합\)|\(사\)|\(재\)|\(자\)|㈜|주식회사|유한회사|합자회사|합명회사|사단법인|재단법인"
    r"|영농조합법인|농업회사법인|협동조합"
)
_TRAILING_FACTORY_RE = re.compile(
    r"(?:\s+[가-힣0-9A-Za-z]{1,6}(?:제?\d?공장|사업소|지점|지사))$"
)
_EN_CORP_NOISE_RE = re.compile(
    r"\b(?:co\.?,?\s*ltd\.?|inc\.?|corp\.?|corporation|company|limited|ltd\.?|llc|gmbh|"
    r"group|holdings|korea|industries|industrial|manufacturing|construction|materials|building)\b",
    re.I,
)
# 법인 표기가 붙은 짧은 업체명 추출 (예: (주)벽산, 주식회사 벽산, 벽산(주), ㈜동화)
_CORP_MARKED_RE = re.compile(
    r"(?:\(주\)|\(유\)|㈜|주식회사|유한회사)\s*([가-힣A-Za-z0-9&]{2,12})"
    r"|([가-힣A-Za-z0-9&]{2,12})\s*(?:\(주\)|\(유\)|㈜|주식회사|유한회사)"
)
# 일반 카탈로그 문장에 흔히 나와 법인 표기 없이 단독 매칭하면 오탐을 내는 범용 어휘
_GENERIC_SHORT_CORES = {
    "그린", "에코", "공정", "나라", "강원", "혁신", "순환", "지원", "자연", "미래",
    "중앙", "대한", "한국", "서울", "부산", "인천", "대구", "대전", "광주", "울산",
    "경기", "현대", "태양", "우주", "하나", "우리", "제일", "최고", "나온", "광명",
    "안전", "환경", "품질", "기술", "표준", "인증", "시공", "설계", "건축", "건설",
    "단열", "방수", "방음", "내화", "불연", "난연", "흡음", "차음", "보온", "마감",
    "외장", "내장", "바닥", "천장", "지붕", "창호", "유리", "철강", "목재", "석재",
    "도료", "타일", "벽돌", "블록", "블럭", "배관", "조명", "전기", "설비", "화학",
    "소재", "자재", "제품", "생산", "제조", "공급", "판매", "관리", "시험", "검사",
    "평가", "코팅", "도장", "방화", "마루", "보드", "패널", "몰탈", "스틸", "테크",
    "디자인", "코리아", "시스템", "솔루션", "에너지", "바이오", "글로벌",
    "콘크리트", "시멘트", "페인트", "석고보드", "단열재", "방수재", "바닥재",
    "케미칼", "글라스", "파이프", "실란트", "레미콘", "아스콘", "세라믹",
    "친환경", "에코그린", "인테리어", "엔지니어링", "한국산업", "대한환경", "한국환경산업",
}
# 규칙 3: 영문 이니셜 -> 한글 발음 변환 (KCC->케이씨씨, L&C->엘앤씨, LX->엘엑스 등)
_ALPHA_TO_KO = {
    "A": "에이", "B": "비", "C": "씨", "D": "디", "E": "이", "F": "에프",
    "G": "지", "H": "에이치", "I": "아이", "J": "제이", "K": "케이", "L": "엘",
    "M": "엠", "N": "엔", "O": "오", "P": "피", "Q": "큐", "R": "알",
    "S": "에스", "T": "티", "U": "유", "V": "브이", "W": "더블유", "X": "엑스",
    "Y": "와이", "Z": "제트", "&": "앤",
}
# 건축자재 규격·인증·시험기관·물리단위 약어는 이니셜 업체명 변환에서 제외
_TECH_ABBR_EXCLUDE = {
    "KS", "KC", "HB", "GR", "CE", "UL", "EN", "EU", "US", "KR", "JP", "CN", "NO", "ID",
    "PE", "PP", "PC", "PS", "PU", "UV", "IR", "AC", "DC", "PH", "CO", "SO", "PM", "SI",
    "WB", "SB", "RH", "VA", "PF", "NM", "UM", "GW", "FM", "MM", "CM", "KM", "KG", "MG",
    "ML", "KW", "MW", "HZ", "DB", "OK", "VS", "EX", "ET",
    "ISO", "VOC", "EPD", "PVC", "EPS", "XPS", "LED", "PDF", "URL", "WWW", "COM", "NET",
    "ORG", "LTD", "INC", "CEO", "FAX", "TEL", "KSF", "KSM", "KSL", "KSD", "KSC", "KSB",
    "KSA", "CRC", "MDF", "HDF", "OSB", "FRP", "GRP", "ABS", "TPO", "SBR", "NBR", "EVA",
    "PLA", "PET", "HDPE", "LDPE", "PMMA", "PTFE", "EPDM", "ASTM", "OSHA", "MSDS", "SDS",
    "GHS", "ROHS", "LEED", "TVOC", "HCHO", "MPA", "KPA", "GPA", "KGF", "KGM", "LPM",
    "CMH", "CFM", "BTU", "KWH", "MWH", "PPM", "PPB", "EST", "EMK", "RPM", "MAX", "MIN",
    "AVG", "STD", "REF", "CAT", "TYPE", "DIN", "JIS", "CAS", "FSC", "PEFC", "NSF", "SGS",
    "TUV", "FITI", "KTR", "KCL", "KTL", "KTC", "KICT", "KEITI", "KOTITI", "KATRI",
    "NFPA", "ANSI", "BSI", "CEN", "ASHRAE",
}


def _normalize_company_core(company):
    """규칙 1: 법인 표기((주), 주식회사 등)와 공장 접미사·괄호 영문을 제거한 순수 업체명."""
    s = str(company or "").strip()
    if not s:
        return ""
    s = re.sub(r"/[^/]*(?:공장|사업소|지점|지사).*$", "", s)
    s = re.sub(r"\([^)]*(?:공장|사업소|지점|지사)[^)]*\)", "", s)
    s = _TRAILING_FACTORY_RE.sub("", s)
    s = _CORP_NOISE_RE.sub("", s)
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"/.*$", "", s)
    return clean(s)


def _extract_parenthetical_en(company):
    """규칙 2: DB 업체명의 괄호 안 영문 표기를 분리한다 (예: (KNAUF GYPSUM CO., LTD.) -> KNAUF)."""
    aliases = set()
    for grp in re.findall(r"\(([^)]+)\)", str(company or "")):
        if not re.search(r"[A-Za-z]{2,}", grp):
            continue
        stripped = _EN_CORP_NOISE_RE.sub("", grp)
        for cand in (re.sub(r"[^A-Za-z0-9]", "", stripped).upper(),
                     re.sub(r"[^A-Za-z0-9]", "", grp).upper()):
            if 3 <= len(cand) <= 28 and re.search(r"[A-Z]{2,}", cand):
                aliases.add(cand)
        words = [w.upper() for w in re.findall(r"[A-Za-z]{4,}", stripped)]
        if words:
            aliases.add(words[0])
    return aliases


def _alpha_initials_to_ko(text):
    """규칙 3: 문서의 영문 약어(KCC, L&C, LX하우시스 등)를 한글 발음으로 확장한다."""
    s = str(text or "")
    # 3~5자 대문자 이니셜 (KCC, KNC, RMC 등) 또는 '&' 포함 약어 (L&C, E&C 등)
    def repl_long(match):
        tok = match.group(0).upper()
        plain = tok.replace("&", "")
        if plain in _TECH_ABBR_EXCLUDE or tok in ("R&D", "Q&A", "A&S"):
            return tok
        letters = [ch for ch in tok if ch in _ALPHA_TO_KO]
        if 3 <= len(letters) <= 5:
            return "".join(_ALPHA_TO_KO[ch] for ch in letters)
        return tok

    out = re.sub(
        r"(?<![A-Za-z])(?:[A-Z]&[A-Z](?:&?[A-Z]){0,2}|[A-Z]{3,5})(?![A-Za-z])",
        repl_long, s)

    # 2자 대문자 이니셜은 한글과 바로 인접한 경우(LX하우시스, LG하우시스, 한솔DS 등)만 변환
    def repl_two_before(match):
        tok = match.group(1).upper()
        if tok in _TECH_ABBR_EXCLUDE:
            return match.group(0)
        return "".join(_ALPHA_TO_KO[ch] for ch in tok) + match.group(2)

    def repl_two_after(match):
        tok = match.group(2).upper()
        if tok in _TECH_ABBR_EXCLUDE:
            return match.group(0)
        return match.group(1) + "".join(_ALPHA_TO_KO[ch] for ch in tok)

    out = re.sub(r"(?<![A-Za-z])([A-Z]{2})\s*([가-힣]{2,})", repl_two_before, out)
    out = re.sub(r"([가-힣]{2,})\s*([A-Z]{2})(?![A-Za-z])", repl_two_after, out)
    return out


def _load_company_aliases():
    """규칙 4: data/company_aliases.json (수집 영문 표기명·도메인·사업자번호 사전)을 로드한다."""
    global _COMPANY_ALIASES_CACHE
    if _COMPANY_ALIASES_CACHE is not None:
        return _COMPANY_ALIASES_CACHE
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "company_aliases.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        _COMPANY_ALIASES_CACHE = {
            "alias_to_cm": data.get("alias_to_company_match", {}),
            "bno_to_cm": data.get("business_no_to_company_match", {}),
        }
    except Exception:
        _COMPANY_ALIASES_CACHE = {"alias_to_cm": {}, "bno_to_cm": {}}
    return _COMPANY_ALIASES_CACHE


def _extract_en_lookup_tokens(text):
    """문서에서 영문 토큰·도메인·연속 2단어 영문 조합을 추출해 사전 조회용 집합을 만든다."""
    tokens = set()
    s = str(text or "")
    # URL / 이메일 도메인 (www.byucksan.com -> BYUCKSAN, info@kccworld.co.kr -> KCCWORLD)
    for dom in re.findall(r"(?:https?://|www\.|@)([a-z0-9-]+)\.", s, re.I):
        d = re.sub(r"[^a-z0-9]", "", dom).upper()
        if len(d) >= 4:
            tokens.add(d)
    # 영문 단어 및 연속 2단어 조합 (HYUNDAI L&C -> HYUNDAILNC / HYUNDAILC, HANSOL HOMEDECO -> HANSOLHOMEDECO)
    raw_words = re.findall(r"[A-Za-z][A-Za-z0-9&\-]{1,}", s)
    norm_words = []
    for w in raw_words:
        w_up = w.upper()
        w_amp = re.sub(r"[^A-Z0-9]", "", w_up.replace("&", "N"))
        w_noamp = re.sub(r"[^A-Z0-9]", "", w_up)
        for cand in (w_amp, w_noamp):
            if len(cand) >= 3:
                tokens.add(cand)
        norm_words.append((w_amp, w_noamp))
    for i in range(len(norm_words) - 1):
        a1, a2 = norm_words[i]
        b1, b2 = norm_words[i + 1]
        for pair in (a1 + b1, a2 + b2, a1 + b2, a2 + b1):
            if 5 <= len(pair) <= 28:
                tokens.add(pair)
    return tokens


def _extract_business_nos(text):
    """문서에서 사업자등록번호(XXX-XX-XXXXX 또는 '사업자' 인근 10자리)를 추출한다."""
    s = str(text or "")
    nos = set()
    for m in re.finditer(r"(?<!\d)(\d{3})-(\d{2})-(\d{5})(?!\d)", s):
        nos.add(m.group(1) + m.group(2) + m.group(3))
    for m in re.finditer(r"사업자(?:등록)?번호[^0-9]{0,12}(\d{3})[\s\-]?(\d{2})[\s\-]?(\d{5})(?!\d)", s):
        nos.add(m.group(1) + m.group(2) + m.group(3))
    return nos


def _build_text_company_context(db, text):
    """4가지 일반화 규칙으로 문서 내 DB 등록 업체를 한 번에 식별한다."""
    raw = str(text or "")
    flat = clean(raw)
    expanded = _alpha_initials_to_ko(raw)
    flat_expanded = clean(expanded)
    idx = db._get_company_index()
    valid_cms = idx["valid_cms"]
    cm_to_core = idx["cm_to_core"]

    # cm -> (최고 신뢰도 티어, 등장 횟수)
    # 티어: 4=사업자번호/법인표기동반/도메인/정확일치, 3=괄호영문·수집영문사전, 2=5자+핵심어·이니셜확장, 1=3~4자단독핵심어
    hit_meta = {}

    def _add(cms, tier, count=1):
        for cm in cms:
            if cm not in valid_cms:
                continue
            prev_t, prev_c = hit_meta.get(cm, (0, 0))
            hit_meta[cm] = (max(prev_t, tier), prev_c + count)

    # 0) DB company_match 직접 일치 (법인 표기가 이미 붙은 5자 이상 또는 비범용 4자)
    for cm in valid_cms:
        if len(cm) < 4:
            continue
        core_of_cm = cm_to_core.get(cm, "")
        if core_of_cm in _GENERIC_SHORT_CORES and cm == core_of_cm:
            continue
        if cm in flat or cm in flat_expanded:
            cnt = flat.count(cm) + flat_expanded.count(cm)
            _add((cm,), 4 if len(cm) >= 5 else 2, max(1, cnt))

    # 규칙 1 + 규칙 3: 법인·공장 제거 핵심어 (영문 이니셜 한글 발음 확장 본문 포함)
    for core, cms in idx["long_cores"].items():
        if core not in flat and core not in flat_expanded:
            continue
        if len(core) <= 4:
            # 3~4자 핵심어는 '한국산업표준', '대한 환경' 같은 우연한 결합 오탐 방지를 위해
            # 원문/확장문에서 한글 단어 경계(조사 허용)로 등장한 경우만 인정한다.
            pat = r"(?<![가-힣])" + re.escape(core) + r"(?=(?:은|는|이|가|의|을|를|와|과|에서|로|㈜|\(주\)|주식회사)?(?![가-힣]))"
            hits_raw = len(re.findall(pat, raw))
            hits_exp = len(re.findall(pat, expanded))
            cnt = max(hits_raw, hits_exp)
            if cnt == 0:
                continue
            tier = 2 if (hits_exp > hits_raw or len(core) == 4) else 1
            _add(cms, tier, cnt)
        else:
            cnt = max(flat.count(core), flat_expanded.count(core))
            _add(cms, 2, max(1, cnt))

    # 규칙 1 (짧은 2자·범용 어휘 포함): 법인 표기((주)/주식회사/㈜)와 함께 등장한 경우 최상위 신뢰도로 인정
    for m in _CORP_MARKED_RE.finditer(raw):
        name = clean(m.group(1) or m.group(2) or "")
        if not name:
            continue
        if name in idx["short_cores"]:
            _add(idx["short_cores"][name], 4, 2)
        if name in idx["long_cores"]:
            _add(idx["long_cores"][name], 4, 2)

    # 규칙 2 + 규칙 4: 영문 토큰·도메인·2단어 조합 (DB 괄호 영문 + 수집 영문 표기 사전)
    en_tokens = _extract_en_lookup_tokens(raw)
    url_domains = {
        re.sub(r"[^a-z0-9]", "", d).upper()
        for d in re.findall(r"(?:https?://|www\.|@)([a-z0-9-]+)\.", raw, re.I)
        if len(re.sub(r"[^a-z0-9]", "", d)) >= 4
    }
    aliases = _load_company_aliases()
    alias_to_cm = aliases["alias_to_cm"]
    for tok in en_tokens:
        is_dom = tok in url_domains
        if tok in idx["paren_en"]:
            _add(idx["paren_en"][tok], 4 if is_dom else 3, 2)
        if tok in alias_to_cm:
            _add(alias_to_cm[tok], 4 if is_dom else 3, 2 if is_dom else 1)

    # 규칙 4: 사업자등록번호 직접 매칭 (최상위 신뢰도)
    bno_to_cm = aliases["bno_to_cm"]
    for bno in _extract_business_nos(raw):
        if bno in bno_to_cm:
            _add(bno_to_cm[bno], 4, 3)

    # 업체 계열별로 묶어 신뢰도(tier) -> 등장 빈도 -> 핵심어 길이 내림차순 정렬
    fam_groups = {}
    for cm, (tier, cnt) in hit_meta.items():
        fam = cm_to_core.get(cm, _normalize_company_core(cm)) or cm
        entry = fam_groups.setdefault(fam, {"tier": 0, "cnt": 0, "cms": []})
        if tier > entry["tier"]:
            entry["tier"] = tier
        entry["cnt"] += cnt
        entry["cms"].append(cm)

    ranked_fams = sorted(
        fam_groups.items(),
        key=lambda kv: (kv[1]["tier"], min(kv[1]["cnt"], 50), len(kv[0])),
        reverse=True,
    )

    limited = []
    for _fam, info in ranked_fams[:6]:
        # 각 계열 내에서는 본사/주 법인명(공장 미포함)을 우선 배치
        info["cms"].sort(key=lambda c: (1 if "공장" in c else 0, len(c)))
        for cm in info["cms"]:
            limited.append(cm)
            if len(limited) >= 30:
                break
        if len(limited) >= 30:
            break

    doc_cores = {cm_to_core.get(cm, _normalize_company_core(cm)) for cm in limited}
    doc_cores.discard("")
    return {
        "raw": raw,
        "flat": flat,
        "expanded": expanded,
        "flat_expanded": flat_expanded,
        "doc_companies": limited,
        "doc_company_set": set(limited),
        "doc_company_cores": doc_cores,
    }


def _company_matches_flat(company_m, flat, company_ctx=None, company_raw=None):
    """DB의 company_match가 본문에 직접 또는 4가지 일반화 규칙으로 등장하는지 확인한다."""
    if not company_m or not flat:
        return False
    if len(company_m) >= 3 and company_m in flat:
        return True
    core = _normalize_company_core(company_raw) if company_raw else _normalize_company_core(company_m)
    if company_ctx is not None:
        if company_m in company_ctx["doc_company_set"]:
            return True
        if core and core in company_ctx["doc_company_cores"]:
            return True
        flat_exp = company_ctx["flat_expanded"]
        if len(company_m) >= 3 and company_m in flat_exp:
            if not (core in _GENERIC_SHORT_CORES and company_m == core):
                return True
        if core and core not in _GENERIC_SHORT_CORES:
            if len(core) >= 5 and (core in flat or core in flat_exp):
                return True
            # 2~4자 비범용 업체명은 원문/확장문의 한글 단어 경계로만 인정 (예: "벽산 아이소핑크", "동화기업 제품")
            if 2 <= len(core) <= 4:
                pat = r"(?<![가-힣])" + re.escape(core) + r"(?=(?:은|는|이|가|의|을|를|와|과|에서|로|㈜|\(주\)|주식회사)?(?![가-힣]))"
                if re.search(pat, company_ctx["raw"]) or re.search(pat, company_ctx["expanded"]):
                    return True
        return False
    # company_ctx 없이 단독 호출된 경우의 하위 호환 경로
    if core and len(core) >= 4 and core in flat:
        return True
    return False


def _companies_in_text(db, text):
    """본문에 등장하는 DB 업체명(company_match) 목록 (4가지 일반화 규칙 적용)."""
    return _build_text_company_context(db, text)["doc_companies"]


def _company_cores(db):
    """DB에 있는 업체명 핵심어(접미사 앞부분) 집합. 예: 토암콘크리트 -> 토암."""
    global _COMPANY_CORES_CACHE
    if _COMPANY_CORES_CACHE is not None:
        return _COMPANY_CORES_CACHE
    cores = set()
    try:
        rows = db.con.execute("SELECT DISTINCT company FROM products").fetchall()
    except Exception:
        return cores
    for row in rows:
        for token in re.findall(r"[가-힣A-Za-z0-9]+", row[0] or ""):
            for suffix in _COMPANY_SUFFIXES:
                if token.endswith(suffix) and len(token) > len(suffix) + 1:
                    cores.add(token[:-len(suffix)])
    _COMPANY_CORES_CACHE = cores
    return cores


def correct_ocr_text(text, db=None):
    """OCR에서 반복되는 체계적 오독을 교정한다.

    - 흔한 혼동: 샘산 -> 생산, 생산탄 -> 생산한
    - 업체명: DB에 있는 업체 핵심어와 자모 거리 1~2 이내로 가깝고 유일한 경우만 교체
      예: 쥐토맘콘크리트 -> (주)토암콘크리트 계열의 토암콘크리트
    """
    if not text:
        return text
    text = text.replace("샘산", "생산").replace("생산탄", "생산한")
    if db is None:
        return text
    cores = _company_cores(db)
    if not cores:
        return text
    suffix_alt = "|".join(_COMPANY_SUFFIXES)
    pattern = re.compile(
        r"([가-힣]{2,})((?:%s)(?:는|가|의|은|이|을|를|와|과)?)(?![가-힣])" % suffix_alt)

    def repl(match):
        core, rest = match.group(1), match.group(2)
        normalized = re.sub(r"^쥐", "", core) if len(core) > 2 else core
        if normalized in cores:
            return match.group(0)
        limit = 1 if len(normalized) <= 3 else 2
        best = None
        best_dist = None
        tie = False
        for cand in cores:
            if abs(len(cand) - len(normalized)) > 1:
                continue
            dist = _jamo_distance(normalized, cand)
            if best_dist is None or dist < best_dist:
                best, best_dist, tie = cand, dist, False
            elif dist == best_dist:
                tie = True
        if best is None or tie or best_dist > limit:
            return match.group(0)
        prefix = core[:len(core) - len(normalized)]
        return prefix + best + rest

    return pattern.sub(repl, text)


def _cert_number_strong(text, no):
    """인증번호로 제품을 특정해도 될 만큼 근거가 강한 번호인지 확인한다.

    일반 숫자(가격·규격·전화번호 등)는 강한 번호로 보지 않는다.
    강한 경우: 연도-번호형(2025-776), GR/HB 접두사형, 또는 '인증번호'처럼
    라벨이 가까이 붙어 있는 경우.
    """
    compact = re.sub(r"\s+", "", no or "").upper()
    if re.fullmatch(r"(?:19|20)\d{2}-\d{3,4}", compact):
        return True
    if re.fullmatch(r"GR\d{5,}", compact):
        return True
    if re.fullmatch(r"HB\d{4}[A-Z]\d{2}-\d{2}", compact):
        return True
    haystack = text or ""
    variants = {no, compact, (no or "").replace("-", ""), (no or "").replace("-", " ")}
    upper = haystack.upper()
    for variant in variants:
        if not variant:
            continue
        needle = variant.upper()
        idx = upper.find(needle)
        while idx >= 0:
            before = upper[max(0, idx - 40):idx]
            if any(k in before for k in ("인증번호", "CERT", "환경성적표지", "저탄소", "HB", "GR")):
                return True
            idx = upper.find(needle, idx + 1)
    return False


def _cert_items(certs):
    items = []
    for cert in certs or []:
        item = {k: cert.get(k) for k in
                ("scheme", "cert_no", "cert_start", "cert_end", "cert_reason",
                 "cert_type", "status", "cancel_date", "cancel_reason", "cancel_source")}
        item.update(taxonomy.classify_scheme(
            cert.get("scheme"), cert.get("cert_type"), cert.get("cert_reason")))
        items.append(item)
    return items


def _grade_from_counts(confirm, caution, warning, unknown):
    if warning > 0:
        return "경고"
    if caution > 0:
        return "주의"
    if unknown > 0:
        return "판정 불가"
    if confirm > 0:
        return "정상"
    return "판정 불가"


def _identify_page_product(page_text, candidates, db, company_ctx=None):
    """한 쪽의 텍스트로 제품을 식별한다. 확실하지 않으면 None (이전 제품 유지)."""
    flat = clean(page_text)
    if not flat:
        return None
    if company_ctx is None:
        company_ctx = _build_text_company_context(db, page_text)
    tokens = sorted(set(re.findall(r"[가-힣A-Za-z0-9]{2,}", page_text)),
                    key=_token_priority)[:60]
    scored = []
    for product in candidates:
        name_clean = clean(product.get("name_match") or "")
        company_clean = clean(product.get("company_match") or "")
        relevant = [t for t in tokens if clean(t) and clean(t) in name_clean][:3]
        if name_clean in flat and not relevant and tokens:
            relevant = tokens[:1]
        best = 0
        best_reasons = []
        for tok in relevant:
            t = clean(tok)
            score, reasons, _ctx = db._candidate_score(
                product, flat, t, company_ctx=company_ctx)
            if score <= 0:
                continue
            token_is_company = bool(t) and (
                t in company_clean or company_clean in t)
            if (token_is_company and name_clean not in flat
                    and "모델명 일치" not in reasons):
                score = min(score, MATCH_THRESHOLD - 0.01)
            if score > best:
                best = score
                best_reasons = reasons
        if best > 0:
            scored.append((best, product, best_reasons))
    if not scored:
        return None
    scored.sort(key=lambda x: (
        bool((("업체명 일치" in x[2] or "모델명 일치" in x[2])
              and x[0] >= MATCH_THRESHOLD)),
        x[0],
        len(clean(x[1].get("name_match") or "")),
    ), reverse=True)
    top_score, top_product, top_reasons = scored[0]
    if top_score < MATCH_THRESHOLD:
        return None
    if len(scored) > 1 and scored[1][0] >= top_score - 0.01:
        second_product = scored[1][1]
        if clean(second_product.get("name_match")) != clean(top_product.get("name_match")):
            top_hit = "업체명 일치" in top_reasons or "모델명 일치" in top_reasons
            second_reasons = scored[1][2]
            second_hit = ("업체명 일치" in second_reasons
                          or "모델명 일치" in second_reasons)
            if not (top_hit and not second_hit):
                return None
    return top_product.get("id")


def _verify_multi(text, page_texts, db, as_of, language):
    """쪽별 제품을 추적해 제품 그룹마다 판정한다. 식별 제품이 2개 미만이면 None."""
    flat = clean(text)
    doc_company_ctx = _build_text_company_context(db, text)
    companies = doc_company_ctx["doc_companies"]
    if not companies:
        return None
    placeholders = ",".join("?" for _ in companies)
    rows = db.con.execute(
        "SELECT * FROM products WHERE company_match IN (%s)" % placeholders,
        companies).fetchall()
    if not rows:
        return None
    doc_tokens = set()
    for page_text in page_texts:
        for tok in re.findall(r"[가-힣A-Za-z0-9]{2,}", page_text):
            cleaned = clean(tok)
            if len(cleaned) >= 4:
                doc_tokens.add(cleaned)
    candidates = []
    for row in rows:
        product = dict(row)
        name_clean = clean(product.get("name_match") or "")
        if name_clean in flat or any(tok in name_clean for tok in doc_tokens):
            candidates.append(product)
    if not candidates:
        return None

    page_product = []
    current = None
    for page_text in page_texts:
        pid = _identify_page_product(page_text, candidates, db, company_ctx=doc_company_ctx)
        if pid is not None:
            current = pid
        page_product.append(current)
    by_id = {p["id"]: p for p in candidates}

    def _group_key(pid):
        if pid is None:
            return None
        prod = by_id.get(pid)
        if not prod:
            return pid
        return (db.company_key(prod.get("company_match")), clean(prod.get("name_match") or ""))

    identified = {_group_key(pid) for pid in page_product if pid is not None}
    if len(identified) < 2:
        return None

    groups = []
    group_by_key = {}
    for index, pid in enumerate(page_product):
        gkey = _group_key(pid)
        if gkey not in group_by_key:
            group = {"product_id": pid, "pages": [], "texts": []}
            group_by_key[gkey] = group
            groups.append(group)
        group_by_key[gkey]["pages"].append(index + 1)
        group_by_key[gkey]["texts"].append(page_texts[index])

    products_out = []
    all_claims = []
    for group in groups:
        pid = group["product_id"]
        product = by_id.get(pid) if pid is not None else None
        certs = []
        if product is not None:
            certs = db.product_certs(pid)
            seen_ids = {c.get("id") for c in certs}
            seen_keys = {(c.get("scheme"), c.get("cert_no"), c.get("cert_end")) for c in certs}
            for cert in db.related_certs(product):
                key = (cert.get("scheme"), cert.get("cert_no"), cert.get("cert_end"))
                if cert.get("id") in seen_ids or key in seen_keys:
                    continue
                certs.append(cert)
                seen_ids.add(cert.get("id"))
                seen_keys.add(key)
        group_text = "\n".join(group["texts"])
        verdicts = judge_claims(
            extract_claims(group_text), certs, product is not None, as_of=as_of)
        for verdict in verdicts:
            verdict["product_id"] = pid
            verdict["product_name"] = product.get("name") if product else None
            verdict["product_company"] = product.get("company") if product else None
            all_claims.append(verdict)
        confirm = sum(1 for v in verdicts if v["verdict"] == "확인")
        caution = sum(1 for v in verdicts if v["verdict"] == "주의")
        warning = sum(1 for v in verdicts if v["verdict"] == "경고")
        unknown = sum(1 for v in verdicts if v["verdict"] == "판정 불가")
        products_out.append({
            "product": ({
                "id": product.get("id"), "name": product.get("name"),
                "company": product.get("company"), "category": product.get("category"),
                "category_group": product.get("category_group"),
                "purpose": product.get("purpose"), "model": product.get("model"),
                "spec": product.get("spec"),
            } if product else None),
            "pages": group["pages"],
            "claims": verdicts,
            "certs": _cert_items(certs),
            "summary": {
                "확인": confirm, "주의": caution, "경고": warning,
                "판정 불가": unknown,
                "등급": _grade_from_counts(confirm, caution, warning, unknown),
            },
        })

    total_confirm = sum(1 for v in all_claims if v["verdict"] == "확인")
    total_caution = sum(1 for v in all_claims if v["verdict"] == "주의")
    total_warning = sum(1 for v in all_claims if v["verdict"] == "경고")
    total_unknown = sum(1 for v in all_claims if v["verdict"] == "판정 불가")
    representative = next((g["product"] for g in products_out if g["product"]), None)
    rep_certs = []
    for group in products_out:
        if group["product"] is not None:
            rep_certs = group["certs"]
            break
    attribute_counts = Counter(
        attribute for verdict in all_claims for attribute in verdict.get("attributes", []))
    return {
        "as_of": as_of,
        "language": language,
        "language_label": LANGUAGE_LABEL.get(language, language),
        "char_count": len(text),
        "multi_product": True,
        "products": products_out,
        "product": {
            "found": representative is not None,
            "id": representative.get("id") if representative else None,
            "name": representative.get("name") if representative else None,
            "company": representative.get("company") if representative else None,
            "category": representative.get("category") if representative else None,
            "match_score": None,
            "match_reasons": ["다제품 문서 (페이지별 판정)"] if representative else [],
            "forced": False,
            "candidates": [],
            "partial": None,
        },
        "certs": rep_certs,
        "extracted_cert_numbers": [],
        "cert_number_verified": False,
        "claims": all_claims,
        "attribute_summary": [
            {"attribute": attribute, "count": count}
            for attribute, count in attribute_counts.most_common()
        ],
        "summary": {
            "확인": total_confirm, "주의": total_caution, "경고": total_warning,
            "판정 불가": total_unknown,
            "등급": _grade_from_counts(
                total_confirm, total_caution, total_warning, total_unknown),
        },
        "prices": db.product_prices(representative["id"])[:3] if representative else [],
        "carbon": db.product_carbon(representative["id"])[:3] if representative else [],
    }


def verify_text(text, db=None, forced_product_id=None, page_texts=None):
    """카탈로그 텍스트 1건을 검증하고 결과 dict를 돌려준다."""
    own_db = db is None
    if db is None:
        db = DB()

    as_of = today()
    text = correct_ocr_text(repair_doubled(str(text)), db)
    language = detect_language(text)

    if not forced_product_id and page_texts and len(page_texts) > 1:
        corrected_pages = [
            correct_ocr_text(repair_doubled(str(p)), db) for p in page_texts]
        multi = _verify_multi(text, corrected_pages, db, as_of, language)
        if multi is not None:
            if own_db:
                db.con.close()
            return multi

    # 1) 제품 식별. 사용자가 후보를 선택한 경우 그 제품을 그대로 쓴다.
    forced_applied = False
    best = None
    partial = None
    product = None
    certs = []
    if forced_product_id:
        try:
            forced_id = int(forced_product_id)
        except (TypeError, ValueError):
            forced_id = None
        row = None
        if forced_id:
            row = db.con.execute(
                "SELECT * FROM products WHERE id = ?", (forced_id,)).fetchone()
        if row is not None:
            product = dict(row)
            certs = db.product_certs(product["id"])
            best = {"product": product, "query": "", "match_score": 1.0,
                    "ambiguous": False, "reasons": ["사용자 선택 제품"],
                    "candidates": []}
            forced_applied = True
    if not forced_applied:
        best, partial = db.find_product(text)
        if best:
            product = best["product"]
            certs = db.product_certs(product["id"])

    # 2) 인증번호 직접 언급 확인.
    # 일반 숫자(가격·규격 등)가 다른 제품의 인증번호와 우연히 겹쳐 엉뚱한 제품을
    # 특정하지 않도록, 제품 특정은 강한 번호만 허용하고 부분 후보와도 어긋나지 않아야 한다.
    cert_nos = extract_cert_numbers(text)
    cert_no_hit = None
    for no in cert_nos:
        hit = db.find_by_cert_no(no)
        if not hit:
            continue
        if product is None:
            if not _cert_number_strong(text, no):
                continue
            if partial and partial.get("match_score", 0) >= 0.5:
                pp = partial["product"]
                consistent = (
                    hit.get("id") == pp.get("id")
                    or clean(hit.get("name")) == clean(pp.get("name"))
                    or db.same_company_family(hit.get("company"), pp.get("company")))
                if not consistent:
                    continue
            cert_no_hit = hit
            product = hit
            certs = db.product_certs(hit["id"])
            break
        hit_values = cfg.lookup_values(no)
        if hit.get("id") == product.get("id") or any(
                cfg.lookup_values(c.get("cert_no") or "") & hit_values for c in certs):
            cert_no_hit = hit
            break
        # 강한 인증번호가 같은 업체의 다른 규격/파생 제품행에 등록된 경우 해당 인증도 근거로 합친다.
        if (_cert_number_strong(text, no)
                and db.same_company_family(hit.get("company"), product.get("company"))):
            cert_no_hit = hit
            seen_ids = {c.get("id") for c in certs}
            seen_keys = {(c.get("scheme"), c.get("cert_no"), c.get("cert_end")) for c in certs}
            for hc in db.product_certs(hit["id"]):
                if not (cfg.lookup_values(hc.get("cert_no") or "") & hit_values):
                    continue
                key = (hc.get("scheme"), hc.get("cert_no"), hc.get("cert_end"))
                if hc.get("id") not in seen_ids and key not in seen_keys:
                    certs.append(hc)
                    seen_ids.add(hc.get("id"))
                    seen_keys.add(key)

    # 같은 제품명의 공장별 레코드에 있는 인증도 근거로 합친다.
    if product is not None:
        seen_ids = {cert.get("id") for cert in certs}
        seen_keys = {(cert.get("scheme"), cert.get("cert_no"), cert.get("cert_end")) for cert in certs}
        for cert in db.related_certs(product):
            key = (cert.get("scheme"), cert.get("cert_no"), cert.get("cert_end"))
            if cert.get("id") in seen_ids or key in seen_keys:
                continue
            certs.append(cert)
            seen_ids.add(cert.get("id"))
            seen_keys.add(key)

    # 3) 주장 추출 & 판정
    claims = extract_claims(text)
    verdicts = judge_claims(claims, certs, product is not None, as_of=as_of)

    confirm = sum(1 for v in verdicts if v["verdict"] == "확인")
    caution = sum(1 for v in verdicts if v["verdict"] == "주의")
    warning = sum(1 for v in verdicts if v["verdict"] == "경고")
    unknown = sum(1 for v in verdicts if v["verdict"] == "판정 불가")

    if warning > 0:
        grade = "경고"
    elif caution > 0:
        grade = "주의"
    elif unknown > 0:
        grade = "판정 불가"
    elif confirm > 0:
        grade = "정상"
    else:
        grade = "판정 불가"

    cert_items = _cert_items(certs)

    partial_out = None
    if partial:
        pp = partial["product"]
        pp_items = []
        for cert in db.product_certs(pp["id"]):
            item = {k: cert.get(k) for k in
                    ("scheme", "cert_no", "cert_start", "cert_end", "cert_reason",
                     "cert_type", "status", "cancel_date", "cancel_reason", "cancel_source")}
            item.update(taxonomy.classify_scheme(
                cert.get("scheme"), cert.get("cert_type"), cert.get("cert_reason")))
            pp_items.append(item)
        partial_out = {
            "name": pp.get("name"),
            "company": pp.get("company"),
            "score": partial["match_score"],
            "ambiguous": partial.get("ambiguous", False),
            "candidate_count": partial.get("candidate_count", 0),
            "id": pp.get("id"),
            "category": pp.get("category"),
            "category_group": pp.get("category_group"),
            "purpose": pp.get("purpose"),
            "model": pp.get("model"),
            "spec": pp.get("spec"),
            "certs": pp_items,
            "carbon": db.product_carbon(pp["id"])[:3],
            "prices": db.product_prices(pp["id"])[:3],
            "candidates": partial.get("candidates", []),
        }

    attribute_counts = Counter(
        attribute for verdict in verdicts for attribute in verdict.get("attributes", [])
    )
    attribute_summary = [
        {"attribute": attribute, "count": count}
        for attribute, count in attribute_counts.most_common()
    ]

    result = {
        "as_of": as_of,
        "language": language,
        "language_label": LANGUAGE_LABEL.get(language, language),
        "char_count": len(text),
        "product": {
            "found": product is not None,
            "id": product["id"] if product else None,
            "name": product["name"] if product else None,
            "company": product["company"] if product else None,
            "category": product["category"] if product else None,
            "match_score": best["match_score"] if best else None,
            "match_reasons": best.get("reasons", []) if best else [],
            "forced": forced_applied,
            "candidates": (best.get("candidates") if best else
                           (partial.get("candidates") if partial else [])),
            "partial": partial_out,
        },
        "certs": cert_items,
        "extracted_cert_numbers": cert_nos,
        "cert_number_verified": cert_no_hit is not None,
        "claims": verdicts,
        "attribute_summary": attribute_summary,
        "summary": {
            "확인": confirm, "주의": caution, "경고": warning,
            "판정 불가": unknown, "등급": grade,
        },
        "prices": db.product_prices(product["id"])[:3] if product else [],
        "carbon": db.product_carbon(product["id"])[:3] if product else [],
    }
    if own_db:
        db.con.close()
    return result


if __name__ == "__main__":
    # 커맨드라인 테스트: python engine.py <카탈로그파일.txt|.pdf>
    import sys
    if len(sys.argv) < 2:
        print("사용법: python engine.py <카탈로그파일.txt|.pdf>")
        raise SystemExit(2)
    path = sys.argv[1]
    if path.lower().endswith(".pdf"):
        with open(path, "rb") as f:
            text = extract_pdf_text(f.read())
    else:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    print(json.dumps(verify_text(text), ensure_ascii=False, indent=2))
