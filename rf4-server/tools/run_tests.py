"""Run offline tests in separate processes with disposable databases.

Usage: python tools/run_tests.py [--legacy] [--jobs 4] [--report path.json]
No game client, running server, or third-party Python packages are required.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import importlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LIVE_TESTS = {"test_fishing.py", "test_market_live.py", "test_purchase_line_live.py"}


def child(target: str, scratch: str) -> int:
    sys.path.insert(0, str(ROOT))
    os.environ["RF4_LOG_DIR"] = str(Path(scratch) / "logs")
    os.environ["RF4_STREAM_STATE_FILE"] = str(Path(scratch) / "streams.pkl")
    from rf4server import baitplan
    seed = Path(baitplan.PLAN_PATH)
    baitplan.PLAN_PATH = str(Path(scratch) / seed.name)
    baitplan.TABLE_PATH = str(Path(scratch) / Path(baitplan.TABLE_PATH).name)
    if seed.is_file():
        shutil.copyfile(seed, baitplan.PLAN_PATH)
    state_modules = []
    for path in sorted((ROOT / "rf4state").glob("*.py")):
        module = importlib.import_module("rf4state." + path.stem)
        if hasattr(module, "DB"):
            module.DB = str(Path(scratch) / "accounts.db")
            state_modules.append(module)
    # Redirect every module before initializing interdependent schemas. Reward
    # transactions require accounts and inventory to point at the same file.
    for module in state_modules:
        if hasattr(module, "conn"):
            module.conn()
    sys.argv = [str(ROOT / target)]
    if target == "tests":
        suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    runpy.run_path(str(ROOT / target), run_name="__main__")
    return 0


def run_one(target: str, timeout: float) -> dict:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="rf4-tests-") as scratch:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                   PYTHONDONTWRITEBYTECODE="1")
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--child", target,
                 "--scratch", scratch], cwd=ROOT, env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
            )
            status = "PASS" if result.returncode == 0 else "FAIL"
            output = result.stdout + result.stderr
            code = result.returncode
        except subprocess.TimeoutExpired as exc:
            status, code = "TIMEOUT", -1
            output = "Test exceeded %.1f seconds\n" % timeout
            for part in (exc.stdout, exc.stderr):
                if part:
                    output += part.decode("utf-8", "replace") if isinstance(part, bytes) else part
    return {"test": target, "status": status, "exit_code": code,
            "seconds": round(time.monotonic() - started, 3), "output": output}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", action="store_true", help="also run existing offline tools/test_*.py")
    parser.add_argument("--jobs", type=int, default=4)
    # tests/ 全量约 175~290 秒（随机器负载波动）。300 秒在满载并行时
    # 会误报 TIMEOUT（2026-11-16 实测：并行 60 组时 300 秒超时，单独跑 288 秒通过）。
    parser.add_argument("--timeout", type=float, default=420)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--child", help=argparse.SUPPRESS)
    parser.add_argument("--scratch", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        if not args.scratch:
            parser.error("--child requires --scratch")
        return child(args.child, args.scratch)
    if args.jobs < 1 or args.timeout <= 0:
        parser.error("jobs and timeout must be positive")
    targets = ["tests"] if (ROOT / "tests").is_dir() else []
    if args.legacy:
        targets.extend(str(p.relative_to(ROOT)) for p in sorted((ROOT / "tools").glob("test_*.py"))
                       if p.name not in LIVE_TESTS)
    if not targets:
        parser.error("no offline tests found")
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(run_one, target, args.timeout): target for target in targets}
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            results.append(result)
            print(f"{result['status']:7} {result['test']} ({result['seconds']:.2f}s)", flush=True)
            if result["status"] != "PASS":
                print(result["output"][-6000:], flush=True)
    results.sort(key=lambda result: result["test"])
    failed = sum(result["status"] != "PASS" for result in results)
    print(f"{len(results) - failed}/{len(results)} test groups passed.")
    if args.legacy:
        print("Online tests excluded: " + ", ".join(sorted(LIVE_TESTS)))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"results": results, "passed": len(results)-failed,
                                          "failed": failed}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
