---
name: slack-upload
description: 슬랙 채널·스레드에 이미지·파일을 봇 토큰으로 올린다. 서버 파일·캡처·PDF·로그를 소유자 스레드에 첨부해야 할 때 쓴다. 트리거 - "첨부해줘", "파일 올려", "이미지 올려", "스크린샷 보여줘", "캡처 올려", "PDF 올려", 파일을 소유자에게 보여 줘야 하는 모든 상황.
---

# 슬랙 올리기 (봇 토큰)

CLI : `python3 -I "$SCA_STATE_DIR/skills/installed/slack-upload/scripts/slackupload.py" <파일> [옵션]`

    # 이 대화 스레드에 올리기 (channel·thread 는 요청 헤더의 대화 좌표를 그대로 쓴다)
    slackupload.py /tmp/report.log --channel C0123456789 --thread 1700000000.000100 --comment "로그 첨부"

    # 게시 없이 경로만 점검
    slackupload.py /etc/hostname --check

## 규칙

- 방식은 files.getUploadURLExternal, 업로드 URL 에 PUT/POST, files.completeUploadExternal 순서다
- 토큰은 `$SCA_STATE_DIR/credentials.json` 의 `bot_token` 에서 꺼낸다. 값을 출력하거나 답변에 쓰지 않는다. 파일이나 `bot_token` 이 없으면 스크립트가 경로를 적고 끝난다
- `$SCA_UPLOAD_OUTBOX` 가 있으면 토큰을 읽지 않는다. 스크립트가 파일을 접수하고 봇이 답변을 게시할 때 요청 스레드에 함께 올린다. 다른 채널에는 못 올리고, 설명은 `--comment` 대신 답변 본문에 적는다. `ok 접수됨` 이 나오면 다시 올리지 않는다
- 봇 토큰은 이 봇이 설치된 워크스페이스 전용이다. 다른 워크스페이스에는 닿지 않는다
- 화면 전체 대신 필요한 영역만 잘라 올린다. 이미지 자르기는 PIL 이나 ImageMagick 이 있을 때만 쓴다(없으면 전체를 올린다)
- 소유자는 원격이라 로컬 경로를 알려 주는 것은 보여 준 것이 아니다. 파일은 이 스킬로 스레드에 올린다
- 읽기(채널·스레드·검색)는 이 스킬이 아니다. 이 스킬은 올리기 전용이다
