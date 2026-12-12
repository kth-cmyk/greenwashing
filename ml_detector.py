# -*- coding: utf-8 -*-
"""ML 모호 수사 후보 탐지.

규칙 엔진(주장 추출 + DB 근거 대조)과 별개로, 감성어휘가 든 문구 중
모호한 수사일 가능성을 확률로 제시한다. 최종 판정 등급에는 반영하지 않으며
사람 검토용 후보 목록으로만 쓴다. 모델이 없거나 로드 실패 시에도
검증 본 흐름이 깨지지 않도록 빈 결과를 돌려준다.
"""
import os
import re

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(BASE, "ml_model.joblib")
DEFAULT_THRESHOLD = 0.55

EMOTIVE = ["지구", "환경", "미래", "자연", "내추럴", "네이처", "그린", "에코", "깨끗",
           "건강", "쾌적", "지속가능", "친환경", "천연", "생명", "푸른", "맑은",
           "숨쉬", "치유", "회복", "순수", "유기농", "온난화", "탄소"]

# '아이'는 아이큐브·아이소핑크·아이디어 등과 겹치므로 어린이 문맥만 따로 확인한다.
_CHILD_WORD_RE = re.compile(r"(?:우리\s*)?아이(?:들|를|의|가|와|에게)|어린이")

# 친환경이 아닌 일반 공정·작업·시설 문맥의 '환경'과 화재 안전 문맥의 '생명'은 제외한다.
_NON_ECO_CONTEXT_RE = re.compile(
    r"(?:양생|제조|생산|작업|시공|근무|개발|운영|시스템|네트워크|설비|보행|보도|주차|물류|경영|시장|산업|유통|도시|현장|공장)\s*환경"
    r"|재산과\s*생명|생명과\s*재산|인명과\s*재산"
)

# MSDS(물질안전보건자료) 법정 항목·EPD 환경영향범주 정의·공식 인증사유 문구는 광고 수사가 아니다.
_BOILERPLATE_RE = re.compile(
    r"나\.\s*환경을\s*보호하기\s*위해"
    r"|부정적인\s*환경\s*영향"
    r"|오존층\s*(?:감소|파괴)|광화학적\s*오존|호르몬\s*붕괴|부영양화|산성화\s*\("
    r"|지구\s*온난화\s*가능성\)"
    r"|자원순환성\s*향상\s*,\s*생활\s*환경오염\s*감소"
)


def _is_repeated_title(text):
    """'환경 생태블록 환경 생태블록'처럼 같은 제목이 2번 반복된 줄은 제외한다."""
    tokens = text.split()
    if len(tokens) >= 2 and len(tokens) % 2 == 0:
        half = len(tokens) // 2
        if tokens[:half] == tokens[half:]:
            return True
    return False


def _has_eco_trigger(text):
    cleaned = _NON_ECO_CONTEXT_RE.sub("", text)
    if any(word in cleaned for word in EMOTIVE):
        return True
    return bool(_CHILD_WORD_RE.search(cleaned))

_model = None
_load_tried = False
_load_error = ""


def _load_model():
    global _model, _load_tried, _load_error
    if _load_tried:
        return _model
    _load_tried = True
    try:
        import joblib
        _model = joblib.load(MODEL_PATH)
    except Exception as exc:  # 모델 없음/버전 문제 등
        _load_error = str(exc)
        _model = None
    return _model


def reset_for_test():
    global _model, _load_tried, _load_error
    _model = None
    _load_tried = False
    _load_error = ""


def detect(text, threshold=DEFAULT_THRESHOLD, limit=20):
    """텍스트에서 모호 수사 검토 후보를 확률 순으로 돌려준다."""
    model = _load_model()
    if model is None:
        return {
            "enabled": False,
            "threshold": threshold,
            "candidate_count": 0,
            "candidates": [],
            "note": "ML 모델을 불러오지 못했습니다%s." % (
                (" (%s)" % _load_error) if _load_error else ""),
        }

    seen = set()
    lines = []
    for raw_line in str(text or "").splitlines():
        s = " ".join(re.sub(r"[\x00-\x1f\x7f]+", " ", raw_line).split()).strip()
        if not (10 <= len(s) <= 120):
            continue
        dedupe_key = re.sub(r"\s+", "", s)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        if _is_repeated_title(s):
            continue
        if _BOILERPLATE_RE.search(s):
            continue
        if _has_eco_trigger(s):
            lines.append(s)

    candidates = []
    if lines:
        probs = model.predict_proba(lines)
        classes = list(getattr(model, "classes_", [0, 1]))
        pos_idx = classes.index(1) if 1 in classes else 1
        scored = []
        for phrase, row in zip(lines, probs):
            p = float(row[pos_idx])
            if p >= threshold:
                scored.append((p, phrase))
        scored.sort(key=lambda item: -item[0])
        for p, phrase in scored[:limit]:
            candidates.append({"text": phrase, "probability": round(p, 3)})

    return {
        "enabled": True,
        "threshold": threshold,
        "candidate_count": len(candidates),
        "candidates": candidates,
        "note": "모호한 수사 검토 후보입니다. 최종 판정 등급에는 반영되지 않습니다.",
    }
