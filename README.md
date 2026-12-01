# memory-curator

Claude 메모리와 하네스(CLAUDE.md, 스킬, 훅)를 정제하고, 맥락 없는 검증자로 반박 검증하는 플러그인. 메모리는 git 보관 저장소, 파일은 드라이브 동기화 폴더에 보관하고, 정리할 채팅을 목록으로 관리함.

- 명령: `/memory-curator`, `/mcur`
- 판정 기준: 이 항목이 없으면 판단이 달라지는가
- 스크립트: `skills/memory-curator/scripts/` — `setup_check.py`(환경 점검·승인 후 설치), `pipeline.py`(수집·반영·층별 원인 판정). 표준 라이브러리만 씀
- 보관 저장소: 개인 git 저장소에 `config.json`(`artifact_root`: 드라이브 폴더)을 두고 그 폴더에서 스크립트를 실행
- 설치: 이 저장소를 마켓플레이스로 추가하거나 [StWron/claude-plugins](https://github.com/StWron/claude-plugins)에서 설치
