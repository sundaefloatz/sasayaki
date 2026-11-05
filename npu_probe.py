#!/usr/bin/env python3
"""
npu_probe.py -- prove the zettlab NPU/GPU actually execute inference and measure them vs CPU.
Builds a tiny synthetic model in-memory (no download, no installs beyond openvino) and times a
fixed workload on every available OpenVINO device. Run ON zettlab:  python3 npu_probe.py
"""
import time
import numpy as np
import openvino as ov
from openvino import opset13 as op

core = ov.Core()
print("OpenVINO", ov.__version__)
devs = core.available_devices
for d in devs:
    try:
        print(f"  {d:5} = {core.get_property(d, 'FULL_DEVICE_NAME')}")
    except Exception as e:
        print(f"  {d:5} = (no name: {e})")

# a small but non-trivial graph: a few stacked matmuls (~MLP), batch 8, dim 512 -> looks like an
# embedding/attention block, the kind of thing we'd actually offload.
N, D = 8, 512
p = op.parameter([N, D], ov.Type.f32)
x = p
rng = np.random.default_rng(0)
for _ in range(6):
    w = op.constant(rng.standard_normal((D, D)).astype(np.float32) * 0.02)
    x = op.relu(op.matmul(x, w, False, False))
model = ov.Model([x], [p], "mlp_probe")

ITERS = 200
feed = rng.standard_normal((N, D)).astype(np.float32)
print(f"\nworkload: 6x[{N}x{D}]·[{D}x{D}] matmul+relu, {ITERS} iters")
for d in devs:
    try:
        cm = core.compile_model(model, d)
        cm(feed)  # warmup / JIT compile
        t0 = time.time()
        for _ in range(ITERS):
            cm(feed)
        ms = (time.time() - t0) * 1000 / ITERS
        print(f"  {d:5} {ms:8.3f} ms/iter   ({1000/ms:6.0f} infer/s)")
    except Exception as e:
        print(f"  {d:5} FAILED: {e!r}")
