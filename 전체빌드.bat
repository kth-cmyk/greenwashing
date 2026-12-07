@echo off
chcp 65001 > nul
echo ============================================================
echo  그린워싱 검증 시스템 - 전체 빌드 (최초 1회)
echo ============================================================
echo.
echo [1/9] Python 패키지 설치...
pip install -r requirements.txt
echo.
echo [2/9] 데이터 DB 구축 (엑셀/CSV 병합)...
python build_db.py
echo.
echo [3/9] HB마크 데이터 병합...
if exist "data\hb\hb_items.jsonl" (
  python build_hb_db.py
) else (
  echo HB data not found - skip
)
echo.
echo [4/9] PDF 데이터 DB화 (약 10분 소요)...
python build_pdf_db.py
echo.
echo [5/9] 수집 스키마 적용...
python migrate.py
python categorize_products.py --apply
echo.
echo [6/9] 에너지효율 API 수집 (1~2시간)...
python collect.py --source energy --apply
echo.
echo [7/9] 에너지효율 데이터 반영 확인...
python verify_energy.py
echo.
echo [8/9] Java 웹앱 빌드...
cd java-web
gradlew.bat build -x test
cd ..
echo.
echo [9/9] 완료! 이제 '실행.bat' 을 더블클릭하세요.
pause
