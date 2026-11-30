# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""자원 풀 디스패처: Offline 벤치마크 질의(샘플 N개)를 풀에 묶인 이기종 AI반도체에 나눠 준다.

pool (시험 대상, 기본)  — 처리량 반영 동적 분배
  1. 장치는 일이 끝나면 다음 청크를 스스로 받아 간다(pull). 빠른 장치가 일을 더 많이 가져가므로 기다리는 장치가 없다.
  2. 청크 크기 = 남은 샘플 × (그 장치 처리량 ÷ 풀 전체 처리량) ÷ g  (가중 guided self-scheduling, g = guided_factor)
     · 처리량은 장치가 보고한 청크별 실측값의 지수 이동 평균(EWMA). 첫 청크는 처리량을 재기 위해 작게 준다.
     · 한 청크가 max_chunk_s 초를 넘지 않게 자른다.
  3. 꼬리 균형: 남은 일이 풀 전체 처리량 × tail_s 초 분량 이하가 되면, 모든 장치가 같은 시각 T* 에 끝나도록 나눈다.
        Σ_d r_d · max(0, T* − b_d) = 남은 샘플   (b_d = 장치 d 가 지금 하는 청크가 끝날 예상 시각)
     요청한 장치는 r_d · (T* − 지금) 만큼 받는다. 일찍 끝나 노는 장치(꼬리 유휴)를 줄인다.
static (비교용)        — 정적 균등 분할: 처음에 샘플을 장치 수로 똑같이 나눠 고정 배정한다(풀 디스패치를 쓰지 않는 방식).

청크는 배치 크기의 배수다. 같은 입력이면 같은 결과를 낸다(난수 없음).
"""
import math


class PoolDispatcher:
    policy = "pool"

    def __init__(self, total, devices, batch, opt):
        self.total, self.batch = int(total), int(batch)
        self.devs = list(devices)                 # [{"id", "kind"}]
        self.g = float(opt.get("guided_factor", 2.0))
        self.max_s = float(opt.get("max_chunk_s", 6.0))
        self.tail_s = float(opt.get("tail_s", 4.0))
        self.a = float(opt.get("ewma", 0.3))
        hint = opt.get("rate_hint_sps", {})
        self.rate = {d["id"]: float(hint.get(d["kind"], 300)) for d in self.devs}
        self.measured = {d["id"]: False for d in self.devs}
        self.out = {d["id"]: None for d in self.devs}     # 진행 중 청크 {id, start, count, t, pred_end}
        self.next = 0
        self.seq = 0

    @property
    def remaining(self):
        return self.total - self.next

    def finished(self):
        return self.remaining == 0 and all(v is None for v in self.out.values())

    def report(self, dev, done, now):
        """청크 완료 보고: 실측 처리량으로 장치 처리량 추정을 갱신한다."""
        self.out[dev] = None
        if not done:
            return
        dt = max(1e-6, float(done["t_end"]) - float(done["t_start"]))
        r = done["count"] / dt
        if self.measured[dev]:
            self.rate[dev] = (1 - self.a) * self.rate[dev] + self.a * r
        else:
            self.rate[dev], self.measured[dev] = r, True

    def _round(self, c):
        c = int(math.ceil(max(c, self.batch) / self.batch)) * self.batch
        c = min(c, self.remaining)
        if 0 < self.remaining - c < self.batch:       # 배치 하나보다 작은 나머지는 남기지 않는다
            c = self.remaining
        return c

    def _tail_target(self, dev, now):
        """모든 장치가 같은 시각에 끝나도록 하는 목표 시각 T* (물 채우기)."""
        R = float(self.remaining)
        b = []
        for d, r in self.rate.items():
            o = self.out[d]
            b.append(((now if d == dev or o is None else max(now, o["pred_end"])), r))
        b.sort()
        acc_r, acc_rb = 0.0, 0.0
        T = now
        for i, (bi, ri) in enumerate(b):
            acc_r += ri
            acc_rb += ri * bi
            T = (R + acc_rb) / acc_r
            if i + 1 == len(b) or T <= b[i + 1][0]:
                break
        return T

    def assign(self, dev, now):
        """장치 dev 의 다음 청크. 줄 일이 없으면 None."""
        if self.remaining <= 0:
            return None
        R = self.remaining
        tot = sum(self.rate.values())
        r = self.rate[dev]
        if not self.measured[dev]:
            c, why = 2 * self.batch, "처리량 측정용 첫 청크"
        elif R <= tot * self.tail_s:
            T = self._tail_target(dev, now)
            c, why = r * max(0.0, T - now), f"꼬리 균형 (목표 종료 +{max(0.0, T - now):.2f}초)"
        else:
            c, why = R * (r / tot) / self.g, f"처리량 비례 (점유 {r / tot * 100:.0f}%)"
            if c > r * self.max_s:
                c, why = r * self.max_s, f"처리량 비례 (최대 {self.max_s:g}초 분량)"
        c = self._round(c)
        self.seq += 1
        ch = {"id": self.seq, "device": dev, "start": self.next, "count": c, "t": now, "pred_end": now + c / max(1e-6, r), "rate": round(r, 1), "why": why}
        self.next += c
        self.out[dev] = ch
        return ch


class StaticDispatcher(PoolDispatcher):
    """비교용: 처음에 장치 수로 똑같이 나눈 몫을 장치마다 고정 배정한다. 몫은 max_chunk_s 와 무관하게 배치 단위 청크 여러 개로 받는다."""
    policy = "static"

    def __init__(self, total, devices, batch, opt):
        super().__init__(total, devices, batch, opt)
        n = len(self.devs)
        base = (self.total // n // self.batch) * self.batch
        self.share, start = {}, 0
        for i, d in enumerate(self.devs):
            cnt = base if i < n - 1 else self.total - base * (n - 1)
            self.share[d["id"]] = [start, cnt]
            start += cnt
        self.chunk = max(self.batch, int(opt.get("static_chunk", 8)) * self.batch)

    @property
    def remaining(self):
        return sum(v[1] for v in self.share.values())

    def assign(self, dev, now):
        s = self.share[dev]
        if s[1] <= 0:
            return None
        c = min(self.chunk, s[1])
        self.seq += 1
        ch = {"id": self.seq, "device": dev, "start": s[0], "count": c, "t": now, "pred_end": now + c / max(1e-6, self.rate[dev]), "rate": round(self.rate[dev], 1), "why": "정적 균등 분할 몫"}
        s[0] += c
        s[1] -= c
        self.out[dev] = ch
        return ch


POLICIES = {"pool": PoolDispatcher, "static": StaticDispatcher}
