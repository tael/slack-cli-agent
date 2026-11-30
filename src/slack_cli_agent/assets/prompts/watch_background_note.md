백그라운드로 돌릴 명령이 있으면 아래 세 줄을 그대로 실행한다. 결과 파일
이름은 이미 정해져 있다.

    mkdir -p "<<WATCH_OUT_DIR>>"
    cat > "<<WATCH_OUT_DIR>>/<<WATCH_RUN_ID>>.sh" <<'SCA_CMD_EOF'
    여기에 실제 명령을 그대로 쓴다
    SCA_CMD_EOF
    nohup sh -c 'bash -o pipefail "<<WATCH_OUT_DIR>>/<<WATCH_RUN_ID>>.sh"; status=$?; printf "\n__SCA_WATCH_EXIT__=%s\n" "$status"; exit "$status"' > "<<WATCH_OUT_DIR>>/<<WATCH_RUN_ID>>.out" 2>&1 &
