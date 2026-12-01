#!/usr/bin/env python3
"""Evaluation harness for skill-routing autoresearch."""

from __future__ import annotations

import argparse
import json
import importlib.util
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


sys.path.insert(0, str(ROOT / "scripts"))
from common.routing_eval import evaluate_cases


def evaluate_split(name: str, cases_path: Path | None) -> dict:
    fixtures = json.loads(cases_path.read_text()) if cases_path else json.load(sys.stdin)
    spec = importlib.util.spec_from_file_location("skill_routing", ROOT / "scripts/skill-routing.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    cases = evaluate_cases(fixtures, router._rank_with_scores)
    if not cases:
        raise ValueError(f"empty {name} case set")
    passed = [case for case in cases if case.get("passed")]
    failed = [case for case in cases if not case.get("passed")]
    return {
        "split": name,
        "cases": cases,
        "passed": passed,
        "failed": failed,
        "accuracy": len(passed) / len(cases),
    }


def print_result(result: dict) -> None:
    print(f"accuracy: {result['accuracy']:.6f}")
    print(f"split: {result['split']}")
    print(f"num_cases: {len(result['cases'])}")
    if result["failed"]:
        print("failed_cases:")
        for case in result["failed"]:
            print(
                "- {id}: visible={visible} planned={planned}".format(
                    id=case.get("id"),
                    visible=case.get("visible_top"),
                    planned=case.get("planned_top"),
                )
            )


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--holdout", action="store_true", help="Read private cases from stdin")
    group.add_argument("--stress", action="store_true")
    group.add_argument("--regression", action="store_true", help="Run previously published cases")
    args = parser.parse_args()

    if args.holdout:
        result = evaluate_split("holdout", None)
        print(f"accuracy: {result['accuracy']:.6f}")
    elif args.regression:
        print_result(evaluate_split("regression", HERE / "regression_cases.json"))
    elif args.stress:
        print_result(evaluate_split("stress", HERE / "stress_cases.json"))
    else:
        canonical = evaluate_split("canonical", ROOT / "schemas/skill-routing-cases.json")
        stress = evaluate_split("stress", HERE / "stress_cases.json")
        count = len(canonical["cases"]) + len(stress["cases"])
        passed = len(canonical["passed"]) + len(stress["passed"])
        print(f"accuracy: {passed / count:.6f}")
        print(f"num_cases: {count}")
        for split in (canonical, stress):
            print_result(split)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
