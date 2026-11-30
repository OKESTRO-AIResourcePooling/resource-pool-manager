# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""자원 풀 설정: <작업 위치>/conf/pool.json.

작업 위치는 환경 변수 OKESTRO_POOL_HOME(없으면 저장소 최상위)이다. 결과(results/)·로그(logs/)도 이 아래에 쓴다.
POOL_MODE=rehearsal 이면 conf/rehearsal.json 을 덮어 써서 GPU·NPU 없이 이 PC의 가상 장치로 리허설한다.
"""
import copy
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def root():
    return os.environ.get("OKESTRO_POOL_HOME") or ROOT


def conf_dir():
    return os.path.join(root(), "conf")


def rehearsal():
    """POOL_MODE=rehearsal 이면 리허설. 환경 변수가 없으면 conf/env.local(저장소에 넣지 않는 로컬 설정)을 읽는다."""
    mode = os.environ.get("POOL_MODE")
    if mode is None:
        p = os.path.join(conf_dir(), "env.local")
        if os.path.exists(p):
            for line in open(p, encoding="utf-8"):
                line = line.strip()
                if line.startswith("export POOL_MODE=") or line.startswith("POOL_MODE="):
                    mode = line.split("=", 1)[1].strip().strip("\"'")
    return mode == "rehearsal"


def _read(name):
    with open(os.path.join(conf_dir(), name), encoding="utf-8") as f:
        return json.load(f)


def load():
    """풀 설정. 리허설이면 관리자·에이전트 주소를 로컬로 바꾸고 장치마다 가상 장치 값을 붙인다."""
    cfg = _read("pool.json")
    cfg["simulated"] = False
    if rehearsal():
        r = _read("rehearsal.json")
        cfg = copy.deepcopy(cfg)
        cfg["simulated"] = True
        cfg["rehearsal"] = {"note": r["note"]}
        cfg["manager"].update(r["manager"])
        for n in cfg["nodes"]:
            a = r["agents"][n["name"]]
            n["agent"] = a["url"]
            n["listen"] = a.get("listen", "127.0.0.1")
            n["port"] = a["port"]
            for d in n["devices"]:
                d["source"] = "virtual"
                d["runner"] = "virtual"
                d["virtual"] = r["devices"][d["id"]]
        cfg["workload"].update(r.get("workload", {}))
    return cfg


def node(cfg, name):
    for n in cfg["nodes"]:
        if n["name"] == name:
            return n
    raise KeyError(f"conf/pool.json 에 없는 노드: {name}")


def devices(cfg):
    return [dict(d, node=n["name"], node_label=n["label"]) for n in cfg["nodes"] for d in n["devices"]]


def short(d):
    """출력용 장치 이름: '1-2 GPU0' 같은 짧은 이름."""
    return d.get("short") or d["id"]


def expand(p):
    return os.path.expanduser(os.path.expandvars(p))
