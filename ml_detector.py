# -*- coding: utf-8 -*-
"""ML 모호 수사 후보 탐지.

규칙 엔진(주장 추출 + DB 근거 대조)과 별개로, 감성어휘가 든 문구 중
모호한 수사일 가능성을 확률로 제시한다. 최종 판정 등급에는 반영하지 않으며
사람 검토용 후보 목록으로만 쓴다. 모델이 없거나 로드 실패 시에도
검증 본 흐름이 깨지지 않도록 빈 결과를 돌려준다.
"""
import os

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(BASE, "ml_model.joblib")
DEFAULT_THRESHOLD = 0.5

EMOTIVE = ["지구", "환경", "미래", "자연", "내추럴", "네이처", "그린", "에코", "깨끗",
           "건강", "쾌적", "지속가능", "친환경", "천연", "아이", "생명", "푸른", "맑은",
           "숨쉬", "치유", "회복", "순수", "유기농", "온난화", "탄소"]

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
        s = " ".join(raw_line.split()).strip()
        if not (10 <= len(s) <= 120):
            continue
        if s in seen:
            continue
        seen.add(s)
        if any(word in s for word in EMOTIVE):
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
