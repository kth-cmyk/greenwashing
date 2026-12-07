# -*- coding: utf-8 -*-
"""HWP 5.0 파일에서 content.xml만 검증 없이 추출한다.

pyhwp의 ODT 변환기는 결과를 RelaxNG로 검증하다가, 오래된 HWP가 만든
font-face 속성 때문에 실패하는 경우가 있다. 이 스크립트는 검증을 끄고
표가 들어 있는 content.xml만 만든다.

Python 3.14 + pyhwp 환경에서 실행한다.
  python hwp5_content.py input.hwp output.xml
"""

import sys
from contextlib import closing

from hwp5.hwp5odt import ODTTransform
from hwp5.xmlmodel import Hwp5File


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: hwp5_content.py <input.hwp> <output.xml>")
    hwp_path, xml_path = sys.argv[1], sys.argv[2]
    transform = ODTTransform(relaxng_compile=False).transform_hwp5_to_content
    with closing(Hwp5File(hwp_path)) as hwp5file:
        with open(xml_path, "wb") as f:
            transform(hwp5file, f)


if __name__ == "__main__":
    main()
