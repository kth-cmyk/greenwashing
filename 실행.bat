@echo off
chcp 65001 > nul
echo ============================================================
echo  그린워싱 검증 시스템 - 원클릭 실행
echo  (Python 검증 엔진 + Java 웹앱)
echo ============================================================
echo.

if not exist "java-web\build\libs\greenwashing-0.0.1-SNAPSHOT.jar" (
    echo [안내] Java 웹앱이 아직 빌드되지 않았습니다.
    echo        먼저 전체빌드.bat 을 실행하세요.
    pause
    exit /b 1
)

echo [1/2] Python 검증 엔진(API 서버)을 시작합니다...
start "Python API 서버" cmd /k python api.py
echo       Python API 준비 대기 중...
timeout /t 4 /nobreak > nul

echo.
echo [2/2] Java 웹앱을 시작합니다...
echo       브라우저에서 http://localhost:8080 접속
cd java-web
java -jar build\libs\greenwashing-0.0.1-SNAPSHOT.jar
