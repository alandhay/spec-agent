"""The eval suite's checking and summing up (specdev/evals); running it needs the emulator and the agent."""

import json

import pytest

from specdev import credits, evals
from specdev.bench import NO_REPORT
from specbot.tape import basic_to_tap


def screen(rows, report):
    rows = rows + [""] * (24 - len(rows))
    return "\n".join(f"{i:2d}|{r}" for i, r in enumerate(rows)) + f"\n\nreport: {report or NO_REPORT}"


def test_the_shipped_tasks_load_and_their_references_convert():
    tasks = evals.load()
    assert len(tasks) >= 10 and {t.kind for t in tasks} <= set(credits.BANDS)
    for task in tasks:
        for name, text in {**task.files, **task.reference}.items():
            if name.endswith(".bas"):
                basic_to_tap(text, name[:-4])                # no format errors
        file = task.check.get("file")
        assert not file or file in {**task.files, **task.reference}, task.id


def test_load_refuses_bad_tasks(tmp_path):
    path = tmp_path / "t.json"
    good = {"id": "a", "kind": "fix", "prompt": "p", "check": {}, "reference": {"a.bas": "10 STOP\n"}}
    for bad in ([good, good], [{**good, "kind": "nonsense"}], [{**good, "reference": {}}]):
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            evals.load(path)


def test_parse_screen():
    rows, report = evals.parse_screen(screen(["HELLO", "", "  x"], "0 OK, 20:1"))
    assert rows[:3] == ["HELLO", "", "  x"] and len(rows) == 24 and report == "0 OK, 20:1"
    assert evals.parse_screen(screen([], None))[1] is None


def test_score():
    out = screen(["1 x 7 = 7", "2 3 5 7 11 13 17 19 23 29 31 37 4", "1 43", "15"], "0 OK, 30:1")
    assert evals.score({"report": "0 OK", "text": ["1 x 7 = 7"]}, out) == []
    assert evals.score({"text": ["37 41 43"]}, out) == []              # wrapped across rows
    assert evals.score({"report": "0 OK", "text": ["MISSING"]}, out) == ["'MISSING' is not on the screen"]
    assert evals.score({"no_row": ["15"]}, out) == ["a row reads '15', which it should not"]
    assert evals.score({"report": "9 STOP"}, out) == ["report '0 OK, 30:1' (wanted '9 STOP')"]
    assert evals.score({"report": None}, out) == ["it should still be running, but stopped with '0 OK, 30:1'"]
    assert evals.score({"report": None}, screen(["O"], None)) == []
    assert evals.score({}, screen([], None)) == ["no report (wanted '0 OK')"]


def test_summary_compares_cycles_with_the_bands():
    low, high, _ = credits.BANDS["fix"]
    results = [{"task": "a", "kind": "fix", "passed": True, "cycles": low, "seconds": 10, "usd": 0.1},
               {"task": "a", "kind": "fix", "passed": False, "cycles": high + 1, "seconds": 30, "usd": 0.3},
               {"task": "b", "kind": "tweak", "passed": True, "cycles": None, "seconds": 5, "usd": None}]
    s = evals.summarise(results)
    a = s["tasks"]["a"]
    assert {k: a[k] for k in ("runs", "passed", "cycles", "cycles_max", "seconds", "usd")} == \
        {"runs": 2, "passed": 1, "cycles": (low + high + 1) / 2, "cycles_max": high + 1, "seconds": 20, "usd": 0.4}
    assert s["kinds"]["fix"]["in_band"] == 1 and s["kinds"]["fix"]["band"] == [low, high]
    assert s["total"]["passed"] == 2 and s["total"]["runs"] == 3
    text = evals.table(s)
    assert "all: 2/3 passed" in text and f"{low}-{high}" in text


def test_summary_gives_tokens_by_kind_model_and_role():
    run = {"task": "a", "kind": "fix", "passed": True, "cycles": 50, "seconds": 10, "usd": 0.2, "vendor_usd": 0.1,
           "tokens": {"input": 10, "output": 100, "cache_read": 1000, "cache_write": 500},
           "models": {"m-sonnet": {"input": 10, "output": 100, "cache_read": 1000, "cache_write": 500}},
           "roles": {"lead": {"input": 10, "output": 40, "cache_read": 600, "cache_write": 200},
                     "coder": {"input": 0, "output": 60, "cache_read": 400, "cache_write": 300}},
           "calls": {"lead": 3, "coder": 5}, "contexts": 1}
    other = {**run, "tokens": {"input": 30, "output": 300, "cache_read": 3000, "cache_write": 1500}, "contexts": 3,
             "calls": {"lead": 1, "coder": 1}}
    t = evals.summarise([run, other])["total"]
    assert t["tokens"] == {"input": 20, "output": 200, "cache_read": 2000, "cache_write": 1000}
    assert t["roles"]["coder"]["cache_write"] == 300 and t["models"]["m-sonnet"]["output"] == 100
    assert t["calls"] == {"lead": 2, "coder": 3} and t["contexts"] == 2 and t["vendor_usd"] == 0.1
    text = evals.table(evals.summarise([run, other]))
    assert "cache_write 1,000" in text and "coder contexts a run: 2" in text


def test_a_stop_counts_as_finishing():
    screen = "\n".join(f"{i:2}|" for i in range(23)) + "\n23|9 STOP statement, 40:1\n\nreport: 9 STOP statement, 40:1"
    assert evals.score({"report": "0 OK"}, screen) == []
    assert evals.score({"report": "0 OK"}, screen.replace("9 STOP statement", "2 Variable not found"))


def test_rescore_judges_kept_screens_by_the_current_checks(tmp_path):
    from specdev.evals.__main__ import rescore
    screen = "\n".join(f"{i:2}|" for i in range(11)) + "\n11| HELLO SPECTRUM\n" + \
        "\n".join(f"{i:2}|" for i in range(12, 23)) + "\n23|9 STOP statement, 40:1\n\nreport: 9 STOP statement, 40:1"
    old = {"task": "hello", "kind": "tweak", "passed": False, "problems": ["report '9 STOP' (wanted '0 OK')"],
           "screen": screen, "cycles": 10, "seconds": 5, "usd": 0.1}
    gone = {**old, "problems": ["no program to run (expected one .bas file)"], "screen": ""}
    (tmp_path / "r.jsonl").write_text(json.dumps(old) + "\n" + json.dumps(gone) + "\n", encoding="utf-8")
    again = rescore([tmp_path / "r.jsonl"])
    assert again[0]["passed"] and not again[1]["passed"]
