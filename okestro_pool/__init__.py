# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""okestro_pool: AI반도체 자원 풀 관리자 (AI반도체 컴퓨팅 자원분해·풀링 플랫폼 구성 요소).

여러 서버의 AI반도체(GPU·NPU)를 하나의 자원 풀로 묶어 관리하는 제어 평면 구성 요소를 모은 패키지다.

  inventory     노드 등록·생존 신호 기반 자원 인벤토리, UP·SUSPECT·DOWN 장애 감지
  scheduler     CPU·메모리·가속기·RDMA·NUMA·PCIe 근접성 가중 스코어링 노드 선정
  atomic_alloc  다중 유닛 원자적 예약·전량 회수, 메모리 풀 회계
  dispatcher    자원 풀 디스패처: 처리량 비례 동적 분배와 꼬리 균형 (비교용 정적 균등 분할)
  simulate      디스패처 가상 시간 시뮬레이터
  manager       자원 풀 관리자 HTTP 서버 (AGPL-3.0)
  agent         노드 에이전트 HTTP 서버 (AGPL-3.0)
  config, devices, net, runners, worker, mlperf_bert   설정, 장치 사용률 읽기, HTTP 도우미, 장치별 작업 실행기, 벤치마크 데이터 준비
"""
VERSION = "2.0.0"
COMPONENT = "okestro-pool"
