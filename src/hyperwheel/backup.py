"""Local backup: every file of a dataset written, encrypted with its study's own key, to a USB drive the site keeps.

This part holds a file on the Pi until the backup has it. A file goes from the Pi only when every hold on it is
released (``Uploader._delete_local`` is the one place that decides): GRIP has confirmed it, and, for a dataset
with backup on, the backup drive has it. Visual QC's hold is on Orthanc's copy and stays as it is.

Only sessions that arrived after backup was turned on for their dataset are held: earlier ones are never copied.
If the Pi's disk is nearly full, files GRIP already has stop waiting for the backup, oldest session first, and each
such session is flagged so the data manager can get it from GRIP. Uploads and new exams never wait for the backup.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .state import File, Store, Study

log = logging.getLogger("hyperwheel.backup")

ETC = Path("/etc/hyperwheel")
SETTINGS = ETC / "backup.toml"
# An age public key (age-encryption.org): "age1" and 58 Bech32 characters.
RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")
SKIPPED = "BACKUP_SKIPPED"
LET_GO_WAIT_S = 300  # how long a session let go may take to be deleted before the next one is let go too


@dataclass(frozen=True)
class BackupDataset:
    recipient: str  # the study's public key: the Pi can lock files with it, never open them
    since: float  # when backup was turned on: sessions that arrived before aren't copied


def load_settings(path: Path = SETTINGS) -> dict[str, BackupDataset]:
    """The datasets with backup on, by name on the Pi. Never fails: a missing file has none, and a broken one is
    logged and has none (so nothing waits for the backup, and nothing else changes)."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f).get("datasets", {})
        if not isinstance(data, dict):
            raise ValueError("[datasets] isn't a table")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("%s can't be read (%s). No dataset is backed up until it's fixed", path, e)
        return {}
    out = {}
    for name, entry in data.items():
        if (isinstance(entry, dict) and isinstance(entry.get("recipient"), str)
                and RECIPIENT.fullmatch(entry["recipient"])
                and isinstance(entry.get("since"), (int, float)) and not isinstance(entry["since"], bool)):
            out[name] = BackupDataset(entry["recipient"], float(entry["since"]))
        else:
            log.warning("%s: backup settings for %s not used (a public key and a start time are needed)", path, name)
    return out


def held(f: File, study: Study | None, settings: dict[str, BackupDataset]) -> bool:
    """True while the backup still needs this file on the Pi."""
    b = settings.get(study.project or "") if study is not None else None
    return (b is not None and study.created_at >= b.since
            and f.backed_up_at is None and f.backup_skipped_at is None)


def let_go_when_low(store: Store, settings: dict[str, BackupDataset], *, free_gb: Callable[[], float],
                    warn_free_gb: float, now: float) -> int:
    """While the disk is under the warning level, let the oldest session's files that GRIP has go without the
    backup. One session at a time, once the last one let go has been deleted (or after LET_GO_WAIT_S, so a delete
    that keeps failing never stops the rest), so the Pi never lets go of more than it needs. Returns how many
    files were let go."""
    if not settings:
        return 0
    confirmed = store.files(states=("confirmed",))
    if any(f.backup_skipped_at is not None and now - f.backup_skipped_at < LET_GO_WAIT_S for f in confirmed):
        return 0  # still being deleted: look at the space again after that
    studies: dict[int, Study] = {}
    waiting: list[File] = []
    for f in confirmed:
        if f.study_id is None:
            continue
        study = studies.get(f.study_id) or studies.setdefault(f.study_id, store.study(f.study_id))
        if held(f, study, settings):
            waiting.append(f)
    if not waiting or free_gb() >= warn_free_gb:
        return 0
    oldest = min((studies[f.study_id] for f in waiting), key=lambda s: (s.created_at, s.id))
    ids = [f.id for f in waiting if f.study_id == oldest.id]
    store.skip_backup(ids, now)
    store.raise_flag(SKIPPED, "Not all of this session is on the backup drive. The Pi's disk was nearly full, so "
                     "it deleted files GRIP already had. Get them from GRIP if the site needs its own copy.",
                     study_id=oldest.id, level="alert")
    log.warning("The Pi's disk is nearly full: %d file%s of study %s deleted without the backup (GRIP has them)",
                len(ids), "" if len(ids) == 1 else "s", oldest.study_uid)
    return len(ids)
