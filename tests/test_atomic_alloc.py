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
