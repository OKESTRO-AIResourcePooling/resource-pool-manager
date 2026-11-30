# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""노드 등록·하트비트 기반 자원 인벤토리 및 장애 감지 모듈.

자원 풀의 Host 에이전트가 Node 에이전트의 등록(RegisterNode)과 생존 신호(SendHeartbeat, 기본 1초 주기)를 받아
노드 식별자를 부여하고 가용 자원(메모리·GPU·NPU·FPGA·RDMA 포트)을 갱신한다. 생존 신호가 끊기면
UP → SUSPECT → DOWN 으로 상태를 내리고, 다시 들어오면 UP 으로 올린다. 전체 노드/자원 상태 조회
(GetResourceStatus)와 노드별 식별자·접속 정보(node_ip, rdma_port) 조회를 제공한다.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class NodeState(str, Enum):
    UP = "up"
    SUSPECT = "suspect"
    DOWN = "down"


@dataclass
class NodeInfo:
    node_id: str
    name: str
    node_ip: str
    rdma_port: int
    resources: Dict[str, int]                 # mem_mib, gpu, npu, fpga ...
    numa_nodes: int = 1
    labels: Dict[str, str] = field(default_factory=dict)
    state: NodeState = NodeState.UP
    registered_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    heartbeats: int = 0
    free: Dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.free:
            self.free = dict(self.resources)


class NodeRegistry:
    def __init__(self, heartbeat_sec: float = 1.0, suspect_after: int = 3, down_after: int = 10):
        self.heartbeat_sec = heartbeat_sec
        self.suspect_after = suspect_after   # 놓친 생존 신호 수
        self.down_after = down_after
        self.nodes: Dict[str, NodeInfo] = {}
        self.events: List[Dict[str, object]] = []

    # ----------------------------------------------------------------- 등록
    @staticmethod
    def make_node_id(name: str, node_ip: str, rdma_port: int) -> str:
        """Host 가 부여하는 안정 식별자: 이름·주소·포트의 해시 앞 12자리."""
        return "n-" + hashlib.sha1(f"{name}|{node_ip}|{rdma_port}".encode()).hexdigest()[:12]

    def register(self, name: str, node_ip: str, rdma_port: int, resources: Dict[str, int],
                 numa_nodes: int = 1, labels: Optional[Dict[str, str]] = None, now: Optional[float] = None) -> NodeInfo:
        now = time.time() if now is None else now
        nid = self.make_node_id(name, node_ip, rdma_port)
        if nid in self.nodes:                       # 재등록: 식별자 유지, 자원 갱신
            n = self.nodes[nid]
            n.resources = dict(resources)
            n.free = {k: min(v, n.free.get(k, v)) for k, v in resources.items()}
            n.state = NodeState.UP
            n.last_heartbeat = now
            self.events.append({"at": now, "node": nid, "event": "re-register"})
            return n
        n = NodeInfo(nid, name, node_ip, rdma_port, dict(resources), numa_nodes, dict(labels or {}), registered_at=now, last_heartbeat=now)
        self.nodes[nid] = n
        self.events.append({"at": now, "node": nid, "event": "register"})
        return n

    # ----------------------------------------------------------------- 생존 신호
    def heartbeat(self, node_id: str, free: Optional[Dict[str, int]] = None, now: Optional[float] = None) -> NodeInfo:
        now = time.time() if now is None else now
        n = self.nodes[node_id]
        n.last_heartbeat = now
        n.heartbeats += 1
        if free:
            n.free.update(free)
        if n.state != NodeState.UP:
            self.events.append({"at": now, "node": node_id, "event": f"{n.state.value}->up"})
            n.state = NodeState.UP
        return n

    def sweep(self, now: Optional[float] = None) -> List[Dict[str, object]]:
        """놓친 생존 신호 수로 상태를 내린다. 변경된 노드 목록을 돌려준다."""
        now = time.time() if now is None else now
        changed = []
        for n in self.nodes.values():
            missed = int((now - n.last_heartbeat) // self.heartbeat_sec)
            new = NodeState.DOWN if missed >= self.down_after else NodeState.SUSPECT if missed >= self.suspect_after else NodeState.UP
            if new != n.state and not (new == NodeState.UP and n.state != NodeState.UP):
                self.events.append({"at": now, "node": n.node_id, "event": f"{n.state.value}->{new.value}", "missed": missed})
                n.state = new
                changed.append({"node": n.node_id, "state": new.value, "missed": missed})
        return changed

    # ----------------------------------------------------------------- 조회
    def available(self, resource: str, amount: int = 1, states=(NodeState.UP,)) -> List[NodeInfo]:
        return [n for n in self.nodes.values() if n.state in states and n.free.get(resource, 0) >= amount]

    def reserve(self, node_id: str, resource: str, amount: int) -> bool:
        n = self.nodes[node_id]
        if n.free.get(resource, 0) < amount:
            return False
        n.free[resource] -= amount
        return True

    def release(self, node_id: str, resource: str, amount: int) -> None:
        n = self.nodes[node_id]
        n.free[resource] = min(n.resources.get(resource, 0), n.free.get(resource, 0) + amount)

    def status(self) -> Dict[str, object]:
        """GetResourceStatus: 노드별 상태·총량·가용량과 전체 합계."""
        total: Dict[str, int] = {}
        free: Dict[str, int] = {}
        nodes = []
        for n in self.nodes.values():
            nodes.append({"node_id": n.node_id, "name": n.name, "state": n.state.value, "node_ip": n.node_ip, "rdma_port": n.rdma_port,
                          "resources": n.resources, "free": n.free, "heartbeats": n.heartbeats})
            if n.state == NodeState.UP:
                for k, v in n.resources.items():
                    total[k] = total.get(k, 0) + v
                    free[k] = free.get(k, 0) + n.free.get(k, 0)
        return {"nodes": nodes, "total": total, "free": free,
                "counts": {s.value: sum(1 for n in self.nodes.values() if n.state == s) for s in NodeState}}

    def endpoint(self, node_id: str) -> Dict[str, object]:
        n = self.nodes[node_id]
        return {"node_id": n.node_id, "node_ip": n.node_ip, "rdma_port": n.rdma_port}
