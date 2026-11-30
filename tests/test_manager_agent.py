"""관리자·노드 에이전트를 이 프로세스의 HTTP 서버로 띄워, 가상 장치로 작업 하나를 끝까지 돌린다."""
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from okestro_pool import agent, manager, net


def vdev(i, kind, rate):
    return {"id": f"{i}", "short": i, "kind": kind, "vendor": "-", "product": f"virtual {kind}", "index": 0, "mem_mib": None,
            "source": "virtual", "runner": "virtual",
            "virtual": {"rate_sps": rate, "host_gap": 0.05, "load_s": 0.1, "jitter": 0.0, "seed": 1, "mem_used_mib": 10}}


def make_cfg():
    return {
        "pool": "okestro-pool", "simulated": True,
        "manager": {"label": "관리 서버", "listen": "127.0.0.1", "port": 0, "url": None},
        "nodes": [{"name": "node-a", "label": "노드 A", "agent": None, "listen": "127.0.0.1", "port": 0,
                   "devices": [vdev("node-a/gpu0", "GPU", 3000), vdev("node-a/npu0", "NPU", 1500)]},
                  {"name": "node-b", "label": "노드 B", "agent": None, "listen": "127.0.0.1", "port": 0,
                   "devices": [vdev("node-b/gpu0", "GPU", 2000)]}],
        "sampling": {"interval_s": 1, "nvidia_smi": [], "furiosa_smi": None},
        "workload": {"name": "test", "sample_set": 1600, "repeats": 2, "batch": 64},
        "dispatch": {"policy": "pool", "guided_factor": 2.0, "max_chunk_s": 6.0, "tail_s": 4.0, "ewma": 0.3, "rate_hint_sps": {"GPU": 500, "NPU": 300}},
    }


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture
def pool():
    cfg = make_cfg()
    servers = []
    for n in cfg["nodes"]:
        srv, url = serve(agent.make_handler(agent.Agent(cfg, n["name"])))
        n["agent"] = url
        servers.append(srv)
    m = manager.Manager(cfg)
    srv, url = serve(manager.make_handler(m))
    cfg["manager"]["url"] = url
    servers.append(srv)
    deadline = time.time() + 5
    while not all(a["ok"] for a in m.agents.values()):
        assert time.time() < deadline, m.agents
        time.sleep(0.1)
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
