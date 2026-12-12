#!/usr/bin/env python3
"""
ROBOPORT benchmark runner.

Runs an eval set against a target agent or crew, N times per eval, and
writes per-run artifacts under evals/benchmarks/<label>/.

This is the orchestration skeleton. Integrate your model-call layer
(`call_planner`, `call_executor`, `call_grader`) by replacing the stubs
in `roboport_runtime`. The CLI and bookkeeping are production-ready;
the model-call layer is intentionally pluggable so you can wire it to
the API of your choice.

Usage:
  python scripts/benchmark.py --target jd_crew --eval-set evals/evals.json --runs 3
  python scripts/benchmark.py --target job_scout --eval-set evals/evals.json --runs 5 \\
                              --label 2026-04-25-prompt-v2

Output layout:
  evals/benchmarks/<label>/
    summary.json
    eval_<id>/
      run_<n>/
        plan.json
        final_output.json
        run.log         (JSONL)
        grading.json    (after --grade)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from station_packs import load_registry  # noqa: E402


def step_fingerprint(owner: str, registry: dict, config: dict) -> str:
    """A short, stable hash of everything that decides how a step runs — its
    registry entry, resolved model_hint, and provider/model. diff_runs.py uses it
    as the comparability check: same fingerprint => the two runs are comparable;
    a different one is surfaced as config drift (e.g. a routing change)."""
    reg = (registry.get("agents") or {}).get(owner) or {}
    override = (config.get("agent_overrides") or {}).get(owner) or {}
    hint = override.get("model_hint", reg.get("model_hint"))
    model = (config.get("models") or {}).get(hint) or {}
    payload = {
        "agent": owner,
        "model_hint": hint,
        "registry": {k: reg.get(k) for k in ("path", "role", "deterministic", "model_hint")},
        "model": {k: model.get(k) for k in ("provider", "model")},
        "override": override or None,
    }
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def routing_summary(steps: list[dict]) -> dict:
    """Phase 4: roll per-step routing telemetry into a per-agent summary.

    `cost_usd` is the sum of known per-step costs, or None when any contributing
    step's cost was unknown — so a partially-priced run never reports a fake total.
    """
    by_agent: dict[str, dict] = {}
    for s in steps:
        a = s.get("agent") or "?"
        agg = by_agent.setdefault(a, {
            "agent": a, "steps": 0, "llm_calls": 0, "tool_calls": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0,
            "cost_usd": 0.0, "cost_unknown": False,
            "providers": set(), "models": set()})
        agg["steps"] += 1
        for k in ("llm_calls", "tool_calls", "prompt_tokens", "completion_tokens", "latency_ms"):
            agg[k] += int(s.get(k) or 0)
        cost = s.get("cost_usd")
        if cost is None:
            agg["cost_unknown"] = True
        else:
            agg["cost_usd"] += float(cost)
        if s.get("provider"):
            agg["providers"].add(s["provider"])
        if s.get("model"):
            agg["models"].add(s["model"])

    rows, tot, tot_cost, tot_cost_unknown = [], {
        "steps": 0, "llm_calls": 0, "tool_calls": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "latency_ms": 0}, 0.0, False
    for a in sorted(by_agent):
        agg = by_agent[a]
        rows.append({
            "agent": a, "steps": agg["steps"],
            "llm_calls": agg["llm_calls"], "tool_calls": agg["tool_calls"],
            "prompt_tokens": agg["prompt_tokens"],
            "completion_tokens": agg["completion_tokens"],
            "latency_ms": agg["latency_ms"],
            "cost_usd": None if agg["cost_unknown"] else round(agg["cost_usd"], 6),
            "providers": sorted(agg["providers"]),
            "models": sorted(agg["models"]),
        })
        for k in tot:
            tot[k] += agg[k]
        if agg["cost_unknown"]:
            tot_cost_unknown = True
        else:
            tot_cost += agg["cost_usd"]
    return {"by_agent": rows,
            "totals": {**tot, "cost_usd": None if tot_cost_unknown else round(tot_cost, 6)}}


def load_agent_config() -> dict:
    """Load the same resolved configuration used by runtime providers."""
    from roboport_runtime.config import load_runtime_config
    return load_runtime_config(REPO)


# --- Pluggable runtime stubs --------------------------------------------------
# Replace these with real model calls (Anthropic SDK, OpenAI, etc.).
# Each returns a dict matching the shapes documented in the agent specs.

def call_planner(goal: str, context: dict, registry: dict) -> dict:
    """Stub. Returns a trivial single-step plan that echoes the goal."""
    return {
        "goal": goal,
        "deliverable": "final_output.json",
        "steps": [
            {
                "id": "s1",
                "owner": "stub",
                "wave": 0,
                "input": {"goal": goal},
                "output_type": "object",
                "success_criteria": ["output is non-empty"],
                "deterministic": True,
            }
        ],
        "estimated_llm_calls": 0,
        "estimated_tool_calls": 0,
        "fallback": "n/a",
    }


def call_executor(step: dict, accumulated: dict, registry: dict) -> dict:
    """Stub. Echoes back a deterministic 'output'."""
    return {
        "step_id": step["id"],
        "status": "ok",
        "output": {"echo": step["input"], "stub": True},
        "criteria_results": [{"criterion": c, "passed": True} for c in step["success_criteria"]],
        "tool_calls": 0,
        "llm_calls": 0,
        "transcript_path": None,
        "error": None,
    }


def call_grader(expectations: list[str], transcript_path: Path | None, outputs_dir: Path, blockers=None) -> dict:
    """Stub. Marks all expectations PASS with placeholder evidence."""
    return {
        "run_id": outputs_dir.name,
        "results": [
            {"expectation": e, "verdict": "PASS", "evidence": "[stub grader]"}
            for e in expectations
        ],
        "pass_rate": 1.0,
        "blocker_failed": False,
        "meta_critique": ["[stub grader] replace with real model call"],
        "graded_at": datetime.now(timezone.utc).isoformat(),
    }
# -----------------------------------------------------------------------------


def now_label() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")


def jsonl_append(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(obj, default=str) + "\n")


def _safe_step_id(sid) -> bool:
    """Step ids come from the model's plan and name files under steps/."""
    import re
    return isinstance(sid, str) and bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", sid)) and ".." not in sid


def run_one(eval_obj: dict, run_dir: Path, registry: dict, feed=None, run_log=None,
            config: dict | None = None, defer_completion: bool = False, live: bool = False) -> dict:
    """Execute a single (eval × run) pair. Returns a small summary.

    If `feed` (a roboport_runtime.feed_log.FeedLog) is provided, the run also
    emits control-surface lifecycle telemetry — the runtime-native feed that
    lights up control_surface/. The runtime emits only logical state; the
    dashboard owns all motion.

    If `run_log` (a roboport_runtime.run_log.RunLog) is provided, the run emits
    the Ops Console event stream (run.start / plan.created / step.* /
    run.complete) that dashboard/bridge.py tails.
    """
    import time as _time
    from roboport_runtime.handoffs import DELIVERIES_FILE, acknowledge_delivery, source_credits
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / "run.log"
    crew = eval_obj.get("target") or "crew"
    if run_log is not None:
        run_log.run_start(crew)
    _t_run = _time.perf_counter()

    context = {**eval_obj.get("context", {}), "target": crew}
    crew_meta = registry.get('crews', {}).get(crew, {})
    crew_edges = crew_meta.get('edges', [])
    grounded_data_crew = (
        crew_meta.get('entry') == 'data_engineering'
        and any(edge.get('from') == 'data_engineering'
                and edge.get('to') == 'reporting'
                and edge.get('type') == 'CleanedDataset'
                for edge in crew_edges)
    )
    dataops = None
    if grounded_data_crew and live:
        from roboport_runtime.dataops import prepare_context
        context['data_source'] = eval_obj.get('data_source', context.get('data_source'))
        if not context['data_source']:
            raise ValueError(f'{crew} requires an authenticated data_source for live execution')
        dataops = prepare_context(context, run_dir / 'artifacts')
        context['artifact_facts'] = dataops['facts']
    plan = call_planner(eval_obj["prompt"], context=context, registry=registry)
    unsafe = [s.get("id") if isinstance(s, dict) else s for s in plan.get("steps", [])
              if not isinstance(s, dict) or not _safe_step_id(s.get("id"))]
    ids = [step.get('id') for step in plan.get('steps', []) if isinstance(step, dict)]
    if not unsafe:
        artifact_ids = [sid.casefold() for sid in ids]
        if len(artifact_ids) != len(set(artifact_ids)) or (dataops is not None and 'schema_failure_probe' in artifact_ids):
            unsafe = ['duplicate or reserved step IDs']
    if unsafe:
        error = f"plan rejected: unsafe step id(s) {unsafe!r}"
        if run_log is not None and not defer_completion:
            run_log.run_complete(_run_summary([], 0, 0, _t_run, _time))
        (run_dir / "final_output.json").write_text(json.dumps({"status": "failed", "error": error}, indent=2))
        return {"status": "failed", "step_failed": None, "error": error, "steps": [],
                "run_summary": _run_summary([], 0, 0, _t_run, _time)}

    if dataops is not None:
        expected = [('data_engineering', 'CleanedDataset'), ('reporting', 'DataReport')]
        if crew == 'insight_to_action_crew':
            expected.append(('automation', 'ActionProposal'))
        if [(s.get('owner'), s.get('output_type')) for s in plan['steps']] != expected:
            raise ValueError(f'{crew} plan must preserve its ordered grounded-data crew contract')
        for wave, step in enumerate(plan['steps']):
            step['wave'] = wave
            if step['owner'] in ('data_engineering', 'reporting'):
                step['input'] = {'dataops_grounding': dataops,
                                 'instruction': 'The runtime has actually processed the source CSV. Return the supplied dataset contract for data_engineering or supplied report contract for reporting, exactly. Do not invent or rewrite artifact facts or report text.'}
                step['allowed_tools'] = []

    (run_dir / "plan.json").write_text(json.dumps(plan, indent=2))
    jsonl_append(log, {"event": "plan_emitted", "ts": datetime.now(timezone.utc).isoformat()})
    if dataops is not None and dataops['schema_fault']:
        from roboport_runtime.dataops import run_failure_probe
        probe = run_failure_probe(dataops, registry, call_executor, run_dir)
        jsonl_append(log, {'event': 'controlled_negative_probe', 'step_id': 'schema_failure_probe',
                           'status': probe['status'], 'layer': probe['layer'],
                           'expected_failure': True, 'report_produced': False,
                           'repair_attempts': probe['repair_attempts'], 'llm_calls': probe['llm_calls']})


    if feed is not None:
        from roboport_runtime.feed_log import stations_from_plan  # lazy
        feed.crew_start(crew, stations_from_plan(plan), input=eval_obj.get("prompt"))
    if run_log is not None:
        run_log.plan_created(plan)

    accumulated: dict = {}
    deliveries = {}
    owners = {step['id']: step['owner'] for step in plan['steps']}
    durations_ms: list[int] = []
    step_telemetry: list[dict] = []
    llm_total = tool_total = 0
    for step in plan["steps"]:
        sid = step["id"]
        owner = step["owner"]
        task_id, agent_id = f"t_{sid}", f"drone-{sid}"
        station_id = f"stn.{owner}"
        # deterministic steps run fast; LLM steps get a longer work estimate.
        est = 0.8 if step.get("deterministic") else 2.4
        if feed is not None:
            feed.task_enqueue(task_id, station_id, agent_id,
                              wave=int(step.get("wave", 0)), work_estimate_s=est)
            feed.task_start(task_id, agent_id, station_id, eta_s=1.2)
            feed.task_progress(task_id, agent_id, 0.05, eta_s=est)
        if run_log is not None:
            run_log.step_start(sid, owner, wave=int(step.get("wave", 0)))

        _t_step = _time.perf_counter()
        supplied_credits = source_credits(accumulated, owners) if live and accumulated else []
        grounded_step = dataops is not None and owner in ('data_engineering', 'reporting')
        result = (call_executor(step, accumulated, registry, runtime_dataops_grounding=dataops)
                  if grounded_step else call_executor(step, accumulated, registry))
        dur_ms = int((_time.perf_counter() - _t_step) * 1000)

        jsonl_append(log, {
            "event": "step_done",
            "step_id": sid,
            "status": result["status"],
            "criteria_results": result.get("criteria_results", []),
            "tool_calls": result.get("tool_calls", 0),
            "llm_calls": result.get("llm_calls", 0),
            "duration_ms": dur_ms,
            "config_fp": step_fingerprint(owner, registry, config or {}),
            # Phase 4 routing telemetry (None/0 under the stub runtime).
            "provider": result.get("provider"),
            "model": result.get("model"),
            "prompt_tokens": result.get("prompt_tokens", 0),
            "completion_tokens": result.get("completion_tokens", 0),
            "cost_usd": result.get("cost_usd"),
            "latency_ms": result.get("latency_ms", 0),
            "error": result.get("error"),
        })
        ok = result["status"] == "ok"
        if ok and supplied_credits:
            delivery = acknowledge_delivery(step, result['output'], supplied_credits)
            deliveries[sid] = delivery
            result['handoff_receipt'] = delivery
        llm_total += result.get("llm_calls", 0)
        tool_total += result.get("tool_calls", 0)
        durations_ms.append(dur_ms)
        step_telemetry.append({
            "agent": owner, "status": result["status"],
            "llm_calls": result.get("llm_calls", 0),
            "tool_calls": result.get("tool_calls", 0),
            "prompt_tokens": result.get("prompt_tokens", 0),
            "completion_tokens": result.get("completion_tokens", 0),
            "cost_usd": result.get("cost_usd"),
            "latency_ms": result.get("latency_ms", 0),
            "provider": result.get("provider"),
            "model": result.get("model"),
        })
        if feed is not None:
            if ok:
                feed.task_progress(task_id, agent_id, 1.0, eta_s=0.0)
            feed.task_end(task_id, agent_id,
                          status="ok" if ok else "error",
                          error=result.get("error"),
                          llm_calls=result.get("llm_calls", 0),
                          tool_calls=result.get("tool_calls", 0),
                          deterministic=bool(step.get("deterministic")))
        if run_log is not None:
            if ok:
                run_log.step_complete(sid, owner, duration_ms=dur_ms,
                                      llm_calls=result.get("llm_calls", 0),
                                      tool_calls=result.get("tool_calls", 0),
                                      provider=result.get("provider"),
                                      model=result.get("model"),
                                      cost_usd=result.get("cost_usd"),
                                      latency_ms=result.get("latency_ms"))
            else:
                run_log.step_failed(sid, owner, result.get("error"), layer="criterion_failed")
        (run_dir / "steps").mkdir(exist_ok=True)
        (run_dir / "steps" / f"{sid}.json").write_text(json.dumps(result, indent=2))
        if not ok:
            if feed is not None and not defer_completion:
                feed.crew_end(status="failed")
            if run_log is not None and not defer_completion:
                run_log.run_complete(_run_summary(durations_ms, llm_total, tool_total, _t_run, _time))
            (run_dir / "final_output.json").write_text(json.dumps(
                {"status": "failed", "error": result.get("error")}, indent=2))
            return {"status": "failed", "step_failed": sid, "steps": step_telemetry, "run_summary": _run_summary(durations_ms, llm_total, tool_total, _t_run, _time)}
        accumulated[sid] = result["output"]

    if feed is not None and not defer_completion:
        feed.crew_end(status="ok")
    if run_log is not None and not defer_completion:
        run_log.run_complete(_run_summary(durations_ms, llm_total, tool_total, _t_run, _time))
    final = list(accumulated.values())[-1] if accumulated else {}
    (run_dir / "final_output.json").write_text(json.dumps(final, indent=2))
    if live:
        (run_dir / DELIVERIES_FILE).write_text(json.dumps(deliveries, indent=2), encoding='utf-8')
    return {"status": "ok", "steps": step_telemetry, "run_summary": _run_summary(durations_ms, llm_total, tool_total, _t_run, _time)}


def _run_summary(durations_ms, llm_total, tool_total, t_run_start, _time) -> dict:
    """run.complete payload — counts + wall time + p95 step latency."""
    p95 = 0
    if durations_ms:
        ordered = sorted(durations_ms)
        idx = max(0, int(round(0.95 * (len(ordered) - 1))))
        p95 = ordered[idx]
    return {
        "steps": len(durations_ms),
        "llm_calls": llm_total,
        "tool_calls": tool_total,
        "wall_ms": int((_time.perf_counter() - t_run_start) * 1000),
        "p95_ms": p95,
    }


def execute_run(ev: dict, run_dir: Path, registry: dict, *, config: dict, live: bool,
                grade: bool, feed=None, run_log=None) -> tuple[dict, dict | None]:
    """One budget/provenance boundary includes planning through grading."""
    from roboport_runtime.budget import BudgetPersistenceError, RunBudget, run_budget
    from roboport_runtime.config import config_for_crew, runtime_config_scope
    from roboport_runtime.handoffs import DELIVERIES_FILE, saved_receipt_artifacts, verify_closeout
    effective = config_for_crew(config, ev.get('target')) if live else config
    config_scope = runtime_config_scope(effective) if effective is not config else nullcontext()
    config = effective
    budget = RunBudget(config)
    budget.artifact_dir = run_dir.resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    metadata = {'mode': 'live' if live else 'synthetic', 'run_id': run_dir.resolve().as_posix(),
                'started_at': datetime.now(timezone.utc).isoformat(), 'eval_id': ev['id'],
                'target': ev.get('target'), 'telemetry_run_id': getattr(run_log, 'run_id', None), 'feed_path': str(feed.path.resolve()) if feed else None, 'ops_log_path': str(run_log.path.resolve()) if run_log else None, 'config': {k: config.get(k) for k in ('models', 'defaults', 'budgets', 'policy')},
                'expectations': ev.get('expectations', []), 'data_source': ev.get('data_source'), 'input_sha256': hashlib.sha256(json.dumps({'prompt': ev['prompt'], 'context': ev.get('context', {}), 'data_source': ev.get('data_source')}, sort_keys=True).encode()).hexdigest()}
    # Persist before the first provider call, so failed startup is auditable.
    (run_dir / 'provenance.json').write_text(json.dumps(metadata, indent=2))
    grading = None
    with config_scope, run_budget(budget):
        try:
            outcome = run_one(ev, run_dir, registry, config=config, feed=feed, run_log=run_log, defer_completion=True, live=live)
            if live and outcome['status'] == 'ok':
                plan = json.loads((run_dir / 'plan.json').read_text(encoding='utf-8'))
                final_path = run_dir / 'final_output.json'
                final = json.loads(final_path.read_text(encoding='utf-8')) if final_path.is_file() else None
                delivery_path = run_dir / DELIVERIES_FILE
                deliveries = json.loads(delivery_path.read_text(encoding='utf-8')) if delivery_path.is_file() else None
                handoffs = verify_closeout(plan, saved_receipt_artifacts(run_dir, plan), final, deliveries)
                (run_dir / 'handoffs.json').write_text(json.dumps(handoffs, indent=2), encoding='utf-8')
                if not handoffs['passed']:
                    outcome.update(status='failed', error='Handoff evidence failed verification')
            budget.remaining_seconds()
            if grade and outcome['status'] == 'ok':
                grading = call_grader(ev['expectations'], run_dir / 'run.log', run_dir, blockers=ev.get('blockers'))
                (run_dir / 'grading.json').write_text(json.dumps(grading, indent=2))
                if grading.get('blocker_failed') or grading.get('pass_rate') != 1.0:
                    outcome['status'] = 'failed'
                    outcome['error'] = 'grading failed or inconclusive'
        except Exception as exc:
            outcome = {'status': 'failed', 'error': str(exc), 'steps': []}
            (run_dir / 'final_output.json').write_text(json.dumps(outcome, indent=2))
            jsonl_append(run_dir / 'run.log', {'event': 'run_failed', 'error': str(exc)})
        finally:
            try:
                budget._persist()
            except BudgetPersistenceError as exc:
                outcome.update(status='failed', error=f'budget finalization failed: {exc}')
                (run_dir / 'final_output.json').write_text(json.dumps(outcome, indent=2))
                jsonl_append(run_dir / 'run.log', {'event': 'run_failed', 'layer': 'budget_finalization', 'error': str(exc)})
            if feed is not None:
                feed.crew_end(status=outcome['status'], error=outcome.get('error'))
            if run_log is not None:
                run_log.run_complete({**outcome.get('run_summary', {}), 'status': outcome['status'], 'error': outcome.get('error')})
    metadata.update({'status': outcome['status'], 'finished_at': datetime.now(timezone.utc).isoformat()})
    (run_dir / 'provenance.json').write_text(json.dumps(metadata, indent=2))
    return outcome, grading


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True, help="Agent or crew id (e.g., jd_crew)")
    ap.add_argument("--eval-set", default=None)
    ap.add_argument("--runs", type=int, default=3, help="Runs per eval (>=3 recommended)")
    ap.add_argument("--label", default=None, help="Output folder label; defaults to timestamp")
    ap.add_argument("--out", default=None, help="Override benchmark output dir")
    ap.add_argument("--grade", action="store_true", help="Run grader after each run")
    ap.add_argument("--feed-log", default=None, metavar="PATH",
                    help="Also emit control-surface lifecycle telemetry (JSONL) to "
                         "PATH. Tail it with control_surface/collector (runtime feed) "
                         "to watch the crew run on the dashboard.")
    ap.add_argument("--run-log", nargs="?", const="runs", default=None, metavar="DIR",
                    help="Also emit the Ops Console event stream to "
                         "DIR/<run_id>/run.log (default DIR: runs/). Tail it with "
                         "dashboard/bridge.py to watch the crew on the Ops Console.")
    ap.add_argument("--live", action="store_true",
                    help="Use the model-backed runtime (scripts/roboport_runtime) "
                         "instead of the stubs.")
    ap.add_argument("--provider", choices=["ollama", "anthropic", "routing"], default=None,
                    help="Backend for --live. Default: $ROBOPORT_PROVIDER or "
                         "'ollama'. Anthropic requires ANTHROPIC_API_KEY. 'routing' "
                         "picks per-hint from the routing policy in agent_config.yaml.")
    args = ap.parse_args()
    if args.eval_set is None:
        args.eval_set = str(REPO / "evals" / ("environment_investigation.json" if args.target == "environment_investigation" else "evals.json"))

    if args.live:
        if args.provider:
            os.environ["ROBOPORT_PROVIDER"] = args.provider
        try:
            from roboport_runtime import (  # type: ignore
                call_planner as _live_planner,
                call_executor as _live_executor,
                call_grader as _live_grader,
            )
            from roboport_runtime.client import health_check, provider  # type: ignore
            from roboport_runtime.config import config_for_crew, runtime_config_scope
        except ImportError as e:
            print(f"--live requires `pip install -r requirements.txt`: {e}", file=sys.stderr)
            return 2
        global call_planner, call_executor, call_grader
        call_planner, call_executor, call_grader = _live_planner, _live_executor, _live_grader

    registry_path = REPO / "agents" / "registry.json"
    if not registry_path.exists():
        print(f"registry not found: {registry_path}", file=sys.stderr)
        return 2
    registry = load_registry(REPO)
    config = load_agent_config()

    eval_set = json.loads(Path(args.eval_set).read_text())
    evals = [e for e in eval_set["evals"] if eval_set.get("target") == args.target or args.target == "*"]
    if not evals:
        print(f"no evals found for target='{args.target}' in {args.eval_set}", file=sys.stderr)
        return 2
    if args.live:
        try:
            for target in dict.fromkeys(ev.get("target", args.target) for ev in evals):
                with runtime_config_scope(config_for_crew(config, target)):
                    health_check()
                    print(f"--live: target={target} provider={provider().name}", file=sys.stderr)
        except RuntimeError as e:
            print(f"--live preflight failed: {e}", file=sys.stderr)
            return 2

    label = args.label or now_label()
    out_dir = Path(args.out) if args.out else (REPO / "evals" / "benchmarks" / label)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "target": args.target,
        "label": label,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "runs_per_eval": args.runs,
        "evals": [],
    }
    all_steps: list[dict] = []  # Phase 4: per-agent routing rollup across all runs

    for ev in evals:
        ev_dir = out_dir / f"eval_{ev['id']}"
        ev_summary = {"id": ev["id"], "runs": []}
        for n in range(1, args.runs + 1):
            run_dir = ev_dir / f"run_{n}"
            ev.setdefault("target", args.target)
            feed = None
            if args.feed_log:
                from roboport_runtime.feed_log import FeedLog  # lazy; stdlib-only
                feed = FeedLog(args.feed_log, run_id=f"{label}_{ev['id']}_run{n}")
            run_log = None
            if args.run_log:
                from roboport_runtime.run_log import RunLog  # lazy; stdlib-only
                rl_id = f"{label}_{ev['id']}_run{n}"
                run_log = RunLog(Path(args.run_log) / rl_id, run_id=rl_id)
            try:
                outcome, grading = execute_run(ev, run_dir, registry, config=config, live=args.live, grade=args.grade, feed=feed, run_log=run_log)
            finally:
                if feed is not None:
                    feed.close()
                if run_log is not None:
                    run_log.close()
            ev_summary["runs"].append({
                "n": n,
                "status": outcome["status"],
                "pass_rate": grading["pass_rate"] if grading else None,
                "blocker_failed": grading["blocker_failed"] if grading else None,
            })
            all_steps.extend(outcome.get("steps", []))
        summary["evals"].append(ev_summary)

    summary["routing"] = routing_summary(all_steps)

    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))

    failed = sum(1 for ev in summary["evals"] for r in ev["runs"] if r["status"] != "ok")
    total = sum(len(ev["runs"]) for ev in summary["evals"])
    print(f"benchmark: {total - failed}/{total} runs ok  -> {out_dir}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
