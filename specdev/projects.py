"""Projects and the library they are kept in (see PROJECTS.md).

A project is a folder: its programs, its conversation and a little metadata.
A Library is one person's projects, with a copy of each in S3 when a bucket is
configured; S3 is then the record and the local folder the working copy.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path

SOURCE_TYPES = (".bas", ".asm", ".inc")
UNNAMED = "New project"
MAX_VERSIONS = 50                  # versions kept per project; the oldest go first
EARLIER = "Earlier programs"       # the name of the project made from programs from before there were projects
FOLDERS = "_folders.json"          # in the projects folder: the person's folder names, in their order
MAX_FOLDERS = 50


def title_of(file_name: str) -> str:
    """A project name made from a program's file name: lleida_centre.bas -> "Lleida centre"."""
    words = " ".join(re.split(r"[_\-\s]+", Path(file_name).stem)).strip()
    return (words[:1].upper() + words[1:])[:48] or UNNAMED


def remarks(source: Path) -> str:
    """The text of the REM lines a BASIC program starts with, as a summary for it."""
    said = []
    try:
        lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        found = re.match(r"\s*\d+\s+REM\b\s*(.*)", line)
        if not found:
            break
        text = found.group(1).strip(" -*=:")
        if text:
            said.append(text)
    return " ".join(" ".join(said).split())[:300]


class Project:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.programs = folder / "programs"
        self.programs.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        try:
            self.meta = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            now = time.time()
            self.meta = {"name": UNNAMED, "summary": "", "created": now, "updated": now, "main": None, "session": None,
                         "cost": 0}
            self.save()

    @property
    def id(self) -> str:
        return self.folder.name

    @property
    def empty(self) -> bool:
        """Nothing has happened in it yet: no conversation and no files."""
        return not (self.folder / "chat.jsonl").is_file() and not any(self.programs.iterdir())

    def save(self) -> None:
        with self._lock:
            (self.folder / "project.json").write_text(json.dumps(self.meta), encoding="utf-8")

    def events(self) -> list[dict]:
        """The conversation so far, as the page events it was shown as."""
        try:
            lines = (self.folder / "chat.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        events = []
        for line in lines:
            try:
                events.append({**json.loads(line), "n": len(events)})
            except ValueError:
                pass                        # a line cut short by a crash
        return events

    def add_event(self, event: dict) -> None:
        with self._lock, open(self.folder / "chat.jsonl", "a", encoding="utf-8") as chat:
            chat.write(json.dumps(event) + "\n")

    # -- history ------------------------------------------------------------
    # A version is a copy of the project's source files, kept in history/<n>/ with a line in
    # history.jsonl saying when and why. One is kept after each request to the agent and each
    # hand-made save, and before a restore, so a restore can itself be undone.

    def _sources(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(self.programs.glob("*"))
                if p.is_file() and p.suffix.lower() in SOURCE_TYPES}

    def versions(self) -> list[dict]:
        """The versions kept, oldest first: {"n", "at", "why", "files"}."""
        try:
            lines = (self.folder / "history.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                version = json.loads(line)
            except ValueError:
                continue
            if (self.folder / "history" / str(version["n"])).is_dir():
                out.append(version)
        return out

    def keep_version(self, why: str, **extra) -> dict | None:
        """Copy the source files as a new version, unless they are the same as the last one kept.

        ``extra`` is kept with it (after a request: the cycles it cost)."""
        with self._lock:
            files = self._sources()
            versions = self.versions()
            if not files or (versions and self._version_files(versions[-1]["n"]) == files):
                return None
            n = versions[-1]["n"] + 1 if versions else 1
            folder = self.folder / "history" / str(n)
            folder.mkdir(parents=True, exist_ok=True)
            for name, data in files.items():
                (folder / name).write_bytes(data)
            version = {"n": n, "at": time.time(), "why": why, "files": sorted(files), **extra}
            kept = [*versions, version][-MAX_VERSIONS:]
            for gone in versions[: len(versions) + 1 - len(kept)]:
                shutil.rmtree(self.folder / "history" / str(gone["n"]), ignore_errors=True)
            (self.folder / "history.jsonl").write_text("".join(json.dumps(v) + "\n" for v in kept), encoding="utf-8")
            return version

    def _version_files(self, n: int) -> dict[str, bytes]:
        folder = self.folder / "history" / str(int(n))
        return {p.name: p.read_bytes() for p in sorted(folder.glob("*")) if p.is_file()} if folder.is_dir() else {}

    def version_file(self, n: int, name: str) -> bytes | None:
        return self._version_files(n).get(name)

    def restore(self, n: int) -> list[str]:
        """Put version ``n``'s source files back (after keeping the current ones); return the names changed."""
        wanted = self._version_files(n)
        if not wanted:
            raise KeyError(n)
        self.keep_version(f"before going back to version {n}")
        current = self._sources()
        with self._lock:
            for name in current.keys() - wanted.keys():
                (self.programs / name).unlink(missing_ok=True)
            for name, data in wanted.items():
                if current.get(name) != data:
                    (self.programs / name).write_bytes(data)
        return sorted(name for name in current.keys() | wanted.keys() if current.get(name) != wanted.get(name))

    def programs_in(self) -> list[Path]:
        return sorted(p for p in self.programs.glob("*") if p.is_file() and p.suffix.lower() == ".bas")

    def forget_files(self, names: set[str]) -> list[str]:
        """Take files out of every kept version (they have moved to another project); return the paths removed."""
        removed = []
        with self._lock:
            versions = self.versions()
            for version in versions:
                for name in names & set(version["files"]):
                    (self.folder / "history" / str(version["n"]) / name).unlink(missing_ok=True)
                    removed.append(f"history/{version['n']}/{name}")
                version["files"] = [f for f in version["files"] if f not in names]
            kept = [v for v in versions if v["files"]]
            for gone in versions:
                if not gone["files"]:
                    shutil.rmtree(self.folder / "history" / str(gone["n"]), ignore_errors=True)
            if versions:
                (self.folder / "history.jsonl").write_text("".join(json.dumps(v) + "\n" for v in kept), encoding="utf-8")
        return removed

    def summary(self) -> dict:
        files = sorted(p.name for p in self.programs.glob("*") if p.suffix.lower() in SOURCE_TYPES)
        meta = self.meta
        return {"id": self.id, "name": meta["name"], "summary": meta.get("summary") or "",
                "created": meta.get("created", meta["updated"]), "updated": meta["updated"],
                "used": max(meta.get("used", 0), meta["updated"]), "favourite": bool(meta.get("favourite")),
                "folder": meta.get("folder") or "", "files": files,
                "cost": round(meta.get("cost", 0), 4), "cycles": meta.get("cycles", 0),
                "spent_on": meta.get("spent_on") or {},
                "thumb": (self.folder / "thumb.png").is_file()}


class Library:
    def __init__(self, home: Path, bucket: str = "", prefix: str = "") -> None:
        self.home, self.bucket, self.prefix = home, bucket, prefix.strip("/")
        self.root = home / "projects"
        self.root.mkdir(parents=True, exist_ok=True)
        self._s3 = None
        self._publishing = threading.Lock()
        self._sent: dict[str, tuple[float, int]] = {}     # key -> (mtime, size) of what is in S3
        if not any(self.root.iterdir()):
            self._fetch()
        self.projects = {p.name: Project(p) for p in sorted(self.root.iterdir()) if p.is_dir()}
        self._adopt(home / "programs")
        for project in list(self.projects.values()):
            self.split(project)
        try:
            wanted = (home / "current").read_text().strip()
        except OSError:
            wanted = ""
        newest = max(self.projects.values(), key=lambda p: p.meta["updated"], default=None)
        try:
            self.folders = [str(f) for f in json.loads((self.root / FOLDERS).read_text(encoding="utf-8"))]
        except (OSError, ValueError, TypeError):
            self.folders = []
        self.current = self.projects.get(wanted) or newest or self.new()

    # -- projects -----------------------------------------------------------

    def new(self, select: bool = True) -> Project:
        """Start a project (and make it current); an empty one already there is used rather than adding another.

        Without ``select`` (a project started in the background) the current project is not reused.
        """
        current = getattr(self, "current", None)
        first = [current] if select and current in self.projects.values() else []
        unused = next((p for p in [*first, *self.projects.values()] if p.empty and (select or p is not current)), None)
        project = unused or Project(self.root / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}")
        self.projects[project.id] = project
        return self.select(project.id) if select else project

    def select(self, project_id: str) -> Project:
        self.current = self.projects[project_id]
        self.current.meta["used"] = time.time()        # the list is in order of use
        self.current.save()
        (self.home / "current").write_text(self.current.id)
        return self.current

    def summaries(self) -> list[dict]:
        return sorted((p.summary() for p in self.projects.values()), key=lambda s: s["used"], reverse=True)

    # -- arranging: favourites, folders, deleting ------------------------------------
    # A folder is only a name a project carries (meta "folder"); the list of names is kept
    # so that a folder can exist while empty, and in the person's order.

    def favourite(self, project_id: str, on: bool) -> None:
        project = self.projects[project_id]
        project.meta["favourite"] = bool(on)
        project.save()
        self.publish(project)

    def move(self, project_id: str, folder: str) -> None:
        """Put a project in a folder ("" = in none)."""
        if folder and folder not in self.folders:
            raise KeyError(folder)
        project = self.projects[project_id]
        project.meta["folder"] = folder
        project.save()
        self.publish(project)

    def add_folder(self, name: str) -> None:
        if name in self.folders:
            raise ValueError(f"There is already a folder called {name}.")
        if len(self.folders) >= MAX_FOLDERS:
            raise ValueError(f"{MAX_FOLDERS} folders is the most there can be.")
        self.folders.append(name)
        self._save_folders()

    def rename_folder(self, name: str, to: str) -> None:
        if name not in self.folders:
            raise KeyError(name)
        if to != name and to in self.folders:
            raise ValueError(f"There is already a folder called {to}.")
        self.folders[self.folders.index(name)] = to
        self._save_folders()
        for project in self.projects.values():
            if project.meta.get("folder") == name:
                project.meta["folder"] = to
                project.save()
                self.publish(project)

    def delete_folder(self, name: str) -> None:
        """Remove a folder; the projects in it stay, in no folder."""
        if name not in self.folders:
            raise KeyError(name)
        self.folders.remove(name)
        self._save_folders()
        for project in self.projects.values():
            if project.meta.get("folder") == name:
                project.meta["folder"] = ""
                project.save()
                self.publish(project)

    def _save_folders(self) -> None:
        (self.root / FOLDERS).write_text(json.dumps(self.folders), encoding="utf-8")
        if self.bucket:
            threading.Thread(target=self._publish_file, args=(self.root / FOLDERS, f"{self.prefix}/{FOLDERS}"),
                             daemon=True, name="specdev-library").start()

    def delete(self, project_id: str) -> Project:
        """Delete a project and return the current one (another, if it was this one).

        Nothing is lost for good: the folder goes to deleted/ beside the projects, and in S3
        to deleted/<library prefix>/, where an administrator can bring it back.
        """
        project = self.projects.pop(project_id)
        bin_ = self.home / "deleted"
        bin_.mkdir(exist_ok=True)
        target = bin_ / project.id
        if target.exists():
            target = bin_ / f"{project.id}-{int(time.time())}"
        shutil.move(str(project.folder), str(target))
        if self.bucket:
            threading.Thread(target=self._bin, args=(project.id,), daemon=True, name="specdev-library").start()
        if self.current is project:
            others = sorted(self.projects.values(), key=lambda p: p.summary()["used"], reverse=True)
            return self.select(others[0].id) if others else self.new()
        return self.current

    def _adopt(self, old: Path) -> None:
        """Programs from before there were projects become a project of their own."""
        if old.is_dir() and any(old.iterdir()):
            project = Project(self.root / f"{time.strftime('%Y%m%d-%H%M%S')}-0000")
            shutil.rmtree(project.programs)
            old.rename(project.programs)
            sources = [p for p in project.programs.glob("*.bas")]
            newest = max(sources, key=lambda p: p.stat().st_mtime, default=None)
            project.meta.update(name=EARLIER, main=newest.name if newest else None)
            project.save()
            self.projects[project.id] = project
            self.publish(project)

    def split(self, project: Project) -> list[Project]:
        """One program per project: give each .bas file but one in ``project`` a project of its own.

        The program last run there (else the newest) stays, with the conversation, history and
        picture, and the project is named after it. Each other one moves with the files named like it (its tape, machine code) to a
        project named after it, and is taken out of the kept versions, so going back to one cannot
        bring it back. The new projects' ids follow from the old one's, so this can safely be done
        again after being cut short. Returns the new projects.
        """
        sources = project.programs_in()
        if len(sources) < 2:
            return []
        main = project.meta.get("main") or ""
        keep = next((p for p in sources if p.name == main), None) or max(sources, key=lambda p: p.stat().st_mtime)
        made, moved = [], set()
        for source in sources:
            if source == keep:
                continue
            stem = source.stem
            target = Project(self.root / f"{project.id}-{re.sub(r'[^A-Za-z0-9_-]', '', stem)[:40] or 'program'}")
            for path in list(project.programs.glob("*")):
                if path.is_file() and path.stem == stem:
                    path.replace(target.programs / path.name)
                    moved.add(path.name)
            changed = (target.programs / source.name).stat().st_mtime
            target.meta.update(name=title_of(source.name), summary=remarks(target.programs / source.name),
                               created=project.meta.get("created", changed), updated=changed, main=source.name,
                               split_from=project.id)
            target.save()
            self.projects[target.id] = target
            made.append(target)
        # Its name may have been about any of the programs (it came from the first request): it is now this one's.
        project.meta.update(name=title_of(keep.name), summary=remarks(keep))
        if project.meta.get("main") not in (None, keep.name) and not (project.programs / project.meta["main"]).is_file():
            project.meta["main"] = keep.name
        project.save()
        gone = [f"programs/{name}" for name in sorted(moved)] + project.forget_files(moved)
        for target in made:
            self.publish(target)
        self.publish(project)
        self.unpublish(project, gone)
        print(f"library: {project.id}: {len(made)} programs moved to projects of their own", file=sys.stderr, flush=True)
        return made

    # -- the copy in S3 -------------------------------------------------------

    def _client(self):
        if self._s3 is None:
            import boto3

            self._s3 = boto3.client("s3")
        return self._s3

    def publish(self, project: Project) -> None:
        """Copy a project to the library in S3, in the background; a failure is logged, not raised."""
        if self.bucket:
            threading.Thread(target=self._publish, args=(project,), daemon=True, name="specdev-library").start()

    def _publish(self, project: Project) -> None:
        with self._publishing:
            try:
                s3 = self._client()
                for path in project.folder.rglob("*"):
                    if path.is_file():
                        key = f"{self.prefix}/{project.id}/{path.relative_to(project.folder).as_posix()}"
                        stat = path.stat()
                        if self._sent.get(key) != (stat.st_mtime, stat.st_size):
                            s3.upload_file(str(path), self.bucket, key)
                            self._sent[key] = (stat.st_mtime, stat.st_size)
            except Exception as exc:
                print(f"library: could not publish {project.id}: {exc}", file=sys.stderr, flush=True)

    def unpublish(self, project: Project, paths: list[str]) -> None:
        """Remove files of a project from the library in S3 (in the background, after any copying)."""
        if self.bucket and paths:
            threading.Thread(target=self._unpublish, args=(project, paths), daemon=True, name="specdev-library").start()

    def _unpublish(self, project: Project, paths: list[str]) -> None:
        with self._publishing:
            keys = [f"{self.prefix}/{project.id}/{path}" for path in paths]
            try:
                s3 = self._client()
                for start in range(0, len(keys), 1000):
                    s3.delete_objects(Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in keys[start:start + 1000]],
                                                                  "Quiet": True})
                for key in keys:
                    self._sent.pop(key, None)
            except Exception as exc:
                print(f"library: could not remove files of {project.id}: {exc}", file=sys.stderr, flush=True)

    def _publish_file(self, path: Path, key: str) -> None:
        with self._publishing:
            try:
                self._client().upload_file(str(path), self.bucket, key)
            except Exception as exc:
                print(f"library: could not publish {key}: {exc}", file=sys.stderr, flush=True)

    def _bin(self, project_id: str) -> None:
        """Move a deleted project's copy in S3 to deleted/<prefix>/<id>/."""
        with self._publishing:
            try:
                s3 = self._client()
                keys = [item["Key"] for page in s3.get_paginator("list_objects_v2").paginate(
                            Bucket=self.bucket, Prefix=f"{self.prefix}/{project_id}/") for item in page.get("Contents", [])]
                for key in keys:
                    s3.copy_object(Bucket=self.bucket, Key=f"deleted/{key}", CopySource={"Bucket": self.bucket, "Key": key})
                for start in range(0, len(keys), 1000):
                    s3.delete_objects(Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in keys[start:start + 1000]],
                                                                  "Quiet": True})
                for key in keys:
                    self._sent.pop(key, None)
            except Exception as exc:
                print(f"library: could not move {project_id} to deleted/: {exc}", file=sys.stderr, flush=True)

    def _fetch(self) -> None:
        """Bring this person's library back from S3 (a new or rebuilt instance)."""
        if not self.bucket:
            return
        try:
            s3 = self._client()
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix + "/"):
                for item in page.get("Contents", []):
                    target = (self.root / item["Key"][len(self.prefix) + 1:]).resolve()
                    if self.root.resolve() in target.parents and not item["Key"].endswith("/"):
                        target.parent.mkdir(parents=True, exist_ok=True)
                        s3.download_file(self.bucket, item["Key"], str(target))
        except Exception as exc:
            print(f"library: could not fetch {self.prefix}: {exc}", file=sys.stderr, flush=True)
