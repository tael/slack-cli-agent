# keypad-pin: 쿠페이 PIN 자동 입력의 안전 구조

PIN(6자리)을 모델 컨텍스트에 싣지 않고 가상 키패드에 넣는 `browser.mjs keypad-pin` 의 선행 구조다. 키패드 DOM 은 아직 실측하지 않았다. 셀렉터가 비어 있어 지금은 실행되지 않고 거부한다.

## 위치

- 명령 구현: `~/.shinji/skills/installed/browser/scripts/keypad-pin.mjs`, 연결부 `browser.mjs`. browser.mjs 는 이 저장소에 없고 스킬 폴더에만 있다. 시험: 같은 스킬의 `tests/keypad-pin-selftest.mjs`
- 이 저장소: `guard/pretool/payment_secret_guard.py`(파일·키체인·환경 우회 차단), `guard/plan_steps.py`(keypad 게이트), `guard/order_match.py`(주문서 대조, PR #584 위에 쌓음)

## 흐름

1. 가드(plan_steps): 승인된 실행 중 단계, `--approved`, 단계의 order 기준에 item·price·address·card 모두 있어야 통과
2. 명령 사전 거부: `--approved` 없음, 이전 실패 기록 있음, `--step` 없음, 셀렉터 미설정, 소유자 파일 검사 실패, 결제 URL 아님
3. DOM 에서 상품·금액·카드·배송지를 읽어 소유자 기대값과 대조. 하나라도 비거나 다르면 클릭 없이 거부
4. 건당·일 한도 확인 후 일 누적에 먼저 반영(되돌리지 않음). 그 뒤에 키 인식
5. 키 인식: DOM(텍스트·aria-label·alt·title·data) 우선, 안 되면 키 이미지의 SHA-256 을 사전 등록 해시와 비교. OCR 은 쓰지 않는다. 10키가 0-9 에 1:1 로 모두 식별될 때만 진행
6. 키마다 클릭 뒤 오류 문구, URL 변화, 입력칸 길이 +1 을 확인. 하나라도 어긋나면 즉시 종료(재시도 코드 없음)
7. 6자리 뒤 키패드가 닫히고 완료 화면으로 바뀐 것을 확인한 뒤 캡처 경로 출력. 업로드는 slack-upload 스킬 경로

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

## 키패드 DOM 실측 계획

다음 결제 시도 때 소유자 승인을 받아 키패드 화면 DOM 을 1회 점검한다. 승인 없이는 찍지 않는다. 확인할 것: 키에 숫자가 텍스트·속성으로 노출되는지, 셀렉터(결제 URL, 4항목, 키패드 컨테이너·키·입력칸, 오류, 완료), 키 이미지 해시 등록 가능 여부, PIN 오입력 잠금 허용 횟수, 완료 후 키패드가 닫히는 방식. 값을 `config/keypad-pin-selectors.json` 과 `keypad-templates.json` 에 채운다. 점검 결과에 숫자 배열이 있으면 기록하지 않는다.

## 미확인

전자금융거래법과 쿠페이 이용약관에서 자동 입력·대리 입력 허용 여부를 정하는 조항은 확인하지 못했다. 소유자 본인의 계정과 결제이지만 약관상 자동화 제한 가능성이 있어 실사용 전에 조항을 찾아 확인한다.
