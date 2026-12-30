import copy

import pytest

from okestro_pool.atomic_alloc import AllocationManager, MemoryPool, UnitRequest

MiB = 1 << 20


def manager():
    return AllocationManager(MemoryPool(64 * MiB), {"gpu": 2, "npu": 2, "rdma_port": 1})


def test_reserve_is_all_or_nothing_and_rolls_back_in_reverse():
    am = manager()
    r1 = am.reserve("tenant-x", "k1", [UnitRequest("mem", MiB), UnitRequest("gpu", 1), UnitRequest("rdma_port", 1)])
    assert [u["kind"] for u in r1.units] == ["mem", "gpu", "rdma_port"] and r1.units[0]["rkey"] >= 0
    with pytest.raises(MemoryError):
        am.reserve("tenant-y", "k2", [UnitRequest("mem", MiB), UnitRequest("gpu", 1), UnitRequest("rdma_port", 1)])
    acc = am.accounting()
    assert acc["units_free"] == {"gpu": 1, "npu": 2, "rdma_port": 0}
    assert acc["memory"]["used"] == MiB and acc["leaks"] == {} and acc["active"] == 1
    assert am.audit[-1]["ok"] is False and "rdma_port" in am.audit[-1]["error"]


def test_idempotency_key_returns_same_reservation():
    am = manager()
    r1 = am.reserve("t", "same", [UnitRequest("gpu", 1)])
    assert am.reserve("t", "same", [UnitRequest("gpu", 1)]) is r1
    assert am.units_free["gpu"] == 1


def test_release_checks_owner_and_retires_id():
    am = manager()
    r1 = am.reserve("tenant-x", "k1", [UnitRequest("mem", 3 * MiB), UnitRequest("npu", 2)])
    with pytest.raises(PermissionError):
        am.release(r1.alloc_id, "tenant-y")
    assert am.access(r1.alloc_id)["regions"][0]["size"] == 3 * MiB
    am.release(r1.alloc_id, "tenant-x")
    for op in (lambda: am.access(r1.alloc_id), lambda: am.release(r1.alloc_id, "tenant-x")):
        with pytest.raises(KeyError):
            op()
    acc = am.accounting()
    assert acc["memory"]["used"] == 0 and acc["units_free"]["npu"] == 2 and acc["retired"] == 1 and acc["leaks"] == {}
    # 멱등 키는 해제 뒤 다시 쓸 수 있고 새 식별자를 받는다
    assert am.reserve("tenant-x", "k1", [UnitRequest("npu", 1)]).alloc_id != r1.alloc_id


def test_memory_pool_first_fit_reuses_holes_and_aligns():
    mp = MemoryPool(16 * 4096, base_addr=0x1000, align=4096)
    a = mp.allocate("a", 4096)
    mp.allocate("b", 8192)
    mp.allocate("c", 100)                    # 4096 으로 올림
    assert a["remote_addr"] == hex(0x1000) and mp.snapshot()["used"] == 4 * 4096
    mp.release("b")
    d = mp.allocate("d", 4096)
    assert d["remote_addr"] == hex(0x1000 + 4096)       # 해제된 구멍을 먼저 쓴다
    assert mp.free_bytes() == 13 * 4096
    with pytest.raises(MemoryError):         # 빈 공간 합은 13쪽이지만 이어진 영역은 12쪽뿐
        mp.allocate("e", 13 * 4096)
    assert mp.allocate("f", 12 * 4096)["remote_addr"] == hex(0x1000 + 4 * 4096)


def test_accounting_detects_leak():
    am = manager()
    am.reserve("t", "k", [UnitRequest("gpu", 1)])
    am.units_free["gpu"] -= 1                # 장부 밖에서 사라진 유닛
    assert am.accounting()["leaks"] == {"gpu": 1}


def test_multiple_memory_regions_in_one_reservation_do_not_overlap():
    am = manager()
    r1 = am.reserve("t", "k1", [UnitRequest("mem", MiB), UnitRequest("mem", 2 * MiB)])
    r2 = am.reserve("t", "k2", [UnitRequest("mem", MiB)])
    spans = sorted((int(u["remote_addr"], 16), u["size"]) for r in (r1, r2) for u in am.access(r.alloc_id)["regions"])
    assert len(spans) == 3
    assert all(a + size <= b for (a, size), (b, _) in zip(spans, spans[1:]))
    acc = am.accounting()
    assert acc["memory"]["used"] == 4 * MiB and acc["memory"]["regions"] == 3 and acc["leaks"] == {}
    am.release(r1.alloc_id, "t")             # 두 영역을 함께 반납한다
    acc = am.accounting()
    assert acc["memory"]["used"] == MiB and acc["memory"]["regions"] == 1 and acc["leaks"] == {}


def test_failed_second_memory_region_rolls_back_first():
    am = manager()
    with pytest.raises(MemoryError):
        am.reserve("t", "k", [UnitRequest("mem", 40 * MiB), UnitRequest("gpu", 1), UnitRequest("mem", 40 * MiB)])
    acc = am.accounting()
    assert acc["memory"]["used"] == 0 and acc["units_free"]["gpu"] == 2 and acc["active"] == 0 and acc["leaks"] == {}


@pytest.mark.parametrize("requests, message", [
    ([], "must not be empty"),
    ([UnitRequest("gpu", 0)], r"requests\[0\] gpu: amount must be > 0 \(got 0\)"),
    ([UnitRequest("gpu", 1), UnitRequest("npu", -3)], r"requests\[1\] npu: amount must be > 0 \(got -3\)"),
    ([UnitRequest("mem", 0)], r"requests\[0\] mem"),
])
def test_invalid_request_is_rejected_without_side_effects(requests, message):
    am = manager()
    before = copy.deepcopy(am.accounting())
    with pytest.raises(ValueError, match=message):
        am.reserve("t", "k", requests)
    assert am.accounting() == before
    assert am.reserve("t", "k", [UnitRequest("gpu", 1)]).units == [{"kind": "gpu", "amount": 1}]   # 멱등 키가 소모되지 않는다


def test_memory_pool_can_be_exhausted_exactly_and_reused():
    am = manager()
    r1 = am.reserve("t", "k1", [UnitRequest("mem", 64 * MiB)])
    assert am.memory.free_bytes() == 0
    with pytest.raises(MemoryError):
        am.reserve("t", "k2", [UnitRequest("mem", 1)])
    am.release(r1.alloc_id, "t")
    assert am.reserve("t", "k2", [UnitRequest("mem", 64 * MiB)]).units[0]["size"] == 64 * MiB


def test_double_release_does_not_return_units_twice():
    am = manager()
    r1 = am.reserve("t", "k1", [UnitRequest("gpu", 1)])
    am.reserve("t", "k2", [UnitRequest("gpu", 1)])
    am.release(r1.alloc_id, "t")
    with pytest.raises(KeyError):
        am.release(r1.alloc_id, "t")
    assert am.units_free["gpu"] == 1 and am.accounting()["leaks"] == {}


def test_memory_pool_rejects_non_positive_size():
    mp = MemoryPool(4096)
    for size in (0, -1):
        with pytest.raises(ValueError, match="size must be > 0"):
            mp.allocate("a", size)
    assert mp.snapshot() == {"total": 4096, "used": 0, "free": 4096, "regions": 0}
