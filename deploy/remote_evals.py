"""Run the agent eval suite (python -m specdev.evals) on a hosted instance, with this checkout's code.

    python deploy/remote_evals.py LABEL [--set SPECDEV_X=value ...] [-- EVAL ARGUMENTS]
    python deploy/remote_evals.py baseline -- --repeat 2
    python deploy/remote_evals.py thinking-1500 --set SPECDEV_THINKING_TOKENS=1500
    python deploy/remote_evals.py LABEL --fetch             # results of a run started earlier (it waits for them)

The instance has what the evals need and this PC may not: Fuse, sjasmplus, Landlock and the model on Bedrock
(real tokens: see the cost in the summary). The stack is SPECDEV_STACK, else specdev-full (the test site).

The code is this checkout's (deploy.bundle(), so commit or not as you like), unpacked into
/var/lib/specdev/evals/LABEL/app, away from the running site's /opt/specdev/app; the site is not restarted.
The run uses the site's settings (/etc/specdev.env: Bedrock, the models, the sandbox) with ``--set`` on top,
keeps the instance awake while it runs, and leaves its log and results in the bucket under evals/LABEL/;
they are fetched into data/evals/remote/LABEL/.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("SPECDEV_STACK", "specdev-full")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy import ROOT, aws, bundle, outputs, run, start

BASE = "/var/lib/specdev/evals"
POLL_S = 60


def remote_script(label: str, url: str, settings: list[str], eval_args: list[str], bucket: str) -> list[str]:
    folder = f"{BASE}/{label}"
    env_lines = "\n".join(settings + [f"SPECDEV_DATA={folder}/data", "HOME=/var/lib/specdev"])
    evals = " ".join(shlex.quote(a) for a in ["--out", f"{folder}/out", "--label", label, *eval_args])
    inner = f"""set -a; . {folder}/env; set +a
cd {folder}/app
( while true; do touch "$SPECDEV_ACTIVITY" 2>/dev/null; sleep 60; done ) & awake=$!
/opt/specdev/venv/bin/python -m specdev.evals {evals} > {folder}/log 2>&1
echo $? > {folder}/exit
kill $awake
"""
    outer = f"""runuser -u specdev -- bash {folder}/run.sh
/snap/bin/aws s3 cp {folder}/log s3://{bucket}/evals/{label}/log --only-show-errors
/snap/bin/aws s3 cp {folder}/out s3://{bucket}/evals/{label}/ --recursive --only-show-errors
/snap/bin/aws s3 cp {folder}/exit s3://{bucket}/evals/{label}/exit --only-show-errors
rm -f {folder}/env
"""
    return [
        "set -e",
        f"rm -rf {folder} && mkdir -p {folder}/app",
        f"curl -fsSL '{url}' -o {folder}/app.zip && unzip -q {folder}/app.zip -d {folder}/app && rm {folder}/app.zip",
        # the site's settings (root only) for this run alone, readable by the run's user, removed when it ends
        f"cp /etc/specdev.env {folder}/env && printf '%s\\n' {shlex.quote(env_lines)} >> {folder}/env",
        f"cat > {folder}/run.sh <<'RUN'\n{inner}RUN",
        f"cat > {folder}/outer.sh <<'OUTER'\n{outer}OUTER",
        f"chown -R specdev:specdev {folder} && chmod 600 {folder}/env",
        f"/snap/bin/aws s3 rm s3://{bucket}/evals/{label}/ --recursive --only-show-errors || true",
        f"nohup bash {folder}/outer.sh > {folder}/outer.log 2>&1 &",
        f"echo started {label}",
    ]


def fetch(label: str, bucket: str) -> int:
    """Wait for a run's results in the bucket, copy them here and print its summary."""
    here = ROOT / "data" / "evals" / "remote" / label
    while True:
        done = subprocess.run(["aws", "s3", "ls", f"s3://{bucket}/evals/{label}/exit"], capture_output=True, text=True)
        if done.returncode == 0 and done.stdout.strip():
            break
        print(f"{time.strftime('%H:%M')} {label}: still running", flush=True)
        time.sleep(POLL_S)
    here.mkdir(parents=True, exist_ok=True)
    aws("s3", "cp", f"s3://{bucket}/evals/{label}/", str(here), "--recursive")
    log = (here / "log").read_text(encoding="utf-8", errors="replace") if (here / "log").exists() else ""
    print(log[log.rfind("\ntask "):] if "\ntask " in log else log[-4000:])
    print(f"results in {here}")
    return int((here / "exit").read_text().strip() or 1)


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__)
        return 2
    label, rest = argv[0], argv[1:]
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", label):
        sys.exit("A label is letters, digits, dots, dashes and underscores.")
    eval_args = rest[rest.index("--") + 1:] if "--" in rest else []
    own = rest[:rest.index("--")] if "--" in rest else rest
    settings = [own[i + 1] for i, a in enumerate(own) if a == "--set"]
    for s in settings:
        if not re.fullmatch(r"(SPECDEV_[A-Z0-9_]+|ANTHROPIC_[A-Z0-9_]+)=[A-Za-z0-9._:/-]*", s):
            sys.exit(f"--set takes NAME=value for a SPECDEV_ or ANTHROPIC_ setting: {s!r}")
    out = outputs()
    if "--fetch" in own:
        return fetch(label, out["Bucket"])
    instance = out["InstanceId"]
    start(instance)
    key = f"evals/{label}.zip"
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as fh:
        fh.write(bundle())
    aws("s3", "cp", fh.name, f"s3://{out['Bucket']}/{key}")
    Path(fh.name).unlink()
    url = subprocess.run(["aws", "s3", "presign", f"s3://{out['Bucket']}/{key}", "--expires-in", "900"],
                         capture_output=True, text=True, check=True).stdout.strip()
    if run(instance, remote_script(label, url, settings, eval_args, out["Bucket"]), timeout=600):
        return 1
    return fetch(label, out["Bucket"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
