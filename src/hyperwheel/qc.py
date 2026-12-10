"""Visual QC on the Pi: which datasets have it, their forms, the answers a reviewer sends, and the QC copies.

For a dataset with QC turned on (``hyperwheel qc setup``), each DICOM file stays in Orthanc for ``KEEP_DAYS``
after GRIP has confirmed it (the staged copy goes as usual), so reviewers can look at it on the QC page. RRDF
is never kept. Datasets without QC are as before: Orthanc's copy goes once GRIP has the file.

QC copies never stop uploads or new exams: past their days they go, and whenever the Pi's free space is under the
warning level they go first, oldest first.

Settings, all outside the release:

- ``/etc/hyperwheel/qc.toml``: each QC dataset's form and level (one form per session, or one per series)::

      [datasets.SiteA-Sandbox]
      form = "clinical-qc"     # the file qc-forms/clinical-qc.json
      level = "session"        # or "series"

- ``/etc/hyperwheel/qc-forms/``: the forms, Flywheel viewer forms (``studyForm.components``) used as they are.
- ``/etc/hyperwheel/qc-passwords.json``: each QC dataset's password, only as a hash. Root-only: the QC page gets it
  from systemd.

The QC page (``qcpage``, its own service) can write nowhere but the QC inbox: each finished form is left there,
and Hyperwheel's service files it with its session (``file_inbox``), after checking it again. A form that can't be
filed is set aside and flagged, never uploaded.

A finished form goes to GRIP as a JSON file in its session, through the raw-file upload, named
``qc_<form>_<YYYYMMDD_HHMMSS>.json`` (UTC). It's queued as an RRDF file of its session (so retries, key checks and
flags work the same), but it never counts as RRDF: not in the Upload Monitor's counts, its transfer view or its
"safe to switch off" badge.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import secrets
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import checks, qccsv
from .dicominfo import instance_info
from .installer import write_durably
from .ids import is_uid
from .orthanc import Orthanc, OrthancError
from .state import File, Store, Study

log = logging.getLogger("hyperwheel.qc")

KEEP_DAYS = 30
ETC = Path("/etc/hyperwheel")
SETTINGS = ETC / "qc.toml"
FORMS = ETC / "qc-forms"
INBOX = Path("/var/lib/hyperwheel/qc-inbox")
INBOX_NAME = re.compile(r"[0-9a-f]{32}\.json")
SET_ASIDE = "set-aside"
MAX_INBOX_BYTES = 256 * 1024
PART_WAIT_S = 3600  # a hidden file still there this long after it was started was never saved whole
PASSWORDS = ETC / "qc-passwords.json"
REVIEWERS = ETC / "qc-reviewers.json"  # root-only: each dataset's reviewers, a name and an optional email
EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]+\.[^@\s]+")
MAX_EMAIL = 254
LEVELS = ("session", "series")
FORM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# A form's JSON (qc_<form>_<sent>.json) and its CSV line (qc_<form>_<session label>_<sent>.csv).
QC_FILE = re.compile(r"qc_[A-Za-z0-9][A-Za-z0-9_-]{0,90}_\d{8}_\d{6}\.(json|csv)")
MAX_FORM_BYTES = 1024 ** 2
MAX_TEXT = 4000
MAX_REVIEWER = 80
TYPES = ("radio", "selectboxes", "textfield", "textarea")
OPERATIONS = ("var", "==", "!=", "in", "and")


class FormError(ValueError):
    pass


@dataclass(frozen=True)
class QcDataset:
    form: str  # the form's file name without .json
    level: str  # "session" or "series"


def is_qc_file(f: File) -> bool:
    """A QC form's JSON, queued as a file of its session. Never counts as RRDF."""
    return f.kind == "rrdf" and f.scanner_folder is None and bool(QC_FILE.fullmatch(f.name))


def without_qc(files: list[File]) -> list[File]:
    return [f for f in files if not is_qc_file(f)]


# ---- settings ------------------------------------------------------------------------------------------


def load_settings(path: Path = SETTINGS) -> dict[str, QcDataset]:
    """The QC datasets, by name on the Pi. Never fails: a missing file has none, and a broken one is logged and has
    none (so QC copies stop being kept, and nothing else changes)."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f).get("datasets", {})
        if not isinstance(data, dict):
            raise ValueError("[datasets] isn't a table")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("%s can't be read (%s). No dataset has QC until it's fixed", path, e)
        return {}
    out = {}
    for name, entry in data.items():
        if (isinstance(entry, dict) and isinstance(entry.get("form"), str) and FORM_NAME.fullmatch(entry["form"])
                and entry.get("level") in LEVELS):
            out[name] = QcDataset(entry["form"], entry["level"])
        else:
            log.warning("%s: QC settings for %s not used (form and level needed)", path, name)
    return out


@dataclass(frozen=True)
class Reviewer:
    name: str
    email: str | None = None


def good_name(name: object) -> bool:
    return isinstance(name, str) and bool(name.strip()) and len(name) <= MAX_REVIEWER and name.isprintable() \
        and name == " ".join(name.split())


def good_email(email: object) -> bool:
    return isinstance(email, str) and len(email) <= MAX_EMAIL and bool(EMAIL.fullmatch(email))


def load_reviewers(path: Path = REVIEWERS) -> dict[str, list[Reviewer]]:
    """Each dataset's reviewers, by name on the Pi. Never fails: a missing or broken file has none (the QC page then
    asks reviewers to type their name)."""
    try:
        data = json.loads(path.read_text() or "{}")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("%s can't be read (%s). Reviewers type their name until it's fixed", path, e)
        return {}
    out: dict[str, list[Reviewer]] = {}
    for dataset, people in (data.items() if isinstance(data, dict) else []):
        for p in people if isinstance(people, list) else []:
            if isinstance(p, dict) and good_name(p.get("name")) and (p.get("email") is None or good_email(p["email"])):
                out.setdefault(dataset, []).append(Reviewer(p["name"], p.get("email")))
    return out


def reviewers_text(reviewers: dict[str, list[Reviewer]]) -> str:
    return json.dumps({d: [{"name": r.name, **({"email": r.email} if r.email else {})} for r in people]
                       for d, people in reviewers.items() if people}, indent=2, ensure_ascii=False) + "\n"


def settings_text(datasets: dict[str, QcDataset]) -> str:
    lines = ["# Written by 'hyperwheel qc setup'. Each dataset with visual QC: its form (in qc-forms/) and level.\n"]
    for name in sorted(datasets):
        d = datasets[name]
        # JSON's quoted strings are TOML's basic strings, escapes and all.
        lines.append(f"\n[datasets.{json.dumps(name)}]\nform = {json.dumps(d.form)}\nlevel = {json.dumps(d.level)}\n")
    return "".join(lines)


def forget_dataset(name: str, settings_path: Path = SETTINGS, passwords_path: Path = PASSWORDS) -> bool:
    """Take a removed dataset's QC password and settings off the Pi (password first: never a QC password left
    without a dataset). True if it had any. A settings file that can't be read is left as it is."""
    from .qcpage import read_hashes
    hashes, settings = read_hashes(passwords_path), load_settings(settings_path)
    had = name in hashes or name in settings
    if hashes.pop(name, None) is not None:
        write_durably(passwords_path, json.dumps(hashes, indent=2) + "\n", 0o600)
    if settings.pop(name, None) is not None:
        write_durably(settings_path, settings_text(settings), 0o644)
    return had


def forms_on_pi(folder: Path = FORMS) -> list[str]:
    try:
        return sorted(p.stem for p in folder.glob("*.json") if FORM_NAME.fullmatch(p.stem) and p.is_file())
    except OSError:
        return []


def read_form(name: str, folder: Path = FORMS) -> tuple[list[dict], str]:
    """A form's questions (checked) and the SHA-256 of its file. Raises FormError."""
    if not FORM_NAME.fullmatch(name):
        raise FormError("a form's file name is letters, digits, '-' and '_', ending .json")
    try:
        raw = (folder / f"{name}.json").read_bytes()
    except OSError as e:
        raise FormError(f"the form {name}.json can't be read ({e.strerror})") from None
    if len(raw) > MAX_FORM_BYTES:
        raise FormError(f"the form {name}.json is too big")
    try:
        data = json.loads(raw)
        components = data["studyForm"]["components"] if "studyForm" in data else data["components"]
    except (ValueError, KeyError, TypeError):
        raise FormError(f"{name}.json isn't a Flywheel viewer form (studyForm.components)") from None
    return check_form(components), hashlib.sha256(raw).hexdigest()


def check_form(components: object) -> list[dict]:
    """The form's questions, each checked: a known type, a unique key, options for radio and
    selectboxes, and conditions the Pi can evaluate."""
    if not isinstance(components, list):
        raise FormError("components isn't a list")
    out, keys = [], set()
    for c in components:
        if not isinstance(c, dict) or not isinstance(c.get("key"), str) or not c["key"]:
            raise FormError("a question has no key")
        if c["key"] in keys or c["key"] == "reviewer":
            raise FormError(f"the key {c['key']} is used twice (or is 'reviewer', which the Pi adds)")
        keys.add(c["key"])
        kind = c.get("type")
        if kind is not None and kind not in TYPES:
            raise FormError(f"{c['key']}: the Pi can't show a question of type {kind}")
        if kind in ("radio", "selectboxes"):
            values = c.get("values")
            if not isinstance(values, list) or not values or not all(
                    isinstance(v, dict) and isinstance(v.get("value"), str) for v in values):
                raise FormError(f"{c['key']}: no options")
        condition = (c.get("conditional") or {}).get("json") if isinstance(c.get("conditional"), dict) else None
        if condition is not None:
            _check_logic(condition, c["key"])
        out.append(c)
    return out


def _check_logic(rule: object, key: str) -> None:
    if isinstance(rule, list):
        for r in rule:
            _check_logic(r, key)
    elif isinstance(rule, dict):
        if len(rule) != 1 or next(iter(rule)) not in OPERATIONS:
            raise FormError(f"{key}: a condition uses something the Pi can't evaluate ({', '.join(rule)})")
        _check_logic(next(iter(rule.values())), key)


# ---- the form's logic (the page runs the same in JavaScript) ------------------------------------------------


def logic(rule: object, data: dict) -> object:
    """JsonLogic with var, ==, !=, in and and, as Flywheel's forms use it."""
    if isinstance(rule, list):
        return [logic(r, data) for r in rule]
    if not isinstance(rule, dict) or len(rule) != 1:
        return rule
    op, args = next(iter(rule.items()))
    args = args if isinstance(args, list) else [args]
    if op == "var":
        return data.get(args[0]) if args else None
    values = [logic(a, data) for a in args]
    if op == "==":
        return values[0] == values[1]
    if op == "!=":
        return values[0] != values[1]
    if op == "in":
        a, b = values[0], values[1]
        if isinstance(b, list):
            return a in b
        return isinstance(a, str) and isinstance(b, str) and a in b
    if op == "and":
        return all(_truthy(v) for v in values)
    raise FormError(f"the Pi can't evaluate {op}")


def _truthy(v: object) -> bool:
    return bool(v) if not isinstance(v, list) else len(v) > 0


def visible(components: list[dict], answers: dict) -> list[dict]:
    """The questions shown for these answers. A hidden question's answer counts as not given, also in other
    questions' conditions."""
    shown = list(components)
    for _ in range(len(components) + 1):
        data = {c["key"]: answers[c["key"]] for c in shown if c["key"] in answers}
        now = [c for c in components if _shown(c, data) and not _not_acquired(components, c, data)]
        if [c["key"] for c in now] == [c["key"] for c in shown]:
            return now
        shown = now
    return shown


def _shown(c: dict, data: dict) -> bool:
    condition = (c.get("conditional") or {}).get("json")
    return condition is None or _truthy(logic(condition, data))


def _not_acquired(components: list[dict], c: dict, data: dict) -> bool:
    """A "repeated?" question (repeat_<sequence>) is hidden when its sequence is answered Not acquired."""
    if not c["key"].startswith("repeat_"):
        return False
    quality = next((q for q in components if q["key"] == "quality_" + c["key"][len("repeat_"):]), {})
    return any(v.get("value") == data.get(quality.get("key")) and re.search(r"not acquired", str(v.get("label")), re.I)
               for v in quality.get("values") or [])


def required(c: dict) -> bool:
    return bool(c.get("required") or (c.get("validate") or {}).get("required"))


def clean_answers(components: list[dict], answers: object) -> dict:
    """The answers to send: only questions shown, each checked. Raises FormError naming the first problem."""
    if not isinstance(answers, dict):
        raise FormError("no answers")
    out = {}
    for c in visible(components, answers):
        kind, key = c.get("type"), c["key"]
        if kind is None:
            continue  # a banner
        value = answers.get(key)
        options = [v["value"] for v in c.get("values") or []]
        if kind == "radio":
            if value in (None, ""):
                value = None
            elif value not in options:
                raise FormError(f"{_label(c)}: not one of its options")
        elif kind == "selectboxes":
            if value in (None, []):
                value = None
            elif not isinstance(value, list) or not all(v in options for v in value) or len(set(value)) != len(value):
                raise FormError(f"{_label(c)}: not one of its options")
            else:
                value = [o for o in options if o in value]  # in the form's order
        else:
            if value is not None and not isinstance(value, str):
                raise FormError(f"{_label(c)}: expected text")
            value = (value or "").strip() or None
            if value is not None and len(value) > MAX_TEXT:
                raise FormError(f"{_label(c)}: at most {MAX_TEXT} characters")
        if value is None:
            if required(c):
                raise FormError(f"Please answer: {_label(c)}")
            continue
        out[key] = value
    return out


def _label(c: dict) -> str:
    return " ".join(str(c.get("label") or c["key"]).split())[:120]


# ---- a submission --------------------------------------------------------------------------------------------


def file_name(form: str, when: float) -> str:
    return f"qc_{form}_{datetime.fromtimestamp(when, timezone.utc):%Y%m%d_%H%M%S}.json"


def csv_name(form: str, study: Study, when: float) -> str:
    """qc_<form>_<session label>_<sent time>.csv: sorts with its session, and a second review is a second file."""
    label = qccsv.session_label(study.study_date, study.study_time)
    if not re.fullmatch(r"\d{4}-\d\d-\d\d_\d\d_\d\d_\d\d", label):
        label = "unknown-session"
    return f"qc_{form}_{label}_{datetime.fromtimestamp(when, timezone.utc):%Y%m%d_%H%M%S}.csv"


def submit(store: Store, staging: Path, *, study: Study, project_name: str, dataset: str, pi: str, form: str,
           form_sha256: str, answers: dict, reviewer: str, patient_id: str | None, series: dict | None,
           now: float | None = None, inbox_name: str | None = None, reviewer_email: str | None = None) -> File:
    """Write one review as new files of its session, queued for GRIP: its JSON (the full record) and its line of
    the form parser's table as a CSV. A second review is a second pair of files."""
    now = time.time() if now is None else now
    folder = staging / project_name / study.study_uid / "QC"
    taken = {f.name for f in store.files(study.id, kind="rrdf")}
    while any(n in taken or (folder / n).exists() for n in (file_name(form, now), csv_name(form, study, now))):
        now += 1  # two reviews in the same second: never an overwrite
    name = file_name(form, now)
    body = {
        "form": form,
        "form_sha256": form_sha256,
        "study_instance_uid": study.study_uid,
        "study_date": study.study_date,
        "study_time": study.study_time,
        "patient_id": patient_id,
        "dataset": dataset,
        "reviewer": reviewer,
        **({"reviewer_email": reviewer_email} if reviewer_email else {}),
        "submitted_at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pi": pi,
        **({"series": series} if series is not None else {}),
        "answers": answers,
    }
    data = (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode()
    try:
        line = qccsv.table([body]).encode()
    except Exception as e:  # noqa: BLE001 - the JSON, the full record, goes up whatever happens to its CSV line
        line = None
        log.error("study %s: the CSV line of QC form %s couldn't be made (%s). Its JSON goes up without it",
                  study.study_uid, name, e)
    path, csv_path = folder / name, folder / csv_name(form, study, now)
    folder.mkdir(parents=True, exist_ok=True)
    write_durably(path, data, 0o640)
    if line is not None:
        write_durably(csv_path, line, 0o640)
    with store.transaction():  # all or nothing: a form from the inbox is never filed twice
        f = store.add_file(kind="rrdf", name=name, state="pulled", study_id=study.id, path=str(path),
                           size=len(data), sha256=hashlib.sha256(data).hexdigest())
        if line is not None:
            store.add_file(kind="rrdf", name=csv_path.name, state="pulled", study_id=study.id, path=str(csv_path),
                           size=len(line), sha256=hashlib.sha256(line).hexdigest())
        else:
            store.raise_flag("QC_CSV_FAILED", f"The CSV line of QC form {name} couldn't be made, so only its JSON "
                             "went to GRIP. Ask your Hyperwheel admin.", study_id=study.id, level="flag")
        store.add_qc_review(study.id, f.id, form, (series or {}).get("uid"), reviewer, now, inbox_name,
                            json.dumps(body, ensure_ascii=False))
    log.info("study %s: QC form %s from the QC page, queued for GRIP as %s", study.study_uid, form, name)
    return f


# ---- the inbox: the QC page leaves finished forms, Hyperwheel files them --------------------------------------


class InboxProblem(Exception):
    """A form in the inbox that can't be filed. It's set aside and flagged, never uploaded."""


def to_inbox(inbox: Path, *, project: str, study_uid: str, form: str, series_uid: str | None, reviewer: str,
             answers: dict, submitted_at: float, reviewer_email: str | None = None) -> str:
    """Written by the QC page: one finished form, whole or not at all (a hidden file first, then renamed)."""
    name = f"{secrets.token_hex(16)}.json"
    data = json.dumps({"project": project, "study_instance_uid": study_uid, "form": form, "series_uid": series_uid,
                       "reviewer": reviewer, **({"reviewer_email": reviewer_email} if reviewer_email else {}),
                       "answers": answers, "submitted_at": submitted_at}).encode()
    write_durably(inbox / name, data, 0o640)
    return name


def in_inbox(inbox: Path) -> list[dict]:
    """The finished forms still waiting to be filed, as the QC page wrote them (for its list of QC sent)."""
    out = []
    for path in sorted(inbox.glob("*.json")):
        try:
            if path.is_file() and path.stat().st_size <= MAX_INBOX_BYTES:
                body = json.loads(path.read_bytes())
                if isinstance(body, dict):
                    out.append(body)
        except (OSError, ValueError):
            continue
    return out


def file_inbox(store: Store, *, inbox: Path, staging: Path, settings: dict[str, QcDataset],
               routing, pi: str, orthanc: Orthanc, forms_dir: Path = FORMS, now: float | None = None) -> int:
    """File each finished form in the inbox with its session, queued for GRIP. One that can't be filed is set
    aside and flagged, never uploaded. Returns how many were filed. A problem of the Pi's own (Orthanc not
    answering, the disk) leaves the form where it is, for the next round."""
    now = time.time() if now is None else now
    filed = 0
    try:
        paths = sorted(inbox.iterdir())
    except FileNotFoundError:
        return 0
    for path in paths:
        if path.name == SET_ASIDE:
            continue
        try:
            if path.name.startswith("."):
                if now - path.lstat().st_mtime > PART_WAIT_S:
                    raise InboxProblem("it was never saved whole")
                continue  # still being written
            if store.qc_filed(path.name):
                path.unlink()  # filed before a restart, removed now
                continue
            _file_one(store, path, staging=staging, settings=settings, routing=routing, pi=pi, orthanc=orthanc,
                      forms_dir=forms_dir, now=now)
            path.unlink()
            filed += 1
        except InboxProblem as e:
            _set_aside(store, inbox, path, str(e))
        except Exception as e:  # noqa: BLE001 - Orthanc, the disk, the database: kept, and never holding up the rest
            log.warning("QC inbox: %s not filed yet (%s). Will try again", path.name, e)
    return filed


def _file_one(store: Store, path: Path, *, staging: Path, settings: dict[str, QcDataset], routing, pi: str,
              orthanc: Orthanc, forms_dir: Path, now: float) -> None:
    if not INBOX_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
        raise InboxProblem("it isn't a form the QC page wrote")
    if path.stat().st_size > MAX_INBOX_BYTES:
        raise InboxProblem("it's too big")
    try:
        body = json.loads(path.read_bytes())
    except ValueError:
        raise InboxProblem("it isn't readable as a form") from None
    if not isinstance(body, dict):
        raise InboxProblem("it isn't readable as a form")
    project, uid = body.get("project"), body.get("study_instance_uid")
    d = settings.get(project) if isinstance(project, str) else None
    if d is None:
        raise InboxProblem("its dataset has no QC on this Pi")
    study = store.study_by_uid(uid) if isinstance(uid, str) and is_uid(uid) else None
    if study is None or study.project != project:
        raise InboxProblem("its session isn't one of its dataset's")
    if body.get("form") != d.form:
        raise InboxProblem("it was filled in on a form the dataset no longer uses")
    try:
        components, sha = read_form(d.form, forms_dir)
        answers = clean_answers(components, body.get("answers"))
    except FormError as e:
        raise InboxProblem(f"its answers don't fit the form ({e})") from None
    if answers != body.get("answers"):
        raise InboxProblem("its answers don't fit the form")
    reviewer = body.get("reviewer")
    if not (isinstance(reviewer, str) and reviewer.strip() and len(reviewer) <= MAX_REVIEWER
            and reviewer.isprintable()):
        raise InboxProblem("it has no reviewer's name")
    email = body.get("reviewer_email")
    if email is not None and not good_email(email):
        raise InboxProblem("its reviewer's email isn't an email address")
    when = body.get("submitted_at")
    if not isinstance(when, (int, float)) or isinstance(when, bool) or not now - 7 * 86400 < when <= now + 300:
        raise InboxProblem("it has no time it was sent")
    series = None
    if d.level == "series":
        files = [f for f in store.files(study.id, kind="dicom") if f.series_uid == body.get("series_uid")]
        if not files or not is_uid(files[0].series_uid):
            raise InboxProblem("its series isn't one of its session's")
        series = {"uid": files[0].series_uid,
                  "number": next((f.series_number.strip() for f in files if f.series_number), ""),
                  "description": next((f.series_description for f in files if f.series_description), "")}
    elif body.get("series_uid") is not None:
        raise InboxProblem("its dataset's form is one per session")
    project_ = routing.projects.get(project)
    submit(store, staging, study=study, project_name=project,
           dataset=(project_.client_id or project) if project_ else project, pi=pi, form=d.form, form_sha256=sha,
           answers=answers, reviewer=reviewer, patient_id=patient_id(store, study, orthanc), series=series,
           now=float(when), inbox_name=path.name, reviewer_email=email)


def patient_id(store: Store, study: Study, orthanc: Orthanc) -> str | None:
    """As it went to GRIP. A week after upload the Pi's own record has none: then from the kept images, which are
    as the scanner sent them, so filled in from the name as the upload was (its flag stays with the session)."""
    if study.patient_id is not None:
        return study.patient_id
    for row in store.qc_copies(study.id)[:1]:
        tags = orthanc.instance_tags(row["orthanc_instance_id"])
        filled = any(f.code == "PATIENT_ID_FROM_NAME" for f in store.open_flags(study_id=study.id))
        return (checks.id_from_name(instance_info(tags)) if filled else None) or tags.get("PatientID")
    return None


def _set_aside(store: Store, inbox: Path, path: Path, why: str) -> None:
    aside = inbox / SET_ASIDE
    aside.mkdir(mode=0o750, exist_ok=True)
    path.rename(aside / path.name)
    store.raise_flag("QC_FORM_SET_ASIDE", f"A QC form couldn't be filed, so it was set aside and not uploaded: "
                     f"{why}. Ask your Hyperwheel admin.", level="alert", ref=path.name)
    log.error("QC inbox: %s set aside (%s). Not uploaded", path.name, why)


# ---- the copies ---------------------------------------------------------------------------------------------


def days_left(until: float, now: float) -> int:
    return max(0, math.ceil((until - now) / 86400))


def clean_copies(store: Store, orthanc: Orthanc, *, now: float, free_gb: Callable[[], float],
                 warn_free_gb: float) -> int:
    """Delete QC copies past their days, then, while free space is under the warning level, the oldest ones.
    Returns how many went. An Orthanc error stops this round only (tried again next round)."""
    gone = 0
    low = None
    for row in store.qc_copies():
        expired = row["until"] <= now
        if not expired:
            if low is None:
                low = free_gb() < warn_free_gb
                if low:
                    log.warning("The Pi's disk is nearly full: deleting QC copies, oldest first")
            if not low:
                break
        try:
            orthanc.delete_instance(row["orthanc_instance_id"])  # one already gone counts as deleted
        except OrthancError as e:
            log.warning("a QC copy couldn't be deleted from Orthanc yet (%s). Will try again", e)
            break
        store.forget_qc_copy(row["orthanc_instance_id"])
        gone += 1
        if not expired and gone % 20 == 0:
            low = free_gb() < warn_free_gb
    if gone:
        log.info("%d QC cop%s deleted from Orthanc", gone, "y" if gone == 1 else "ies")
    return gone
