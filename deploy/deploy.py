"""Put the current code on the hosted instance and (re)start it.

    python deploy/deploy.py                 install or update specdev
    python deploy/deploy.py page            publish only the page (no restart, conversations are kept)
    python deploy/deploy.py run "COMMAND"   run a shell command on the instance, as root

Needs the AWS CLI, signed in, and the stack (deploy/specdev.yaml) created. The stack is `specdev` unless
SPECDEV_STACK names another (deploy/sites.json lists the sites; deploy/pipeline.py deploys each from its branch).
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STACK = os.environ.get("SPECDEV_STACK") or "specdev"
# The files kept out of the repository (who the MCP person and admins are, the MCP key): in deploy/ here, or
# where SPECDEV_DEPLOY_CONF says (the pipeline deploys from a temporary checkout that lacks them).
CONF = Path(os.environ.get("SPECDEV_DEPLOY_CONF") or ROOT / "deploy")
SUFFIX = "" if STACK == "specdev" else "-" + STACK        # per-stack files: mcp-key.txt, mcp-key-specdev-full.txt
MODEL = "global.anthropic.claude-sonnet-5"      # Sonnet 5.5 is not enabled on Bedrock in this account yet
SMALL_MODEL = "global.anthropic.claude-haiku-5-5"
# The cost levers that are on (specdev/OPTIMISE.md has what each saved). To turn one off on a running site
# without deploying code, delete its line from /etc/specdev.env and run `sudo systemctl restart specdev`.
COST = [
    f"SPECDEV_LEAD_MODEL={SMALL_MODEL}",      # the lead on Haiku, the coder stays on MODEL: half the cost, same passes
]
STARTING_BUDGET = "10"          # dollars a new person can spend before topping up
STOP_MINUTES = "120"            # the instance switches itself off after this long unused
MCP_PERSON_FILE = CONF / "mcp-person.txt"   # kept out of the repository
# Whose workbench assistants use through the MCP server: the sign-in address, from the environment or the
# file above ("" = no MCP server).
MCP_PERSON = os.environ.get("SPECDEV_MCP_PERSON") or (MCP_PERSON_FILE.read_text().strip() if MCP_PERSON_FILE.is_file() else "")
MCP_KEY_FILE = CONF / f"mcp-key{SUFFIX}.txt"     # the access key in the MCP address; made on first deploy, one per stack
# Who may use the admin page: sign-in addresses, one per line, kept out of the repository; else the MCP person.
ADMINS_FILE = CONF / "admins.txt"
ADMINS = (ADMINS_FILE.read_text().split() if ADMINS_FILE.is_file() else []) or ([MCP_PERSON] if MCP_PERSON else [])


def mcp_settings(out: dict[str, str]) -> list[str]:
    if not MCP_PERSON:
        return []
    found = subprocess.run(["aws", "cognito-idp", "admin-get-user", "--user-pool-id", out["UserPoolId"], "--username",
                            MCP_PERSON, "--output", "json", "--no-cli-pager"], capture_output=True, text=True)
    if found.returncode:                    # each stack has its own sign-ins: not invited to this one (yet)
        print(f"no MCP server on {STACK}: the MCP person has no sign-in there")
        return []
    if not MCP_KEY_FILE.is_file():
        import secrets

        MCP_KEY_FILE.write_text(secrets.token_urlsafe(24))
    person = json.loads(found.stdout)
    sub = next(a["Value"] for a in person["UserAttributes"] if a["Name"] == "sub")
    return [f"SPECDEV_MCP_KEY={MCP_KEY_FILE.read_text().strip()}", f"SPECDEV_MCP_USER={sub}",
            f"SPECDEV_URL={out['Url'].rstrip('/')}"]


def publish_page(out: dict[str, str]) -> None:
    """The page and its settings go to the bucket, so they load even while the instance is off."""
    config = {"auth": {"domain": out["AuthDomain"], "client": out["UserPoolClientId"], "cookie": "specdev_token"}}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(config, fh)
    aws("s3", "cp", fh.name, f"s3://{out['Bucket']}/site/api/config", "--content-type", "application/json",
        "--cache-control", "no-cache")
    Path(fh.name).unlink()
    html, css, js = "text/html; charset=utf-8", "text/css; charset=utf-8", "text/javascript; charset=utf-8"
    pages = {"index.html": html, "admin.html": html, "app.css": css, "app.js": js}   # as server.PAGE_FILES
    for page, content_type in pages.items():
        aws("s3", "cp", str(ROOT / "specdev" / "static" / page), f"s3://{out['Bucket']}/site/{page}",
            "--content-type", content_type,
            "--cache-control", "no-cache")    # browsers check for a new version each time, so a publish shows at once
    # The browser emulator that share links play in (JSSpeccy, pinned by its checksum in specdev/share.py).
    sys.path.insert(0, str(ROOT))
    from specdev.share import CONTENT_TYPES, player_files

    with tempfile.TemporaryDirectory() as folder:
        for name, data in player_files().items():
            path = Path(folder, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            aws("s3", "cp", str(path), f"s3://{out['Bucket']}/site/player/{name}",
                "--content-type", CONTENT_TYPES.get(path.suffix, "text/plain; charset=utf-8"))


def start(instance: str) -> None:
    """Make sure the instance is running and answering Systems Manager."""
    state = json.loads(aws("ec2", "describe-instances", "--instance-ids", instance))
    if state["Reservations"][0]["Instances"][0]["State"]["Name"] != "running":
        print("starting the instance...")
        aws("ec2", "start-instances", "--instance-ids", instance)
        aws("ec2", "wait", "instance-running", "--instance-ids", instance)
    for _ in range(40):
        info = json.loads(aws("ssm", "describe-instance-information", "--filters", f"Key=InstanceIds,Values={instance}"))
        if any(i["PingStatus"] == "Online" for i in info["InstanceInformationList"]):
            return
        time.sleep(5)
    sys.exit("the instance is running but not answering Systems Manager")


NOT_SENT = ("Could not connect to the endpoint URL",)         # the request never left: always safe to send again
CUT_OFF = ("Connection was closed", "Read timeout", "Connect timeout")  # it may have arrived: again unless it acts
TRIES = 8


def aws(*args: str) -> str:
    """Run an AWS CLI command; on an unreliable connection, try again while the network is what failed."""
    for attempt in range(1, TRIES + 1):
        result = subprocess.run(["aws", *args, "--output", "json", "--no-cli-pager"], capture_output=True, text=True)
        if not result.returncode:
            return result.stdout
        lost = any(s in result.stderr for s in NOT_SENT) or (
            args[:2] != ("ssm", "send-command") and any(s in result.stderr for s in CUT_OFF))
        if not lost or attempt == TRIES:
            break
        print(f"aws {' '.join(args[:2])}: no connection, trying again ({attempt}/{TRIES - 1})", flush=True)
        time.sleep(min(5 * attempt, 30))
    sys.exit(f"aws {' '.join(args[:2])} failed:\n{result.stderr.strip()}")


def outputs() -> dict[str, str]:
    stack = json.loads(aws("cloudformation", "describe-stacks", "--stack-name", STACK))["Stacks"][0]
    out = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
    # The site's own host names (the Aliases parameter, when the stack has one): where Stripe may send buyers back to.
    out["_Aliases"] = next((p.get("ParameterValue", "") for p in stack.get("Parameters", []) if p["ParameterKey"] == "Aliases"), "")
    return out


def bundle() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in [ROOT / "pyproject.toml", ROOT / "README.md", ROOT / "deploy" / "setup.sh", ROOT / "deploy" / "smoke.py",
                     *(ROOT / "specbot").rglob("*"), *(ROOT / "specdev").rglob("*")]:
            if path.is_file() and "__pycache__" not in path.parts:
                data = path.read_bytes()
                if path.suffix == ".sh":
                    data = data.replace(b"\r\n", b"\n")
                z.writestr(path.relative_to(ROOT).as_posix(), data)
    return buf.getvalue()


def run(instance: str, commands: list[str], timeout: int = 1800) -> int:
    """Run shell commands on the instance through Systems Manager; print what they print."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"commands": commands, "executionTimeout": [str(timeout)]}, fh)
    sent = json.loads(aws("ssm", "send-command", "--instance-ids", instance, "--document-name", "AWS-RunShellScript",
                          "--parameters", Path(fh.name).as_uri().replace("file:///", "file://")))
    Path(fh.name).unlink()
    command = sent["Command"]["CommandId"]
    while True:
        time.sleep(3)
        result = subprocess.run(["aws", "ssm", "get-command-invocation", "--command-id", command, "--instance-id",
                                 instance, "--output", "json", "--no-cli-pager"], capture_output=True, text=True)
        if result.returncode:
            continue                        # not registered yet
        state = json.loads(result.stdout)
        if state["Status"] not in ("Pending", "InProgress", "Delayed"):
            break
    print(state["StandardOutputContent"].rstrip())
    if state["StandardErrorContent"].strip():
        print("--- stderr ---\n" + state["StandardErrorContent"].rstrip())
    print(f"[{state['Status']}]")
    return 0 if state["Status"] == "Success" else 1


def record(out: dict[str, str], what: str) -> None:
    """Note in the bucket which commit is on this stack (deploy/pipeline.py status reads it)."""
    git = lambda *a: subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True).stdout.strip()
    note = {"commit": git("rev-parse", "HEAD"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--untracked-files=no")), "what": what,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(note, fh)
    aws("s3", "cp", fh.name, f"s3://{out['Bucket']}/code/deployed-{what}.json", "--content-type", "application/json")
    Path(fh.name).unlink()


def main() -> int:
    out = outputs()
    instance = out["InstanceId"]
    if sys.argv[1:2] == ["page"]:           # only the page changed: nothing is restarted
        publish_page(out)
        record(out, "page")
        print(f"published the page to {out['Url']}")
        return 0
    start(instance)
    if sys.argv[1:2] == ["run"]:
        return run(instance, sys.argv[2:])
    publish_page(out)

    key = "code/specdev.zip"
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as fh:
        fh.write(bundle())
    aws("s3", "cp", fh.name, f"s3://{out['Bucket']}/{key}")
    Path(fh.name).unlink()
    url = subprocess.run(["aws", "s3", "presign", f"s3://{out['Bucket']}/{key}", "--expires-in", "900"],
                         capture_output=True, text=True, check=True).stdout.strip()
    env = "\n".join([
        f"SPECDEV_COGNITO_POOL={out['UserPoolId']}",
        f"SPECDEV_COGNITO_CLIENT={out['UserPoolClientId']}",
        f"SPECDEV_COGNITO_DOMAIN={out['AuthDomain']}",
        f"SPECDEV_BUCKET={out['Bucket']}",
        "SPECDEV_DATA=/var/lib/specdev/data",
        "SPECDEV_ACTIVITY=/var/lib/specdev/last-active",
        "SPECDEV_SANDBOX=1",
        f"SPECDEV_ADMINS={','.join(ADMINS)}",
        f"SPECDEV_STOP_MINUTES={STOP_MINUTES}",
        f"SPECDEV_STARTING_BUDGET={STARTING_BUDGET}",
        # Packs are on sale once the Stripe key is in this SSM parameter (deploy/PAYMENTS.md); read with the instance's role.
        "SPECDEV_STRIPE_KEY_PARAM=/specdev/stripe/secret-key",
        f"SPECDEV_HOSTS={out.get('_Aliases', '')}",
        "CLAUDE_CODE_USE_BEDROCK=1",
        "AWS_REGION=us-east-1",
        f"ANTHROPIC_MODEL={MODEL}",
        f"ANTHROPIC_SMALL_FAST_MODEL={SMALL_MODEL}",
        f"ANTHROPIC_DEFAULT_HAIKU_MODEL={SMALL_MODEL}",
        *COST,
        "DISABLE_AUTOUPDATER=1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
        *mcp_settings(out),
    ])
    status = run(instance, [
        "set -e",
        "command -v unzip >/dev/null || (apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q unzip curl)",
        f"curl -fsSL '{url}' -o /tmp/specdev.zip",
        "rm -rf /opt/specdev/app.new && mkdir -p /opt/specdev/app.new",
        "unzip -q /tmp/specdev.zip -d /opt/specdev/app.new && rm /tmp/specdev.zip",
        f"cat >/etc/specdev.env <<'ENV'\n{env}\nENV",
        "bash /opt/specdev/app.new/deploy/setup.sh",
    ])
    if status == 0:
        record(out, "code")
        record(out, "page")
        print(f"\nspecdev is at {out['Url']} (stack {STACK})")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
