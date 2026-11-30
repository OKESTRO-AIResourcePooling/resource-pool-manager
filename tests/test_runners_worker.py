import time

import pytest

from okestro_pool.devices import BusyLedger
from okestro_pool.dispatcher import PoolDispatcher
from okestro_pool.runners import RUNNERS, FuriosaRunner, VirtualRunner
from okestro_pool.worker import Worker

WL = {"batch": 32, "repeats": 1, "sample_set": 256}
VDEV = {"id": "v/gpu0", "kind": "GPU", "runner": "virtual",
        "virtual": {"rate_sps": 4000, "host_gap": 0.25, "load_s": 0.0, "jitter": 0.0, "seed": 1, "mem_used_mib": 100}}


def test_virtual_runner_records_busy_time_and_host_gap():
    led = BusyLedger()
    r = VirtualRunner(VDEV, led, WL)
    r.load()
    t0, t1, busy = r.run(0, 128)
    assert r.mem == 100
    comp = 128 / 4000
    assert busy >= comp * 0.9                          # 장치 연산 시간(가정 처리량)
    assert t1 - t0 >= busy + 0.25 * comp * 0.9         # 배치 사이 호스트 쪽 시간에는 장치가 논다
    assert len(led.spans) == 4 and all(e is not None for _, e in led.spans)


def test_furiosa_runner_refuses_without_command():
    with pytest.raises(RuntimeError, match="furiosa_command"):
        FuriosaRunner({"index": 0}, BusyLedger(), dict(WL, furiosa_command=None)).load()
    assert set(RUNNERS) == {"virtual", "torch-cuda", "furiosa"}


class LocalWorker(Worker):
    """관리자 HTTP 대신 같은 프로세스의 디스패처와 말하는 실행기 (시험용)."""

    def __init__(self, disp, **kw):
        super().__init__(manager="http://unused", **kw)
        self.disp, self.calls = disp, []

    def post(self, path, body):
        self.calls.append(path)
        if path == "ready":
            return {"ok": True}
        if path == "next":
            if body.get("done"):
                self.disp.report(self.dev["id"], body["done"], time.time())
            ch = self.disp.assign(self.dev["id"], time.time())
            return {"finished": True} if ch is None else {"chunk": {k: ch[k] for k in ("id", "start", "count")}}
        return {"ok": True}


def test_worker_pulls_chunks_until_finished():
    disp = PoolDispatcher(256, [{"id": "v/gpu0", "kind": "GPU"}], 32, {})
    w = LocalWorker(disp, run_id="r1", dev=VDEV, workload=WL, ledger=BusyLedger(), log=lambda *a: None)
    w.main()
    assert w.state == "finished" and w.samples == 256 and disp.finished()
    assert w.calls[0] == "ready" and w.calls.count("next") == w.chunks + 1


def test_worker_reports_failure():
    class Boom(LocalWorker):
        def post(self, path, body):
            if path == "next":
                raise RuntimeError("관리자 오류")
            return super().post(path, body)

    w = Boom(PoolDispatcher(64, [{"id": "v/gpu0", "kind": "GPU"}], 32, {}), run_id="r", dev=VDEV, workload=WL, ledger=BusyLedger(), log=lambda *a: None)
    w.main()
    assert w.state == "failed" and "관리자 오류" in w.error and w.calls[-1] == "fail"
