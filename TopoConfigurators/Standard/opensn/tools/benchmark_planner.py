#!/usr/bin/env python3
"""本地增量规划微基准：固定单条变化时应只复制/比较受影响行。"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from opensn.declarative.contract import TraceValidator, parse_binding, parse_scenario  # noqa: E402


def build(n_links: int):
    links = []
    binding_links = {}
    instances = {}
    for i in range(n_links):
        logical = f"link-{i}"
        links.append({
            "logical_id": logical,
            "generation": 1,
            "endpoints": [f"a-{i}", f"b-{i}"],
            "initial": [
                {"connect": True, "delay_us": 1000, "loss_1e4": 0, "rate_Bps": 1000000},
                {"connect": True, "delay_us": 1000, "loss_1e4": 0, "rate_Bps": 1000000},
            ],
        })
        binding_links[logical] = {"link_id": f"e{i}", "generation": 1}
        instances[f"a-{i}"] = {"instance_id": f"a{i}", "node_index": 0}
        instances[f"b-{i}"] = {"instance_id": f"b{i}", "node_index": 1}
    scenario = parse_scenario({"scenario_id": "bench", "links": links})
    binding = parse_binding({"scenario_id": "bench", "instances": instances, "links": binding_links}, scenario)
    return scenario, binding


def run(n_links: int, pct: float, repeats: int = 50):
    scenario, binding = build(n_links)
    count = max(1, int(round(n_links * pct / 100.0))) if pct > 0 else 0
    state = [
        {"kind": "link", "id": f"link-{i}", "generation": 1, "side": 0, "set": {"delay_us": 1500}}
        for i in range(count)
    ]
    frame = {"seq": 1, "offset_ns": 0, "state": state}
    timings = []
    copied = compared = puts = 0
    for _ in range(repeats):
        validator = TraceValidator(scenario, binding)
        t0 = time.perf_counter_ns()
        update = validator.apply(frame)
        timings.append((time.perf_counter_ns() - t0) / 1e6)
        copied = validator.rows_copied
        compared = validator.rows_compared
        puts = len(update.puts)
    return {
        "links": n_links,
        "change_pct": pct,
        "median_ms": round(statistics.median(timings), 4),
        "p95_ms": round(sorted(timings)[int(len(timings) * 0.95) - 1], 4),
        "rows_copied": copied,
        "rows_compared": compared,
        "puts": puts,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--links", default="256,1024,4096")
    parser.add_argument("--pct", default="0,1,10,100")
    args = parser.parse_args()
    results = []
    for n in [int(x) for x in args.links.split(",")]:
        for pct in [float(x) for x in args.pct.split(",")]:
            results.append(run(n, pct))
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
