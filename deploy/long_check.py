"""Check on the hosted site that a long conversation is charged at the long-prompt rates (rates.json, "long").

    SPECDEV_STACK=specdev-full python deploy/long_check.py        (needs the AWS CLI signed in; real tokens, well under $1)

Signs in as a throwaway person, saves some long source files in their project and asks the lead to read them,
a couple at a time, until its prompt is well past the length its model charges more for (Haiku 5.5: 100,000
tokens). Then reads the person's request log (from the bucket, where the server copies it every minute) and
checks each request: priced as the card prices its tokens, with the long part noted when, and only when,
its prompts were that long. The person, their folder and their records are removed at the end.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deploy import STACK, aws, outputs, run, start

from specdev import credits

WHO = "specdev-long-check@example.com"
FILES, LINES = 12, 420                  # each file about 40 KB: under what one Read may return
WORDS = ("border", "sprite", "attribute", "contended", "register", "interrupt", "screen", "colour", "keyboard", "shadow",
         "stack", "buffer", "raster", "beeper", "vector", "counter")
KINDS = ("input", "cache_read", "cache_write")


def listing(n: int) -> str:
    """An include file of comments, different in each file and line so nothing is skipped as a repeat."""
    pick = lambda i: WORDS[(i * 7 + n * 3 + i // 16) % len(WORDS)]
    return "\n".join(f"; {n:02}-{i:03} " + " ".join(pick(i * 5 + k * k) for k in range(11)) for i in range(LINES)) + "\n"


def main() -> int:
    if STACK == "specdev":
        sys.exit("this is for the test site: set SPECDEV_STACK=specdev-full")
    out = outputs()
    url, pool, bucket = out["Url"].rstrip("/"), out["UserPoolId"], out["Bucket"]
    start(out["InstanceId"])
    user = ("--user-pool-id", pool, "--username", WHO)
    subprocess.run(["aws", "cognito-idp", "admin-delete-user", *user, "--no-cli-pager"], capture_output=True)
    made = json.loads(aws("cognito-idp", "admin-create-user", *user, "--message-action", "SUPPRESS"))
    person = next(a["Value"] for a in made["User"]["Attributes"] if a["Name"] == "sub")
    if not re.fullmatch(r"[0-9a-f-]{36}", person):
        sys.exit("unexpected person id")
    try:
        password = "Aa1!" + secrets.token_urlsafe(18)
        aws("cognito-idp", "admin-set-user-password", *user, "--password", password, "--permanent")
        token = json.loads(aws("cognito-idp", "admin-initiate-auth", "--user-pool-id", pool, "--client-id",
                               out["UserPoolClientId"], "--auth-flow", "ADMIN_USER_PASSWORD_AUTH", "--auth-parameters",
                               f"USERNAME={WHO},PASSWORD={password}"))["AuthenticationResult"]["IdToken"]
        return check(url, token, bucket, person)
    finally:
        subprocess.run(["aws", "cognito-idp", "admin-delete-user", *user, "--no-cli-pager"], capture_output=True)
        run(out["InstanceId"], [f"rm -rf /var/lib/specdev/data/{person}", "echo removed the test folder"])
        for prefix in ("people", "library"):
            subprocess.run(["aws", "s3", "rm", f"s3://{bucket}/{prefix}/{person}/", "--recursive", "--only-show-errors",
                            "--no-cli-pager"])


def check(url: str, token: str, bucket: str, person: str) -> int:
    def call(path: str, body: dict | None = None) -> dict:
        for attempt in range(20):
            request = urllib.request.Request(url + path, None if body is None else json.dumps(body).encode(), {
                "Cookie": f"specdev_token={token}", "Content-Type": "application/json", "User-Agent": "specdev-check"})
            try:
                with urllib.request.urlopen(request, timeout=30) as reply:
                    return json.loads(reply.read() or b"{}")
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    sys.exit(f"{path}: {exc.code} {exc.read()[:300]!r}")
            except OSError:
                pass
            time.sleep(6)                   # the server is still starting
        sys.exit(f"{path}: no answer")

    def log(count: int) -> list[dict]:
        """The person's request log, once it has ``count`` requests in it (copied to the bucket every minute)."""
        for _ in range(20):
            got = subprocess.run(["aws", "s3", "cp", f"s3://{bucket}/people/{person}/log.jsonl", "-", "--no-cli-pager"],
                                 capture_output=True, text=True, encoding="utf-8")
            rows = [json.loads(line) for line in got.stdout.splitlines() if line.strip()]
            rows = [r for r in rows if r.get("models")]
            if len(rows) >= count:
                return rows
            time.sleep(8)
        sys.exit("the request log did not reach the bucket")

    call("/api/files")
    for n in range(1, FILES + 1):
        call("/api/file", {"name": f"notes{n:02}.inc", "text": listing(n)})
    print(f"saved {FILES} files; talking to the agent")
    asked = 0
    for first in [*range(1, FILES + 1, 3), 0, 0]:
        text = (f"Read the whole of notes{first:02}.inc, notes{first + 1:02}.inc and notes{first + 2:02}.inc yourself with your "
                "Read tool, without a limit. Do not call the coder, change anything or run anything. Then tell me "
                "only the last line of each." if first else
                "Without reading anything again or calling the coder: which files have you read so far? One line.")
        call("/api/message", {"text": text})
        asked += 1
        deadline = time.time() + 300
        while True:
            time.sleep(3)
            state = call("/api/events?generation=0&after=0")
            if not state["running"]:
                break
            if time.time() > deadline:
                sys.exit("the agent is still working after five minutes")
        last = state["events"][-1]
        print(f"message {asked}: {last['kind']}, {last.get('cycles')} cycles {str(last.get('text') or '')[:120]}", flush=True)
        if last["kind"] != "done" or last.get("error"):
            sys.exit("the agent did not finish")
    rows = log(asked)
    return report(rows, credits.card())


def report(rows: list[dict], card: credits.RateCard) -> int:
    bad, longs = 0, 0
    for n, row in enumerate(rows, 1):
        for model, used in row["models"].items():
            over, calls = card.long_over(model), max(1, (row.get("calls") or {}).get("lead", 1))
            prompt = sum(int(used.get(k) or 0) for k in KINDS)
            long = used.get("long")
            longs += bool(long)
            print(f"{n}: {model} prompt {prompt:,} in {calls} call(s), output {used.get('output'):,}, long {long or 'none'}")
            if over and ((prompt <= over and long) or (prompt / calls > over and not long)):
                bad += 1
                print("   WRONG: the long part does not fit the prompts")
        due = card.charge(row["models"])
        flat = card.charge({m: {k: v for k, v in u.items() if k != "long"} for m, u in row["models"].items()})
        ok = row.get("priced") == due and row.get("cycles") == due
        bad += not ok
        print(f"   charged {row.get('cycles')} (card {row.get('card')}: {due}; without the long rates {flat}), "
              f"cost at vendor prices ${card.vendor_usd(row['models']):.4f}, by the SDK ${row.get('cost')}"
              + ("" if ok else "   WRONG"))
    if not longs:
        print("no prompt got long enough to test the long rates")
    print("FAIL" if bad or not longs else "OK: long prompts are charged at the long rates")
    return 1 if bad or not longs else 0


if __name__ == "__main__":
    raise SystemExit(main())
