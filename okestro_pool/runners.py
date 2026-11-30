# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""장치 종류별 작업 실행기: 배정받은 MLPerf BERT-Large 샘플 범위를 그 장치에서 실제로 처리한다.

- virtual     : 리허설(가상 장치). 장치 처리량 가정값(conf/rehearsal.json)만큼 시간을 쓰고 사용 시간을 기록한다. AI 연산은 하지 않는다.
- torch-cuda  : NVIDIA GPU. PyTorch + transformers BertForQuestionAnswering (MLPerf 레퍼런스 체크포인트) 추론.
- furiosa     : FuriosaAI RNGD. Furiosa SDK 실행 명령(workload.furiosa_command)을 샘플 범위마다 호출한다. (실서버에서 확정, README 「실서버에서 확인할 것」)

모든 실행기는 run(start, count) 에서 (장치 시작 시각, 끝 시각, 장치 사용 시간 합) 을 돌려준다.
"""
import os
import random
import subprocess
import time

from .config import expand


class VirtualRunner:
    def __init__(self, dev, ledger, workload):
        self.v, self.ledger, self.batch = dev["virtual"], ledger, int(workload["batch"])
        self.rng = random.Random(self.v.get("seed", 1))
        self.mem = 0

    def load(self):
        time.sleep(float(self.v.get("load_s", 2.0)))           # 모델 적재(가정 시간)
        self.mem = self.v.get("mem_used_mib", 0)

    def run(self, start, count):
        t0 = time.time()
        busy = 0.0
        left = count
        while left > 0:
            n = min(self.batch, left)
            comp = n / float(self.v["rate_sps"]) * max(0.5, 1.0 + self.rng.gauss(0, self.v.get("jitter", 0.0)))
            s = time.time()
            self.ledger.begin(s)
            time.sleep(comp)
            e = time.time()
            self.ledger.end(e)
            busy += e - s
            time.sleep(comp * float(self.v.get("host_gap", 0.0)))   # 다음 배치 준비(호스트 쪽 시간, 장치 유휴)
            left -= n
        return t0, time.time(), busy

    def close(self):
        self.mem = 0


BERT_LARGE_CONFIG = {"attention_probs_dropout_prob": 0.1, "hidden_act": "gelu", "hidden_dropout_prob": 0.1, "hidden_size": 1024,
                     "initializer_range": 0.02, "intermediate_size": 4096, "max_position_embeddings": 512, "num_attention_heads": 16,
                     "num_hidden_layers": 24, "type_vocab_size": 2, "vocab_size": 30522}


def load_features(workload):
    import numpy as np
    p = os.path.join(expand(workload["data_dir"]), workload["files"]["features"])
    z = np.load(p)
    return z["input_ids"], z["input_mask"], z["segment_ids"]


class TorchCudaRunner:
    """MLPerf language/bert 의 pytorch SUT 와 같은 방식: BertForQuestionAnswering + model.pytorch(state_dict), FP16, 배치 추론."""

    def __init__(self, dev, ledger, workload):
        self.dev, self.ledger, self.w = dev, ledger, workload
        self.batch = int(workload["batch"])

    def load(self):
        import torch
        from transformers import BertConfig, BertForQuestionAnswering
        self.torch = torch
        self.device = torch.device(f"cuda:{self.dev['index']}")
        model = BertForQuestionAnswering(BertConfig(**BERT_LARGE_CONFIG))
        sd = torch.load(os.path.join(expand(self.w["data_dir"]), self.w["files"]["model"]), map_location="cpu")
        model.load_state_dict(sd, strict=False)
        self.model = model.half().to(self.device).eval()
        ids, mask, seg = load_features(self.w)
        self.ids, self.mask, self.seg = (torch.from_numpy(x).long() for x in (ids, mask, seg))
        self.n = self.ids.shape[0]

    def run(self, start, count):
        torch = self.torch
        t0 = time.time()
        busy = 0.0
        k = start
        end = start + count
        with torch.inference_mode():
            while k < end:
                n = min(self.batch, end - k)
                idx = torch.arange(k, k + n) % self.n            # 샘플 집합을 반복해서 쓴다 (Offline 질의 = 샘플 집합 × 반복 수)
                a, b, c = (x.index_select(0, idx).to(self.device, non_blocking=True) for x in (self.ids, self.mask, self.seg))
                s = time.time()
                self.ledger.begin(s)
                self.model(input_ids=a, attention_mask=b, token_type_ids=c)
                torch.cuda.synchronize(self.device)
                e = time.time()
                self.ledger.end(e)
                busy += e - s
                k += n
        return t0, time.time(), busy

    def close(self):
        try:
            del self.model
            self.torch.cuda.empty_cache()
        except Exception:
            pass


class FuriosaRunner:
    """RNGD 실행기: workload.furiosa_command 에 {start} {count} {batch} {data_dir} 자리표시자를 넣은 명령을 샘플 범위마다 실행한다.
    명령은 장치에 연산을 맡기고 끝나면 종료해야 한다. 명령이 정해지지 않았으면 시작하지 않는다."""

    def __init__(self, dev, ledger, workload):
        self.dev, self.ledger, self.w = dev, ledger, workload

    def load(self):
        if not self.w.get("furiosa_command"):
            raise RuntimeError("RNGD 실행 명령(conf/pool.json workload.furiosa_command)이 정해지지 않았습니다 (README 「실서버에서 확인할 것」)")

    def run(self, start, count):
        argv = [a.format(start=start, count=count, batch=self.w["batch"], data_dir=expand(self.w["data_dir"]), index=self.dev["index"]) for a in self.w["furiosa_command"]]
        t0 = time.time()
        self.ledger.begin(t0)
        r = subprocess.run(argv, capture_output=True, text=True)
        t1 = time.time()
        self.ledger.end(t1)
        if r.returncode != 0:
            raise RuntimeError(f"RNGD 실행 명령 실패 (코드 {r.returncode}): {(r.stderr or r.stdout)[-300:]}")
        return t0, t1, t1 - t0

    def close(self):
        pass


RUNNERS = {"virtual": VirtualRunner, "torch-cuda": TorchCudaRunner, "furiosa": FuriosaRunner}
