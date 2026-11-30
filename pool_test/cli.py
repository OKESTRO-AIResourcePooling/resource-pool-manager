# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""시험항목 1 시험 도구 명령: check / run / report / clean / snapshot.

시험 도구는 자원 풀 관리자(제품)에 벤치마크 작업을 제출하고, 관리자가 모은 장치별 1초 사용률 원자료를 받아
Pool 전체 자원 활용률을 스스로 다시 계산해 판정한다. 장치에 일을 어떻게 나눌지는 정하지 않는다.
"""
import argparse
import datetime
import json
import math
import os
import sys
import time

from okestro_pool import config, net

from . import VERSION
from .tables import kv, rule, table


def results_dir():
    return os.path.join(config.root(), "results")


SIM_NOTE = "리허설(가상 장치) — conf/rehearsal.json 가정값으로 동작, 실제 장비 성능이 아님. 정식 시험은 시험용 서버 1-1~1-3에서 수행"
POLICY_TEXT = {"pool": "pool (자원 풀 디스패처: 처리량 비례 동적 분배 + 꼬리 균형)", "static": "static (비교용: 정적 균등 분할)"}
CLOCK_LIMIT_MS = 100


def out(*a):
    print(*a, flush=True)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def hms(t, ms=False):
    s = time.strftime("%H:%M:%S", time.localtime(t))
    return s + (f".{int((t % 1) * 10)}" if ms else "")


def save(name, data):
    os.makedirs(results_dir(), exist_ok=True)
    with open(os.path.join(results_dir(), name), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def load(name):
    p = os.path.join(results_dir(), name)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def pct(v, d=1):
    return "–" if v is None else f"{v:.{d}f}%"


def murl(cfg):
    return cfg["manager"]["url"].rstrip("/")


def events_file():
    p = os.environ.get("POOL_EVENTS")
    return open(p, "a", encoding="utf-8") if p else None


def emit(ev_f, **ev):
    if ev_f:
        ev_f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        ev_f.flush()


def kinds_text(kinds):
    return ", ".join(f"{k} {v}개" for k, v in sorted(kinds.items()))


# ---------------------------------------------------------------- check
def clock_offset(url):
    """에이전트 시각 - 이 서버 시각 (왕복 시간의 가운데 기준), ms."""
    t0 = time.time()
    h = net.call(f"{url}/api/health", timeout=3)
    t1 = time.time()
    return (h["time"] - (t0 + t1) / 2) * 1000, (t1 - t0) * 1000


def check(_a):
    cfg = config.load()
    w = cfg["workload"]
    out(rule(f"[환경 확인] 자원 풀 · AI반도체 · 벤치마크 데이터셋·레퍼런스 모델  (pool-util-test v{VERSION})"))
    problems = []
    try:
        mh = net.call(f"{murl(cfg)}/api/health", timeout=5)
        pool = net.call(f"{murl(cfg)}/api/pool", timeout=60)
    except net.NetError as e:
        out(kv("자원 풀 관리자", f"응답 없음 ({e})"))
        out("")
        out(kv("확인 결과", "준비 안 됨 — 자원 풀 관리자가 실행 중이 아님 (./okestro-pool start)"))
        save("check.json", {"time": now_iso(), "manager": None, "problems": ["자원 풀 관리자 응답 없음"], "simulated": cfg["simulated"]})
        return 1
    sim = bool(mh.get("simulated"))
    out(kv("자원 풀 관리자", f"실행 중 ({mh['component']} v{mh['version']}, {cfg['manager']['label']} {mh['host']}, 주소 {murl(cfg)})"))
    if sim:
        out(kv("장치 종류", SIM_NOTE))
    out("")
    out("  ▶ 자원 풀 노드 (노드 에이전트)")
    node_rows, nodes = [], []
    for n in pool["nodes"]:
        h = n.get("health")
        off = rtt = None
        if h:
            try:
                off, rtt = clock_offset(config.node(cfg, n["name"])["agent"].rstrip("/"))
            except net.NetError:
                pass
        ok = bool(h) and n["state"]["ok"]
        if not ok:
            problems.append(f"{n['name']} 노드 에이전트 응답 없음")
        if off is not None and abs(off) > CLOCK_LIMIT_MS:
            problems.append(f"{n['name']} 시각 차이 {off:+.0f}ms (chrony 등으로 시각 동기화 필요)")
        node_rows.append([n["name"], n["label"], n["agent"], "정상" if ok else "응답 없음", "–" if off is None else f"{off:+.1f}ms"])
        nodes.append({"name": n["name"], "label": n["label"], "agent": n["agent"], "ok": ok, "clock_offset_ms": None if off is None else round(off, 1),
                      "rtt_ms": None if rtt is None else round(rtt, 1), "error": n.get("error") or n["state"].get("error"), "prereq": n.get("prereq"),
                      "version": (h or {}).get("version"), "host": (h or {}).get("host")})
    out(table(["노드", "구분", "노드 에이전트", "상태", "시각 차이"], node_rows, right=(4,)))
    out("")
    out("  ▶ 자원 풀에 등록된 AI반도체")
    devs, rows, kinds, srcs = [], [], {}, {}
    for n in pool["nodes"]:
        for d in n.get("devices", []):
            kinds[d["kind"]] = kinds.get(d["kind"], 0) + 1
            srcs[d["source"]] = srcs.get(d["source"], 0) + 1
            mem = f"{round(d['mem_mib'] / 1024)} GiB" if d.get("mem_mib") else "–"
            st = "수집 중" if d.get("util") is not None and not d.get("error") else f"수집 안 됨 ({d.get('error') or '표본 없음'})"
            if d.get("util") is None or d.get("error"):
                problems.append(f"{d['short']} 사용률 수집 안 됨")
            rows.append([d["short"], d["node"], d["kind"], d["product"], mem, d["source"], pct(d.get("util")), st])
            devs.append(d)
    out(table(["장치", "노드", "종류", "제품", "메모리", "사용률 수집", "현재 사용률", "상태"], rows, right=(4, 6)))
    out(kv("노드 수", f"{len(pool['nodes'])}대 ({', '.join(n['name'] for n in pool['nodes'])})"))
    out(kv("AI반도체 수", f"{len(devs)}개 ({kinds_text(kinds)})"))
    out(kv("사용률 수집", f"1초 간격 ({', '.join(f'{k} {v}개' for k, v in srcs.items())})"))
    exp = cfg["expected"]
    if len(devs) != exp["devices"] or kinds != exp["kinds"]:
        problems.append(f"AI반도체 구성이 설정(conf/pool.json expected)과 다름 (설정 {exp['devices']}개: {kinds_text(exp['kinds'])})")
    out("")
    out("  ▶ 벤치마크 워크로드 (MLPerf Inference)")
    total = int(w["sample_set"]) * int(w["repeats"])
    out(kv("벤치마크", f"{w['name']} — {w['benchmark']}"))
    out(kv("데이터셋", f"{w['dataset']} · 샘플 집합 {int(w['sample_set']):,}개"))
    out(kv("레퍼런스 모델", w["model"]))
    out(kv("질의 크기", f"{total:,}개 (샘플 집합 {int(w['sample_set']):,}개 × {w['repeats']}회), 배치 {w['batch']}"))
    prow = []
    pre_ok = True
    for n in nodes:
        for it in (n["prereq"] or {}).get("items", []):
            state = "리허설 — 확인 생략" if it["ok"] is None else ("준비됨" if it["ok"] else "없음")
            if it["ok"] is False:
                pre_ok = False
                problems.append(f"{n['name']} {it['name']} 준비 안 됨")
            prow.append([n["name"], it["name"], state, it["detail"]])
    out(table(["노드", "항목", "상태", "내용"], prow))
    prep = "리허설 — 가상 장치는 데이터셋·모델을 읽지 않음 (정식 시험 전 실서버에서 setup-node 로 준비)" if sim else ("준비됨" if pre_ok else "준비 안 됨")
    out(kv("데이터셋·레퍼런스 모델", prep))
    if mh.get("active"):
        r = net.call(f"{murl(cfg)}/api/runs/{mh['active']}?chunks=0")
        if r["state"] in ("preparing", "running"):
            problems.append(f"실행 중인 작업이 있음 ({r['id']})")
    out("")
    out(kv("확인 결과", "준비 완료" if not problems else "준비 안 됨 — " + "; ".join(problems)))
    save("check.json", {"time": now_iso(), "simulated": sim, "manager": {"component": mh["component"], "version": mh["version"], "host": mh["host"], "url": murl(cfg), "label": cfg["manager"]["label"]},
                        "nodes": nodes, "devices": devs, "device_total": len(devs), "kinds": kinds, "sources": srcs, "workload": dict(w, total=total),
                        "prepared": None if sim else pre_ok, "problems": problems, "rehearsal_note": SIM_NOTE if sim else None})
    return 0 if not problems else 1


# ---------------------------------------------------------------- run
def fetch_samples(cfg, since):
    r = net.call(f"{murl(cfg)}/api/samples?since={since}", timeout=10)
    return r["samples"], r["last"]


def run(a):
    cfg = config.load()
    devs = config.devices(cfg)
    ids = [d["id"] for d in devs]
    name = {d["id"]: d["short"] for d in devs}
    policy = a.policy or cfg["dispatch"]["policy"]
    ev_f = events_file()
    out(rule("[벤치마크 실행] 자원 풀에 MLPerf Inference 작업 제출 · 장치별 사용률 1초 간격 수집"))
    try:
        _, since = fetch_samples(cfg, 10**12)
        r = net.call(f"{murl(cfg)}/api/runs", {"policy": policy, "repeats": a.repeats}, timeout=30)
    except net.NetError as e:
        out(f"  작업을 제출하지 못했습니다: {e}")
        return 1
    rid = r["id"]
    sim = cfg["simulated"]
    out(kv("작업 ID", rid))
    out(kv("분배 방식", POLICY_TEXT.get(policy, policy)))
    out(kv("벤치마크", f"{cfg['workload']['name']} ({cfg['workload']['dataset']})"))
    out(kv("질의 크기", f"{r['total']:,}개 샘플 (샘플 집합 {int(cfg['workload']['sample_set']):,}개 × {r['repeats']}회), 배치 {r['batch']}"))
    out(kv("대상 장치", f"{len(devs)}개 ({', '.join(name[i] for i in ids)})"))
    if sim:
        out(kv("장치 종류", SIM_NOTE))
    out(kv("측정 구간", "질의 시작(모든 장치 모델 적재 완료) ~ 마지막 샘플 완료. 모델 적재는 MLPerf LoadGen과 같이 측정 구간 밖"))
    emit(ev_f, kind="run", id=rid, policy=policy, total=r["total"], devices=[{"id": d["id"], "short": d["short"], "kind": d["kind"], "product": d["product"], "node": d["node"]} for d in devs], simulated=sim)
    out("")
    out("  ▶ 준비: 장치마다 레퍼런스 모델 적재")
    seen_ready, t_start, buf, printed = set(), None, {}, set()
    head_done = False
    t_sub = r["created"]
    last_state = None
    try:
        while True:
            time.sleep(0.25)
            st = net.call(f"{murl(cfg)}/api/runs/{rid}?chunks=0", timeout=10)
            for dev, v in sorted(st["ready"].items(), key=lambda x: x[1]["t"]):
                if dev not in seen_ready:
                    seen_ready.add(dev)
                    out(f"  모델 적재 완료  {name[dev]:<9} {v['load_s']:.1f}초  ({len(seen_ready)}/{len(ids)})")
                    emit(ev_f, kind="ready", device=dev, load_s=v["load_s"])
            if st["state"] == "failed":
                out(f"  작업 실패: {st['error']}")
                emit(ev_f, kind="failed", error=st["error"])
                return 1
            if st["t_start"] and not t_start:
                t_start = st["t_start"]
                out("")
                out(f"  ▶ 질의 시작 {hms(t_start, True)} — 장치별 사용률 (1초 간격 수집, 각 값은 직전 1초 동안의 사용률)")
                out("    경과   " + "".join(f"{name[i]:>10}" for i in ids) + "  │ 전 장치 평균 │ 처리 샘플")
                emit(ev_f, kind="start", t=t_start)
                head_done = True
            rows, since = fetch_samples(cfg, since)
            for x in rows:
                if x["device"] in name:
                    buf.setdefault(x["t"], {})[x["device"]] = x["util"]
            if head_done:
                for t in sorted(buf):
                    if t in printed or t <= math.floor(t_start) or len(buf[t]) < len(ids):
                        continue
                    printed.add(t)
                    k = t - math.floor(t_start)
                    vals = [buf[t][i] for i in ids]
                    avg = sum(v for v in vals if v is not None) / max(1, sum(v is not None for v in vals))
                    out(f"  {k:5d}초  " + "".join(f"{pct(buf[t][i]):>10}" for i in ids) + f"  │ {avg:11.1f}% │ {st['done_samples']:>7,}/{st['total']:,}")
                    emit(ev_f, kind="sec", t=t, k=k, util={i: buf[t][i] for i in ids}, avg=round(avg, 2), done=st["done_samples"], total=st["total"])
            if st["state"] == "finished" and last_state != "finished":
                last_state = "finished"
                t_end = st["t_end"]
            if last_state == "finished":
                # 마지막 1초 구간의 표본까지 모인 뒤 끝낸다
                need = math.ceil(t_end)
                if all(any(t >= need and i in buf[t] for t in buf) for i in ids):
                    for t in sorted(buf):
                        if t in printed or t <= math.floor(t_start) or t > need or len(buf[t]) < len(ids):
                            continue
                        printed.add(t)
                        k = t - math.floor(t_start)
                        vals = [buf[t][i] for i in ids]
                        avg = sum(vals) / len(vals)
                        out(f"  {k:5d}초  " + "".join(f"{pct(buf[t][i]):>10}" for i in ids) + f"  │ {avg:11.1f}% │ {st['done_samples']:>7,}/{st['total']:,}")
                        emit(ev_f, kind="sec", t=t, k=k, util={i: buf[t][i] for i in ids}, avg=round(avg, 2), done=st["done_samples"], total=st["total"])
                    break
    except KeyboardInterrupt:
        try:
            net.call(f"{murl(cfg)}/api/runs/{rid}/abort", {})
        except net.NetError:
            pass
        out("  중단했습니다.")
        return 130
    full = net.call(f"{murl(cfg)}/api/runs/{rid}", timeout=10)
    agg = net.call(f"{murl(cfg)}/api/runs/{rid}/aggregate", timeout=10)
    # 원자료: 작업 제출 1초 전 ~ 완료 후 마지막 1초 구간까지의 장치별 1초 표본
    t0, t1 = int(math.floor(t_sub)), int(math.ceil(full["t_end"]))
    rows, _ = fetch_samples(cfg, 0)
    samples = [{"t": x["t"], "device": x["device"], "util": x["util"], "mem_used_mib": x.get("mem_used_mib"), "src": x["src"]} for x in rows if t0 <= x["t"] <= t1 and x["device"] in name]
    dur = full["t_end"] - full["t_start"]
    out("")
    out(f"  ▶ 완료 {hms(full['t_end'], True)} — 질의 실행 {dur:.1f}초, 처리 {full['done_samples']:,}개 ({full['done_samples'] / dur:,.0f} 샘플/초)")
    out(table(["장치", "노드", "처리 샘플", "청크 수", "처리량(샘플/초)", "장치 사용 시간"],
              [[name[i], next(d["node"] for d in devs if d["id"] == i), f"{v['samples']:,}", v["chunks"], f"{v['rate_est']:,.0f}", f"{v['busy_s']:.1f}초"] for i, v in ((i, full["devices"][i]) for i in ids)],
              right=(2, 3, 4, 5)))
    nsec = len(range(int(math.floor(full["t_start"])) + 1, int(math.ceil(full["t_end"])) + 1))
    got = sum(1 for x in samples if full["t_start"] - 1 < x["t"] <= math.ceil(full["t_end"]) and x["t"] > math.floor(full["t_start"]) and x["util"] is not None)
    out(kv("수집 확인", f"측정 구간의 1초 구간 {nsec}개 × 장치 {len(ids)}개 = 표본 {nsec * len(ids)}개 중 {got}개 수집"))
    out(kv("결과 파일", "results/run.json (장치별 1초 표본 원자료·청크 배정 기록)"))
    emit(ev_f, kind="finish", t=full["t_end"], done=full["done_samples"], secs=round(dur, 2))
    save("run.json", {"time": now_iso(), "simulated": sim, "policy": policy, "run": full, "aggregate": agg, "samples": samples,
                      "devices": [{k: d.get(k) for k in ("id", "short", "kind", "vendor", "product", "node", "node_label", "source", "mem_mib")} for d in devs],
                      "workload": cfg["workload"], "dispatch": cfg["dispatch"], "rehearsal_note": SIM_NOTE if sim else None})
    if ev_f:
        ev_f.close()
    return 0


# ---------------------------------------------------------------- report
def compute(rj):
    """원자료로 Pool 전체 자원 활용률을 다시 계산한다 (제품 집계와 따로)."""
    run_ = rj["run"]
    ts, te = run_["t_start"], run_["t_end"]
    secs = list(range(int(math.floor(ts)) + 1, int(math.ceil(te)) + 1))
    ids = [d["id"] for d in rj["devices"]]
    s = {i: {} for i in ids}
    for x in rj["samples"]:
        if x["device"] in s:
            s[x["device"]][x["t"]] = x["util"]
    per_dev, total, n, missing = {}, 0.0, 0, 0
    for i in ids:
        v = [s[i].get(t) for t in secs]
        miss = sum(x is None for x in v)
        missing += miss
        got = [x for x in v if x is not None]
        per_dev[i] = {"n": len(got), "missing": miss, "mean": sum(got) / len(got) if got else None, "min": min(got) if got else None, "max": max(got) if got else None}
        total += sum(got)
        n += len(got)
    pool = total / (len(ids) * len(secs)) if secs else None      # 누락 표본은 0%로 친다 (보수적)
    per_sec = [{"t": t, "k": t - int(math.floor(ts)), "util": {i: s[i].get(t) for i in ids}} for t in secs]
    for p in per_sec:
        v = [x for x in p["util"].values() if x is not None]
        p["mean"] = round(sum(v) / len(v), 2) if v else None
    # 참고: 작업 제출(모델 적재 포함) ~ 완료
    secs_all = list(range(int(math.floor(run_["created"])) + 1, int(math.ceil(te)) + 1))
    tot_all = sum((s[i].get(t) or 0.0) for i in ids for t in secs_all)
    full = tot_all / (len(ids) * len(secs_all)) if secs_all else None
    return {"secs": secs, "per_dev": per_dev, "pool": pool, "missing": missing, "expected": len(ids) * len(secs), "per_sec": per_sec,
            "full": full, "full_secs": len(secs_all)}


def report(_a):
    cfg = config.load()
    rj = load("run.json")
    out(rule(f"[결과 분석] Pool 전체 자원 활용률  (pool-util-test v{VERSION})"))
    if not rj:
        out("  results/run.json 이 없습니다. ./pool-util-test.sh run 을 먼저 실행하세요.")
        return 1
    c = compute(rj)
    run_ = rj["run"]
    crit = float(cfg["measure"]["criterion_pct"])
    sim = rj.get("simulated")
    name = {d["id"]: d for d in rj["devices"]}
    out(kv("작업 ID", f"{run_['id']} (분배 방식 {POLICY_TEXT.get(rj['policy'], rj['policy'])})"))
    if sim:
        out(kv("장치 종류", SIM_NOTE))
    out(kv("벤치마크", f"{rj['workload']['name']} · 처리 샘플 {run_['done_samples']:,}개"))
    out(kv("측정 구간", f"{hms(run_['t_start'], True)} ~ {hms(run_['t_end'], True)} (질의 시작 ~ 마지막 샘플 완료, {run_['t_end'] - run_['t_start']:.1f}초)"))
    out(kv("1초 구간", f"{len(c['secs'])}개 (측정 구간과 겹치는 1초 구간 모두 포함) · 장치 {len(name)}개 · 표본 {c['expected'] - c['missing']}/{c['expected']}개"))
    out(kv("산식", "Pool 전체 자원 활용률 = Σ(장치별 1초 사용률) ÷ (장치 수 × 1초 구간 수)"))
    out("")
    out("  ▶ 장치별 평균 사용률 (측정 구간)")
    rows = []
    for i, d in name.items():
        p = c["per_dev"][i]
        dv = run_["devices"][i]
        rows.append([d["short"], d["node"], d["product"], d["source"], f"{p['n']}/{len(c['secs'])}", pct(p["mean"], 2), pct(p["min"]), pct(p["max"]), f"{dv['samples']:,}"])
    out(table(["장치", "노드", "제품", "수집", "표본", "평균 사용률", "최소", "최대", "처리 샘플"], rows, right=(4, 5, 6, 7, 8)))
    out("")
    out("  ▶ 확인")
    prod = (rj.get("aggregate") or {}).get("pool_util_pct")
    diff = None if prod is None or c["pool"] is None else abs(prod - c["pool"])
    same = diff is not None and diff < 0.05
    out(kv("표본 누락", "없음" if not c["missing"] else f"{c['missing']}개 (누락 표본은 0%로 계산)", 28))
    out(kv("제품 집계값(자원 풀 관리자)", f"{pct(prod, 2)} — 시험 도구 재계산과 {'일치' if same else '불일치'} (차이 {0 if diff is None else diff:.2f}%p)", 28))
    out(kv("참고: 모델 적재 포함", f"{pct(c['full'], 2)} (작업 제출 ~ 마지막 샘플 완료, 1초 구간 {c['full_secs']}개 — 판정에 쓰지 않음)", 28))
    verdict = c["pool"] is not None and c["pool"] >= crit and not c["missing"]
    out("")
    out("  ▶ 판정")
    out(kv("Pool 전체 자원 활용률", pct(c["pool"], 2)))
    out(kv("판정기준", f"{crit:g}% 이상 (전 장치 평균, 성능지표 1번 3차년도 목표)"))
    out(kv("판정", "충족" if verdict else "미충족"))
    save("report.json", {"time": now_iso(), "simulated": sim, "run_id": run_["id"], "policy": rj["policy"], "t_start": run_["t_start"], "t_end": run_["t_end"], "created": run_["created"],
                         "duration": round(run_["t_end"] - run_["t_start"], 2), "seconds": len(c["secs"]), "first": c["secs"][0], "last": c["secs"][-1],
                         "samples_expected": c["expected"], "missing": c["missing"], "done_samples": run_["done_samples"],
                         "devices": [dict(name[i], **{k: (None if v is None else round(v, 2)) if k in ("mean", "min", "max") else v for k, v in c["per_dev"][i].items()},
                                          processed=run_["devices"][i]["samples"], chunks=run_["devices"][i]["chunks"]) for i in name],
                         "pool_util_pct": None if c["pool"] is None else round(c["pool"], 2), "product_pool_util_pct": prod, "product_match": same,
                         "full_util_pct": None if c["full"] is None else round(c["full"], 2), "criterion_pct": crit, "verdict": verdict, "per_sec": c["per_sec"]})
    return 0


# ---------------------------------------------------------------- snapshot / clean
def snapshot(_a):
    """지금 자원 풀 상태를 JSON 으로 출력한다 (조회만, 최근 120초 장치별 사용률 포함)."""
    cfg = config.load()
    try:
        mh = net.call(f"{murl(cfg)}/api/health", timeout=5)
        r = net.call(f"{murl(cfg)}/api/samples?since=0", timeout=10)
    except net.NetError as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 1
    devs = config.devices(cfg)
    last_t = max((x["t"] for x in r["samples"]), default=0)
    hist = {d["id"]: [] for d in devs}
    for x in r["samples"]:
        if x["device"] in hist and x["t"] > last_t - 120:
            hist[x["device"]].append([x["t"], x["util"]])
    active = None
    if mh.get("active"):
        active = net.call(f"{murl(cfg)}/api/runs/{mh['active']}?chunks=0", timeout=5)
    print(json.dumps({"time": time.time(), "simulated": mh["simulated"], "manager": {k: mh[k] for k in ("component", "version", "host")}, "agents": mh["agents"],
                      "devices": [{k: d.get(k) for k in ("id", "short", "kind", "product", "node", "node_label")} for d in devs], "history": hist, "active": active}, ensure_ascii=False))
    return 0


def clean(_a):
    cfg = config.load()
    try:
        mh = net.call(f"{murl(cfg)}/api/health", timeout=5)
        if mh.get("active"):
            st = net.call(f"{murl(cfg)}/api/runs/{mh['active']}?chunks=0")
            if st["state"] in ("preparing", "running"):
                net.call(f"{murl(cfg)}/api/runs/{mh['active']}/abort", {})
                out(f"실행 중이던 작업 {mh['active']} 중단")
    except net.NetError:
        pass
    n = 0
    if os.path.isdir(results_dir()):
        for f in os.listdir(results_dir()):
            if f.endswith(".json"):
                os.remove(os.path.join(results_dir(), f))
                n += 1
    out(f"results/ 결과 파일 {n}개 삭제 완료")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pool-util-test")
    sp = ap.add_subparsers(dest="cmd")
    sp.add_parser("check")
    r = sp.add_parser("run")
    r.add_argument("--policy", choices=["pool", "static"], default=None, help="분배 방식 (기본: conf/pool.json, 시험은 pool)")
    r.add_argument("--repeats", type=int, default=None, help="샘플 집합 반복 수 (기본: conf/pool.json)")
    sp.add_parser("report")
    sp.add_parser("snapshot")
    sp.add_parser("clean")
    a = ap.parse_args(argv)
    fn = {"check": check, "run": run, "report": report, "snapshot": snapshot, "clean": clean}.get(a.cmd)
    if not fn:
        ap.print_help()
        return 1
    try:
        return fn(a)
    except net.NetError as e:
        out(f"  자원 풀 관리자와 통신하지 못했습니다: {e}")
        return 1
