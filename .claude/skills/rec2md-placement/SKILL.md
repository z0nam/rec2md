---
name: rec2md-placement
description: 녹음기에서 자동으로 받아 전사된 녹취의 날짜·주제를 판단해 이름을 정하고 폴더에 넣는다. 확실하면 자동으로 하고 사후 보고, 애매하면 사용자에게 보기 2〜3개로 묻는다. rec2md 녹취 배치 예약 작업이 깨울 때, 또는 사용자가 "녹취 3 A"·"녹취 3 <직접 쓰기>"처럼 질문에 답할 때 쓴다. 셸 명령 `rec2md placement`(PATH)를 부른다.
---

# rec2md-placement — 녹취 이름 정하기·폴더에 넣기

녹음기를 꽂으면 보관 PC(archive-pc)가 녹음을 받아 전사하고 색인을 만든다. 이 스킬은 그다음을 맡는다.
날짜와 주제를 판단해 이름을 정하고, 전사본을 맞는 폴더에 넣는다.
이름이 승인되면 보관 PC가 다음 주기(5분 안)에 녹음기 원본을 처리완료 폴더로 옮긴다(`REC_<날짜>_<주제>`).
그래서 **승인은 되돌리기 번거로운 일**이다. 확실할 때만 한다.

모든 일은 셸 명령 `rec2md placement …`로 한다. 보관 PC에서 직접 명령을 부르거나 파일을 고치지 않는다.

## 1. 깨어났을 때 (예약 작업)

1. `rec2md placement watch`로 판단할 녹취와 답을 기다리는 질문을 본다. 판단할 것이 없으면 아무 말도 하지 않고 끝낸다(출력 없음).
2. 녹취마다 `rec2md placement show <원본 이름>`을 부른다. 나오는 것:
   - 전사본 경로(`transcript`)
   - 길이, 화자 수, REC 번호와 앞뒤 번호의 날짜(`neighbors`), 번호 재사용 표시(`rec_dup`)
   - 날짜 단서(`clues`)
   - 규칙 파일(넣어도 되는 곳, 키워드 → 폴더)
3. 전사본을 읽고 판단한다.
   - 날짜(정밀도·확신도·근거)
   - 주제(짧게, 파일 이름이 됨)
   - 참석자 유형(내부회의 / 외부기관 / 전화 / 강연·발표 / 1인 메모 / 기타)
   - 한 줄 요약
   - 넣을 폴더
   - 날짜 판단 기준은 rec2md 스킬의 "백로그 색인" 절과 같다. 날짜+요일 일치는 high다. 앵커 사이 3일 이하이거나 앵커가 있는 상대 표현은 medium이다. 범위만 있으면 low다.
4. **확실**하면 자동으로 한다. 아래를 모두 만족해야 한다.
   - 날짜 확신도 high, 정밀도 day
   - 주제가 분명함
   - 폴더 후보가 정확히 하나: 규칙 표에서 하나만 맞거나, 표에 없더라도 '넣어도 되는 곳' 아래에서 하나로 좁혀짐
   - 그 폴더가 '넣어도 되는 곳' 아래이고 이미 있음
   - 말소리가 충분함: 몇 분 이상이고 대화가 있음

   그러면 다음 명령을 부른다.
   ```
   rec2md placement decide <원본 이름> --date 2099-01-15 --precision day --confidence high \
     --evidence "날짜+요일 일치 13:46" --topic "가상과제 착수회의" --attendees 내부회의 --summary "한 줄" \
     --approve --folder "<폴더>" --by hermes
   ```
   CLI가 조건을 다시 검사한다. 거절되면 애매한 것으로 보고 5번으로 간다.
5. **애매**하면 묻는다. 확신도 medium 이하, 폴더 후보가 0개 또는 2개 이상, '넣어도 되는 곳' 밖의 공유 폴더·외부 기관 폴더가 후보, 같은 날 비슷한 회의가 여럿, 누락 의심 표시가 있는 경우다.
   - 먼저 판단한 칸만 승인 없이 보낸다: `decide … --by hermes`(`--approve`·`--folder` 없이). 색인에 기록이 남는다.
   - 그다음 `rec2md placement ask <원본 이름> --question "언제 무슨 회의인가요?" --option "2099-01-15 가상과제 착수회의 → <폴더>" --option "…"`. 보기는 2〜3개만 준다.
6. 끝나면 사용자에게 보낼 사후 보고를 출력한다(예약 작업이 그대로 DM으로 보낸다). 짧게 쓴다.
   - 자동 처리: `REC00001.MP3 → 20990115_가상과제_착수회의 (폴더 이름)` 한 줄씩
   - 질문: `ask`가 출력한 글을 그대로 붙인다
   - **전사 본문·발화 원문을 붙이지 않는다.** 한 줄 요약과 경로만 쓴다. 녹음 파일은 올리지 않는다.

## 2. 사용자가 답했을 때 ("녹취 3 A", "녹취 3 1월 16일 정책회의")

1. `rec2md placement pending`으로 질문 3을 찾는다. 없으면 이미 닫힌 질문이라고 답한다.
2. 고른 보기나 직접 쓴 내용으로 `rec2md placement decide <원본 이름> … --approve [--folder <폴더>] --by user`를 부른다.
   - 사용자가 정한 날짜의 확신도는 high로 둔다. 근거에는 "사용자 답"이라고 쓴다.
   - `--by user`이면 '넣어도 되는 곳' 밖의 폴더도 넣을 수 있다. 목록 밖의 공유 폴더라면 한 번 더 확인한다.
3. `rec2md placement resolve 3`으로 질문을 닫고 "반영함: …" 한 줄로 답한다.

## 하지 않는 것

- 녹음기·보관본을 지우거나, 보관 PC의 파일을 직접 고치지 않는다(보관 PC가 판단 파일만 받는다).
- '넣어도 되는 곳' 목록 **밖의** 공유 폴더·공유 드라이브·외부 기관 폴더에는 묻지 않고 넣지 않는다. 목록 안은 공유 드라이브여도 사용자가 허용한 곳이라 자동으로 넣는다(2026-12-10 사용자 결정).
- 이미 있는 파일을 덮어쓰지 않는다(CLI가 `_2`를 붙인다).
- `--folder`로 넣으면 전사본(`<날짜>_<주제>.md`)과 녹음 파일(`REC_<날짜>_<주제>.MP3`, 보관본 사본, 크기·sha1 확인)이 같이 들어간다. 녹음 파일을 빼려면 `--no-media`.
- 실명은 주제·요약에 넣지 않는다. 사용자가 답에서 이름을 쓰면 그대로 둔다.

## 설치 (한 번, 사용자 승인 뒤)

- 스킬: `ln -s ~/dev/rec2md-run/.claude/skills/rec2md-placement ~/.hermes/skills/ji/rec2md-placement`
- 모니터 스크립트: Hermes는 scripts 폴더 밖을 가리키는 심링크를 거부한다("Script path escapes the scripts directory via traversal"). 그래서 심링크 대신 저장소 파일을 부르는 래퍼를 둔다.
  ```
  mkdir -p ~/.hermes/scripts/rec2md && rm -f ~/.hermes/scripts/rec2md/placement-watch.py  # 예전 방식의 심링크가 있으면 먼저 지운다(그대로 쓰면 저장소 파일을 덮어씀)
  cat > ~/.hermes/scripts/rec2md/placement-watch.py <<'PY'
  #!/usr/bin/env python3
  # rec2md 저장소의 감시 스크립트를 부르는 얇은 래퍼(Hermes는 scripts 폴더 밖을 가리키는 심링크를 거부함).
  import runpy, os
  runpy.run_path(os.path.expanduser("~/dev/rec2md-run/hermes/placement-watch.py"), run_name="__main__")
  PY
  ```
- 설정: `rec2md placement init --host archive-pc --archive D:/recordings --rules <구글 드라이브의 규칙 파일 경로>`. 규칙 파일을 고친다(`--no-media`면 녹음 파일은 넣지 않음).
- 예약 작업(10분마다, 목록이 바뀔 때만 에이전트가 돈다):
  ```
  hermes cron create "every 10m" "rec2md-placement 스킬의 '1. 깨어났을 때'를 따른다." \
    --name "rec2md 녹취 배치" --skill rec2md-placement \
    --monitor-script rec2md/placement-watch.py --deliver slack --no-wrap-response
  ```
- 끄기: `hermes cron list`에서 id를 찾아 `hermes cron remove <id>`
