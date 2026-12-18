"""The two hosted sites, each a stack running one branch (deploy/sites.json).

    python deploy/pipeline.py status              each site: its branch, what is deployed, what is waiting
    python deploy/pipeline.py sync                merge each branch a site follows into its branch (full <- main)
    python deploy/pipeline.py test [SITE ...]     the unit tests, on each site's branch
    python deploy/pipeline.py deploy [SITE ...]   deploy each site's branch to its stack (code and page)
    python deploy/pipeline.py page [SITE ...]     publish only the page (no restart)
    python deploy/pipeline.py release [SITE ...]  sync, test, then deploy; stops at the first failure

With no SITE, every site. Work is done in a temporary checkout of each branch, so this folder's own
checkout, branch and uncommitted changes are never touched. What is deployed is the branch as committed
here (local branches): push it as well with --push. A merge that conflicts stops the pipeline with nothing
merged; resolve it by hand on the branch (git switch full; git merge main) and run it again.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITES = json.loads((ROOT / "deploy" / "sites.json").read_text(encoding="utf-8"))["sites"]
PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def git(*args: str, cwd: Path = ROOT, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and result.returncode:
        sys.exit(f"git {' '.join(args)} failed:\n{result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def checked_out_at(branch: str) -> Path | None:
    """The folder where this branch is checked out, if it is (git allows a branch in one place only)."""
    path = None
    for line in git("worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


@contextmanager
def checkout(branch: str, detach: bool = True):
    """A temporary checkout of the branch (detached at its tip unless it is to be committed to)."""
    folder = Path(tempfile.mkdtemp(prefix=f"specdev-{branch}-"))
    try:
        if detach:
            git("worktree", "add", "--detach", str(folder), branch)
        else:
            where = checked_out_at(branch)
            if where:
                sys.exit(f"{branch} is checked out at {where}: switch that folder to another branch first, "
                         f"or run the merge there (git merge ...)")
            git("worktree", "add", str(folder), branch)
        yield folder
    finally:
        git("worktree", "remove", "--force", str(folder), check=False)
        shutil.rmtree(folder, ignore_errors=True)


def chosen(names: list[str]) -> list[dict]:
    if not names:
        return SITES
    known = {s["name"]: s for s in SITES}
    unknown = [n for n in names if n not in known]
    if unknown:
        sys.exit(f"no site {', '.join(unknown)}; the sites are {', '.join(known)}")
    return [known[n] for n in names]


def deployed(site: dict, what: str) -> dict | None:
    stack = subprocess.run(["aws", "cloudformation", "describe-stacks", "--stack-name", site["stack"], "--query",
                            "Stacks[0].Outputs[?OutputKey=='Bucket'].OutputValue", "--output", "text", "--no-cli-pager"],
                           capture_output=True, text=True)
    if stack.returncode:
        return None
    note = subprocess.run(["aws", "s3", "cp", f"s3://{stack.stdout.strip()}/code/deployed-{what}.json", "-",
                           "--no-cli-pager"], capture_output=True, text=True)
    return json.loads(note.stdout) if not note.returncode else {}


def status(sites: list[dict]) -> int:
    for site in sites:
        branch = site["branch"]
        tip = git("rev-parse", "--short", branch, check=False) or "(no branch)"
        print(f"{site['name']}: branch {branch} at {tip}, stack {site['stack']}, {', '.join(site['domains'])}")
        for source in site.get("follows", []):
            waiting = git("rev-list", "--count", f"{branch}..{source}", check=False)
            print(f"  {waiting or '?'} commit(s) on {source} not yet merged into {branch}")
        upstream = git("rev-list", "--count", f"origin/{branch}..{branch}", check=False)
        print(f"  {upstream or '?'} commit(s) not pushed to origin/{branch}")
        for what in ("code", "page"):
            note = deployed(site, what)
            if note is None:
                print(f"  {what}: the stack {site['stack']} does not exist")
            elif not note:
                print(f"  {what}: no record of a deploy")
            else:
                behind = git("rev-list", "--count", f"{note['commit']}..{branch}", check=False)
                print(f"  {what}: {note['commit'][:7]} deployed {note['at']}"
                      f"{' (with uncommitted changes)' if note.get('dirty') else ''}"
                      f"{f', {behind} commit(s) behind {branch}' if behind not in ('', '0') else ', up to date'}")
    return 0


def sync(sites: list[dict], push: bool) -> int:
    for site in sites:
        branch = site["branch"]
        for source in site.get("follows", []):
            waiting = git("rev-list", "--count", f"{branch}..{source}")
            if waiting == "0":
                print(f"{branch} already has everything on {source}")
                continue
            where = checked_out_at(branch)
            folder_cm = None if where else checkout(branch, detach=False)
            folder = where or folder_cm.__enter__()
            try:
                if where and git("status", "--porcelain", "--untracked-files=no", cwd=where):
                    sys.exit(f"{branch} is checked out at {where} with uncommitted changes: commit or stash them first")
                print(f"merging {waiting} commit(s) from {source} into {branch}...")
                merged = subprocess.run(["git", "merge", "--no-edit", "-m", f"Merge {source} into {branch}", source],
                                        cwd=folder, capture_output=True, text=True)
                if merged.returncode:
                    conflicts = git("diff", "--name-only", "--diff-filter=U", cwd=folder, check=False)
                    git("merge", "--abort", cwd=folder, check=False)
                    sys.exit(f"STOPPED: merging {source} into {branch} conflicts in:\n  "
                             + conflicts.replace("\n", "\n  ") +
                             f"\nNothing was merged. Resolve it by hand: git switch {branch}; git merge {source}")
            finally:
                if folder_cm:
                    folder_cm.__exit__(None, None, None)
        if push:
            print(git("push", "origin", f"{branch}:{branch}") or f"pushed {branch}")
    return 0


def test(sites: list[dict]) -> int:
    for site in sites:
        with checkout(site["branch"]) as folder:
            print(f"testing {site['branch']} ({git('rev-parse', '--short', 'HEAD', cwd=folder)})...", flush=True)
            result = subprocess.run([str(PYTHON), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                     "--ignore=tests/test_specart.py"], cwd=folder)
            if result.returncode:
                print(f"STOPPED: the tests failed on {site['branch']}")
                return 1
    return 0


def deploy(sites: list[dict], page_only: bool) -> int:
    for site in sites:
        with checkout(site["branch"]) as folder:
            print(f"\n== {site['name']}: {site['branch']} ({git('rev-parse', '--short', 'HEAD', cwd=folder)}) "
                  f"-> stack {site['stack']}", flush=True)
            env = {**os.environ, "SPECDEV_STACK": site["stack"], "SPECDEV_DEPLOY_CONF": str(ROOT / "deploy")}
            result = subprocess.run([str(PYTHON), "deploy/deploy.py", *(["page"] if page_only else [])], cwd=folder,
                                    env=env)
            if result.returncode:
                print(f"STOPPED: deploying {site['name']} failed")
                return 1
    return 0


def main(argv: list[str]) -> int:
    push = "--push" in argv
    argv = [a for a in argv if a != "--push"]
    if not argv or argv[0] not in ("status", "sync", "test", "deploy", "page", "release"):
        print(__doc__)
        return 2
    command, sites = argv[0], chosen(argv[1:])
    if command == "status":
        return status(sites)
    if command == "sync":
        return sync(sites, push)
    if command == "test":
        return test(sites)
    if command in ("deploy", "page"):
        return deploy(sites, command == "page")
    return sync(sites, push) or test(sites) or deploy(sites, False)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
