#!/bin/bash
# AWS 서버에서 정해진 시각에 도는 수집. 코드를 최신으로 맞추고 시세를 받아 앱 화면까지 올린다.
# 07시·17시는 최근 사흘(정산 자료·빠진 날 채우기), 낮(09·11·13시)은 요청을 아끼려고 오늘 것만 받는다.
# 시각은 sise.timer, 기록은 logs/collect.log 와 journalctl -u sise
set -u
cd "$(dirname "$0")/.."
exec 9>/tmp/sise.lock
flock -n 9 || { echo "이미 수집 중"; exit 0; }
git pull -q --rebase || echo "코드 갱신 실패: 지금 있는 코드로 계속합니다"
H=$(TZ=Asia/Seoul date +%-H)
if [ "$H" -ge 8 ] && [ "$H" -lt 17 ]; then DAYS=1; else DAYS=3; fi
python3 collector.py --days "$DAYS" --no-excel --keep-days 70
# 앱 화면이 배포될 시간(3분)을 준 뒤 즐겨찾기 시세 알림을 보낸다(아침 9시·저녁 17시 한 번씩, 시각은 push.py가 가린다). 키 파일이 없으면 건너뛴다.
# 아래 지난 시세 받기는 한 시간 넘게 걸리기도 해서 알림을 먼저 보낸다
if [ "$H" -ge 9 ]; then sleep 180; python3 server/push.py; fi
# 2년 그래프용 지난 시세를 하루 한도(10,000번) 안에서 조금씩 받는다
python3 history.py --max-requests 1400
