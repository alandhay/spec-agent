"""An eval suite for the workbench's agent: does it make programs that work, and what do they cost?

Each task in ``tasks.json`` is a request as a person might make it, maybe with files to start from,
and a check the harness makes itself on the emulator once the agent has finished (it does not take
the agent's word): the program's BASIC report, text that must (``text``) or must not (``no_row``)
be on the screen. A task with ``"report": null`` must still be running after ``wait`` seconds.
With ``play`` (a play_test script) the harness then plays it, and any warning (the screen never
changed, nothing changed while keys were held, the program stopped) fails the task.
Each task also has a ``reference`` solution, so the checks themselves can be tested without the
agent (``--reference``; CI does this on its headless Fuse).

    python -m specdev.evals                     # every task once, with the agent (costs real tokens)
    python -m specdev.evals fizzbuzz --repeat 3
    python -m specdev.evals --reference         # the checks against the reference solutions, no agent

Results go to ``evals/results-<time>.jsonl`` under the data folder, one line per run: passed or not,
why, cycles (priced with the current rate card), dollars, seconds, model calls, tools. The summary
compares each kind's cycles with the estimate bands the page shows (credits.BANDS).

This module holds the parts that need no emulator or agent (loading, checking, summing up); the
runner is in ``__main__``.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from .. import credits

TASKS = Path(__file__).resolve().parent / "tasks.json"
ROW = 32                                    # characters in a screen row, for text that wraps


@dataclass
class Task:
    id: str
    kind: str                               # a key of credits.BANDS: tweak, fix, feature, program, picture
    prompt: str
    check: dict
    files: dict[str, str] = field(default_factory=dict)       # the project as it starts
    reference: dict[str, str] = field(default_factory=dict)   # a solution that passes the check

    @property
    def wait(self) -> float:
        return float(self.check.get("wait", 60))


def load(path: Path = TASKS) -> list[Task]:
    tasks = [Task(**raw) for raw in json.loads(path.read_text(encoding="utf-8"))]
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task ids must be unique")
    for task in tasks:
        if task.kind not in credits.BANDS:
            raise ValueError(f"{task.id}: kind {task.kind!r} is not one of {sorted(credits.BANDS)}")
        if not task.reference:
            raise ValueError(f"{task.id}: no reference solution")
    return tasks


def parse_screen(output: str) -> tuple[list[str], str | None]:
    """A Bench.run result (``NN|row`` lines, then ``report: ...``) as its 24 rows and its report (None: none)."""
    rows, report = [], None
    for line in output.splitlines():
        if len(line) >= 3 and line[2] == "|" and line[:2].strip().isdigit():
            rows.append(line[3:])
        elif line.startswith("report: "):
            text = line[len("report: "):]
            report = None if text.startswith("(no BASIC report") else text
    return rows, report


# A program that ran to its end: 0 OK, or a STOP (the task prompts say "then stops", and a STOP is a fair way to
# do that). A STOP left in part-way would have cut the output short, which the text checks catch.
FINISHED = ("0 OK", "9 STOP statement")


def score(check: dict, output: str) -> list[str]:
    """What is wrong with a run's output, by the task's check; empty when it passed."""
    rows, report = parse_screen(output)
    problems = []
    wanted = check.get("report", "0 OK")
    if wanted is None:
        if report is not None:
            problems.append(f"it should still be running, but stopped with {report!r}")
    elif report is None:
        problems.append(f"no report (wanted {wanted!r})")
    elif not report.startswith(wanted) and not (wanted == "0 OK" and report.startswith(FINISHED)):
        problems.append(f"report {report!r} (wanted {wanted!r})")
    lines = "\n".join(rows)
    flowed = "".join(row.ljust(ROW) for row in rows)        # text PRINTed across a row's end
    for text in check.get("text", []):
        if text not in lines and text not in flowed:
            problems.append(f"{text!r} is not on the screen")
    stripped = {row.strip() for row in rows}
    for text in check.get("no_row", []):
        if text in stripped:
            problems.append(f"a row reads {text!r}, which it should not")
    return problems


def cycles_of(record: dict) -> int:
    """What a request would be charged at the current rate card."""
    return credits.card().charge(record.get("models") or {})


TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")


def usage(runs: list[dict]) -> dict:
    """Mean tokens a run, by kind, by model and by role (lead / coder); mean model calls and coder contexts."""
    counted = [r for r in runs if r.get("tokens")]
    n = len(counted) or 1

    def mean(values) -> float:
        return round(sum(values) / n, 1)

    models: dict[str, dict[str, float]] = {}
    roles: dict[str, dict[str, float]] = {}
    for r in counted:
        for model, spent in (r.get("models") or {}).items():
            into = models.setdefault(model, {k: 0.0 for k in TOKEN_KINDS})
            for k in TOKEN_KINDS:
                into[k] += (spent.get(k) or 0) / n
        for role, spent in (r.get("roles") or {}).items():
            into = roles.setdefault(role, {k: 0.0 for k in TOKEN_KINDS})
            for k in TOKEN_KINDS:
                into[k] += (spent.get(k) or 0) / n
    calls = {who: mean((r.get("calls") or {}).get(who, 0) for r in counted) for who in ("lead", "coder")}
    return {"tokens": {k: mean((r["tokens"].get(k) or 0) for r in counted) for k in TOKEN_KINDS},
            "models": {m: {k: round(v, 1) for k, v in spent.items()} for m, spent in models.items()},
            "roles": {m: {k: round(v, 1) for k, v in spent.items()} for m, spent in roles.items()},
            "calls": calls, "contexts": mean(r.get("contexts") or 0 for r in counted),
            "vendor_usd": round(sum(r.get("vendor_usd") or 0 for r in counted) / n, 4)}


def summarise(results: list[dict]) -> dict:
    """Per task and per kind: runs, passes, median cycles and seconds; for kinds, the band it should fall in."""
    def figures(runs: list[dict]) -> dict:
        cycles = [r["cycles"] for r in runs if r.get("cycles") is not None]
        seconds = [r["seconds"] for r in runs if r.get("seconds") is not None]
        return {"runs": len(runs), "passed": sum(1 for r in runs if r["passed"]),
                "cycles": statistics.median(cycles) if cycles else None,
                "cycles_mean": round(statistics.mean(cycles), 1) if cycles else None,
                "cycles_max": max(cycles) if cycles else None,
                "seconds": statistics.median(seconds) if seconds else None,
                "usd": round(sum(r.get("usd") or 0 for r in runs), 4),
                **usage(runs)}

    by_task: dict[str, list[dict]] = {}
    by_kind: dict[str, list[dict]] = {}
    for r in results:
        by_task.setdefault(r["task"], []).append(r)
        by_kind.setdefault(r["kind"], []).append(r)
    kinds = {}
    for kind, runs in by_kind.items():
        low, high, _ = credits.BANDS[kind]
        f = figures(runs)
        inside = [r for r in runs if r.get("cycles") is not None and low <= r["cycles"] <= high]
        kinds[kind] = {**f, "band": [low, high], "in_band": len(inside)}
    total = figures(results)
    return {"tasks": {t: figures(runs) for t, runs in by_task.items()}, "kinds": kinds, "total": total}


def table(summary: dict) -> str:
    """The summary as text, for the console."""
    def cell(v, width):
        return ("-" if v is None else str(round(v) if isinstance(v, float) else v)).rjust(width)

    out = [f"{'task':<20}{'passed':>9}{'cycles':>8}{'max':>7}{'secs':>7}{'$':>8}"]
    for task, f in summary["tasks"].items():
        out.append(f"{task:<20}{f['passed']:>5}/{f['runs']:<3}{cell(f['cycles'], 8)}{cell(f['cycles_max'], 7)}"
                   f"{cell(f['seconds'], 7)}{f['usd']:>8.2f}")
    out.append("")
    out.append(f"{'kind':<20}{'passed':>9}{'cycles':>8}{'band':>12}{'in band':>9}")
    for kind, f in summary["kinds"].items():
        band = f"{f['band'][0]}-{f['band'][1]}"
        out.append(f"{kind:<20}{f['passed']:>5}/{f['runs']:<3}{cell(f['cycles'], 8)}{band:>12}{f['in_band']:>6}/{f['runs']}")
    t = summary["total"]
    out.append("")
    out.append(f"all: {t['passed']}/{t['runs']} passed, ${t['usd']:.2f}; a run on average: {t['cycles_mean']} cycles, "
               f"${t['vendor_usd']:.3f} at the card's vendor prices")
    out.append("tokens a run:   " + "  ".join(f"{k} {round(v):,}" for k, v in t["tokens"].items()))
    for role, spent in t["roles"].items():
        out.append(f"  {role:<13} " + "  ".join(f"{k} {round(v):,}" for k, v in spent.items()))
    for model, spent in t["models"].items():
        out.append(f"  {model[-28:]:<28} " + "  ".join(f"{k} {round(v):,}" for k, v in spent.items()))
    out.append(f"model calls a run: lead {t['calls']['lead']}, coder {t['calls']['coder']}; "
               f"coder contexts a run: {t['contexts']}")
    return "\n".join(out)
