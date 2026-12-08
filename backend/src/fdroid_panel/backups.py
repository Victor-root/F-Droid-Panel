"""Copies of the files a change is about to modify, taken before every write and every publish."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .files import resolve_inside, sha256_file
from .models import utcnow

MANIFEST = "manifest.json"
KEEP = 100
# Backups that hold the APK files a change took out of the repository.
DELETION_BACKUPS = ("delete-version", "delete-app", "discard")


@dataclass(frozen=True)
class Backup:
    name: str
    reason: str
    created_at: datetime
    files: list[str]


def _remove_empty_folders(folder: Path, repository: Path) -> None:
    """Folders a change created, such as the language of a new app, go with its files; top level ones stay."""
    top = repository.resolve()
    while folder.parent != top and folder != top and folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
        folder = folder.parent


class Backups:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _directory(self, repository_id: int) -> Path:
        return self.root / str(repository_id)

    def snapshot(
        self, repository_id: int, repository: Path, files: list[str], reason: str, *, move: bool = False
    ) -> Backup:
        """Copies the files, or with move=True takes them out of the repository: deleting keeps a way back."""
        created = utcnow()
        name = f"{created:%Y%m%d-%H%M%S-%f}-{reason}"
        target = self._directory(repository_id) / name
        target.mkdir(parents=True, mode=0o700)
        entries: list[dict[str, Any]] = []
        for relative in sorted(set(files)):
            source = resolve_inside(repository, relative)
            existed = source.is_file()
            digest = sha256_file(source) if existed else None
            if existed:
                destination = target / "files" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if move:
                    shutil.move(source, destination)
                else:
                    shutil.copy2(source, destination)
            entries.append({"path": relative, "existed": existed, "sha256": digest})
        (target / MANIFEST).write_text(
            json.dumps({"reason": reason, "createdAt": created.isoformat(), "files": entries}, indent=2),
            encoding="utf-8",
        )
        self._prune(repository_id)
        return Backup(name, reason, created, [entry["path"] for entry in entries])

    def history(self, repository_id: int) -> list[Backup]:
        directory = self._directory(repository_id)
        if not directory.exists():
            return []
        backups = []
        for path in sorted(directory.iterdir(), reverse=True):
            manifest = path / MANIFEST
            if manifest.is_file():
                data = json.loads(manifest.read_text(encoding="utf-8"))
                backups.append(
                    Backup(
                        path.name,
                        data["reason"],
                        datetime.fromisoformat(data["createdAt"]),
                        [entry["path"] for entry in data["files"]],
                    )
                )
        return backups

    def check(self, repository_id: int, name: str) -> list[dict[str, Any]]:
        """The files of a backup; raises ValueError if one no longer matches what was saved."""
        backup = resolve_inside(self._directory(repository_id), name)
        files: list[dict[str, Any]] = json.loads((backup / MANIFEST).read_text(encoding="utf-8"))["files"]
        for entry in files:
            if entry["existed"] and sha256_file(backup / "files" / entry["path"]) != entry["sha256"]:
                raise ValueError(f"backup file changed: {entry['path']}")
        return files

    def restore(self, repository_id: int, name: str, repository: Path) -> list[str]:
        """Puts every file back as it was; files that did not exist then are removed."""
        backup = resolve_inside(self._directory(repository_id), name)
        restored = []
        for entry in self.check(repository_id, name):
            target = resolve_inside(repository, entry["path"])
            if entry["existed"]:
                source = backup / "files" / entry["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            else:
                target.unlink(missing_ok=True)
                _remove_empty_folders(target.parent, repository)
            restored.append(entry["path"])
        return restored

    def _prune(self, repository_id: int) -> None:
        backups = sorted(self._directory(repository_id).iterdir(), reverse=True)
        for old in backups[KEEP:]:
            shutil.rmtree(old)

    def drop_published_deletions(self, repository_id: int, published_at: datetime) -> list[str]:
        """Removes the backups holding deleted APKs once a publication made the deletion final.

        Discarding only goes back to the last publication: these backups would only fill the disk.
        """
        dropped = []
        for backup in self.history(repository_id):
            if backup.reason in DELETION_BACKUPS and backup.created_at < published_at:
                shutil.rmtree(self._directory(repository_id) / backup.name)
                dropped.append(backup.name)
        return dropped

    def delete_all(self, repository_id: int) -> None:
        shutil.rmtree(self._directory(repository_id), ignore_errors=True)
