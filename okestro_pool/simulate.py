# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""디스패처 가상 시간 시뮬레이터: 서버 없이 분배 방식별 Pool 전체 자원 활용률을 미리 계산한다.

장치마다 처리량(rate_sps), 배치 사이 호스트 쪽 시간 비율(host_gap), 처리 시간 흔들림(jitter, seed)을 주면
리허설 가상 장치(runners.VirtualRunner)와 같은 규칙으로 배치를 처리하는 과정을 가상 시간으로 흉내 내고,
실제 디스패처(dispatcher.POLICIES)에 청크를 받아 간다. 활용률은 시험 도구와 같은 정의로 계산한다.

    Pool 전체 자원 활용률 = Σ(장치별 1초 사용률) ÷ (장치 수 × 1초 구간 수)
    1초 구간: 측정 구간(질의 시작 ~ 마지막 샘플 완료)과 겹치는 구간 모두

관리자·에이전트 사이 통신 시간과 표본 시각의 어긋남은 넣지 않으므로, 실제 실행보다 조금 높게 나올 수 있다.

    python -m okestro_pool.simulate                       # conf/pool.json 장치 + conf/rehearsal.json 가정값, 두 방식 비교
    python -m okestro_pool.simulate --repeats 2 --json
"""
import argparse
import heapq
import json
import math
import random
import sys
import unicodedata

from .dispatcher import POLICIES


def _pad(text, width, right=False):
    """한글 폭(2칸)을 고려한 맞춤."""
    text = str(text)
    gap = max(0, width - sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text))
    return " " * gap + text if right else text + " " * gap


def _busy_in(spans, t0, t1):
    tot = 0.0
    for s, e in spans:
        if e > t0 and s < t1:
            tot += min(e, t1) - max(s, t0)
    return tot


def simulate(devices, total, batch, dispatch, policy="pool", start=0.0):
    """devices: [{"id", "kind", "rate_sps", "host_gap"?, "jitter"?, "seed"?}]. 결과: 측정 구간·장치별 사용 구간·활용률."""
    disp = POLICIES[policy](total, [{"id": d["id"], "kind": d["kind"]} for d in devices], batch, dispatch)
    spec = {d["id"]: d for d in devices}
    rng = {d["id"]: random.Random(d.get("seed", 1)) for d in devices}
    spans = {d["id"]: [] for d in devices}
    per = {d["id"]: {"chunks": 0, "samples": 0} for d in devices}
    q = [(start, i, d["id"], None) for i, d in enumerate(devices)]
    heapq.heapify(q)
    t_end = start
    while q:
        now, order, dev, done = heapq.heappop(q)
        if done:
            disp.report(dev, done, now)
            per[dev]["chunks"] += 1
            per[dev]["samples"] += done["count"]
        ch = disp.assign(dev, now)
        if ch is None:
            t_end = max(t_end, now)
            continue
        s = spec[dev]
        t, left = now, ch["count"]
        while left > 0:                       # runners.VirtualRunner.run 과 같은 규칙
            n = min(batch, left)
            comp = n / float(s["rate_sps"]) * max(0.5, 1.0 + rng[dev].gauss(0, s.get("jitter", 0.0)))
            spans[dev].append((t, t + comp))
            t += comp + comp * float(s.get("host_gap", 0.0))
            left -= n
        heapq.heappush(q, (t, order, dev, {"id": ch["id"], "count": ch["count"], "t_start": now, "t_end": t}))
    secs = list(range(int(math.floor(start)) + 1, int(math.ceil(t_end)) + 1))
    per_dev = {}
    for d in devices:
        vals = [_busy_in(spans[d["id"]], t - 1, t) * 100.0 for t in secs]
        per_dev[d["id"]] = dict(per[d["id"]], mean_pct=round(sum(vals) / len(vals), 2) if vals else None)
    pool = sum(v["mean_pct"] for v in per_dev.values()) / len(per_dev) if secs else None
    return {"policy": policy, "total": total, "t_start": start, "t_end": t_end, "duration_s": round(t_end - start, 3),
            "seconds": len(secs), "pool_util_pct": None if pool is None else round(pool, 2), "devices": per_dev}


def devices_from_conf(cfg, rehearsal):
    """conf/pool.json 장치에 conf/rehearsal.json 의 가상 장치 값(처리량 등)을 붙인다."""
    out = []
    for n in cfg["nodes"]:
        for d in n["devices"]:
            v = rehearsal["devices"][d["id"]]
            out.append({"id": d["id"], "short": d.get("short", d["id"]), "kind": d["kind"], "rate_sps": v["rate_sps"],
                        "host_gap": v.get("host_gap", 0.0), "jitter": v.get("jitter", 0.0), "seed": v.get("seed", 1)})
    return out


def main(argv=None):
    from . import config
    ap = argparse.ArgumentParser(prog="okestro-pool-sim", description="자원 풀 디스패처 가상 시간 시뮬레이터")
    ap.add_argument("--policy", action="append", choices=sorted(POLICIES), help="분배 방식 (여러 번 지정 가능, 기본: 모두)")
    ap.add_argument("--repeats", type=int, default=None, help="샘플 집합 반복 수 (기본: conf/pool.json)")
    ap.add_argument("--json", action="store_true", help="JSON 으로 출력")
    a = ap.parse_args(argv)
    cfg = config._read("pool.json")
    reh = config._read("rehearsal.json")
    w = cfg["workload"]
    total = int(w["sample_set"]) * int(a.repeats or w["repeats"])
    devs = devices_from_conf(cfg, reh)
    res = [simulate(devs, total, int(w["batch"]), cfg["dispatch"], p) for p in (a.policy or ["pool", "static"])]
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    short = {d["id"]: d["short"] for d in devs}
    print(f"가상 시간 시뮬레이션: 샘플 {total:,}개, 배치 {w['batch']}, 장치 {len(devs)}개 (conf/rehearsal.json 가정값, 실제 장비 성능 아님)")
    cols = [("분배 방식", 10, False), ("질의 시간", 11, True), ("1초 구간", 9, True), ("풀 활용률", 11, True)]
    print("  " + "".join(_pad(t, w, r) for t, w, r in cols) + "   장치별 평균 사용률")
    for r in res:
        per = "  ".join(f"{short[k]} {v['mean_pct']:.1f}%" for k, v in r["devices"].items())
        vals = [r["policy"], f"{r['duration_s']:.1f}초", r["seconds"], f"{r['pool_util_pct']:.2f}%"]
        print("  " + "".join(_pad(v, w, right) for v, (_, w, right) in zip(vals, cols)) + "   " + per)
    return 0


if __name__ == "__main__":
    sys.exit(main())
