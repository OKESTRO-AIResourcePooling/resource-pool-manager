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


class ConfigError(ValueError):
    """설정 파일에 필수 키가 없거나 값의 형식이 틀렸을 때의 오류. 메시지에 파일 이름과 키 위치를 담는다."""


TEXT, PORT, COUNT, OBJECT, LIST = "문자열", "1~65535 범위의 정수", "1 이상의 정수", "객체", "비어 있지 않은 배열"
REQUIRED = {
    "": {"pool": TEXT, "manager": OBJECT, "nodes": LIST, "sampling": OBJECT, "workload": OBJECT, "dispatch": OBJECT},
    "manager": {"label": TEXT, "url": TEXT, "port": PORT},
    "workload": {"sample_set": COUNT, "repeats": COUNT, "batch": COUNT},
    "node": {"name": TEXT, "label": TEXT, "agent": TEXT, "port": PORT, "devices": LIST},
    "device": {"id": TEXT, "kind": TEXT, "source": TEXT, "runner": TEXT},
}


def _is(v, form):
    if form == TEXT:
        return isinstance(v, str) and bool(v.strip())
    if form == OBJECT:
        return isinstance(v, dict)
    if form == LIST:
        return isinstance(v, list) and bool(v)
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= (65535 if form == PORT else v)


def _problems(obj, group, path=""):
    if not isinstance(obj, dict):
        return [f"{path or '최상위'}: {OBJECT} 필요 (현재 {json.dumps(obj, ensure_ascii=False)})"]
    out = []
    for key, form in REQUIRED[group].items():
        where = f"{path}.{key}" if path else key
        if key not in obj:
            out.append(f"{where}: 필수 키 없음")
        elif not _is(obj[key], form):
            out.append(f"{where}: {form} 필요 (현재 {json.dumps(obj[key], ensure_ascii=False)})")
    return out


def check(cfg, name="pool.json"):
    """풀 설정의 필수 키와 형식, 노드 이름·장치 번호의 중복을 검사한다. 찾은 문제를 모두 모아 ConfigError 로 알린다."""
    out = _problems(cfg, "")
    if isinstance(cfg, dict):
        for key in ("manager", "workload"):
            if isinstance(cfg.get(key), dict):
                out += _problems(cfg[key], key, key)
        seen = {}
        for i, n in enumerate(cfg["nodes"] if isinstance(cfg.get("nodes"), list) else []):
            at = f"nodes[{i}]"
            out += _problems(n, "node", at)
            if not isinstance(n, dict):
                continue
            items = [(f"{at}.name", n.get("name"))]
            for j, d in enumerate(n["devices"] if isinstance(n.get("devices"), list) else []):
                out += _problems(d, "device", f"{at}.devices[{j}]")
                if isinstance(d, dict):
                    items.append((f"{at}.devices[{j}].id", d.get("id")))
            for where, value in items:
                key = (where.rsplit(".", 1)[1], value)
                if isinstance(value, str) and seen.setdefault(key, where) != where:
                    out.append(f"{where}: {seen[key]} 값과 중복 ({value})")
    if out:
        raise ConfigError(f"conf/{name} 설정 오류 {len(out)}건\n" + "\n".join(f"  - {p}" for p in out))
    return cfg


def _read(name):
    with open(os.path.join(conf_dir(), name), encoding="utf-8") as f:
        try:
            cfg = json.load(f)
        except json.JSONDecodeError as e:
            raise ConfigError(f"conf/{name} JSON 형식 오류: {e.lineno}행 {e.colno}열 ({e.msg})") from e
    return check(cfg, name) if name == "pool.json" else cfg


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
