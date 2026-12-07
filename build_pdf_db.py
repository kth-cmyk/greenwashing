# -*- coding: utf-8 -*-
"""
build_pdf_db.py — PDF 전체(원본 4종 + 데모 2종, 1,699페이지)를 텍스트 추출하여 greenwashing.db 에 저장한다.

저장 내용
  pdf_text      : 페이지별 전문 (검색용)
  pdf_cert_hits : PDF 본문에서 발견된 인증번호 + 인증정보 조인 결과

※ pdfplumber 추출이라 페이지당 1~2초 소요 (총 30~60분). 오래 걸리므로 백그라운드 실행 권장.
실행: python build_pdf_db.py
"""

import glob
import os
import re
import sqlite3
import sys
import time
import warnings

# 포터블(embeddable) 파이썬은 스크립트 폴더를 sys.path에 넣지 않으므로 직접 보장
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pdfplumber

import engine

warnings.filterwarnings("ignore")

DB_PATH = "greenwashing.db"
CERT_RE = re.compile(r"(GR\d{6,}\s?호?)|(\b\d{4}-\d{3}\b)|(인증번호\s*[:：]?\s*[A-Z0-9\-]+)")


def norm_cert(s):
    return re.sub(r"[\s\-호]", "", str(s)).upper()


def main():
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.executescript("""
    DROP TABLE IF EXISTS pdf_text;
    DROP TABLE IF EXISTS pdf_cert_hits;
    CREATE TABLE pdf_text (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT, page INTEGER, text TEXT
    );
    CREATE TABLE pdf_cert_hits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT, page INTEGER, cert_no TEXT, cert_match TEXT,
        scheme TEXT, product_name TEXT
    );
    CREATE INDEX idx_pdf_cert ON pdf_cert_hits(cert_match);
    CREATE INDEX idx_pdf_text ON pdf_text(source, page);
    """)
    con.commit()

    files = sorted(glob.glob("*.pdf"))
    t_all = time.time()
    total_pages = 0

    for path in files:
        t0 = time.time()
        try:
            with pdfplumber.open(path) as pdf:
                n = len(pdf.pages)
                for i, page in enumerate(pdf.pages, start=1):
                    text = engine.repair_doubled(page.extract_text() or "")
                    cur.execute("INSERT INTO pdf_text (source, page, text) VALUES (?,?,?)",
                                (path, i, text))
                    # 인증번호 후보 추출 → certifications 조인
                    for m in CERT_RE.finditer(text):
                        raw = m.group(0)
                        no = re.sub(r"인증번호\s*[:：]?\s*", "", raw, flags=re.I).strip()
                        cm = norm_cert(no)
                        if len(cm) < 5:
                            continue
                        row = cur.execute(
                            "SELECT c.scheme, p.name FROM certifications c "
                            "JOIN products p ON p.id = c.product_id "
                            "WHERE c.cert_match = ? LIMIT 1", (cm,)).fetchone()
                        if row:
                            cur.execute(
                                "INSERT INTO pdf_cert_hits (source, page, cert_no, cert_match, scheme, product_name) "
                                "VALUES (?,?,?,?,?,?)",
                                (path, i, no, cm, row[0], row[1]))
                con.commit()
                total_pages += n
                print("[완료] %s : %d페이지, %.1f초" % (path, n, time.time() - t0), flush=True)
        except Exception as e:
            print("[오류] %s : %s" % (path, e), flush=True)

    n_text = cur.execute("SELECT COUNT(*) FROM pdf_text").fetchone()[0]
    n_hit = cur.execute("SELECT COUNT(*) FROM pdf_cert_hits").fetchone()[0]
    print()
    print("PDF DB화 완료: %d페이지, 인증번호 연결 %d건, 총 %.1f분" %
          (n_text, n_hit, (time.time() - t_all) / 60))
    con.close()


if __name__ == "__main__":
    main()
