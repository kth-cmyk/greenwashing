# -*- coding: utf-8 -*-
"""공식 DB 레코드에서 정확도 평가용 골든셋을 만든다.

골든셋은 공식 DB 레코드에서 만들며, 각 건의 기대 판정은 다음 규칙으로 사람이 명시한다.
- 유효한 대상 인증이 있고 인증유형/사유가 맞으면 확인
- 관련 인증은 있으나 유형/사유가 다르거나 만료되었으면 주의
- 관련 인증 자체가 없으면 경고
- 제품 미식별, 기능성 시험, DB 범위 밖이면 판정 불가

실행: python eval/build_golden.py
결과: eval/golden_set.jsonl
"""

import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import engine

TODAY = engine.today()
OUT = os.path.join(ROOT, "eval", "golden_set.jsonl")
META = os.path.join(ROOT, "eval", "golden_meta.json")


def connect():
    con = sqlite3.connect(engine.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def fetch(con, sql, params=()):
    return [dict(row) for row in con.execute(sql, params)]


def grade_of(verdicts):
    values = list(verdicts)
    if "경고" in values:
        return "경고"
    if "주의" in values:
        return "주의"
    if "판정 불가" in values:
        return "판정 불가"
    if "확인" in values:
        return "정상"
    return "판정 불가"


def label(row):
    return "{} {}".format(row.get("name") or "", row.get("company") or "").strip()


def take(rows, count, used, predicate=None):
    chosen = []
    for row in rows:
        if row["id"] in used:
            continue
        if predicate is not None and not predicate(row):
            continue
        if engine.extract_claims(label(row)):
            continue
        chosen.append(row)
        used.add(row["id"])
        if len(chosen) == count:
            return chosen
    raise SystemExit("후보 부족: {}건 요청, {}건 확보".format(count, len(chosen)))


def main():
    con = connect()
    env_rows = fetch(con, (
        "SELECT p.id, p.name, p.company, c.cert_no, c.cert_end, c.cert_reason "
        "FROM products p JOIN certifications c ON c.product_id = p.id "
        "WHERE c.scheme = ? AND c.cert_end >= ? AND LENGTH(p.name) >= 8 "
        "AND NOT EXISTS (SELECT 1 FROM certifications x WHERE x.product_id = p.id AND x.scheme <> ?) "
        "GROUP BY p.id ORDER BY p.id LIMIT 400"
    ), ("환경표지", TODAY, "환경표지"))
    expired_rows = fetch(con, (
        "SELECT p.id, p.name, p.company, c.cert_no, c.cert_end, c.cert_reason "
        "FROM products p JOIN certifications c ON c.product_id = p.id "
        "WHERE c.scheme = ? AND c.cert_end <> '' AND c.cert_end < ? "
        "AND NOT EXISTS (SELECT 1 FROM certifications v WHERE v.product_id = p.id "
        "                AND v.scheme = ? AND v.cert_end >= ?) "
        "GROUP BY p.id ORDER BY p.id LIMIT 400"
    ), ("환경표지", TODAY, "환경표지", TODAY))
    low_rows = fetch(con, (
        "SELECT p.id, p.name, p.company, c.cert_no, c.cert_end, c.cert_type "
        "FROM products p JOIN certifications c ON c.product_id = p.id "
        "WHERE c.cert_type = ? AND c.cert_end >= ? "
        "AND NOT EXISTS (SELECT 1 FROM certifications x WHERE x.product_id = p.id AND x.scheme <> ?) "
        "GROUP BY p.id ORDER BY p.id LIMIT 500"
    ), ("저탄소제품", TODAY, "환경성적표지"))
    epd_rows = fetch(con, (
        "SELECT p.id, p.name, p.company, c.cert_no, c.cert_end, c.cert_type "
        "FROM products p JOIN certifications c ON c.product_id = p.id "
        "WHERE c.scheme = ? AND c.cert_type = ? AND c.cert_end >= ? AND LENGTH(p.name) >= 8 "
        "AND NOT EXISTS (SELECT 1 FROM certifications x WHERE x.product_id = p.id AND x.cert_type = ?) "
        "GROUP BY p.id ORDER BY p.id LIMIT 400"
    ), ("환경성적표지", "환경성적", TODAY, "저탄소제품"))
    gr_rows = fetch(con, (
        "SELECT p.id, p.name, p.company, c.cert_no, c.cert_end "
        "FROM products p JOIN certifications c ON c.product_id = p.id "
        "WHERE c.scheme = ? AND c.cert_end >= ? AND LENGTH(p.name) >= 8 "
        "AND NOT EXISTS (SELECT 1 FROM certifications x WHERE x.product_id = p.id AND x.scheme <> ?) "
        "GROUP BY p.id ORDER BY p.id LIMIT 400"
    ), ("GR", TODAY, "GR"))
    hb_rows = fetch(con, (
        "SELECT p.id, p.name, p.company, c.cert_no, c.cert_end "
        "FROM products p JOIN certifications c ON c.product_id = p.id "
        "WHERE c.scheme = ? AND c.cert_end >= ? AND LENGTH(p.name) >= 4 "
        "GROUP BY p.id ORDER BY p.id LIMIT 400"
    ), ("HB마크", TODAY))
    hb_product_ids = {row["id"] for row in hb_rows}
    no_cert_rows = fetch(con, (
        "SELECT p.id, p.name, p.company FROM products p "
        "WHERE NOT EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id) "
        "AND LENGTH(p.name) >= 8 "
        "AND (SELECT COUNT(*) FROM products q WHERE q.name_match = p.name_match "
        "     AND q.company_match = p.company_match) = 1 "
        "ORDER BY p.id LIMIT 4000"
    ))
    con.close()

    used = set()
    cases = []

    def add(case_id, group, text, claims, row=None, found=True):
        actual_claims = {item["claim"] for item in engine.extract_claims(text)}
        expected_claims = set(claims.keys())
        if actual_claims != expected_claims:
            raise SystemExit("주장 불일치 {}: 기대 {}, 실제 {}".format(
                case_id, sorted(expected_claims), sorted(actual_claims)))
        case = {
            "id": case_id,
            "group": group,
            "text": text,
            "expected": {
                "product_found": found,
                "product_id": row["id"] if row and found else None,
                "product_name": row["name"] if row and found else None,
                "company": row["company"] if row and found else None,
                "claims": claims,
                "grade": grade_of(claims.values()),
            },
        }
        cases.append(case)

    for index, row in enumerate(take(env_rows, 12, used), 1):
        add("env-{:02d}".format(index), "환경표지 유효",
            "{} . 제조사: {} . 환경표지 인증 제품입니다.".format(row["name"], row["company"]),
            {"환경표지 인증 주장": "확인"}, row)

    for index, row in enumerate(take(env_rows, 4, used), 1):
        add("broad-{:02d}".format(index), "포괄적 친환경 주장",
            "{} . 제조사: {} . 친환경 제품입니다.".format(row["name"], row["company"]),
            {"포괄적 친환경 주장": "확인"}, row)

    for index, row in enumerate(take(expired_rows, 8, used), 1):
        add("expired-{:02d}".format(index), "환경표지 만료",
            "{} . 제조사: {} . 환경표지 인증 제품입니다.".format(row["name"], row["company"]),
            {"환경표지 인증 주장": "주의"}, row)

    for index, row in enumerate(take(low_rows, 12, used), 1):
        add("low-{:02d}".format(index), "저탄소제품 유효",
            "{} . 제조사: {} . 저탄소 제품 인증을 받았습니다.".format(row["name"], row["company"]),
            {"저탄소 제품 주장": "확인"}, row)

    for index, row in enumerate(take(epd_rows, 10, used), 1):
        add("epd-{:02d}".format(index), "환경성적표지와 저탄소 구분",
            "{} . 제조사: {} . 저탄소 제품 인증을 받았습니다.".format(row["name"], row["company"]),
            {"저탄소 제품 주장": "주의"}, row)

    for index, row in enumerate(take(gr_rows, 6, used), 1):
        add("gr-{:02d}".format(index), "GR 유효",
            "{} . 제조사: {} . GR 인증 제품입니다.".format(row["name"], row["company"]),
            {"GR(우수재활용) 인증 주장": "확인"}, row)

    for index, row in enumerate(take(gr_rows, 4, used), 1):
        add("recycled-{:02d}".format(index), "GR 재활용 원료",
            "{} . 제조사: {} . 재활용 원료를 사용했습니다.".format(row["name"], row["company"]),
            {"재활용 원료 사용 주장": "확인"}, row)

    ambiguous = ["레미콘", "철근", "후판", "미장벽돌", "바닥재", "300C", "400C", "500C"]
    for index, name in enumerate(ambiguous, 1):
        claim = "저탄소 제품 주장" if index <= 4 else "환경표지 인증 주장"
        tail = "저탄소 제품 인증을 받았습니다." if index <= 4 else "환경표지 인증 제품입니다."
        add("ambiguous-{:02d}".format(index), "동일 제품명 다업체",
            "{} . {} .".format(name, tail), {claim: "판정 불가"}, row=None, found=False)

    functional = [
        ("방수 성능이 우수합니다.", "방수·방습 주장"),
        ("단열 성능이 우수합니다.", "단열·보온 주장"),
        ("흡음 성능이 우수합니다.", "흡음·차음 주장"),
        ("난연 성능이 우수합니다.", "난연·불연 주장"),
        ("내구성이 우수합니다.", "내구·내후 주장"),
        ("경량 제품입니다.", "경량·시공성 주장"),
        ("고강도 제품입니다.", "고강도·구조성 주장"),
        ("에너지 절감 효과가 있습니다.", "에너지 절감·고효율 주장"),
        ("절수 성능이 우수합니다.", "물 절약·절수 주장"),
        ("방습 성능이 우수합니다.", "방수·방습 주장"),
    ]
    for index, (sentence, claim) in enumerate(functional, 1):
        row = take(low_rows, 1, used)[0]
        add("func-{:02d}".format(index), "기능성 주장",
            "{} . 제조사: {} . {}".format(row["name"], row["company"], sentence),
            {claim: "판정 불가"}, row)

    for index, row in enumerate(take(low_rows, 6, used,
                                      lambda item: item["id"] not in hb_product_ids), 1):
        add("hb-{:02d}".format(index), "HB마크 미인증 주장",
            "{} . 제조사: {} . HB마크 인증을 받았습니다.".format(row["name"], row["company"]),
            {"HB마크 인증 주장": "경고"}, row)

    for index, row in enumerate(take(hb_rows, 2, used), 1):
        add("hb-ok-{:02d}".format(index), "HB마크 인증 확인",
            "{} . 제조사: {} . HB마크 인증을 받았습니다.".format(row["name"], row["company"]),
            {"HB마크 인증 주장": "확인"}, row)

    cert_row = next((row for row in hb_rows if row["cert_no"] and row["id"] not in used), None)
    if cert_row is not None:
        add("hb-cert-01", "HB마크 인증번호 직접 확인",
            "인증번호 {} . 친환경 건축자재입니다.".format(cert_row["cert_no"]),
            {"포괄적 친환경 주장": "확인"}, cert_row)

    indoor = [
        ("라돈 차단 성능이 확인되었습니다.", "라돈 차단/저감 주장"),
        ("VOC 저감 효과가 있습니다.", "VOC(휘발성유기화합물) 저감 주장"),
        ("포름알데히드 저감 효과가 있습니다.", "포름알데히드 저감 주장"),
        ("실내 공기질 개선 효과가 있습니다.", "공기질 개선 주장"),
        ("새집증후군 저감 효과가 있습니다.", "새집증후군 저감 주장"),
        ("VOC 방출량이 낮습니다.", "VOC(휘발성유기화합물) 저감 주장"),
        ("라돈 차단 효과가 있습니다.", "라돈 차단/저감 주장"),
        ("포름알데히드 방출량이 낮습니다.", "포름알데히드 저감 주장"),
        ("실내 공기질이 우수합니다.", "공기질 개선 주장"),
        ("새집증후군이 적습니다.", "새집증후군 저감 주장"),
    ]
    for index, (sentence, claim) in enumerate(indoor, 1):
        row = take(env_rows, 1, used, lambda item: not any(
            keyword in (item.get("cert_reason") or "")
            for keyword in ("라돈", "VOC", "포름", "공기질", "새집")))[0]
        add("indoor-{:02d}".format(index), "실내공기질 근거 부족",
            "{} . 제조사: {} . {}".format(row["name"], row["company"], sentence),
            {claim: "주의"}, row)

    for index, row in enumerate(take(no_cert_rows, 8, used), 1):
        add("none-{:02d}".format(index), "인증 없음",
            "{} . 제조사: {} . 친환경 제품입니다.".format(row["name"], row["company"]),
            {"포괄적 친환경 주장": "경고"}, row)

    for index, row in enumerate(take(env_rows, 6, used), 1):
        add("low-env-{:02d}".format(index), "환경표지만 있고 저탄소 없음",
            "{} . 제조사: {} . 저탄소 제품 인증을 받았습니다.".format(row["name"], row["company"]),
            {"저탄소 제품 주장": "경고"}, row)

    for index, row in enumerate(take(low_rows, 6, used), 1):
        add("env-low-{:02d}".format(index), "저탄소만 있고 환경표지 없음",
            "{} . 제조사: {} . 환경표지 인증 제품입니다.".format(row["name"], row["company"]),
            {"환경표지 인증 주장": "경고"}, row)

    for index, row in enumerate(take(env_rows, 3, used), 1):
        add("multi-caution-{:02d}".format(index), "확인과 주의 혼합",
            "{} . 제조사: {} . 환경표지 인증 제품입니다. 라돈 차단 성능이 확인되었습니다.".format(
                row["name"], row["company"]),
            {"환경표지 인증 주장": "확인", "라돈 차단/저감 주장": "주의"}, row)

    for index, row in enumerate(take(env_rows, 3, used), 1):
        add("multi-unable-{:02d}".format(index), "확인과 판정 불가 혼합",
            "{} . 제조사: {} . 환경표지 인증 제품입니다. 방수 성능이 우수합니다.".format(
                row["name"], row["company"]),
            {"환경표지 인증 주장": "확인", "방수·방습 주장": "판정 불가"}, row)

    for index, row in enumerate(take(env_rows, 2, used), 1):
        add("english-env-{:02d}".format(index), "영문 환경표지",
            "{} . Manufacturer: {} . Environmental label certified. Eco-friendly product.".format(
                row["name"], row["company"]),
            {"환경표지 인증 주장": "확인", "포괄적 친환경 주장": "확인"}, row)

    for index, row in enumerate(take(low_rows, 2, used), 1):
        add("english-low-{:02d}".format(index), "영문 저탄소",
            "{} . Manufacturer: {} . Low-carbon product certified.".format(
                row["name"], row["company"]),
            {"저탄소 제품 주장": "확인"}, row)

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8", newline="\n") as handle:
        for case in cases:
            handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    with open(META, "w", encoding="utf-8", newline="\n") as handle:
        json.dump({
            "as_of": TODAY,
            "cases": len(cases),
            "claims": sum(len(case["expected"].get("claims", {})) for case in cases),
            "groups": len({case["group"] for case in cases}),
            "note": "골든셋을 만든 기준일. evaluate.py는 이 날짜로 인증 유효기간을 고정해 날짜가 지나도 같은 조건으로 재현한다.",
        }, handle, ensure_ascii=False, indent=2)

    print("골든셋 생성: {}건 → {}".format(len(cases), OUT))
    groups = {}
    for case in cases:
        groups[case["group"]] = groups.get(case["group"], 0) + 1
    for name, count in groups.items():
        print("  {:<28} {:>3}건".format(name, count))


if __name__ == "__main__":
    main()
