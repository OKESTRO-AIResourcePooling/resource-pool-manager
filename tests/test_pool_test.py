import json
import time

import pytest

from livepool import make_cfg, start
from pool_test import cli


def synthetic_run():
    devs = [{"id": "d1", "short": "D1", "node": "n", "product": "p", "source": "virtual"},
            {"id": "d2", "short": "D2", "node": "n", "product": "p", "source": "virtual"}]
    util = {"d1": {100: 0, 101: 80, 102: 90, 103: 100, 104: 50}, "d2": {100: 10, 101: 60, 102: None, 103: 70, 104: 30}}
    samples = [{"t": t, "device": d, "util": v} for d, row in util.items() for t, v in row.items()]
    run = {"id": "r", "created": 99.5, "t_start": 100.2, "t_end": 103.5, "done_samples": 10,
           "devices": {"d1": {"samples": 6, "chunks": 2}, "d2": {"samples": 4, "chunks": 1}}}
    return {"run": run, "devices": devs, "samples": samples, "policy": "pool", "workload": {"name": "w"}, "aggregate": {"pool_util_pct": 60.0}}


def test_compute_follows_definition_and_counts_missing_as_zero():
    c = cli.compute(synthetic_run())
    assert c["secs"] == [101, 102, 103, 104]            # 측정 구간과 겹치는 1초 구간 모두
    assert c["missing"] == 1 and c["expected"] == 8
    assert c["pool"] == pytest.approx((80 + 90 + 100 + 50 + 60 + 70 + 30) / 8)
    assert c["per_dev"]["d2"]["mean"] == pytest.approx((60 + 70 + 30) / 3)
    assert c["full"] == pytest.approx(490 / 10) and c["full_secs"] == 5    # 참고: 모델 적재 포함


def test_report_marks_missing_samples_as_not_met(pool_home, capsys):
    (pool_home / "results").mkdir()
    (pool_home / "results" / "run.json").write_text(json.dumps(synthetic_run()))
    assert cli.main(["report"]) == 0
    rep = json.loads((pool_home / "results" / "report.json").read_text())
    assert rep["pool_util_pct"] == 60.0 and rep["product_match"] is True
    assert rep["verdict"] is False and rep["missing"] == 1      # 60% < 70%, 누락 표본 있음
    assert "미충족" in capsys.readouterr().out


def test_check_run_report_against_live_pool(pool_home, capsys):
    cfg = make_cfg(sample_set=1600, repeats=2)
    m, url, servers = start(cfg)
    try:
        conf = {k: v for k, v in cfg.items() if k != "simulated"}
        (pool_home / "conf" / "pool.json").write_text(json.dumps(conf, ensure_ascii=False))
        time.sleep(1.2)                                    # 장치별 첫 1초 표본
        assert cli.main(["check"]) == 0, capsys.readouterr().out
        assert cli.main(["run"]) == 0
        assert cli.main(["report"]) == 0
        out = capsys.readouterr().out
        rep = json.loads((pool_home / "results" / "report.json").read_text())
        run = json.loads((pool_home / "results" / "run.json").read_text())
        assert run["run"]["done_samples"] == 3200 and rep["missing"] == 0
        assert rep["product_match"] is True and 0 < rep["pool_util_pct"] <= 100
        assert "Pool 전체 자원 활용률" in out and "판정" in out
        assert cli.main(["clean"]) == 0 and not list((pool_home / "results").glob("*.json"))
    finally:
        for s in servers:
            s.shutdown()
