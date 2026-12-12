# -*- coding: utf-8 -*-
"""ML 후보 탐지 학습용 합성 문구.

실제 라벨링 문구에서 반복되는 패턴을 바탕으로 만든 템플릿 문구입니다.
- 양성(1): 검증 가능한 주장이 아닌 감성·수사 표현
- 음성(0): 친환경/인증/등급 같은 직접 주장, 시험·스펙·회사 정보 문구

평가(업체 분리)에서는 항상 학습 쪽에만 넣고, 실제 테스트 문구에는 쓰지 않습니다.
"""
import itertools

NATURE = ["자연", "지구", "환경", "생명", "푸른 하늘", "맑은 공기"]
FUTURE = ["미래 세대", "아이들", "후손", "다음 세대"]
CTX = ["공간", "주거", "건축", "기술", "브랜드", "기업", "솔루션", "생활"]
THING = ["디자인", "소재", "공간", "마감재", "인테리어", "건축"]
SPACE = ["공간", "주거공간", "실내공간", "생활공간"]
EMOTION = ["깨끗한", "쾌적한", "건강한", "푸른", "맑은", "순수한"]

PRODUCTS = ["마감재", "보드", "벽지", "타일", "페인트", "블록", "단열재",
            "접착제", "바닥재", "창호", "석고보드", "몰딩"]
CERTS = ["환경표지", "HB마크", "GR", "환경성적표지"]


def _positive_phrases():
    out = []
    templates = [
        lambda n, c: "%s을 지키는 %s" % (n, c),
        lambda n, c: "%s와 함께하는 %s" % (n, c),
        lambda n, c: "%s을 닮은 %s" % (n, c),
        lambda n, c: "%s에 %s의 감성을 담았습니다" % (c, n),
        lambda n, c: "%s을 거스르지 않는 %s" % (n, c),
    ]
    pool = []
    for t in templates:
        for n, c in itertools.product(NATURE, CTX):
            pool.append(t(n, c))
    for f, c in itertools.product(FUTURE, CTX):
        pool.append("%s를 위한 %s" % (f, c))
        pool.append("%s에게 더 좋은 %s을 약속합니다" % (f, c))
    for th in THING:
        pool.append("자연과 어우러지는 %s" % th)
        pool.append("사람과 자연이 만나는 %s" % th)
    for e, s in itertools.product(EMOTION, SPACE):
        pool.append("%s %s을 만듭니다" % (e, s))
    # 결정적 thinning: 템플릿별로 고르게 120개
    step = max(1, len(pool) // 120)
    out = pool[::step][:120]
    return out


def _negative_phrases():
    pool = []
    for p in PRODUCTS:
        pool.append("이 %s은 친환경 제품입니다." % p)
        pool.append("%s은 친환경 소재입니다." % p)
    for p, cert in itertools.product(PRODUCTS, CERTS):
        pool.append("%s은 %s 인증을 받았습니다." % (p, cert))
        pool.append("%s은 %s 인증 제품입니다." % (p, cert))
    for p in PRODUCTS:
        pool.append("%s은 저탄소제품 인증을 획득했습니다." % p)
        pool.append("%s의 방출량은 시험성적서 기준에 적합합니다." % p)
        pool.append("%s 규격 1200x900 세부 치수표를 확인하세요." % p)
        pool.append("%s 중량은 파렛트당 2.4톤입니다." % p)
    companies = ["한빛건재", "대성소재", "미르인테리어", "청운산업", "바른건축자재"]
    for i, comp in enumerate(companies):
        pool.append("%s는 %d년 설립된 건축자재 전문기업입니다." % (comp, 1998 + i * 3))
        pool.append("%s 본사 공장 주소와 연락처 안내입니다." % comp)
    step = max(1, len(pool) // 120)
    return pool[::step][:120]


def generate_synthetic(existing_phrases=()):
    """중복을 제외하고 {phrase,label,vendor} 목록을 돌려준다."""
    existing = {" ".join(str(p).split()).strip() for p in existing_phrases}
    out = []
    used = set()
    for phrase in _positive_phrases():
        if phrase not in existing and phrase not in used:
            used.add(phrase)
            out.append({"phrase": phrase, "label": 1, "vendor": "synthetic"})
    for phrase in _negative_phrases():
        if phrase not in existing and phrase not in used:
            used.add(phrase)
            out.append({"phrase": phrase, "label": 0, "vendor": "synthetic"})
    return out
