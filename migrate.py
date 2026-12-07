# -*- coding: utf-8 -*-
"""기존 greenwashing.db를 지우지 않고 수집용 스키마를 추가한다.

삭제 없음. ALTER TABLE과 CREATE TABLE만 사용한다.
실행:
    python migrate.py
    python migrate.py --db other.db
"""

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ingest_config as cfg


def columns(con, table):
    return {row[1] for row in con.execute("PRAGMA table_info({})".format(table))}


def add_column(con, table, name, ddl):
    if name not in columns(con, table):
        con.execute("ALTER TABLE {} ADD COLUMN {} {}".format(table, name, ddl))
        print("  + {}.{}".format(table, name))


def create_tables(con):
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS source_registry (
            source_id TEXT PRIMARY KEY,
            source_group TEXT NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            url TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            priority INTEGER NOT NULL DEFAULT 100,
            basis_date TEXT,
            collected_at TEXT,
            applied_at TEXT,
            last_run_id TEXT,
            last_status TEXT,
            record_count INTEGER DEFAULT 0,
            file_sha256 TEXT,
            is_authoritative INTEGER NOT NULL DEFAULT 0,
            note TEXT
        );

        CREATE TABLE IF NOT EXISTS ingest_runs (
            run_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_group TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            status TEXT,
            basis_date TEXT,
            kind TEXT,
            origin TEXT,
            file_name TEXT,
            file_sha256 TEXT,
            file_bytes INTEGER,
            rows_read INTEGER DEFAULT 0,
            certs_read INTEGER DEFAULT 0,
            rows_new INTEGER DEFAULT 0,
            rows_changed INTEGER DEFAULT 0,
            rows_removed INTEGER DEFAULT 0,
            rows_upserted INTEGER DEFAULT 0,
            certs_new INTEGER DEFAULT 0,
            certs_changed INTEGER DEFAULT 0,
            certs_removed INTEGER DEFAULT 0,
            is_authoritative INTEGER DEFAULT 0,
            forced INTEGER DEFAULT 0,
            error TEXT
        );

        CREATE TABLE IF NOT EXISTS source_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id TEXT NOT NULL,
            natural_key TEXT NOT NULL,
            cert_no TEXT,
            company TEXT,
            product TEXT,
            model_count INTEGER DEFAULT 0,
            cert_start TEXT,
            cert_end TEXT,
            row_hash TEXT,
            payload TEXT,
            basis_date TEXT,
            first_seen_run TEXT,
            last_seen_run TEXT,
            is_current INTEGER DEFAULT 1,
            certification_id INTEGER,
            product_id INTEGER,
            UNIQUE(source_id, natural_key, row_hash)
        );

        CREATE TABLE IF NOT EXISTS product_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            run_id TEXT,
            field TEXT,
            old_value TEXT,
            new_value TEXT,
            changed_at TEXT
        );

        CREATE TABLE IF NOT EXISTS epd_impacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            certification_id INTEGER,
            cert_key TEXT,
            cert_no TEXT,
            product_id INTEGER,
            impact TEXT,
            stage TEXT,
            value REAL,
            unit TEXT,
            basis_date TEXT,
            source_id TEXT,
            first_seen_run TEXT,
            last_seen_run TEXT,
            is_current INTEGER DEFAULT 1,
            UNIQUE(cert_key, impact, stage, basis_date)
        );

        CREATE INDEX IF NOT EXISTS idx_registry_group ON source_registry(source_group);
        CREATE INDEX IF NOT EXISTS idx_runs_source ON ingest_runs(source_id, started_at);
        CREATE INDEX IF NOT EXISTS idx_sr_key ON source_records(source_id, natural_key);
        CREATE INDEX IF NOT EXISTS idx_sr_current ON source_records(source_id, is_current);
        CREATE INDEX IF NOT EXISTS idx_cert_key ON certifications(cert_key);
        CREATE INDEX IF NOT EXISTS idx_cert_key_pid ON certifications(cert_key, product_id);
        CREATE INDEX IF NOT EXISTS idx_cert_match ON certifications(cert_match, is_current);
        CREATE INDEX IF NOT EXISTS idx_cert_active ON certifications(is_active);
        CREATE INDEX IF NOT EXISTS idx_cert_cancel ON certifications(cancel_date);
        CREATE INDEX IF NOT EXISTS idx_products_active ON products(is_active);
        CREATE INDEX IF NOT EXISTS idx_products_category_group ON products(category_group);
        CREATE INDEX IF NOT EXISTS idx_epd_key ON epd_impacts(cert_key);
        CREATE INDEX IF NOT EXISTS idx_epd_impact ON epd_impacts(impact);
        """
    )


def seed_registry(con):
    now = cfg.now_iso()
    seeds = [
        ("mat_file", "mat", "에코스퀘어 건설자재정보 DB 파일", "file", 10, "2026-06-10", 5331, 1,
         "2026-06-10 기준 CSV/엑셀"),
        ("mat_api", "mat", "공공데이터포털 15067983", "api", 10, "2026-06-10", 0, 0,
         "파일과 같은 데이터. 교차확인용"),
        ("label_file", "label", "에코스퀘어 환경표지 인증제품 파일", "file", 20, "2026-09-30", 9241, 1,
         "2026-09-30 기준 XLSX. inbox 수동 투입"),
        ("label_api", "label", "공공데이터포털 15043624", "api", 20, "2026-01-31", 0, 0,
         "2026-01-31 스냅샷. 교차확인용"),
        ("epd_file", "epd", "에코스퀘어 환경성적표지 파일", "file", 30, "2026-09-30", 4079, 1,
         "2026-09-30 기준 XLSX. inbox 수동 투입"),
        ("epd_api", "epd", "공공데이터포털 15089157", "api", 30, "2026-01-31", 0, 0,
         "2026-01-31 스냅샷. 교차확인용"),
        ("kaca_crawl", "kaca", "KACA 친환경 건축자재(HB)", "crawl", 40, "2026-11-13", 792, 1,
         "사이트 기준일 없음. 수집일 기준"),
        ("energy_api", "energy", "한국에너지공단 에너지소비효율", "api", 50, "", 0, 0,
         "창세트, 변압기, 삼상유도전동기, 멀티전기히트펌프시스템 4개만"),
        ("kaca_fbm", "kaca", "KACA FBM(바닥재)", "crawl", 41, "", 0, 0,
         "검색 결과 0건. 수집 대상 없음"),
        ("kaca_hi", "kaca", "KACA HI(실내건축자재)", "crawl", 42, "", 0, 0,
         "검색 결과 0건. 수집 대상 없음"),
        ("kaca_lci", "epd", "KACA LCI DB", "crawl", 31, "", 0, 0,
         "소개 페이지만 있고 목록이 없어 수집 불가"),
    ]
    for row in seeds:
        source_id, group, name, kind, priority, basis, count, authoritative, note = row
        enabled = 0 if source_id in ("kaca_fbm", "kaca_hi", "kaca_lci") else 1
        con.execute(
            "INSERT INTO source_registry "
            "(source_id, source_group, name, kind, priority, basis_date, "
            " record_count, is_authoritative, note, enabled) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_id) DO UPDATE SET "
            " source_group=excluded.source_group, name=excluded.name, "
            " kind=excluded.kind, priority=excluded.priority, note=excluded.note, "
            " enabled=excluded.enabled",
            (source_id, group, name, kind, priority, basis, count, authoritative,
             note, enabled),
        )
    print("  source_registry {}개 채널".format(len(seeds)))


def backfill(con):
    today = datetime.now().strftime("%Y-%m-%d")
    scheme_meta = {
        cfg.SCHEME_LABEL: ("label_file", "2026-09-30"),
        cfg.SCHEME_GR: ("mat_file", "2026-06-10"),
        cfg.SCHEME_EPD: ("epd_file", "2026-09-30"),
        cfg.SCHEME_EPD_MRA: ("epd_file", "2026-09-30"),
        cfg.SCHEME_HB: ("kaca_crawl", "2026-11-13"),
    }

    rows = con.execute(
        "SELECT id, scheme, cert_no, cert_end, cert_key, cert_match "
        "FROM certifications WHERE cert_key IS NULL OR cert_key='' "
        "OR basis_date IS NULL OR basis_date='' "
        "OR source_id IS NULL OR source_id=''"
    ).fetchall()
    updates = []
    for cert_id, scheme, cert_no, cert_end, cert_key, cert_match in rows:
        key = cert_key or cfg.make_cert_key(scheme, cert_no)
        source_id, basis = scheme_meta.get(scheme, ("", ""))
        end = (cert_end or "").strip()
        if not end:
            status = "unknown"
        elif end >= today:
            status = "active"
        else:
            status = "expired"
        match = cfg.cert_match_value(key) if key else (cert_match or "")
        updates.append((key, match, basis, source_id, status, cert_id))
    con.executemany(
        "UPDATE certifications SET cert_key=?, cert_match=?, basis_date=?, "
        "source_id=?, status=? WHERE id=?",
        updates,
    )
    print("  certifications {}행 cert_key 백필".format(len(updates)))

    con.execute(
        "UPDATE products SET is_active=1 WHERE is_active IS NULL"
    )
    con.execute(
        "UPDATE certifications SET is_current=1 WHERE is_current IS NULL"
    )
    con.execute(
        "UPDATE certifications SET is_active=1 WHERE is_active IS NULL"
    )

    duplicates = con.execute(
        "SELECT cert_key, product_id FROM certifications WHERE is_current=1 "
        "GROUP BY cert_key, product_id HAVING COUNT(*) > 1").fetchall()
    for cert_key, product_id in duplicates:
        rows = con.execute(
            "SELECT id FROM certifications WHERE cert_key=? AND product_id=? "
            "AND is_current=1 ORDER BY basis_date DESC, (row_hash IS NULL), "
            "is_active DESC, cert_end DESC, id DESC",
            (cert_key, product_id)).fetchall()
        con.executemany(
            "UPDATE certifications SET is_current=0, is_active=0, "
            "status='duplicate' WHERE id=?", [(row[0],) for row in rows[1:]])
    if duplicates:
        print("  중복 현재 인증 {}쌍 정리".format(len(duplicates)))
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_cert_current "
        "ON certifications(cert_key, product_id) WHERE is_current=1")

    # 제품 기준일은 연결된 인증의 최신 기준일로 둔다.
    con.execute(
        """
        UPDATE products SET basis_date = COALESCE((
            SELECT MAX(c.basis_date) FROM certifications c
            WHERE c.product_id = products.id AND c.is_current = 1
        ), '')
        WHERE basis_date IS NULL OR basis_date = ''
        """
    )

    con.execute(
        "UPDATE source_registry SET last_status='migrated' "
        "WHERE source_id IN ('mat_file','label_file','epd_file','kaca_crawl') "
        "AND (last_status IS NULL OR last_status='')"
    )

    for source_id, (group, kind) in cfg.CHANNELS.items():
        if kind == "api":
            # API 채널은 실제로 수집한 뒤 run이 기록한다.
            continue
        scheme = cfg.GROUPS[group]["scheme"]
        count = con.execute(
            "SELECT COUNT(DISTINCT cert_key) FROM certifications "
            "WHERE scheme=? AND is_current=1",
            (scheme,),
        ).fetchone()[0]
        con.execute(
            "UPDATE source_registry SET record_count=? WHERE source_id=?",
            (count, source_id),
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=cfg.DB_PATH)
    args = parser.parse_args()

    db_path = os.path.abspath(args.db)
    if not os.path.isfile(db_path):
        raise SystemExit("DB가 없습니다: {}".format(db_path))

    backup = db_path + ".bak_20261125"
    if not os.path.isfile(backup):
        shutil.copy2(db_path, backup)
        print("백업: {}".format(backup))

    con = sqlite3.connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        print("컬럼 추가")
        add_column(con, "products", "is_active", "INTEGER DEFAULT 1")
        add_column(con, "products", "first_seen_run", "TEXT")
        add_column(con, "products", "last_seen_run", "TEXT")
        add_column(con, "products", "row_hash", "TEXT")
        add_column(con, "products", "basis_date", "TEXT")
        add_column(con, "products", "category_group", "TEXT")

        add_column(con, "certifications", "cert_key", "TEXT")
        add_column(con, "certifications", "is_active", "INTEGER DEFAULT 1")
        add_column(con, "certifications", "is_current", "INTEGER DEFAULT 1")
        add_column(con, "certifications", "status", "TEXT")
        add_column(con, "certifications", "basis_date", "TEXT")
        add_column(con, "certifications", "first_seen_run", "TEXT")
        add_column(con, "certifications", "last_seen_run", "TEXT")
        add_column(con, "certifications", "row_hash", "TEXT")
        add_column(con, "certifications", "source_id", "TEXT")
        add_column(con, "certifications", "cancel_date", "TEXT")
        add_column(con, "certifications", "cancel_reason", "TEXT")
        add_column(con, "certifications", "cancel_source", "TEXT")

        print("테이블 생성")
        create_tables(con)
        print("레지스트리 시드")
        seed_registry(con)
        con.commit()
        print("백필")
        con.execute("BEGIN IMMEDIATE")
        backfill(con)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    con = sqlite3.connect(db_path)
    print()
    print("=" * 62)
    print("마이그레이션 완료")
    for table in ("products", "certifications", "source_registry",
                  "ingest_runs", "source_records", "epd_impacts"):
        count = con.execute("SELECT COUNT(*) FROM {}".format(table)).fetchone()[0]
        print("  {:<18} {:>8,} 행".format(table, count))
    print("  고유 인증(cert_key) {:>8,}".format(
        con.execute(
            "SELECT COUNT(DISTINCT cert_key) FROM certifications WHERE is_current=1"
        ).fetchone()[0]
    ))
    con.close()


if __name__ == "__main__":
    main()
