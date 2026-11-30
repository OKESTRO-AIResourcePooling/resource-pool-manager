#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
# 시험항목 1. Pool 전체 자원 활용률
#   자원 풀로 묶은 GPU·NPU(시험용 서버 1-2·1-3)에 MLPerf Inference 벤치마크 워크로드를 제출하고, 수행 중 장치별 사용률을 1초 간격으로 모아
#   Pool 전체 자원 활용률(질의 시작부터 마지막 샘플 처리 완료까지 전 장치 초당 사용률의 평균)을 계산·판정한다. 시험용 서버 1-1(자원 풀 관리 서버)에서 실행한다.
#
# 사용법
#   ./pool-util-test.sh setup        실행 환경 구성 (자원 풀 관리자 시작. 최초 1회)
#   ./pool-util-test.sh setup-node   AI반도체 노드(1-2·1-3)에서: 데이터셋·모델 준비, 노드 에이전트 시작 (최초 1회)
#   ./pool-util-test.sh check        자원 풀 AI반도체 목록·노드 상태, 벤치마크 데이터셋·레퍼런스 모델 확인
#   ./pool-util-test.sh run          벤치마크 워크로드 제출, 장치별 사용률 1초 간격 수집
#   ./pool-util-test.sh report       장치별 평균 사용률·Pool 전체 자원 활용률 계산 및 판정
#   ./pool-util-test.sh all          check → run → report 일괄 실행
#   ./pool-util-test.sh snapshot     지금 자원 풀 상태(JSON)
#   ./pool-util-test.sh clean        결과 파일 삭제 (실행 중인 작업이 있으면 중단)
set -euo pipefail

cd "$(dirname "$0")"
[ -f conf/env.local ] && . conf/env.local      # 로컬 설정 (있을 때만, 저장소에 넣지 않음)
PY=./.venv/bin/python
[ -x "$PY" ] || PY=python3

usage() { sed -n '9,16p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

setup() {
  "$PY" -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10 이상 필요"; print("Python", sys.version.split()[0])'
  ./okestro-pool restart
  echo "[setup] 완료. AI반도체 노드(1-2·1-3)에서는 ./pool-util-test.sh setup-node <노드 이름> 을 실행합니다"
}

# AI반도체 노드: MLPerf BERT 데이터셋·레퍼런스 모델 내려받기 → 샘플 전처리(seq 384) → 노드 에이전트 시작
setup_node() {
  local node="${1:-}"; [ -n "$node" ] || { echo "노드 이름이 필요합니다 (conf/pool.json 의 nodes[].name)"; exit 1; }
  if [ "${POOL_MODE:-}" != "rehearsal" ]; then
    python3 -m venv --system-site-packages .venv 2>/dev/null || true
    PY=./.venv/bin/python
    "$PY" -m okestro_pool.mlperf_bert prepare
  fi
  ./okestro-pool agent restart "$node"
  echo "[setup-node] $node 완료"
}

case "${1:-}" in
  setup)      setup ;;
  setup-node) setup_node "${2:-}" ;;
  check)      "$PY" -m pool_test check ;;
  run)        "$PY" -m pool_test run "${@:2}" ;;
  report)     "$PY" -m pool_test report ;;
  all)
    "$PY" -m pool_test check
    "$PY" -m pool_test run
    "$PY" -m pool_test report ;;
  snapshot)   "$PY" -m pool_test snapshot ;;
  clean)      "$PY" -m pool_test clean ;;
  *) usage ;;
esac
