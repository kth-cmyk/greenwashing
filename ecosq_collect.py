# -*- coding: utf-8 -*-
"""에코스퀘어 인증현황 게시글과 첨부파일을 수집한다.

사용:
  python ecosq_collect.py --posts-only
  python ecosq_collect.py --download
  python ecosq_collect.py --all

게시판:
  label        환경표지 인증제품현황 (BBS0144)
  label_cancel 환경표지 인증취소현황 (BBS0146)
  epd          환경성적표지 인증제품현황 (BBS0077)
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ecosq_api as api

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data", "ecosq")
POSTS_PATH = os.path.join(DATA_DIR, "posts.json")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")
LOG_PATH = os.path.join(DATA_DIR, "collect.log")

BOARDS = [
    ("label", api.BOARD_LABEL),
    ("label_cancel", api.BOARD_LABEL_CANCEL),
    ("epd", api.BOARD_EPD),
]
BOARD_BY_KIND = dict(BOARDS)


def log(message):
    os.makedirs(DATA_DIR, exist_ok=True)
    line = "[{}] {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), message)
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def safe_name(name):
    name = os.path.basename(name or "attachment")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return name[:180]


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_posts():
    posts = []
    for kind, board in BOARDS:
        rows = api.list_posts(board)
        log("{} 목록 {}건".format(kind, len(rows)))
        for index, row in enumerate(rows, 1):
            detail = api.fetch_detail(board, row["BBS_SN"])
            info = detail["info"]
            posts.append({
                "kind": kind,
                "board": board,
                "bbs_sn": row["BBS_SN"],
                "title": info.get("PST_TTL") or row.get("PST_TTL"),
                "registered": info.get("FRST_REG_DT") or row.get("FRST_REG_DT"),
                "registered_ymd": row.get("FRST_REG_YMD"),
                "content": info.get("HTML_CONTS_CN") or row.get("HTML_CONTS_CN"),
                "atch_file_sn": info.get("ATCH_FILE_SN") or row.get("ATCH_FILE_SN"),
                "files": detail["files"],
            })
            if index % 20 == 0 or index == len(rows):
                log("{} 상세 {}/{}".format(kind, index, len(rows)))
            time.sleep(0.25)
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(POSTS_PATH, "w", encoding="utf-8") as f:
        json.dump(posts, f, ensure_ascii=False, indent=1)
    log("게시글 저장 {}건 → {}".format(len(posts), POSTS_PATH))
    return posts


def load_manifest():
    if os.path.exists(MANIFEST_PATH):
        with open(MANIFEST_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_manifest(manifest):
    tmp = MANIFEST_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    os.replace(tmp, MANIFEST_PATH)


def expected_size(kind, info):
    # 오래된 게시글은 목록의 첨부 크기가 1로 고정되어 있다. 실제 크기는 받은 뒤 확인한다.
    if kind == "label_cancel":
        return 0
    try:
        size = int(info.get("ATCH_FILE_SZ") or 0)
    except (TypeError, ValueError):
        return 0
    return 0 if size <= 1 else size


def download_files(delay=1.0, limit=None):
    if not os.path.exists(POSTS_PATH):
        posts = collect_posts()
    else:
        with open(POSTS_PATH, encoding="utf-8") as f:
            posts = json.load(f)
    manifest = load_manifest()
    ok = skipped = failed = 0
    selected = posts[:limit] if limit else posts
    for index, post in enumerate(selected, 1):
        kind = post["kind"]
        bbs_sn = post["bbs_sn"]
        files = post.get("files") or []
        if not files:
            log("첨부 없음 {} {}".format(kind, bbs_sn))
            continue
        info = files[0]
        original = info.get("ATCH_FILE_NM") or info.get("ORGNL_FILE_NM") or "attachment"
        folder = os.path.join(DATA_DIR, kind)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "{}_{}".format(bbs_sn, safe_name(original)))
        key = "{}/{}".format(kind, bbs_sn)
        exp = expected_size(kind, info)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            if not exp or os.path.getsize(path) == exp:
                skipped += 1
                manifest[key] = {
                    "kind": kind, "bbs_sn": bbs_sn, "title": post["title"],
                    "file_name": original, "local_path": path,
                    "bytes": os.path.getsize(path), "sha256": sha256(path),
                }
                continue
            os.remove(path)
        try:
            board = post.get("board") or BOARD_BY_KIND[kind]
            size, content_type = api.download_attachment(
                board, info, path, timeout=600)
            if exp and size != exp:
                raise api.EcosqError("크기 불일치 {} != {}".format(size, exp))
            manifest[key] = {
                "kind": kind, "bbs_sn": bbs_sn, "title": post["title"],
                "file_name": original, "local_path": path,
                "bytes": size, "sha256": sha256(path),
                "content_type": content_type,
                "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            ok += 1
        except Exception as exc:
            failed += 1
            log("실패 {} {}: {}".format(kind, bbs_sn, exc))
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
        if index % 10 == 0 or index == len(selected):
            log("다운로드 {}/{} 성공={} 건너뜀={} 실패={}".format(
                index, len(selected), ok, skipped, failed))
            save_manifest(manifest)
        time.sleep(delay)
    save_manifest(manifest)
    log("다운로드 완료 성공={} 건너뜀={} 실패={}".format(ok, skipped, failed))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--posts-only", action="store_true")
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    if args.posts_only:
        collect_posts()
    elif args.download:
        download_files(args.delay, args.limit)
    elif args.all:
        collect_posts()
        download_files(args.delay, args.limit)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
