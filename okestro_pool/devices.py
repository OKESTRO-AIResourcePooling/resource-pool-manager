# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""장치 사용률 읽기.

- nvidia-smi : NVIDIA 벤더 도구. `nvidia-smi --query-gpu=... -lms 1000` 를 계속 띄워 두고 1초마다 나오는 utilization.gpu(%)를 쓴다.
              utilization.gpu 는 직전 표본 구간 동안 커널이 하나 이상 실행된 시간의 비율이다.
- worker     : 장치 사용 시간 기록. 실행기(worker)가 장치에 연산을 맡긴 시각~끝난 시각을 보내 오면, 1초 구간마다 그 시간의 합을 사용률로 쓴다.
              벤더 도구로 사용률을 읽을 수 없는 장치(RNGD 등, README의 실서버 확인 항목)에 쓴다.
- furiosa-smi: FuriosaAI 벤더 도구 명령(설정 sampling.furiosa_smi)이 있으면 그 출력을 정규식으로 읽는다.
- virtual    : 리허설(가상 장치). 가상 실행기가 기록한 사용 시간으로 worker 와 같은 방식으로 계산한다.
"""
import re
import subprocess
import threading
import time


class BusyLedger:
    """장치가 연산 중이던 시간 구간을 모아 두고, 임의 구간의 사용 비율을 계산한다."""

    def __init__(self, keep_s=7200):
        self.lock = threading.Lock()
        self.spans = []          # [시작, 끝] (끝이 None 이면 아직 연산 중)
        self.keep_s = keep_s

    def begin(self, t=None):
        with self.lock:
            self.spans.append([t if t is not None else time.time(), None])

    def end(self, t=None):
        with self.lock:
            if self.spans and self.spans[-1][1] is None:
                self.spans[-1][1] = t if t is not None else time.time()

    def upsert(self, s, e):
        """다른 프로세스(실행기)가 보내 온 구간: 시작 시각이 같은 구간이 있으면 끝 시각만 갱신한다."""
        with self.lock:
            for x in reversed(self.spans):
                if abs(x[0] - s) < 1e-6:
                    x[1] = e
                    return
            self.spans.append([s, e])
            self.spans.sort(key=lambda x: x[0])

    def busy(self, t0, t1):
        now = time.time()
        tot = 0.0
        with self.lock:
            for s, e in self.spans:
                e = now if e is None else e
                if e <= t0 or s >= t1:
                    continue
                tot += min(e, t1) - max(s, t0)
            # 오래된 구간 정리
            cut = now - self.keep_s
            if self.spans and self.spans[0][1] is not None and self.spans[0][1] < cut:
                self.spans = [x for x in self.spans if x[1] is None or x[1] >= cut]
        return max(0.0, min(1.0, tot / max(1e-9, t1 - t0)))


class NvidiaSmiStream:
    """nvidia-smi 를 1초 간격 연속 출력 모드로 띄워 GPU별 최근 값을 들고 있는다."""

    def __init__(self, argv):
        self.argv = argv
        self.latest = {}         # index -> {util, mem_used, mem_total, name, uuid, at}
        self.error = None
        self.proc = None
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                self.proc = subprocess.Popen(self.argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
                for line in self.proc.stdout:
                    p = [x.strip() for x in line.split(",")]
                    if len(p) < 7 or not p[1].isdigit():
                        if line.strip():
                            self.error = line.strip()[:200]
                        continue
                    try:
                        v = {"util": float(p[4]), "mem_used": float(p[5]), "mem_total": float(p[6]), "name": p[3], "uuid": p[2], "stamp": p[0], "at": time.time()}
                    except ValueError:
                        continue
                    with self.lock:
                        self.latest[int(p[1])] = v
                    self.error = None
                self.proc.wait()
                self.error = self.error or f"nvidia-smi 종료 (코드 {self.proc.returncode})"
            except OSError as e:
                self.error = f"nvidia-smi 실행 실패: {e}"
            time.sleep(2)

    def read(self, index, max_age=3.0):
        with self.lock:
            v = self.latest.get(index)
        if not v or time.time() - v["at"] > max_age:
            return None
        return v


class FuriosaSmi:
    """설정한 FuriosaAI 벤더 도구 명령을 1초마다 실행해 장치별 사용률을 정규식으로 읽는다 (sampling.furiosa_smi).
    설정 예: {"argv": [...], "regex": "npu(?P<index>\\d+).*?(?P<util>[\\d.]+)%"}  — 실제 출력 형식은 실서버에서 확인한다."""

    def __init__(self, spec):
        self.argv, self.rx = spec["argv"], re.compile(spec["regex"])
        self.latest, self.error = {}, None
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                o = subprocess.run(self.argv, capture_output=True, text=True, timeout=5)
                for m in self.rx.finditer(o.stdout):
                    self.latest[int(m.group("index"))] = {"util": float(m.group("util")), "at": time.time()}
                self.error = None if o.returncode == 0 else (o.stderr.strip()[:200] or f"종료 코드 {o.returncode}")
            except (OSError, subprocess.TimeoutExpired) as e:
                self.error = str(e)[:200]
            time.sleep(1)

    def read(self, index, max_age=3.0):
        v = self.latest.get(index)
        return v if v and time.time() - v["at"] <= max_age else None
