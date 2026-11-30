import heapq

import pytest

from okestro_pool.dispatcher import POLICIES, PoolDispatcher, StaticDispatcher

OPT = {"guided_factor": 2.0, "max_chunk_s": 6.0, "tail_s": 4.0, "ewma": 0.3, "rate_hint_sps": {"GPU": 500, "NPU": 300}}
DEVS = [{"id": "g0", "kind": "GPU"}, {"id": "n0", "kind": "NPU"}, {"id": "g1", "kind": "GPU"}]
RATE = {"g0": 800.0, "n0": 380.0, "g1": 520.0}


def drive(policy, total=20000, batch=64):
    """가상 시간에서 장치마다 '끝나면 다음 청크를 받는' 실행을 흉내 낸다. 장치별 종료 시각과 청크 목록을 돌려준다."""
    d = POLICIES[policy](total, DEVS, batch, OPT)
    q = [(0.0, dev["id"], None) for dev in DEVS]
    heapq.heapify(q)
    chunks, end = [], {}
    while q:
        now, dev, done = heapq.heappop(q)
        if done:
            d.report(dev, done, now)
        ch = d.assign(dev, now)
        if ch is None:
            end[dev] = now
            continue
        chunks.append(ch)
        t1 = now + ch["count"] / RATE[dev]
        heapq.heappush(q, (t1, dev, {"id": ch["id"], "count": ch["count"], "t_start": now, "t_end": t1}))
    assert d.finished()
    return end, chunks


@pytest.mark.parametrize("policy", ["pool", "static"])
def test_every_sample_is_assigned_exactly_once(policy):
    _, chunks = drive(policy)
    covered = sorted((c["start"], c["start"] + c["count"]) for c in chunks)
    assert covered[0][0] == 0 and covered[-1][1] == 20000
    assert all(a[1] == b[0] for a, b in zip(covered, covered[1:]))


def test_first_chunk_measures_rate_and_chunks_are_batch_multiples():
    _, chunks = drive("pool")
    first = {}
    for c in chunks:
        first.setdefault(c["device"], c)
    assert all(c["count"] == 128 and c["why"] == "처리량 측정용 첫 청크" for c in first.values())
    assert all(c["count"] % 64 == 0 for c in chunks[:-1])


def test_pool_dispatch_finishes_devices_together_static_does_not():
    pool_end, pool_chunks = drive("pool")
    static_end, _ = drive("static")
    pool_spread = max(pool_end.values()) - min(pool_end.values())
    static_spread = max(static_end.values()) - min(static_end.values())
    assert pool_spread < 0.2                       # 꼬리 균형: 거의 같은 시각에 끝남
    assert static_spread > 5.0                     # 균등 분할: 느린 장치를 기다림
    assert max(pool_end.values()) < max(static_end.values())
    assert any(c["why"].startswith("꼬리 균형") for c in pool_chunks)


def test_rate_estimate_follows_measured_throughput():
    d = PoolDispatcher(10000, DEVS, 64, OPT)
    ch = d.assign("n0", 0.0)
    d.report("n0", {"count": ch["count"], "t_start": 0.0, "t_end": ch["count"] / 380.0}, 1.0)
    assert d.rate["n0"] == pytest.approx(380.0)
    d.report("n0", {"count": 760, "t_start": 0.0, "t_end": 1.0}, 2.0)
    assert d.rate["n0"] == pytest.approx(0.7 * 380 + 0.3 * 760)


def test_chunk_is_capped_by_max_seconds():
    d = PoolDispatcher(10**6, DEVS, 64, OPT)
    for dev in ("g0", "n0", "g1"):
        d.measured[dev] = True
        d.rate[dev] = RATE[dev]
    ch = d.assign("g0", 0.0)
    assert ch["count"] <= 800 * 6 + 64 and "최대 6초" in ch["why"]


def test_static_shares_are_equal_batches():
    d = StaticDispatcher(1000, DEVS, 64, OPT)
    assert [v[1] for v in d.share.values()] == [320, 320, 360]
