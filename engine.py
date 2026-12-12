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
MAX_PDF_PAGES = 60
MAX_OCR_PAGES = 6
OCR_DPI = 200
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_SCAN_BYTES = 30 * 1024 * 1024


def ocr_workers():
    """동시에 돌릴 OCR 페이지 수. 기본 2, 환경변수로 조정 (1~4)."""
    try:
        value = int(os.environ.get("GREENWASH_OCR_WORKERS", "2"))
    except (TypeError, ValueError):
        value = 2
    return max(1, min(4, value))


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
    """처리 전에 쪽수·용량과 텍스트/스캔 유형을 빠르게 확인한다.

    - 텍스트 PDF: MAX_PDF_PAGES / MAX_PDF_BYTES 초과 시 차단
    - 스캔 PDF: MAX_OCR_PAGES / MAX_SCAN_BYTES 초과 시 차단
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

        if is_text:
            if total > MAX_PDF_PAGES:
                raise pdf_limit_error(True, total)
        else:
            if size > MAX_SCAN_BYTES:
                raise pdf_size_error(False, size)
            if total > MAX_OCR_PAGES:
                raise pdf_limit_error(False, total)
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
    (r"방수|방습|WATERPROOF|WATER-?REPELLENT",
     "방수·방습 주장", "방수 및 방습 시험성적서"),
    (r"단열|보온|열전도|INSULAT",
     "단열·보온 주장", "열전도율 시험성적서"),
    (r"흡음|차음|방음|SOUND-?ABSORB|ACOUSTIC",
     "흡음·차음 주장", "흡음률 및 차음성능 시험성적서"),
    (r"난연|불연|FLAME-?RETARD|NON-?COMBUST",
     "난연·불연 주장", "난연 및 불연 성능 시험성적서"),
    (r"내구|내후|DURAB|WEATHER-?RESIST",
     "내구·내후 주장", "내구성 및 내후성 시험성적서"),
    (r"경량|시공성|LIGHTWEIGHT|EASY-?INSTALL",
     "경량·시공성 주장", "경량 및 시공성 시험성적서"),
    (r"고강도|구조성|HIGH-?STRENGTH",
     "고강도·구조성 주장", "강도 및 구조성 시험성적서"),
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
                "text_pages": text_pages, "ocr_pages": 0}

    # 스캔 이미지 PDF → OCR 시도 (엔진 미설치 시 method="none")
    job_control.raise_if_cancelled()
    ocr_text = _ocr_pdf_bytes(data, text_pages, ocr_max_pages, dpi)
    if ocr_text is None or not ocr_text.strip():
        return {"text": text, "method": "none", "pages": total,
                "text_pages": text_pages, "ocr_pages": 0}
    return {"text": repair_doubled(ocr_text), "method": "ocr", "pages": total,
            "text_pages": text_pages,
            "ocr_pages": min(total, max_pages, ocr_max_pages)}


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
        return "\n".join(parts)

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
    return "\n".join(parts)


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

        candidates = []
        seen = set()

        def collect(rows, token):
            for r in rows:
                if r["id"] in seen:
                    continue
                seen.add(r["id"])
                candidates.append((dict(r), token, clean(token)))

        for tok in useful[:40]:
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
            if len(candidates) >= 800:
                break

        # 띄어쓰기로 나뉜 제품명은 2~3개 연속 단어를 묶어 다시 찾는다.
        if len(candidates) < 200:
            words = re.findall(r"[가-힣A-Za-z0-9]{2,}", text)
            phrases = []
            for size in (3, 2):
                for start in range(max(0, len(words) - size + 1)):
                    phrase = clean("".join(words[start:start + size]))
                    if len(phrase) >= 4 and phrase not in phrases:
                        phrases.append(phrase)
            for phrase in phrases[:80]:
                rows = self.con.execute(
                    "SELECT * FROM products WHERE name_match LIKE ? LIMIT 20",
                    ("%" + phrase + "%",)).fetchall()
                collect(rows, phrase)

        # 업체명으로도 후보를 찾아, 짧거나 흔한 제품명의 누락을 줄인다.
        company_tokens = sorted(
            {token for token in re.findall(r"[가-힣A-Za-z0-9]{3,}", text)},
            key=len, reverse=True)[:8]
        for token in company_tokens:
            t = clean(token)
            rows = self.con.execute(
                "SELECT * FROM products WHERE company_match LIKE ? LIMIT 30",
                ("%" + t + "%",)).fetchall()
            collect(rows, token)

        scored = []
        for product, tok, t in candidates:
            score, reasons, context = self._candidate_score(product, flat, t)
            if score > 0:
                scored.append({
                    "product": product, "query": tok, "match_score": score,
                    "reasons": reasons, "context": context,
                    "company_hit": "업체명 일치" in reasons,
                    "model_hit": "모델명 일치" in reasons,
                })
        if not scored:
            return None, None

        scored.sort(key=lambda x: (
            x["match_score"],
            len(clean(x["product"].get("name_match") or "")),
            x["product"].get("n_sources") or 0,
        ), reverse=True)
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
            }

        best = {
            "product": top["product"], "query": top["query"],
            "match_score": round(top["match_score"], 3),
            "ambiguous": False, "reasons": top["reasons"],
        }
        if best["match_score"] >= threshold:
            return best, None
        return None, {
            "product": top["product"], "query": top["query"],
            "match_score": best["match_score"], "ambiguous": False,
            "candidate_count": len(companies),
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


def verify_text(text, db=None):
    """카탈로그 텍스트 1건을 검증하고 결과 dict를 돌려준다."""
    own_db = db is None
    if db is None:
        db = DB()

    as_of = today()
    text = repair_doubled(str(text))
    language = detect_language(text)

    # 1) 제품 식별
    best, partial = db.find_product(text)
    product = None
    certs = []
    if best:
        product = best["product"]
        certs = db.product_certs(product["id"])

    # 2) 인증번호 직접 언급 확인
    cert_nos = extract_cert_numbers(text)
    cert_no_hit = None
    for no in cert_nos:
        hit = db.find_by_cert_no(no)
        if hit:
            cert_no_hit = hit
            if product is None:
                product = hit
                certs = db.product_certs(hit["id"])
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

    cert_items = []
    for cert in certs:
        item = {k: cert.get(k) for k in
                ("scheme", "cert_no", "cert_start", "cert_end", "cert_reason",
                 "cert_type", "status", "cancel_date", "cancel_reason", "cancel_source")}
        item.update(taxonomy.classify_scheme(
            cert.get("scheme"), cert.get("cert_type"), cert.get("cert_reason")))
        cert_items.append(item)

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
            "partial": ({
                "name": partial["product"]["name"],
                "company": partial["product"].get("company"),
                "score": partial["match_score"],
                "ambiguous": partial.get("ambiguous", False),
                "candidate_count": partial.get("candidate_count", 0),
            } if partial else None),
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
