# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""다중 유닛 원자적 예약·전량 회수 할당 관리 및 메모리 풀 회계 모듈.

한 요청이 여러 유닛(메모리 영역 + 가속기 + RDMA 포트)을 함께 요구할 때 모두 확보되거나 아무것도 확보되지
않는(all-or-nothing) 원자적 예약을 보장한다. 유닛 하나라도 실패하면 이미 잡은 유닛을 역순으로 되돌린다.
요청에는 멱등 키가 붙어 재전송돼도 두 번 할당되지 않으며, 할당에는 소유자(테넌트)가 기록되어 다른 소유자의
해제를 거부한다. 메모리 풀은 영역(offset, size)을 first-fit 으로 할당하고 접근 키(rkey)·원격 주소를 발급하며,
해제된 할당 식별자의 재사용은 거부된다. 회계 스냅샷으로 누수(할당 합과 사용량 불일치)를 검출한다.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple


@dataclass
class UnitRequest:
    kind: str          # mem | gpu | npu | fpga | rdma_port
    amount: int        # mem: 바이트, 그 외: 개수


@dataclass
class Reservation:
    alloc_id: str
    owner: str
    idempotency_key: str
    units: List[Dict[str, object]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    released: bool = False


class MemoryPool:
    """단일 노드 메모리 풀: first-fit 영역 할당과 접근 키 발급."""

    def __init__(self, total_bytes: int, base_addr: int = 0x7f0000000000, align: int = 4096):
        self.total = total_bytes
        self.base = base_addr
        self.align = align
        self.regions: Dict[str, List[Tuple[int, int]]] = {}   # alloc_id → [(offset, size), ...]
        self.keys: Dict[str, List[int]] = {}                  # alloc_id → [rkey, ...] (regions 와 같은 순서)

    def _aligned(self, n: int) -> int:
        return (n + self.align - 1) // self.align * self.align

    def _used_regions(self) -> List[Tuple[int, int]]:
        return sorted(region for regions in self.regions.values() for region in regions)

    def free_bytes(self) -> int:
        return self.total - sum(s for _, s in self._used_regions())

    def _find(self, size: int) -> Optional[int]:
        cursor = 0
        for off, s in self._used_regions():
            if off - cursor >= size:
                return cursor
            cursor = max(cursor, off + s)
        return cursor if self.total - cursor >= size else None

    def allocate(self, alloc_id: str, size: int) -> Dict[str, object]:
        """영역 하나를 할당한다. 같은 식별자로 여러 번 부르면 영역이 더해진다."""
        if size <= 0:
            raise ValueError(f"memory pool: size must be > 0 (got {size})")
        size = self._aligned(size)
        off = self._find(size)
        if off is None:
            raise MemoryError(f"memory pool: no region for {size} bytes (free {self.free_bytes()})")
        rkey = secrets.randbits(32)
        self.regions.setdefault(alloc_id, []).append((off, size))
        self.keys.setdefault(alloc_id, []).append(rkey)
        return {"kind": "mem", "alloc_id": alloc_id, "remote_addr": hex(self.base + off), "size": size, "rkey": rkey}

    def release(self, alloc_id: str) -> None:
        """식별자에 딸린 모든 영역을 반납한다."""
        self.regions.pop(alloc_id, None)
        self.keys.pop(alloc_id, None)

    def snapshot(self) -> Dict[str, object]:
        regions = self._used_regions()
        used = sum(s for _, s in regions)
        return {"total": self.total, "used": used, "free": self.total - used, "regions": len(regions)}


class AllocationManager:
    def __init__(self, memory: MemoryPool, units: Dict[str, int]):
        self.memory = memory
        self.units_total = dict(units)            # gpu, npu, fpga, rdma_port → 총 수
        self.units_free = dict(units)
        self.reservations: Dict[str, Reservation] = {}
        self.by_key: Dict[str, str] = {}          # idempotency key → alloc_id
        self.retired: set = set()                 # 해제된 alloc_id (재사용 거부)
        self._seq = 0
        self.audit: List[Dict[str, object]] = []

    def _new_id(self) -> str:
        self._seq += 1
        return f"A{self._seq:06d}"

    def reserve(self, owner: str, idempotency_key: str, requests: Sequence[UnitRequest]) -> Reservation:
        """원자적 예약. 같은 멱등 키는 기존 예약을 돌려준다.

        요청이 비었거나 요구량이 0 이하이면 자원을 건드리지 않고 ValueError 로 거부한다.
        """
        if idempotency_key in self.by_key:
            return self.reservations[self.by_key[idempotency_key]]
        if not requests:
            raise ValueError("requests must not be empty")
        for i, r in enumerate(requests):
            if r.amount <= 0:
                raise ValueError(f"requests[{i}] {r.kind}: amount must be > 0 (got {r.amount})")
        alloc_id = self._new_id()
        res = Reservation(alloc_id, owner, idempotency_key)
        taken: List[Dict[str, object]] = []
        try:
            for r in requests:
                if r.kind == "mem":
                    taken.append(self.memory.allocate(alloc_id, r.amount))
                else:
                    if self.units_free.get(r.kind, 0) < r.amount:
                        raise MemoryError(f"{r.kind}: need {r.amount}, free {self.units_free.get(r.kind, 0)}")
                    self.units_free[r.kind] -= r.amount
                    taken.append({"kind": r.kind, "amount": r.amount})
        except MemoryError as e:
            for u in reversed(taken):              # 롤백: 역순 반납
                self._undo(alloc_id, u)
            self.audit.append({"at": time.time(), "op": "reserve", "alloc_id": alloc_id, "owner": owner, "ok": False, "error": str(e)})
            raise
        res.units = taken
        self.reservations[alloc_id] = res
        self.by_key[idempotency_key] = alloc_id
        self.audit.append({"at": time.time(), "op": "reserve", "alloc_id": alloc_id, "owner": owner, "ok": True, "units": [u["kind"] for u in taken]})
        return res

    def _undo(self, alloc_id: str, u: Dict[str, object]) -> None:
        if u["kind"] == "mem":
            self.memory.release(alloc_id)
        else:
            self.units_free[u["kind"]] += int(u["amount"])

    def release(self, alloc_id: str, owner: str) -> Reservation:
        """전량 회수. 소유자가 다르거나 이미 해제된 식별자면 거부."""
        if alloc_id in self.retired or alloc_id not in self.reservations:
            raise KeyError(f"alloc_id not found: {alloc_id}")
        res = self.reservations[alloc_id]
        if res.owner != owner:
            raise PermissionError(f"{alloc_id}: owned by {res.owner}, not {owner}")
        for u in reversed(res.units):
            self._undo(alloc_id, u)
        res.released = True
        self.retired.add(alloc_id)
        del self.reservations[alloc_id]
        self.by_key.pop(res.idempotency_key, None)
        self.audit.append({"at": time.time(), "op": "release", "alloc_id": alloc_id, "owner": owner, "ok": True})
        return res

    def access(self, alloc_id: str) -> Dict[str, object]:
        """데이터 평면 접속 정보 (remote_addr, rkey). 해제된 식별자는 거부."""
        if alloc_id in self.retired or alloc_id not in self.reservations:
            raise KeyError(f"alloc_id not found: {alloc_id}")
        mem = [u for u in self.reservations[alloc_id].units if u["kind"] == "mem"]
        return {"alloc_id": alloc_id, "regions": mem}

    def accounting(self) -> Dict[str, object]:
        """회계 스냅샷과 누수 검사: 예약된 유닛 합 + 가용 = 총량 이어야 한다."""
        reserved = {k: 0 for k in self.units_total}
        for r in self.reservations.values():
            for u in r.units:
                if u["kind"] != "mem":
                    reserved[u["kind"]] += int(u["amount"])
        leaks = {k: self.units_total[k] - self.units_free[k] - reserved[k] for k in self.units_total if self.units_total[k] - self.units_free[k] - reserved[k] != 0}
        mem = self.memory.snapshot()
        mem_reserved = sum(int(u["size"]) for r in self.reservations.values() for u in r.units if u["kind"] == "mem")
        if mem["used"] != mem_reserved:
            leaks["mem"] = mem["used"] - mem_reserved
        return {"units_total": self.units_total, "units_free": self.units_free, "units_reserved": reserved, "memory": mem,
                "active": len(self.reservations), "retired": len(self.retired), "leaks": leaks}
