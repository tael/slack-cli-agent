# browser 합성 클릭과 입력 전달 미도착

쿠팡 상품·주문서 문서에서 Playwright 실좌표 입력이 문서에 닿지 않는 현상의 기록이다. 원인은 확정하지 못했고, 우회와 스킬 대응만 적용했다. 이슈는 bd `sca-h1mp`.


## 현상

- 쿠팡 상품·주문서 문서에서 `page.mouse` 실좌표 클릭과 `locator.click()` 이벤트가 문서에 도착하지 않는다. document capture 리스너 0건, mousemove·pointermove 0건이다.
- `el.click()` 합성 클릭은 장바구니 담기, 바로구매, 결제하기가 동작한다.
- 원격 키패드 handover에서도 입력은 서버까지 왔으나 `page.mouse` move/down/up이 주문서 문서에 도착하지 않았다.


## 배제된 원인

확인된 사실만 적는다.

- 터치 에뮬레이션이 아니다.
- `isTrusted=false` 차단이 아니다.
- Akamai `_abck` 쿠키가 클릭 전후 동일하다.
- 오버레이·iframe 가림이 아니다. frameinfo는 메인과 0x0 프록시 iframe 2개이고, `elementFromPoint`가 대상 INPUT을 돌려준다.
- 로그인 계정·쿠팡 도메인 단독 원인이 아니다. 같은 탭을 `open`으로 재로드한 직후 `page.mouse`가 pointermove·pointerdown·mousedown·click을 `isTrusted:true`로 전달했고, 2회 재현됐다.
- 로컬 `file://` 대조군은 항상 도착한다.
- 연결 조건은 CDP 9334, headed 탭 1개다.


## 가설

- 오래 열린 탭의 입력 라우팅 정체(포커스, 가시성, renderer input 큐).
- CDP 세션이 붙은 target과 실제 표시 탭의 불일치.
- naver.com 새 로드에서도 1회 미도착이 있어 쿠팡 한정이 아닐 수 있다.


## 추가 진단 항목

- 실패 시점의 `document.visibilityState`, `hasFocus()`.
- 탭 경과 시간 경계(몇 분 뒤부터 미도착인지).
- `Input.dispatchMouseEvent` 직접 호출 결과.
- `Target.getTargets`와 `page.target` 대조.
- `bringToFront` 후 재시도.


## 대응

임시 우회:

- `open`으로 재로드한 뒤 `page.mouse`를 쓴다.
- 그래도 안 되면 `click --synthetic`을 쓴다.

스킬 변경:

- `click --synthetic` 추가.
- handover의 합성 클릭 폴백 추가. 위험 단어 라벨은 `RISKY_RE`와 같은 판정으로 항상 거부한다.
- `clickprobe`에 위험 단어 가드 추가.
- 진단 명령 출력에서 URL 쿼리, 좌표, rect, innerText 제거.

원칙:

- 위험 단어 가드(`--approved`)는 합성 클릭에서도 유지한다. 합성 경로가 승인 절차의 우회로가 되면 안 된다.

시험 위치는 스킬 저장소의 `scripts/test/risky.test.mjs`다.
- 폴백은 class 와 무관하게 위험 라벨을 거부(pad-key class 우회 차단)

스킬 저장소 커밋: 459435da18ca
