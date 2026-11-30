# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (C) 2025-2026 OKESTRO AGI Co., Ltd. (오케스트로 AGI 주식회사)
"""MLPerf Inference BERT-Large(SQuAD v1.1) 데이터셋·레퍼런스 모델 준비 (AI반도체 노드에서 1회).

  python -m okestro_pool.mlperf_bert prepare     내려받기(없을 때만) + 샘플 전처리(seq 384) → eval_features_384.npz
  python -m okestro_pool.mlperf_bert status      준비 상태

전처리는 MLPerf language/bert 레퍼런스(create_squad_data.py, Google BERT run_squad 방식)와 같은 규칙으로 한다:
max_seq_length 384, doc_stride 128, max_query_length 64, 소문자 WordPiece. SQuAD v1.1 dev 에서 샘플 10,833개가 나와야 한다.
※ 실서버 미검증 — 처음 준비할 때 샘플 수(10,833)와 MLPerf 저장소의 다운로드 경로를 대조한다(README 「실서버에서 확인할 것」).
"""
import os
import sys
import urllib.request

from . import config

SEQ, STRIDE, QLEN = 384, 128, 64


def paths(w):
    d = config.expand(w["data_dir"])
    return d, {k: os.path.join(d, v) for k, v in w["files"].items()}


def fetch(url, dst):
    if os.path.isfile(dst) and os.path.getsize(dst) > 0:
        print(f"  있음  {dst}")
        return
    print(f"  받는 중 {url}")
    tmp = dst + ".part"
    urllib.request.urlretrieve(url, tmp)
    os.replace(tmp, dst)
    print(f"  저장  {dst} ({os.path.getsize(dst) / 2**20:.1f} MiB)")


def is_ws(c):
    return c in " \t\r\n" or ord(c) == 0x202F


def features(dataset_json, vocab):
    import json
    import numpy as np
    from transformers import BertTokenizer
    tok = BertTokenizer(vocab, do_lower_case=True)
    with open(dataset_json, encoding="utf-8") as f:
        data = json.load(f)["data"]
    ids, mask, seg = [], [], []
    for art in data:
        for para in art["paragraphs"]:
            ctx = para["context"]
            doc, prev_ws = [], True
            for c in ctx:                         # 공백 기준 단어 나누기 (run_squad.read_squad_examples)
                if is_ws(c):
                    prev_ws = True
                else:
                    if prev_ws:
                        doc.append(c)
                    else:
                        doc[-1] += c
                    prev_ws = False
            all_doc = [t for w in doc for t in tok.tokenize(w)]
            for qa in para["qas"]:
                q = tok.tokenize(qa["question"])[:QLEN]
                max_doc = SEQ - len(q) - 3
                start = 0
                while start < len(all_doc):       # 문서 창 (convert_examples_to_features)
                    length = min(len(all_doc) - start, max_doc)
                    toks = ["[CLS]"] + q + ["[SEP]"] + all_doc[start:start + length] + ["[SEP]"]
                    s = [0] * (len(q) + 2) + [1] * (length + 1)
                    x = tok.convert_tokens_to_ids(toks)
                    pad = SEQ - len(x)
                    ids.append(x + [0] * pad)
                    mask.append([1] * len(x) + [0] * pad)
                    seg.append(s + [0] * pad)
                    if start + length == len(all_doc):
                        break
                    start += min(length, STRIDE)
    return np.array(ids, dtype=np.int32), np.array(mask, dtype=np.int8), np.array(seg, dtype=np.int8)


def prepare():
    import numpy as np
    w = config.load()["workload"]
    d, p = paths(w)
    os.makedirs(d, exist_ok=True)
    for k in ("dataset", "vocab", "model"):
        fetch(w["sources"][k], p[k])
    if os.path.isfile(p["features"]):
        n = np.load(p["features"])["input_ids"].shape[0]
        print(f"  있음  {p['features']} (샘플 {n:,}개)")
    else:
        a, b, c = features(p["dataset"], p["vocab"])
        np.savez(p["features"], input_ids=a, input_mask=b, segment_ids=c)
        n = a.shape[0]
        print(f"  저장  {p['features']} (샘플 {n:,}개)")
    exp = int(w["sample_set"])
    print(f"  샘플 수 {n:,}개 — {'MLPerf 기준과 같음' if n == exp else f'MLPerf 기준 {exp:,}개와 다름 (전처리 확인 필요)'}")
    return 0 if n == exp else 1


def status():
    w = config.load()["workload"]
    _, p = paths(w)
    for k, v in p.items():
        print(f"  {k:9s} {'있음' if os.path.isfile(v) else '없음'}  {v}")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit({"prepare": prepare, "status": status}.get(cmd, lambda: (print(__doc__), 1)[1])())
