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
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .installer import write_durably
from .orthanc import Orthanc, OrthancError
from .state import File, Store, Study

log = logging.getLogger("hyperwheel.qc")

KEEP_DAYS = 30
ETC = Path("/etc/hyperwheel")
SETTINGS = ETC / "qc.toml"
FORMS = ETC / "qc-forms"
PASSWORDS = ETC / "qc-passwords.json"
LEVELS = ("session", "series")
FORM_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
QC_FILE = re.compile(r"qc_[A-Za-z0-9][A-Za-z0-9_-]{0,63}_\d{8}_\d{6}\.json")
MAX_FORM_BYTES = 1024 ** 2
MAX_TEXT = 4000
MAX_REVIEWER = 80
TYPES = ("radio", "selectboxes", "textfield", "textarea")
OPERATIONS = ("var", "==", "!=", "in", "and", "or", "!")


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


def settings_text(datasets: dict[str, QcDataset]) -> str:
    lines = ["# Written by 'hyperwheel qc setup'. Each dataset with visual QC: its form (in qc-forms/) and level.\n"]
    for name in sorted(datasets):
        d = datasets[name]
        lines.append(f'\n[datasets."{name}"]\nform = "{d.form}"\nlevel = "{d.level}"\n')
    return "".join(lines)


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
    """The form's questions, flattened, each checked: a known type, a unique key, options for radio and
    selectboxes, and conditions the Pi can evaluate."""
    if not isinstance(components, list):
        raise FormError("components isn't a list")
    out, keys = [], set()
    for c in _flat(components):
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


def _flat(components: list) -> list:
    """Questions inside a panel or other container count as the form's own."""
    out = []
    for c in components:
        if isinstance(c, dict) and isinstance(c.get("components"), list) and c.get("type") not in TYPES:
            out.extend(_flat(c["components"]))
        else:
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
    """JsonLogic with var, ==, !=, in, and, or and !, as Flywheel's forms use it."""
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
    if op == "or":
        return any(_truthy(v) for v in values)
    if op == "!":
        return not _truthy(values[0])
    raise FormError(f"the Pi can't evaluate {op}")


def _truthy(v: object) -> bool:
    return bool(v) if not isinstance(v, list) else len(v) > 0


def visible(components: list[dict], answers: dict) -> list[dict]:
    """The questions shown for these answers. A hidden question's answer counts as not given, also in other
    questions' conditions."""
    shown = list(components)
    for _ in range(len(components) + 1):
        data = {c["key"]: answers[c["key"]] for c in shown if c["key"] in answers}
        now = [c for c in components if _shown(c, data)]
        if [c["key"] for c in now] == [c["key"] for c in shown]:
            return now
        shown = now
    return shown


def _shown(c: dict, data: dict) -> bool:
    condition = (c.get("conditional") or {}).get("json")
    return condition is None or _truthy(logic(condition, data))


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


def submit(store: Store, staging: Path, *, study: Study, project_name: str, dataset: str, pi: str, form: str,
           form_sha256: str, answers: dict, reviewer: str, patient_id: str | None, series: dict | None,
           now: float | None = None) -> File:
    """Write one review as a new file of its session, queued for GRIP. A second review is a second file."""
    now = time.time() if now is None else now
    folder = staging / project_name / study.study_uid / "QC"
    taken = {f.name for f in store.files(study.id, kind="rrdf")}
    while (name := file_name(form, now)) in taken or (folder / name).exists():
        now += 1  # two reviews in the same second: never an overwrite
    body = {
        "form": form,
        "form_sha256": form_sha256,
        "study_instance_uid": study.study_uid,
        "study_date": study.study_date,
        "study_time": study.study_time,
        "patient_id": patient_id,
        "dataset": dataset,
        "reviewer": reviewer,
        "submitted_at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pi": pi,
        **({"series": series} if series is not None else {}),
        "answers": answers,
    }
    data = (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode()
    path = folder / name
    folder.mkdir(parents=True, exist_ok=True)
    write_durably(path, data, 0o640)
    f = store.add_file(kind="rrdf", name=name, state="pulled", study_id=study.id, path=str(path), size=len(data),
                       sha256=hashlib.sha256(data).hexdigest())
    store.add_qc_review(study.id, f.id, form, (series or {}).get("uid"), reviewer)
    log.info("study %s: QC form %s from the QC page, queued for GRIP as %s", study.study_uid, form, name)
    return f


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
