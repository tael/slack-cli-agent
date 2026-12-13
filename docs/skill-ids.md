# 스킬 디렉터리 이름과 플러그인 스킬 id

봇 스킬은 `<상태 디렉터리>/skills/plugin` 을 `--plugin-dir` 로 넘겨 Claude Code
플러그인 스킬로 등록된다. 이때 스킬 id 는 디렉터리 이름에서 나온다.

## 관찰 (2026-12-14, Claude Code 2.1.332, 신지 sim)

- 한글 글자는 `-` 로 바뀐다. 영상흡수 → `shinji:----`, 호스팅운영 → `shinji:-----`
- 같은 길이의 한글 이름은 같은 id 가 되어 `skill_listing` 에 하나만 남았다.
  신지 스킬 17개 중 7개만 목록에 있었다
- SKILL.md frontmatter `name:` 만 영문으로 바꿔서는 목록이 바뀌지 않았다
- 디렉터리를 영문으로 바꾸자 해소됐다

## 점검

`preflight/skill_ids.py` 의 `skill_ids` 가 기동 때 영문·숫자·`.-_` 밖의 글자가 든
스킬 디렉터리를 경고한다(기동은 막지 않는다).
