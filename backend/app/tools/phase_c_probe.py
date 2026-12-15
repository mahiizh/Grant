from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

TEXTS = [
    f"Probe text number {i}: synthetic performance probe content for embedding stability."
    for i in range(20)
]
PAIRS = [
    (f"probe query {i}", f"probe passage {i} with some deterministic content about item {i}.")
    for i in range(20)
]


def _now():
    return datetime.now(UTC).isoformat()


def _cpu_freq():
    try:
        import psutil

        f = psutil.cpu_freq()
        return (
            {
                "current_mhz": getattr(f, "current", None),
                "min_mhz": getattr(f, "min", None),
                "max_mhz": getattr(f, "max", None),
            }
            if f
            else None
        )
    except Exception:
        return None


def _cpu_temp():
    try:
        import psutil

        temps = getattr(psutil, "sensors_temperatures", lambda: None)()
        if not temps:
            return None
        out = {}
        for k, v in temps.items():
            out[k] = [
                {"label": getattr(x, "label", None), "current": getattr(x, "current", None)}
                for x in v
            ]
        return out
    except Exception:
        return None


def _load_avg():
    try:
        return os.getloadavg()
    except Exception:
        try:
            # windows fallback
            import psutil

            return psutil.getloadavg() if hasattr(psutil, "getloadavg") else None
        except Exception:
            return None


def _thread_info():
    info = {
        "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS"),
        "MKL_NUM_THREADS": os.environ.get("MKL_NUM_THREADS"),
        "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS"),
        "NUMEXPR_NUM_THREADS": os.environ.get("NUMEXPR_NUM_THREADS"),
        "TORCH_THREADS": os.environ.get("TORCH_THREADS"),
    }
    try:
        import torch

        info["torch_num_threads"] = torch.get_num_threads()
        with contextlib.suppress(Exception):
            info["torch_num_interop_threads"] = torch.get_num_interop_threads()
        info["torch_cuda_available"] = torch.cuda.is_available()
    except Exception as e:
        info["torch_error"] = str(e)[:200]
    return info


def _device_info():
    d = {"device": "cpu"}
    try:
        import onnxruntime as ort

        d["onnx_providers"] = ort.get_available_providers()
    except Exception:
        pass
    try:
        import torch

        d["torch_cuda_available"] = torch.cuda.is_available()
    except Exception:
        pass
    return d


def run_once(repeats: int):
    from app.runtime import get_models

    models = get_models()
    dense = models.dense
    reranker = models.reranker
    embed_times = []
    rerank_times = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        _ = list(dense.embed(TEXTS))  # consume generator
        embed_times.append((time.perf_counter() - t0) * 1000)
    for _ in range(repeats):
        t0 = time.perf_counter()
        _ = reranker.predict(PAIRS)
        rerank_times.append((time.perf_counter() - t0) * 1000)

    def stats(vals):
        mean = sum(vals) / len(vals)
        sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
        return {
            "n": len(vals),
            "mean_ms": mean,
            "median_ms": statistics.median(vals),
            "min_ms": min(vals),
            "max_ms": max(vals),
            "stdev_ms": sd,
            "cv_pct": (sd / mean * 100) if mean else 0.0,
        }

    return {
        "stub_label": "STUB LLM: no end-to-end LLM latency/cost/token claims",
        "timestamp": _now(),
        "repeats": repeats,
        "embed_batch_size": len(TEXTS),
        "rerank_pair_count": len(PAIRS),
        "embed": stats(embed_times),
        "rerank": stats(rerank_times),
        "embed_times_ms": embed_times,
        "rerank_times_ms": rerank_times,
        "load_avg": _load_avg(),
        "cpu_freq": _cpu_freq(),
        "cpu_temp": _cpu_temp(),
        "thread_info": _thread_info(),
        "device": _device_info(),
        "platform": platform.platform(),
        "python": sys.version,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=30)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    res = run_once(args.repeats)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": True,
                "out": args.out,
                "embed_mean_ms": res["embed"]["mean_ms"],
                "rerank_mean_ms": res["rerank"]["mean_ms"],
                "embed_cv_pct_within_process": res["embed"]["cv_pct"],
                "rerank_cv_pct_within_process": res["rerank"]["cv_pct"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
