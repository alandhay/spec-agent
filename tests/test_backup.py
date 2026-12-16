"""The copy in S3 of each person's cycles, logs and memory (specdev/backup.py), and the ledger cache."""

import os
import shutil

from specdev import credits
from specdev.backup import Backup

ALICE = "11111111-2222-3333-4444-555555555555"


class FakeS3:
    """upload_file / download_file / list_objects_v2 on a dict, with a count of uploads."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.uploads = 0

    def upload_file(self, path, bucket, key):
        self.objects[key] = open(path, "rb").read()
        self.uploads += 1

    def download_file(self, bucket, key, path):
        if key not in self.objects:
            raise RuntimeError("An error occurred (404) when calling the HeadObject operation: Not Found")
        with open(path, "wb") as out:
            out.write(self.objects[key])

    def get_paginator(self, name):
        objects = self.objects

        class Pages:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k} for k in sorted(objects) if k.startswith(Prefix)]}]

        return Pages()


def test_sync_sends_changed_records_only(tmp_path):
    home = tmp_path / ALICE
    home.mkdir()
    (tmp_path / "shared").mkdir()                                # not a person: never looked in
    (tmp_path / "shared" / "ledger.jsonl").write_text("x")
    wallet = credits.Wallet(home)
    (home / "memory.json").write_text("{}")
    (tmp_path / "usage.json").write_text("{}")
    s3 = FakeS3()
    backup = Backup(tmp_path, "bucket", s3)
    assert backup.sync() == 3
    assert set(s3.objects) == {f"people/{ALICE}/ledger.jsonl", f"people/{ALICE}/memory.json", "service/usage.json"}
    assert backup.sync() == 0                                    # nothing changed
    wallet.grant(5, "admin")
    assert backup.sync() == 1 and s3.objects[f"people/{ALICE}/ledger.jsonl"] == (home / "ledger.jsonl").read_bytes()


def test_without_a_bucket_nothing_happens(tmp_path):
    credits.Wallet(tmp_path / ALICE)
    backup = Backup(tmp_path, "", client=None)
    assert backup.sync() == 0 and backup.restore(ALICE) == [] and backup.restore_all() == 0


def test_a_lost_ledger_comes_back_instead_of_a_new_welcome(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"         # two instances, the first one lost
    wallet = credits.Wallet(first / ALICE)
    wallet.buy("C30")
    s3 = FakeS3()
    Backup(first, "bucket", s3).sync()
    shutil.rmtree(first)
    backup = Backup(second, "bucket", s3)
    assert backup.restore(ALICE) == ["ledger.jsonl"]
    assert credits.Wallet(second / ALICE).balance() == credits.WELCOME + 1000
    assert backup.restore(ALICE) == []                           # it is here now: left alone
    assert backup.sync() == 0                                    # and S3 has it already
    assert backup.restore("../etc") == []


def test_restore_all_brings_back_everyone_missing(tmp_path):
    s3 = FakeS3()
    s3.objects = {f"people/{ALICE}/ledger.jsonl": b'{"kind": "opened"}\n', f"people/{ALICE}/log.jsonl": b"",
                  "people/local/memory.json": b"{}", "people/../x/ledger.jsonl": b"", f"people/{ALICE}/evil.sh": b"",
                  "service/usage.json": b"{}"}
    (tmp_path / ALICE).mkdir()
    (tmp_path / ALICE / "log.jsonl").write_text("kept\n")        # already here: not overwritten
    assert Backup(tmp_path, "bucket", s3).restore_all() == 3
    assert (tmp_path / ALICE / "ledger.jsonl").exists() and (tmp_path / ALICE / "log.jsonl").read_text() == "kept\n"
    assert (tmp_path / "local" / "memory.json").exists() and (tmp_path / "usage.json").exists()
    assert not (tmp_path / ALICE / "evil.sh").exists() and not (tmp_path / "x").exists()


def test_the_ledger_is_read_again_only_when_it_changes(tmp_path, monkeypatch):
    wallet = credits.Wallet(tmp_path)
    assert wallet.balance() == credits.WELCOME
    reads = []
    real = type(wallet.path).read_text
    monkeypatch.setattr(type(wallet.path), "read_text", lambda self, *a, **k: reads.append(self) or real(self, *a, **k))
    for _ in range(5):
        wallet.summary()
    assert reads == []
    wallet.grant(7, "admin")
    assert wallet.balance() == credits.WELCOME + 7 and len(reads) == 1
    other = credits.Wallet(tmp_path)                            # another wallet of the same person sees it too
    assert other.balance() == credits.WELCOME + 7 and len(reads) == 1
    os.utime(wallet.path, ns=(1, 1))                             # changed behind its back
    assert wallet.balance() == credits.WELCOME + 7 and len(reads) == 2
