# -*- coding: utf-8 -*-
"""에코스퀘어 첨부파일을 greenwashing.db의 ecs_* 테이블에 적재한다.

- 월별 엑셀은 제품·인증 단위로 중복을 합친다. 같은 제품이 여러 달에 나오면
  first_seen / last_seen / seen_count만 늘어난다.
- 취소 공고는 ecs_cancellations에 한 줄씩 남기고, certifications에도
  cancel_date / cancel_reason을 채운다.

사용:
  python ecosq_ingest.py --limit 2
  python ecosq_ingest.py --apply
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ecosq_parse as ep
import ingest_config as cfg

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data", "ecosq")
POSTS_PATH = os.path.join(DATA_DIR, "posts.json")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")
LOG_PATH = os.path.join(DATA_DIR, "ingest.log")

BOARD_BY_KIND = {
    "label": "BBS0144",
    "label_cancel": "BBS0146",
    "epd": "BBS0077",
}

PYHWP_PYTHON = os.environ.get("PYHWP_PYTHON", "")
PYHWP_PATH = os.environ.get("PYHWP_PATH", "")


def log(message):
    line = "[{}] {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), message)
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def norm(value):
    return cfg.norm_match(value)


def dedupe_key(*parts):
    raw = "|".join(str(part or "") for part in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def ensure_schema(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS ecs_posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        board TEXT,
        bbs_sn INTEGER NOT NULL,
        title TEXT,
        registered TEXT,
        content TEXT,
        source_url TEXT,
        UNIQUE(kind, bbs_sn)
    );
    CREATE TABLE IF NOT EXISTS ecs_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        post_id INTEGER NOT NULL,
        file_name TEXT,
        local_path TEXT,
        bytes INTEGER,
        sha256 TEXT,
        content_type TEXT,
        downloaded_at TEXT,
        UNIQUE(post_id, file_name)
    );
    CREATE TABLE IF NOT EXISTS ecs_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        snapshot_date TEXT,
        post_id INTEGER,
        source_file TEXT,
        rows_parsed INTEGER,
        rows_unique INTEGER,
        parsed_at TEXT,
        error TEXT,
        UNIQUE(kind, post_id, source_file)
    );
    CREATE TABLE IF NOT EXISTS ecs_label_products (
        dedupe_key TEXT PRIMARY KEY,
        scheme TEXT,
        cert_no TEXT,
        cert_no_norm TEXT,
        category TEXT,
        company TEXT,
        company_norm TEXT,
        product_name TEXT,
        name_norm TEXT,
        model TEXT,
        model_norm TEXT,
        product_type TEXT,
        purpose TEXT,
        cert_reason TEXT,
        cert_start TEXT,
        cert_end TEXT,
        first_cert_date TEXT,
        business_no TEXT,
        region TEXT,
        factory TEXT,
        first_seen TEXT,
        last_seen TEXT,
        seen_count INTEGER DEFAULT 1,
        last_source_file TEXT
    );
    CREATE TABLE IF NOT EXISTS ecs_epd_products (
        dedupe_key TEXT PRIMARY KEY,
        scheme TEXT,
        cert_no TEXT,
        cert_no_norm TEXT,
        company TEXT,
        company_norm TEXT,
        business_no TEXT,
        impact_category TEXT,
        cert_type TEXT,
        product_group TEXT,
        product_name TEXT,
        name_norm TEXT,
        factory_address TEXT,
        sheet_name TEXT,
        first_seen TEXT,
        last_seen TEXT,
        seen_count INTEGER DEFAULT 1,
        last_source_file TEXT
    );
    CREATE TABLE IF NOT EXISTS ecs_cancellations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scheme TEXT,
        source_kind TEXT,
        source_post INTEGER,
        source_file TEXT,
        source_page INTEGER,
        source_table INTEGER,
        row_no INTEGER,
        category TEXT,
        company TEXT,
        company_norm TEXT,
        product_name TEXT,
        name_norm TEXT,
        cert_type TEXT,
        cert_no TEXT,
        cert_no_norm TEXT,
        reason TEXT,
        cancel_date TEXT,
        UNIQUE(source_kind, source_post, source_file, source_page, source_table, row_no)
    );
    CREATE INDEX IF NOT EXISTS idx_ecs_label_cert ON ecs_label_products(cert_no_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_label_name ON ecs_label_products(name_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_label_company ON ecs_label_products(company_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_epd_cert ON ecs_epd_products(cert_no_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_epd_name ON ecs_epd_products(name_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_cancel_cert ON ecs_cancellations(cert_no_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_cancel_company ON ecs_cancellations(company_norm);
    """)


BULK_INDEXES = [
    "idx_ecs_label_cert", "idx_ecs_label_name", "idx_ecs_label_company",
    "idx_ecs_epd_cert", "idx_ecs_epd_name",
    "idx_ecs_cancel_cert", "idx_ecs_cancel_company",
]


def drop_bulk_indexes(con):
    for name in BULK_INDEXES:
        con.execute("DROP INDEX IF EXISTS " + name)


def create_bulk_indexes(con):
    con.executescript("""
    CREATE INDEX IF NOT EXISTS idx_ecs_label_cert ON ecs_label_products(cert_no_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_label_name ON ecs_label_products(name_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_label_company ON ecs_label_products(company_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_epd_cert ON ecs_epd_products(cert_no_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_epd_name ON ecs_epd_products(name_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_cancel_cert ON ecs_cancellations(cert_no_norm);
    CREATE INDEX IF NOT EXISTS idx_ecs_cancel_company ON ecs_cancellations(company_norm);
    """)


def load_posts():
    with open(POSTS_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_manifest():
    if not os.path.exists(MANIFEST_PATH):
        return {}
    with open(MANIFEST_PATH, encoding="utf-8") as f:
        return json.load(f)


def post_url(post):
    board = post.get("board") or BOARD_BY_KIND.get(post["kind"], "")
    if post["kind"] == "epd":
        return ("https://ecosq.or.kr/websquare.do#w2xPath=/ui/cer/ic/oh/ICOH610M02.xml"
                "&tmpltNo={}&bbsSn={}".format(board, post["bbs_sn"]))
    return ("https://ecosq.or.kr/websquare.do#w2xPath=/ui/cer/ic/oa/ICOA170M02.xml"
            "&tmpltNo={}&bbsSn={}".format(board, post["bbs_sn"]))


def upsert_posts(con, posts):
    for post in posts:
        con.execute(
            "INSERT INTO ecs_posts (kind, board, bbs_sn, title, registered, content, source_url) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(kind, bbs_sn) DO UPDATE SET "
            "board=excluded.board, title=excluded.title, registered=excluded.registered, "
            "content=excluded.content, source_url=excluded.source_url",
            (post["kind"], post.get("board") or BOARD_BY_KIND.get(post["kind"]),
             post["bbs_sn"], post.get("title"), post.get("registered"),
             post.get("content"), post_url(post)))


def upsert_attachments(con, posts, manifest):
    for post in posts:
        key = "{}/{}".format(post["kind"], post["bbs_sn"])
        item = manifest.get(key)
        if not item:
            continue
        post_id = con.execute(
            "SELECT id FROM ecs_posts WHERE kind=? AND bbs_sn=?",
            (post["kind"], post["bbs_sn"])).fetchone()[0]
        local_path = item.get("local_path") or ""
        try:
            local_path = os.path.relpath(local_path, BASE_DIR)
        except (TypeError, ValueError):
            pass
        con.execute(
            "INSERT INTO ecs_attachments (post_id, file_name, local_path, bytes, sha256, "
            "content_type, downloaded_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(post_id, file_name) DO UPDATE SET "
            "local_path=excluded.local_path, bytes=excluded.bytes, sha256=excluded.sha256, "
            "content_type=excluded.content_type, downloaded_at=excluded.downloaded_at",
            (post_id, item.get("file_name"), local_path, item.get("bytes"),
             item.get("sha256"), item.get("content_type"), item.get("downloaded_at")))


LABEL_SQL = """
INSERT INTO ecs_label_products (
 dedupe_key, scheme, cert_no, cert_no_norm, category, company, company_norm,
 product_name, name_norm, model, model_norm, product_type, purpose, cert_reason,
 cert_start, cert_end, first_cert_date, business_no, region, factory,
 first_seen, last_seen, seen_count, last_source_file
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(dedupe_key) DO UPDATE SET
 cert_no=COALESCE(NULLIF(excluded.cert_no,''), cert_no),
 cert_no_norm=COALESCE(NULLIF(excluded.cert_no_norm,''), cert_no_norm),
 category=COALESCE(NULLIF(excluded.category,''), category),
 company=COALESCE(NULLIF(excluded.company,''), company),
 company_norm=COALESCE(NULLIF(excluded.company_norm,''), company_norm),
 product_name=COALESCE(NULLIF(excluded.product_name,''), product_name),
 name_norm=COALESCE(NULLIF(excluded.name_norm,''), name_norm),
 model=COALESCE(NULLIF(excluded.model,''), model),
 model_norm=COALESCE(NULLIF(excluded.model_norm,''), model_norm),
 product_type=COALESCE(NULLIF(excluded.product_type,''), product_type),
 purpose=COALESCE(NULLIF(excluded.purpose,''), purpose),
 cert_reason=COALESCE(NULLIF(excluded.cert_reason,''), cert_reason),
 cert_start=COALESCE(NULLIF(excluded.cert_start,''), cert_start),
 cert_end=COALESCE(NULLIF(excluded.cert_end,''), cert_end),
 first_cert_date=COALESCE(NULLIF(excluded.first_cert_date,''), first_cert_date),
 business_no=COALESCE(NULLIF(excluded.business_no,''), business_no),
 region=COALESCE(NULLIF(excluded.region,''), region),
 factory=COALESCE(NULLIF(excluded.factory,''), factory),
 first_seen=CASE WHEN excluded.first_seen < first_seen THEN excluded.first_seen ELSE first_seen END,
 last_seen=CASE WHEN excluded.last_seen > last_seen THEN excluded.last_seen ELSE last_seen END,
 seen_count=seen_count + excluded.seen_count,
 last_source_file=excluded.last_source_file
"""

EPD_SQL = """
INSERT INTO ecs_epd_products (
 dedupe_key, scheme, cert_no, cert_no_norm, company, company_norm, business_no,
 impact_category, cert_type, product_group, product_name, name_norm,
 factory_address, sheet_name, first_seen, last_seen, seen_count, last_source_file
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(dedupe_key) DO UPDATE SET
 cert_no=COALESCE(NULLIF(excluded.cert_no,''), cert_no),
 cert_no_norm=COALESCE(NULLIF(excluded.cert_no_norm,''), cert_no_norm),
 company=COALESCE(NULLIF(excluded.company,''), company),
 company_norm=COALESCE(NULLIF(excluded.company_norm,''), company_norm),
 business_no=COALESCE(NULLIF(excluded.business_no,''), business_no),
 impact_category=COALESCE(NULLIF(excluded.impact_category,''), impact_category),
 cert_type=COALESCE(NULLIF(excluded.cert_type,''), cert_type),
 product_group=COALESCE(NULLIF(excluded.product_group,''), product_group),
 product_name=COALESCE(NULLIF(excluded.product_name,''), product_name),
 name_norm=COALESCE(NULLIF(excluded.name_norm,''), name_norm),
 factory_address=COALESCE(NULLIF(excluded.factory_address,''), factory_address),
 first_seen=CASE WHEN excluded.first_seen < first_seen THEN excluded.first_seen ELSE first_seen END,
 last_seen=CASE WHEN excluded.last_seen > last_seen THEN excluded.last_seen ELSE last_seen END,
 seen_count=seen_count + excluded.seen_count,
 last_source_file=excluded.last_source_file
"""


def ingest_label_file(con, post, path, snapshot_date):
    rows = ep.parse_label_excel(path, snapshot_date, os.path.basename(path))
    grouped = {}
    for row in rows:
        cert_no = row.get("cert_no") or ""
        cert_no_norm = cfg.normalize_cert(cfg.SCHEME_LABEL, cert_no) if cert_no else ""
        name_norm = norm(row.get("product_name"))
        company_norm = norm(row.get("company"))
        model_norm = norm(row.get("model"))
        key = dedupe_key(cfg.SCHEME_LABEL, cert_no_norm, name_norm, company_norm,
                         model_norm, row.get("cert_start"), row.get("cert_end"))
        if key in grouped:
            grouped[key] = (grouped[key][0] + 1, grouped[key][1])
        else:
            grouped[key] = (1, row)
    values = []
    for key, (count, row) in grouped.items():
        cert_no = row.get("cert_no") or ""
        cert_no_norm = cfg.normalize_cert(cfg.SCHEME_LABEL, cert_no) if cert_no else ""
        values.append((
            key, cfg.SCHEME_LABEL, cert_no, cert_no_norm,
            row.get("category") or "", row.get("company") or "", norm(row.get("company")),
            row.get("product_name") or "", norm(row.get("product_name")),
            row.get("model") or "", norm(row.get("model")),
            row.get("product_type") or "", row.get("purpose") or "",
            row.get("cert_reason") or "", row.get("cert_start") or "",
            row.get("cert_end") or "", row.get("first_cert_date") or "",
            row.get("business_no") or "", row.get("region") or "", row.get("factory") or "",
            snapshot_date, snapshot_date, count, os.path.basename(path),
        ))
    con.executemany(LABEL_SQL, values)
    return len(rows), len(values)


def ingest_epd_file(con, post, path, snapshot_date):
    rows = ep.parse_epd_excel(path, snapshot_date, os.path.basename(path))
    grouped = {}
    for row in rows:
        cert_no = row.get("cert_no") or ""
        cert_no_norm = cfg.normalize_cert(cfg.SCHEME_EPD, cert_no) if cert_no else ""
        name_norm = norm(row.get("product_name"))
        company_norm = norm(row.get("company"))
        key = dedupe_key(cfg.SCHEME_EPD, cert_no_norm, name_norm, company_norm,
                         row.get("impact_category"), row.get("sheet_name"))
        if key in grouped:
            grouped[key] = (grouped[key][0] + 1, grouped[key][1])
        else:
            grouped[key] = (1, row)
    values = []
    for key, (count, row) in grouped.items():
        cert_no = row.get("cert_no") or ""
        cert_no_norm = cfg.normalize_cert(cfg.SCHEME_EPD, cert_no) if cert_no else ""
        values.append((
            key, cfg.SCHEME_EPD, cert_no, cert_no_norm,
            row.get("company") or "", norm(row.get("company")),
            row.get("business_no") or "", row.get("impact_category") or "",
            row.get("cert_type") or "", row.get("product_group") or "",
            row.get("product_name") or "", norm(row.get("product_name")),
            row.get("factory_address") or "", row.get("sheet_name") or "",
            snapshot_date, snapshot_date, count, os.path.basename(path),
        ))
    con.executemany(EPD_SQL, values)
    return len(rows), len(values)


def ingest_cancellations(con, post, path):
    kind = post["kind"]
    if path.lower().endswith(".pdf"):
        rows = ep.parse_cancel_pdf(path, os.path.basename(path), post["bbs_sn"])
    elif path.lower().endswith((".hwp", ".hwpx")):
        if not PYHWP_PYTHON or not os.path.exists(PYHWP_PYTHON):
            raise RuntimeError(
                "HWP를 읽으려면 PYHWP_PYTHON 환경변수에 pyhwp가 설치된 Python 경로를 넣으세요.")
        rows = ep.parse_cancel_hwp(
            path, os.path.basename(path), post["bbs_sn"], PYHWP_PYTHON, PYHWP_PATH)
    else:
        raise RuntimeError("지원하지 않는 취소 공고 형식: {}".format(path))
    scheme = cfg.SCHEME_LABEL if kind == "label_cancel" else cfg.SCHEME_EPD
    fallback_date = ep.snapshot_date_from_title(
        post.get("title"), post.get("registered_ymd") or post.get("registered"))
    values = []
    for row in rows:
        cert_no = row.get("cert_no") or ""
        cert_no_norm = cfg.normalize_cert(scheme, cert_no) if cert_no else ""
        reason = re.sub(r"\s+", " ", row.get("reason") or "").strip() or "사유 미상"
        cancel_date = row.get("cancel_date") or fallback_date
        values.append((
            scheme, kind, post["bbs_sn"], os.path.basename(path),
            row.get("source_page") or 1, row.get("source_table") or 1, row.get("row_no") or 0,
            row.get("category") or "", row.get("company") or "",
            norm(row.get("company")), row.get("product_name") or "",
            norm(row.get("product_name")), row.get("cert_type") or "",
            cert_no, cert_no_norm, reason, cancel_date,
        ))
    con.executemany(
        "INSERT INTO ecs_cancellations (scheme, source_kind, source_post, source_file, "
        "source_page, source_table, row_no, category, company, company_norm, product_name, "
        "name_norm, cert_type, cert_no, cert_no_norm, reason, cancel_date) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source_kind, source_post, source_file, source_page, source_table, row_no) "
        "DO UPDATE SET company=excluded.company, company_norm=excluded.company_norm, "
        "product_name=excluded.product_name, name_norm=excluded.name_norm, "
        "cert_type=excluded.cert_type, cert_no=excluded.cert_no, "
        "cert_no_norm=excluded.cert_no_norm, reason=excluded.reason, "
        "cancel_date=excluded.cancel_date",
        values)
    return len(rows)


def find_local_file(post, manifest):
    item = manifest.get("{}/{}".format(post["kind"], post["bbs_sn"]))
    if not item:
        return None
    path = item.get("local_path")
    if path and os.path.exists(path):
        return path
    return None


def is_cancel_post(post, path):
    if post["kind"] == "label_cancel":
        return True
    # 환경성적표지 게시판에는 월별 유효인증 엑셀과 취소 공고 PDF가 섞여 있다.
    return (post["kind"] == "epd"
            and path.lower().endswith((".pdf", ".hwp", ".hwpx")))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.path.join(BASE_DIR, "greenwashing.db"))
    parser.add_argument("--data-dir", default=DATA_DIR)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--kind", choices=["label", "label_cancel", "epd"], default=None)
    parser.add_argument("--force", action="store_true",
                        help="이미 성공한 스냅샷도 다시 적재")
    parser.add_argument("--fast", action="store_true",
                        help="대량 적재 중 보조 인덱스를 잠시 제거")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    if not os.path.exists(POSTS_PATH):
        raise SystemExit("posts.json이 없습니다. ecosq_collect.py --posts-only 먼저 실행하세요.")
    posts = load_posts()
    manifest = load_manifest()
    con = sqlite3.connect(args.db, timeout=120)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    ensure_schema(con)
    if args.fast:
        drop_bulk_indexes(con)
        con.commit()
        log("빠른 적재: 보조 인덱스 제거")

    upsert_posts(con, posts)
    upsert_attachments(con, posts, manifest)
    con.commit()

    selected = [p for p in posts if find_local_file(p, manifest)]
    if args.kind:
        selected = [p for p in selected if p["kind"] == args.kind]
    selected.sort(key=lambda p: (p["kind"] != "label", p.get("registered") or "", p["bbs_sn"]))
    if args.limit:
        selected = selected[:args.limit]

    done = skipped = failed = 0
    for index, post in enumerate(selected, 1):
        path = find_local_file(post, manifest)
        snapshot_date = ep.snapshot_date_from_title(
            post.get("title"), post.get("registered_ymd") or post.get("registered"))
        if not args.force:
            already = con.execute(
                "SELECT rows_parsed FROM ecs_snapshots WHERE kind=? AND post_id=? "
                "AND source_file=? AND (error IS NULL OR error='')",
                (post["kind"], post["bbs_sn"], os.path.basename(path))).fetchone()
            if already and (already[0] or 0) > 0:
                skipped += 1
                continue
        try:
            cancel = is_cancel_post(post, path)
            if cancel:
                parsed = ingest_cancellations(con, post, path)
                unique = parsed
                note = "cancel {} rows={}".format(snapshot_date, parsed)
            elif post["kind"] == "label":
                parsed, unique = ingest_label_file(con, post, path, snapshot_date)
                note = "label {} parsed={} unique={}".format(snapshot_date, parsed, unique)
            else:
                parsed, unique = ingest_epd_file(con, post, path, snapshot_date)
                note = "epd {} parsed={} unique={}".format(snapshot_date, parsed, unique)
            con.execute(
                "INSERT INTO ecs_snapshots (kind, snapshot_date, post_id, source_file, "
                "rows_parsed, rows_unique, parsed_at, error) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(kind, post_id, source_file) DO UPDATE SET "
                "rows_parsed=excluded.rows_parsed, rows_unique=excluded.rows_unique, "
                "parsed_at=excluded.parsed_at, error=''",
                (post["kind"], snapshot_date, post["bbs_sn"], os.path.basename(path),
                 parsed, unique, time.strftime("%Y-%m-%d %H:%M:%S"), ""))
            con.commit()
            done += 1
            log("[{}/{}] {} {}".format(index, len(selected), post["kind"], note))
        except Exception as exc:
            failed += 1
            con.rollback()
            con.execute(
                "INSERT INTO ecs_snapshots (kind, snapshot_date, post_id, source_file, "
                "rows_parsed, rows_unique, parsed_at, error) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(kind, post_id, source_file) DO UPDATE SET error=excluded.error",
                (post["kind"], snapshot_date, post["bbs_sn"], os.path.basename(path),
                 0, 0, time.strftime("%Y-%m-%d %H:%M:%S"), str(exc)[:500]))
            con.commit()
            log("[{}/{}] FAIL {} {}: {}".format(
                index, len(selected), post["kind"], post["bbs_sn"], exc))
    log("적재 완료 성공={} 실패={} 건너뜀={}".format(done, failed, skipped))
    for table in ("ecs_posts", "ecs_attachments", "ecs_snapshots",
                  "ecs_label_products", "ecs_epd_products", "ecs_cancellations"):
        count = con.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        log("{}: {:,}".format(table, count))
    if args.fast:
        create_bulk_indexes(con)
        con.commit()
        log("빠른 적재: 보조 인덱스 재생성 완료")
    con.close()


if __name__ == "__main__":
    main()
