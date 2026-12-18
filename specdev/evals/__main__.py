"""Run the eval suite: see specdev/evals/__init__.py.

    python -m specdev.evals [TASK ...] [--repeat N] [--reference] [--timeout SECONDS] [--out DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from .. import credits
from ..bench import ROOT, Bench, BenchError
from . import cycles_of, load, score, summarise, table

SECRET_SETTINGS = {"SPECDEV_MCP_KEY", "SPECDEV_STRIPE_KEY"}


def verify(task, bench: Bench) -> tuple[list[str], str]:
    """Run the project's program on a clean emulator and check it: (problems, what the screen showed)."""
    file = task.check.get("file")
    if not file:
        sources = sorted(p.name for p in bench.programs.glob("*.bas"))
        file = sources[0] if len(sources) == 1 else bench.last_run if (bench.last_run or "").endswith(".bas") else None
    if not file:
        return ["no program to run (expected one .bas file)"], ""
    try:
        output = bench.run(file, task.wait, task.check.get("code"))
        problems = score(task.check, output)
        if task.check.get("play") and not problems:      # play it: the keys must move something
            played, _ = bench.play(task.check["play"])
            problems = [line for line in played.splitlines() if line.startswith("WARNING")]
            problems += [line for line in played.splitlines() if line.startswith("A BASIC report appeared")]
            output += "\n\n" + played
    except BenchError as exc:
        return [f"could not run {file}: {exc}"], ""
    return problems, output


def rescore(files: list[Path]) -> list[dict]:
    """Results scored again with the tasks' current checks, from the screens they kept. A play-tested task, or a
    run that made no program or timed out, keeps its problems (they cannot be judged again from the screen)."""
    tasks = {t.id: t for t in load()}
    out = []
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            task = tasks.get(r["task"])
            if task and r.get("screen") and not task.check.get("play"):
                kept = [p for p in r["problems"] if p.startswith(("no program", "could not run", "the agent was still"))]
                r["problems"] = kept + score(task.check, r["screen"])
                r["passed"] = not r["problems"]
            out.append(r)
    return out


def run_reference(task, folder: Path) -> dict:
    """Check a task's reference solution, without the agent: is the check itself right?"""
    programs = folder / "programs"
    programs.mkdir(parents=True)
    for name, text in {**task.files, **task.reference}.items():
        (programs / name).write_text(text, encoding="utf-8")
    bench = Bench(programs, home=folder)
    started = time.monotonic()
    try:
        problems = []
        for asm in sorted(programs.glob("*.asm")):
            try:
                bench.assemble(asm.name)
            except BenchError as exc:
                problems.append(f"could not assemble {asm.name}: {exc}")
        if not problems:
            problems, output = verify(task, bench)
        else:
            output = ""
    finally:
        bench.close()
    return {"task": task.id, "kind": task.kind, "reference": True, "passed": not problems, "problems": problems,
            "seconds": round(time.monotonic() - started, 1), "screen": output}


def run_agent(task, folder: Path, timeout: float) -> dict:
    """Give the task to the agent, as the workbench does, then check what it made."""
    from ..agent import Session  # needs claude-agent-sdk and a Claude Code login

    programs = folder / "programs"
    programs.mkdir(parents=True)
    for name, text in task.files.items():
        (programs / name).write_text(text, encoding="utf-8")
    bench = Bench(programs, home=folder)
    records: list[dict] = []
    session = Session(bench, price=lambda models: credits.card().cycles(models), on_done=records.append)
    started = time.monotonic()
    try:
        session.send(task.prompt)
        seen = 0
        while session.running and time.monotonic() - started < timeout:
            seen = session.wait_change(seen, 5)
        timed_out = session.running
        if timed_out:
            session.stop()
            deadline = time.monotonic() + 60
            while session.running and time.monotonic() < deadline:
                seen = session.wait_change(seen, 5)
        seconds = round(time.monotonic() - started, 1)
        session.close()
        record = records[-1] if records else {}
        problems, output = verify(task, bench)
        if timed_out:
            problems.insert(0, f"the agent was still working after {timeout:.0f} s")
        errors = [e["text"] for e in session.events if e.get("kind") == "error"]
    finally:
        bench.close()
    return {"task": task.id, "kind": task.kind, "passed": not problems, "problems": problems,
            "cycles": cycles_of(record) if record else None, "usd": record.get("cost"),
            "seconds": seconds, "calls": record.get("calls"), "tools": record.get("tools"),
            "tokens": record.get("tokens"), "models": record.get("models"), "roles": record.get("roles"),
            "contexts": record.get("contexts"),
            "vendor_usd": round(credits.card().vendor_usd(record.get("models") or {}), 4) if record else None,
            "card": credits.card().version, "errors": errors,
            "unfinished": bool(record.get("unfinished")), "screen": output,
            "files": sorted(p.name for p in programs.iterdir() if p.is_file())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m specdev.evals", description="Run the agent eval suite.")
    parser.add_argument("tasks", nargs="*", help="task ids (default: all)")
    parser.add_argument("--repeat", type=int, default=1, help="runs of each task (the agent varies)")
    parser.add_argument("--reference", action="store_true", help="check the reference solutions; no agent, no cost")
    parser.add_argument("--timeout", type=float, default=900, help="seconds the agent may take on a task")
    parser.add_argument("--out", type=Path, default=ROOT / "data" / "evals", help="where results are written")
    parser.add_argument("--keep", action="store_true", help="keep each run's folder (printed)")
    parser.add_argument("--label", default="", help="a name for this run (in the results file's name and records)")
    parser.add_argument("--rescore", nargs="+", type=Path, metavar="RESULTS",
                        help="score results files again with the current checks (no agent, no emulator) and summarise")
    args = parser.parse_args(argv)
    if args.rescore:
        print(table(summarise(rescore(args.rescore))))
        return 0
    label = "".join(c for c in args.label if c.isalnum() or c in "-_.")

    tasks = load()
    if args.tasks:
        unknown = set(args.tasks) - {t.id for t in tasks}
        if unknown:
            parser.error(f"no such task: {', '.join(sorted(unknown))}")
        tasks = [t for t in tasks if t.id in args.tasks]
    args.out.mkdir(parents=True, exist_ok=True)
    log = args.out / (f"results-{time.strftime('%Y%m%d-%H%M%S')}{'-reference' if args.reference else ''}"
                      f"{'-' + label if label else ''}.jsonl")
    # what the run was made with: the settings that change the agent (models, thinking, the cost levers)
    setup = {k: v for k, v in sorted(os.environ.items())
             if k.startswith("SPECDEV_") and k not in SECRET_SETTINGS or k in ("ANTHROPIC_MODEL",)}
    results = []
    for task in tasks:
        for n in range(1 if args.reference else args.repeat):
            folder = Path(tempfile.mkdtemp(prefix=f"eval-{task.id}-"))
            result = run_reference(task, folder) if args.reference else run_agent(task, folder, args.timeout)
            result["run"] = n + 1
            result["label"], result["setup"] = label, setup
            results.append(result)
            with open(log, "a", encoding="utf-8") as out:
                out.write(json.dumps(result) + "\n")
            mark = "pass" if result["passed"] else "FAIL"
            cost = f"  {result['cycles']} cycles" if result.get("cycles") is not None else ""
            print(f"{mark} {task.id} #{n + 1}  {result['seconds']} s{cost}"
                  + "".join(f"\n     {p}" for p in result["problems"]) + (f"\n     kept in {folder}" if args.keep else ""),
                  flush=True)
            if not result["passed"] and args.reference:
                print(result["screen"], flush=True)
            if not args.keep:
                import shutil

                shutil.rmtree(folder, ignore_errors=True)
    print()
    print(table(summarise(results)))
    print(f"\nresults: {log}")
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
