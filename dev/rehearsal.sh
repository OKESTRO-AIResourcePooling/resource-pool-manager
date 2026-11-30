#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
# 시험항목 1 리허설: GPU·NPU 없이 이 PC에서 관리자와 노드 에이전트 2개(가상 장치, conf/rehearsal.json)를 띄워
# 실제 서버와 같은 프로그램·HTTP 통신으로 시험 절차를 점검한다. 가상 장치 값은 가정값이며 실제 장비 성능이 아니다.
#   dev/rehearsal.sh up        관리자·노드 에이전트(가상 장치) 시작
#   dev/rehearsal.sh down      종료
#   dev/rehearsal.sh full      up → 비교용 정적 균등 분할 실행(results/static-*.json) → check → run → report
set -euo pipefail
cd "$(dirname "$0")/.."
export POOL_MODE=rehearsal
case "${1:-}" in
  up)   ./okestro-pool restart; sleep 3 ;;
  down) ./okestro-pool stop ;;
  full)
    "$0" up
    ./pool-util-test.sh clean
    ./pool-util-test.sh run --policy static > /dev/null
    ./pool-util-test.sh report > /dev/null
    mv results/run.json results/static-run.json; mv results/report.json results/static-report.json
    echo "[비교] 정적 균등 분할: $(python3 -c 'import json;print(json.load(open("results/static-report.json"))["pool_util_pct"])')%"
    sleep 3                                  # 비교 실행의 마지막 1초 표본이 지나간 뒤 check
    for c in check run report; do echo "\$ ./pool-util-test.sh $c"; ./pool-util-test.sh $c; echo; done ;;
  *) sed -n '6,8p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
