# StockSleep | 미국 주식 실시간 급등락 알람 앱

<img align="right" width="136" src="docs/images/stocksleep.png" alt="StockSleep 초승달과 주가 차트 로고">

미국 주식시장은 새벽에도 한창이고, 나는 잠을 자야 한다.

그렇다고 자는 사이에 악재가 터질까 봐 매일 밤을 새워 가며 차트만 들여다보고 있을 수가... 있긴 한데, 이거 굉장히 피곤하다.<br>
할 짓이 못 된다.

흔히들 속된 말로 ‘개잡주’라고 부르는 미국 중소형주 중에는 악재가 터지면 몇 분 만에 수십 퍼센트씩 빠지는 종목도 있다. 자고 일어나서야 급락한 걸 알게 되면 이미 늦었다. 일단 몇 퍼센트라도 빠졌을 때 깨서 무슨 일이 터졌는지 직접 확인하고 빠르게 대응하고 싶었다.

그런데 자고 있는 사람한테 주가가 떨어졌다고 푸시 알림 하나 보내 봐야 못 깬다. 아침에 일어나서 확인하는 건 매한가지.

> **“최근 5분 동안의 최고가에서 3% 이상 떨어지면 깨워 줘.”**

그래서 **StockSleep**을 만들었다. 개인 PC에서 실행하는 서버가 실시간으로 시세를 확인하다가 설정한 조건이 맞으면 Android 앱에서 알람이 울린다. 아침에 일어날 때 쓰는 기상 알람처럼, **내가 일어나서 직접 끌 때까지.**

## 실제로 써 보니

한번은 내가 투자하던 미국 배터리 관련 종목이 장 시작 후 **1분 만에 4%** 빠졌다. 급락 알람을 받고 바로 상황을 확인해 대응했다.

그러고 나서 수십 분 사이에 주가가 **약 9% 더 빠졌다.** 그만큼의 추가 하락을 피하고 저점에서 다시 매수할 수 있었다.

[당시 매매 과정 한눈에 보기](docs/images/case.png)

## 자는 사이에 주가가 어디까지 오를 줄 알고?

10달러까지 떨어지면 깨워 달라고 알람을 걸어 놓고 잤다고 하자. 자는 사이에 12달러까지 올랐다가 5분 만에 11.40달러로 떨어졌다. 고점에서 벌써 5%가 빠졌는데 10달러까지는 아직 한참 남았다.

그래서 주가가 오르면 알람의 기준이 되는 가격도 같이 올라가도록 했다. **최근 5분 최고가 대비 3% 하락**으로 걸어 뒀다면, 최고가가 12달러일 때 11.64달러 이하로 체결되는 순간 감지한다. 1분 만에 3%가 빠졌으면 5분을 다 기다릴 이유도 없다.

반대로 급등은 최근 저점에서 얼마나 올랐는지 본다. 같은 종목에 급등이랑 급락을 따로 등록하다 보니 종목도 두 번 입력하고 알람도 두 번 켜야 했다. 그래서 조건만 한 줄씩 더 넣을 수 있게 했다.

- 최근 1분 최고가에서 3% 이상 하락
- 최근 10분 최고가에서 5% 이상 하락
- 10달러 이하 도달

이렇게 묶어 두면 **알람을 한 번 켤 때마다 가장 먼저 맞은 조건 하나만 발동한다.** 한 체결에서 여러 조건이 동시에 맞으면 위에 있는 조건이 우선이다. 한 알람에 조건을 최대 8개까지 넣을 수 있다.

## 정작 깨어 있는 나한테도 안 들렸다

처음 휴대폰으로 알람을 보내 봤을 때 화면에는 분명히 알람이 울리고 있었다. 재생 기록도 남아 있었다. 그런데 소리가 안 들렸다. 확인해 보니 휴대폰 알람 음량이 15단계 중 1이었다.

그래서 **기상 알람**을 선택하면 원래 음량을 저장해 두고, 알람 음량을 최대로 올려 소리와 진동을 반복한다. 직접 끄면 기존 음량으로 돌려놓는다. 자다가 깨서 확인할 정도까지는 아니면 **일반 알림**을 받거나 PC에 **기록만** 남길 수도 있다.

## 아침까지 한 번도 안 울렸다면

주가가 그만큼 안 빠진 건지, 자는 사이에 시세가 끊긴 건지 궁금했다.

자기 전에는 **취침 점검**에서 종목별 마지막 체결 시각과 PC 연결 상태, 휴대폰 알람 권한을 확인한다. 일어나면 **아침 리포트**에서 밤사이 관측한 고가와 저가, 먼저 맞은 조건, 알람 전달 내역을 본다. 시세가 끊긴 동안에는 조건을 충족했는지 알 수 없어서 그 구간도 따로 표시한다.

PC가 꺼져도 깨워 줬으면 하는 날에는 취침 기록을 시작한 뒤 [**감시 확인이 끊기면 깨우기**](docs/night-contract.md#감시-확인이-끊기면-깨우기)를 켠다. 미국 정규장에 기상 알람의 정상 신호가 5분, 10분, 15분 또는 30분 동안 오지 않으면 휴대폰이 직접 알람을 울린다. 폰의 통신이 끊기거나 절전 때문에 신호가 늦어져도 깰 수 있다. 매번 직접 켠 날에만 동작한다.

아래는 **TAOP에 일반 알림 하나를 설정한 예시**다. 최근 1분 저점에서 1% 이상 오르거나, 최근 1분 고점에서 1% 이상 떨어지거나, 0.35달러 이상이 되면 알려 달라고 했다.

<p align="center">
  <a href="docs/images/grouped-alarms.png"><img width="46%" src="docs/images/grouped-alarms.png" alt="TAOP의 1분 급등과 급락, 목표가 도달을 한 알람에 묶고 일반 알림을 선택한 화면"></a>
  <a href="docs/images/night-report.png"><img width="46%" src="docs/images/night-report.png" alt="취침 전 연결 상태와 아침 리포트의 시세 수신 공백을 확인하는 화면"></a>
</p>

<p align="center">가상 체결로 구성한 앱 화면 · 한국 시간 기준</p>

새벽 1시 58분에 시세 수신 공백이 11초 있었다. 이후 2시 14분 15초에 0.3000달러였던 주가가 30초 뒤 0.2967달러로 1.1% 떨어져 **두 번째 조건인 급락**이 먼저 발동했다. [아침 리포트에 쓰인 체결 7건과 계산 과정](docs/night-contract.md#화면에-쓰인-하룻밤)을 함께 볼 수 있다.

[내 알람](docs/images/home.png) · [전체 편집 화면](docs/images/editor.png) · [큰 글씨와 다크 모드](docs/images/narroweditor.png) · [아침 리포트](docs/images/morning.png)

## 개발 과정

AI를 활용해 개발했다.

| 시기 | 만들면서 해결한 문제 | 관련 코드 |
| --- | --- | --- |
| 2026.10 | 휴대폰이 잠겨 있어도 알람을 울리고, 직접 끄면 이전 음량으로 복구 | [Kotlin 알람 서비스](android/app/src/main/java/com/stocksleep/app/alarm/AlarmService.kt) · [음량 제어](android/app/src/main/java/com/stocksleep/app/alarm/MaximumAlarmVolume.kt) |
| 2026.12 | 한국투자증권 Open API의 WebSocket으로 미국 정규장 체결가를 받아 최근 고점과 저점 대비 등락률 계산 | [시세 수집](server/stocksleep/kis.py) · [변동률 계산](server/stocksleep/movement.py) |
| 2026.12 | 여러 조건을 한 알람으로 묶고, 밤사이의 변동과 시세가 끊긴 구간을 기록 | [Compose 편집 화면](android/app/src/main/java/com/stocksleep/app/ui/EditorScreen.kt) · [조건 판정](server/stocksleep/conditions.py) · [아침 리포트](server/stocksleep/night_report.py) |

### 이미 확인한 급락에 또 깨지 않도록

알람을 받고 일어나 상황을 확인한 뒤, 같은 조건으로 알람을 다시 켜고 잤다고 하자. 아까 보낸 신호가 뒤늦게 도착해 또 깨우면 곤란하다.

그래서 같은 종목에 똑같은 조건을 걸어도 **알람을 켤 때마다 새 식별자**를 부여한다. [PC 서버](server/stocksleep/store.py)는 먼저 맞은 조건과 발동 처리, 발송 대기 항목을 SQLite 트랜잭션 하나에 저장한다. [Android 앱](android/app/src/main/java/com/stocksleep/app/core/Models.kt)은 Firebase Cloud Messaging으로 받은 신호가 지금 켜 둔 알람에 해당하는지, 이미 처리한 신호인지 확인한다.

[전체 구성도와 처리 과정](docs/architecture.md) · [여러 조건을 한 번에 등록하는 API](docs/grouped-alarms.md) · [취침 기록과 최근 20거래일 미리 보기](docs/night-contract.md) · [선택형 HTTPS 중계](sites/stocksleep-bridge/lib/relay.ts)

## 직접 실행해 보기

현재 버전은 **0.7.0**이다. 개인 PC 한 대와 Android 9 이상 휴대폰 한 대를 연결해 사용한다. 미국 정규장을 감시하는 동안에는 PC 서버를 켜 둬야 한다. StockSleep은 조건이 맞으면 알려 주는 데까지 맡고, 매매는 직접 한다.

시세 키와 Firebase 설정 없이도 앱을 빌드하고 서버의 조건 판정과 중계 동작을 확인할 수 있다. 아래 명령은 각각 저장소 루트에서 시작한다.

<details>
<summary><strong>Android 앱 빌드</strong> · JDK 17 / Android SDK 36 / Build Tools 36.0.0 / Gradle 8.13</summary>

```powershell
cd android
.\gradlew.bat :app:assembleDebug :app:testDebugUnitTest :app:lintDebug
```

`android/app/google-services.json`이 없으면 푸시 수신이 설정되지 않은 상태로 빌드된다.

</details>

<details>
<summary><strong>PC 서버</strong> · Python 3.12 / FastAPI / SQLite</summary>

```powershell
cd server
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q tests
```

[서버 실행 방법과 설정](server/README.md)에서 로컬 API를 여는 방법을 확인할 수 있다.

</details>

<details>
<summary><strong>선택형 중계</strong> · TypeScript / Node.js 24</summary>

```sh
node --experimental-strip-types --test --test-isolation=none sites/stocksleep-bridge/tests/relay.test.mjs
```

</details>

실시간 감시와 푸시를 사용하려면 시세 접근 권한과 본인의 Firebase 프로젝트가 필요하다. 한국투자증권 실시간 어댑터는 평문 WebSocket을 사용해 기본 설정에서 차단된다. 연결 전 [서버 설정과 제약](server/README.md#운영-구성)을 확인해야 한다.
