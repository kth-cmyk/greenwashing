# -*- coding: utf-8 -*-
"""pdf_text 에 쌓인 이중문자 아티팩트(SSUUPPRROO 등)를 일괄 복원하는 유지보수 스크립트."""
import os
import sqlite3
import sys

# 포터블(embeddable) 파이썬은 스크립트 폴더를 sys.path에 넣지 않으므로 직접 보장
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine

con = sqlite3.connect("greenwashing.db", timeout=60)
rows = con.execute("SELECT id, text FROM pdf_text").fetchall()

changed = 0
for row_id, text in rows:
    fixed = engine.repair_doubled(text or "")
    if fixed != (text or ""):
        con.execute("UPDATE pdf_text SET text = ? WHERE id = ?", (fixed, row_id))
        changed += 1
con.commit()
con.close()
print("pdf_text {}행 중 {}행 복원 완료".format(len(rows), changed))
