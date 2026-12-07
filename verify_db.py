# -*- coding: utf-8 -*-
"""greenwashing.db 검증 도구 — 테이블 규모·병합 사례·PDF 연결 상태 확인"""
import sqlite3
import os

con = sqlite3.connect("greenwashing.db", timeout=60)
cur = con.cursor()

print("DB 파일 크기: %.1f MB" % (os.path.getsize("greenwashing.db") / 1024 / 1024))
print()
print("[전체 테이블]")
for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
    n = cur.execute("SELECT COUNT(*) FROM " + r[0]).fetchone()[0]
    print("  %-16s %10s행" % (r[0], format(n, ",")))
print("[스킴별 인증 분포]")
for r in cur.execute("SELECT scheme, COUNT(*) FROM certifications GROUP BY scheme"):
    print("  ", r)

print()
print("[출처별 레코드 수]")
for r in cur.execute("SELECT file, records FROM sources"):
    print("  %-70s %8d" % (r[0][:70], r[1]))

print()
print("[병합 사례 - 제품 + 인증 + 가격 조인]")
q = """
SELECT p.name, p.company, c.scheme, c.cert_no, c.cert_end, pr.price, pr.unit, pr.source
FROM products p
JOIN certifications c ON c.product_id = p.id
JOIN prices pr ON pr.product_id = p.id
WHERE p.name LIKE '%스크랩을 활용한 철근%'
LIMIT 3
"""
for r in cur.execute(q):
    print("  ", [str(x)[:24] for x in r])

print()
print("[다중 출처 제품 수]")
print("  2개 이상 출처:", cur.execute("SELECT COUNT(*) FROM products WHERE n_sources >= 2").fetchone()[0])
print("  4개 출처:", cur.execute("SELECT COUNT(*) FROM products WHERE n_sources >= 4").fetchone()[0])

print()
print("[숲으로올인원 검색 테스트]")
for r in cur.execute("SELECT id, name, company, cert_start, cert_end FROM products WHERE name LIKE '%올인원%' LIMIT 5"):
    print("  ", [str(x)[:40] for x in r])

print()
print("[merge_report 사유 분포]")
for r in cur.execute("SELECT field, COUNT(*) FROM merge_report GROUP BY field ORDER BY 2 DESC LIMIT 6"):
    print("  ", r)

print()
print("[PDF 텍스트 적재 상태]")
for r in cur.execute("SELECT source, COUNT(*) FROM pdf_text GROUP BY source"):
    print("  %-52s %4d페이지" % (r[0][:52], r[1]))
print("  인증번호 연결:", cur.execute("SELECT COUNT(*) FROM pdf_cert_hits").fetchone()[0], "건")

print()
print("[탄소 정보 샘플]")
for r in cur.execute("""SELECT p.name, c.carbon_value, c.carbon_unit, c.cert_no
                        FROM carbon c JOIN products p ON p.id = c.product_id
                        WHERE c.carbon_value IS NOT NULL LIMIT 3"""):
    print("  ", r)
con.close()
