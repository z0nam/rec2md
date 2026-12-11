"""Hermes 예약 작업의 모니터 스크립트: `rec2md placement watch`의 출력을 그대로 낸다.

출력이 지난번과 같으면 Hermes가 에이전트를 깨우지 않는다(`hermes cron create --monitor-script`).
그래서 출력에는 시각처럼 매번 바뀌는 값을 넣지 않는다. 비대화형이라 PATH에 ~/.local/bin이 없을 수 있어 경로로 부른다.
설치: ~/.hermes/scripts/rec2md/placement-watch.py 에 이 파일을 runpy로 부르는 래퍼를 둔다(Hermes는 scripts 폴더 밖을
가리키는 심링크를 거부한다. .claude/skills/rec2md-placement/SKILL.md 참조).
"""

import os
import shutil
import subprocess
import sys

exe = shutil.which("rec2md") or os.path.expanduser("~/.local/bin/rec2md")
r = subprocess.run([exe, "placement", "watch"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                   timeout=300)
sys.stdout.write(r.stdout)
