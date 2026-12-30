# resource-pool-manager

여러 서버에 흩어진 AI반도체(GPU·NPU)와 메모리·RDMA 자원을 하나의 자원 풀로 묶어 관리하는 **자원 풀 관리자**입니다.
노드 인벤토리, 근접성 가중 스코어링 스케줄러, 다중 유닛 원자적 예약과 같은 제어 평면 라이브러리와,
이기종 AI반도체에 작업을 나눠 주고 장치 사용률을 모으는 자원 풀 관리자·노드 에이전트, 그리고 Pool 전체 자원 활용률 시험 도구로 이루어져 있습니다.

[![CI](https://github.com/OKESTRO-AIResourcePooling/resource-pool-manager/actions/workflows/ci.yml/badge.svg)](https://github.com/OKESTRO-AIResourcePooling/resource-pool-manager/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-LGPL--3.0-blue.svg)](COPYING.LESSER)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

## 과제에서의 자리

「AI반도체 컴퓨팅 자원분해 및 자원풀링 기술 개발」 과제에서 저지연·고대역폭 패브릭으로 연결된 서버들의 AI 연산 가속 자원을 자원 풀로 관리하는 제어 평면 부분입니다.
노드가 풀에 들어오고 나가는 것을 추적하고(인벤토리), 요청마다 알맞은 노드를 고르고(스케줄러), 여러 자원을 한 번에 확보하며(원자적 예약),
풀에 묶인 장치들이 쉬지 않도록 일을 나눠 줍니다(디스패처).

이 저장소는 과제 컨소시엄(주관 오케스트로 AGI와 참여기관)의 공동 연구개발 성과물입니다. 참여기관과 역할은 [조직 소개](https://github.com/OKESTRO-AIResourcePooling)에 정리되어 있습니다.

성능지표 1번 **Pool 전체 자원 활용률**(AI반도체 장치의 초당 사용시간의 평균, 1단계 목표 70% 이상)을 측정하는 공인시험 도구가 함께 들어 있습니다.

## 1. 자원 인벤토리 (`okestro_pool.inventory`)

노드 에이전트의 등록과 생존 신호(기본 1초 주기)를 받아 가용 자원을 유지하고 장애를 감지합니다.

- 노드 이름·주소·RDMA 포트의 해시로 안정 식별자를 주므로 다시 등록해도 같은 식별자가 유지됩니다.
- 놓친 생존 신호 수로 `UP → SUSPECT → DOWN`을 내리고, 생존 신호가 다시 오면 `UP`으로 올리며 모든 전이를 이벤트로 남깁니다.
- 전체 상태 조회(노드별 상태·총량·가용량·합계·상태별 노드 수), 자원 예약·반납, 데이터 평면 접속 정보(node_ip, rdma_port) 조회를 제공합니다.

```python
from okestro_pool.inventory import NodeRegistry

reg = NodeRegistry(heartbeat_sec=1.0, suspect_after=3, down_after=10)
n = reg.register("node-a", "192.0.2.11", 4791, {"cpu": 64, "mem_mib": 262144, "gpu": 4, "rdma_port": 2})
reg.heartbeat(n.node_id, free={"gpu": 3})
reg.sweep()                      # 놓친 생존 신호 수로 상태 전이, 바뀐 노드 목록
reg.status()["counts"]           # {"up": 1, "suspect": 0, "down": 0}
```

## 2. 근접성 가중 스코어링 스케줄러 (`okestro_pool.scheduler`)

후보 노드를 상태·CPU·메모리·가속기 수·RDMA 포트·필수 레이블로 거른 뒤, 항목별 점수의 가중합으로 순위를 매깁니다.

| 항목 | 점수 | 기본 가중치 |
|---|---|---|
| `cpu`, `mem` | 할당 후 남는 비율 (균형 배치) | 1.0, 1.0 |
| `accel` | 가속기 요청은 노드를 꽉 채울수록 높음 (단편화 감소) | 2.0 |
| `rdma` | RDMA 포트 여유 | 1.5 |
| `numa` | 가속기와 NIC가 같은 NUMA 노드 | 1.5 |
| `pcie` | 가속기와 NIC가 같은 PCIe 루트 컴플렉스 | 1.0 |
| `affinity` | 같은 테넌트의 기존 할당 노드 | 0.5 |
| `spread` | 실행 중 할당이 적은 노드 | 0.5 |

결과에는 항목별 점수 분해와 탈락 사유가 들어 있어 선정 근거를 설명할 수 있습니다. 동점은 노드 식별자 순으로 정합니다.

```python
from okestro_pool.scheduler import PlacementRequest, WeightedScheduler, node_view

views = [node_view(info, topology={"numa_local_accel_nic": True}) for info in reg.nodes.values()]
best = WeightedScheduler({"affinity": 1.0}).select(views, PlacementRequest("tenant-a", accel=2, rdma=True))
best.node_id, best.score, best.breakdown
```

## 3. 다중 유닛 원자적 예약 (`okestro_pool.atomic_alloc`)

메모리 영역·가속기·RDMA 포트처럼 여러 유닛을 함께 요구하는 요청을 전부 확보하거나 하나도 확보하지 않습니다(all-or-nothing).

- 유닛 하나라도 부족하면 이미 잡은 유닛을 역순으로 되돌리고 실패를 감사 기록에 남깁니다.
- 멱등 키가 같은 재전송은 기존 예약을 돌려주고, 다른 소유자의 해제와 해제된 식별자의 재사용은 거부합니다.
- 메모리 풀은 정렬 단위로 올린 크기를 first-fit으로 놓고 원격 주소와 접근 키(rkey)를 발급합니다.
- 한 요청에 메모리 유닛을 여러 개 넣으면 서로 겹치지 않는 영역을 각각 할당하고, 해제할 때 함께 반납한다. 빈 요청과 0 이하의 요구량은 `ValueError`로 거부한다.
- `accounting()`은 유닛별 총량·가용·예약 합과 메모리 사용량을 대조해 누수를 찾습니다.

```python
from okestro_pool.atomic_alloc import AllocationManager, MemoryPool, UnitRequest

am = AllocationManager(MemoryPool(1 << 30), {"gpu": 2, "rdma_port": 1})
r = am.reserve("tenant-a", "req-001", [UnitRequest("mem", 64 << 20), UnitRequest("gpu", 1), UnitRequest("rdma_port", 1)])
am.access(r.alloc_id)            # {"alloc_id": ..., "regions": [{"remote_addr": ..., "rkey": ...}]}
am.release(r.alloc_id, "tenant-a")
am.accounting()["leaks"]         # {}
```

## 4. 자원 풀 관리자와 디스패처 (`okestro_pool.manager`, `agent`, `dispatcher`)

| 구성 요소 | 위치 | 역할 |
|---|---|---|
| 자원 풀 관리자 (:9111) | 자원 풀 관리 서버 | 노드 에이전트에서 장치별 1초 사용률 표본을 모으고, 작업을 받아 디스패처로 나눠 주며, 측정 구간의 풀 활용률을 집계 |
| 노드 에이전트 (:9112) | AI반도체 노드 | 장치 사용률을 정각 초마다 표본으로 쌓고, 관리자 요청으로 장치별 작업 실행기를 띄움 |
| 작업 실행기 | AI반도체 노드 | 관리자에게서 샘플 범위(청크)를 받아 장치에서 처리하고 다음 청크를 받아 감 |

장치 사용률은 NVIDIA GPU는 `nvidia-smi` 1초 연속 출력(직전 표본 구간 중 커널 실행 시간 비율)으로, 벤더 도구로 읽을 수 없는 장치는 실행기가 기록한 장치 연산 시간으로 계산합니다.

**자원 풀 디스패처** (`dispatcher.PoolDispatcher`)는 Offline 질의의 샘플을 이기종 장치에 나눠 줍니다.

1. **pull 방식**: 장치의 실행기가 청크를 끝내면 바로 다음 청크를 받아 갑니다. 빠른 장치가 일을 더 많이 가져가므로 기다리는 장치가 없습니다.
2. **처리량 비례 청크**: 청크 = 남은 샘플 × (장치 처리량 ÷ 풀 전체 처리량) ÷ g. 처리량은 청크마다 실측해 지수 이동 평균으로 갱신하고, 첫 청크(배치 2개)는 처리량을 재는 데 씁니다. 청크 하나는 `max_chunk_s`초 분량을 넘지 않습니다.
3. **꼬리 균형**: 남은 일이 풀 전체 처리량의 `tail_s`초 분량 이하가 되면 모든 장치가 같은 시각 T\*에 끝나도록 나눕니다. Σ r<sub>d</sub>·max(0, T\* − b<sub>d</sub>) = 남은 샘플 (b<sub>d</sub>는 장치가 지금 하는 청크의 예상 종료 시각).

비교용 `StaticDispatcher`는 처음에 샘플을 장치 수로 똑같이 나눠 고정 배정합니다. 두 방식 모두 난수 없이 같은 입력에 같은 결과를 냅니다.

관리자는 설정의 노드를 노드 인벤토리에 등록하고, 에이전트 수집 응답을 생존 신호로 삼아 노드 상태(UP·SUSPECT·DOWN)를 추적합니다.

| 관리자 API (:9111) | 내용 |
|---|---|
| `GET /api/health` | 구성 요소·버전, 에이전트 연결 상태, 상태별 노드 수, 실행 중 작업 |
| `GET /api/pool` | 노드·장치 목록과 현재 사용률, 노드별 데이터셋·모델 준비 상태, 벤치마크·디스패처 설정 |
| `GET /api/inventory` | 노드 인벤토리: 노드별 상태·자원 수·생존 신호 수, 상태별 노드 수, 최근 상태 전이 |
| `GET /api/samples?since=N` | 장치별 1초 사용률 표본 (순번 N 이후) |
| `GET /api/runs`, `/api/runs/<id>` | 작업 목록, 작업 상태·청크 배정 기록·장치별 처리량 |
| `GET /api/runs/<id>/aggregate` | 측정 구간의 풀 활용률 집계 (1초 구간 수, 누락 표본, 장치별 평균) |
| `GET /metrics` | Prometheus 형식 장치 사용률·풀 활용률 |
| `POST /api/runs` | 작업 제출 `{"policy": "pool" \| "static", "repeats": N}` (한 번에 하나) |
| `POST /api/runs/<id>/{ready,next,fail,abort}` | 실행기의 적재 완료·청크 요청과 완료 보고·실패, 시험 도구의 중단 |

| 노드 에이전트 API (:9112) | 내용 |
|---|---|
| `GET /api/health`, `/api/devices` | 노드·장치 상태, 장치별 최근 사용률 |
| `GET /api/samples?since=N` | 장치별 1초 표본 |
| `GET /api/prereq` | 데이터셋·레퍼런스 모델·장치 런타임 준비 상태 |
| `GET /metrics` | Prometheus 형식 장치 사용률 |
| `POST /api/workers`, `/api/workers/stop` | 장치별 작업 실행기 시작·정지 |
| `POST /api/busy` | 실행기 프로세스가 보내는 장치 연산 시간 기록 |

```bash
./okestro-pool start                          # 자원 풀 관리 서버: 관리자 시작
./okestro-pool agent start pool-gpu-01        # AI반도체 노드: 노드 에이전트 시작 (노드 이름은 conf/pool.json)
```

## 5. 공인시험 재현 도구: 시험항목 1 Pool 전체 자원 활용률

시험 도구(`pool-util-test.sh`, `pool_test`)는 관리자에 벤치마크 작업을 제출하고, 관리자가 모은 장치별 1초 사용률 원자료를 받아 **스스로 다시 계산**해 판정합니다.
장치에 일을 어떻게 나눌지는 정하지 않으며, 제품(관리자) 집계값과 시험 도구의 재계산 값이 같은지도 확인합니다.

| 항목 | 내용 |
|---|---|
| 벤치마크 | MLPerf Inference language/bert 레퍼런스 BERT-Large (SQuAD v1.1, max_seq_len 384, doc_stride 128, max_query_len 64), Offline 시나리오처럼 질의 하나에 샘플을 한꺼번에 줌. 질의 크기 = 샘플 집합 10,833개 × 10회, 배치 64 |
| 장치 1초 사용률 | 직전 1초 동안 장치가 연산한 시간의 비율(%). 표본 t는 (t−1, t] 구간의 값 |
| 측정 구간 | 벤치마크 질의 시작(모든 장치에 레퍼런스 모델 적재 완료) ~ 마지막 샘플 처리 완료. 모델 적재는 MLPerf LoadGen과 같이 측정 구간 밖이며, 적재를 포함한 값은 참고로 따로 출력 |
| 1초 구간 | 측정 구간과 겹치는 1초 구간을 모두 포함 (첫·마지막 1초에 구간 밖 시간이 섞여도 빼지 않으므로 보수적) |
| Pool 전체 자원 활용률 | Σ(장치별 1초 사용률) ÷ (장치 수 × 1초 구간 수). 빠진 표본은 0%로 계산 |
| 판정 | 70% 이상이면 충족 (`conf/pool.json`의 `measure.criterion_pct`) |

자원 풀 관리 서버에서:

```bash
./pool-util-test.sh setup          # 최초 1회: 자원 풀 관리자 시작
./pool-util-test.sh check          # 노드·AI반도체 구성, 사용률 수집, 데이터셋·모델 준비, 노드 시각 차이(100ms 이하) 확인
./pool-util-test.sh run            # 벤치마크 제출, 장치별 사용률 1초 간격 수집 (results/run.json)
./pool-util-test.sh report         # 장치별 평균 사용률, Pool 전체 자원 활용률, 판정 (results/report.json)
```

AI반도체 노드에서 최초 1회:

```bash
pip install -e ".[gpu]"                        # GPU 노드 실행기: numpy, PyTorch(CUDA), transformers
./pool-util-test.sh setup-node pool-gpu-01     # 데이터셋·레퍼런스 모델 준비(~/AI-Pooling/mlperf-bert), 노드 에이전트 시작
```

- 관리자·노드 에이전트·시험 도구는 표준 라이브러리만 씁니다. 포트는 관리자 9111, 노드 에이전트 9112입니다.
- 노드 사이 시각은 chrony 등으로 맞춥니다. `check`가 노드별 시각 차이를 재고 100ms를 넘으면 준비 안 됨으로 표시합니다.
- `run --policy static`은 비교용(정적 균등 분할)이며 시험 절차에는 쓰지 않습니다.

### 리허설 (GPU·NPU 없이)

`dev/rehearsal.sh`가 이 PC에 관리자와 노드 에이전트 2개를 띄웁니다. 에이전트는 가상 장치(`conf/rehearsal.json`의 가정값)를 쓰며,
관리자·디스패처·수집기·시험 도구는 실제 서버와 같은 프로그램·HTTP 통신으로 동작합니다. 출력과 결과 파일에는 리허설 표시(`simulated: true`)가 붙습니다.

```bash
dev/rehearsal.sh full      # 관리자·에이전트 시작 → 비교용 정적 분할 실행 → check → run → report
dev/rehearsal.sh down
```

리허설 1회 실행 예(가상 장치 4개, 108,330개 샘플)는 다음과 같습니다. **가정값으로 만든 리허설 수치이며 실제 장비 성능이 아닙니다.**

| 분배 방식 | 질의 실행 시간 | 1초 구간 | Pool 전체 자원 활용률 |
|---|---|---|---|
| 자원 풀 디스패처 (`pool`) | 58.4초 | 59 | 87.3% |
| 정적 균등 분할 (`static`, 비교용) | 86.1초 | 87 | 63.3% |

정적 분할에서는 빠른 장치가 몫을 먼저 끝내고 느린 장치를 기다리는 동안 놀게 되어 활용률이 떨어집니다.

### 실제 서버에서 확인할 것

| 항목 | 내용 |
|---|---|
| 노드 주소·장치 번호 | `conf/pool.json`의 노드 이름·주소·포트·GPU index를 실제 서버에 맞춥니다 |
| nvidia-smi | GPU 노드에서 `nvidia-smi --query-gpu=timestamp,index,uuid,name,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits -lms 1000`이 1초마다 줄을 내는지 |
| NPU 사용률 | 벤더 도구로 NPU 사용률을 1초 간격으로 읽을 수 있으면 `sampling.furiosa_smi`에 명령·정규식을 넣고 장치 `source`를 `furiosa-smi`로 바꿉니다. 못 읽으면 실행기 연산 시간 기록(`worker`)을 씁니다 |
| NPU 실행기 | NPU에서 BERT-Large(SQuAD, seq 384)를 돌리는 SDK 명령을 `workload.furiosa_command`에 넣습니다(`{start} {count} {batch} {data_dir} {index}` 자리표시자). 정하지 않으면 NPU 실행기가 시작하지 않습니다 |
| 데이터셋·모델 | `setup-node`가 받는 주소(`workload.sources`)가 MLPerf inference 저장소 language/bert의 경로와 같은지, 전처리 샘플 수가 10,833개인지(`check`가 확인) |
| 질의 크기 | 실측 처리량으로 측정 구간이 30초 이상 되도록 `workload.repeats`를 정합니다 |

## 6. 디스패처 시뮬레이터 (`okestro_pool.simulate`)

서버 없이 분배 방식별 Pool 전체 자원 활용률을 미리 계산합니다. 장치마다 처리량·배치 사이 호스트 쪽 시간 비율·처리 시간 흔들림을 주면,
리허설 가상 장치와 같은 규칙으로 배치를 처리하는 과정을 가상 시간으로 흉내 내며 실제 디스패처에서 청크를 받아 갑니다.
활용률은 시험 도구와 같은 정의(측정 구간과 겹치는 1초 구간, 전 장치 평균)로 계산합니다. 디스패처 설정(`dispatch`)을 바꾸기 전에 효과를 가늠하는 데 씁니다.

```bash
python -m okestro_pool.simulate                 # conf/pool.json 장치 + conf/rehearsal.json 가정값, pool·static 비교
python -m okestro_pool.simulate --repeats 2 --json
```

| 분배 방식 | 시뮬레이션 질의 시간 | Pool 전체 자원 활용률 (시뮬레이션) | 리허설 1회 실측 |
|---|---|---|---|
| `pool` | 54.2초 | 88.8% | 87.3% |
| `static` | 80.8초 | 64.8% | 63.3% |

시뮬레이션은 관리자·에이전트 사이 통신 시간과 표본 시각의 어긋남을 넣지 않으므로 리허설보다 1~2%p 높게 나옵니다. 두 수치 모두 가정값에서 나온 것이며 실제 장비 성능이 아닙니다.

## 모듈

| 모듈 | 내용 | 라이선스 |
|---|---|---|
| `okestro_pool.inventory` | 노드 등록·생존 신호, UP·SUSPECT·DOWN 상태 전이, 자원 예약·반납, 전체 상태 조회 | LGPL-3.0 |
| `okestro_pool.scheduler` | 근접성 가중 스코어링 노드 선정, 점수 분해·탈락 사유, 인벤토리 → 노드 요약(`node_view`) | LGPL-3.0 |
| `okestro_pool.atomic_alloc` | 다중 유닛 원자적 예약·역순 롤백, 멱등 키, 소유자 확인, first-fit 메모리 풀, 누수 검사 | LGPL-3.0 |
| `okestro_pool.dispatcher` | 자원 풀 디스패처(pull·처리량 비례 청크·꼬리 균형), 비교용 정적 균등 분할 | LGPL-3.0 |
| `okestro_pool.simulate` | 디스패처 가상 시간 시뮬레이터 | LGPL-3.0 |
| `okestro_pool.config`, `devices`, `net` | 설정·리허설 덮어쓰기, 장치 사용률 읽기(nvidia-smi·연산 시간 기록·벤더 도구), HTTP JSON 도우미 | LGPL-3.0 |
| `okestro_pool.runners`, `worker`, `mlperf_bert` | 장치별 작업 실행기(GPU·NPU·가상 장치), MLPerf BERT 데이터셋·레퍼런스 모델 준비 | LGPL-3.0 |
| `okestro_pool.manager` | 자원 풀 관리자 HTTP 서버 (:9111) | AGPL-3.0 |
| `okestro_pool.agent` | 노드 에이전트 HTTP 서버 (:9112) | AGPL-3.0 |
| `pool_test`, `pool-util-test.sh` | 시험항목 1 시험 도구 (check·run·report·snapshot·clean) | LGPL-3.0 |
| `okestro-pool`, `dev/rehearsal.sh` | 관리자·노드 에이전트 실행 스크립트, 리허설 스크립트 | LGPL-3.0 |

## 프로그램 등록

2026년 한국저작권위원회 프로그램 등록(저작권자 오케스트로 AGI 주식회사).

| 등록 명칭 | 모듈 |
|---|---|
| AI반도체 자원분해·풀링용 노드 등록·하트비트 기반 자원 인벤토리 및 장애 감지 모듈 v2.0 | `okestro_pool/inventory.py` |
| AI반도체 자원분해·풀링용 CPU·메모리·가속기·RDMA·NUMA·PCIe 근접성 가중 스코어링 노드 선정 스케줄러 모듈 v2.0 | `okestro_pool/scheduler.py` |
| AI반도체 자원분해·풀링용 다중 유닛 원자적 예약·전량 회수 할당 관리 및 메모리 풀 회계 모듈 v2.0 | `okestro_pool/atomic_alloc.py` |

## 테스트

```bash
pip install -e ".[dev]"
pytest -q
```

테스트는 합성 데이터와 가상 장치를 쓰며, 관리자·노드 에이전트를 같은 프로세스의 HTTP 서버로 띄워 시험 도구의 check·run·report까지 확인합니다. GPU·NPU가 없어도 돌아갑니다.

## 라이선스

과제의 공개SW 라이선스 방침에 따라 **LGPL-3.0**을 바탕으로 공개하고, 네트워크 서비스로 활용하는 경우의 조건은 **AGPL-3.0**으로 보완합니다.

| 대상 | 라이선스 | 본문 |
|---|---|---|
| 라이브러리·시험 도구·스크립트 (아래를 뺀 모든 파일) | LGPL-3.0-or-later | [COPYING.LESSER](COPYING.LESSER), [COPYING](COPYING) |
| 네트워크 서비스: `okestro_pool/manager.py`(자원 풀 관리자), `okestro_pool/agent.py`(노드 에이전트) | AGPL-3.0-or-later | [LICENSES/AGPL-3.0-or-later.txt](LICENSES/AGPL-3.0-or-later.txt) |

파일마다 첫 줄의 `SPDX-License-Identifier`로 라이선스를 표시했습니다. 유료 서비스로 활용하려면 별도로 협의해 주세요.

## 사사

이 소프트웨어는 2025년도 정부(과학기술정보통신부)의 재원으로 정보통신기획평가원의 지원을 받아 수행된 연구의 결과물입니다.
(RS-2025-02220502, AI반도체 컴퓨팅 자원분해 및 자원풀링 기술 개발)

---

**English.** A resource pool manager for disaggregated AI accelerators, developed in a Korean national R&D project (IITP, RS-2025-02220502). It provides control-plane libraries (a node inventory with heartbeat-based UP/SUSPECT/DOWN tracking, a weighted scheduler that scores CPU, memory, accelerator, RDMA, NUMA and PCIe locality with explainable breakdowns, and all-or-nothing multi-unit reservation with idempotency keys, owner checks and memory-pool leak accounting), a pool manager and node agents that dispatch Offline benchmark queries across heterogeneous GPUs and NPUs (pull-based, throughput-proportional chunks with tail balancing), and the certification tool that measures pool-wide accelerator utilization from per-second device samples over an MLPerf BERT-Large workload. A virtual-device rehearsal and a virtual-time simulator run without accelerators. Libraries are LGPL-3.0-or-later; the network services (manager, agent) are AGPL-3.0-or-later. It is a joint research and development result of the project consortium led by OKESTRO AGI.
