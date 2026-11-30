# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""자원 풀 관리자 (자원 풀 관리 서버: 시험용 서버 1-1).

- 수집기: 풀에 등록된 노드 에이전트에서 장치별 1초 사용률 표본을 0.5초마다 가져와 모은다.
- 작업 실행: 벤치마크 작업(Offline 질의)을 받아 노드마다 작업 실행기를 띄우고, 자원 풀 디스패처로 샘플 청크를 나눠 준다.
- 집계: 풀 활용률 = 측정 구간의 1초 구간마다, 풀의 모든 장치 사용률의 평균 → 구간 전체 평균.
- 인벤토리: 설정의 노드를 노드 인벤토리(inventory.NodeRegistry)에 등록하고, 에이전트 수집 응답을 생존 신호로 삼아
  UP → SUSPECT → DOWN 상태를 추적한다.
- HTTP(:9111): /api/health, /api/pool, /api/inventory, /api/samples?since=N, /api/runs, /api/runs/<id>, /api/runs/<id>/aggregate, /metrics
               POST /api/runs, /api/runs/<id>/{ready,next,fail,abort}

  python -m okestro_pool.manager
"""
import math
import secrets
import socket
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import urlparse

from . import COMPONENT, VERSION, config, net
from .dispatcher import POLICIES
from .inventory import NodeRegistry


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def window_seconds(t_start, t_end):
    """측정 구간 (t_start, t_end] 과 겹치는 1초 구간들의 끝 시각 목록 (표본 t 는 (t-1, t] 구간의 값)."""
    return list(range(int(math.floor(t_start)) + 1, int(math.ceil(t_end)) + 1))


class Run:
    def __init__(self, cfg, policy, repeats):
        w = cfg["workload"]
        self.id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
        self.policy = policy
        self.repeats = int(repeats or w["repeats"])
        self.total = int(w["sample_set"]) * self.repeats
        self.batch = int(w["batch"])
        self.devs = config.devices(cfg)
        self.disp = POLICIES[policy](self.total, [{"id": d["id"], "kind": d["kind"]} for d in self.devs], self.batch, cfg["dispatch"])
        self.created = time.time()
        self.t_start = self.t_end = None
        self.state, self.error = "preparing", None
        self.ready = {}
        self.chunks = []
        self.done_samples = 0
        self.per = {d["id"]: {"chunks": 0, "samples": 0, "busy_s": 0.0} for d in self.devs}

    def view(self, chunks=True):
        v = {"id": self.id, "policy": self.policy, "state": self.state, "error": self.error, "total": self.total, "repeats": self.repeats, "batch": self.batch,
             "created": self.created, "t_start": self.t_start, "t_end": self.t_end, "done_samples": self.done_samples, "assigned": self.total - self.disp.remaining,
             "ready": self.ready, "devices": {k: dict(v, rate_est=round(self.disp.rate[k], 1)) for k, v in self.per.items()}}
        if chunks:
            v["chunks"] = self.chunks
        return v


class Manager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.devs = config.devices(cfg)
        self.lock = threading.RLock()
        self.samples = []            # 장치별 1초 표본 (수집 순서, seq 부여)
        self.seq = 0
        self.agent_seq = {n["name"]: 0 for n in cfg["nodes"]}
        self.agents = {n["name"]: {"ok": False, "error": "아직 연결 안 됨", "last": None, "health": None} for n in cfg["nodes"]}
        self.runs, self.active = {}, None
        self.started = time.time()
        inv = cfg.get("inventory", {})
        self.registry = NodeRegistry(heartbeat_sec=float(inv.get("heartbeat_sec", 1.0)), suspect_after=int(inv.get("suspect_after", 3)),
                                     down_after=int(inv.get("down_after", 10)))
        self.node_ids = {}
        for n in cfg["nodes"]:
            res = {}
            for d in n["devices"]:
                res[d["kind"].lower()] = res.get(d["kind"].lower(), 0) + 1
            info = self.registry.register(n["name"], urlparse(n["agent"]).hostname or n["name"], int(n.get("rdma_port", 0)), res,
                                          labels={"label": n["label"]})
            self.node_ids[n["name"]] = info.node_id
        threading.Thread(target=self._collector, daemon=True).start()

    # ------------------------------------------------------------ 수집기
    def _collector(self):
        while True:
            for n in self.cfg["nodes"]:
                a = self.agents[n["name"]]
                try:
                    r = net.call(f"{n['agent']}/api/samples?since={self.agent_seq[n['name']]}", timeout=3)
                    rows = r["samples"]
                    with self.lock:
                        for x in rows:
                            self.seq += 1
                            self.samples.append(dict(x, node=n["name"], aseq=x["seq"], seq=self.seq))
                        if rows:
                            self.agent_seq[n["name"]] = rows[-1]["seq"]
                        elif r["last"] < self.agent_seq[n["name"]]:      # 에이전트가 다시 시작됨
                            self.agent_seq[n["name"]] = 0
                    a.update(ok=True, error=None, last=time.time())
                    with self.lock:
                        self.registry.heartbeat(self.node_ids[n["name"]])
                except (net.NetError, KeyError, ValueError) as e:
                    a.update(ok=False, error=str(e)[:200])
            with self.lock:
                self.registry.sweep()
            if len(self.samples) > 400000:
                with self.lock:
                    self.samples = self.samples[-200000:]
            time.sleep(0.5)

    def inventory(self, events=50):
        """노드 인벤토리: 노드별 상태(up·suspect·down)·자원 수·생존 신호 수, 상태별 노드 수, 최근 상태 전이."""
        with self.lock:
            st = self.registry.status()
            st["events"] = self.registry.events[-events:]
        names = {v: k for k, v in self.node_ids.items()}
        for n in st["nodes"]:
            n["node"] = names.get(n["node_id"], n["name"])
        return st

    def latest(self):
        last = {}
        with self.lock:
            for r in reversed(self.samples):
                if r["device"] not in last:
                    last[r["device"]] = r
                if len(last) == len(self.devs):
                    break
        return last

    def series(self, t0, t1):
        """[t0, t1] 1초 표본을 장치별 {t: util} 로."""
        out = {d["id"]: {} for d in self.devs}
        with self.lock:
            for r in self.samples:
                if t0 <= r["t"] <= t1 and r["device"] in out:
                    out[r["device"]][r["t"]] = r["util"]
        return out

    def aggregate(self, run):
        """제품 집계: 측정 구간의 풀 활용률 (1초 구간마다 전 장치 평균 → 구간 평균)."""
        if run.t_start is None or run.t_end is None:
            return None
        secs = window_seconds(run.t_start, run.t_end)
        ser = self.series(secs[0], secs[-1])
        per_sec, missing = [], 0
        for t in secs:
            vals = [ser[d["id"]].get(t) for d in self.devs]
            missing += sum(v is None for v in vals)
            vals = [v for v in vals if v is not None]
            per_sec.append(sum(vals) / len(vals) if vals else None)
        got = [v for v in per_sec if v is not None]
        per_dev = {}
        for d in self.devs:
            v = [ser[d["id"]][t] for t in secs if ser[d["id"]].get(t) is not None]
            per_dev[d["id"]] = round(sum(v) / len(v), 2) if v else None
        complete = missing == 0
        return {"seconds": len(secs), "first": secs[0], "last": secs[-1], "missing": missing, "complete": complete,
                "pool_util_pct": round(sum(got) / len(got), 2) if got else None, "per_device_pct": per_dev}

    # ------------------------------------------------------------ 작업 실행
    def start_run(self, policy="pool", repeats=None):
        with self.lock:
            if self.active and self.active.state in ("preparing", "running"):
                raise RuntimeError(f"실행 중인 작업이 있습니다: {self.active.id}")
            if policy not in POLICIES:
                raise RuntimeError(f"모르는 분배 방식: {policy}")
            bad = [k for k, v in self.agents.items() if not v["ok"]]
            if bad:
                raise RuntimeError(f"노드 에이전트 응답 없음: {', '.join(bad)}")
            run = Run(self.cfg, policy, repeats)
            self.runs[run.id] = run
            self.active = run
        for n in self.cfg["nodes"]:
            try:
                net.call(f"{n['agent']}/api/workers", {"run": run.id, "manager": self.cfg["manager"]["url"], "devices": [d["id"] for d in n["devices"]]}, timeout=10)
            except net.NetError as e:
                self._fail(run, f"{n['name']} 작업 실행기 시작 실패: {e}")
                raise RuntimeError(run.error)
        log(f"[작업] {run.id} 시작 · 분배 {policy} · 샘플 {run.total:,}개 ({self.cfg['workload']['sample_set']:,} × {run.repeats}) · 장치 {len(run.devs)}개")
        return run

    def _fail(self, run, msg):
        with self.lock:
            if run.state in ("preparing", "running"):
                run.state, run.error = "failed", msg
                run.t_end = run.t_end or time.time()
        log(f"[작업] {run.id} 실패: {msg}")
        self._stop_workers()

    def _stop_workers(self):
        for n in self.cfg["nodes"]:
            try:
                net.call(f"{n['agent']}/api/workers/stop", {}, timeout=5)
            except net.NetError:
                pass

    def ready(self, run, dev, load_s):
        with self.lock:
            run.ready[dev] = {"t": time.time(), "load_s": load_s}
            if run.state == "preparing" and len(run.ready) == len(run.devs):
                run.t_start = time.time()
                run.state = "running"
                log(f"[작업] {run.id} 질의 시작 (모든 장치 모델 적재 완료)")

    def next(self, run, dev, done):
        now = time.time()
        with self.lock:
            if run.state == "preparing":
                return {"wait": 0.02}
            if run.state != "running":
                return {"finished": True}
            if done:
                ch = next((c for c in reversed(run.chunks) if c["id"] == done["id"]), None)
                if ch:
                    ch.update(t_start=done["t_start"], t_end=done["t_end"], busy_s=done.get("busy_s"), t_done=now)
                run.disp.report(dev, done, now)
                run.done_samples += int(done["count"])
                p = run.per[dev]
                p["chunks"] += 1
                p["samples"] += int(done["count"])
                p["busy_s"] = round(p["busy_s"] + float(done.get("busy_s") or 0), 4)
            ch = run.disp.assign(dev, now)
            if ch is None:
                if run.disp.finished():
                    run.t_end = now
                    run.state = "finished"
                    log(f"[작업] {run.id} 완료 · {run.done_samples:,}개 · 질의 {run.t_end - run.t_start:.1f}초")
                    threading.Thread(target=self._stop_workers, daemon=True).start()
                return {"finished": True}
            run.chunks.append({k: ch[k] for k in ("id", "device", "start", "count", "t", "rate", "why")})
            return {"chunk": {"id": ch["id"], "start": ch["start"], "count": ch["count"]}}


def make_handler(m):
    class H(net.JsonHandler):
        def run_of(self, rid):
            r = m.runs.get(rid)
            if not r:
                self.reply(404, {"error": "작업 없음"})
            return r

        def do_GET(self):
            path, q = self.parts()
            if path == "/api/health":
                return self.reply(200, {"component": COMPONENT, "version": VERSION, "host": socket.gethostname(), "simulated": m.cfg["simulated"], "started": m.started,
                                        "time": time.time(), "agents": m.agents, "active": m.active.id if m.active else None,
                                        "policies": list(POLICIES), "samples": len(m.samples), "nodes": m.inventory(events=0)["counts"]})
            if path == "/api/pool":
                nodes = []
                for n in m.cfg["nodes"]:
                    x = {"name": n["name"], "label": n["label"], "agent": n["agent"], "state": m.agents[n["name"]]}
                    try:
                        x["health"] = net.call(f"{n['agent']}/api/health", timeout=3)
                        x["devices"] = net.call(f"{n['agent']}/api/devices", timeout=3)["devices"]
                        x["prereq"] = net.call(f"{n['agent']}/api/prereq", timeout=20)
                    except net.NetError as e:
                        x["error"] = str(e)
                    nodes.append(x)
                return self.reply(200, {"pool": m.cfg["pool"], "manager": {"host": socket.gethostname(), "label": m.cfg["manager"]["label"], "version": VERSION, "time": time.time()},
                                        "simulated": m.cfg["simulated"], "nodes": nodes, "workload": m.cfg["workload"], "dispatch": m.cfg["dispatch"]})
            if path == "/api/inventory":
                return self.reply(200, m.inventory())
            if path == "/api/samples":
                since = int(q.get("since", 0))
                with m.lock:
                    rows = [r for r in m.samples[-50000:] if r["seq"] > since]
                return self.reply(200, {"samples": rows, "last": m.seq})
            if path == "/api/runs":
                return self.reply(200, {"runs": [r.view(chunks=False) for r in m.runs.values()]})
            if path.startswith("/api/runs/"):
                p = path.split("/")
                r = self.run_of(p[3])
                if not r:
                    return None
                if len(p) == 5 and p[4] == "aggregate":
                    return self.reply(200, m.aggregate(r) or {})
                return self.reply(200, r.view(chunks=q.get("chunks", "1") != "0"))
            if path == "/metrics":
                last = m.latest()
                L = ["# HELP okestro_pool_device_utilization_percent 장치 사용률(직전 1초)", "# TYPE okestro_pool_device_utilization_percent gauge"]
                vals = []
                for d in m.devs:
                    r = last.get(d["id"])
                    if r and r["util"] is not None:
                        vals.append(r["util"])
                        L.append(f'okestro_pool_device_utilization_percent{{node="{d["node"]}",device="{d["id"]}",kind="{d["kind"]}"}} {r["util"]}')
                L += ["# HELP okestro_pool_utilization_percent 풀 전체 자원 활용률(직전 1초, 전 장치 평균)", "# TYPE okestro_pool_utilization_percent gauge"]
                if vals:
                    L.append(f"okestro_pool_utilization_percent {sum(vals) / len(vals):.2f}")
                return self.reply(200, "\n".join(L) + "\n", "text/plain; version=0.0.4")
            return self.reply(404, {"error": "없음"})

        def do_POST(self):
            path, q = self.parts()
            try:
                b = self.body()
                if path == "/api/runs":
                    r = m.start_run(b.get("policy", "pool"), b.get("repeats"))
                    return self.reply(200, r.view(chunks=False))
                if path.startswith("/api/runs/"):
                    p = path.split("/")
                    r = self.run_of(p[3])
                    if not r:
                        return None
                    act = p[4] if len(p) > 4 else ""
                    if act == "ready":
                        m.ready(r, b["device"], b.get("load_s"))
                        return self.reply(200, {"ok": True})
                    if act == "next":
                        return self.reply(200, m.next(r, b["device"], b.get("done")))
                    if act == "fail":
                        m._fail(r, f"{b.get('device')}: {b.get('error')}")
                        return self.reply(200, {"ok": True})
                    if act == "abort":
                        m._fail(r, "시험 도구가 중단함")
                        return self.reply(200, {"ok": True})
            except RuntimeError as e:
                return self.reply(409, {"error": str(e)})
            except Exception as e:
                return self.reply(400, {"error": f"{type(e).__name__}: {e}"})
            return self.reply(404, {"error": "없음"})
    return H


def main():
    cfg = config.load()
    m = Manager(cfg)
    srv = ThreadingHTTPServer((cfg["manager"].get("listen", "0.0.0.0"), int(cfg["manager"]["port"])), make_handler(m))
    srv.daemon_threads = True
    log(f"[시작] {COMPONENT} v{VERSION} 자원 풀 관리자 :{cfg['manager']['port']} · 노드 {', '.join(n['name'] for n in cfg['nodes'])} · 장치 {len(m.devs)}개 · 분배 방식 {', '.join(POLICIES)}"
        + (" · 리허설(가상 장치)" if cfg["simulated"] else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
