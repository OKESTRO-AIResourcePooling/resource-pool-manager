# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""CPU·메모리·가속기·RDMA·NUMA·PCIe 근접성 가중 스코어링 노드 선정 스케줄러 모듈.

자원 할당 요청에 대해 후보 노드를 조건(가용량·상태·레이블)으로 거른 뒤, 가중 점수로 순위를 매겨 최적 노드를
고른다. 점수 항목은 CPU·메모리·가속기 가용 비율, RDMA 포트 여유·링크 상태, 같은 NUMA 노드에 가속기와 NIC 가
함께 있는지(NUMA 근접성), 가속기와 NIC 가 같은 PCIe 루트 컴플렉스 아래에 있는지(PCIe 근접성), 그리고
같은 테넌트의 기존 할당과의 동일 노드 선호(지역성)다. 가중치는 정책으로 바꿀 수 있고, 점수 분해를 함께
돌려주어 선정 근거를 설명한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence

DEFAULT_WEIGHTS = {"cpu": 1.0, "mem": 1.0, "accel": 2.0, "rdma": 1.5, "numa": 1.5, "pcie": 1.0, "affinity": 0.5, "spread": 0.5}


@dataclass
class PlacementRequest:
    tenant: str
    cpu: int = 0
    mem_mib: int = 0
    accel: int = 0                     # 가속기 수
    accel_kind: str = "gpu"
    rdma: bool = False
    prefer_numa_local: bool = True
    labels: Dict[str, str] = field(default_factory=dict)   # 필수 레이블
    affinity_nodes: Sequence[str] = ()                     # 같은 테넌트의 기존 노드


@dataclass
class ScoredNode:
    node_id: str
    score: float
    breakdown: Dict[str, float]
    feasible: bool = True
    reason: str = ""


@dataclass
class NodeView:
    """스케줄러가 보는 노드 요약 (인벤토리·토폴로지 정보에서 만든다)."""
    node_id: str
    state: str
    cpu_free: int
    cpu_total: int
    mem_free: int
    mem_total: int
    accel_free: Dict[str, int]          # kind → 수
    accel_total: Dict[str, int]
    rdma_ports_free: int = 0
    rdma_link_up: bool = True
    labels: Dict[str, str] = field(default_factory=dict)
    numa_local_accel_nic: bool = False  # 가속기와 NIC 가 같은 NUMA 노드
    pcie_same_root: bool = False        # 가속기와 NIC 가 같은 PCIe 루트 컴플렉스
    running_allocs: int = 0


class WeightedScheduler:
    def __init__(self, weights: Optional[Mapping[str, float]] = None):
        self.w = dict(DEFAULT_WEIGHTS)
        if weights:
            self.w.update(weights)

    def _filter(self, n: NodeView, r: PlacementRequest) -> Optional[str]:
        if n.state != "up":
            return f"state {n.state}"
        if n.cpu_free < r.cpu:
            return "cpu"
        if n.mem_free < r.mem_mib:
            return "memory"
        if n.accel_free.get(r.accel_kind, 0) < r.accel:
            return f"{r.accel_kind}"
        if r.rdma and (n.rdma_ports_free <= 0 or not n.rdma_link_up):
            return "rdma"
        for k, v in r.labels.items():
            if n.labels.get(k) != v:
                return f"label {k}"
        return None

    def score(self, n: NodeView, r: PlacementRequest, max_running: int = 1) -> ScoredNode:
        reason = self._filter(n, r)
        if reason:
            return ScoredNode(n.node_id, 0.0, {}, False, reason)
        b: Dict[str, float] = {}
        # 자원 여유 비율: 할당 후 남는 비율이 클수록 높음 (빈 패킹 대신 균형 배치)
        b["cpu"] = (n.cpu_free - r.cpu) / n.cpu_total if n.cpu_total else 0.0
        b["mem"] = (n.mem_free - r.mem_mib) / n.mem_total if n.mem_total else 0.0
        at = n.accel_total.get(r.accel_kind, 0)
        b["accel"] = ((n.accel_free.get(r.accel_kind, 0) - r.accel) / at) if at else 0.0
        if r.accel and at:
            # 가속기 요청은 노드를 꽉 채우는 쪽을 선호해 단편화를 줄인다 (남는 가속기 0이면 가산)
            b["accel"] = 1.0 - b["accel"]
        b["rdma"] = (min(n.rdma_ports_free, 4) / 4.0) if r.rdma else 0.0
        b["numa"] = 1.0 if (r.prefer_numa_local and r.accel and n.numa_local_accel_nic) else 0.0
        b["pcie"] = 1.0 if (r.rdma and r.accel and n.pcie_same_root) else 0.0
        b["affinity"] = 1.0 if n.node_id in set(r.affinity_nodes) else 0.0
        b["spread"] = 1.0 - min(n.running_allocs, max_running) / max_running if max_running else 0.0
        total = sum(self.w[k] * v for k, v in b.items())
        return ScoredNode(n.node_id, round(total, 4), {k: round(v, 4) for k, v in b.items()})

    def rank(self, nodes: Sequence[NodeView], r: PlacementRequest) -> List[ScoredNode]:
        max_running = max((n.running_allocs for n in nodes), default=1) or 1
        scored = [self.score(n, r, max_running) for n in nodes]
        feasible = sorted((s for s in scored if s.feasible), key=lambda s: (-s.score, s.node_id))
        infeasible = [s for s in scored if not s.feasible]
        return feasible + infeasible

    def select(self, nodes: Sequence[NodeView], r: PlacementRequest) -> Optional[ScoredNode]:
        ranked = self.rank(nodes, r)
        return ranked[0] if ranked and ranked[0].feasible else None


ACCEL_KINDS = ("gpu", "npu", "fpga")


def node_view(info, topology: Optional[Mapping[str, object]] = None, running_allocs: int = 0) -> NodeView:
    """인벤토리의 노드 정보(inventory.NodeInfo)를 스케줄러 노드 요약으로 바꾼다.

    자원 이름은 인벤토리와 같다: cpu, mem_mib, gpu·npu·fpga(가속기 수), rdma_port(RDMA 포트 수).
    topology 에는 노드 에이전트가 보고한 배치 정보 {"numa_local_accel_nic": bool, "pcie_same_root": bool,
    "rdma_link_up": bool} 를 넣는다. 없으면 근접성 점수는 0 으로 둔다.
    """
    topo = dict(topology or {})
    res, free = info.resources, info.free
    state = getattr(info.state, "value", info.state)
    return NodeView(
        node_id=info.node_id, state=str(state),
        cpu_free=int(free.get("cpu", 0)), cpu_total=int(res.get("cpu", 0)),
        mem_free=int(free.get("mem_mib", 0)), mem_total=int(res.get("mem_mib", 0)),
        accel_free={k: int(free.get(k, 0)) for k in ACCEL_KINDS if k in res},
        accel_total={k: int(res.get(k, 0)) for k in ACCEL_KINDS if k in res},
        rdma_ports_free=int(free.get("rdma_port", 0)), rdma_link_up=bool(topo.get("rdma_link_up", True)),
        labels=dict(info.labels), numa_local_accel_nic=bool(topo.get("numa_local_accel_nic", False)),
        pcie_same_root=bool(topo.get("pcie_same_root", False)), running_allocs=running_allocs)
