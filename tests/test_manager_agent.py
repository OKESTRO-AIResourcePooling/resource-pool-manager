"""관리자·노드 에이전트를 이 프로세스의 HTTP 서버로 띄워, 가상 장치로 작업 하나를 끝까지 돌린다."""
import time

import pytest

from livepool import make_cfg, start
from okestro_pool import net


@pytest.fixture
def pool():
    m, url, servers = start(make_cfg())
    yield m, url
    for s in servers:
        s.shutdown()


def wait_state(url, rid, states, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = net.call(f"{url}/api/runs/{rid}")
        if r["state"] in states:
            return r
        time.sleep(0.1)
    raise AssertionError(f"작업 {rid} 상태가 {states} 가 되지 않음: {r['state']}")


def test_run_completes_and_every_sample_is_processed_once(pool):
    m, url = pool
    h = net.call(f"{url}/api/health")
    assert h["component"] == "okestro-pool" and set(h["policies"]) == {"pool", "static"}
    p = net.call(f"{url}/api/pool")
    assert [len(n["devices"]) for n in p["nodes"]] == [2, 1] and p["nodes"][0]["prereq"]["simulated"] is True
    r = net.call(f"{url}/api/runs", {"policy": "pool"})
    assert r["total"] == 3200 and r["state"] in ("preparing", "running")
    with pytest.raises(net.NetError, match="409"):
        net.call(f"{url}/api/runs", {"policy": "pool"})        # 한 번에 작업 하나
    done = wait_state(url, r["id"], ("finished", "failed"))
    assert done["state"] == "finished", done["error"]
    assert done["done_samples"] == 3200 and sum(v["samples"] for v in done["devices"].values()) == 3200
    spans = sorted((c["start"], c["start"] + c["count"]) for c in done["chunks"])
    assert spans[0][0] == 0 and spans[-1][1] == 3200 and all(a[1] == b[0] for a, b in zip(spans, spans[1:]))
    assert done["t_start"] >= max(v["t"] for v in done["ready"].values()) - 1e-6   # 측정 구간은 모든 장치 적재 뒤 시작


def test_samples_aggregate_and_metrics(pool):
    m, url = pool
    r = net.call(f"{url}/api/runs", {"policy": "static", "repeats": 1})
    done = wait_state(url, r["id"], ("finished", "failed"))
    assert done["state"] == "finished"
    deadline = time.time() + 5
    while True:                                   # 마지막 1초 구간 표본이 모일 때까지
        agg = net.call(f"{url}/api/runs/{r['id']}/aggregate")
        if agg.get("complete") or time.time() > deadline:
            break
        time.sleep(0.3)
    assert agg["complete"] and agg["seconds"] >= 1 and 0 < agg["pool_util_pct"] <= 100
    assert set(agg["per_device_pct"]) == {"node-a/gpu0", "node-a/npu0", "node-b/gpu0"}
    rows = net.call(f"{url}/api/samples?since=0")["samples"]
    assert rows and {"t", "device", "util", "node", "seq"} <= set(rows[0])
    metrics = manager_metrics(url)
    assert "okestro_pool_device_utilization_percent{" in metrics and "okestro_pool_utilization_percent" in metrics


def manager_metrics(url):
    import urllib.request
    with urllib.request.urlopen(f"{url}/metrics", timeout=5) as resp:
        return resp.read().decode("utf-8")


def test_inventory_tracks_agents_as_heartbeats():
    m, url, servers = start(make_cfg())
    try:
        inv = net.call(f"{url}/api/inventory")
        assert inv["counts"] == {"up": 2, "suspect": 0, "down": 0}
        assert {n["node"]: n["resources"] for n in inv["nodes"]} == {"node-a": {"gpu": 1, "npu": 1}, "node-b": {"gpu": 1}}
        assert net.call(f"{url}/api/health")["nodes"]["up"] == 2
        servers[1].shutdown()                      # node-b 에이전트 정지 → 생존 신호 끊김
        servers[1].server_close()
        a, b = (m.registry.nodes[m.node_ids[k]] for k in ("node-a", "node-b"))
        deadline = time.time() + 5
        while a.last_heartbeat - b.last_heartbeat < 1.5:
            assert time.time() < deadline
            time.sleep(0.1)
        with m.lock:
            m.registry.sweep(now=b.last_heartbeat + 3.2)     # 생존 신호 3번을 놓친 시각 (수집기의 실시간 점검이 먼저 했어도 같음)
        assert (a.state.value, b.state.value) == ("up", "suspect")
        inv = net.call(f"{url}/api/inventory")
        assert inv["counts"]["suspect"] == 1 and inv["events"][-1]["event"] == "up->suspect"
    finally:
        for s in servers:
            s.shutdown()
