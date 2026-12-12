# -*- coding: utf-8 -*-
"""DB 전체 업체(6,241개+)의 영문 표기명·도메인·사업자등록번호 별칭 사전을 구축한다.

출처:
1. greenwashing.db 내부 (괄호 영문명 분리, 법인·공장명 정규화, ecs_* 사업자등록번호)
2. KRX KIND 상장법인 공식 목록 (공식 홈페이지 도메인)
3. Wikidata 한국 기업 공식 영문명·도메인 (CC0 공개 데이터)
4. 국립국어원 로마자 표기 + 영문 이니셜 한글 발음 변환 (전체 DB 업체 자동 커버)

생성 파일: data/company_aliases.json
"""
import json
import os
import re
import sqlite3
import ssl
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "greenwashing.db")
OUT_PATH = os.path.join(BASE, "data", "company_aliases.json")

_CORP_NOISE_RE = re.compile(
    r"\(주\)|\(유\)|\(합\)|\(사\)|\(재\)|\(자\)|㈜|주식회사|유한회사|합자회사|합명회사|사단법인|재단법인"
    r"|영농조합법인|농업회사법인|협동조합"
)
_FACTORY_RE = re.compile(
    r"/[^/]*(?:공장|사업소|지점|지사).*$"
    r"|\([^)]*(?:공장|사업소|지점|지사)[^)]*\)"
    r"|(?:\s+|[가-힣]{2,})(?:제?\d?공장|사업소|지점|지사)$"
)
_TRAILING_FACTORY_RE = re.compile(
    r"(?:\s+[가-힣0-9A-Za-z]{1,6}(?:제?\d?공장|사업소|지점|지사))$"
)
_EN_CORP_RE = re.compile(
    r"\b(?:co\.?,?\s*ltd\.?|inc\.?|corp\.?|corporation|company|limited|ltd\.?|llc|gmbh|"
    r"group|holdings|korea|industries|industrial|manufacturing|construction|materials|building)\b",
    re.I,
)

# 카탈로그 일반 영어 단어와 겹쳐 오탐을 유발할 수 있는 영문 토큰 제외
_EN_STOPWORDS = {
    "LIVE", "BING", "CORE", "BEST", "HOME", "PLUS", "TECH", "LINE", "LIFE", "STAR",
    "GREEN", "BLUE", "GOLD", "WOOD", "STONE", "WALL", "FLOOR", "PAINT", "STEEL", "GLASS",
    "BOARD", "BLOCK", "TILE", "PIPE", "DOOR", "WINDOW", "ROOF", "COAT", "SEAL", "BOND",
    "WATER", "POWER", "LIGHT", "SMART", "ECO", "NATURE", "CLEAN", "PURE", "SAFE", "FIRE",
    "ZERO", "FREE", "MAX", "PRO", "SUPER", "ULTRA", "PRIME", "FIRST", "TOTAL", "GLOBAL",
    "WORLD", "KOREA", "SEOUL", "BUSAN", "UNION", "SYSTEM", "DESIGN", "HOUSE", "SPACE",
    "ENERGY", "CARBON", "AIR", "BIO", "NANO", "MICRO", "MEGA", "HIGH", "LOW", "NEW",
    "ART", "COLOR", "WHITE", "BLACK", "GRAY", "GREY", "RED", "SOFT", "HARD", "FLEX",
    "SOLAR", "HEAT", "COOL", "SOUND", "FOAM", "WOOL", "FIBER", "PANEL", "SHEET", "FILM",
    "TAPE", "GLUE", "MORTAR", "CEMENT", "CONCRETE", "BRICK", "SAND", "CLAY", "LIME",
    "METAL", "IRON", "ZINC", "ALUMINUM", "COPPER", "PLASTIC", "RESIN", "ACRYL", "SILICON",
    "SILICONE", "POLY", "VINYL", "PAPER", "KRAFT", "MESH", "GRID", "FRAME", "BASE", "TOP",
    "SIDE", "FRONT", "BACK", "LEFT", "RIGHT", "CENTER", "MAIN", "SUB", "TYPE", "GRADE",
    "CLASS", "LEVEL", "CODE", "SPEC", "DATA", "INFO", "GUIDE", "MANUAL", "INDEX", "PAGE",
    "TEST", "CERT", "MARK", "LABEL", "CHECK", "PASS", "FAIL", "GOOD", "GREAT", "FINE",
    "RICH", "KING", "ACE", "ONE", "TWO", "THREE", "FOUR", "FIVE", "TEN", "ALL", "ANY",
    "NAVER", "DAUM", "GOOGLE", "KAKAO", "TISTORY", "BLOG", "CAFE", "SHOP", "MALL", "STORE",
    "COM", "NET", "ORG", "GOV", "EDU", "WEB", "APP", "API", "PDF", "HTML", "HTTP", "HTTPS",
}

# 영문 알파벳 -> 표준 한글 발음 (KCC->케이씨씨, LX->엘엑스, L&C->엘앤씨 등)
ALPHA_TO_KO = {
    "A": "에이", "B": "비", "C": "씨", "D": "디", "E": "이", "F": "에프",
    "G": "지", "H": "에이치", "I": "아이", "J": "제이", "K": "케이", "L": "엘",
    "M": "엠", "N": "엔", "O": "오", "P": "피", "Q": "큐", "R": "알",
    "S": "에스", "T": "티", "U": "유", "V": "브이", "W": "더블유", "X": "엑스",
    "Y": "와이", "Z": "제트", "&": "앤",
}

# 한글 초성/중성/종성 -> 국립국어원 표준 로마자
_CHOSEONG = [
    "G", "KK", "N", "D", "TT", "R", "M", "B", "PP", "S",
    "SS", "", "J", "JJ", "CH", "K", "T", "P", "H",
]
_JUNGSEONG = [
    "A", "AE", "YA", "YAE", "EO", "E", "YEO", "YE", "O", "WA",
    "WAE", "OE", "YO", "U", "WO", "WE", "WI", "YU", "EU", "UI", "I",
]
_JONGSEONG = [
    "", "K", "K", "K", "N", "N", "N", "T", "L", "L", "L", "L", "L", "L", "L", "L",
    "M", "P", "P", "T", "T", "NG", "T", "T", "K", "T", "P", "T",
]

# 흔한 산업 접미사 (영문 표기 매칭 시 핵심 어근 생성용)
_KO_BIZ_WORDS = {
    "콘크리트": "CONCRETE",
    "페인트": "PAINT",
    "시멘트": "CEMENT",
    "글라스": "GLASS",
    "홈데코": "HOMEDECO",
    "하우시스": "HAUSYS",
    "스틸": "STEEL",
    "석고보드": "GYPSUM",
    "인슐레이션": "INSULATION",
    "실란트": "SEALANT",
    "세라믹": "CERAMIC",
    "케미칼": "CHEMICAL",
    "케미컬": "CHEMICAL",
    "시스템": "SYSTEM",
    "테크": "TECH",
    "산업": "",
    "기업": "",
    "공업": "",
    "건재": "",
    "건설": "",
    "소재": "",
    "화학": "CHEM",
    "제철": "STEEL",
    "제강": "STEEL",
    "전자": "ELECTRONICS",
    "전기": "ELECTRIC",
    "전선": "CABLE",
    "에너지": "ENERGY",
    "실리콘": "SILICONE",
    "라이팅": "LIGHTING",
}


def clean_alnum(s):
    return "".join(ch for ch in re.sub(r"\s+", "", str(s or "")).upper() if ch.isalnum())


def normalize_ko_core(company):
    """법인 표기·공장명·괄호 영문명을 제거한 순수 핵심 업체명."""
    s = str(company or "").strip()
    s = re.sub(r"/[^/]*(?:공장|사업소|지점|지사).*$", "", s)
    s = re.sub(r"\([^)]*(?:공장|사업소|지점|지사)[^)]*\)", "", s)
    s = _TRAILING_FACTORY_RE.sub("", s)
    s = _CORP_NOISE_RE.sub("", s)
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"/.*$", "", s)
    return clean_alnum(s)


_KO_PHONETIC_TOKENS = [
    ("더블유", "W"), ("에이치", "H"), ("에이", "A"), ("에프", "F"),
    ("제이", "J"), ("케이", "K"), ("에스", "S"), ("브이", "V"),
    ("엑스", "X"), ("와이", "Y"), ("제트", "Z"),
    ("씨", "C"), ("디", "D"), ("엘", "L"), ("엠", "M"), ("엔", "N"),
    ("큐", "Q"), ("앤", "N"), ("비", "B"), ("이", "E"), ("지", "G"),
    ("오", "O"), ("피", "P"), ("알", "R"), ("티", "T"), ("유", "U"),
]
_STRONG_PHONETIC = {
    "더블유", "에이치", "에이", "에프", "제이", "케이", "에스", "브이",
    "엑스", "와이", "제트", "씨", "엘", "엠", "엔", "큐", "앤",
}
_KO_PHONETIC_RE = re.compile(
    "(?:" + "|".join(re.escape(k) for k, _ in _KO_PHONETIC_TOKENS) + "){2,}"
)
_KO_PHONETIC_MAP = dict(_KO_PHONETIC_TOKENS)
_KO_PHONETIC_ONE_RE = re.compile(
    "|".join(re.escape(k) for k, _ in _KO_PHONETIC_TOKENS)
)


def ko_phonetic_to_alpha(text):
    """한글로 적힌 영문 이니셜(케이씨씨→KCC, 엘앤씨→LNC, 엘엑스→LX)을 영문 약어로 복원."""
    def repl(match):
        chunk = match.group(0)
        parts = _KO_PHONETIC_ONE_RE.findall(chunk)
        if len(parts) < 2 or not any(p in _STRONG_PHONETIC for p in parts):
            return chunk
        return "".join(_KO_PHONETIC_MAP[p] for p in parts)
    return _KO_PHONETIC_RE.sub(repl, str(text or ""))


def romanize_variants(core):
    """한글 업체 핵심어에서 표준 로마자 + 관용 표기 변형 집합을 자동 생성한다."""
    variants = set()
    stems = [core]
    # 산업·법인 접미사 제거 어근도 함께 로마자화 (예: 삼화페인트공업 -> 삼화페인트)
    for suf in ("공업", "산업", "기업", "건재", "건설", "소재", "실업", "물산", "상사", "통상", "종합"):
        if core.endswith(suf) and len(core) - len(suf) >= 3:
            stems.append(core[:-len(suf)])
    for stem in stems:
        # 원본 한글 + 한글발음 이니셜 영문 복원(현대엘앤씨 -> 현대LNC) 둘 다 로마자화
        forms = {stem, ko_phonetic_to_alpha(stem)}
        for form in forms:
            rom = romanize_hangul(form)
            if not rom:
                continue
            candidates = {rom}
            # 흔한 한국 기업 관용 로마자 변형 규칙 (일반 음운 규칙)
            if "HYEONDAE" in rom:
                candidates.add(rom.replace("HYEONDAE", "HYUNDAI"))
            if "EO" in rom:
                candidates.add(rom.replace("EO", "U"))
            if "HWA" in rom:
                candidates.add(rom.replace("HWA", "WHA"))
            if "RU" in rom:
                candidates.add(rom.replace("RU", "ROO"))
            if "DAEU" in rom:
                candidates.add(rom.replace("DAEU", "DAEWOO"))
            if "DUSAN" in rom:
                candidates.add(rom.replace("DUSAN", "DOOSAN"))
            if "LNC" in rom:
                candidates.add(rom.replace("LNC", "LC"))
            for cand in list(candidates):
                if "HYEONDAE" in cand:
                    candidates.add(cand.replace("HYEONDAE", "HYUNDAI"))
                if "EO" in cand:
                    candidates.add(cand.replace("EO", "U"))
            for cand in candidates:
                if _valid_en_alias(cand) and len(cand) >= 6:
                    variants.add(cand)
    return variants


def alpha_initials_to_ko(text):
    """영문 이니셜(예: KCC, L&C, LX)을 한글 발음(케이씨씨, 엘앤씨, 엘엑스)으로 변환."""
    def repl(match):
        token = match.group(0).upper()
        # 2~5자 대문자 약어(또는 L&C 형태)만 변환
        letters = [ch for ch in token if ch in ALPHA_TO_KO]
        if not (2 <= len(letters) <= 5):
            return token
        return "".join(ALPHA_TO_KO[ch] for ch in letters)
    return re.sub(r"(?<![A-Za-z])[A-Z](?:&?[A-Z]){1,4}(?![A-Za-z])", repl, text)


def romanize_hangul(text):
    """한글 문자열을 표준 로마자 대문자로 변환한다 (산업 외래어는 영문 단어로 치환)."""
    s = str(text or "")
    # 외래어/산업어 먼저 치환 (예: 콘크리트->CONCRETE, 홈데코->HOMEDECO)
    for ko_word, en_word in sorted(_KO_BIZ_WORDS.items(), key=lambda x: len(x[0]), reverse=True):
        if ko_word in s and en_word:
            s = s.replace(ko_word, en_word)
    out = []
    for ch in s:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            idx = code - 0xAC00
            cho = idx // 588
            jung = (idx % 588) // 28
            jong = idx % 28
            out.append(_CHOSEONG[cho] + _JUNGSEONG[jung] + _JONGSEONG[jong])
        elif ch.isalnum():
            out.append(ch.upper())
    return "".join(out)


def _valid_en_alias(token):
    if not token or token in _EN_STOPWORDS:
        return False
    if len(token) < 3 or len(token) > 28:
        return False
    if not re.search(r"[A-Z]{2,}", token):
        return False
    if token.isdigit():
        return False
    return True


def _extract_parenthetical_en(company):
    aliases = set()
    for grp in re.findall(r"\(([^)]+)\)", str(company or "")):
        if not re.search(r"[A-Za-z]{2,}", grp):
            continue
        stripped = _EN_CORP_RE.sub("", grp)
        c1 = re.sub(r"[^A-Za-z0-9]", "", stripped).upper()
        c2 = re.sub(r"[^A-Za-z0-9]", "", grp).upper()
        for cand in (c1, c2):
            if _valid_en_alias(cand):
                aliases.add(cand)
        # 첫 영문 브랜드 토큰 (예: KNAUF GYPSUM -> KNAUF)
        words = [w.upper() for w in re.findall(r"[A-Za-z]{4,}", stripped)]
        if words and _valid_en_alias(words[0]):
            aliases.add(words[0])
    return aliases


def _fetch_krx_domains():
    """KRX KIND 상장법인 목록에서 (정규화 한글명 -> 도메인 영문 토큰) 수집."""
    ctx = ssl._create_unverified_context()
    hdrs = {"User-Agent": "Mozilla/5.0"}
    url = "https://kind.krx.co.kr/corpgeneral/corpList.do?method=download&searchType=13"
    result = {}
    try:
        raw = urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=15, context=ctx).read()
        html = raw.decode("euc-kr", errors="ignore")
        trs = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.I | re.S)
        for tr in trs[1:]:
            tds = [re.sub(r"<[^>]+>", "", td).strip() for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.I | re.S)]
            if len(tds) < 9:
                continue
            comp_ko = tds[0]
            homepage = tds[8]
            if not homepage:
                continue
            m = re.search(r"(?:https?://)?(?:www\.)?([a-z0-9-]+)\.", homepage.lower())
            if not m:
                continue
            dom = re.sub(r"[^a-z0-9]", "", m.group(1)).upper()
            if not _valid_en_alias(dom) or len(dom) < 4:
                continue
            keys = {normalize_ko_core(comp_ko), normalize_ko_core(alpha_initials_to_ko(comp_ko))}
            for k in keys:
                if len(k) >= 2:
                    result.setdefault(k, set()).add(dom)
    except Exception as exc:
        print("KRX fetch warning:", exc)
    return result


def _fetch_wikidata_aliases():
    """Wikidata 한국 기업 공식 영문명·도메인 수집."""
    ctx = ssl._create_unverified_context()
    hdrs = {"User-Agent": "GreenwashVerifier/1.0 (student-research)"}
    queries = [
        """SELECT ?ko ?en ?site WHERE {
          ?item wdt:P17 wd:Q884 ; wdt:P31 wd:Q4830453 .
          ?item rdfs:label ?ko FILTER(LANG(?ko) = "ko") .
          ?item rdfs:label ?en FILTER(LANG(?en) = "en") .
          OPTIONAL { ?item wdt:P856 ?site . }
        } LIMIT 8000""",
        """SELECT ?ko ?en ?site WHERE {
          ?item wdt:P17 wd:Q884 ; wdt:P31 wd:Q891723 .
          ?item rdfs:label ?ko FILTER(LANG(?ko) = "ko") .
          ?item rdfs:label ?en FILTER(LANG(?en) = "en") .
          OPTIONAL { ?item wdt:P856 ?site . }
        } LIMIT 5000""",
        """SELECT ?ko ?en ?site WHERE {
          ?item wdt:P414 ?ex . VALUES ?ex { wd:Q495372 wd:Q491643 }
          ?item rdfs:label ?ko FILTER(LANG(?ko) = "ko") .
          ?item rdfs:label ?en FILTER(LANG(?en) = "en") .
          OPTIONAL { ?item wdt:P856 ?site . }
        } LIMIT 5000""",
    ]
    result = {}
    for idx, sparql in enumerate(queries):
        if idx > 0:
            time.sleep(2.0)
        try:
            u = "https://query.wikidata.org/sparql?format=json&query=" + urllib.parse.quote(sparql)
            raw = urllib.request.urlopen(urllib.request.Request(u, headers=hdrs), timeout=25, context=ctx).read().decode("utf-8")
            rows = json.loads(raw).get("results", {}).get("bindings", [])
            for b in rows:
                ko = b.get("ko", {}).get("value", "")
                en = b.get("en", {}).get("value", "")
                site = b.get("site", {}).get("value", "")
                keys = {normalize_ko_core(ko), normalize_ko_core(alpha_initials_to_ko(ko))}
                aliases = set()
                ec = re.sub(r"[^A-Za-z0-9]", "", _EN_CORP_RE.sub("", en)).upper()
                ef = re.sub(r"[^A-Za-z0-9]", "", en).upper()
                for cand in (ec, ef):
                    if _valid_en_alias(cand):
                        aliases.add(cand)
                if site:
                    m = re.search(r"https?://(?:www\.)?([a-z0-9-]+)\.", site.lower())
                    if m:
                        dom = re.sub(r"[^a-z0-9]", "", m.group(1)).upper()
                        if _valid_en_alias(dom) and len(dom) >= 4:
                            aliases.add(dom)
                if not aliases:
                    continue
                for k in keys:
                    if len(k) >= 2:
                        result.setdefault(k, set()).update(aliases)
        except Exception as exc:
            print("Wikidata fetch warning:", exc)
    return result


def build():
    con = sqlite3.connect(DB_PATH)
    db_rows = con.execute(
        "SELECT DISTINCT company, company_match FROM products WHERE company IS NOT NULL AND company_match IS NOT NULL"
    ).fetchall()

    # 1. 사업자등록번호 -> company_match 매핑 (ecs_label_products, ecs_epd_products)
    valid_cms = {cm for _, cm in db_rows}
    core_to_cms = {}
    for comp, cm in db_rows:
        c = normalize_ko_core(comp)
        if len(c) >= 2:
            core_to_cms.setdefault(c, set()).add(cm)
        ck = normalize_ko_core(alpha_initials_to_ko(comp))
        if len(ck) >= 2:
            core_to_cms.setdefault(ck, set()).add(cm)

    bno_to_cms = {}
    for tbl in ("ecs_label_products", "ecs_epd_products"):
        try:
            rows = con.execute(
                f"SELECT DISTINCT business_no, company_norm, company FROM {tbl} "
                "WHERE business_no IS NOT NULL AND business_no != ''"
            ).fetchall()
        except Exception:
            continue
        for bno, cnorm, comp in rows:
            digits = re.sub(r"\D", "", str(bno or ""))
            if len(digits) != 10:
                continue
            matched = set()
            if cnorm in valid_cms:
                matched.add(cnorm)
            alt = clean_alnum(comp)
            if alt in valid_cms:
                matched.add(alt)
            ecore = normalize_ko_core(comp)
            if ecore in core_to_cms and len(core_to_cms[ecore]) <= 8:
                matched |= core_to_cms[ecore]
            if matched:
                bno_to_cms.setdefault(digits, set()).update(matched)
    con.close()

    # 2. 외부 공개 출처 수집 (KRX + Wikidata)
    krx_map = _fetch_krx_domains()
    wd_map = _fetch_wikidata_aliases()

    # 3. DB 전체 6,241개 업체별 별칭 통합
    # alias_to_cms: 영문/도메인/별칭 -> [company_match, ...]
    alias_to_cms = {}
    stats = {
        "db_companies": len(db_rows),
        "krx_matched": 0,
        "wikidata_matched": 0,
        "paren_en_matched": 0,
        "romanized_added": 0,
        "business_nos": len(bno_to_cms),
    }

    # 코어 이름별로 매핑 (예: '삼화페인트공업' -> '삼화페인트' 접두 일치도 허용)
    def lookup_ext(ext_map, core):
        hits = set()
        if core in ext_map:
            hits |= ext_map[core]
        # 접미사(공업/산업/기업/주식회사) 뺀 단축형으로도 매칭 (3글자 이상)
        for suf in ("공업", "산업", "기업", "건재", "건설", "소재"):
            if core.endswith(suf) and len(core) - len(suf) >= 3:
                short = core[:-len(suf)]
                if short in ext_map:
                    hits |= ext_map[short]
        return hits

    for comp, cm in db_rows:
        core = normalize_ko_core(comp)
        core_ko = normalize_ko_core(alpha_initials_to_ko(comp))
        en_aliases = set()

        # (a) DB 괄호 영문명
        paren_en = _extract_parenthetical_en(comp)
        if paren_en:
            stats["paren_en_matched"] += 1
            en_aliases |= paren_en

        # (b) KRX 공식 홈페이지 도메인
        krx_hits = lookup_ext(krx_map, core) | lookup_ext(krx_map, core_ko)
        if krx_hits:
            stats["krx_matched"] += 1
            en_aliases |= krx_hits

        # (c) Wikidata 공식 영문명·도메인
        wd_hits = lookup_ext(wd_map, core) | lookup_ext(wd_map, core_ko)
        if wd_hits:
            stats["wikidata_matched"] += 1
            en_aliases |= wd_hits

        # (d) 자동 로마자 + 음운 변형 + 한글발음 이니셜 영문 복원 (6글자 이상)
        rom_vars = romanize_variants(core)
        if rom_vars:
            en_aliases |= rom_vars
            stats["romanized_added"] += 1

        for al in en_aliases:
            alias_to_cms.setdefault(al, set()).add(cm)

    # 서로 다른 업체 계열이 8개 초과로 겹치는 모호한 영문 토큰만 제거 (같은 회사의 공장 다수는 1개 계열로 계산)
    cm_to_core = {cm: normalize_ko_core(comp) for comp, cm in db_rows}
    filtered_aliases = {
        al: sorted(cms)
        for al, cms in sorted(alias_to_cms.items())
        if len({cm_to_core.get(c, c) for c in cms}) <= 8
    }
    bno_out = {k: sorted(v) for k, v in sorted(bno_to_cms.items())}

    payload = {
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "stats": {
            **stats,
            "total_en_aliases": len(filtered_aliases),
        },
        "alias_to_company_match": filtered_aliases,
        "business_no_to_company_match": bno_out,
    }
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print("Saved:", OUT_PATH)
    print(json.dumps(payload["stats"], ensure_ascii=False, indent=2))
    # Spot check key companies
    for test_al in (
        "BYUCKSAN", "KCCWORLD", "HANSOLHOMEDECO", "DONGWHA", "NOROOPAINT",
        "SAMHWAPAINT", "HYUNDAILNC", "KNAUF", "LXHAUSYS", "TOAMCONCRETE", "CHEONBOCONCRETE",
    ):
        print(f"  check {test_al:16s} -> {filtered_aliases.get(test_al, [])[:4]}")


if __name__ == "__main__":
    build()
