# StockSleep 0.5.0 개발 규격

개인용 미국 정규장 한 대를 대상으로 한다. 기본 화면은 내 알람이다. 아래 응답 예시는 형식 설명용 합성값이다. 실제 검증은 별도 결과 기록을 따른다.

## 0.5.0 판정과 보존

- 푸시 불가 시 현재 유효한 기상·일반 알림이 있으면 기록 전용으로 우회하지 않는다. 늦은 체결의 경우 체결 당시 이미 등록됐고 해당 시간대에 유효했던 규칙도 보호한다. 시간대는 시작 포함, 종료 제외다. 새 취침 기록에는 이미 만료된 규칙을 추가하지 않는다. 앞으로 시작하는 규칙은 미리 구독할 수 있다. 취침 중 발동한 종목은 기존처럼 명시적으로 끄거나 삭제하지 않은 한 기록을 이어 간다.
- 폰에서는 수신·해제 ACK를 규칙 전송보다 먼저 처리한다. 시작·재시도·주기적 대조·수동 새로고침 시 기존 전체 목록을 확인한다. 같은 연결과 같은 활성화의 응답만 반영한다. 서버에서 사라진 활성 규칙은 사용자의 재확인 없이 다시 켜지 않는다.
- 시간대를 지정한 미리 보기는 그 구간의 체결만 판정 엔진에 전달한다. 개장 조건은 실제 개장 시각과 시가 근거를 먼저 확인한다. 비교 종목의 첫 체결 전에 발생한 공백도 주종목 기준을 초기화한다. 완전 관측일에만 규칙과 구간, 관측 건수와 마지막 ID, 연속성 근거를 다시 확인해 이전 계산을 쓴다. 부분·누락 일자는 다시 계산한다.
- PC는 최근 종료 정규장 25일보다 오래된 원본 체결을 장외에 같은 DB 안에서 압축한다. 규칙·공백·이벤트·발송·ACK와 종료 세션의 요약을 남긴다. 보고서는 늦게 온 ACK도 반영한다. 상태 응답의 `archive_error`는 보관 작업 실패를 나타낸다. 압축 원본을 검증할 수 없을 때 그 자료를 요구하는 조회는 503으로 실패한다.

## 기기 요청

기존 HTTPS 중계의 인증된 `PUT /v1/devices/{device_id}`에서 기존 토큰 등록 형식과 **배타적**으로 아래 JSON을 보낸다. 등록 토큰은 변경하지 않는다. 응답은 포장 없이 예시 형태다. 모든 시각은 UTC epoch ms 정수, 기간은 필드명 단위, 금액·비율은 십진 문자열이다. 알 수 없는 값은 null이다. 새 서버에서만 지원한다.

- `{"night":{"op":"rule_batch","rule_ids":["rule-1","rule-2"]}}`는 [규칙 대조용 읽기 요청](architecture.md#폰-api)이다. 중복 없는 ID 1~32개를 받는다. PC는 등록 토큰·활성화·취침 기록을 변경하지 않는다. 폰은 요청한 ID가 각각 규칙이나 누락 목록 중 한 곳에 한 번씩 포함됐는지 검사한다. 일부 응답이 빠지면 전체 대조가 실패한다.
- `{"night":{"op":"status"}}`와 `{"night":{"op":"start","session_id":"<UUID>"}}`, `{"night":{"op":"stop","session_id":"<같은 UUID>"}}`는 아래 상태를 돌려준다. 신규 시작마다 새 UUID를 만들고 응답 유실 시 동일 ID로 재시도한다. 이미 끝난 동일 ID는 다시 시작하지 않는다. 다른 활성 ID가 있을 때 시작·종료 충돌은 409다. 시작은 감시 규칙을 변경하지 않는다. 폰에서 일반 동기화를 끝내고 활성 규칙이 있을 때 요청한다. PC 관측 세션은 최대 12시간이며 정규장 종료 후 자동 종료를 우선한다. 끝나도 기존 알람은 그대로다.

```json
{"active":true,"session_id":"…","started_at":1,"ends_at":2,"ended_at":null,"sleep_prevented":true,"sleep_status":"active","checked_at":1,"is_test":false}
```

- `sleep_status` 값은 active, inactive, unsupported, failed, test 중 하나다. 세션이 아직 없으면 active=false, session_id와 관련 시각은 null이다. 실제 감시 판정은 별도로 `GET /health`의 provider.symbols, delivery, relay와 각 규칙 응답을 사용한다. 폰의 장기 장애 알림은 이 경로를 이용한다.
- `{"night":{"op":"report"}}`는 최근 세션을 보여준다. 같은 요청에 session_id를 지정할 수 있다. 세션이 없으면 session_id=null, 목록은 비어 있다. elapsed_ms는 세션 경과 시간, gap_ms는 확인된 공백 구간의 합집합이다. 마지막 체결에서 재수신까지는 누락 가능 구간이다. 미확인과 0을 구분한다. active, started_at, ended_at, ends_at, session_id, is_test도 위와 같다.

```json
{"active":false,"session_id":"…","started_at":1,"ends_at":2,"ended_at":2,"is_test":false,"elapsed_ms":1,"gap_ms":0,"gap_count":0,"truncated":false,
"rules":[{"rule_id":"x","symbol":"TSLA","direction":"fall","window_minutes":5,"change_percent":"3","action":"ring","low":"100","high":"110","max_move_percent":"2.87","samples":381,"partial":true,"triggered":false}],
"gaps":[{"symbol":"TSLA","started_at":1,"ended_at":2,"reason":"stream_disconnected"}],
"events":[{"event_id":"id","rule_id":"x","symbol":"TSLA","action":"ring","trigger_price":"101","market_event_time":1,"detected_at":2,"fcm_accepted_at":3,"received_at":4,"playback_requested_at":5,"playback_failed_at":null,"dismissed_at":6,"delivery_status":"accepted"}]}
```

보고서 규칙에는 원본 target_price, window_minutes, change_percent, options를 해당할 때만 포함한다. ACK 시각은 PC가 확인한 시각으로 네트워크 지연이 포함된다. 일반 알림과 기록에는 재생이 없다. 부분 집계나 공백 중에는 도달하지 않았다고 확정할 수 없다.

- `{"night":{"op":"context","event_id":"<실제 이벤트 ID>"}}`는 해당 이벤트 체결 시점까지의 관측치를 사용한다. 오디오 시작과 동기화하지 않는다. points는 오래된 순의 [epoch_ms,가격문자열] 쌍이다. 비교는 5분 전 기준이며 유효 표본이 없거나 공백이 있으면 null이다. volume_multiple은 최근 5분 거래량을 직전 5분과 비교한 값이다.

```json
{"event_id":"id","symbol":"TSLA","as_of":2,"points":[[1,"100"],[2,"101"]],"change_percent":"1","volume_multiple":"2.15","partial":false,"peers":[{"symbol":"QQQ","change_percent":"-0.48","as_of":2}]}
```

- `{"night":{"op":"simulate","rule":{...},"days":20}}`의 rule은 저장 전 RuleWrite의 symbol, direction, 해당 조건 필드 및 options만 있으면 된다. currency, version, activation_id, enabled, deleted도 허용하되 실제 등록이나 발송은 절대 하지 않는다. 최근 종료된 정규장 최대 20일 전체를 반환한다. 미국 동부 날짜로 하루마다 한 번 활성화하고, 시간 제한은 거래일에 맞춰 같은 현지 시각으로 옮긴다. 행마다 첫 감지로 계산한다. 데이터 없는 날을 미발동 일수로 합치지 않는다. 계산이 길면 `{"pending":true,"job_id":"..."}`를 반환하며 같은 기기에서 `{"night":{"op":"result","job_id":"..."}}`로 2초 이상 간격을 두고 확인한다. 작업 만료 시 404다.

```json
{"pending":false,"symbol":"TSLA","requested_days":20,"observed_days":2,"complete_days":0,"triggered_days":1,"partial_days":2,"missing_days":18,"peak_hour_et":10,"days":[{"date":"2026-12-22","samples":2,"partial":true,"triggered":true,"first_at":1}],"alternatives":[{"change_percent":"3","triggered_days":1},{"change_percent":"4","triggered_days":0}]}
```

## 알람 규격

기존 형식에 해당 필드가 있을 때만 options 객체를 덧붙인다. FCM에서는 options와 evidence가 각각 JSON 문자열이다. 기존 형식의 조건과 무관한 필드는 생략한다.

- options.anchor가 activation 또는 open_gap이면 rise/fall + change_percent를 쓰고 window_minutes를 생략한다. 첫 번째는 활성화 후 고점·저점 기준, 두 번째는 개장가와 전일 종가 기준이다. 실제 단절을 건너뛰지 않는다.
- 목표가 유지 hold_seconds는 1~3600 정수다. volume_multiple은 양수 십진 문자열, peer_symbol과 peer_direction 및 peer_percent는 함께 쓰며 비교 종목의 5분 급등락 조건이다. start_at과 end_at은 함께 쓰는 일회성 반열린 구간이다.
- action 생략은 기상 알람, notify는 일반 알림, record는 무발송 기록이다. 두 단계는 독립 규칙 2개로 명시해 각 1회 발동한다.
- evidence에는 필요한 항목만 둔다. hold_started_at, volume_now, volume_before, peer_price, peer_reference_price, peer_at, peer_reference_at, open_price, open_at을 사용한다. 변동률에는 기존 reference_price와 reference_market_event_time이 있다.

## 실제 판정과 관측 한계

- 고점 추적은 활성화한 뒤 먼저 관측한 고점에 대한 하락률, 저점 반등은 먼저 관측한 저점에 대한 상승률을 쓴다. 시장일이 바뀌거나 시세가 실제로 끊기면 다시 시작한다. 정상 연결에서 거래만 뜸하면 이전 체결을 버리지 않는다. 비교 종목을 붙였을 때는 어느 쪽의 연속성도 잃으면 안 된다.
- 비교 종목은 주종목 체결 시각보다 늦지 않은 최근 5초 이내의 유효 체결과 그 체결 전 5분간의 극값으로 판단한다. 비교 종목의 새 체결만으로 울리지 않는다. 목표가 유지는 조건을 만족한 첫 체결 이후 반대 체결이 없고 지정 시간이 지난 뒤 실제로 들어온 유효 체결에서 확인한다.
- 거래량은 최근 5분과 그 직전 5분의 실제 수량을 비교한다. 온전한 10분 관측이 없거나 직전 수량이 0이면 배수를 확정하지 않는다. 장기 평균 거래량과는 기준이 다르다. 개장 갭과 함께 사용할 수 없다.
- 개장 갭은 미 동부 시간 기준 개장 전에 규칙을 켜 둬야 한다. 한투 일별 시세의 직전 거래일·거래소·종목과 수정 전 종가를 확인하고, 그날 첫 승인 체결에 들어온 시가를 비교한다. 당일 시가는 이후 정정될 수 있다. 급격한 기업행동으로 전일 대비 기준과 실제 전일 종가가 달라질 수 있으므로 확인된 모순이나 자료 누락 시 그날의 갭 판정은 보류한다. 기준 시각은 장 경계다. 첫 체결이 예정 개장보다 5초 넘게 늦으면 개장 직후의 움직임인지 보장하기 어려워 제외한다. 이 기준 때문에 거래가 드문 종목은 놓칠 수 있다. 일반 체결 신선도와 구분한다.
- 취침 중에는 비교 지표로 QQQ도 구독한다. 분석 차트는 발동 시점까지 해당 종목에서 관측한 최대 10분을 5초 구간으로 표시하며, 각 구간의 마지막 관측값을 사용한다. 가격 변동률은 5분 전을 기준으로 한다. 공백을 건너뛰거나 뒤늦은 체결을 과거 그래프에 소급하지 않는다.
- 기록 중 PC 프로세스가 종료되면 재시작 때 마지막 관측 상태를 기준으로 누락 가능 구간을 연다. 구독 응답만으로 이 구간을 닫지 않는다. 시세가 복구되면 첫 유효 체결로 닫는다. 공백 시간은 정규장 안에서 중복 구간을 합친 값이다. 관찰한 시간만으로 미국 전체 시장의 체결이 빠짐없이 전달됐다고 단정할 수 없다.
- 알람이 울리면 앱이 로컬 수신·재생 요청·재생 시작·사용자 해제 시각을 보존한다. 아침 리포트에서 해당 이벤트를 찾으면 폰 기록을 함께 표시한다. PC의 ACK 시각은 통신 지연의 영향을 받는다. 실제 청취는 사용자만 확인할 수 있다.
- 시뮬레이션은 저장한 유효 체결을 같은 판정 엔진의 독립 메모리 DB에서 순서대로 재생한다. 실제 발송과 운영 DB 변경은 없다. 거래일별 첫 발동을 세고 변동률 조건에는 1, 2%포인트 높은 비교값도 계산한다. 직전 종가를 확보하지 못한 날의 개장 갭 결과는 부분 관측이다. 20거래일 이전부터 모든 종목의 시세가 자동으로 제공되는 것은 아니다.

## 선택형 공시 조회

실제 기상 알람이 재생된 뒤 사용자가 최근 공시를 누르면 `{"night":{"op":"filings","event_id":"..."}}`를 보낸다. PC에서 직접 설정한 `STOCKSLEEP_SEC_CONTACT`가 있을 때만 [SEC 기업 식별 자료](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)와 [EDGAR 제출 목록](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)을 조회한다. 연락처는 식별용 User-Agent로 SEC에 전달된다. 기기 ID, 감시 조건, 한투 키는 전송하지 않는다. 조회 실패와 검색 결과 없음을 구분한다.

응답에는 event_id, symbol, status 및 items가 있다. status 값은 ok, not_configured, no_match, unavailable 중 하나다. 최근 30일 중 지원하는 공시를 최대 3건 표시하고, 각 항목에 date, form, summary, url을 담는다. 요약은 제출 양식과 [8-K 항목](https://www.sec.gov/files/form8-k.pdf)의 한국어 분류다. 원문 전체 분석이나 주가 움직임의 원인 판정은 포함하지 않는다.
