"""시험용: 관리자·노드 에이전트를 이 프로세스의 HTTP 서버로 띄운다 (가상 장치)."""
import threading
import time
from http.server import ThreadingHTTPServer

from okestro_pool import agent, manager


def vdev(i, kind, rate, short=None):
    return {"id": i, "short": short or i, "kind": kind, "vendor": "-", "product": f"virtual {kind}", "index": 0, "mem_mib": None,
            "source": "virtual", "runner": "virtual",
            "virtual": {"rate_sps": rate, "host_gap": 0.05, "load_s": 0.1, "jitter": 0.0, "seed": 1, "mem_used_mib": 10}}


def make_cfg(sample_set=1600, repeats=2):
    return {
        "pool": "okestro-pool", "simulated": True,
        "manager": {"label": "관리 서버", "listen": "127.0.0.1", "port": 0, "url": None},
        "nodes": [{"name": "node-a", "label": "노드 A", "agent": None, "listen": "127.0.0.1", "port": 0,
                   "devices": [vdev("node-a/gpu0", "GPU", 3000, "A GPU0"), vdev("node-a/npu0", "NPU", 1500, "A NPU0")]},
                  {"name": "node-b", "label": "노드 B", "agent": None, "listen": "127.0.0.1", "port": 0,
                   "devices": [vdev("node-b/gpu0", "GPU", 2000, "B GPU0")]}],
        "sampling": {"interval_s": 1, "nvidia_smi": [], "furiosa_smi": None},
        "workload": {"name": "test", "benchmark": "가상 작업", "model": "-", "dataset": "-", "sample_set": sample_set, "repeats": repeats, "batch": 64,
                     "data_dir": "/nonexistent", "files": {}},
        "dispatch": {"policy": "pool", "guided_factor": 2.0, "max_chunk_s": 6.0, "tail_s": 4.0, "ewma": 0.3, "rate_hint_sps": {"GPU": 500, "NPU": 300}},
        "measure": {"criterion_pct": 70},
        "expected": {"nodes": 2, "devices": 3, "kinds": {"GPU": 2, "NPU": 1}},
    }


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def start(cfg):
    """에이전트·관리자를 띄우고 cfg 의 주소를 실제 포트로 채운다. (관리자, 관리자 주소, 서버 목록)."""
    servers = []
    for n in cfg["nodes"]:
        srv, url = serve(agent.make_handler(agent.Agent(cfg, n["name"])))
        n["agent"], n["port"] = url, srv.server_address[1]
        servers.append(srv)
    m = manager.Manager(cfg)
    srv, url = serve(manager.make_handler(m))
    cfg["manager"]["url"], cfg["manager"]["port"] = url, srv.server_address[1]
    servers.append(srv)
    deadline = time.time() + 5
    while not all(a["ok"] for a in m.agents.values()):
        if time.time() > deadline:
            raise RuntimeError(f"노드 에이전트 연결 안 됨: {m.agents}")
        time.sleep(0.1)
    return m, url, servers
