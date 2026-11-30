# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""장치 작업 실행기(worker): 자원 풀 관리자에서 샘플 범위(청크)를 받아(pull) 장치에서 처리하고, 끝나면 결과를 보고하며 다음 청크를 받는다.

리허설에서는 노드 에이전트 안의 스레드로, 실제 서버에서는 장치마다 별도 프로세스로 돈다:
  python -m okestro_pool.worker --run RUN --device ID --manager URL --agent URL
"""
import argparse
import json
import sys
import threading
import time

from . import config, net
from .devices import BusyLedger
from .runners import RUNNERS


class Worker:
    def __init__(self, run_id, dev, manager, workload, ledger, log=print):
        self.run_id, self.dev, self.manager, self.w, self.ledger, self.log = run_id, dev, manager.rstrip("/"), workload, ledger, log
        self.runner = RUNNERS[dev["runner"]](dev, ledger, workload)
        self.stop_flag = threading.Event()
        self.state, self.error, self.chunks, self.samples = "loading", None, 0, 0

    def post(self, path, body):
        return net.call(f"{self.manager}/api/runs/{self.run_id}/{path}", dict(body, device=self.dev["id"]), timeout=30)

    def main(self):
        try:
            t = time.time()
            self.runner.load()
            self.post("ready", {"load_s": round(time.time() - t, 3)})
            self.state = "running"
            done = None
            while not self.stop_flag.is_set():
                r = self.post("next", {"done": done})
                done = None
                if r.get("finished"):
                    break
                if r.get("wait"):
                    time.sleep(float(r["wait"]))
                    continue
                ch = r["chunk"]
                t0, t1, busy = self.runner.run(ch["start"], ch["count"])
                done = {"id": ch["id"], "count": ch["count"], "t_start": t0, "t_end": t1, "busy_s": round(busy, 4)}
                self.chunks += 1
                self.samples += ch["count"]
            self.state = "finished"
        except Exception as e:     # 관리자에게 알리고 끝낸다
            self.state, self.error = "failed", f"{type(e).__name__}: {e}"
            self.log(f"[worker {self.dev['id']}] 실패: {self.error}")
            try:
                self.post("fail", {"error": self.error})
            except net.NetError:
                pass
        finally:
            self.runner.close()

    def start_thread(self):
        th = threading.Thread(target=self.main, daemon=True)
        th.start()
        return th


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--device", required=True)
    ap.add_argument("--manager", required=True)
    ap.add_argument("--agent", required=True)
    a = ap.parse_args()
    cfg = config.load()
    dev = next(d for d in config.devices(cfg) if d["id"] == a.device)
    ledger = BusyLedger()
    w = Worker(a.run, dev, a.manager, cfg["workload"], ledger, log=lambda s: print(s, file=sys.stderr, flush=True))

    def push():      # 장치 사용 시간 기록을 노드 에이전트에 보낸다 (sampling source 가 worker 인 장치)
        sent = 0.0
        while True:
            time.sleep(0.5)
            now = time.time()
            with ledger.lock:
                spans = [[s, e if e is not None else now] for s, e in ledger.spans if (e is None or e > sent)]
            if spans:
                try:
                    net.call(f"{a.agent.rstrip('/')}/api/busy", {"device": dev["id"], "spans": spans, "upto": now})
                    sent = now
                except net.NetError:
                    pass
    threading.Thread(target=push, daemon=True).start()
    w.main()
    time.sleep(0.6)
    print(json.dumps({"device": dev["id"], "state": w.state, "chunks": w.chunks, "samples": w.samples, "error": w.error}, ensure_ascii=False))
    sys.exit(0 if w.state == "finished" else 1)


if __name__ == "__main__":
    main()
