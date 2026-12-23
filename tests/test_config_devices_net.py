import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from okestro_pool import config, net
from okestro_pool.devices import BusyLedger


def test_load_real_config(pool_home):
    cfg = config.load()
    assert cfg["simulated"] is False
    devs = config.devices(cfg)
    assert len(devs) == cfg["expected"]["devices"] == 4
    assert {d["kind"] for d in devs} == {"GPU", "NPU"}
    assert config.node(cfg, "pool-gpu-01")["label"] == "시험용 서버 1-3"
    with pytest.raises(KeyError):
        config.node(cfg, "nope")


def test_rehearsal_overlay_uses_local_agents_and_virtual_devices(pool_home, monkeypatch):
    monkeypatch.setenv("POOL_MODE", "rehearsal")
    cfg = config.load()
    assert cfg["simulated"] is True and cfg["manager"]["url"].startswith("http://127.0.0.1:")
    assert all(n["agent"].startswith("http://127.0.0.1:") for n in cfg["nodes"])
    assert all(d["runner"] == "virtual" and d["source"] == "virtual" and d["virtual"]["rate_sps"] > 0 for d in config.devices(cfg))


def test_env_local_enables_rehearsal(pool_home):
    (pool_home / "conf" / "env.local").write_text("export POOL_MODE=rehearsal\n")
    assert config.rehearsal()


def broken(pool_home, change):
    """conf/pool.json 을 change(설정)로 바꿔 쓰고, 읽을 때의 오류 메시지를 돌려준다."""
    p = pool_home / "conf" / "pool.json"
    cfg = json.loads(p.read_text(encoding="utf-8"))
    change(cfg)
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(config.ConfigError) as e:
        config.load()
    return str(e.value)


@pytest.mark.parametrize("change, message", [
    (lambda c: c.pop("workload"), "workload: 필수 키 없음"),
    (lambda c: c["manager"].pop("url"), "manager.url: 필수 키 없음"),
    (lambda c: c["manager"].update(port="9111"), 'manager.port: 1~65535 범위의 정수 필요 (현재 "9111")'),
    (lambda c: c["nodes"][1].update(port=70000), "nodes[1].port: 1~65535 범위의 정수 필요 (현재 70000)"),
    (lambda c: c["nodes"][0]["devices"][1].pop("id"), "nodes[0].devices[1].id: 필수 키 없음"),
    (lambda c: c["nodes"][0].update(devices=[]), "nodes[0].devices: 비어 있지 않은 배열 필요 (현재 [])"),
    (lambda c: c["nodes"].append("node-x"), 'nodes[2]: 객체 필요 (현재 "node-x")'),
    (lambda c: c["workload"].update(batch=0), "workload.batch: 1 이상의 정수 필요 (현재 0)"),
    (lambda c: c["workload"].update(repeats=True), "workload.repeats: 1 이상의 정수 필요 (현재 true)"),
    (lambda c: c["nodes"][1].update(name="pool-gpu-npu-01"), "nodes[1].name: nodes[0].name 값과 중복 (pool-gpu-npu-01)"),
    (lambda c: c["nodes"][1]["devices"][1].update(id="pool-gpu-01/gpu0"), "nodes[1].devices[1].id: nodes[1].devices[0].id 값과 중복"),
])
def test_config_error_names_the_key(pool_home, change, message):
    err = broken(pool_home, change)
    assert err.startswith("conf/pool.json 설정 오류 1건") and message in err


def test_config_error_lists_every_problem(pool_home):
    err = broken(pool_home, lambda c: (c.pop("pool"), c["manager"].pop("label"), c["workload"].update(batch="64")))
    assert "설정 오류 3건" in err
    assert all(k in err for k in ("pool: ", "manager.label: ", "workload.batch: "))


def test_config_rejects_non_object_and_broken_json(pool_home):
    p = pool_home / "conf" / "pool.json"
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="최상위: 객체 필요"):
        config.load()
    p.write_text('{\n  "pool": \n}', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="conf/pool.json JSON 형식 오류: 3행"):
        config.load()


def test_busy_ledger_fraction_over_window():
    led = BusyLedger()
    b = float(int(time.time()) - 100)        # 오래된 구간(keep_s 밖)은 정리되므로 최근 시각을 쓴다
    led.upsert(b + 0.0, b + 0.4)
    led.upsert(b + 0.8, b + 1.5)
    assert led.busy(b, b + 1) == pytest.approx(0.6)
    assert led.busy(b + 1, b + 2) == pytest.approx(0.5)
    led.upsert(b + 0.8, b + 1.9)             # 같은 시작 시각의 구간은 끝 시각만 갱신
    assert led.busy(b + 1, b + 2) == pytest.approx(0.9)
    assert led.busy(b + 10, b + 11) == 0.0


def test_busy_ledger_drops_spans_older_than_keep():
    led = BusyLedger(keep_s=60)
    led.upsert(10.0, 10.5)
    led.upsert(time.time() - 1, time.time() - 0.5)
    led.busy(0, 1)
    assert len(led.spans) == 1


def test_busy_ledger_open_span_counts_until_now():
    led = BusyLedger()
    t = time.time()
    led.begin(t - 0.5)
    assert led.busy(t - 1.0, t) == pytest.approx(0.5, abs=0.05)
    led.end(t)
    assert led.spans[-1][1] == t


def test_json_call_and_handler_roundtrip():
    class H(net.JsonHandler):
        def do_GET(self):
            path, q = self.parts()
            return self.reply(200, {"path": path, "q": q}) if path == "/ok" else self.reply(404, {"error": "없음"})

        def do_POST(self):
            return self.reply(200, {"echo": self.body()})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert net.call(f"{url}/ok?a=1") == {"path": "/ok", "q": {"a": "1"}}
        assert net.call(f"{url}/x", {"한글": [1, 2]}) == {"echo": {"한글": [1, 2]}}
        with pytest.raises(net.NetError, match="404 없음"):
            net.call(f"{url}/missing")
    finally:
        srv.shutdown()
