# StockSleep

**미국 주식이 지정한 가격에 닿거나 급등·급락하면 잠든 사용자를 깨우는 Android 앱입니다.** 밤새 PC가 체결을 관측하고, 아침에는 어떤 조건이 먼저 맞았고 알림이 어디까지 전달됐는지 보여 줍니다.

**0.6.0** · Kotlin · Jetpack Compose · Python · FastAPI · SQLite · Firebase Cloud Messaging · TypeScript

<p align="center">
  <a href="docs/images/home.png"><img src="docs/images/home.png" height="500" alt="내 알람에서 감시 상태와 조건 묶음 확인"></a>
  <a href="docs/images/narroweditor.png"><img src="docs/images/narroweditor.png" height="500" alt="다크 모드에서 1분 급등과 급락을 한 알람에 등록"></a>
  <a href="docs/images/morning.png"><img src="docs/images/morning.png" height="500" alt="아침 리포트에서 감지한 조건과 알림 전달 내역 확인"></a>
</p>

<p align="center">내 알람 · 조건 편집 · 아침 리포트<br>앱의 Compose 화면에 가상 데이터를 넣어 렌더링한 예시입니다.</p>

## 양방향 변동을 알람 하나로

“최근 1분 최저가보다 1% 오르거나, 최근 1분 최고가보다 1% 내리면 한 번만 알려 줘.”

종목을 한 번 입력하고 **조건 한 줄 추가**를 누르면 반대 방향 조건이 자동으로 채워집니다. 목표가와 시간 구간을 섞어 최대 8줄까지 등록할 수 있습니다. 가장 먼저 충족한 조건으로 한 번만 발동하고, 같은 체결에서 여러 줄이 맞으면 위쪽 줄을 선택합니다.

| 사용자가 할 수 있는 일 | 구현 방식 |
| --- | --- |
| 중요한 변동에만 잠에서 깨기 | 묶음마다 기상 알람, 일반 알림, PC 기록 전용 중 하나를 선택합니다. 기상 알람은 직접 끌 때까지 최대 알람 음량으로 반복됩니다. |
| 자기 전에 연결 상태 확인하기 | 서버 상태와 개별 규칙의 동기화 시각을 함께 검사합니다. 확인이 오래됐거나 실패한 경우 앱에 구분해 표시합니다. |
| 지난 기록으로 조건 점검하기 | PC에 쌓인 최근 20거래일의 관측 자료를 재생해 날짜별로 먼저 맞는 조건을 확인합니다. 자료가 부족한 구간을 따로 표시합니다. |
| 아침에 전달 과정 확인하기 | 조건별 최대 변동, 감지 번호, 관측 공백과 함께 서버 감지부터 기기 수신 확인까지의 이력을 보여 줍니다. |

[전체 편집 화면](docs/images/editor.png) · [조건 묶음의 사용법과 요청 예시](docs/grouped-alarms.md) · [체결부터 알림까지의 설계](docs/architecture.md)

## 구현에서 중요했던 점

- **한 번 켠 알람이 중복으로 울리지 않도록** PC는 발동한 조건과 활성화 종료, 전송 대기 항목을 같은 SQLite 트랜잭션에 저장합니다. 폰도 규칙 버전과 활성화 ID, 가격 근거, 만료 시각을 확인합니다.
- **끊긴 시세를 이어 붙이지 않도록** 재연결 후 변동률 기준을 새로 잡습니다. 공백 중 발생한 변동은 놓칠 수 있으므로 리포트에 관측 범위를 함께 표시합니다.
- **전송 실패 지점을 찾을 수 있도록** 푸시 서비스 접수, 기기 수신, 재생 시작, 직접 해제를 각각 기록합니다. 기기 수신만으로 실제 재생을 확정하지 않습니다.

| 구성 | 소스에서 살펴볼 부분 |
| --- | --- |
| Android 앱 | [조건 편집](android/app/src/main/java/com/stocksleep/app/ui/EditorScreen.kt) · [기기 동기화](android/app/src/main/java/com/stocksleep/app/network/SyncEngine.kt) · [알람 서비스](android/app/src/main/java/com/stocksleep/app/alarm/AlarmService.kt) |
| PC 서버 | [실시간 체결](server/stocksleep/kis.py) · [변동률 계산](server/stocksleep/movement.py) · [SQLite 저장](server/stocksleep/store.py) · [아침 리포트](server/stocksleep/night_report.py) |
| 선택형 HTTPS 중계 | [TypeScript 요청 처리](sites/stocksleep-bridge/lib/relay.ts) · [D1 스키마](sites/stocksleep-bridge/db/schema.ts) · [전송 대기열 검사](sites/stocksleep-bridge/tests/relay.test.mjs) |

## 검증 범위

공개 소스만 따로 꺼내 시세 키와 Firebase 프로젝트 설정 없이 확인했습니다.

| 대상 | 결과 | 확인한 동작 |
| --- | --- | --- |
| Python 서버 | 706개 통과 | 동시 체결, 저장 실패와 재시도, 관측 공백, 전송과 리포트 |
| Android | JVM 165개 통과 | 조건 편집, 저장, 동기화, 이벤트 검증. 디버그 APK 빌드 성공, Lint 오류 0개·경고 7개 |
| 중계 | 32개 통과 | 실제 SQLite에서 명령 만료, 중복 요청, 동시 등록, 트랜잭션 복구 |

별도의 **Galaxy S24+ 실기 검사**에서는 기존 0.5.1 데이터와 알람 이력을 유지한 채 0.6.0으로 업데이트했습니다. 급등과 급락을 한 카드로 저장하고 PC에 한 묶음으로 반영된 뒤 삭제까지 동기화되는 것을 확인했습니다. 기록 전용 무음 검사였으며, 이 버전의 실시간 야간 수신과 기상 알람 재생은 여기서 검증하지 않았습니다.

## 직접 실행하기

각 명령은 저장소 루트에서 시작합니다. 앱은 Android 9 이상을 지원합니다. 검증에는 JDK 17, Android SDK 36, Build Tools 36.0.0, Gradle 8.13, Python 3.12, Node.js 24를 사용했습니다.

**Android 디버그 빌드와 JVM 테스트** · PowerShell

```powershell
cd android
.\gradlew.bat :app:assembleDebug :app:testDebugUnitTest :app:lintDebug
```

**서버 테스트** · PowerShell

```powershell
cd server
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q tests
```

**중계 테스트** · Node.js 24

```sh
node --experimental-strip-types --test --test-isolation=none sites/stocksleep-bridge/tests/relay.test.mjs
```

## 실제 사용 범위

- 개인용 Android 기기 한 대와 실행 중인 PC 서버 한 대를 전제로 합니다. 실시간 감시 대상은 미국 정규장입니다. 주문 기능은 없습니다.
- 실제 푸시에는 본인의 Firebase 프로젝트와 시세 접근 권한이 필요합니다. `google-services.json`이 없으면 앱은 FCM 미설정 상태로 빌드됩니다. 중계 호스팅 설정과 운영 데이터도 별도로 관리합니다.
- 한국투자증권 실시간 어댑터는 평문 WebSocket을 사용해 기본값에서 차단됩니다. 실제 연결 전 [서버 설정과 제약](server/README.md)을 확인하세요.
- 감시와 전달은 시세 공급, PC 가동 상태, 네트워크와 Android 권한에 영향을 받습니다. [취침 기록과 리포트 규격](docs/night-contract.md)에 누락 구간과 전달 상태의 처리 방법이 정리되어 있습니다.
