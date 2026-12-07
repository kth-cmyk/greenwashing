# -*- coding: utf-8 -*-
"""골든셋으로 현재 엔진과 수정 전 baseline을 비교 평가한다.

실행: python evaluate.py
결과: eval/accuracy.json
"""

import importlib.util
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import engine

GOLDEN = os.path.join(ROOT, "eval", "golden_set.jsonl")
GOLDEN_META = os.path.join(ROOT, "eval", "golden_meta.json")
OUT = os.path.join(ROOT, "eval", "accuracy.json")
BASELINE = os.path.join(ROOT, "versions", "v0.1_2026-11-05_before_taxonomy", "engine.py")

LOW_TRUST = {"주의", "경고", "판정 불가"}
ALL_VERDICTS = ["확인", "주의", "경고", "판정 불가"]
METRICS = [
    "product_found_accuracy",
    "product_identity_accuracy",
    "claim_precision",
    "claim_recall",
    "claim_f1",
    "verdict_accuracy",
    "grade_accuracy",
    "false_positive_rate",
    "exact_case_accuracy",
]


def load_cases():
    cases = []
    with open(GOLDEN, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases


def load_as_of():
    """골든셋을 만든 기준일을 읽는다. 날짜가 지나도 같은 조건으로 재현하기 위함."""
    if os.path.isfile(GOLDEN_META):
        with open(GOLDEN_META, "r", encoding="utf-8") as handle:
            as_of = json.load(handle).get("as_of")
        if as_of:
            return as_of
    return engine.today()


def load_baseline():
    spec = importlib.util.spec_from_file_location("baseline_engine", BASELINE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["baseline_engine"] = module
    spec.loader.exec_module(module)
    return module


def norm(value):
    return engine.clean(value or "")


def product_matches(expected, actual):
    if not expected["product_found"]:
        return not actual["product"]["found"]
    if not actual["product"]["found"]:
        return False
    return (norm(actual["product"]["name"]) == norm(expected["product_name"])
            and norm(actual["product"]["company"]) == norm(expected["company"]))


def pct(part, total):
    if total == 0:
        return 0.0
    return round(part * 100.0 / total, 1)


def score(cases, runner):
    product_found_hits = 0
    product_identity_hits = 0
    expected_claims_total = 0
    actual_claims_total = 0
    claim_hits = 0
    verdict_hits = 0
    grade_hits = 0
    exact_hits = 0
    low_trust_total = 0
    false_positive = 0
    confusion = {}
    group_stats = {}

    for case in cases:
        expected = case["expected"]
        result = runner(case["text"])
        actual_claims = {item["claim"]: item["verdict"] for item in result.get("claims", [])}
        expected_claims = expected["claims"]
        group = case["group"]
        bucket = group_stats.setdefault(group, {
            "group": group, "cases": 0, "product_identity": 0,
            "verdicts": 0, "verdict_correct": 0, "grade_correct": 0,
        })
        bucket["cases"] += 1

        if bool(result["product"]["found"]) == bool(expected["product_found"]):
            product_found_hits += 1
        product_ok = product_matches(expected, result)
        if product_ok:
            product_identity_hits += 1
            bucket["product_identity"] += 1

        expected_claims_total += len(expected_claims)
        actual_claims_total += len(actual_claims)
        claim_hits += len(set(expected_claims) & set(actual_claims))

        case_verdict_ok = True
        for claim, want in expected_claims.items():
            bucket["verdicts"] += 1
            got = actual_claims.get(claim, "미추출")
            confusion[(want, got)] = confusion.get((want, got), 0) + 1
            if got == want:
                verdict_hits += 1
                bucket["verdict_correct"] += 1
            else:
                case_verdict_ok = False
            if want in LOW_TRUST:
                low_trust_total += 1
                if got == "확인":
                    false_positive += 1

        grade_ok = norm(result["summary"].get("등급")) == norm(expected["grade"])
        if grade_ok:
            grade_hits += 1
            bucket["grade_correct"] += 1

        claims_ok = set(expected_claims) == set(actual_claims)
        if product_ok and claims_ok and case_verdict_ok and grade_ok:
            exact_hits += 1

    precision = claim_hits / actual_claims_total if actual_claims_total else 0.0
    recall = claim_hits / expected_claims_total if expected_claims_total else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    summary = {
        "cases": len(cases),
        "expected_claims": expected_claims_total,
        "product_found_accuracy": pct(product_found_hits, len(cases)),
        "product_identity_accuracy": pct(product_identity_hits, len(cases)),
        "claim_precision": round(precision * 100.0, 1),
        "claim_recall": round(recall * 100.0, 1),
        "claim_f1": round(f1 * 100.0, 1),
        "verdict_accuracy": pct(verdict_hits, expected_claims_total),
        "grade_accuracy": pct(grade_hits, len(cases)),
        "false_positive_rate": pct(false_positive, low_trust_total),
        "exact_case_accuracy": pct(exact_hits, len(cases)),
        "low_trust_claims": low_trust_total,
        "false_positive_claims": false_positive,
    }

    by_group = []
    for name, bucket in group_stats.items():
        by_group.append({
            "group": name,
            "cases": bucket["cases"],
            "product_identity_accuracy": pct(bucket["product_identity"], bucket["cases"]),
            "verdict_accuracy": pct(bucket["verdict_correct"], bucket["verdicts"]),
            "grade_accuracy": pct(bucket["grade_correct"], bucket["cases"]),
        })

    confusion_rows = []
    for want in ALL_VERDICTS:
        row = {"expected": want}
        for got in ALL_VERDICTS + ["미추출"]:
            row[got] = confusion.get((want, got), 0)
        confusion_rows.append(row)

    return {"summary": summary, "confusion": confusion_rows, "by_group": by_group}


def main():
    cases = load_cases()
    baseline = load_baseline()
    as_of = load_as_of()

    # 인증 유효기간 판정은 골든셋 기준일로 고정한다.
    engine.today = lambda: as_of
    if hasattr(baseline, "today"):
        baseline.today = lambda: as_of

    current_db = engine.DB()
    baseline_db = baseline.DB()

    current = score(cases, lambda text: engine.verify_text(text, db=current_db))
    before = score(cases, lambda text: baseline.verify_text(text, db=baseline_db))

    current_db.con.close()
    baseline_db.con.close()

    delta = {}
    for key in METRICS:
        delta[key] = round(current["summary"][key] - before["summary"][key], 1)

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": as_of,
        "dataset": {
            "path": "eval/golden_set.jsonl",
            "as_of": as_of,
            "cases": len(cases),
            "claims": current["summary"]["expected_claims"],
            "groups": len(current["by_group"]),
        },
        "current": {
            "label": "현재 엔진 (분류 체계 + 4단계 판정)",
            "summary": current["summary"],
            "confusion": current["confusion"],
            "by_group": current["by_group"],
        },
        "baseline": {
            "label": "v0.1 (수정 전, 3단계 판정)",
            "summary": before["summary"],
            "confusion": before["confusion"],
            "by_group": before["by_group"],
        },
        "delta": delta,
        "notes": [
            "골든셋 {}건은 공식 DB의 유효/만료 인증, 인증유형, 인증사유를 기준으로 기대 판정을 명시해 구성했다.".format(len(cases)),
            "제품 식별 정확도는 제품명과 업체명이 모두 일치해야 정답으로 본다.",
            "판정 정확도는 기대 주장별 판정이 일치해야 정답으로 본다.",
            "거짓 긍정률은 주의/경고/판정 불가로 분류된 기대 주장 중 실제로 확인이라고 답한 비율이다.",
            "baseline은 versions/v0.1_2026-11-05_before_taxonomy/engine.py를 직접 로드해 같은 골든셋으로 평가했다.",
            "평가 기준일은 eval/golden_meta.json의 as_of로 고정해, 날짜가 지나도 같은 조건으로 재현한다.",
        ],
    }

    with open(OUT, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)

    print("평가 완료: {}건 / 기대 주장 {}건".format(len(cases), report["dataset"]["claims"]))
    print("{:<30} {:>9} {:>9} {:>8}".format("지표", "현재", "baseline", "차이"))
    for key in METRICS:
        print("{:<30} {:>8.1f}% {:>8.1f}% {:>+8.1f}".format(
            key, current["summary"][key], before["summary"][key], delta[key]))
    print("저장:", OUT)


if __name__ == "__main__":
    main()
