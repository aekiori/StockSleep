# StockSleep PC 서버

[Android 앱](../android/app/src/main/java/com/stocksleep/app) 한 대의 설정을 받아 미국 주식 체결을 감시하는 FastAPI 서버다. SQLite에 규칙과 감지 결과를 저장하고 발송이 필요한 이벤트만 Firebase Cloud Messaging으로 보낸다. [조건 판정과 전송 과정](../docs/architecture.md)에서 전체 흐름을 볼 수 있다.

## 외부 계정 없이 검사하기

Python 3.12와 PowerShell을 사용한 예시다. `server` 폴더에서 실행한다. 시세 키, Firebase 계정, 기기 연결이 필요 없다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q tests
```

[조건 묶음 테스트](tests/test_grouped_rules.py)는 동시 체결, 같은 체결에서 여러 조건이 맞는 경우, 수정 실패 시 복구, 재시도와 재시작 후 중복 발동을 검사한다. [전송 통합 테스트](tests/test_market_delivery.py)는 외부 시세와 발송을 테스트 대역으로 교체해 실제 저장 경로와 연결한다.

## 로컬에서 API 열기

새 작업 폴더에서 한 번만 [env.example](env.example)을 `.env`로 복사한다. 기존 설정 파일은 유지한다.

```powershell
if (!(Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath env.example -Destination .env }
```

`.env`에서 `STOCKSLEEP_DEVICE_ID`를 테스트용 식별자로, `STOCKSLEEP_DEVICE_TOKEN`을 32자 이상의 랜덤 토큰으로 바꾼다. `STOCKSLEEP_LIVE_ENABLED`와 `STOCKSLEEP_TEST_MODE`는 모두 `false`로 둔다. 다음 명령은 로컬 PC에서만 접근 가능한 저장 전용 서버를 실행한다.

```powershell
.\.venv\Scripts\python.exe -m uvicorn stocksleep.app:create_app --factory --env-file .env --host 127.0.0.1 --port 8765 --workers 1
```

같은 PC의 브라우저에서 [상태 확인](http://127.0.0.1:8765/health)과 [API 명세](http://127.0.0.1:8765/docs)를 열 수 있다. `status`가 `available`이어도 실제 시세 감시 여부는 `monitoring`으로 별도 확인한다. 종료는 실행 창에서 Ctrl+C를 누른다.

## 운영 구성

- DB 한 개당 수집 프로세스를 한 개만 실행한다. 백업과 버전 전환 전에는 서버를 종료하고 DB와 관련 파일을 함께 보존한다.
- 폰의 앱과 서버에 같은 기기 ID와 전용 토큰을 설정한다. 외부 연결에는 인증된 HTTPS 주소가 필요하다. 선택형 [중계](../sites/stocksleep-bridge/lib/relay.ts)를 사용하면 폰과 PC가 각자 인증하고 PC가 대기 명령을 가져간다.
- 실제 푸시에는 동일 Firebase 프로젝트의 앱 설정과 서버 서비스 계정이 필요하다. 서비스 계정 파일은 저장소 외부에 두고 `STOCKSLEEP_FIREBASE_SERVICE_ACCOUNT`에 경로만 지정한다. 실제 감시는 시세 제공자 권한과 체결 유효시간 설정도 필요하다. [설정 검사](stocksleep/config.py)에서 필요한 조합을 확인할 수 있다.
- 한국투자증권 실시간 어댑터의 WebSocket은 평문이다. 접속키와 시세가 노출되거나 변조될 수 있어 기본 설정에서 차단한다. 이 구성의 위험을 검토하기 전에는 실제 감시를 켜지 않는다.
- 앱에서 **기상 알람**은 최대 알람 음량으로 반복 재생한다. 개발 중에는 **기록만**으로 시작하면 푸시와 소리 없이 판정 기록을 확인할 수 있다.
