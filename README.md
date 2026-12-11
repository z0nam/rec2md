# rec2md

녹음 파일(회의·전화·강연)을 **화자 구분 녹취록 Markdown + 요약**으로 바꾸고, 그 녹취로 **양식에 맞춘 회의록**(md·html·hwpx·docx, pdf·png)을 만드는 CLI와 Claude Code·Codex 스킬.

- 로컬 STT 우선(Apple Silicon: mlx-whisper + pyannote). 녹음은 이 맥 밖으로 나가지 않는다. 클라우드(RTZR, CLOVA Speech)는 품질 기준점·보조
- 엔진 공통 스키마 `segments.json` → raw Markdown → 에이전트가 화자 이름 정리·문단화·요약
- 회의 시리즈 용어집과 회의 자료로 고유명사 오인식을 줄이고, 고칠 후보만 골라 준다
- 회의록은 에이전트가 `minutes.json`을 쓰고 `rec2md render`가 양식(국내 기관 공통, 제주연구원, 사용자 양식)에 맞춰 찍는다

> 상태(2026-10-30): 전사·화자분리, 맥락 보정(`series`), 회의록 렌더(`render`), 화자 목소리 DB(`voices`), 검토 화면(`review`), 클로바식 녹취록 내보내기(`render --kind transcript`), 폴더 일괄 처리(`batch`), 녹음기를 안 끈 긴 무음 자르기 동작. 설계는 [`docs/PLAN.md`](docs/PLAN.md).

## 시스템 요구사항

| 항목 | 요구사항 |
|---|---|
| 전사 머신 | **Apple Silicon 맥**(M1 이상). local 엔진(mlx-whisper)은 Intel 맥·Windows·Linux에서 돌지 않는다 |
| OS | macOS 13.5 이상(mlx 요구), 최신 버전 권장 |
| 메모리 | **16GB 권장(실질 최소)**, 6시간 녹음을 여유 있게 돌리려면 24GB 이상. 8GB는 1시간 안쪽 짧은 녹음만 될 수 있고 스왑으로 느려질 수 있다(실측 안 함) |
| 디스크 | 모델 캐시 약 3GB(Whisper large-v3-turbo 약 1.6GB + pyannote) + 녹음·결과물 |
| Python | 3.11〜3.13, [uv](https://docs.astral.sh/uv/) |
| 외부 도구 | ffmpeg(필수). 렌더·내보내기에 Chrome, LibreOffice, rhwp는 쓰는 기능에만 필요 |
| 계정 | 화자분리에 Hugging Face read 토큰(아래). 클라우드 엔진(RTZR·CLOVA)은 선택 |
| Windows | 전사는 하지 않고 ssh로 맥에 맡기는 입구로만 쓴다(`--remote`). ffmpeg + rec2md, 맥에 키 기반 ssh |

메모리 근거(studio, 64GB에서 측정, 상세는 [`docs/PLAN.md`](docs/PLAN.md)의 "긴 녹음 메모리 실측"):

- 화자분리: 모델·고정분 약 3.5GB + 녹음 1시간당 약 0.5GB (1시간 5.0GB, 6시간 7.6GB)
- 전사: 길이와 무관하게 최대 약 2.7GB (mlx 캐시 상한 1GB)
- 전체 실행 최대치: 6시간 입력에서 상한 적용 전 21GB, 적용 후 약 12GB 추정. 1〜2시간 입력은 약 6〜8GB 추정
- 처리 속도는 실시간의 약 11〜20배(studio 기준). 칩·메모리가 작으면 더 느리다

16GB 이하 맥의 실측이 생기면 이 표를 고친다.

## 설치 (Apple Silicon Mac)

```sh
brew install ffmpeg
uv tool install --editable '.[diarize,render,export,office]'
```

필요한 것만 골라 설치한다.

| extra | 쓰는 곳 | 들어가는 것 |
|---|---|---|
| `diarize` | 화자분리 | pyannote.audio (Hugging Face 토큰 필요, 아래) |
| `render` | `rec2md render` md·html | Jinja2 |
| `export` | `--export pdf,png` | pypdfium2, Pillow. html → pdf는 Chrome(없으면 WeasyPrint) |
| `office` | `rec2md render` docx·hwpx | python-docx, docxtpl. docx → pdf는 LibreOffice, hwpx → pdf·png는 rhwp + rsvg-convert |
| `voices` | 화자 목소리 DB 매칭 | NumPy, SciPy (`diarize`를 깔았으면 이미 들어 있음) |

빠진 패키지·도구가 있으면 명령이 무엇을 설치하면 되는지 알려 준다.

화자분리(pyannote)는 Hugging Face 토큰이 필요하다.
1. https://hf.co/pyannote/speaker-diarization-community-1 에서 약관 동의
2. https://hf.co/settings/tokens 에서 read 토큰 발급
3. `~/.config/rec2md/.env` 에 `HF_TOKEN=hf_...`

## 명령 요약

| 명령 | 하는 일 | 상태 |
|---|---|---|
| `rec2md <파일...>` | 전사 + 화자분리 → `<이름>.segments.json`, `<이름>.raw.md` | 동작 |
| `rec2md series ...` | 회의 시리즈 용어집·참석자 관리, 보정 후보 뽑기 | 동작 |
| `rec2md render ...` | 회의록 JSON → 양식 회의록 (md·html·docx·hwpx, pdf·png) | 동작 |
| `rec2md notes <segments.json> <메모>` | 회의 메모 문단마다 녹취 근거 구간 후보 → 에이전트가 메모 보정본 작성 | 동작 |
| `rec2md render --kind transcript ...` | segments.json → 클로바노트식 녹취록 (txt·md·html) | 동작 |
| `rec2md voices ...` | 목소리 등록, 새 녹취에 실명 자동 태깅 | 동작 |
| `rec2md batch <폴더>` | 폴더 일괄 전사, `--dry-run`(길이·추정 말소리 길이·예상 시간), 중단 후 이어서 | 동작 |
| `rec2md ingest <녹음기 폴더> <보관 폴더>` | 녹음기의 새 녹음만 지문(크기+sha1)으로 골라 복사, `--batch`로 이어서 전사, `--move-processed`로 끝난 것만 녹음기 안에서 옮김 | 동작 |
| `rec2md ingest-service install\|uninstall\|status\|run` | Windows 작업 스케줄러로 녹음기를 5분마다 확인해 받기 → 전사 → 슬랙 알림, 들어온 이름 판단 반영, 승인된 녹음을 녹음기 처리완료로 옮기기 | 동작 |
| `rec2md placement watch\|show\|decide\|ask\|pending\|resolve\|rules` | (studio, 에이전트용) 전사된 녹취의 날짜·주제 판단을 보관 PC에 보내고 전사본을 폴더에 넣기. 확실하지 않으면 사용자에게 묻기 | 동작 |
| `rec2md <파일> --remote studio` | Windows 등에서 ssh로 맥에 전사를 맡기고 결과를 받아 옴 (`batch`도 됨), `rec2md remote ...`로 job 관리 | 동작 |
| `rec2md review <segments.json>` | 문장 클릭 재생 + 화자·문장 고치기, 복사, 요약·메모 (이 맥에서만 열리는 웹 화면) | 동작 |
| `rec2md changes <segments.json>` | review로 고친 곳(문장·화자·메모)을 녹취록.md 수정 뒤 것만 뽑기 → 에이전트가 그 문단만 고침 | 동작 |
| `rec2md review --queue <cases.json>` | 사례를 하나씩 듣고 판정 → `answers.json` (평가 정답) | 동작 |

### 전사

```sh
rec2md meeting.m4a                 # → meeting.segments.json, meeting.raw.md
rec2md call.mp3 --speakers 2       # 화자 수를 알면 지정
rec2md talk.mp3 --language auto    # 언어 판별 후 전사 (섞였거나 모르면 ko, 기본은 ko 고정)
rec2md talk.mp3 --language auto --mixed-language per-region  # 섞인 녹음은 청크마다 언어 판별
rec2md talk.mov --no-diarize       # 영상도 됨, 화자분리 생략
rec2md long.mp3 --no-trim          # 긴 무음을 자르지 않고 그대로 처리
rec2md long.mp3 --trim-min-gap 10  # 10분 이상 이어진 무음만 자름 (기본 5분)
```

녹음기를 끄지 않아 뒤에 몇 시간씩 붙은 무음은 **전사 전에 잘라낸다.** 소리 크기로 5분 이상(`--trim-min-gap <분>`으로 바꿈) 조용한 구간을 찾아 빼고 말소리 구간만 이어 붙여 화자분리·전사하며, 결과의 시각은 원본 녹음 기준이다. 잘라낸 구간은 `segments.json`의 `meta.trim.cut`에, 그중 약한 소리가 있어 다시 들어 볼 만한 구간은 `meta.trim.review`에 남는다. 아주 작게 말한 부분까지 잘릴까 걱정되면 `--no-trim`으로 끈다(시간·메모리는 더 든다). 무음을 빼고도 6시간이 넘는 파일은 `batch`가 "분할 필요"로 건너뛴다(6시간 입력 실측 최대 메모리는 [`docs/PLAN.md`](docs/PLAN.md)의 "긴 녹음 메모리 실측").

```sh
rec2md batch ~/녹음 --dry-run      # 파일별 길이·추정 말소리 길이·판정·예상 처리시간만 보기
rec2md batch ~/녹음 --dry-run --speech-check   # 표본 VAD(CPU, 파일당 약 30초)로 말소리 다시 추정, 소음 위주 파일 표시
rec2md batch ~/녹음                # 차례로 전사 → ~/녹음/_transcripts/, 중단 후 같은 명령으로 이어서
                                   # --no-trim·--trim-min-gap도 그대로 받는다(dry-run 추정에도 반영)
```

### 다른 맥에 맡기기 (`--remote`)

local 엔진(mlx)은 Apple Silicon 맥에서만 돈다. 녹음기가 꽂히는 Windows PC에서는 전사를 ssh로 맥에 맡긴다.

```sh
rec2md 회의.mp3 --remote studio --speakers 3   # 원본 전송 → studio에서 전사 → 결과를 원본 옆으로 받음
rec2md batch E:\RECORDER --remote studio        # 일괄도 같다. 상태 파일·dry-run은 이쪽(Windows)에서
rec2md remote list                             # 원격 job 상태
rec2md remote fetch <job>                      # 연결이 끊겨 중단됐으면 나중에 받기(원격 처리는 계속 돈다)
```

- 준비: 양쪽에 rec2md 설치, 이쪽에서 `ssh <host>`가 키로 바로 되어야 한다. Windows는 ffmpeg(`winget install Gyan.FFmpeg`)와 `uv tool install "rec2md[batch] @ git+https://github.com/z0nam/rec2md"`(`batch` extra는 numpy, 단일 파일만 맡길 거면 extra 없이도 됨).
- 전사 옵션은 그대로 넘어간다. `--series`·목소리 DB는 **맡긴 맥의 것**을 쓰고, `--context` 파일은 함께 올린다.
- 맡긴 맥에는 `~/.cache/rec2md/remote/<job>/`가 생긴다. 원본은 처리가 끝나면 바로 지우고, 성공한 job은 결과를 받은 뒤 통째로 지운다. 실패한 job은 로그만 7일 남는다. 끝났는데 아직 받지 않은 결과는 `fetch`할 때까지 남긴다.
- 올리기 전에 여유 공간이 파일 크기의 3배 이상인지 본다. 원격 job끼리는 하나씩 차례로 돌고, 따로 돌고 있는 rec2md가 있으면 경고한다.
- 원격 실행 파일은 `~/.local/bin/rec2md`(비대화형 ssh PATH에 없어 경로로 부른다). 다르면 `REC2MD_REMOTE_BIN`(홈 기준 상대경로 가능).

### 녹음기에서 받기 (`ingest`)

녹음기의 새 녹음을 보관 폴더로 복사하고(sha1 확인), 원하면 이어서 전사하고, 전사가 끝난 것만 녹음기 안의 처리완료 폴더로 옮긴다. 이 명령은 사람이 부른다. 자동으로 돌리려면 아래 `ingest-service`.

```sh
rec2md ingest E:\RECORDER D:\recordings --dry-run                      # 받을 것·옮길 것만 보기
rec2md ingest E:\RECORDER D:\recordings --batch -- --remote studio     # 받고 → batch로 전사 (`--` 뒤는 batch 옵션)
rec2md ingest E:\RECORDER D:\recordings --move-processed E:\처리완료   # 전사 done + sha1 일치만 녹음기 안에서 옮김(연번 떼고 주제 이름으로)
```

- 녹음기는 파일을 정리하면 번호를 되감아 **같은 이름의 다른 녹음**을 만든다. 그래서 녹음은 지문(크기 + sha1)으로 구분하고(`<보관 폴더>/.rec2md-ingest.json`), 보관 폴더에 같은 이름이 있으면 덮어쓰지 않고 `-2` 같은 접미사를 붙인다.
- 녹음기는 느리다(USB 약 0.5MB/s). 이미 받았는지는 크기와 앞뒤 64KB로 보고, 새 파일은 한 번만 읽어 `.part`에 쓴 뒤 보관본 sha1이 같을 때만 이름을 바꾼다.
- `--move-processed`는 녹음기와 같은 디스크의 폴더만 받는다(이름 바꾸기). 옵션이 없으면 녹음기에는 아무것도 쓰지 않는다. 지우는 기능은 없다.
- 처리완료로 옮길 때 `RECnnnnn` 연번을 뗀다. 녹음기를 떠나면 연번은 의미가 없기 때문이다. `rec2md index`에서 승인된 이름 `20991115_주제-REC00012`(또는 `index rename` 결과)가 `REC_20991115_주제.MP3`가 되고, 날짜 자리의 x 표기(`209911xx`)는 그대로 둔다. 승인 이름이 없으면 원래 이름으로 옮기고 "주제 이름 없음"이라고 알린다. 같은 이름이 있으면 덮어쓰지 않고 `_2`, `_3`을 붙인다. `--dry-run`에 새 이름이 나오고, 이름을 그대로 두려면 `--keep-names`. 옮긴 기록(원래 경로 → 새 경로)은 매니페스트의 `moves`에 남는다.

### 녹음기 자동 수집 (`ingest-service`, Windows)

녹음기를 꽂아 두면 Windows 작업 스케줄러가 5분마다 확인해, 새 녹음이 있으면 받고(위 `ingest`와 같음) 전사한 뒤 슬랙 DM으로 알린다. 이름 승인과 녹음기 정리(`--move-processed`)는 하지 않는다. 사람이 확인한 뒤 한다.

```sh
rec2md ingest-service install --recorder E:\RECORDER --archive D:\recordings --dry-run   # 설정·작업 XML만 보기
rec2md ingest-service install --recorder E:\RECORDER --archive D:\recordings             # 저장 + 작업 'rec2md-ingest' 등록
rec2md ingest-service status                                                             # 작업·녹음기·잠금·마지막 요약
rec2md ingest-service run --console --force                                              # 지금 한 번(화면에 로그)
rec2md ingest-service uninstall                                                          # 작업 해제(설정·보관본은 둠)
```

- 녹음기가 없으면 바로 끝난다. 녹음 폴더 목록(이름·크기)이 지난번 성공 때와 같으면 녹음기를 다시 읽지 않는다. 실패가 있었으면 60분마다 다시 시도한다.
- 보관 폴더의 `.rec2md-ingest.lock`으로 겹쳐 돌지 않는다. 수동 `rec2md ingest`도 같은 잠금을 쓴다.
- 전사는 기본 `--remote studio`(`--remote none`이면 이 PC). 알림은 기본 `--notify ssh-remind:studio`로, studio의 Hermes 리마인더(hermes-slackbot `scripts/remind.py`)가 1분 뒤 DM을 보낸다. 이 PC에 Hermes 슬랙 봇이 있으면 `--notify jaix`, 알림 없이 쓰려면 `none`.
- 알림에는 건수와 실패한 파일 이름, 요약 파일 경로만 담는다. 녹취 본문과 녹음 파일은 보내지 않는다.
- 요약 파일 `<보관>/_transcripts/ingest-report.json`: 파일별 sha1·길이·전사 상태와 경로·index 제안·실패·디스크 남은 공간. 다른 도구(예: Hermes)가 다음 단계를 이어받는 연결 지점이다. 로그는 `<보관>/_service/`.
- 보관 디스크 남은 공간이 `--warn-free-gb`(기본 100)보다 적으면 알림에 경고를 붙인다.
- 이름이 승인된 녹음은 다음 주기에 녹음기 처리완료(`--processed-dir`, 기본 녹음기 폴더의 부모\처리완료)로 자동으로 옮긴다. 규칙은 `ingest --move-processed`와 같고(같은 디스크 이름 바꾸기, sha1·전사 done 확인, 지우기 없음, `REC_<날짜>_<주제>`), 승인되지 않은 녹음은 옮기지 않는다. 끄려면 `install --no-auto-move`.
- 이름 판단은 이 명령이 하지 않는다. studio의 에이전트나 사람이 `rec2md placement decide`로 판단 파일을 `<보관>/_transcripts/_decisions/`에 넣으면 다음 주기에 색인에 반영한다(index set + approve).

### 이름 정하기·폴더에 넣기 (`placement`, studio의 에이전트용)

전사된 녹취를 에이전트(Hermes 슬랙 봇)가 읽고 날짜·주제를 판단한다. 확실하면 이름을 승인하고 전사본을 폴더에 넣은 뒤 사후 보고하고, 애매하면 슬랙 DM으로 보기 2〜3개를 묻는다. 절차는 `.claude/skills/rec2md-placement/SKILL.md`에 있다.

```sh
rec2md placement init --host archive-pc --archive D:/recordings      # 설정 + 규칙 파일 틀
rec2md placement watch                                              # 판단할 녹취·답 기다리는 질문
rec2md placement show REC00001.MP3                                  # 전사본을 가져와 경로·날짜 단서·규칙
rec2md placement decide REC00001.MP3 --date 2099-01-15 --precision day --confidence high \
  --evidence "날짜+요일 일치 13:46" --topic "가상과제 착수회의" --attendees 내부회의 --approve --folder ~/Drive/녹취/가상과제
rec2md placement ask REC00001.MP3 --question "언제 무슨 회의인가요?" --option "…" --option "…"
```

- 보관 PC에서는 명령을 부르지 않는다. scp로 읽고 판단은 파일로 넣는다(한글 인자가 Windows ssh에서 깨지지 않게).
- 에이전트(`--by hermes`) 승인은 날짜 확신도 high·정밀도 day일 때만이고, 폴더는 규칙 파일(`~/.config/rec2md/placement-rules.md`)의 '넣어도 되는 곳' 아래만이다. 사용자 답(`--by user`)은 그 제한이 없다.
- 넣는 것은 전사본(`<날짜>_<주제>.md`)과 녹음 파일(`REC_<날짜>_<주제>.MP3`)이다. 녹음 파일은 보관본을 scp로 가져와 보관 매니페스트의 크기·sha1과 맞을 때만 넣는다. 둘 다 덮어쓰지 않고(`_2`), 녹음 파일을 빼려면 `init --no-media`(설정 `copy_media`) 또는 `decide --no-media`. 슬랙에는 본문도 녹음 파일도 보내지 않는다.
- 규칙 파일은 `init --rules <경로>`로 구글 드라이브에 둘 수 있다(휴대폰에서 고치기).

### 맥락 보정 (회의 시리즈 용어집)

같은 회의가 반복되면 시리즈를 만들어 용어·참석자·오인식 교정을 쌓는다. 전사 때 Whisper에 맥락으로 넘기고, 고칠 후보를 `<이름>.corrections.json`으로 뽑는다(자동으로 고치지는 않는다).

```sh
rec2md series init 정례회의 --from-clova 지난회차.txt        # 클로바노트 txt에서 참석자 가져오기
rec2md series add 정례회의 --term "정답 표기" --fix "오인식 => 정답" --attendee "홍길동=소속" --doc 자료.pdf
rec2md series show 정례회의 --prompt                          # 전사에 넘길 맥락 확인
rec2md meeting.m4a --series 정례회의 --context 안건.hwpx      # 이번 회의 자료도 함께
rec2md series candidates 정례회의 meeting.segments.json       # 이미 전사한 것에서 후보만
```

시리즈는 `~/.config/rec2md/series/<이름>/`에 저장된다(개인 데이터, 레포 밖).

### 화자 실명 (목소리 DB)

화자분리를 켜고 전사하면 `<이름>.voices.npz`(화자별 목소리 임베딩)가 함께 생긴다. 녹취록을 확인한 뒤 화자를 등록해 두면, 다음 전사부터 같은 사람에게 실명이 자동으로 붙는다(`홍길동(화자3)`, 불확실하면 `홍길동?(화자3)`).

```sh
rec2md voices enroll meeting.segments.json --map "화자1=홍길동,화자3=김철수"   # 발화 30초 미만 화자는 거절
rec2md voices enroll meeting.segments.json --from-names   # 검토 화면에서 사용자가 지정한 이름을 등록
rec2md voices name meeting.segments.json --map "화자1=홍길동"   # 확인한 이름을 녹취에 기록(검토 화면과 같은 source "user")
rec2md voices list | rename <옛 이름> <새 이름> | forget <이름>
rec2md voices match old.segments.json                     # 예전에 전사한 것에 다시 이름 붙이기
rec2md meeting.m4a --no-voices                            # 자동 태깅 끄기
```

- 사람마다 녹취별 임베딩을 여러 개 저장하고 가장 비슷한 것으로 매칭한다. 한 녹취에서 한 사람은 한 화자에만 붙는다.
- 임계값(0.75) 미만이면 이름을 붙이지 않는다. 틀린 이름이 이름 없음보다 해롭기 때문이다. 근거는 `docs/PLAN.md` "화자 목소리 DB 평가".
- 등록할 때 화자 안에서 목소리가 크게 다른 구간은 빼고 등록하며, 많이 섞였으면 그 구간 시각과 함께 경고한다.
- 이미 등록된 사람인데 기존 목소리와 닮지 않으면 등록을 거절한다(이름을 잘못 줬을 가능성). 원거리 녹음처럼 확실할 때만 `--force`. 다른 사람과 점수가 비슷하면 `이름?`로 표시한다.
- DB는 `~/.config/rec2md/voices/voices.db`(권한 600)다. 목소리 임베딩은 생체정보이므로 옮기거나 공유하지 않는다.

### 회의록

에이전트(스킬)가 녹취록을 읽고 `<이름>.minutes.json`을 쓴다. 스키마는 [`docs/minutes-schema.md`](docs/minutes-schema.md). 그다음:

```sh
rec2md render --list-templates
rec2md render meeting.minutes.json --template kr-standard --format md,html --export pdf,png
rec2md render meeting.minutes.json --template ji --format hwpx,docx
```

- 결과는 JSON 옆에 `meeting.md`, `meeting.html`, `meeting.hwpx`, `meeting.pdf`, `meeting.p1.png`(쪽마다)… `--out`으로 폴더를 바꾼다.
- html 없이 docx·hwpx를 같이 pdf·png로 내보내면 `meeting.docx.pdf`, `meeting.hwpx.p1.png`처럼 형식별로 나뉜다.

#### 내 양식·회사 양식 쓰기

양식은 폴더 하나다. `~/.config/rec2md/templates/<이름>/`에 두면 내장 양식보다 먼저 쓰인다.

```
~/.config/rec2md/templates/
  ji/
    form.hwpx          # 회사 회의록 원본. 내장 ji의 필드 매핑으로 채운다
  mylab/
    template.toml      # 필드 → 칸 매핑, 회의내용 서식
    form.docx          # (선택) 형식별 원본: form.hwpx, form.docx, page.html.j2, page.md.j2
```

- **회사 원본 파일은 레포에 넣지 않는다.** 내장 `ji`처럼 매핑은 레포에 있고 원본만 사용자 폴더에 두면, 매핑은 그대로 쓰면서 원본만 바꿔 끼운다. 원본이 없으면 내장 골격으로 만든다.
- `template.toml`을 두면 그 양식은 사용자 것 하나만 읽는다(내장과 섞지 않음). 원본 파일은 사용자 폴더 → 내장 순으로 파일마다 찾는다.
- 칸 이름(`label`), 원본에서 찾을 칸 글자(`anchor`, 공백 무시), 값 칸 위치(`where = "right"|"below"`), 한 줄에 나란히 둘 칸(`row`) 등 스키마는 [`docs/templates.md`](docs/templates.md).

### 회의 메모 보정

회의 중에 타이핑한 메모(md·txt·docx·hwpx)가 있으면 녹취와 맞춰 본다.

```sh
rec2md notes meeting.segments.json 메모.docx [--series 정례회의] [--to-series 정례회의]
```

- `meeting.notes-align.json`: 메모 문단마다 녹취 근거 후보 구간, 녹취에 없는 숫자·인명·용어, 메모가 다루지 않은 녹취 구간. 키워드·숫자(단위 포함)·인명 겹침으로 찾는다.
- 무엇이 틀렸는지 판단하고 보정본(`메모.보정.md`, 바꾼 줄마다 `[타임스탬프]` 근거)을 쓰는 것은 스킬의 에이전트가 한다. 원본 메모는 그대로 둔다.
- `--to-series`는 메모를 시리즈 자료로 넣어 다음 전사의 용어 후보로 쓴다.

### 검토 화면 (클릭 재생, 화자·문장 고치기, 판정)

```sh
rec2md review meeting.segments.json [--audio meeting.m4a] [--series 정례회의]   # 브라우저가 열린다. Ctrl-C로 끝냄
rec2md review meeting.segments.json --at 01:46:47 [--play]          # 그 시각의 문장으로 바로 연다(주소 #t=초로도)
rec2md review meeting.segments.json --summarize-cmd "codex exec"  # 요약 버튼에 쓸 명령 바꾸기(기본 claude -p)
rec2md review --queue meeting.cases.json                       # 판정 모드
```

![검토 화면 (합성 데이터)](docs/img/review.png)

- 127.0.0.1에만 뜨고 페이지·스크립트는 모두 내장이다. 외부로 나가는 것은 아래 "요약 만들기"를 눌렀을 때뿐이다. 다른 웹페이지가 이 서버를 부르지 못하게 호스트 이름이 127.0.0.1·localhost인 요청(Host·Origin, 포트는 무관해서 `ssh -L`로 다른 머신에서 열어도 됨)과 JSON 요청만 받는다.
- 문장을 누르면 그 시점부터 재생. 아래 재생 바: 배속, ±5초, Space 재생/정지, ←/→ 5초, ↑/↓ 이전·다음 문장. 스크롤해서 재생 위치를 벗어나면 "재생 위치로 이동".
- 화자 이름을 누르면 "화자 변경": 기존 화자 고르기 또는 이름 입력, 범위 **이 구간만 / 이 구간부터 / 전체**. 범위마다 바뀔 구간 수와 시간을 미리 보여 준다. 범위를 넓게 바꾸면 "이 화자 구간 훑어보기"로 그 화자 구간만 차례로 들어 보고 섞인 사람을 바로잡는다. ⌘Z 되돌리기.
- `편집`을 켜면 문장을 눌러 바로 고친다(Enter 저장, Esc 취소). 고친 문장에는 "수정됨"이 붙고, 그 문장의 단어 시각·낮은 확률 표시는 버린다.
- `복사`: 지금 상태(정한 화자 이름 반영)의 전체 녹취록을 클로바 txt 형식으로 클립보드에 넣는다.
- 오른쪽 패널(좁은 화면에서는 `요약·메모` 버튼): `요약` 탭은 같은 폴더의 `meeting.요약.md`, `meeting.녹취록.md`, `meeting*.요약.md` 중 첫 것을 읽기 전용으로 보여 주고, 안의 `MM:SS`를 누르면 그 시점을 재생한다.
  - **요약 만들기 / 다시 만들기**: 지금 화면 상태(정한 화자 이름·고친 문장)의 녹취를 요약 명령에 넘겨 `meeting.요약.md`를 만든다. 몇십 초〜몇 분 걸리고, 그동안 화면은 계속 쓸 수 있다. 다시 만들면 직전 요약을 `meeting.요약.prev.md`로 하나 남긴다. 에이전트가 쓴 `meeting.녹취록.md`는 건드리지 않는다. 요약을 만든 뒤 화자·문장을 고치면 "요약이 편집보다 오래됨"이 붙는다.
  - **녹취 원문이 요약 명령으로 전송된다.** 기본 명령 `claude -p`는 이 맥에 로그인된 Claude Code(구독)로 클라우드에서 돈다. 클라우드로 보내면 안 되는 녹취는 누르지 않거나 로컬 명령으로 바꾼다.
  - 명령 고르기: `--summarize-cmd` → 환경변수 `REC2MD_SUMMARIZE_CMD`(`~/.config/rec2md/.env`에 적으면 늘 쓴다) → `claude -p`. 계약은 **프롬프트를 stdin으로 받아 요약 Markdown을 stdout으로 내는 명령**이면 된다(`codex exec`, 로컬 LLM 래퍼 등). 로컬 모델을 꽂으려면 그런 스크립트 하나를 만들어 지정한다. 명령이 PATH에 없으면 버튼이 꺼지고 툴팁에 이유가 뜬다. 명령은 빈 임시 폴더에서 돌린다(지금 폴더의 프로젝트 지침을 끌어오지 않게).
  - 요약 지침(개요 / 주요 논의 / 결정사항 / 할 일, 회의 구간, `[?]`)은 스킬과 같은 것을 쓴다: `rec2md review --print-guide`. `메모` 탭은 쓰는 대로 `meeting.memo.md`에 저장된다(`rec2md notes`의 메모로 쓸 수 있다). 다른 편집기에서 메모 파일을 고쳤으면 덮어쓰지 않고 알린다.
- 위쪽 키워드 칩: `meeting.corrections.json`의 고칠 후보(점선, 제안 표기는 툴팁)와 시리즈 용어집(`--series`, 없으면 corrections.json의 시리즈) 중 녹취에 나오는 것. 누르면 그 구간을 강조하고 첫 위치로 가며, 다시 누를 때마다 다음 구간으로 간다. Esc로 끈다.
- 바꿀 때마다 저장된다: `meeting.segments.json`·`raw.md` 갱신, 원본은 처음 한 번 `meeting.segments.orig.json`, 편집 로그는 `meeting.edits.json`(화자 변경은 범위 포함, 문장 편집은 `set_text`와 고치기 전·후 문장). 사람이 정한 이름은 `{"name", "source": "user"}`라 `rec2md voices enroll --from-names`의 입력이 된다.
- 판정 모드: 사례 구간을 앞뒤 1초 붙여 재생, 숫자 키로 답(0 모르겠음), R 다시 듣기. 답은 바로 `meeting.answers.json`에 저장되고 다시 열면 이어서 한다.

## 스킬 (Claude Code·Codex)

`.claude/skills/rec2md/SKILL.md`. "녹취록 만들어줘", "회의록 정리", "○○ 양식 회의록" 같은 요청에 쓰인다.

1. `rec2md`로 전사
2. raw.md를 정리해 `<이름>.녹취록.md`(요약 + 화자 실명 정리). `corrections.json`이 있으면 그 후보만 고친다
3. 양식 회의록이 필요하면 `minutes.json`을 쓰고 `rec2md render`
4. 회의 메모가 있으면 `rec2md notes`로 정렬하고 메모 보정본을 쓴다

## 개인정보

녹취, 전사 결과, `minutes.json`, 렌더한 회의록, 메모 정렬·보정본, 편집 로그·판정 답, 시리즈 용어집, 목소리 DB는 모두 개인 데이터다. 레포는 퍼블릭이므로 커밋하지 않는다(`.gitignore`가 주요 파일을 막는다). 테스트는 합성 데이터만 쓴다.

## 라이선스

[MIT](LICENSE). 내려받아 쓰는 모델(Whisper, pyannote `speaker-diarization-community-1`)과 클라우드 엔진은 각자의 라이선스·약관을 따른다.
