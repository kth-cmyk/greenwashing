# -*- coding: utf-8 -*-
"""수집 공통 설정, 인증번호 정규화, 반영 우선순위 판정.

우선순위 원칙:
  기준일이 최신인 자료가 이긴다.
  같은 기준일이면 파일 > 크롤링 > API.
  수동 파일도 같은 규칙을 따른다. 최신이면 API보다 우선한다.
  오래된 자료는 --force-older 없이는 반영하지 않는다.
"""

import json
import os
import re
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "greenwashing.db")
INBOX_DIR = os.path.join(ROOT, "inbox")
RAW_DIR = os.path.join(ROOT, "data", "raw")
LOG_DIR = os.path.join(ROOT, "logs")
CONFIG_PATH = os.path.join(ROOT, "config.local.json")

TODAY = datetime.now().strftime("%Y-%m-%d")

SCHEME_LABEL = "환경표지"
SCHEME_GR = "GR"
SCHEME_EPD = "환경성적표지"
SCHEME_EPD_MRA = "환경성적표지-MRA"
SCHEME_HB = "HB마크"
SCHEME_ENERGY = "에너지소비효율"

GROUPS = {
    "mat": {
        "name": "에코스퀘어 건설자재정보 DB",
        "scheme": SCHEME_GR,
        "priority": 10,
        "prefixes": ("건설자재", "mat", "greeninfo"),
        "api": {
            "namespace": "15067983",
            "uddi": "uddi:aaf1b2b0-fbba-498c-8c5d-cf3e08cda3f6",
        },
    },
    "label": {
        "name": "에코스퀘어 환경표지 인증제품",
        "scheme": SCHEME_LABEL,
        "priority": 20,
        "prefixes": ("환경표지", "label", "envmark"),
        "api": {
            "namespace": "15043624",
            "uddi": "uddi:6fe0ce57-cd51-4d0b-a487-9d4d7bedf0b9",
        },
    },
    "epd": {
        "name": "에코스퀘어 환경성적표지",
        "scheme": SCHEME_EPD,
        "priority": 30,
        "prefixes": ("환경성적표지", "epd", "lci"),
        "api": {
            "namespace": "15089157",
            "uddi": "uddi:38ef0597-93e0-4fde-8389-db0b624791e3",
        },
    },
    "kaca": {
        "name": "KACA 친환경 건축자재(HB)",
        "scheme": SCHEME_HB,
        "priority": 40,
        "prefixes": ("HB", "kaca", "hb"),
        "api": None,
    },
    "energy": {
        "name": "한국에너지공단 에너지소비효율",
        "scheme": SCHEME_ENERGY,
        "priority": 50,
        "prefixes": ("에너지", "energy"),
        "api": {
            "namespace": "B553530",
            "endpoints": {
                "창세트": "EEP_18_LIST",
                "변압기": "EEP_26_LIST",
                "삼상유도전동기": "EEP_27_LIST",
                "멀티전기히트펌프시스템": "EEP_29_LIST",
            },
        },
    },
}

CHANNELS = {
    "mat_file": ("mat", "file"),
    "mat_api": ("mat", "api"),
    "label_file": ("label", "file"),
    "label_api": ("label", "api"),
    "epd_file": ("epd", "file"),
    "epd_api": ("epd", "api"),
    "kaca_crawl": ("kaca", "crawl"),
    "energy_api": ("energy", "api"),
}

KIND_RANK = {"api": 1, "crawl": 2, "file": 3}


def now_iso():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def load_service_key():
    key = os.environ.get("ODCLOUD_SERVICE_KEY", "").strip()
    if key:
        return key
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            key = str(data.get("odcloud_service_key", "")).strip()
        except Exception:
            key = ""
    if not key:
        raise SystemExit(
            "ODCLOUD_SERVICE_KEY 환경변수나 config.local.json의 "
            "odcloud_service_key가 필요합니다."
        )
    return key


def norm_text(value):
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none", "nat"):
        return ""
    return " ".join(text.split())


def norm_match(value):
    text = norm_text(value).upper()
    return "".join(ch for ch in text if ch.isalnum())


def parse_date(value):
    """여러 표기 → YYYY-MM-DD. 실패하면 빈 문자열."""
    text = norm_text(value)
    if not text:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", text):
        return text.replace(".", "-")
    if re.fullmatch(r"\d{8}", text):
        return "{}-{}-{}".format(text[:4], text[4:6], text[6:8])
    match = re.search(
        r"(20\d{2})\s*[.\-/년]?\s*(\d{1,2})\s*[.\-/월]?\s*(\d{1,2})", text)
    if match:
        return "{}-{:02d}-{:02d}".format(
            match.group(1), int(match.group(2)), int(match.group(3))
        )
    return ""


def date_from_filename(path):
    name = os.path.basename(path)
    match = re.search(r"(20\d{2})[.\-_]?(\d{2})[.\-_]?(\d{2})", name)
    if not match:
        return ""
    return "{}-{}-{}".format(match.group(1), match.group(2), match.group(3))


def basis_from_file(path):
    """파일명의 날짜, 없으면 파일 수정일."""
    found = date_from_filename(path)
    if found:
        return found
    return datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d")


def normalize_cert(scheme, value):
    """인증번호 비교 키. 스킴별 접두사와 표기 차이를 흡수한다."""
    text = norm_text(value).upper()
    if not text:
        return ""

    if scheme in (SCHEME_EPD, SCHEME_EPD_MRA):
        text = re.sub(r"^(환경성적표지|저탄소제품|탄소발자국)", "", text)
        text = text.replace("호", "").replace(" ", "")
        parts = []
        for part in text.split("-"):
            part = re.sub(r"[^0-9A-Z]", "", part)
            if part.isdigit():
                part = str(int(part))
            if part:
                parts.append(part)
        return "-".join(parts)

    text = text.replace("호", "").replace(" ", "")
    text = re.sub(r"\(.*?\)", "", text)

    if scheme == SCHEME_GR:
        text = re.sub(r"^GR", "", text)
        text = re.sub(r"[^0-9A-Z]", "", text)
        if text.isdigit():
            text = text.lstrip("0") or "0"
        return "GR" + text

    if scheme == SCHEME_HB:
        return re.sub(r"[^0-9A-Z]", "", text)

    if scheme == SCHEME_ENERGY:
        return text

    text = re.sub(r"[^0-9A-Z]", "", text)
    if text.isdigit():
        text = text.lstrip("0") or "0"
    return text


def make_cert_key(scheme, cert_no):
    normalized = normalize_cert(scheme, cert_no)
    if not normalized:
        return ""
    return "{}::{}".format(scheme, normalized)


def cert_match_value(cert_key):
    """engine.clean과 같은 비교값. 하이픈 없이 영숫자만 남긴다."""
    if not cert_key or "::" not in cert_key:
        return ""
    value = cert_key.split("::", 1)[1].upper()
    return "".join(ch for ch in value if ch.isalnum())


def lookup_values(value):
    """인증번호 입력에서 DB 비교 후보를 만든다.

    '환경성적표지2023-579호', '제 2022-158호'처럼 접두사·하이픈·'호'가
    붙어도 cert_match와 맞도록 여러 표기를 돌려준다.
    """
    text = norm_text(value)
    if not text:
        return set()
    values = set()

    def ascii_alnum(raw):
        return "".join(
            ch for ch in raw.upper() if ch.isascii() and ch.isalnum())

    generic = ascii_alnum(text)
    if generic:
        values.add(generic)
    for scheme in (SCHEME_LABEL, SCHEME_GR, SCHEME_EPD, SCHEME_EPD_MRA,
                   SCHEME_HB, SCHEME_ENERGY):
        normalized = normalize_cert(scheme, text)
        if normalized:
            candidate = ascii_alnum(normalized)
            if candidate:
                values.add(candidate)
    return values


def decide_apply(new_basis, new_kind, current_basis, current_kind,
                 same_hash=False):
    """(반영 가능, 사유)를 돌려준다."""
    if not new_basis:
        return False, "기준일 없음"
    if not current_basis:
        return True, "첫 반영"
    if new_basis > current_basis:
        return True, "최신 기준일"
    if new_basis < current_basis:
        return False, "현재 {}보다 오래됨".format(current_basis)
    if same_hash:
        return False, "같은 파일, 변경 없음"
    new_rank = KIND_RANK.get(new_kind, 0)
    cur_rank = KIND_RANK.get(current_kind, 0)
    if new_rank > cur_rank:
        return True, "같은 기준일, 파일 우선"
    if new_rank == cur_rank:
        return True, "같은 기준일, 수정본"
    return False, "같은 기준일, 낮은 우선순위"


def group_authority(con, group):
    rows = con.execute(
        "SELECT source_id, basis_date, kind, is_authoritative "
        "FROM source_registry WHERE source_group = ?",
        (group,),
    ).fetchall()
    best = None
    for source_id, basis_date, kind, _ in rows:
        key = (basis_date or "", KIND_RANK.get(kind, 0))
        if best is None or key > best[0]:
            best = (key, source_id, basis_date or "", kind or "")
    if best is None:
        return None
    return {
        "source_id": best[1],
        "basis_date": best[2],
        "kind": best[3],
    }


def ensure_dirs():
    for path in (INBOX_DIR, RAW_DIR, LOG_DIR):
        os.makedirs(path, exist_ok=True)
