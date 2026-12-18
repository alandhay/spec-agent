"""A copy in S3 of what is not a project: each person's cycles, request log, memory and record,
and the service's minute counts.

Projects have their own copy (projects.Library). The idle stop (deploy/setup.sh) syncs the whole
data folder to data/ in the bucket as it powers off, but nothing copied these while the instance
ran, and nothing brought them back: an instance lost while up would lose everyone's balance
since it last stopped, bought cycles included, and a rebuilt one would greet everyone with a new
welcome grant.

    people/<person>/ledger.jsonl  log.jsonl  memory.json  person.json  account.json
    service/usage.json

The janitor calls ``sync`` every minute: a file whose size or time has changed since it was last
sent is sent again (they are small; a ledger is a few hundred bytes a request). At most the last
minute can be lost. ``restore`` brings back the files a person's folder lacks (a new or rebuilt
instance), before their wallet is opened, so a lost ledger is never replaced by a new welcome.

Standard library only, apart from boto3 when there is a bucket.
"""

from __future__ import annotations

import re
import sys
import threading
from pathlib import Path

PERSON_FILES = ("ledger.jsonl", "log.jsonl", "memory.json", "person.json", "account.json", "plan.json")
SERVICE_FILES = ("usage.json",)
PERSON = re.compile(r"[0-9a-f-]{36}|local")         # a person's folder name: a Cognito id, or "local" (as admin.PERSON_ID)


class Backup:
    """The copy of everyone's records in one bucket. Without a bucket it does nothing."""

    def __init__(self, data: Path, bucket: str = "", client=None) -> None:
        self.data, self.bucket = data, bucket
        self._s3 = client
        self._sent: dict[str, tuple[int, int]] = {}      # key -> (mtime_ns, size) of what is in S3
        self._lock = threading.Lock()

    def _client(self):
        if self._s3 is None:
            import boto3

            self._s3 = boto3.client("s3")
        return self._s3

    def _files(self):
        """(path, key) for every record there is on this machine."""
        for name in SERVICE_FILES:
            yield self.data / name, f"service/{name}"
        try:
            homes = [p for p in self.data.iterdir() if p.is_dir() and PERSON.fullmatch(p.name)]
        except OSError:
            return
        for home in homes:
            for name in PERSON_FILES:
                yield home / name, f"people/{home.name}/{name}"

    def sync(self) -> int:
        """Send every record that changed since it was last sent; returns how many were sent."""
        if not self.bucket:
            return 0
        sent = 0
        with self._lock:
            for path, key in self._files():
                try:
                    stat = path.stat()
                except OSError:
                    continue
                mark = (stat.st_mtime_ns, stat.st_size)
                if self._sent.get(key) == mark:
                    continue
                try:
                    self._client().upload_file(str(path), self.bucket, key)
                    self._sent[key] = mark
                    sent += 1
                except Exception as exc:
                    print(f"backup: could not send {key}: {exc}", file=sys.stderr, flush=True)
        return sent

    def restore(self, person: str) -> list[str]:
        """Fetch the records this person's folder lacks; returns the names fetched. Failures are logged."""
        if not self.bucket or not PERSON.fullmatch(person):
            return []
        home = self.data / person
        return [name for name in PERSON_FILES
                if not (home / name).exists() and self._fetch(f"people/{person}/{name}", home / name)]

    def restore_all(self) -> int:
        """At start-up: bring back every person's records and the service's counts that this machine lacks."""
        if not self.bucket:
            return 0
        fetched = 0
        for name in SERVICE_FILES:
            if not (self.data / name).exists():
                fetched += self._fetch(f"service/{name}", self.data / name)
        try:
            pages = self._client().get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix="people/")
            keys = [item["Key"] for page in pages for item in page.get("Contents", [])]
        except Exception as exc:
            print(f"backup: could not list people/: {exc}", file=sys.stderr, flush=True)
            return fetched
        for key in keys:
            parts = key.split("/")
            if len(parts) == 3 and PERSON.fullmatch(parts[1]) and parts[2] in PERSON_FILES:
                target = self.data / parts[1] / parts[2]
                if not target.exists():
                    fetched += self._fetch(key, target)
        return fetched

    def _fetch(self, key: str, target: Path) -> bool:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(target.name + ".part")
            self._client().download_file(self.bucket, key, str(part))
            part.replace(target)
        except Exception as exc:
            target.with_name(target.name + ".part").unlink(missing_ok=True)
            if "404" not in str(exc) and "Not Found" not in str(exc) and "NoSuchKey" not in str(exc):
                print(f"backup: could not fetch {key}: {exc}", file=sys.stderr, flush=True)
            return False
        stat = target.stat()
        with self._lock:
            self._sent[key] = (stat.st_mtime_ns, stat.st_size)     # it is what S3 has: no need to send it back
        return True
