# -*- coding: utf-8 -*-
"""제품 분류 정규화.

원본 products.category는 출처마다 표기가 다르다.
- 환경표지: EL241.페인트
- HB: 페인트 > 아크릴수지
- GR: 01.공통자재, 03.건축공사
- 환경성적표지: 생산재, 비내구재
- 에너지: 창세트, 변압기

검색 필터에는 이 원본을 그대로 쓰지 않고, 분류명과 제품명만 보고
안정적인 category_group으로 묶는다. 업체명은 절대 분류 근거로 쓰지 않는다.
"""

GROUPS = [
    ("paint", "도료·페인트"),
    ("insulation", "단열재"),
    ("waterproof", "방수재"),
    ("adhesive", "접착제·실란트"),
    ("flooring", "바닥재"),
    ("wall", "벽지·벽·천장 마감재"),
    ("block_tile", "블록·타일·판재"),
    ("wood", "목재·합판·방부목"),
    ("steel", "철강·철근·금속"),
    ("furniture", "가구"),
    ("window", "창호·창세트·문"),
    ("energy", "에너지 설비"),
    ("lighting_electric", "전기·조명"),
    ("sanitary", "위생도기·수도"),
    ("office_appliance", "사무·컴퓨터·가전"),
    ("paper", "종이·문구·포장"),
    ("living", "생활·소모품"),
    ("construction_other", "건설자재 기타"),
    ("other", "기타/미분류"),
]
LABELS = dict(GROUPS)
ORDER = {key: index for index, (key, _) in enumerate(GROUPS)}

CODE_MAP = {
    "EL241": "paint",
    "EL243": "insulation",
    "EL244": "waterproof",
    "EL251": "adhesive",
    "EL246": "flooring",
    "EL253": "flooring",
    "EL248": "wall",
    "EL745": "block_tile",
    "EL743": "construction_other",
    "EL744": "construction_other",
    "EL746": "construction_other",
    "EL245": "construction_other",
    "EL723": "wood",
    "EL726": "wood",
    "EL172": "furniture",
    "EL174": "furniture",
    "EL175": "furniture",
    "EL177": "furniture",
    "EL483": "furniture",
    "EL250": "window",
    "EL210": "lighting_electric",
    "EL209": "lighting_electric",
    "EL265": "lighting_electric",
    "EL221": "sanitary",
    "EL223": "sanitary",
    "EL225": "sanitary",
    "EL228": "sanitary",
    "EL141": "office_appliance",
    "EL142": "office_appliance",
    "EL144": "office_appliance",
    "EL145": "office_appliance",
    "EL147": "office_appliance",
    "EL150": "office_appliance",
    "EL104": "office_appliance",
    "EL101": "paper",
    "EL103": "paper",
    "EL321": "living",
    "EL303": "living",
    "EL305": "living",
    "EL608": "living",
    "EL610": "living",
    "EL766": "living",
    "EL311": "living",
}

EXACT_MAP = {
    "창세트": "window",
    "변압기": "energy",
    "삼상유도전동기": "energy",
    "멀티전기히트펌프시스템": "energy",
}

KEYWORDS = [
    ("paint", ("페인트", "도료", "코팅", "paint", "coating")),
    ("insulation", ("단열", "보온", "그라스울", "글라스울", "미네랄울",
                    "insulation", "glass wool", "mineral wool")),
    ("waterproof", ("방수", "waterproof", "water-proof")),
    ("adhesive", ("접착", "실란트", "본드", "sealant", "adhesive", "caulk")),
    ("flooring", ("바닥", "장판", "마루", "데코타일", "flooring", "floor")),
    ("wall", ("벽지", "벽 및 천장", "벽·천장", "마감재", "월페이퍼",
              "wallpaper", "wall panel")),
    ("block_tile", ("블록", "타일", "판재", "보드", "패널", "brick", "tile", "panel")),
    ("wood", ("목재", "합판", "방부목", "집성", "mdf", "wood", "plywood", "lumber")),
    ("steel", ("철근", "철강", "형강", "강관", "봉강", "금속", "스크랩",
               "steel", "metal", "rebar")),
    ("furniture", ("가구", "책상", "의자", "침대", "매트리스", "수납", "소파",
                   "furniture", "desk", "chair", "bed", "mattress")),
    ("window", ("창호", "창세트", "창문", "도어", "window", "door")),
    ("energy", ("변압기", "삼상유도전동기", "멀티전기히트펌프", "에너지",
                "transformer", "motor", "heat pump", "energy")),
    ("lighting_electric", ("조명", "led", "램프", "등기구", "전기", "배선",
                           "lighting", "electric", "lamp")),
    ("sanitary", ("수도", "변기", "소변기", "세면", "샤워", "위생", "수전",
                  "faucet", "toilet", "sink")),
    ("office_appliance", ("컴퓨터", "프린터", "복사기", "모니터", "노트북",
                          "사무", "가전", "computer", "printer", "monitor", "laptop")),
    ("paper", ("인쇄용지", "점착테이프", "종이", "paper", "tape")),
    ("living", ("세제", "화장지", "봉투", "의류", "탈취", "제설", "생활",
                "detergent", "tissue", "clothing", "cleaner")),
    ("construction_other", ("건축공사", "토목공사", "공통자재", "건설자재",
                            "construction", "civil")),
]


def classify(category, name=""):
    """(category_group key)를 돌려준다. 업체명은 사용하지 않는다."""
    category = (category or "").strip()
    name = (name or "").strip()
    upper = category.upper()
    for code, group in CODE_MAP.items():
        if upper == code or upper.startswith(code + ".") or upper.startswith(code + " "):
            return group

    exact = EXACT_MAP.get(category)
    if exact:
        return exact

    broad = category.startswith(("01.", "02.", "03.", "04.", "05.")) or category in (
        "생산재", "비내구재")
    text = "{} {}".format("" if broad else category, name).lower()
    for group, words in KEYWORDS:
        if any(word.lower() in text for word in words):
            return group

    if category.startswith(("01.", "02.", "03.", "04.", "05.")):
        return "construction_other"
    return "other"


def label(key):
    return LABELS.get(key or "", LABELS["other"])
