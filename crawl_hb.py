# -*- coding: utf-8 -*-
"""한국공기청정협회 HB마크 인증현황 저속 크롤러.

목록 8페이지(100건씩)와 상세 794건을 순차 수집한다.
실행:
    python crawl_hb.py --limit 3
    python crawl_hb.py --list-only
    python crawl_hb.py
"""

import argparse
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

BASE = "https://kaca.or.kr"
LIST_URL = BASE + "/web_basic/certistatus/list.php?pagen=755"
VIEW_URL = BASE + "/web_basic/certistatus/view.php?pagen=756"
UA = "GreenwashResearch/0.1 (SeoulTech academic project; kth@g.seoultech.ac.kr)"

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data", "hb")
RAW_DIR = os.path.join(DATA_DIR, "raw")
LOG_PATH = os.path.join(DATA_DIR, "crawl.log")
LIST_JSONL = os.path.join(DATA_DIR, "list_items.jsonl")
ITEMS_JSONL = os.path.join(DATA_DIR, "hb_items.jsonl")


def log(message):
    line = "[{}] {}".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message)
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def sleep_between(delay, jitter):
    time.sleep(delay + random.uniform(0, jitter))


def fetch(url, data, referer):
    body = urllib.parse.urlencode(data).encode("utf-8")
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "ko-KR,ko;q=0.9",
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": referer,
    }
    last = None
    for attempt in range(3):
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            if error.code in (403, 429):
                raise SystemExit("차단됨 HTTP {}".format(error.code))
            last = error
        except Exception as error:
            last = error
        time.sleep(30 * (attempt + 1))
    raise SystemExit("요청 실패: {}".format(last))


def text(fragment):
    fragment = re.sub(r"(?i)<br\s*/?>", " ", fragment)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return " ".join(html.unescape(fragment).split())


def block_text(fragment):
    fragment = re.sub(r"(?i)<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    lines = [" ".join(line.split()) for line in html.unescape(fragment).splitlines()]
    return "\n".join(line for line in lines if line)


def parse_list(page):
    rows = []
    for chunk in page.split("<tr")[1:]:
        if "PostPageGoView" not in chunk:
            continue
        match = re.search(r"PostPageGoView\('(\d+)'", chunk)
        cells = re.findall(r"(?s)<td[^>]*>(.*?)</td>", chunk)
        if not match or len(cells) < 8:
            continue
        parts = re.split(r"(?i)<br\s*/?>", cells[3], maxsplit=1)
        period = [item.strip() for item in text(cells[6]).split("~")]
        rows.append({
            "seqno": match.group(1),
            "no": text(cells[0]),
            "company": text(cells[1]),
            "cert_kind": text(cells[2]),
            "hb_category": text(parts[0]),
            "hb_grade": text(parts[1]) if len(parts) > 1 else "",
            "product": text(cells[4]),
            "cert_no": text(cells[5]).replace(" ", ""),
            "cert_start": period[0] if period else "",
            "cert_end": period[1] if len(period) > 1 else "",
            "status": text(cells[7]),
        })
    return rows


def field(page, pattern):
    match = re.search(r"(?s)<th[^>]*>\s*(?:" + pattern + r")", page)
    if not match:
        return ""
    start = page.find("</th>", match.end())
    if start < 0:
        return ""
    start += len("</th>")
    following = page.find("<th", start)
    end = following if following >= 0 else page.find("</table>", start)
    if end < 0:
        end = len(page)
    return block_text(page[start:end])


def tagged(page, label):
    match = re.search(r"(?s)" + re.escape(label) + r"\s*</span>\s*:\s*(.*?)</li>", page)
    return text(match.group(1)) if match else ""


def parse_detail(page):
    return {
        "biz_no": field(page, r"사업자등록번호"),
        "hq_info": field(page, r"본사정보"),
        "cert_kind_detail": field(page, r"인증종류"),
        "hb_category_detail": tagged(page, "HB인증제품분류"),
        "hb_grade_detail": tagged(page, "HB인증등급"),
        "product_detail": field(page, r"제품상세"),
        "derived_models": field(page, r"파생모델"),
        "cert_start_detail": field(page, r"최초인증일"),
        "cert_end_detail": field(page, r"인증만료일"),
        "changed_at": field(page, r"최종변경일"),
        "change_reason": field(page, r"최종변경사유"),
        "remark": field(page, r"비고"),
        "status_detail": field(page, r"인증상태"),
    }


def read_or_fetch(path, url, data, referer, delay, jitter, force):
    if os.path.isfile(path) and not force:
        with open(path, "r", encoding="utf-8") as f:
            return f.read(), True
    page = fetch(url, data, referer)
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    sleep_between(delay, jitter)
    return page, False


def write_jsonl(path, rows):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(temp, path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--list-only", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--delay", type=float, default=6.0)
    parser.add_argument("--jitter", type=float, default=4.0)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    os.makedirs(RAW_DIR, exist_ok=True)
    log("시작 delay={} jitter={} limit={}".format(args.delay, args.jitter, args.limit))

    collected = []
    seen = set()
    for page_no in range(1, 21):
        path = os.path.join(RAW_DIR, "list_p{:03d}.html".format(page_no))
        page, cached = read_or_fetch(
            path, LIST_URL,
            {"paging": page_no, "pagen": 755, "searchcerti": 1, "ipage_size": 100},
            LIST_URL, args.delay, args.jitter, args.force)
        rows = parse_list(page)
        fresh = [row for row in rows if row["seqno"] not in seen]
        log("목록 {}: {}건, 새 {}건 ({})".format(
            page_no, len(rows), len(fresh), "캐시" if cached else "수집"))
        collected.extend(fresh)
        for row in fresh:
            seen.add(row["seqno"])
        if not fresh:
            break

    by_seqno = {item["seqno"]: item for item in collected}
    items = list(by_seqno.values())
    log("목록 합계: {}건".format(len(items)))
    if not items:
        raise SystemExit("목록이 0건입니다. 기존 파일을 유지합니다.")
    previous = 0
    if os.path.isfile(ITEMS_JSONL):
        with open(ITEMS_JSONL, "r", encoding="utf-8") as f:
            previous = sum(1 for line in f if line.strip())
    if previous and len(items) < previous * 0.8:
        raise SystemExit(
            "목록 급감: 이전 {} → 현재 {}. 기존 파일을 유지합니다.".format(
                previous, len(items)))
    write_jsonl(LIST_JSONL, items)

    if args.list_only:
        return

    targets = items[:args.limit] if args.limit else items
    results = []
    failures = 0
    failed_total = 0
    started = time.time()
    for index, item in enumerate(targets, start=1):
        path = os.path.join(RAW_DIR, "view_{:06d}.html".format(int(item["seqno"])))
        try:
            page, cached = read_or_fetch(
                path, VIEW_URL,
                {"seqno": item["seqno"], "returnpagen": 755, "pagen": 755, "searchcerti": 1},
                LIST_URL, args.delay, args.jitter, args.force)
            detail = parse_detail(page)
        except SystemExit:
            raise
        except Exception as error:
            failures += 1
            failed_total += 1
            log("상세 실패 {}: {}".format(item["seqno"], error))
            if failures >= 3:
                raise SystemExit("연속 3회 실패로 중단")
            continue
        record = dict(item, **detail)
        if not record.get("cert_no") or not record.get("product"):
            failures += 1
            failed_total += 1
            log("상세 내용 없음 {}".format(item["seqno"]))
            if failures >= 3:
                raise SystemExit("연속 3회 실패로 중단")
            continue
        failures = 0
        results.append(record)
        if index % 10 == 0 or index == len(targets):
            elapsed = time.time() - started
            eta = elapsed / index * (len(targets) - index)
            log("상세 {}/{} ({}%) ETA {}분".format(
                index, len(targets), round(index * 100.0 / len(targets)), round(eta / 60.0)))

    if failed_total or len(results) != len(targets):
        log("중단: 성공 {} / 대상 {} / 실패 {}. 기존 파일을 유지합니다.".format(
            len(results), len(targets), failed_total))
        raise SystemExit(2)

    write_jsonl(ITEMS_JSONL, results)
    log("완료: {}건 저장".format(len(results)))
    if results:
        log("샘플: {}".format(json.dumps(results[0], ensure_ascii=False)[:400]))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
