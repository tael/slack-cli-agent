# 함정

거의 전부가 오류 없이 조용히 일어난다. 게시 후에는 무엇이 빠졌는지 알아내기 어렵다.
그래서 발신 전 `blocks.validate` 가 필수다.

## 조용히 잘리는 한도

| 대상 | 한도 | 넘기면 |
| --- | --- | --- |
| 메시지 블록 수 | 50 | 오류 없이 잘린다 |
| 모달·홈 블록 수 | 100 | 오류 없이 잘린다 |
| `section` 의 text 1개 | 3,000자 | 클라이언트 단에서 잘린다 |
| `markdown` 텍스트 | 페이로드 전체 합산 12,000자 | |
| `section` 의 `fields` | 10개 | |
| `table` | 행 100, 행당 셀 20, 전체 10,000자 | |
| `data_table` | 행 2에서 201, 열 1에서 20, 20,000자 | 메시지 내 모든 표 합산도 20,000자 |
| `data_visualization` | 메시지당 2개, 계열 12, 계열당 데이터 20 | 제목 50자, 라벨 20자 |
| `card` | 제목·부제 150자, 본문·subtext 200자, 버튼 3개 | |
| `carousel` | card 1에서 10개 | |
| `container` | 자식 블록 10개, 제목 150자 | |
| `plan` | task_card 50개 | |
| `context_actions` | 요소 5개 | |

긴 본문은 `section` 을 여러 개로 나누거나 파일 업로드로 뺀다.

## 표면 제약

- `markdown` 블록은 메시지 전용이다. 모달·홈에서는 `table` 등으로 바꾼다
- `alert` 는 모달 전용이다. 메시지에서 심각도를 내려면 `attachments[].color` 나
  이모지를 쓴다
- `container` 의 자식으로 `card`, `markdown`, `data_table` 을 넣을 수 없다
- 표면 호환은 `blocks.validate` 가 안 본다. 모달 전용인 `alert` 와 `input` 을
  메시지의 `blocks` 로 보냈더니 둘 다 `검증 통과` 가 나왔다.
  **검증 통과는 스키마가 맞다는 뜻이지 그 표면에서 렌더링된다는 뜻이 아니다.**
  표면 제약은 `references/choosing.md` 와 문서 페이지로 따로 확인한다
- 반대로 모달 `view` 에 `markdown` 블록을 넣으면 거부된다. 표면 제약을 보는 경로와
  안 보는 경로가 갈려 있다. 검증기의 침묵을 통과로 읽지 않는다

모달 `view` 를 일부러 틀리게 넣어 `blocks.validate` 가 돌려준 허용
목록은 아래와 같았다. 오류 응답에서 받은 값이라 이것이 전체 목록인지는 확인하지
않았다.

    actions · card · context · divider · image · section · header · video
    table · loading · callout · carousel · data_table · alert · container
    data_visualization · layout

`loading`, `callout`, `layout` 은 기존 조사본에 없던 블록이다. 쓰기 전에
`docs.slack.dev` 에서 해당 페이지를 읽는다.

## 타입을 틀리는 것

- `"type": "text"` 라는 것은 없다. 텍스트는 합성 객체다.
  `{"type": "plain_text", "text": "..."}` 또는 `{"type": "mrkdwn", "text": "..."}`
- `markdown` 은 블록 타입이고 `mrkdwn` 은 텍스트 타입이다. 이름이 비슷해 자주 섞인다
- `header` 는 plain_text 만 받는다. 굵게나 링크를 넣으면 그대로 글자로 나온다

## 값이 잘못 해석되는 것

- `raw_number` 셀은 `blocks.validate` 가 거부한다. 문서는 `table` 셀 타입으로
  `rich_text` · `raw_text` · `raw_number` 셋을 적어 두었는데, 검증기가 받는 것은
  `raw_text` · `rich_text` · `cell_text` 뿐이고 `raw_number` 는 어느 필드 조합으로
  넣어도 통과하지 못했다. `data_table` 에서도 같았다.
  숫자 열은 `raw_text` 로 넣는다. 그 대가로 숫자가 문자열로 정렬된다
- `data_table` 은 `caption` 이 필수다. 빠지면 `missing required field: caption` 이 난다
- `plan` 블록의 `title` 과 `tasks[].title` 은 문자열이다. plain_text 객체를 넣으면
  `must provide a string` 이 난다
- `section` 의 `fields` 는 값이 길면 줄바꿈돼 2열 정렬이 깨진다
- mrkdwn 에서 `&`, `<`, `>` 는 각각 `&amp;`, `&lt;`, `&gt;` 로 escape 한다
- 시각을 문자열로 굳히지 않는다. `<!date^UNIX^{date_short} {time}|폴백>` 을 쓰면
  보는 사람의 시간대로 표시된다

## 알림과 접근성

- 블록만 보내면 알림 문구와 검색 결과에 내용이 안 뜬다. 최상위 `text` 를 항상 채운다.
  `blocks.validate` 는 이것이 없어도 통과시킨다
- `image` 블록의 `alt_text` 는 필수다

## 이미지

- `image_url` 은 공개 접근 가능한 주소여야 한다
- hot-link 를 막는 서버(referrer 검사)의 주소는 슬랙이 못 가져와 깨진 이미지로
  렌더링된다. 슬랙에 올린 파일은 `slack_file` 로 참조한다

## 인터랙션

- `trigger_id` 는 3초 후 만료된다. 버튼 처리에서 DB 조회나 외부 API 호출을 먼저 하면
  `views.open` 을 못 부른다. ack 를 먼저 하고 조회는 그 뒤에 한다
- 버튼 응답으로 같은 메시지를 갱신하는 것이 기본이다. `response_url` 또는
  `chat.update` 를 쓴다
