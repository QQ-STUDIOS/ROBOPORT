"""Regrade the immutable artifacts of a controlled Crew Builder mission."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dashboard.launchpad.artifacts import build_review_context, is_reparse_point
from dashboard.launchpad.store import digest
from roboport_runtime.budget import RunBudget, run_budget
from roboport_runtime.config import runtime_config_scope
from roboport_runtime.grader import call_grader


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def regrade(directory: Path):
    manifest = load(directory / "manifest.json")
    outcome = load(directory / "outcome.json")
    approved_hash = manifest["manifest_hash"]
    if (manifest["profile"] != "jd_crew" or manifest["tools"] or manifest["classification"] != "public"
            or approved_hash != digest({k: v for k, v in manifest.items() if k != "manifest_hash"})
            or outcome["manifest_hash"] != approved_hash
            or not outcome.get("accounting_complete")
            or outcome["runtime_outcome"].get("error") != "grading failed or inconclusive"):
        raise ValueError("expected an accounted synthetic Crew Builder mission stopped at grading")
    artifacts = directory / "artifacts"
    saved_paths = [directory / "manifest.json", directory / "outcome.json",
                   *(artifacts / f"{name}.json" for name in ("final_output", "plan", "grading", "provenance", "budget")),
                   *(artifacts / "steps").glob("*.json")]
    if any(not p.is_file() or any(is_reparse_point(q) or q.is_symlink() for q in (p, *p.parents)) for p in saved_paths):
        raise ValueError("original evidence is missing or traverses a link")
    def hashes():
        return {p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in saved_paths}
    before = hashes()
    context = build_review_context(manifest, artifacts)
    fixture_file = REPO / "tests/fixtures/deployment_jd.json"
    fixture_bytes = fixture_file.read_bytes()
    if hashlib.sha256(fixture_bytes).hexdigest() != manifest["project_hashes"].get("deployment_jd.json"):
        raise ValueError("supplied fixture differs from the reviewed project")
    fixture = json.loads(fixture_bytes)
    if fixture["jobs"] != context["job_inputs"] or fixture["candidate_profile"] != context["candidate_inputs"]:
        raise ValueError("saved report input differs from the fixture")
    original = load(artifacts / "grading.json")
    if original != outcome["grading"]:
        raise ValueError("saved grade differs from the recorded outcome")
    config = manifest["runtime_config"]
    for route in config["models"].values():
        if route.get("model") and (route["provider"] != "ollama" or urlparse(route["base_url"]).hostname not in {"127.0.0.1", "localhost", "::1"}):
            raise ValueError("regrade requires the reviewed local Ollama provider")
    config["defaults"].update(context_tokens=manifest["context_tokens"],
                              max_tokens=manifest["completion_tokens"], timeout_seconds=180)
    config["budgets"]["per_run"] = {"max_llm_calls": 2, "max_tool_calls": 0, "max_usd": 0, "max_wall_seconds": 390}
    budget = RunBudget(config)
    with runtime_config_scope(config), run_budget(budget):
        grading = call_grader([row["expectation"] for row in original["results"]], None, artifacts,
                              [row["expectation"] for row in original["results"] if row.get("blocker")],
                              supporting_evidence=fixture)
    if before != hashes():
        raise ValueError("original evidence changed during regrade")
    verification = grading["verification"]
    passed = (grading["pass_rate"] == 1.0 and not grading["blocker_failed"]
              and not grading["review_required"] and verification["assessments_completed"] == 2)
    record = {"version": 1, "manifest_hash": approved_hash, "mission_id": directory.name,
              "status": "passed" if passed else "failed" if any(r["verdict"] == "FAIL" for r in grading["results"]) else "inconclusive",
              "graded_at": datetime.now(timezone.utc).isoformat(), "original_artifacts": before,
              "model": config["models"]["reasoning-strong"]["model"], "budget": budget.snapshot(), "grading": grading}
    sidecar = artifacts / "regrade.json"
    with tempfile.NamedTemporaryFile(dir=artifacts, encoding="utf-8", mode="w", delete=False) as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)
        temporary = Path(stream.name)
    try:
        if sidecar.exists():
            raise ValueError("A regrade already exists. Preserve the result before a further attempt.")
        os.rename(temporary, sidecar)
    finally:
        temporary.unlink(missing_ok=True)
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mission", type=Path)
    arguments = parser.parse_args()
    result = regrade(arguments.mission.resolve())
    print(json.dumps({"status": result["status"], "pass_rate": result["grading"]["pass_rate"],
                      "assessments": result["grading"]["verification"]["assessments_completed"],
                      "notes": result["grading"]["meta_critique"]}))
