#!/usr/bin/env python3
"""校验声明式 SDK 的本地合同实现。

用法：
    python3 opensn/tools/check_trace_sdk.py [case_dir]

默认优先读取仓库同级的 OpenSN-contract-kit/cases，找不到时使用测试内置
的 fixtures/contract_v1，保证无外部目录也可复现。纯本地，无网络依赖。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from opensn.declarative.contract import check_cases, load_inputs, plan_trace  # noqa: E402


def default_case_dir() -> Path:
    here = Path(__file__).resolve()
    env = os.environ.get("OPENSN_CONTRACT_KIT")
    if env:
        p = Path(env)
        return p / "cases" if (p / "cases").is_dir() else p
    workspace = here.parents[4] if len(here.parents) > 4 else here.parents[0]
    sibling = workspace / "OpenSN-contract-kit" / "cases"
    if sibling.is_dir():
        return sibling
    return here.parents[1] / "tests" / "fixtures" / "contract_v1"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("case_dir", nargs="?", default=None)
    parser.add_argument("--print-plans", action="store_true")
    args = parser.parse_args()
    case_dir = Path(args.case_dir) if args.case_dir else default_case_dir()
    if args.print_plans:
        scenario, binding, frames = load_inputs(case_dir)
        import json

        for frame in plan_trace(scenario.raw, binding.raw, frames):
            print(json.dumps(frame, ensure_ascii=False, sort_keys=True))
        return 0
    check_cases(case_dir, verbose=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
