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

    1) pdfplumber로 텍스트 레이어 추출 (최대 max_pages)
    2) 추출 결과가 사실상 없으면 스캔 이미지 PDF로 판정 → OCR 시도
       - Tesseract + pytesseract 필요 (kor+eng). 없으면 method="none"
    """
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

    text_per_page = len(text) / max(len(pages), 1)
    if text_per_page >= 20 or not allow_ocr:
        return {"text": text, "method": "text", "pages": total,
                "text_pages": text_pages, "ocr_pages": 0, "page_texts": pages}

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


def _ocr_pdf_bytes(data, sample_pages, ocr_max_pages, dpi):
    """PyMuPDF 렌더 + Tesseract OCR. 엔진/패키지 미설치 시 None.

    렌더링은 순차로 하고, Tesseract 실행만 ocr_workers()개까지 병렬로 돌린다.
    결과 순서는 페이지 순서대로 유지한다. 작업 큐 자체는 1건만 처리한다.
    """
    try:
        import pymupdf
    except ImportError:
        return None

    # 프로젝트 tessdata/ 에 한글 학습 데이터가 있으면 우선 사용
    local_tessdata = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tessdata")
    job_id = job_control.current_job()

    doc = pymupdf.open(stream=data, filetype="pdf")
    images = []
    try:
        count = min(len(doc), ocr_max_pages, sample_pages or ocr_max_pages)
        for i in range(count):
            job_control.raise_if_cancelled(job_id)
            pix = doc[i].get_pixmap(dpi=dpi)
            images.append(pix.tobytes("png"))
    finally:
        doc.close()

    workers = ocr_workers()
    if workers <= 1 or len(images) <= 1:
        parts = []
        for image in images:
            job_control.raise_if_cancelled(job_id)
            try:
                parts.append(ocr_runner.run(
                    image, local_tessdata, job_id=job_id))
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
            for image in images:
                job_control.raise_if_cancelled(job_id)
                futures.append(executor.submit(
                    ocr_runner.run, image, local_tessdata, 0.15, job_id))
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
        self.con = sqlite3.connect(path, timeout=60)
        self.con.row_factory = sqlite3.Row

    def company_key(self, value):
        """법인 표기와 공장 접미사를 비교하기 위한 업체 키."""
        key = clean(value)
        if key.startswith("주"):
            key = key[1:]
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

    def _candidate_score(self, product, flat, token):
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
            ratio = len(token) / max(name_len, 1)
            score = min(0.86, max(0.34, ratio * 0.95))
            reasons.append("제품명 일부 일치")
        else:
            return 0, [], False

        company_m = clean(product.get("company_match") or "")
        if len(company_m) >= 2 and company_m in flat:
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

        if name_len <= 3 and not context:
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

        # 문서에 업체명이 그대로 있으면 그 업체 제품도 후보에 넣는다.
        seeded_before = set(candidate_map)
        for company_clean in _companies_in_text(self, flat):
            rows = self.con.execute(
                "SELECT * FROM products WHERE company_match = ? LIMIT 30",
                (company_clean,)).fetchall()
            collect(rows, company_clean)
        seeded_new = set(candidate_map) - seeded_before

        scored = []
        for pid in candidate_order:
            entry = candidate_map[pid]
            product = entry["product"]
            company_clean = clean(product.get("company_match") or "")
            name_clean = clean(product.get("name_match") or "")
            best_score = 0
            best_reasons = []
            best_context = False
            best_query = ""
            def _score_token(tok):
                t = clean(tok)
                score, reasons, context = self._candidate_score(product, flat, t)
                if score <= 0:
                    return 0, reasons, context
                # 업체명 토큰만으로는 특정 제품을 확정하지 않는다. 제품명 전체가
                # 문서에 있거나 모델명이 맞는 경우가 아니면 임계값 아래로 낮춘다.
                token_is_company = bool(t) and (
                    t in company_clean or company_clean in t)
                if (token_is_company and name_clean not in flat
                        and "모델명 일치" not in reasons):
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
                scored.append({
                    "product": product, "query": best_query,
                    "match_score": best_score,
                    "reasons": best_reasons, "context": best_context,
                    "company_hit": "업체명 일치" in best_reasons,
                    "model_hit": "모델명 일치" in best_reasons,
                })
        if not scored:
            return None, None

        # 업체명/모델명이 문서에 있고 점수가 임계값 이상인 후보를 이름만 맞는 후보보다 우선한다.
        scored.sort(key=lambda x: (
            bool((x["company_hit"] or x["model_hit"])
                 and x["match_score"] >= threshold),
            x["match_score"],
            len(clean(x["product"].get("name_match") or "")),
            x["product"].get("n_sources") or 0,
        ), reverse=True)
        candidates = []
        seen_ids = set()
        for item in scored:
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
            x["company_hit"], x["model_hit"], x["cert_count"],
            x["product"].get("n_sources") or 0,
        ), reverse=True)
        top = same_name[0]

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
        """같은 제품명과 같은 법인의 공장별 레코드에서 인증을 함께 모은다."""
        name_m = product.get("name_match")
        if not name_m:
            return []
        certs = []
        rows = self.con.execute(
            "SELECT id, company_match FROM products WHERE name_match = ? AND id != ?",
            (name_m, product["id"])).fetchall()
        for row in rows:
            if self.same_company_family(product.get("company_match"), row["company_match"]):
                certs.extend(self.product_certs(row["id"]))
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
    if cert.get("scheme") not in meta["schemes"]:
        return False
    cert_type = (cert.get("cert_type") or "").strip()
    reason = (cert.get("cert_reason") or "").strip()
    wanted_type = (meta.get("cert_type") or "").strip()
    if wanted_type and wanted_type not in cert_type and wanted_type not in reason:
        return False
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
            results.append(dict(
                base, verdict="확인",
                reason="공식 인증 확인: {} {} (~{})".format(
                    cert.get("scheme"), cert.get("cert_no") or "-", cert.get("cert_end") or "-"),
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


_COMPANY_MATCHES_CACHE = None


def _companies_in_text(db, flat):
    """본문에 그대로 등장하는 DB 업체명(company_match) 목록."""
    global _COMPANY_MATCHES_CACHE
    if _COMPANY_MATCHES_CACHE is None:
        try:
            rows = db.con.execute(
                "SELECT DISTINCT company_match FROM products").fetchall()
            _COMPANY_MATCHES_CACHE = [
                r[0] for r in rows if r[0] and len(r[0]) >= 4]
        except Exception:
            return []
    found = [c for c in _COMPANY_MATCHES_CACHE if c in flat]
    found.sort(key=len, reverse=True)
    return found[:5]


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


def _identify_page_product(page_text, candidates, db):
    """한 쪽의 텍스트로 제품을 식별한다. 확실하지 않으면 None (이전 제품 유지)."""
    flat = clean(page_text)
    if not flat:
        return None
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
            score, reasons, _ctx = db._candidate_score(product, flat, t)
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
    companies = _companies_in_text(db, flat)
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
        pid = _identify_page_product(page_text, candidates, db)
        if pid is not None:
            current = pid
        page_product.append(current)
    identified = {pid for pid in page_product if pid is not None}
    if len(identified) < 2:
        return None

    by_id = {p["id"]: p for p in candidates}
    groups = []
    group_by_key = {}
    for index, pid in enumerate(page_product):
        if pid not in group_by_key:
            group = {"product_id": pid, "pages": [], "texts": []}
            group_by_key[pid] = group
            groups.append(group)
        group_by_key[pid]["pages"].append(index + 1)
        group_by_key[pid]["texts"].append(page_texts[index])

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
