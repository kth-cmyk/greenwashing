# -*- coding: utf-8 -*-
"""데이터 종류 28종과 수집/DB화/엔진/화면 구현 단계를 정리한다.

숫자는 실행 시점의 DB와 평가 파일에서 계산한다. 화면(02 DB 현황)과
문서(docs/데이터_종류_총정리.md)가 같은 결과를 사용한다.
"""

import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import engine
import taxonomy

VERSIONS_DIR = os.path.join(ROOT, "versions")
GOLDEN_PATH = os.path.join(ROOT, "eval", "golden_set.jsonl")
ACCURACY_PATH = os.path.join(ROOT, "eval", "accuracy.json")
ZIP_PATH = os.path.join(os.path.dirname(ROOT), "건검프2조_포터블.zip")

DONE = "done"
PARTIAL = "partial"
MISSING = "missing"
OUT = "out"
NA = "na"

STAGE_LABELS = {
    DONE: "완료",
    PARTIAL: "부분",
    MISSING: "미착수",
    OUT: "범위 밖",
    NA: "해당 없음",
}

STATUS_LABELS = {
    DONE: "완료",
    PARTIAL: "부분 구현",
    MISSING: "미착수",
    OUT: "범위 밖",
}


def _db_path():
    if os.path.isabs(engine.DB_PATH):
        return engine.DB_PATH
    return os.path.join(ROOT, engine.DB_PATH)


def _db_counts():
    con = sqlite3.connect(_db_path(), timeout=60)
    con.row_factory = sqlite3.Row
    table_counts = {
        name: con.execute("SELECT COUNT(*) FROM {}".format(name)).fetchone()[0]
        for name in ("products", "certifications", "prices", "carbon", "sources",
                     "merge_report", "pdf_text", "pdf_cert_hits")
    }
    try:
        certification_rows = con.execute(
            "SELECT COUNT(*) FROM certifications WHERE is_current = 1").fetchone()[0]
        certification_unique = con.execute(
            "SELECT COUNT(DISTINCT cert_key) FROM certifications "
            "WHERE is_current = 1").fetchone()[0]
        scheme_counts = {
            row["scheme"]: row["count"]
            for row in con.execute(
                "SELECT scheme, COUNT(DISTINCT cert_key) AS count "
                "FROM certifications WHERE is_current = 1 GROUP BY scheme")
        }
        low_carbon = con.execute(
            "SELECT COUNT(DISTINCT cert_key) FROM certifications "
            "WHERE is_current = 1 AND scheme = '환경성적표지' "
            "AND cert_type LIKE '%저탄소%'"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        certification_rows = table_counts["certifications"]
        certification_unique = certification_rows
        scheme_counts = {
            row["scheme"]: row["count"]
            for row in con.execute(
                "SELECT scheme, COUNT(*) AS count FROM certifications GROUP BY scheme")
        }
        low_carbon = con.execute(
            "SELECT COUNT(*) FROM certifications "
            "WHERE scheme = '환경성적표지' AND cert_type LIKE '%저탄소%'"
        ).fetchone()[0]
    con.close()
    return {
        "products": table_counts["products"],
        "certifications": certification_unique,
        "certification_rows": certification_rows,
        "prices": table_counts["prices"],
        "carbon": table_counts["carbon"],
        "sources": table_counts["sources"],
        "merge_report": table_counts["merge_report"],
        "pdf_text": table_counts["pdf_text"],
        "pdf_cert_hits": table_counts["pdf_cert_hits"],
        "env_label": scheme_counts.get("환경표지", 0),
        "gr": scheme_counts.get("GR", 0),
        "epd": scheme_counts.get("환경성적표지", 0),
        "epd_mra": scheme_counts.get("환경성적표지-MRA", 0),
        "low_carbon": low_carbon,
        "hb": scheme_counts.get("HB마크", 0),
        "energy": scheme_counts.get("에너지소비효율", 0),
    }


def _golden_counts():
    cases = 0
    claims = 0
    groups = set()
    if not os.path.isfile(GOLDEN_PATH):
        return cases, claims, len(groups)
    with open(GOLDEN_PATH, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            cases += 1
            claims += len(row["expected"]["claims"])
            groups.add(row["group"])
    return cases, claims, len(groups)


ACCURACY_METRICS = (
    "product_found_accuracy", "product_identity_accuracy", "claim_precision",
    "claim_recall", "claim_f1", "verdict_accuracy", "grade_accuracy",
    "false_positive_rate", "exact_case_accuracy",
)


def _accuracy_metrics():
    if not os.path.isfile(ACCURACY_PATH):
        return 0
    with open(ACCURACY_PATH, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    summary = data.get("current", {}).get("summary", {})
    return sum(1 for key in ACCURACY_METRICS if key in summary)


def _latest_version():
    if not os.path.isdir(VERSIONS_DIR):
        return "", 0
    latest = None
    for name in os.listdir(VERSIONS_DIR):
        path = os.path.join(VERSIONS_DIR, name, "manifest.json")
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        created = data.get("created_at") or ""
        if latest is None or created > latest[0]:
            latest = (created, data.get("version", name), len(data.get("files", [])))
    if latest is None:
        return "", 0
    return latest[1], latest[2]


def _portable_size():
    if not os.path.isfile(ZIP_PATH):
        return "NAS 운영"
    return "{:.1f}MB".format(os.path.getsize(ZIP_PATH) / 1024.0 / 1024.0)


def _stage(name, state):
    return {"name": name, "state": state, "label": STAGE_LABELS[state]}


def _stages(collect, db, engine_state, ui):
    return [
        _stage("수집", collect),
        _stage("DB화", db),
        _stage("엔진", engine_state),
        _stage("화면", ui),
    ]


def _status(stages):
    states = [stage["state"] for stage in stages]
    if all(state == OUT for state in states):
        return OUT
    if any(state in (DONE, PARTIAL) for state in states):
        if all(state in (DONE, NA) for state in states):
            return DONE
        return PARTIAL
    return MISSING


def _item(item_id, name, fmt, count_text, stages, note):
    state = _status(stages)
    return {
        "id": item_id,
        "name": name,
        "format": fmt,
        "count_text": count_text,
        "stages": stages,
        "status": STATUS_LABELS[state],
        "status_state": state,
        "note": note,
    }


def _categories(counts):
    golden_cases, golden_claims, golden_groups = _golden_counts()
    version, version_files = _latest_version()
    hb_state = DONE if counts["hb"] > 0 else MISSING

    input_items = [
        _item("text-pdf", "텍스트 PDF", ".pdf", "PDF", _stages(DONE, DONE, DONE, DONE),
              "pdfplumber로 텍스트 레이어 추출, 최대 60쪽/50MB(초과 시 업로드 차단)"),
        _item("scan-pdf", "스캔 PDF (OCR)", ".pdf", "OCR", _stages(DONE, DONE, DONE, DONE),
              "Tesseract kor+eng, 이미지 PDF는 최대 6쪽/30MB OCR(초과 시 업로드 차단)"),
        _item("text-input", "텍스트·HTML·URL", "TXT·CSV·MD·HTML·URL", "직접 입력·URL 1개",
              _stages(DONE, DONE, DONE, DONE),
              "HTML은 본문·표만 추출, URL 링크 탐색 없음"),
        _item("office-image", "DOCX·XLSX·이미지", ".docx .xlsx .jpg .png", "지원",
              _stages(DONE, DONE, DONE, DONE),
              "이미지는 OCR, HWP/HWPX는 PDF·TXT 변환 필요"),
    ]

    cert_items = [
        _item("env-label", "환경표지", "XLSX", "{:,}건".format(counts["env_label"]),
              _stages(DONE, DONE, DONE, DONE), "한국환경산업기술원 인증제품 현황"),
        _item("gr", "GR 우수재활용제품", "CSV·XLSX", "{:,}건".format(counts["gr"]),
              _stages(DONE, DONE, DONE, DONE), "한국환경산업기술원 우수재활용제품"),
        _item("epd", "환경성적표지", "XLSX", "{:,}건".format(counts["epd"]),
              _stages(DONE, DONE, DONE, DONE), "한국환경산업기술원 유효인증 제품목록"),
        _item("low-carbon", "저탄소제품", "XLSX cert_type", "{:,}건".format(counts["low_carbon"]),
              _stages(DONE, DONE, DONE, DONE), "환경성적표지 인증 중 저탄소제품 유형"),
        _item("epd-mra", "환경성적표지 상호인정(MRA)", "XLSX", "{:,}건".format(counts["epd_mra"]),
              _stages(DONE, DONE, DONE, DONE), "해외 EPD 상호인정 유효 10건"),
        _item("hb-mark", "HB마크", "HTML 크롤링", "{:,}건".format(counts["hb"]),
              _stages(hb_state, hb_state, hb_state, hb_state),
              "한국공기청정협회 인증현황, 2026-11-13 저속 수집"),
        _item("energy", "에너지소비효율(보조)", "API", "{:,}건".format(counts["energy"]),
              _stages(DONE, DONE, OUT, DONE),
              "창세트·변압기·삼상유도전동기·멀티히트펌프 4개만. 유효기간이 없어 판정에는 사용하지 않음"),
        _item("building", "건축물 인증 3종", "-", "0건",
              _stages(MISSING, MISSING, MISSING, MISSING), "녹색건축·제로에너지·지능형건축물"),
        _item("tech-process", "기술·공정 인증 4종", "-", "0건",
              _stages(MISSING, MISSING, MISSING, MISSING), "환경기술·청정생산·탄소감축·물발자국"),
        _item("international", "국제 인증 15종", "-", "0건",
              _stages(MISSING, MISSING, MISSING, MISSING), "LEED·BREEAM·Cradle to Cradle 등"),
        _item("test-report", "시험성적서(기능성)", "-", "0건",
              _stages(MISSING, MISSING, MISSING, MISSING), "방수·단열·흡음·난연 등 기능성 근거"),
    ]

    corpus_items = [
        _item("pdf-text", "PDF 원문 텍스트", "DB", "{:,}쪽".format(counts["pdf_text"]),
              _stages(DONE, DONE, MISSING, MISSING), "구축 완료, 엔진·화면 조회 미연결"),
        _item("pdf-cert-hits", "PDF 인증번호 연결", "DB", "{:,}건".format(counts["pdf_cert_hits"]),
              _stages(DONE, DONE, MISSING, MISSING), "구축 완료, 검증 엔진에서 미사용"),
    ]

    db_items = [
        _item("products", "제품 마스터", "SQLite", "{:,}건".format(counts["products"]),
              _stages(DONE, DONE, DONE, DONE), "이름·업체·모델·분류·출처 수"),
        _item("certifications", "인증(고유 번호)", "SQLite",
              "{:,}건".format(counts["certifications"]),
              _stages(DONE, DONE, DONE, DONE),
              "고유 인증 {:,} / 제품 연결 {:,}".format(
                  counts["certifications"], counts["certification_rows"])),
        _item("prices", "가격 정보", "SQLite", "{:,}건".format(counts["prices"]),
              _stages(DONE, DONE, DONE, DONE), "공급가격·부가세·단위·조사단계"),
        _item("carbon", "탄소 정보", "SQLite", "{:,}건".format(counts["carbon"]),
              _stages(DONE, DONE, DONE, DONE), "환경성적표지 탄소배출량"),
        _item("sources-merge", "출처·병합 이력", "SQLite",
              "출처 {:,} / 병합 {:,}".format(counts["sources"], counts["merge_report"]),
              _stages(DONE, DONE, MISSING, PARTIAL), "출처는 화면 표시, 병합 이력은 DB만 보관"),
    ]

    taxonomy_items = [
        _item("cert-taxonomy", "인증 분류", "Python", "{}종".format(len(taxonomy.CERT_CATALOG)),
              _stages(DONE, DONE, DONE, DONE), "범위·속성·DB 반영 상태"),
        _item("claim-taxonomy", "주장 분류", "Python",
              "{}종 / 사유 {}종".format(len(taxonomy.CLAIM_TAXONOMY), len(taxonomy.UNABLE_REASONS)),
              _stages(DONE, DONE, DONE, DONE), "주장 22종과 판정 불가 사유"),
        _item("golden-set", "골든셋", "JSONL",
              "{:,}건 / {}주장".format(golden_cases, golden_claims),
              _stages(DONE, DONE, DONE, DONE), "{}개 그룹, 공식 DB 레코드 기반".format(golden_groups)),
        _item("accuracy", "정확도 결과", "JSON", "{}지표".format(_accuracy_metrics()),
              _stages(DONE, DONE, DONE, DONE), "baseline 비교와 혼동행렬"),
    ]

    ops_items = [
        _item("version-manifest", "버전 manifest", "JSON", "{:,}파일".format(version_files),
              _stages(DONE, DONE, NA, PARTIAL),
              "{} · SHA-256 보존, 화면은 최신 버전만 표시".format(version or "버전 없음")),
        _item("portable", "포터블 ZIP·NAS 배포", "ZIP", _portable_size(),
              _stages(DONE, DONE, NA, DONE), "오프라인 NAS 8090에서 동작"),
    ]

    return [
        {"name": "A. 검증 입력 데이터", "items": input_items},
        {"name": "B. 인증 원천 데이터", "items": cert_items},
        {"name": "C. 문서 코퍼스", "items": corpus_items},
        {"name": "D. 구조화 DB", "items": db_items},
        {"name": "E. 분류·평가 데이터", "items": taxonomy_items},
        {"name": "F. 운영·배포 데이터", "items": ops_items},
    ]


def _summary(types):
    done = sum(1 for item in types if item["status_state"] == DONE)
    partial = sum(1 for item in types if item["status_state"] == PARTIAL)
    missing = sum(1 for item in types if item["status_state"] == MISSING)
    out = sum(1 for item in types if item["status_state"] == OUT)
    total = len(types)
    return {
        "total": total,
        "done": done,
        "partial": partial,
        "missing": missing,
        "out": out,
        "done_rate": round(done * 100.0 / total, 1) if total else 0.0,
    }


def catalog():
    counts = _db_counts()
    categories = _categories(counts)
    types = [item for category in categories for item in category["items"]]
    return {
        "summary": _summary(types),
        "categories": categories,
        "types": types,
        "stage_labels": STAGE_LABELS,
        "status_labels": STATUS_LABELS,
    }


if __name__ == "__main__":
    print(json.dumps(catalog(), ensure_ascii=False, indent=2))
