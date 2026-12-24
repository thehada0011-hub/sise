#!/bin/bash
# AWS 서버에서 정해진 시각에 도는 수집. 코드를 최신으로 맞추고 최근 사흘을 받아 앱 화면까지 올린다.
# 시각은 sise.timer, 기록은 logs/collect.log 와 journalctl -u sise
set -u
cd "$(dirname "$0")/.."
exec 9>/tmp/sise.lock
flock -n 9 || { echo "이미 수집 중"; exit 0; }
git pull -q --rebase || echo "코드 갱신 실패: 지금 있는 코드로 계속합니다"
python3 collector.py --days 3 --no-excel --keep-days 70
