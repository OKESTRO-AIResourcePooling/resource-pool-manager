import json

import pytest

from okestro_pool import simulate

OPT = {"guided_factor": 2.0, "max_chunk_s": 6.0, "tail_s": 4.0, "ewma": 0.3, "rate_hint_sps": {"GPU": 500, "NPU": 300}}


def devs(gap=0.0):
    return [{"id": "g0", "kind": "GPU", "rate_sps": 800, "host_gap": gap}, {"id": "n0", "kind": "NPU", "rate_sps": 380, "host_gap": gap},
            {"id": "g1", "kind": "GPU", "rate_sps": 520, "host_gap": gap}]


def test_all_samples_processed_and_deterministic():
    a = simulate.simulate(devs(0.1), 30000, 64, OPT, "pool")
    b = simulate.simulate(devs(0.1), 30000, 64, OPT, "pool")
    assert a == b
    assert sum(d["samples"] for d in a["devices"].values()) == 30000


def test_pool_dispatch_beats_static_split():
    pool = simulate.simulate(devs(), 60000, 64, OPT, "pool")
    static = simulate.simulate(devs(), 60000, 64, OPT, "static")
    assert pool["pool_util_pct"] > 90 and static["pool_util_pct"] < 75
    assert pool["duration_s"] < static["duration_s"]


def test_host_gap_bounds_device_utilization():
    one = [{"id": "g0", "kind": "GPU", "rate_sps": 640, "host_gap": 0.25}]
    r = simulate.simulate(one, 640 * 20, 64, OPT, "pool")
    assert r["duration_s"] == pytest.approx(20 * 1.25, rel=1e-6)
    assert r["pool_util_pct"] == pytest.approx(100 / 1.25, abs=1.0)     # 연산 1 : 호스트 0.25


def test_cli_uses_repo_conf(pool_home, capsys):
    assert simulate.main(["--repeats", "1", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert [r["policy"] for r in res] == ["pool", "static"]
    assert res[0]["total"] == 10833 and res[0]["pool_util_pct"] > res[1]["pool_util_pct"]
    assert simulate.main(["--repeats", "1", "--policy", "pool"]) == 0
    assert "실제 장비 성능 아님" in capsys.readouterr().out
