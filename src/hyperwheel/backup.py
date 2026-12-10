"""Local backup: every file of a dataset written, encrypted with that dataset's own key, to a USB drive the site
keeps.

**The hold.** A file goes from the Pi only when every hold on it is released (``Uploader._delete_local`` is the one
place that decides): GRIP has confirmed it, and, for a dataset with backup on, the backup drive has it. Visual QC's
hold is on Orthanc's copy and stays as it is. Only sessions that arrived after backup was turned on are held, told
by arrival order (the Pi's own session numbers), never by date: a Pi often boots offline with its clock wrong. If
the Pi's disk is nearly full, files GRIP already has stop waiting for the backup, oldest session first, before any
QC copy goes, and each such session is flagged so the data manager can get it from GRIP.

**The copy.** ``Writer`` copies each held file to the dataset's drive as soon as it is on the Pi, whether or not GRIP
has it yet. Each file is locked with the dataset's public key (the age format, age-encryption.org: the Pi can lock
files, never open them), written to a hidden temporary name, flushed, read back and checked, and only then renamed
to its own name and counted as backed up. A drive pulled out mid-copy leaves at most a hidden ``.part`` file, never
a file counted as backed up, and the ``.part`` file is removed the next time the drive is seen.

    <drive>/<dataset client ID>/<YYYYMMDD_HHMMSS>_<code>/DICOM/<series number> <series description>/<SOP UID>.dcm.age
    <drive>/<dataset client ID>/<YYYYMMDD_HHMMSS>_<code>/RRDF/<the RRDF file's own name>.age
    <drive>/<dataset client ID>/<YYYYMMDD_HHMMSS>_<code>/QC/<the QC form's name>.age
    <drive>/<dataset client ID>/<YYYYMMDD_HHMMSS>_<code>/session.json.age

No Patient ID in clear on the drive: it is in the locked ``session.json``. Uploads and new exams never wait for the
backup: a missing or full drive only means files wait on the Pi.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import qc
from .config import Routing
from .state import File, Store, Study

log = logging.getLogger("hyperwheel.backup")

ETC = Path("/etc/hyperwheel")
SETTINGS = ETC / "backup.toml"
DRIVES = Path("/var/lib/hyperwheel/backup-drives")  # each registered drive is mounted at DRIVES/<filesystem UUID>
MARKER = "hyperwheel-backup.json"  # on the drive: the datasets it takes. A second check, never what mounts it
# An age public key (age-encryption.org): "age1" and 58 Bech32 characters.
RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")
UUID = re.compile(r"[0-9A-Fa-f-]{4,36}")
AGE_HEADER = b"age-encryption.org/v1\n"
SKIPPED = "BACKUP_SKIPPED"
LET_GO_WAIT_S = 300  # how long a session let go may take to be deleted before the next one is let go too
COPYING = "backup.copying"  # cursor: 1 while a file is being written to a drive
DRIVE_SEEN = "backup.drive_seen."  # cursor per dataset: when its drive was last there
DRIVE_FULL = "backup.drive_full."  # cursor per dataset: when its drive last ran out of space, 0 once it takes files
SESSION_DUE = "backup.session_due."  # cursor per session: 1 while its session.json on the drive is out of date
UNREADABLE = "BACKUP_UNREADABLE"
MISMATCH = "BACKUP_CHECKSUM"
_UNSAFE = re.compile(r'[\x00-\x1f/\\:*?"<>|]')  # not allowed in exFAT names


@dataclass(frozen=True)
class BackupDataset:
    recipient: str  # the dataset's public key: the Pi can lock files with it, never open them
    after_study: int  # the Pi's last session number when backup was turned on: later sessions are backed up
    drives: tuple[str, ...] = ()  # filesystem UUIDs of the drives registered for it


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
        drives = entry.get("drives", []) if isinstance(entry, dict) else None
        if (isinstance(entry, dict) and isinstance(entry.get("recipient"), str)
                and RECIPIENT.fullmatch(entry["recipient"])
                and type(entry.get("after_study")) is int and entry["after_study"] >= 0
                and isinstance(drives, list) and all(isinstance(d, str) and UUID.fullmatch(d) for d in drives)):
            out[name] = BackupDataset(entry["recipient"], entry["after_study"], tuple(drives))
        else:
            log.warning("%s: backup settings for %s not used (a public key and a session number are needed)",
                        path, name)
    return out


# ---- the hold -----------------------------------------------------------------------------------------------


def held(f: File, study: Study | None, settings: dict[str, BackupDataset]) -> bool:
    """True while the backup still needs this file on the Pi."""
    b = settings.get(study.project or "") if study is not None else None
    return (b is not None and study.id > b.after_study
            and f.backed_up_at is None and f.backup_skipped_at is None)


def _waiting(store: Store, settings: dict[str, BackupDataset]) -> tuple[list[File], dict[int, Study], bool]:
    """Files GRIP has that wait only for the backup, their sessions, and whether some let go are still on disk."""
    studies: dict[int, Study] = {}
    waiting: list[File] = []
    being_deleted = False
    for f in store.files(states=("confirmed",)):
        if f.backup_skipped_at is not None:
            being_deleted = True
        if f.study_id is None:
            continue
        study = studies.get(f.study_id) or studies.setdefault(f.study_id, store.study(f.study_id))
        if held(f, study, settings):
            waiting.append(f)
    return waiting, studies, being_deleted


def frees_space(store: Store, settings: dict[str, BackupDataset]) -> bool:
    """True while letting files go without the backup can still free space: QC copies wait until then."""
    if not settings:
        return False
    waiting, _, being_deleted = _waiting(store, settings)
    return bool(waiting) or being_deleted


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
    waiting, studies, _ = _waiting(store, settings)
    if not waiting or free_gb() >= warn_free_gb:
        return 0
    oldest = min((studies[f.study_id] for f in waiting), key=lambda s: s.id)  # arrival order, not the clock
    ids = [f.id for f in waiting if f.study_id == oldest.id]
    store.skip_backup(ids, now)
    store.raise_flag(SKIPPED, "Not all of this session is on the backup drive. The Pi needed the space and deleted "
                     "its copy. GRIP has the session.", study_id=oldest.id, level="flag")
    log.warning("The Pi's disk is nearly full: %d file%s of study %s deleted without the backup (GRIP has them)",
                len(ids), "" if len(ids) == 1 else "s", oldest.study_uid)
    return len(ids)


# ---- names on the drive ------------------------------------------------------------------------------------


def safe_name(text: str, limit: int = 120) -> str:
    """A name exFAT takes: no / \\ : * ? " < > | or control characters, no trailing dot or space."""
    name = _UNSAFE.sub("_", text).strip().rstrip(".")[:limit].rstrip(" .")
    return name or "_"


def session_folder(study: Study) -> str:
    """<YYYYMMDD_HHMMSS>_<code>: the session's date and time, and a short code from its StudyInstanceUID that tells
    two sessions in the same second apart. No Patient ID."""
    date = study.study_date if study.study_date and re.fullmatch(r"\d{8}", study.study_date) else "00000000"
    clock = (study.study_time or "")[:6]
    clock = clock if re.fullmatch(r"\d{6}", clock) else "000000"
    return f"{date}_{clock}_{hashlib.sha256(study.study_uid.encode()).hexdigest()[:6]}"


def file_path(f: File) -> str | None:
    """The file's place in its session folder, or None if its name can't go on the drive unchanged."""
    if f.kind == "dicom":
        series = safe_name(f"{f.series_number or ''} {f.series_description or ''}".strip() or "series")
        return f"DICOM/{series}/{safe_name(f.sop_uid or f.name, 200)}.dcm.age"
    folder = "QC" if qc.is_qc_file(f) else "RRDF"
    if safe_name(f.name, 250) != f.name:
        return None  # an RRDF file is never renamed
    return f"{folder}/{f.name}.age"


# ---- the drive ---------------------------------------------------------------------------------------------


def find_drive(name: str, b: BackupDataset, drives: Path = DRIVES,
               mounted: Callable[[Path], bool] = os.path.ismount) -> Path | None:
    """The mounted, registered drive whose marker names this dataset."""
    for uuid in b.drives:
        root = drives / uuid
        try:
            if not mounted(root):
                continue
            marker = json.loads((root / MARKER).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(marker, dict) and name in (marker.get("datasets") or []):
            return root
    return None


class SourceError(OSError):
    """The Pi's own copy couldn't be read: a problem with that file, not with the drive."""


class _Hashing:
    """A file wrapper that hashes what goes through it and counts the bytes."""

    def __init__(self, f):
        self.f, self.sha, self.size, self.failed = f, hashlib.sha256(), 0, None

    def read(self, n: int = -1) -> bytes:
        try:
            data = self.f.read(n)
        except OSError as e:
            self.failed = e
            raise
        self.sha.update(data)
        self.size += len(data)
        return data

    def write(self, data) -> int:
        try:
            written = self.f.write(data)
        except OSError as e:
            self.failed = e
            raise
        self.sha.update(data)
        self.size += len(data)
        return written

    def flush(self) -> None:
        self.f.flush()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # not every filesystem syncs a folder: the file itself was synced
    finally:
        os.close(fd)


def write_locked(source, dest: Path, recipient: str) -> tuple[str, int]:
    """Lock ``source`` (a binary file) to ``dest`` through a hidden temporary file, check it, then rename it. Returns
    the SHA-256 and size of what was read from ``source``. Raises OSError (the temporary file removed) on any
    failure, so nothing half-written is ever under its real name."""
    import pyrage
    from pyrage import x25519
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.part")
    reader = _Hashing(source)
    try:
        with open(tmp, "wb") as out:
            writer = _Hashing(out)
            try:
                pyrage.encrypt_io(reader, writer, [x25519.Recipient.from_str(recipient)])
            except pyrage.EncryptError as e:
                if writer.failed is None:
                    raise OSError(errno.EIO, f"locking failed ({e})") from e
            if writer.failed is not None:  # the drive's own error (e.g. full), which pyrage may not pass on
                raise OSError(writer.failed.errno, str(writer.failed))
            out.flush()
            os.fsync(out.fileno())
        check, size = hashlib.sha256(), 0
        with open(tmp, "rb") as back:  # read back what the drive holds
            head = back.read(len(AGE_HEADER))
            check.update(head)
            size += len(head)
            while chunk := back.read(1024 * 1024):
                check.update(chunk)
                size += len(chunk)
        if head != AGE_HEADER or size != writer.size or check.hexdigest() != writer.sha.hexdigest():
            raise OSError(errno.EIO, "the copy read back from the drive isn't what was written")
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
    except BaseException as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if reader.failed is not None and not isinstance(e, KeyboardInterrupt):
            raise SourceError(reader.failed.errno, str(reader.failed)) from e
        raise
    return reader.sha.hexdigest(), reader.size


def remove_parts(root: Path) -> int:
    """Remove hidden ``.part`` files a pulled drive or a power cut left in ``root`` (a dataset's own folder on the
    drive: the site's own files elsewhere on it are never touched). Returns how many."""
    gone = 0
    for folder, _, names in os.walk(root):
        for n in names:
            if n.startswith(".") and n.endswith(".part"):
                try:
                    (Path(folder) / n).unlink()
                    gone += 1
                except OSError:
                    pass
    return gone


# ---- the writer --------------------------------------------------------------------------------------------


class Writer:
    """Copies each held file to its dataset's drive. Never raises out of ``run_once``: a missing, full or pulled
    drive only means files wait on the Pi for the next round."""

    def __init__(self, store: Store, routing: Routing, settings: dict[str, BackupDataset], *,
                 clock: Callable[[], float], drives: Path = DRIVES,
                 mounted: Callable[[Path], bool] = os.path.ismount):
        self.store, self.routing, self.settings, self.clock = store, routing, settings, clock
        self.drives, self.mounted = drives, mounted
        self._cleaned: set[Path] = set()

    def run_once(self) -> int:
        """One pass over every dataset with backup on. Returns how many files were backed up."""
        done = 0
        for name, b in self.settings.items():
            try:
                done += self._dataset(name, b)
            except Exception:
                log.exception("Backup of %s: unexpected error. Tried again next round", name)
            finally:
                self.store.set_cursor(COPYING, 0)
        return done

    def _dataset(self, name: str, b: BackupDataset) -> int:
        root = find_drive(name, b, self.drives, self.mounted)
        if root is None:
            return 0
        self.store.set_cursor(DRIVE_SEEN + name, int(self.clock()))
        project = self.routing.projects.get(name)
        top = root / safe_name(project.client_id if project and project.client_id else name)
        if top not in self._cleaned:
            if top.is_dir() and (gone := remove_parts(top)):
                log.info("Backup drive for %s: %d unfinished cop%s from before removed", name, gone,
                         "y" if gone == 1 else "ies")
            self._cleaned.add(top)
        done = 0
        for study in self.store.studies():
            if study.project != name or study.id <= b.after_study:
                continue
            due = SESSION_DUE + str(study.id)
            stuck = {fl.file_id for fl in self.store.open_flags(study_id=study.id) if fl.code == MISMATCH}
            files = [f for f in self.store.files(study.id) if f.state != "deleted" and f.path
                     and f.id not in stuck and held(f, study, self.settings)]
            if not files and not self.store.cursor(due):
                continue
            folder = top / session_folder(study)
            for f in files:
                result = self._one(name, b, study, folder, f)
                if result is None:
                    return done  # the drive is gone or full: wait for the next round
                if result:
                    self.store.set_cursor(due, 1)
                    done += 1
            if self.store.cursor(due) and self._session_json(b, study, folder):
                self.store.set_cursor(due, 0)
        return done

    def _one(self, name: str, b: BackupDataset, study: Study, folder: Path, f: File) -> int | None:
        """1 if backed up, 0 if this file can't be (left for later), None if the drive stopped taking files."""
        rel = file_path(f)
        root = folder.parents[1]
        if rel is not None and not self._still_there(root):
            return None
        if rel is None:
            self.store.raise_flag("BACKUP_NAME", f"{f.name} can't go on the backup drive under its own name, so it "
                                  "isn't backed up. GRIP has it once it is uploaded.", study_id=study.id,
                                  file_id=f.id, level="flag")
            return 0
        self.store.set_cursor(COPYING, 1)
        try:
            try:
                source = open(f.path, "rb")
            except FileNotFoundError:
                return 0  # deleted meanwhile (let go for space): nothing to copy
            except OSError as e:
                raise SourceError(e.errno, str(e)) from e
            with source:
                sha, size = write_locked(source, folder / rel, b.recipient)
        except SourceError as e:
            self.store.raise_flag(UNREADABLE, f"{f.name} can't be read on the Pi, so it isn't on the backup drive "
                                  "yet. Tried again every round.", study_id=study.id, file_id=f.id, level="flag")
            log.warning("Backup of %s %s: the Pi's copy can't be read (%s). The rest carry on", _label(f), f.name, e)
            return 0
        except OSError as e:
            if not self._still_there(root):
                log.warning("Backup drive for %s was removed while copying. Waiting for it", name)
            elif e.errno == errno.ENOSPC:
                self.store.set_cursor(DRIVE_FULL + name, int(self.clock()))
                log.warning("Backup drive for %s is full. Files wait on the Pi", name)
            else:
                log.warning("Backup of %s %s failed (%s). Tried again next round", _label(f), f.name, e)
            return None
        finally:
            self.store.set_cursor(COPYING, 0)
        if not self._still_there(root):
            # Unmounted meanwhile: the copy went to the empty folder on the Pi's own disk. Never counted.
            (folder / rel).unlink(missing_ok=True)
            log.warning("Backup drive for %s was removed while copying. Waiting for it", name)
            return None
        if f.sha256 is not None and (sha != f.sha256 or (f.size is not None and size != f.size)):
            log.error("Backup of %s %s: the Pi's copy doesn't match its checksum. Not backed up, and not tried "
                      "again", _label(f), f.name)
            (folder / rel).unlink(missing_ok=True)
            self.store.raise_flag(MISMATCH, f"{f.name} on the Pi doesn't match its checksum, so it isn't on the "
                                  "backup drive. GRIP has the copy it confirmed.", study_id=study.id, file_id=f.id,
                                  level="flag")
            return 0
        self.store.clear_flags(UNREADABLE, study_id=study.id, file_id=f.id)
        self.store.backed_up(f.id, self.clock())
        self.store.set_cursor(DRIVE_FULL + name, 0)
        return 1

    def _still_there(self, root: Path) -> bool:
        try:
            return self.mounted(root) and (root / MARKER).is_file()
        except OSError:
            return False

    def _session_json(self, b: BackupDataset, study: Study, folder: Path) -> bool:
        """The session's details, locked like the files: the only place the Patient ID is on the drive."""
        if study.patient_id is None and (folder / "session.json.age").exists():
            return True  # archived on the Pi before 0.1.37 or its dataset removed (no ID): the drive's copy keeps it
        files = [f for f in self.store.files(study.id) if f.backed_up_at is not None and file_path(f)]
        series: dict[str, dict] = {}
        for f in files:
            if f.kind == "dicom" and f.series_uid:
                series.setdefault(f.series_uid, {"series_instance_uid": f.series_uid, "number": f.series_number,
                                                 "description": f.series_description})
        body = {"study_instance_uid": study.study_uid, "patient_id": study.patient_id,
                "study_date": study.study_date, "study_time": study.study_time, "dataset": study.project,
                "series": list(series.values()),
                "files": [{"path": file_path(f)[:-len(".age")], "kind": "qc" if qc.is_qc_file(f) else f.kind,
                           "size": f.size, "sha256": f.sha256} for f in files]}
        import io
        if not self._still_there(folder.parents[1]):
            return False
        try:
            write_locked(io.BytesIO(json.dumps(body, indent=2).encode()), folder / "session.json.age", b.recipient)
            if not self._still_there(folder.parents[1]):
                (folder / "session.json.age").unlink(missing_ok=True)
                return False
        except OSError as e:
            log.warning("Backup: the session details for study %s weren't written (%s). Tried again next round",
                        study.study_uid, e)
            return False
        return True


def _label(f: File) -> str:
    return "DICOM" if f.kind == "dicom" else "QC form" if qc.is_qc_file(f) else "RRDF file"
