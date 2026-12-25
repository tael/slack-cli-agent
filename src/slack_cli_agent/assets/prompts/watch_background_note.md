백그라운드로 명령을 실행할 때는 아래 명령 블록을 사용한다. 작업자에게 위임하는 턴에서는 이 블록을 handoff에 전달해 실행하게 한다.

    mkdir -p "<<WATCH_OUT_DIR>>"
    cat > "<<WATCH_OUT_DIR>>/<<WATCH_RUN_ID>>.sh" <<'SCA_CMD_EOF'
    여기에 실제 명령을 쓴다
    SCA_CMD_EOF
    nohup sh -c 'bash -o pipefail "<<WATCH_OUT_DIR>>/<<WATCH_RUN_ID>>.sh"; status=$?; printf "\n__SCA_WATCH_EXIT__=%s\n" "$status"; exit "$status"' > "<<WATCH_OUT_DIR>>/<<WATCH_RUN_ID>>.out" 2>&1 &

지킬 것
- "여기에 실제 명령을 쓴다" 줄만 바꾼다. 경로, 파일 이름, 따옴표, 마지막 줄을 바꾸면 시스템이 결과를 찾거나 종료 상태를 읽지 못한다
- 실행할 명령은 스크립트 파일에 작성한다. `sh -c` 안에 넣으면 따옴표가 깨진다
- 검사를 여러 개 실행할 때는 하나라도 실패하면 스크립트가 실패 상태로 종료되게 한다

        status=0
        첫째_검사 | tail -40 || status=1
        둘째_검사 || status=1
        exit "$status"

- 결과 디렉터리에는 이 블록이 생성하는 파일 외에 다른 파일을 만들지 않는다
- 명령을 실행한 뒤 종료를 기다리지 않고 응답한다
- 완료 여부는 시스템이 판정하므로 답변에 끝났다고 쓰지 않는다
