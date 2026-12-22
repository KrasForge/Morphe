"""Candidates and artifacts of the server, all named by their digest.

The server never writes into a project. A candidate is a copy of its sources, with other values for
some parameters if the caller asked for that, and every check runs on such a copy.
"""

import math
import re
import shutil
import tempfile
import tomllib
from pathlib import Path

import tomli_w

from morphe.gates import sources
from morphe.models.provenance import canonical_digest, file_digest
from morphe.project import MANIFEST, Project
from morphe.server.access import Refused

DIGEST = re.compile(r"[0-9a-f]{64}")
MOST_BYTES = 5 * 2**30  # of the state directory

Changes = dict[str, dict[str, bool | int | float | str]]


def change(manifest: dict, changes: Changes) -> None:
    """Puts new values into the manifest. Only parameters that it already names can change, so a
    caller chooses values and never what runs."""
    parts = {part["name"]: part for part in manifest.get("part", [])}
    for name, values in changes.items():
        if name not in parts:
            raise Refused(f"There is no part {name!r}, only {', '.join(sorted(parts)) or 'none'}")
        known = parts[name].get("parameters", {})
        for key, value in values.items():
            if key not in known:
                names = ", ".join(sorted(known)) or "none"
                raise Refused(f"{name} has no parameter {key!r} in {MANIFEST}, only {names}")
            old = known[key]
            number = isinstance(old, (int, float)) and not isinstance(old, bool)
            if number and isinstance(value, (int, float)) and not isinstance(value, bool):
                if not math.isfinite(value):
                    raise Refused(f"{name}.{key} has to be finite")
                value = float(value) if isinstance(old, float) else value
                if type(value) is not type(old):
                    raise Refused(f"{name}.{key} has to be a whole number")
            elif type(value) is not type(old):
                raise Refused(f"{name}.{key} is of type {type(old).__name__}")
            known[key] = value


class Store:
    def __init__(self, projects: Path, state: Path):
        self.projects, self.state = projects.resolve(), state.resolve()
        if self.state.is_relative_to(self.projects) or self.projects.is_relative_to(self.state):
            raise ValueError("The projects and the state of the server need separate directories")
        for name in ("candidates", "artifacts", "work"):
            (self.state / name).mkdir(parents=True, exist_ok=True)

    def names(self) -> list[str]:
        return sorted(p.parent.name for p in self.projects.glob(f"*/{MANIFEST}"))

    def work(self) -> tempfile.TemporaryDirectory:
        return tempfile.TemporaryDirectory(dir=self.state / "work")

    def candidate(self, project: str, changes: Changes | None = None) -> str:
        """Copies the project as it is now and returns the digest of the copy."""
        if project not in self.names():
            raise Refused(f"There is no project {project!r}")
        used = sum(p.stat().st_size for p in self.state.rglob("*") if p.is_file())
        if used > MOST_BYTES:
            raise Refused("The server has no room left: its operator has to clear old candidates")
        root = self.projects / project
        before = sources(root)
        with self.work() as temporary:
            copy = Path(temporary) / "copy"
            for name in before:
                (copy / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / name, copy / name)
            if sources(copy) != before:
                raise Refused("The project changed while it was copied")
            if changes:
                manifest = tomllib.loads((copy / MANIFEST).read_text())
                change(manifest, changes)
                (copy / MANIFEST).write_text(tomli_w.dumps(manifest))
                Project.load(copy)
            found = canonical_digest(sources(copy))
            target = self.state / "candidates" / project / found
            if not target.exists():
                target.parent.mkdir(exist_ok=True)
                copy.rename(target)
        return found

    def open(self, project: str, candidate: str) -> Path:
        """The directory of a candidate, if it still is what its name says."""
        if project not in self.names() or not DIGEST.fullmatch(candidate):
            raise Refused("There is no such candidate")
        root = self.state / "candidates" / project / candidate
        if not root.is_dir():
            raise Refused(f"There is no candidate {candidate} of {project}")
        if canonical_digest(sources(root)) != candidate:
            raise Refused(f"The candidate {candidate} was changed")
        return root

    def keep(self, path: Path, name: str) -> dict:
        found = file_digest(path)
        target = self.state / "artifacts" / found
        if not target.exists():
            with self.work() as temporary:
                shutil.copyfile(path, Path(temporary) / "file")
                (Path(temporary) / "file").rename(target)
        return {"name": name, "uri": f"morphe://artifacts/{found}", "bytes": path.stat().st_size}

    def keep_text(self, text: str, name: str) -> dict:
        with self.work() as temporary:
            path = Path(temporary) / "text"
            path.write_text(text)
            return self.keep(path, name)

    def read(self, uri: str) -> bytes:
        prefix, _, name = uri.rpartition("/")
        path = self.state / "artifacts" / name
        if prefix != "morphe://artifacts" or not DIGEST.fullmatch(name) or not path.is_file():
            raise Refused("There is no such artifact")
        if file_digest(path) != name:
            raise Refused("The artifact was changed")
        return path.read_bytes()
