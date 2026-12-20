# keypad-pin: 쿠페이 PIN 자동 입력의 안전 구조

PIN(6자리)을 모델 컨텍스트에 싣지 않고 가상 키패드에 넣는 `browser.mjs keypad-pin` 의 선행 구조다. 키패드 DOM 은 2026-12-20 에 일부 실측했다. 키 해시 10개와 주문서·오류·완료 셀렉터가 비어 있어 지금은 실행되지 않고 거부한다.

## 위치

- 명령 구현: `~/.shinji/skills/installed/browser/scripts/keypad-pin.mjs`, 연결부 `browser.mjs`. browser.mjs 는 이 저장소에 없고 스킬 폴더에만 있다. 시험: 같은 스킬의 `tests/keypad-pin-selftest.mjs`
- 이 저장소: `guard/pretool/payment_secret_guard.py`(파일·키체인·환경 우회 차단), `guard/plan_steps.py`(keypad 게이트), `guard/order_match.py`(주문서 대조, PR #584 위에 쌓음)

## 흐름

1. 가드(plan_steps): 승인된 실행 중 단계, `--approved`, 단계의 order 기준에 item·price·address·card 모두 있어야 통과
2. 명령 사전 거부: `--approved` 없음, 이전 실패 기록 있음, `--step` 없음, 셀렉터 미설정, 소유자 파일 검사 실패, 결제 URL 아님
3. DOM 에서 상품·금액·카드·배송지를 읽어 소유자 기대값과 대조. 하나라도 비거나 다르면 클릭 없이 거부
4. 건당·일 한도 확인 후 일 누적에 먼저 반영(되돌리지 않음). 그 뒤에 키 인식
5. 키 인식: 해시 식별만 쓴다(아래 절). 10키가 0-9 에 1:1 로 모두 식별될 때만 진행. 키 앞에서 매번 다시 식별해 배열이 바뀌어도 맞는 키를 누른다
6. 키마다 클릭 뒤 오류 문구(설정 시), 프레임 URL 불변, 진행 문구 N 이 정확히 +1 을 확인. 하나라도 어긋나면 즉시 종료(재시도 코드 없음)
7. 6자리 뒤 키패드가 사라지고 완료 셀렉터·URL 로 바뀐 것을 확인한 뒤 캡처 경로 출력. 업로드는 slack-upload 스킬 경로

출력은 `자리 N/6` 과 성공·실패 코드 문구뿐이다. 실패 사유는 고정 문구 표(FAIL)에서만 나오고 DOM 글이나 예외 메시지는 나가지 않는다. 감사 로그(`$SCA_STATE_DIR/keypad-pin/audit.jsonl`)는 시각·단계 id·4항목 일치 bool·성공 여부만 쓴다.

실패(첫 클릭 뒤)하면 `$SCA_STATE_DIR/keypad-pin/last-failure.json`(시각·단계·코드만)을 쓰고, 그 파일이 있으면 다음 실행을 거부한다. 지우는 것은 소유자만 한다. 클릭 전 거부(대조 불일치 등)는 이 파일을 남기지 않는다.

실행 중에는 `running.lock`(pid)이 있고, 그동안 snapshot·screenshot·pdf·handover 를 거부한다. 잠금 프로세스가 죽은 채 남으면 다음 실행이 실패 기록을 쓰고 멈춘다. snapshot 은 평소에도 단일 숫자 키 이름과 숫자 나열을 가린다.

## 소유자 기대값 파일

- 경로: `~/.config/shinji-owner/payment-delegation.json`(봇 상태 디렉터리 밖). 경로를 바꾸는 환경변수는 두지 않는다(모델이 가리킬 수 있어서)
- 형식: `card`, `address`, `per_payment_limit`, `daily_limit`, `allowed_items[{name, max_amount}]`. 일 누적은 같은 폴더 `payment-daily.json`
- 코드 검사: 일반 파일(심볼릭 링크 거부), 실행 계정 소유, 모드 정확히 0600, 폴더는 소유자 외 쓰기 불가, 봇 상태·브라우저 폴더 안이면 거부
- 홈 경로는 `os.userInfo().homedir` 로 구해 `HOME` 환경변수 조작을 막는다

### 모델이 못 쓰는 근거와 한계

판정: 모델 실행 계정과 소유자 계정은 같은 macOS 사용자(`taelkim`)다. 그래서 OS 권한(0600, 소유자)만으로는 모델이 만든 프로세스의 쓰기를 막지 못한다. 0600 검사는 실수·다른 계정·권한 완화를 잡을 뿐이다. 최종 차단은 `payment_secret_guard` 다.

- 모든 턴(소유자 턴 포함)에서 이 경로로의 Write/Edit, 리다이렉트, tee, cp, mv, sed -i, python 쓰기 등 경로를 이름으로 지목하는 Bash 를 거부한다. git·grep·rg 머리말만 예외다
- keypad-pin 을 환경값(SCA_STATE_DIR, BROWSER_*, HOME, env, export)과 함께 부르는 것, 실패 기록·잠금 파일의 삭제·이동·쓰기를 거부한다
- 가드가 못 보는 것: 문자열을 조립한 경로, 인코딩된 명령, 가드 훅 자체나 browser.mjs·keypad-pin.mjs 를 고치는 일(스킬 폴더는 모델이 쓸 수 있다), 가드 모듈을 쓰는 이 저장소 개발 턴에서 해당 문자열을 이름으로 적는 편집(소유자 터미널에서 해야 한다)
- 더 강한 분리는 소유자 파일을 별도 macOS 계정 소유로 두고 keypad-pin 을 그 계정의 helper 로 실행하는 것이다. 지금 구조에는 없다

## PIN 키체인 항목 격리

- 항목: 서비스 `shinji/coupay-pin`, 계정 `value`. 실제 값은 이 작업에서 저장·조회하지 않았다. 저장은 소유자가 secure-input 으로 한다
- `type --secret-keychain` 은 접두사·대소문자와 무관하게 이 항목을 거부(`readKeychainValue` 가 기본 거부, keypad-pin 만 `allowPin`)
- pretool 가드: 명령에 `coupay-pin` 이 있으면 거부, `security dump-keychain|export` 거부, `-s` 없는 `find-generic-password` 거부, reveal 도구와 pin 이 함께 있는 명령 거부, 스크립트 본문에 이름이 있으면 거부
- 범위 밖(미구현): secret-view 스킬이 항목 이름을 인자로 받는 경로는 그 스킬 쪽 거부를 넣지 않았다. 가드가 명령줄에서 이름을 잡는 것에 의존한다

## 리스크

- 평문 노출: PIN 은 메모리의 문자열로만 있고 클릭 뒤 비운다(JS 에서 완전 소거는 보장 못 함). 자식 프로세스 `security -g` 의 출력은 파이프로만 받는다. 크래시 덤프·디버거는 막지 못한다
- 키패드가 실패 뒤 화면에 남을 수 있다. 이후 screenshot 에는 배열이 찍힐 수 있다. 닫는 동작은 실측으로 정한다
- 매칭 정확도: 템플릿은 정확 해시 일치만 지원한다. 렌더링이 달라지면 식별 실패로 거부한다(안전한 쪽). 흐린 비교는 구현하지 않았다
- 잠금: 쿠페이의 PIN 오입력 허용 횟수를 모른다. 코드는 첫 어긋남에서 멈춘다
- 감사 로그: 금액·상품명은 담지 않는다. 일 누적 파일에는 합계만 있다
- 검사 코드 변조: 같은 계정이라 스킬 파일을 바꾸면 검사를 건너뛸 수 있다. 가드 훅과 소유자 확인이 방어선이다. 스킬 폴더의 무결성 해시 확인은 없다
- 주소 대조는 정규화 후 완전 일치다. 건물명 생략 같은 별칭은 `order_match`(Python 가드) 쪽에서만 처리한다

## 실측 셀렉터 (2026-12-20)

설정 파일: 스킬 `config/keypad-pin-selectors.json`. null 항목은 `_why` 에 이유가 있다.

| 항목 | 값 | 근거 / 상태 |
| --- | --- | --- |
| frame_url_includes | `rocketpay.coupang.com/rocketpay/pay/authentication` | 실측 |
| keypad.key | `a.pad-key` (href="#", 10개) | 실측 |
| keypad.pos | `span[class*='pad-pos-']` (키마다 1개, N 은 읽지 않음) | 실측 |
| keypad.progress_regex | `6자리\s*중\s*(\d)\s*자리\s*입력\s*되었습니다` | 실측한 문구. 0자리일 때도 보이는지는 미확인 |
| find_password | `a.find-pw` | 실측. 누르지 않는 용도로만 기록 |
| close_candidates | `div#rpay-headerCloseIcon`, `a.confirm3__btn--cancel`, `a.finger-v2-ins-notice__closeButton` | 노출·동작 미확인. 후보 목록일 뿐 코드가 누르지 않음 |
| keypad.container, keypad.field | null | 컨테이너 셀렉터 근거 없음. 화면 입력칸 없음(hidden input 만 있고 쓰지 않음) |
| payment_url_includes | null | 주문서 URL 미실측 |
| fields.item, amount, card, address | null | 미실측. coupang 스킬에도 실측 근거가 있는 셀렉터가 없음 |
| error | null | 오류·남은 시도 문구를 아직 못 봄. null 이면 오류 검사는 생략하고 감사에 `error_check: skipped` |
| complete.url_includes, selector | null | 완료 화면 미관측. null 이면 완료 미확인으로 끝남 |

이 화면의 성질: 숫자가 텍스트·aria-label·img alt 에 없다. img·canvas 도 없고 키 그림은 CSS background-image 다. data-key·data-bref 속성은 있으나 값을 읽거나 기록하지 않는다.

## 해시 식별 방식

1. 키마다 `a.pad-key` 와 그 안의 `span` 중 computed `background-image` 가 `none` 이 아닌 쪽 하나를 고른다. 둘 다 있거나 둘 다 없거나 span 이 1개가 아니면 식별 실패
2. 그 url(data: URI 포함)을 페이지 컨텍스트 fetch 로 받아 바이트의 SHA-256 을 낸다
3. `config/keypad-templates.json` 의 sha256→숫자와 정확 일치만 인정. 키 10개, 해시 10개가 서로 다름, 전부 등록됨, 숫자 중복 없음이 모두 맞아야 한다. 스프라이트(동일 해시), 미등록, 중복 매핑, 키 수 불일치는 식별 실패로 거부한다. 흐린 비교와 부분 일치는 없다

식별 실패는 클릭 전이면 실패 기록 없이 거부한다.

## 해시 추출과 등록 (읽기 전용 하위 명령)

- `browser.mjs keypad-pin extract-templates`: 현재 키패드의 고유 해시별 이미지를 `$SCA_STATE_DIR/keypad-pin/templates-pending/<sha>.<ext>`(파일 600, 폴더 700)에 저장하고 해시만 정렬해 출력한다. 화면상 순서·좌표·인덱스는 출력도 저장도 하지 않는다. 클릭·입력 없음. 종료코드 0 정상, 3 거부(10키 식별 불가, 셀렉터 미설정, 타이핑 중)
- `browser.mjs keypad-pin register-template --sha <sha> --digit <0-9>`: 소유자가 저장된 이미지를 보고 숫자를 붙인다. extract 로 저장된 해시만, 이미지 바이트가 해시와 일치할 때만, 해시와 숫자가 1:1 일 때만 `keypad-templates.json` 에 쓴다. 종료코드 0 정상, 3 거부

## 클릭 폴백 규칙

키마다 document capture 리스너로 클릭 이벤트 도착을 본다. locator 실클릭 1회 뒤 이벤트가 1건 이상 도착했으면 끝이고 폴백하지 않는다(한 키에 두 번 입력 방지). 도착 0건이면 같은 키에 `el.click()` 합성 클릭을 1회만 한다. Playwright 실좌표 클릭이 쿠팡 문서에 도착하지 않은 사례가 있어서다. 합성 클릭 횟수는 감사 `fallback_clicks` 에 건수만 남는다.

각 키 뒤 검사: 오류 문구(설정 시), 페이지·프레임 URL 불변, 진행 문구 N 이 정확히 +1. 마지막 키 뒤에 인증 프레임이 닫혀 있으면 제출 전환으로 보고 이 검사를 건너뛴다(감사 `last_key_frame_closed`). 첫 클릭 전에 진행 문구가 읽히고 0 이어야 한다.

## 완료 미확인 처리

종료코드: 0 성공, 3 사전 거부, 5 실패(실패 기록 씀), 6 완료 미확인. 완료 셀렉터·URL 이 null 이면 6자리를 넣은 뒤 키패드가 사라졌는지만 보고 "완료 미확인"으로 끝낸다. 성공으로 쓰지 않으며 감사 `status: unverified` 이다. 최종 화면 캡처는 키패드가 사라진 뒤에만 찍고, 키패드가 보이면 찍지 않는다.

## verify-password 진단

6자리 뒤 `rocketpay/myPage/password/verify-password` 가 HTTP 500 을 낸 것이 관측됐다. `page.on('response')` 수동 리스너로 URL 에 `verify-password` 가 든 응답의 HTTP 상태와 JSON 본문의 화이트리스트 필드(code, errorCode, error_code, resultCode, result_code, message, msg, errorMessage, error_message, reason; 최상위와 error·data·result 한 단계, 각 200자 이내)만 결과·출력·감사 `verify` 에 기록한다. 요청 재전송·재시도, 요청 본문 기록은 없다. 상태가 400 이상이면 `verify` 코드로 실패 처리하고 실패 기록을 남긴다.

## 남은 실측과 소유자 할 일

1. 결제 PIN 키체인 항목(위 "PIN 키체인 항목 격리" 절의 서비스명)은 소유자가 secure-input 으로 1회 직접 입력한다. 이 작업에서 값을 저장·조회하지 않았다
2. 키 해시 10개: 다음 키패드 화면에서 `extract-templates` → 소유자가 저장된 이미지를 보고 숫자를 붙임 → `register-template` 10회
3. 주문서 4항목·`payment_url_includes` 셀렉터, 오류 문구, 완료 화면 셀렉터·URL, 진행 문구가 0자리에서도 보이는지
4. 실제 키패드에서 `fetch` 가 background-image url 을 받을 수 있는지(CORS)와 background-image 가 a·span 중 어디 붙는지. 아직 실제 브라우저에서 확인하지 못했다. 자체시험은 가짜 페이지 어댑터까지만 덮는다

## 미확인

전자금융거래법과 쿠페이 이용약관에서 자동 입력·대리 입력 허용 여부를 정하는 조항은 확인하지 못했다. 소유자 본인의 계정과 결제이지만 약관상 자동화 제한 가능성이 있어 실사용 전에 조항을 찾아 확인한다.
