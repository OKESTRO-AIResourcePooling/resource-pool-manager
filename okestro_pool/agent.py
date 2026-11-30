# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""노드 에이전트 (AI반도체 노드: 시험용 서버 1-2·1-3).

- 장치 사용률을 1초마다(정각 초 경계) 읽어 표본으로 쌓는다. 표본 t 는 (t-1, t] 1초 구간의 값이다.
- 자원 풀 관리자의 요청으로 장치마다 작업 실행기(worker)를 띄운다.
- HTTP: /api/health, /api/devices, /api/samples?since=N, /api/prereq, /metrics, POST /api/workers, /api/workers/stop, /api/busy

  python -m okestro_pool.agent --node pool-gpu-npu-01
"""
import argparse
import collections
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

from . import COMPONENT, VERSION, config, net
from .devices import BusyLedger, FuriosaSmi, NvidiaSmiStream
from .worker import Worker


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Agent:
    def __init__(self, cfg, node_name):
        self.cfg, self.node = cfg, config.node(cfg, node_name)
        self.devs = [dict(d, node=self.node["name"], node_label=self.node["label"]) for d in self.node["devices"]]
        self.ledgers = {d["id"]: BusyLedger() for d in self.devs}
        self.samples = collections.deque(maxlen=7200 * max(1, len(self.devs)))
        self.seq = 0
        self.lock = threading.Lock()
        self.workers = {}           # device id -> Worker(스레드) 또는 Popen(프로세스)
        self.run_id = None
        self.started = time.time()
        self.nvsmi = NvidiaSmiStream(cfg["sampling"]["nvidia_smi"]) if any(d["source"] == "nvidia-smi" for d in self.devs) else None
        fs = cfg["sampling"].get("furiosa_smi")
        self.fsmi = FuriosaSmi(fs) if fs and any(d["source"] == "furiosa-smi" for d in self.devs) else None
        threading.Thread(target=self._sampler, daemon=True).start()

    # ------------------------------------------------------------ 1초 표본
    def _read(self, d, t):
        src = d["source"]
        mem = None
        if src == "nvidia-smi":
            v = self.nvsmi.read(d["index"]) if self.nvsmi else None
            if v is None:
                return None, None, (self.nvsmi.error if self.nvsmi else "nvidia-smi 없음")
            return v["util"], v["mem_used"], None
        if src == "furiosa-smi":
            v = self.fsmi.read(d["index"]) if self.fsmi else None
            return (v["util"], None, None) if v else (None, None, (self.fsmi.error if self.fsmi else "furiosa_smi 설정 없음"))
        # worker / virtual: 장치 사용 시간 기록
        util = self.ledgers[d["id"]].busy(t - 1.0, t) * 100.0
        if src == "virtual":
            w = self.workers.get(d["id"])
            mem = getattr(getattr(w, "runner", None), "mem", 0) if w else 0
        return util, mem, None

    def _sampler(self):
        nxt = int(time.time()) + 1
        while True:
            time.sleep(max(0.0, nxt - time.time()) + 0.02)    # 정각 초 경계 직후 (실행기의 사용 시간 보고를 조금 기다림)
            t = nxt
            nxt += 1
            if time.time() - t > 5:       # 오래 멈췄으면 지금 시각으로 맞춘다
                nxt = int(time.time()) + 1
            rows = []
            for d in self.devs:
                util, mem, err = self._read(d, t)
                rows.append({"t": t, "device": d["id"], "util": None if util is None else round(util, 1), "mem_used_mib": mem, "src": d["source"], "error": err})
            with self.lock:
                for r in rows:
                    self.seq += 1
                    r["seq"] = self.seq
                    self.samples.append(r)

    # ------------------------------------------------------------ 작업 실행기
    def start_workers(self, run_id, manager, devices):
        with self.lock:
            busy = [k for k, w in self.workers.items() if self._alive(w)]
            if busy:
                raise RuntimeError(f"실행 중인 작업 실행기가 있습니다: {', '.join(busy)}")
            self.workers = {}
            self.run_id = run_id
        started = []
        for d in self.devs:
            if devices and d["id"] not in devices:
                continue
            if d["runner"] == "virtual":
                w = Worker(run_id, d, manager, self.cfg["workload"], self.ledgers[d["id"]], log=log)
                w.thread = w.start_thread()
            else:
                py = os.path.join(config.root(), ".venv", "bin", "python")
                argv = [py if os.path.exists(py) else sys.executable, "-m", "okestro_pool.worker", "--run", run_id, "--device", d["id"],
                        "--manager", manager, "--agent", f"http://127.0.0.1:{self.node['port']}"]
                os.makedirs(os.path.join(config.root(), "logs"), exist_ok=True)
                lf = open(os.path.join(config.root(), "logs", f"worker-{d['id'].replace('/', '_')}.log"), "a")
                w = subprocess.Popen(argv, cwd=config.root(), stdout=lf, stderr=subprocess.STDOUT, env=dict(os.environ, PYTHONUNBUFFERED="1"))
            self.workers[d["id"]] = w
            started.append(d["id"])
        log(f"[작업 실행기] 실행 {run_id}: {', '.join(started)}")
        return started

    @staticmethod
    def _alive(w):
        if hasattr(w, "poll"):
            return w.poll() is None
        return w.thread.is_alive()

    def stop_workers(self):
        for k, w in list(self.workers.items()):
            if hasattr(w, "poll"):
                if w.poll() is None:
                    w.terminate()
            else:
                w.stop_flag.set()
        return list(self.workers)

    def worker_state(self):
        out = {}
        for k, w in self.workers.items():
            if hasattr(w, "poll"):
                out[k] = {"state": "running" if w.poll() is None else f"exit {w.returncode}"}
            else:
                out[k] = {"state": w.state, "chunks": w.chunks, "samples": w.samples, "error": w.error}
        return out

    # ------------------------------------------------------------ 준비 상태
    def prereq(self):
        """이 노드의 벤치마크 데이터셋·레퍼런스 모델·장치 런타임 준비 상태."""
        if self.cfg["simulated"]:
            return {"simulated": True, "items": [{"name": "데이터셋·모델", "ok": None, "detail": "리허설(가상 장치)은 데이터셋·모델을 읽지 않음. 실서버에서 setup-node 로 준비·확인"}]}
        w = self.cfg["workload"]
        dd = config.expand(w["data_dir"])
        items = []
        for key, label in (("dataset", "SQuAD v1.1 dev"), ("vocab", "vocab.txt"), ("model", "레퍼런스 모델(model.pytorch)"), ("features", "전처리 샘플(seq 384)")):
            p = os.path.join(dd, w["files"][key])
            ok = os.path.isfile(p) and os.path.getsize(p) > 0
            det = f"{p} ({os.path.getsize(p) / 2**20:.1f} MiB)" if ok else f"{p} 없음"
            if ok and key == "features":
                try:
                    import numpy as np
                    n = int(np.load(p)["input_ids"].shape[0])
                    det += f", 샘플 {n:,}개"
                    ok = n == int(w["sample_set"])
                    if not ok:
                        det += f" (기대 {int(w['sample_set']):,}개)"
                except Exception as e:
                    ok, det = False, f"{p} 읽기 실패: {e}"
            items.append({"name": label, "ok": ok, "detail": det})
        kinds = {d["runner"] for d in self.devs}
        if "torch-cuda" in kinds:
            o = subprocess.run([sys.executable, "-c", "import torch,transformers;print(torch.__version__,transformers.__version__,torch.cuda.device_count())"], capture_output=True, text=True)
            items.append({"name": "GPU 실행기(PyTorch·transformers)", "ok": o.returncode == 0, "detail": o.stdout.strip() or (o.stderr.strip().splitlines() or ["실행 실패"])[-1][-200:]})
            items.append({"name": "nvidia-smi", "ok": bool(shutil.which("nvidia-smi")) and not (self.nvsmi and self.nvsmi.error), "detail": (self.nvsmi.error if self.nvsmi and self.nvsmi.error else shutil.which("nvidia-smi") or "없음")})
        if "furiosa" in kinds:
            items.append({"name": "RNGD 실행 명령", "ok": bool(w.get("furiosa_command")), "detail": " ".join(w.get("furiosa_command") or []) or "workload.furiosa_command 미설정"})
        return {"simulated": False, "items": items}

    def device_view(self):
        last = {}
        with self.lock:
            for r in reversed(self.samples):
                if r["device"] not in last:
                    last[r["device"]] = r
                if len(last) == len(self.devs):
                    break
        out = []
        for d in self.devs:
            r = last.get(d["id"], {})
            v = {k: d.get(k) for k in ("id", "short", "kind", "vendor", "product", "index", "mem_mib", "source", "runner", "node", "node_label")}
            v.update(util=r.get("util"), mem_used_mib=r.get("mem_used_mib"), t=r.get("t"), error=r.get("error"))
            out.append(v)
        return out


def make_handler(ag):
    class H(net.JsonHandler):
        def do_GET(self):
            path, q = self.parts()
            if path == "/api/health":
                return self.reply(200, {"component": COMPONENT + "-agent", "version": VERSION, "node": ag.node["name"], "label": ag.node["label"], "host": socket.gethostname(),
                                        "simulated": ag.cfg["simulated"], "started": ag.started, "time": time.time(), "run": ag.run_id, "workers": ag.worker_state()})
            if path == "/api/devices":
                return self.reply(200, {"node": ag.node["name"], "devices": ag.device_view(), "time": time.time()})
            if path == "/api/samples":
                since = int(q.get("since", 0))
                with ag.lock:
                    rows = [r for r in ag.samples if r["seq"] > since][:20000]
                return self.reply(200, {"node": ag.node["name"], "samples": rows, "last": ag.seq})
            if path == "/api/prereq":
                return self.reply(200, ag.prereq())
            if path == "/metrics":
                L = ["# HELP okestro_pool_device_utilization_percent 장치 사용률(직전 1초)", "# TYPE okestro_pool_device_utilization_percent gauge"]
                for d in ag.device_view():
                    if d["util"] is not None:
                        L.append(f'okestro_pool_device_utilization_percent{{node="{d["node"]}",device="{d["id"]}",kind="{d["kind"]}",product="{d["product"]}"}} {d["util"]}')
                return self.reply(200, "\n".join(L) + "\n", "text/plain; version=0.0.4")
            return self.reply(404, {"error": "없음"})

        def do_POST(self):
            path, q = self.parts()
            try:
                b = self.body()
                if path == "/api/workers":
                    return self.reply(200, {"started": ag.start_workers(b["run"], b["manager"], b.get("devices"))})
                if path == "/api/workers/stop":
                    return self.reply(200, {"stopped": ag.stop_workers()})
                if path == "/api/busy":
                    led = ag.ledgers.get(b.get("device"))
                    if not led:
                        return self.reply(404, {"error": "모르는 장치"})
                    for s, e in b.get("spans", []):
                        led.upsert(float(s), float(e))
                    return self.reply(200, {"ok": True})
            except Exception as e:
                return self.reply(400, {"error": f"{type(e).__name__}: {e}"})
            return self.reply(404, {"error": "없음"})
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--node", required=True)
    a = ap.parse_args()
    cfg = config.load()
    ag = Agent(cfg, a.node)
    srv = ThreadingHTTPServer((ag.node.get("listen", "0.0.0.0"), int(ag.node["port"])), make_handler(ag))
    srv.daemon_threads = True
    devs = ", ".join(f"{d['short']}({d['product']}, {d['source']})" for d in ag.devs)
    log(f"[시작] {COMPONENT}-agent v{VERSION} 노드 {ag.node['name']} ({ag.node['label']}) :{ag.node['port']} · 장치 {devs}" + (" · 리허설(가상 장치)" if cfg["simulated"] else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        ag.stop_workers()


if __name__ == "__main__":
    main()
