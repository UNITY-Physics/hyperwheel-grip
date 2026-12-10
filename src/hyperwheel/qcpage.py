"""The QC page: reviewers look at a dataset's sessions and fill in its QC form. Runs as ``hyperwheel-qc.service``,
on a user made by systemd for it alone, at ``https://192.168.99.1:8444/qc/`` (and ``https://127.0.0.1:8444/qc/`` on
the Pi itself), with the viewer service's certificate.

It gets the least it needs. It reads the state store read-only, and the kept images through Orthanc. It writes only
finished forms, into the QC inbox, where Hyperwheel's service checks each one again and files it with its session
for GRIP (``qc.file_inbox``). It can't reach the staged files, the upload state or the GRIP keys.

- **Signed in with a dataset's QC password** (``hyperwheel qc setup``, a different one for each dataset), which says
  which dataset. The sign-in lists no datasets. Wrong passwords are slowed down with the same count as Orthanc
  Explorer 2's sign-in, checked with the system's own password check. A sign-in gives a random cookie, kept only in
  memory, for 8 hours. It opens nothing else: not Orthanc Explorer 2, not the Upload Monitor.
- **Every request is checked on the Pi** against the signed-in dataset: a session, a series or an image of another
  dataset, or one whose QC days are over, is refused, whatever ID is sent.
- **View only.** Only rendered images (PNG, from Orthanc) reach the browser, never a DICOM file.
- It starts and runs with QC off on every dataset, and with no QC passwords at all.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import os
import re
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import qc, qccsv
from .config import Routing, SiteConfig
from .ids import is_uid, quote_path
from .orthanc import OrthancClient, OrthancError, OrthancNotFound
from .state import Store, Study, _make
from .viewer import (ADDRESSES, MAX_PASSWORD, SHARED_FAILURES, BaseHandler, Gate, Sessions, SharedFailures,
                     SystemHashes, _nobody, make_server, same_origin, tls_context)

log = logging.getLogger("hyperwheel.qc")

PORT = 8444
ROOT = "/qc"
# The form's example pictures, shipped with the release so they load without internet. They aren't covered by
# this repository's licence (copied with permission).
EXAMPLES = Path(__file__).parent / "qc_examples"
EXAMPLE_FILES = {f.name: f for f in EXAMPLES.iterdir() if f.suffix in (".png", ".jpg")} if EXAMPLES.is_dir() else {}
EXAMPLE_SOURCE = "https://raw.githubusercontent.com/"
COOKIE = "hyperwheel_qc"
MAX_SUBMIT = 256 * 1024
_ORTHANC_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{8}){4}")
_NOT_DIAGNOSTIC = re.compile(r"\s*-\s*NOT FOR DIAGNOSTIC USE\s*$", re.IGNORECASE)
NOT_SAVED = ("The form couldn't be saved on the Pi, so it wasn't sent. Your answers are still here. "
             "Try again in a minute.")


def read_hashes(path: Path) -> dict[str, str]:
    """The QC passwords' hashes, by dataset. None stored (or no file) is none."""
    try:
        data = json.loads(path.read_text() or "{}")
    except (FileNotFoundError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class QcPage:
    site: SiteConfig
    routing: Routing
    datasets: dict[str, qc.QcDataset]
    hashes: dict[str, str]
    orthanc: Callable[[], OrthancClient]
    forms_dir: Path = qc.FORMS
    inbox: Path = qc.INBOX
    reviewers: dict[str, list[qc.Reviewer]] = field(default_factory=dict)
    clock: Callable[[], float] = time.time
    gate: Gate = field(default_factory=Gate)
    sessions: Sessions = field(default_factory=Sessions)
    _patient_ids: dict[int, str | None] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ---- signing in ----------------------------------------------------------------------------------------

    def dataset_of(self, password: str) -> str | None:
        """The dataset whose QC password this is. Every hash is checked, so the answer takes as long whichever (if
        any) matches."""
        found = None
        candidates = [n for n in sorted(self.datasets) if n in self.hashes]
        for name in candidates:
            if self.gate.hashes.matches(password[:MAX_PASSWORD], self.hashes[name]) and found is None:
                found = name
        if not candidates:
            self.gate.hashes.matches(password[:MAX_PASSWORD], _nobody())
        return found

    # ---- what a reviewer of one dataset may see ------------------------------------------------------------

    def label(self, name: str) -> str:
        return self.routing.short(name)

    def _store(self) -> Store:
        return Store(self.site.state_db, readonly=True)

    def _live(self, store: Store, study_id: int, now: float) -> list:
        return [r for r in store.qc_copies(study_id) if r["until"] > now]

    def _study(self, store: Store, dataset: str, study_id: object):
        """The session, if it's this dataset's and still in its QC days. Anything else is refused the same way."""
        if not isinstance(study_id, int) or isinstance(study_id, bool):
            raise Refused(404, "No such session.")
        try:
            study = store.study(study_id)
        except Exception:
            raise Refused(404, "No such session.") from None
        if study.project != dataset or not self._live(store, study.id, self.clock()):
            raise Refused(404, "No such session.")
        return study

    def _patient_id(self, store: Store, study) -> str | None:
        with self._lock:
            if study.id in self._patient_ids:
                return self._patient_ids[study.id]
        try:
            pid = qc.patient_id(store, study, self.orthanc())
        except OrthancError:
            return None
        with self._lock:
            self._patient_ids[study.id] = pid
        return pid

    def sessions_of(self, dataset: str) -> list[dict]:
        """One query for the sessions, one for the QC already sent."""
        now = self.clock()
        with self._store() as store:
            studies = [(_make(Study, row), row["qc_until"]) for row in store.qc_sessions(dataset, now)]
            reviews = self._reviews(store, {s.study_uid: s.id for s, _ in studies})
            return [{"id": s.id, "when": _when(s.study_date, s.study_time), "patient_id": self._patient_id(store, s),
                     "days_left": qc.days_left(until, now), "reviews": reviews.get(s.study_uid, [])}
                    for s, until in studies]

    def _reviews(self, store: Store, sessions: dict[str, int]) -> dict[str, list[dict]]:
        """QC sent for these sessions (StudyInstanceUID: id), by StudyInstanceUID: those filed, then those still in
        the inbox."""
        out: dict[str, list[dict]] = {}
        at = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))  # noqa: E731
        uid_of = {i: u for u, i in sessions.items()}
        for r in store.qc_reviews(*sessions.values()):
            out.setdefault(uid_of[r["study_id"]], []).append(
                {"form": r["form"], "reviewer": r["reviewer"], "series": r["series_uid"], "at": at(r["submitted_at"])})
        for body in qc.in_inbox(self.inbox):
            uid = body.get("study_instance_uid")
            if uid in sessions and isinstance(body.get("submitted_at"), (int, float)):
                out.setdefault(uid, []).append({"form": str(body.get("form")), "reviewer": str(body.get("reviewer")),
                                                "series": body.get("series_uid"), "at": at(body["submitted_at"])})
        return out

    def _series(self, store: Store, study) -> list[dict]:
        """The session's kept series, in the order of the exam, each with its kept images in slice order."""
        live = self._live(store, study.id, self.clock())
        kept: dict[str, list[str]] = {}
        for r in live:
            kept.setdefault(r["series_uid"] or "", []).append(r["orthanc_instance_id"])
        files: dict[str, list] = {}
        for f in store.files(study.id, kind="dicom"):
            files.setdefault(f.series_uid or "", []).append(f)
        out = []
        for uid, ids in kept.items():
            fs = files.get(uid, [])
            started = min((f.acquisition_time for f in fs if f.acquisition_time), default="")
            first = min((f.id for f in fs), default=0)
            number = next((f.series_number.strip() for f in fs if f.series_number), "")
            description = next((f.series_description for f in fs if f.series_description), "")
            out.append(((started, first), {"uid": uid, "number": number, "description": description,
                                           "label": _NOT_DIAGNOSTIC.sub("", description), "ids": ids,
                                           "time": started[11:16] if len(started) >= 16 else ""}))
        return [s for _, s in sorted(out, key=lambda x: x[0])]

    def session(self, dataset: str, study_id: object) -> dict:
        with self._store() as store:
            study = self._study(store, dataset, study_id)
            series = self._series(store, study)
            reviews = self._reviews(store, {study.study_uid: study.id}).get(study.study_uid, [])
            patient_id = self._patient_id(store, study)
            until = self._live(store, study.id, self.clock())[0]["until"]
        orthanc = self.orthanc()
        shown = []
        for s in series:
            slices, window, bits, normal, positions = self._slices(orthanc, s["ids"])
            shown.append({"uid": s["uid"], "number": s["number"], "label": s["label"], "time": s["time"],
                          "slices": slices, "window": window, "bits": bits, "normal": normal,
                          "positions": positions})
        return {"id": study.id, "when": _when(study.study_date, study.study_time), "patient_id": patient_id,
                "days_left": qc.days_left(until, self.clock()), "series": shown, "reviews": reviews}
    @staticmethod
    def _slices(orthanc: OrthancClient, ids: list[str]) -> tuple[list[list], dict, int, list | None, list | None]:
        """Frames in slice order (Orthanc's), only of kept images, the series' default window, its bits (for the
        page's automatic contrast), and for linked scrolling the direction the slices face and each one's position
        along it (None where not known)."""
        kept = set(ids)
        frames: list[list] = []
        parent = None
        try:
            parent = orthanc.get_json(f"/instances/{quote_path(ids[0])}")["ParentSeries"]
            ordered = orthanc.get_json(f"/series/{quote_path(parent)}/ordered-slices")
            for path in ordered.get("Slices") or ordered.get("Dicom") or []:
                parts = str(path).strip("/").split("/")
                if len(parts) == 4 and parts[0] == "instances" and parts[1] in kept and parts[3].isdigit():
                    frames.append([parts[1], int(parts[3])])
        except (OrthancError, KeyError, TypeError, ValueError):
            frames = []
        tags: dict = {}
        try:
            tags = orthanc.instance_tags(ids[0])
        except OrthancError:
            pass
        if {f[0] for f in frames} != kept:
            # No slice order from Orthanc: the order they arrived, every frame of each (the Swoop sends a series
            # as one multi-frame image).
            count = int(_number(tags.get("NumberOfFrames")) or 1) if len(ids) == 1 else 1
            frames = [[i, n] for i in ids for n in range(min(count, 4096))]
        normal, positions = _geometry(orthanc, parent, frames, tags)
        return frames, _window(tags), int(_number(tags.get("BitsStored")) or 12), normal, positions

    def frame(self, dataset: str, instance: str, frame: str, wc: str | None, ww: str | None) -> bytes:
        if not _ORTHANC_ID.fullmatch(instance or "") or not (frame or "").isdigit() or int(frame) > 4096:
            raise Refused(404, "No such image.")
        with self._store() as store:
            row = store.qc_copy(instance)
            if row is None or row["until"] <= self.clock():
                raise Refused(404, "No such image.")
            self._study(store, dataset, row["study_id"])
        window = {}
        if wc is not None and ww is not None:
            try:
                window = {"window_center": float(wc), "window_width": max(1.0, float(ww))}
            except ValueError:
                raise Refused(400, "Bad window.") from None
            if not all(abs(v) < 1e7 for v in window.values()):
                raise Refused(400, "Bad window.")
        try:
            return self.orthanc().rendered(instance, int(frame), **window)
        except OrthancNotFound:
            raise Refused(404, "No such image.") from None

    def form(self, dataset: str) -> dict:
        d = self.datasets[dataset]
        components, _ = qc.read_form(d.form, self.forms_dir)
        return {"name": d.form, "level": d.level, "components": [_public(c) for c in components],
                "reviewers": [r.name for r in self.reviewers.get(dataset, [])]}

    def report(self, dataset: str) -> bytes:
        """Every QC form sent for this dataset, one line each, as the form parser's table."""
        with self._store() as store:
            bodies = [json.loads(b) for b in store.qc_report(dataset)]
        return qccsv.table(bodies).encode()

    def submit(self, dataset: str, body: object) -> dict:
        """Check a finished form, and leave it in the inbox for Hyperwheel to file (it checks it again)."""
        if not isinstance(body, dict):
            raise Refused(400, "Send the form from the QC page.")
        reviewer = " ".join(str(body.get("reviewer") or "").split())
        listed = self.reviewers.get(dataset, [])
        email = None
        if listed:  # the data manager's list: one of its names, with its email
            match = next((r for r in listed if r.name == reviewer), None)
            if match is None:
                raise Refused(400, "Please choose your name from the list.")
            email = match.email
        elif not reviewer or len(reviewer) > qc.MAX_REVIEWER or not reviewer.isprintable():
            raise Refused(400, f"Please type your name (at most {qc.MAX_REVIEWER} characters).")
        d = self.datasets[dataset]
        try:
            components, _ = qc.read_form(d.form, self.forms_dir)
            answers = qc.clean_answers(components, body.get("answers"))
        except qc.FormError as e:
            raise Refused(400, str(e)) from None
        with self._store() as store:
            study = self._study(store, dataset, body.get("session"))
            series_uid = None
            if d.level == "series":
                uid = body.get("series")
                if not (isinstance(uid, str) and is_uid(uid) and uid in {s["uid"] for s in self._series(store, study)}):
                    raise Refused(400, "Pick the series this form is about.")
                series_uid = uid
            elif body.get("series") is not None:
                raise Refused(400, "This dataset's form is one per session.")
            try:
                qc.to_inbox(self.inbox, project=dataset, study_uid=study.study_uid, form=d.form,
                            series_uid=series_uid, reviewer=reviewer, answers=answers, submitted_at=self.clock(),
                            reviewer_email=email)
            except OSError as e:
                log.error("QC page: a form for %s couldn't be saved in the inbox (%s)", dataset, e)
                raise Refused(503, NOT_SAVED) from None
            return {"reviews": self._reviews(store, {study.study_uid: study.id}).get(study.study_uid, []),
                    "sent_at": time.strftime("%H:%M", time.localtime(self.clock()))}

    # ---- the requests ----------------------------------------------------------------------------------------

    def handler(self) -> type[BaseHandler]:
        page = self

        class Handler(BaseHandler):
            def _route(self):
                try:
                    page.handle(self)
                except Exception:  # noqa: BLE001 - the page says so, and the reviewer's answers stay in the form
                    log.exception("QC page: %s %s failed", self.command, urlsplit(self.path).path)
                    self.close_connection = True
                    _json(self, 503, {"message": "The Pi couldn't do that just now. Try again in a minute."})

            do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _route

        return Handler

    def handle(self, h) -> None:
        url = urlsplit(h.path)
        path = url.path
        if not h.path.startswith("/"):
            h._drain()
            return h._send(400, b"Bad request")
        if path == "/":
            h._drain()
            return h._send(303, b"", extra={"Location": ROOT + "/"})
        if path in (ROOT, ROOT + "/sign-in") and h.command == "GET":
            h._drain()
            if self.sessions.account(h.cookie(COOKIE)) and path == ROOT:
                return h._send(303, b"", extra={"Location": ROOT + "/"})
            return self._sign_in_page(h, 200)
        if path == ROOT + "/sign-in" and h.command == "POST":
            return self._sign_in(h)
        if path == ROOT + "/sign-out":
            h._drain()
            self.sessions.end(h.cookie(COOKIE))
            return h._send(303, b"", extra={"Location": ROOT + "/sign-in", "Set-Cookie": _set_cookie("", 0)})
        dataset = self.sessions.account(h.cookie(COOKIE))
        if dataset is None or dataset not in self.datasets:
            h._drain()
            if h.command == "GET" and not path.startswith(ROOT + "/api/"):
                return h._send(303, b"", extra={"Location": ROOT + "/sign-in"})
            return _json(h, 401, {"message": "Sign in again."})
        query = parse_qs(url.query)
        try:
            if path == ROOT + "/" and h.command == "GET":
                h._drain()
                # Which sign-in this is (not the cookie itself): the page forgets a reviewer's name with it.
                signin = hashlib.sha256((h.cookie(COOKIE) or "").encode()).hexdigest()[:16]
                page = APP_PAGE.replace("{dataset}", html.escape(self.label(dataset))).replace("{signin}", signin)
                return h._send(200, page.encode(), "text/html; charset=utf-8", {"Content-Security-Policy": CSP})
            if path == ROOT + "/app.js" and h.command == "GET":
                h._drain()
                return h._send(200, APP_JS.encode(), "text/javascript; charset=utf-8")
            if path.startswith(ROOT + "/examples/") and h.command == "GET":
                h._drain()
                found = EXAMPLE_FILES.get(path.removeprefix(ROOT + "/examples/"))
                if found is None:
                    return _json(h, 404, {"message": "Not found."})
                return h._send(200, found.read_bytes(), "image/png" if found.suffix == ".png" else "image/jpeg")
            if path == ROOT + "/api/sessions" and h.command == "GET":
                h._drain()
                return _json(h, 200, {"dataset": self.label(dataset), "sessions": self.sessions_of(dataset)})
            if path == ROOT + "/api/session" and h.command == "GET":
                h._drain()
                raw = query.get("id", [""])[0]
                return _json(h, 200, self.session(dataset, int(raw) if raw.isdigit() else None))
            if path == ROOT + "/api/form" and h.command == "GET":
                h._drain()
                return _json(h, 200, self.form(dataset))
            if path == ROOT + "/api/report" and h.command == "GET":
                h._drain()
                name = f"qc-report_{self.label(dataset)}_{time.strftime('%Y-%m-%d', time.localtime(self.clock()))}.csv"
                name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
                return h._send(200, self.report(dataset), "text/csv; charset=utf-8",
                               {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
            if path == ROOT + "/api/frame" and h.command == "GET":
                h._drain()
                one = lambda k: query.get(k, [None])[0]  # noqa: E731
                png = self.frame(dataset, one("i") or "", one("f") or "0", one("wc"), one("ww"))
                return h._send(200, png, "image/png")
            if path == ROOT + "/api/submit" and h.command == "POST":
                return self._submit(h, dataset)
            h._drain()
            return _json(h, 404, {"message": "Not found."})
        except Refused as e:
            return _json(h, e.status, {"message": str(e)})
        except qc.FormError as e:
            log.error("QC page: the form for %s can't be used (%s)", dataset, e)
            return _json(h, 500, {"message": "This dataset's QC form can't be used. Tell your Hyperwheel admin."})
        except OrthancError:
            return _json(h, 502, {"message": "Orthanc isn't answering. Try again in a minute."})

    def _submit(self, h, dataset: str) -> None:
        if not same_origin(h.headers.get("Origin"), h.headers.get("Host")):
            h._drain()
            return _json(h, 403, {"message": "Send the form from the QC page."})
        if h.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            h._drain()
            return _json(h, 400, {"message": "Send the form from the QC page."})
        try:
            length = int(h.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= MAX_SUBMIT:
            h.close_connection = True
            return _json(h, 413, {"message": "The form is too long."})
        try:
            body = json.loads(h.rfile.read(length))
        except ValueError:
            return _json(h, 400, {"message": "Send the form from the QC page."})
        result = self.submit(dataset, body)
        log.info("QC page: a %s form sent for %s from %s", self.datasets[dataset].form, dataset, h.client_address[0])
        return _json(h, 200, result)

    def _sign_in_page(self, h, status: int, message: str = "") -> None:
        body = SIGN_IN_PAGE.replace("{message}", html.escape(message))
        h._send(status, body.encode(), "text/html; charset=utf-8",
                {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                            "frame-ancestors 'none'"})

    def _sign_in(self, h) -> None:
        if h.headers.get("Content-Type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
            h._drain()
            return self._sign_in_page(h, 400, "Please sign in on this page.")
        form = parse_qs(h._drain().decode(errors="replace"))
        password = form.get("password", [""])[0]
        address = h.client_address[0]
        result, wait, dataset = self.gate.attempt(address, lambda: self.dataset_of(password), "the QC page")
        del password, form
        if result == "ok":
            token = self.sessions.start(dataset)
            log.info("QC page: a reviewer signed in for %s from %s.", dataset, address)
            return h._send(303, b"", extra={"Location": ROOT + "/", "Set-Cookie": _set_cookie(token, 8 * 3600)})
        if result == "busy":
            return self._sign_in_page(h, 503, "The Pi is busy checking another sign-in. Try again in a moment.")
        seconds = max(1, round(wait))
        why = "That isn't a QC password on this Pi." if result == "wrong" else "Too many tries."
        return self._sign_in_page(h, 401 if result == "wrong" else 429,
                                  f"{why} Wait {seconds} second{'s' if seconds != 1 else ''} before you try again.")


def _set_cookie(token: str, max_age: int) -> str:
    return f"{COOKIE}={token}; Max-Age={max_age}; Path=/qc; HttpOnly; Secure; SameSite=Strict"


def _json(h, status: int, body: object) -> None:
    h._send(status, json.dumps(body).encode(), "application/json")


def _when(date: str | None, time_: str | None) -> str:
    d, t = date or "", (time_ or "")[:6]
    if len(d) == 8 and d.isdigit():
        out = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        if len(t) >= 4 and t[:4].isdigit():
            out += f" {t[:2]}:{t[2:4]}"
        return out
    return "date not known"


def _number(value: object) -> float | None:
    """The first value of a DICOM number, which may be several ("40\\80")."""
    try:
        return float(str(value).split("\\")[0])
    except (TypeError, ValueError):
        return None


def _vector(value: object, n: int) -> list[float] | None:
    """A DICOM multi-value number ("1\\0\\0") as n floats, or None."""
    try:
        parts = [float(x) for x in (value if isinstance(value, list) else str(value).split("\\"))]
    except (TypeError, ValueError):
        return None
    return parts if len(parts) == n and all(math.isfinite(x) for x in parts) else None


def _first(tags: dict, group: str, sequence: str, tag: str, index: int = 0) -> object:
    """``tag`` in an Enhanced MR functional group (the Swoop's): group[index].sequence[0].tag."""
    try:
        return tags[group][index][sequence][0][tag]
    except (KeyError, IndexError, TypeError):
        return None


def _geometry(orthanc, parent: str | None, frames: list[list], tags: dict) -> tuple[list | None, list | None]:
    """The direction the slices face (unit vector, from ImageOrientationPatient) and each slice's position along
    it (from ImagePositionPatient), for linked scrolling. Never fails: None where it isn't known."""
    orientation = (_vector(tags.get("ImageOrientationPatient"), 6)
                   or _vector(_first(tags, "SharedFunctionalGroupsSequence", "PlaneOrientationSequence",
                                     "ImageOrientationPatient"), 6)
                   or _vector(_first(tags, "PerFrameFunctionalGroupsSequence", "PlaneOrientationSequence",
                                     "ImageOrientationPatient"), 6))
    by_instance: dict[str, list[float] | None] = {}
    if len({f[0] for f in frames}) > 1 and parent is not None:  # one image per slice: Orthanc's main tags have it
        try:
            for item in orthanc.get_json(f"/series/{quote_path(parent)}/instances"):
                main = item.get("MainDicomTags", {}) if isinstance(item, dict) else {}
                by_instance[item.get("ID")] = _vector(main.get("ImagePositionPatient"), 3)
                orientation = orientation or _vector(main.get("ImageOrientationPatient"), 6)
        except (OrthancError, AttributeError, TypeError, ValueError):
            pass
    if orientation is None:
        return None, None
    row, col = orientation[:3], orientation[3:]
    normal = [row[1] * col[2] - row[2] * col[1], row[2] * col[0] - row[0] * col[2], row[0] * col[1] - row[1] * col[0]]
    length = math.sqrt(sum(x * x for x in normal))
    if length < 0.5:
        return None, None
    normal = [round(x / length, 4) for x in normal]
    positions: list[float | None] = []
    for instance, frame in frames:
        where = by_instance.get(instance) if by_instance else (
            _vector(_first(tags, "PerFrameFunctionalGroupsSequence", "PlanePositionSequence", "ImagePositionPatient",
                           frame), 3)
            or (_vector(tags.get("ImagePositionPatient"), 3) if len(frames) == 1 else None))
        positions.append(round(sum(a * b for a, b in zip(where, normal)), 3) if where else None)
    return normal, positions if any(p is not None for p in positions) else None


def _window(tags: dict) -> dict:
    """The series' default window: its own (top level, or for Enhanced MR, as the Swoop sends, in its shared or first
    per-frame functional group), else from its pixel range, else from its bits."""
    places = [tags]
    for group in ("SharedFunctionalGroupsSequence", "PerFrameFunctionalGroupsSequence"):
        for item in (tags.get(group) or [])[:1]:
            if isinstance(item, dict):
                places += [voi for voi in (item.get("FrameVOILUTSequence") or [])[:1] if isinstance(voi, dict)]
    for place in places:
        wc, ww = _number(place.get("WindowCenter")), _number(place.get("WindowWidth"))
        if wc is not None and ww is not None and ww > 0:
            return {"center": wc, "width": ww}
    low, high = _number(tags.get("SmallestImagePixelValue")), _number(tags.get("LargestImagePixelValue"))
    if low is not None and high is not None and high > low:
        return {"center": (low + high) / 2, "width": high - low}
    bits = _number(tags.get("BitsStored")) or 12
    return {"center": 2 ** (bits - 1), "width": 2 ** bits}


def _local(url: str) -> str:
    """A picture of the form's (by its file name) that the release ships: from the Pi itself, shown over the viewer."""
    name = url.rsplit("/", 1)[-1]
    return f"{ROOT}/examples/{name}" if url.startswith(EXAMPLE_SOURCE) and name in EXAMPLE_FILES else url


def _public(c: dict) -> dict:
    """What the page needs of a question. Instruction links only when they're https."""
    out = {k: c[k] for k in ("key", "label", "type") if k in c}
    out["required"] = qc.required(c)
    if isinstance(c.get("conditional"), dict) and "json" in c["conditional"]:
        out["condition"] = c["conditional"]["json"]
    values = []
    for v in c.get("values") or []:
        one = {"value": v["value"], "label": str(v.get("label") or v["value"])}
        if isinstance(v.get("directive"), str):
            one["directive"] = v["directive"]
        instruction = v.get("instruction")
        if isinstance(instruction, dict):
            links = [_local(u) for u in instruction.get("images") or [] if isinstance(u, str) and u.startswith("https://")]
            if links:
                one["links"] = {"label": str(instruction.get("label") or "Example"), "urls": links}
        values.append(one)
    if values:
        out["values"] = values
    return out


def main(args: list[str]) -> int:
    if args == ["--available"]:
        return 0  # for the unit's ExecCondition: this release has the QC page
    if args:
        print("Usage: hyperwheel qc-page")
        return 2
    from .config import ConfigError, load_routing, load_site
    from .installer import VIEWER_CERT, VIEWER_KEY
    from .keys import KeyProblem, read_secret_json
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    where = Path(credentials) if credentials else None
    try:
        context = tls_context(Path(VIEWER_CERT), where / "viewer-key" if where else Path(VIEWER_KEY))
        login = read_secret_json("orthanc", where / "orthanc" if where else Path("/etc/hyperwheel/orthanc.json"))
    except (OSError, ssl.SSLError, KeyProblem) as e:
        log.error("QC page: can't start (%s).", e)
        return 1
    datasets = qc.load_settings()
    try:
        site = load_site(Path("/etc/hyperwheel/site.toml"))
        routing = load_routing(Path("/etc/hyperwheel/routing.toml"), grip=site.grip, test_mode=site.test_mode)
    except (ConfigError, OSError) as e:
        log.info("QC page: this Pi isn't set up yet (%s), so no dataset has QC.", e)
        site, routing, datasets = SiteConfig(site="", staging_dir=Path("/nonexistent"),
                                             state_db=Path("/nonexistent"), keys_dir=Path("/nonexistent")), \
            Routing(projects={}), {}

    def orthanc() -> OrthancClient:  # one per request: the service answers several at once
        return OrthancClient(site.orthanc.url, auth=(login["username"], login["password"]),
                             timeout_s=site.orthanc.timeout_s)

    hashes = read_hashes(where / "qc-passwords" if where else qc.PASSWORDS)
    reviewers = qc.load_reviewers(where / "qc-reviewers" if where else qc.REVIEWERS)
    page = QcPage(site=site, routing=routing, datasets=datasets, hashes=hashes, orthanc=orthanc, reviewers=reviewers,
                  gate=Gate(failures=SharedFailures(SHARED_FAILURES)))
    servers = [make_server(page, address, PORT, context) for address in ADDRESSES]
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    if datasets:
        log.info("QC page: at https://%s:%d/qc/ for %s.", ADDRESSES[-1], PORT, ", ".join(sorted(datasets)))
    else:
        log.info("QC page: running, with QC off on every dataset.")
    servers[0].serve_forever()
    return 0


CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; "
       "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")

SIGN_IN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in: QC</title>
<style>
  body { margin:0; padding:16px; background:#f2f2f7; color:#111;
         font: 17px/1.4 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  main { max-width: 420px; margin: 40px auto; background:#fff; border-radius:12px; padding:24px;
         box-shadow:0 1px 3px rgba(0,0,0,.06); }
  h1 { font-size:24px; margin:0 0 6px; }
  p { margin:0 0 14px; color:#6e6e73; }
  label { display:block; font-weight:600; margin:12px 0 4px; }
  input, select { width:100%; box-sizing:border-box; font-size:17px; padding:10px; border:1px solid #c7c7cc;
                  border-radius:8px; }
  button { margin-top:18px; font-size:17px; padding:10px 18px; border:0; border-radius:8px; background:#0066cc;
           color:#fff; }
  .message { color:#d70015; font-weight:600; }
  .research { font-size:14px; }
</style>
</head>
<body>
<main>
  <h1>QC</h1>
  <p class="research">For research quality review only. Not for diagnosis.</p>
  <p>Type your dataset's QC password. You see only that dataset's sessions.</p>
  <p class="message">{message}</p>
  <form method="post" action="/qc/sign-in">
    <label for="password">QC password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" autofocus>
    <button type="submit">Sign in</button>
  </form>
</main>
</body>
</html>
"""

APP_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QC: {dataset}</title>
<style>
  /* --strip: the height of the controls under each image, and of the form's bar with Send beside them. Two 44px
     slider rows with room between, lifted clear of the screen's bottom edge (on an iPad that edge is Safari's). */
  :root { --strip:124px; --edge:20px; --bg:#f5f5f7; --card:#fff; --text:#1d1d1f; --sub:#6e6e73; --line:#e5e5ea; --blue:#0071e3;
          --ok:#248a3d; --bad:#c9341f; --chip:#f2f2f4; }
  * { box-sizing:border-box; }
  html, body { height:100%; margin:0; }
  body { background:var(--bg); color:var(--text); overflow:hidden; display:grid; grid-template-rows:auto minmax(0,1fr);
         font:15px/1.4 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  button { font:inherit; color:inherit; }
  [hidden] { display:none !important; }

  header { display:flex; align-items:center; flex-wrap:wrap; gap:4px 14px; min-height:52px; padding:8px 20px;
           background:#fff; border-bottom:1px solid var(--line); }
  header .link { border:0; background:none; color:var(--blue); padding:6px 0; cursor:pointer; }
  header .title { font-weight:600; }
  header .meta { color:var(--sub); }
  header .research { font-size:12px; color:var(--sub); }
  header .end { margin-left:auto; display:flex; align-items:center; gap:14px; }
  header .days { font-size:13px; color:var(--sub); background:var(--chip); padding:4px 10px; border-radius:999px; }
  header form { margin:0; }

  #main { min-height:0; overflow:auto; }
  .muted { color:var(--sub); }
  .page { padding:16px 20px; max-width:800px; }
  .list { display:grid; gap:8px; }
  .card { background:var(--card); border-radius:12px; padding:12px 14px; border:1px solid var(--line); cursor:pointer; }
  .card:hover, .card:focus { border-color:var(--blue); outline:none; }
  .card .top { display:flex; flex-wrap:wrap; gap:4px 14px; font-weight:600; }
  .card .top span:last-child { margin-left:auto; font-weight:400; color:var(--sub); font-size:13px; }
  .card .sub { color:var(--sub); font-size:13px; margin-top:2px; }
  .bad { color:var(--bad); font-weight:600; }
  .listhead { display:flex; flex-wrap:wrap; align-items:center; gap:8px 16px; margin-bottom:10px; }
  .listhead p { margin:0; }
  .report { margin-left:auto; color:var(--blue); text-decoration:none; font-size:15px; }

  /* A session: series, viewer and form side by side, each scrolling on its own. The page itself never scrolls. */
  #main.session { overflow:hidden; display:grid; grid-template-columns:132px minmax(0,1fr) 420px; }
  .rail { overflow:auto; padding:12px 10px; border-right:1px solid var(--line); background:#fbfbfd; min-height:0; }
  .rail h2 { font-size:11px; letter-spacing:.06em; text-transform:uppercase; color:var(--sub); margin:4px 4px 10px;
             font-weight:600; }
  .series { display:flex; flex-direction:column; justify-content:flex-start; width:100%; border:0; background:none; padding:6px; border-radius:10px; text-align:left;
            cursor:pointer; }
  .series + .series { margin-top:6px; }
  .series .thumb { aspect-ratio:1; border-radius:8px; background:#111; overflow:hidden; outline:2px solid transparent;
                   outline-offset:-2px; }
  .series .thumb img { width:100%; height:100%; object-fit:contain; display:block; }
  .series .name { font-size:12px; margin-top:5px; line-height:1.25; overflow-wrap:anywhere; }
  .series .name b { display:block; }
  .series .n { color:var(--sub); font-size:11px; }
  .series.on .thumb { outline-color:var(--blue); }
  .series.on .name { color:var(--blue); }

  .viewer { background:#000; display:grid; grid-template-rows:auto minmax(0,1fr); min-height:0; min-width:0; }
  .tools { display:flex; align-items:center; gap:8px; padding:12px; justify-content:center; flex-wrap:wrap; }
  .seg { display:inline-flex; background:rgba(255,255,255,.12); border-radius:9px; padding:2px; }
  .seg button { border:0; background:none; color:#f5f5f7; padding:5px 12px; border-radius:7px; cursor:pointer;
                font-size:13px; }
  .seg button.on { background:rgba(255,255,255,.9); color:#1d1d1f; }
  .icon { border:0; background:rgba(255,255,255,.12); color:#f5f5f7; width:30px; height:30px; border-radius:8px;
          cursor:pointer; font-size:15px; }
  .pill { border:0; background:rgba(255,255,255,.12); color:#f5f5f7; padding:5px 12px; border-radius:999px;
          cursor:pointer; font-size:13px; }
  .pill.on { background:#f5f5f7; color:#1d1d1f; }
  .pill:disabled { opacity:.4; cursor:default; }
  .linknote { color:#a1a1a6; font-size:12px; }
  .gap { width:10px; }
  .views { display:grid; grid-template-columns:minmax(0,1fr); gap:2px; min-height:0; position:relative; }
  .views.two { grid-template-columns:minmax(0,1fr) minmax(0,1fr); }
  /* The controls under each image keep one height (slice slider, or the two level sliders), so side by side lines up. */
  .view { display:grid; grid-template-rows:minmax(0,1fr) var(--strip); min-height:0; min-width:0; }
  .screen { position:relative; overflow:hidden; touch-action:none; user-select:none; -webkit-user-select:none;
            outline:none; min-height:0; }
  .views.two .view.active .screen { box-shadow:inset 0 0 0 2px var(--blue); }
  .screen img { position:absolute; inset:0; width:100%; height:100%; object-fit:contain; transform-origin:center;
                pointer-events:none; -webkit-user-drag:none; }
  .ov { position:absolute; color:#d2d2d7; font-size:12px; font-variant-numeric:tabular-nums;
        text-shadow:0 1px 2px #000; pointer-events:none; }
  .ov.tl { top:4px; left:16px; } .ov.bl { bottom:6px; left:16px; } .ov.br { bottom:6px; right:16px; }
  .slider { padding:0 16px var(--edge); display:flex; align-items:center; }
  /* Sliders a finger can hold: a 44px tall touch area and a 28px handle. */
  .view input[type=range] { -webkit-appearance:none; appearance:none; width:100%; height:44px; margin:0;
                            background:transparent; }
  .view input[type=range]::-webkit-slider-runnable-track { height:4px; border-radius:2px; background:rgba(255,255,255,.35); }
  .view input[type=range]::-webkit-slider-thumb { -webkit-appearance:none; width:28px; height:28px; margin-top:-12px;
                                                 border-radius:50%; background:#f5f5f7; box-shadow:0 1px 4px rgba(0,0,0,.6); }
  .view input[type=range]::-moz-range-track { height:4px; border-radius:2px; background:rgba(255,255,255,.35); }
  .view input[type=range]::-moz-range-thumb { width:28px; height:28px; border:0; border-radius:50%; background:#f5f5f7; }
  /* Brightness and contrast, under the selected image while the Contrast tool is on (in the slice slider's place). */
  .levels { display:grid; grid-template-columns:auto minmax(0,1fr); align-items:center; align-content:center;
            gap:16px 12px; padding:0 16px var(--edge); color:#d2d2d7; font-size:13px; }
  /* An example picture from the form, over the viewer's top left corner (away from the form), under the series name. */
  .example { position:absolute; top:28px; left:8px; z-index:2; max-width:min(45%, 380px); max-height:calc(100% - 36px);
             display:flex; flex-direction:column; background:#1c1c1e; border:1px solid #48484a; border-radius:12px;
             box-shadow:0 4px 16px rgba(0,0,0,.6); overflow:hidden; }
  .example img { display:block; max-width:100%; min-height:0; object-fit:contain; }
  .example .close { align-self:flex-end; width:44px; height:44px; border:0; background:none; color:#f5f5f7;
                    font-size:18px; cursor:pointer; }
  .nothing { color:#d2d2d7; display:grid; place-items:center; padding:20px; text-align:center; }

  /* The form: its own scroll, with Send always in reach. */
  .form { display:grid; grid-template-rows:minmax(0,1fr) auto; min-height:0; background:var(--card);
          border-left:1px solid var(--line); }
  .scroll { overflow:auto; padding:18px 20px 8px; }
  .sent { background:#e9f6ec; color:var(--ok); border-radius:12px; padding:10px 12px; font-size:13px;
          margin-bottom:16px; }
  .sent b { font-weight:600; }
  .restored { background:#fff4d6; color:#6b4e00; border:1px solid #f0c75e; border-radius:12px; padding:10px 12px;
              font-size:14px; font-weight:600; margin:0 0 14px; }
  .already { font-size:12px; color:var(--sub); margin:0 0 14px; }
  .already ul { margin:2px 0 0; padding-left:16px; }
  label.f { display:block; font-weight:600; font-size:13px; margin:0 0 6px; }
  .t { width:100%; border:1px solid var(--line); border-radius:10px; padding:9px 12px; font:inherit; background:#fff; }
  textarea.t { min-height:80px; resize:vertical; }
  .note { background:var(--chip); border-radius:12px; padding:10px 12px; font-size:13px; color:#3a3a3c; margin:16px 0; }
  .target { font-size:13px; color:var(--sub); margin:10px 0 0; }
  .q { margin:14px 0; border-radius:10px; }
  .q .lab { font-size:14px; margin-bottom:7px; }
  .req { color:var(--bad); }
  .hint { font-size:12px; color:var(--sub); margin-top:6px; }
  .hint a { color:var(--blue); text-decoration:none; }
  .hint summary { color:var(--blue); cursor:pointer; }
  .hint details div { margin-top:4px; }
  .choice { display:flex; background:var(--chip); border-radius:10px; padding:2px; }
  .choice.stack { flex-direction:column; }
  .choice button { flex:1; border:0; background:none; padding:7px 6px; border-radius:8px; cursor:pointer; font-size:13px; }
  .choice.stack button { text-align:left; padding:8px 10px; }
  .choice button.on { background:#fff; box-shadow:0 1px 3px rgba(0,0,0,.12); font-weight:600; color:var(--blue); }
  .seq { border:1px solid var(--line); border-radius:14px; padding:12px 14px; margin:12px 0; }
  .seq.cur { border-color:var(--blue); box-shadow:0 0 0 3px rgba(0,113,227,.12); }
  .seq .head { display:flex; align-items:baseline; justify-content:space-between; gap:10px; }
  .seq h3 { font-size:15px; margin:0; }
  .seq .show { border:0; background:none; color:var(--blue); font-size:12px; cursor:pointer; padding:0; }
  .chips { display:flex; flex-wrap:wrap; gap:6px; }
  .chips button { border:1px solid var(--line); background:#fff; border-radius:999px; padding:5px 11px; font-size:12px;
                  cursor:pointer; text-align:left; }
  .chips button.on { background:#e8f1fc; border-color:var(--blue); color:var(--blue); font-weight:600; }
  .missing { box-shadow:0 0 0 2px #e0443e; padding:8px; margin-left:-8px; margin-right:-8px; }
  .missing .ask { color:var(--bad); font-size:12px; margin-top:6px; }
  .foot { border-top:1px solid var(--line); padding:12px 20px calc(12px + var(--edge)); min-height:var(--strip);
          display:flex; align-items:center; gap:12px; background:#fff; }
  .prog { flex:1; font-size:12px; color:var(--sub); }
  .prog.bad { color:var(--bad); font-weight:600; }
  .bar { height:4px; background:var(--line); border-radius:2px; margin-top:5px; overflow:hidden; }
  .bar div { height:100%; width:0; background:var(--blue); }
  .send { border:0; background:var(--blue); color:#fff; padding:10px 18px; border-radius:10px; font-weight:600;
          cursor:pointer; }
  .send:disabled { opacity:.5; }
  .failed { background:#fdecea; color:var(--bad); border-radius:12px; padding:10px 12px; font-size:13px;
            font-weight:600; margin-bottom:16px; }
  .lab .compare { border:0; background:none; color:var(--blue); font-size:12px; cursor:pointer; padding:0 0 0 8px; }

  /* An iPad held upright, and narrow windows: the series as a strip, then the viewer, then the form. */
  @media (max-width: 1000px), (orientation: portrait) and (max-width: 1100px) {
    #main.session { grid-template-columns:minmax(0,1fr); grid-template-rows:auto 44vh minmax(0,1fr); }
    .rail { display:flex; align-items:flex-start; gap:8px; overflow-x:auto; overflow-y:hidden; border-right:0;
            border-bottom:1px solid var(--line); padding:8px 12px; }
    .rail h2 { display:none; }
    .series { width:76px; flex:none; padding:4px; } .series + .series { margin-top:0; }
    .series .name { font-size:11px; }
    .series .name b { display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2; overflow:hidden; }
    .tools { padding:8px; }
    .form { border-left:0; border-top:1px solid var(--line); }
    /* Here the viewer isn't at the screen's bottom, so its controls need no lift. */
    .view { grid-template-rows:minmax(0,1fr) calc(var(--strip) - var(--edge)); }
    .slider, .levels { padding-bottom:0; }
    .foot { min-height:0; }
  }
  /* A phone: the example may cover more of the viewer. It stays inside the viewer, so never over Send. */
  @media (max-width: 600px) { .example { max-width:calc(100% - 16px); } }
</style>
</head>
<body data-signin="{signin}">
<header>
  <button id="back" class="link" hidden>&lsaquo; Sessions</button>
  <span class="title">{dataset}</span>
  <span class="research">For research quality review only. Not for diagnosis.</span>
  <span id="meta" class="meta"></span>
  <span class="end">
    <span id="days" class="days" hidden></span>
    <form method="post" action="/qc/sign-out"><button type="submit" class="link">Sign out</button></form>
  </span>
</header>
<main id="main"><p class="page muted">Loading ...</p></main>
<script src="/qc/app.js"></script>
</body>
</html>
"""

APP_JS = r""""use strict";
const $ = (tag, attrs, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'class') e.className = v; else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) e.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) if (kid !== null && kid !== undefined) e.append(kid);
  return e;
};
const main = document.getElementById('main');
const back = document.getElementById('back');
const meta = document.getElementById('meta');
const days = document.getElementById('days');
let form = null;
const daysLeft = n => n + (n === 1 ? ' day' : ' days') + ' left for QC';
// The reviewer's name is kept on this device for this sign-in only: the next reviewer on a shared iPad types theirs.
const signin = document.body.dataset.signin;
const remembered = () => {
  try { const r = JSON.parse(localStorage.getItem('qc-reviewer') || '{}'); return r.signin === signin ? r.name || '' : ''; }
  catch (e) { return ''; }
};
const remember = name => { try { localStorage.setItem('qc-reviewer', JSON.stringify({signin, name})); } catch (e) { /* private browsing */ } };
const forget = () => { try { localStorage.removeItem('qc-reviewer'); } catch (e) { /* private browsing */ } };
try { if (JSON.parse(localStorage.getItem('qc-reviewer') || '{}').signin !== signin) forget(); } catch (e) { forget(); }
// Answers typed when the sign-in runs out are kept on this device and put back after signing in again.
const draft = () => {  // for one hour at most: after that the next reviewer starts with an empty form
  try { const d = JSON.parse(localStorage.getItem('qc-draft') || 'null'); return d && Date.now() - d.at < 3600e3 ? d : null; }
  catch (e) { return null; }
};
const keepDraft = d => { try { localStorage.setItem('qc-draft', JSON.stringify(d)); } catch (e) { /* private browsing */ } };
const dropDraft = () => { try { localStorage.removeItem('qc-draft'); } catch (e) { /* private browsing */ } };
document.querySelector('header form').addEventListener('submit', () => { forget(); dropDraft(); });

async function api(path, options) {
  let r;
  try { r = await fetch('/qc/api/' + path, Object.assign({credentials: 'same-origin'}, options || {})); }
  catch (e) { throw new Error("The Pi didn't answer. Anything you typed is still here. Try again in a minute."); }
  if (r.status === 401) { if (current) current.keep(); forget(); location.href = '/qc/sign-in'; throw new Error('Sign in again.'); }
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(body.message || ('The Pi answered ' + r.status)), {status: r.status});
  return body;
}
const frameUrl = (slice, w) => '/qc/api/frame?i=' + encodeURIComponent(slice[0]) + '&f=' + slice[1] +
  '&wc=' + w.center.toFixed(2) + '&ww=' + w.width.toFixed(2);

// ---- the sessions ----
async function showSessions() {
  back.hidden = true; days.hidden = true; meta.textContent = '';
  main.className = ''; main.replaceChildren($('p', {class: 'page muted'}, 'Loading ...'));
  let data;
  try { data = await api('sessions'); } catch (e) { main.replaceChildren($('p', {class: 'page bad'}, e.message)); return; }
  const list = $('div', {class: 'list'});
  if (!data.sessions.length) list.append($('p', {class: 'muted'}, 'No sessions of this dataset are on the Pi for QC.'));
  for (const s of data.sessions) {
    const sent = s.reviews.length ? s.reviews.map(r => r.form + ' by ' + r.reviewer + ', ' + r.at).join(' · ')
                                  : 'No QC sent yet';
    list.append($('div', {class: 'card', tabindex: 0, onclick: () => openSession(s.id),
                          onkeydown: e => { if (e.key === 'Enter') openSession(s.id); }},
      $('div', {class: 'top'}, $('span', {}, s.when), $('span', {}, 'ID ' + (s.patient_id ?? 'not known')),
        $('span', {}, daysLeft(s.days_left))),
      $('div', {class: 'sub'}, sent)));
  }
  main.replaceChildren($('div', {class: 'page'},
    $('div', {class: 'listhead'},
      $('p', {class: 'muted'}, 'Sessions of the last 30 days. Pick one to review it.'),
      $('a', {class: 'report', href: '/qc/api/report', download: ''}, 'Download QC report (CSV)')),
    list));
}

const seriesName = s => (s.number ? 'Series ' + s.number + ' · ' : '') + (s.label || 'Series') + (s.time ? ' · ' + s.time : '');

// ---- one viewport ----
class View {
  constructor(session, onActive) {
    this.session = session; this.cache = new Map(); this.onActive = onActive;
    this.img = $('img', {alt: ''});
    this.title = $('div', {class: 'ov tl'}); this.pos = $('div', {class: 'ov bl'}); this.win = $('div', {class: 'ov br'});
    this.screen = $('div', {class: 'screen', tabindex: 0}, this.img, this.title, this.pos, this.win);
    this.slider = $('input', {type: 'range', min: 0, max: 0, value: 0, 'aria-label': 'Slice'});
    this.sliderBox = $('div', {class: 'slider'}, this.slider);
    // Brightness right: brighter (a lower level). Contrast right: more contrast (a narrower window).
    this.bright = $('input', {type: 'range', min: 0, max: 1000, value: 500, id: 'b' + (++View.made), 'aria-label': 'Brightness'});
    this.contrast = $('input', {type: 'range', min: 0, max: 1000, value: 500, id: 'c' + View.made, 'aria-label': 'Contrast'});
    this.levels = $('div', {class: 'levels', hidden: true},
      $('label', {for: this.bright.id}, 'Brightness'), this.bright,
      $('label', {for: this.contrast.id}, 'Contrast'), this.contrast);
    this.bright.addEventListener('input', () => this.setWindow(this.full() * (1 - this.bright.value / 1000), this.window.width));
    this.contrast.addEventListener('input', () => {
      const [wide, narrow] = this.widths();
      this.setWindow(this.window.center, wide * (narrow / wide) ** (this.contrast.value / 1000));
    });
    this.el = $('div', {class: 'view'}, this.screen, this.sliderBox, this.levels);
    this.slider.addEventListener('input', () => this.go(+this.slider.value));
    this.screen.addEventListener('wheel', e => this.wheel(e), {passive: false});
    this.screen.addEventListener('pointerdown', e => this.down(e));
    this.screen.addEventListener('pointermove', e => this.move(e));
    for (const t of ['pointerup', 'pointercancel', 'pointerleave']) this.screen.addEventListener(t, e => this.up(e));
    this.screen.addEventListener('focus', () => this.onActive(this));
    this.pointers = new Map();
    this.onMove = null; this.onPick = null;  // linked scrolling (side by side)
  }
  moved() { if (this.onMove) this.onMove(this, 'view'); }
  pick(i) {
    this.series = this.session.series[i]; this.index = i;
    this.window = Object.assign({}, this.series.window); this.base = Object.assign({}, this.series.window);
    this.zoom = 1; this.panX = 0; this.panY = 0;
    this.slider.max = Math.max(0, this.series.slices.length - 1);
    this.title.textContent = seriesName(this.series);
    this.clear(); this.go(Math.floor(this.series.slices.length / 2), true); this.preload();
    this.onActive(this);
    if (this.onPick) this.onPick(this);
  }
  clear() { for (const u of this.cache.values()) if (typeof u === 'string') URL.revokeObjectURL(u); this.cache.clear(); }
  // The sliders' range: the series' own pixel values once measured (a 16-bit series may only reach a few thousand),
  // until then what its bits allow.
  full() { return (this.series && (this.series.top || 2 ** (this.series.bits || 12))) || 4096; }
  widths() { return [2 * this.full(), this.full() / 256]; }  // the Contrast slider's ends: widest, narrowest
  showWindow() {
    this.win.textContent = 'W ' + Math.round(this.window.width) + ' · L ' + Math.round(this.window.center);
    const full = this.full(), clamp = v => Math.max(0, Math.min(1000, Math.round(v)));
    // The sliders follow the window (dragging on the image, Auto, Reset), except the one being moved.
    if (document.activeElement !== this.bright) this.bright.value = clamp(1000 * (1 - this.window.center / full));
    if (document.activeElement !== this.contrast) {
      const [wide, narrow] = this.widths();
      this.contrast.value = clamp(1000 * Math.log(wide / Math.max(1, this.window.width)) / Math.log(wide / narrow));
    }
  }
  showLevels(on) { this.levels.hidden = !on; this.sliderBox.hidden = on; if (on) this.measure(); }
  async histogram(center, width, slice = this.series.slices[this.slice]) {
    // A slice rendered with this window: how many pixels at each of the 256 shades, background left out.
    const r = await fetch(frameUrl(slice, {center, width}), {credentials: 'same-origin'});
    if (!r.ok) throw new Error('The Pi answered ' + r.status);  // never taken for a dark slice
    const bitmap = await createImageBitmap(await r.blob());
    const canvas = document.createElement('canvas');
    canvas.width = bitmap.width; canvas.height = bitmap.height;
    const ctx = canvas.getContext('2d'); ctx.drawImage(bitmap, 0, 0);
    const px = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    const counts = new Array(256).fill(0); let total = 0;
    for (let n = 0; n < px.length; n += 4) if (px[n] > 2) { counts[px[n]]++; total++; }
    if (total < 16) return null;
    return q => { let seen = 0; for (let v = 0; v < 256; v++) { seen += counts[v]; if (seen >= q * total) return v; } return 255; };
  }
  measure() {
    // Where the series' pixel values stop, once per series (Auto waits for it too).
    const series = this.series;
    if (!series || !series.slices.length || series.top) return Promise.resolve();
    if (!series.measuring) series.measuring = this.measureNow(series).finally(() => { series.measuring = null; });
    return series.measuring;
  }
  async measureNow(series) {
    // From its middle slice: over all its bits allow, then over the part where the values are. If nothing shows over
    // the whole range (a dark 16-bit series), it looks again over a range 16 times smaller. Not found (Orthanc not
    // answering): the bits' range, tried again later.
    const slice = series.slices[Math.floor(series.slices.length / 2)];
    let top = 2 ** (series.bits || 12), found = false;
    try {
      for (let pass = 0; pass < 6; pass++) {
        const at = await this.histogram(top / 2, top, slice);
        if (!at) {
          if (found || top / 16 < 64) break;
          top /= 16;
          continue;
        }
        found = true;
        const next = ((at(0.999) + 1) / 255) * top;
        if (next >= top * 0.98) break;
        top = next;
      }
    } catch (e) { found = false; }
    if (found) series.top = Math.max(1.25 * top, 16);  // a little above the brightest 0.1%, for the series' own window
    if (series === this.series) this.showWindow();
  }
  async load(n) {
    const key = frameUrl(this.series.slices[n], this.window);
    if (this.cache.has(key)) return this.cache.get(key);
    const p = fetch(key, {credentials: 'same-origin'}).then(r => r.ok ? r.blob() : Promise.reject())
      .then(b => { const u = URL.createObjectURL(b); this.cache.set(key, u); return u; })
      .catch(() => { this.cache.delete(key); return null; });
    this.cache.set(key, p);
    return p;
  }
  async go(n, quiet) {
    if (!this.series || !this.series.slices.length) return;
    this.slice = Math.max(0, Math.min(this.series.slices.length - 1, n));
    if (!quiet && this.onMove) this.onMove(this, 'slice');
    this.slider.value = this.slice;
    this.pos.textContent = 'Slice ' + (this.slice + 1) + ' / ' + this.series.slices.length;
    this.showWindow();
    const want = this.slice, u = await this.load(want);
    if (u && want === this.slice) { this.img.src = u; this.place(); }
  }
  async preload() {
    const order = [...this.series.slices.keys()].sort((a, b) => Math.abs(a - this.slice) - Math.abs(b - this.slice));
    const series = this.series, w = Object.assign({}, this.window);
    for (const n of order) {
      if (series !== this.series || w.center !== this.window.center || w.width !== this.window.width) return;
      await this.load(n);
    }
  }
  place() { this.img.style.transform = `translate(${this.panX}px, ${this.panY}px) scale(${this.zoom})`; }
  setWindow(center, width) {
    this.window = {center, width: Math.max(1, width)};
    clearTimeout(this.timer);
    this.timer = setTimeout(() => { this.clear(); this.go(this.slice, true); this.preload(); }, 120);
    this.showWindow();
  }
  async auto() {
    // From this slice's own pixels: rendered over the series' measured range (what its bits allow if that couldn't
    // be measured), then the 1st to 99th percentile of what isn't background. A slice brighter than that range is
    // read again over all its bits allow, so it's never clipped.
    const series = this.series, slice = this.slice;
    if (!series || !series.slices.length) return;
    await this.measure();
    if (series !== this.series || slice !== this.slice) return;  // moved on meanwhile: pressed again if wanted
    let full = this.full();
    let at = await this.histogram(full / 2, full).catch(() => null);
    if (at && at(0.99) >= 254 && full < 2 ** (series.bits || 12)) {
      full = 2 ** (series.bits || 12);
      at = await this.histogram(full / 2, full).catch(() => null);
    }
    if (!at || series !== this.series) return;
    const lo = (at(0.01) / 255) * full, hi = ((at(0.99) + 1) / 255) * full;
    this.setWindow((lo + hi) / 2, Math.max(hi - lo, full / 256));
  }
  zoomBy(k) { this.zoom = Math.max(1, Math.min(8, this.zoom * k)); this.place(); this.moved(); }
  reset() {
    this.zoom = 1; this.panX = 0; this.panY = 0; this.place(); this.moved();
    if (this.window.center !== this.base.center || this.window.width !== this.base.width) {
      this.window = Object.assign({}, this.base); this.clear(); this.go(this.slice, true); this.preload();
    }
  }
  wheel(e) {
    e.preventDefault();
    if (e.ctrlKey) { this.zoomBy(Math.exp(-e.deltaY / 200)); return; }
    this.acc = (this.acc || 0) + e.deltaY;
    while (Math.abs(this.acc) >= 40) { this.go(this.slice + Math.sign(this.acc)); this.acc -= 40 * Math.sign(this.acc); }
  }
  down(e) {
    this.screen.focus(); this.screen.setPointerCapture(e.pointerId);
    this.pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
    this.start = {x: e.clientX, y: e.clientY, slice: this.slice, window: Object.assign({}, this.window),
                  panX: this.panX, panY: this.panY, zoom: this.zoom, dist: this.spread()};
  }
  spread() {
    const p = [...this.pointers.values()];
    return p.length === 2 ? Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y) : 0;
  }
  move(e) {
    if (!this.pointers.has(e.pointerId) || !this.start || !this.series) return;
    this.pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
    if (this.pointers.size === 2) {
      if (!this.start.dist) { this.start.dist = this.spread(); this.start.zoom = this.zoom; }
      this.zoom = Math.max(1, Math.min(8, this.start.zoom * this.spread() / this.start.dist)); this.place(); this.moved();
      return;
    }
    const dx = e.clientX - this.start.x, dy = e.clientY - this.start.y;
    if (tool === 'contrast') {
      const w = this.start.window, k = Math.max(w.width, 1) / 300;
      this.setWindow(w.center - dy * k, w.width + dx * k);
    } else if (tool === 'move') {
      this.panX = this.start.panX + dx; this.panY = this.start.panY + dy; this.place(); this.moved();
    } else {
      this.go(this.start.slice + Math.round(dy / 12));
    }
  }
  up(e) { this.pointers.delete(e.pointerId); this.start = null; }
}

View.made = 0;
let tool = 'scroll';
let activeView = null;

// ---- the form ----
function logic(rule, data) {
  if (Array.isArray(rule)) return rule.map(r => logic(r, data));
  if (rule === null || typeof rule !== 'object') return rule;
  const op = Object.keys(rule)[0]; let args = rule[op]; if (!Array.isArray(args)) args = [args];
  if (op === 'var') return args.length && data[args[0]] !== undefined ? data[args[0]] : null;
  const v = args.map(a => logic(a, data));
  const truthy = x => Array.isArray(x) ? x.length > 0 : !!x;
  if (op === '==') return same(v[0], v[1]);
  if (op === '!=') return !same(v[0], v[1]);
  if (op === 'in') return Array.isArray(v[1]) ? v[1].some(x => same(x, v[0])) : (typeof v[0] === 'string' && typeof v[1] === 'string' && v[1].includes(v[0]));
  if (op === 'and') return v.every(truthy);
  return false;
}
// As qc.py: a "repeated?" question (repeat_<sequence>) is hidden when its sequence is answered Not acquired.
const NA = /not acquired/i;
function notAcquired(c, data) {
  if (!c.key.startsWith('repeat_')) return false;
  const q = form.components.find(x => x.key === 'quality_' + c.key.slice('repeat_'.length)) || {};
  return (q.values || []).some(v => v.value === data[q.key] && NA.test(v.label || ''));
}
function same(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
function visible(answers) {
  let shown = form.components;
  for (let n = 0; n <= form.components.length; n++) {
    const data = {};
    for (const c of shown) if (answers[c.key] !== undefined) data[c.key] = answers[c.key];
    const now = form.components.filter(c => (!c.condition || (x => Array.isArray(x) ? x.length > 0 : !!x)(logic(c.condition, data)))
                                            && !notAcquired(c, data));
    if (now.map(c => c.key).join() === shown.map(c => c.key).join()) return now;
    shown = now;
  }
  return shown;
}

// A sequence, from a question's key: quality_t2_axi, artifacts_t2_axi_repeat and so on are all t2_axi.
const sequenceOf = key => { const m = /(?:^|_)(t\d+w?)_(axi|cor|sag|tra)(?=_|$)/i.exec(key); return m ? [m[1], m[2]] : null; };
const nameIn = seq => new RegExp('\\b' + seq[0].replace(/w$/i, '') + 'w?\\s+' + seq[1] + '\\b\\s*', 'i');
const seriesFor = (seq, series) => series.map((s, i) => [s, i]).filter(([s]) =>
  new RegExp('\\b' + seq[0].replace(/w$/i, '') + 'w?\\b', 'i').test(s.label) && new RegExp('\\b' + seq[1] + '\\b', 'i').test(s.label)).map(([, i]) => i);

// An example picture the Pi has: a small panel over the viewer's corner, away from the form, so the reviewer can
// compare. The same link again, or its ✕, closes it. Another link replaces it. Others open in a new tab, as before.
let exampleHost = null, examplePanel = null;
function closeExample() { if (examplePanel) examplePanel.remove(); examplePanel = null; }
function showExample(url, alt) {
  const same = examplePanel && examplePanel.dataset.url === url;
  closeExample();
  if (same || !exampleHost) return;
  examplePanel = $('div', {class: 'example', 'data-url': url},
    $('button', {type: 'button', class: 'close', 'aria-label': 'Close the example', onclick: closeExample}, '✕'),
    $('img', {src: url, alt: 'Example: ' + alt}));
  exampleHost.append(examplePanel);
}
function exampleLink(url, label, alt) {
  if (!url.startsWith('/qc/examples/') || !exampleHost)
    return $('a', {href: url, target: '_blank', rel: 'noopener noreferrer'}, label + ' ↗');
  return $('a', {href: url, onclick: e => { e.preventDefault(); showExample(url, alt); }}, label);
}

function hints(c) {
  const withHint = (c.values || []).filter(v => v.directive || v.links);
  if (!withHint.length) return null;
  const line = v => [v.directive ? v.directive + ' ' : '',
    v.links ? v.links.urls.map(u => [exampleLink(u, v.links.label, v.label), ' ']) : []];
  if (withHint.length === 1 && c.type === 'radio') return $('div', {class: 'hint'}, line(withHint[0]));
  return $('div', {class: 'hint'}, $('details', {}, $('summary', {}, 'What these mean'),
    withHint.map(v => $('div', {}, $('b', {}, v.label + ': '), line(v)))));
}

function buildForm(session, views, viewer, sent, restored) {
  const answers = Object.assign({}, restored);
  // "Was the ... sequence repeated?" from the series the Pi has (as First and Repeat side by side), only when every
  // matched series has the very same name: one is No, two or more is Yes. Otherwise blank. Still editable.
  for (const c of form.components) {
    const seq = c.type === 'radio' && c.key.startsWith('repeat_') && sequenceOf(c.key);
    if (!seq || answers[c.key] !== undefined) continue;
    const matched = seriesFor(seq, session.series).map(i => session.series[i].label);
    const runs = new Set(matched).size === 1 ? matched.length : 0;
    const yes = (c.values || []).find(v => /^\s*yes\s*$/i.test(v.label)), no = (c.values || []).find(v => /^\s*no\s*$/i.test(v.label));
    const v = runs > 1 ? yes : runs === 1 ? no : null;
    if (v) answers[c.key] = v.value;
  }
  const rows = new Map(), cards = [], texts = new Map(), fills = new Map();
  // The data manager's list of this dataset's reviewers, or (none yet) the name typed in.
  const listed = form.reviewers || [];
  const reviewer = listed.length
    ? $('select', {id: 'reviewer', class: 't'}, $('option', {value: ''}, 'Choose your name'),
        listed.map(n => $('option', {value: n}, n)))
    : $('input', {type: 'text', id: 'reviewer', class: 't', maxlength: 80, autocomplete: 'name'});
  const before = remembered();
  reviewer.value = !listed.length || listed.includes(before) ? before : '';
  const nameRow = $('div', {class: 'q'}, $('label', {class: 'f', for: 'reviewer'}, 'Your name ', $('span', {class: 'req'}, '*')), reviewer);
  const target = $('div', {class: 'target'});
  const scroll = $('div', {class: 'scroll'});
  const failed = $('div', {class: 'failed', role: 'alert', hidden: true});
  scroll.append(failed);
  if (sent) scroll.append($('div', {class: 'sent'}, '✓ ', $('b', {}, 'Sent by ' + sent.name + ' at ' + sent.at + '.'),
                                    ' It goes to GRIP with this session. You can send another.'));
  if (restored && Object.keys(restored).length) scroll.append($('div', {class: 'restored', role: 'status'},
    reviewer.value ? 'Your answers are back. Check them, then press Send to GRIP.'
                   : 'Your answers are back. Choose your name, check them, then press Send to GRIP.'));
  if (session.reviews.length) scroll.append($('div', {class: 'already'}, 'QC sent for this session:',
    $('ul', {}, session.reviews.map(r => $('li', {}, r.form + ' by ' + r.reviewer + ', ' + r.at +
      (r.series ? ' (series ' + ((session.series.find(s => s.uid === r.series) || {}).number || '?') + ')' : ''))))));
  scroll.append(nameRow);
  if (form.level === 'series') scroll.append(target);
  const progress = $('span'), fill = $('div'), prog = $('div', {class: 'prog', 'aria-live': 'polite'}, progress, $('div', {class: 'bar'}, fill));
  const send = $('button', {type: 'button', class: 'send'}, 'Send to GRIP');
  const el = $('aside', {class: 'form', 'aria-label': 'QC form'}, scroll, $('div', {class: 'foot'}, prog, send));

  const answered = c => answers[c.key] !== undefined;
  let typed = !!restored;  // only answers the reviewer gave are kept, not the filled-in "repeated?" ones alone
  const set = (c, value) => { if (value === undefined) delete answers[c.key]; else answers[c.key] = value; typed = true; refresh(); };
  function input(c) {
    if (c.type === 'radio') {
      // A repeat was acquired, so its quality question has no Not acquired. Acquisition 1/2 read as First/Repeat.
      const values = (c.values || []).filter(v => !(/_repeat$/.test(c.key) && NA.test(v.label || '')));
      const shownLabel = v => /^\s*acquisition\s*1\s*\(first\)\s*$/i.test(v.label) ? 'First acquisition'
        : /^\s*acquisition\s*2\s*\(repeat\)\s*$/i.test(v.label) ? 'Repeat acquisition' : v.label;
      const long = values.some(v => v.label.length > 22) || values.reduce((n, v) => n + v.label.length, 0) > 44;
      const box = $('div', {class: 'choice' + (long ? ' stack' : ''), role: 'radiogroup'});
      const pick = value => { for (const b of box.children) { b.classList.toggle('on', b.dataset.value === value); b.setAttribute('aria-pressed', b.dataset.value === value); } };
      for (const v of values) box.append($('button', {type: 'button', 'aria-pressed': 'false', onclick: () => {
        pick(v.value); set(c, v.value); if (fills.has(c.key)) fills.get(c.key)(v.label);
      }, 'data-value': v.value}, shownLabel(v)));
      pick(answers[c.key]);
      return [box, hints(c)];
    }
    if (c.type === 'selectboxes') {
      const box = $('div', {class: 'chips', role: 'group'});
      const was = answers[c.key] || [];
      for (const v of c.values || []) box.append($('button', {type: 'button', 'aria-pressed': String(was.includes(v.value)),
                                                             class: was.includes(v.value) ? 'on' : '', 'data-value': v.value, onclick: e => {
        const b = e.currentTarget; b.classList.toggle('on'); b.setAttribute('aria-pressed', b.classList.contains('on'));
        const ticked = [...box.children].filter(x => x.classList.contains('on')).map(x => x.dataset.value);
        set(c, ticked.length ? ticked : undefined);
      }}, v.label));
      return [box, hints(c)];
    }
    const box = c.type === 'textarea' ? $('textarea', {class: 't', maxlength: 4000}) : $('input', {type: 'text', class: 't', maxlength: 4000});
    box.value = answers[c.key] || '';
    box.addEventListener('input', () => set(c, box.value.trim() ? box.value : undefined));
    texts.set(c.key, box);
    return [box];
  }
  const bySeq = new Map();
  for (const c of form.components) {
    const seq = c.type ? sequenceOf(c.key) : null;
    let card = seq ? bySeq.get(seq.join('_').toLowerCase()) : null;
    if (seq && !card) {
      const found = (form.components.find(x => sequenceOf(x.key) && sequenceOf(x.key).join('_').toLowerCase() === seq.join('_').toLowerCase()
                                               && nameIn(seq).test(x.label || '')) || {}).label;
      const heading = found ? nameIn(seq).exec(found)[0].trim() : (seq[0] + ' ' + seq[1]).toUpperCase();
      const matches = seriesFor(seq, session.series);
      let next = 0;
      const head = $('div', {class: 'head'}, $('h3', {}, heading),
        matches.length ? $('button', {type: 'button', class: 'show', onclick: () => {
          const i = matches[next % matches.length]; next++; viewer.show(i); }}, 'Show in viewer') : null);
      card = {seq, matches, el: $('div', {class: 'seq'}, head)};
      bySeq.set(seq.join('_').toLowerCase(), card); cards.push(card); scroll.append(card.el);
    }
    let row;
    if (!c.type) row = $('div', {class: 'note'}, c.label || '');
    else {
      // A "Which ... series is better quality?" question: both runs of the sequence, first on the left.
      const compare = card && card.matches.length > 1 && c.type === 'radio' && /^\s*which\b.*\bseries\b/i.test(c.label || '')
        ? $('button', {type: 'button', class: 'compare', onclick: () => viewer.compare(card.matches[0], card.matches[1])}, 'Compare side by side')
        : null;
      // Picking Acquisition 1 or 2 there fills in that run's series number, which the reviewer can still change.
      const number = compare && form.components.find(x => x.type === 'textfield' && /series_number/i.test(x.key) &&
                                                          (sequenceOf(x.key) || []).join('_').toLowerCase() === seq.join('_').toLowerCase());
      if (number) fills.set(c.key, label => {
        // From the option's wording, never its position: Acquisition 1 (first) or Acquisition 2 (repeat), else nothing.
        const first = /acquisition\s*1\b|\bfirst\b/i.test(label), repeat = /acquisition\s*2\b|\brepeat\b/i.test(label);
        if (first === repeat) return;
        const s = session.series[card.matches[first ? 0 : 1]], box = texts.get(number.key);
        if (s && s.number && box) { box.value = String(s.number); set(number, box.value); }
      });
      row = $('div', {class: 'q'}, $('div', {class: 'lab'}, c.label || c.key, c.required ? $('span', {class: 'req'}, ' *') : null, compare), input(c));
    }
    rows.set(c.key, row);
    (card ? card.el : scroll).append(row);
  }

  function refresh() {
    const shown = visible(answers);
    const keys = new Set(shown.map(c => c.key));
    for (const [k, row] of rows) row.hidden = !keys.has(k);
    for (const card of cards) card.el.hidden = ![...card.el.children].some(x => x.classList.contains('q') && !x.hidden);
    const needed = shown.filter(c => c.type && c.required);
    const done = needed.filter(answered).length + (reviewer.value.trim() ? 1 : 0), total = needed.length + 1;
    prog.className = 'prog';
    progress.textContent = done + ' of ' + total + ' answered';
    fill.style.width = (100 * done / total) + '%';
    for (const c of needed) if (answered(c)) unmark(rows.get(c.key));
    if (reviewer.value.trim()) unmark(nameRow);
  }
  function mark(row) {
    if (row.classList.contains('missing')) return;
    row.classList.add('missing');
    row.append($('div', {class: 'ask'}, row === nameRow ? (listed.length ? 'Please choose your name.' : 'Please type your name.')
                                                        : 'Please answer this one.'));
  }
  function unmark(row) { if (row.classList.contains('missing')) { row.classList.remove('missing'); row.querySelector('.ask')?.remove(); } }
  reviewer.addEventListener('input', refresh);
  reviewer.addEventListener('change', refresh);

  function seriesTarget() {
    if (form.level !== 'series') return null;
    const v = views.includes(activeView) ? activeView : views[0];  // the selected side
    const s = v && v.series;
    const side = views.length > 1 ? (v === views[0] ? ' (the left image)' : ' (the right image)') : '';
    target.textContent = s ? 'This form is about series ' + (s.number || '') + ': ' + s.label + side + '.' : 'Pick a series.';
    return s ? s.uid : null;
  }
  function keep() {
    if (!typed) return;
    keepDraft({session: session.id, series: seriesTarget(), answers, at: Date.now()});
  }
  function shownSeries(indexes) {
    for (const card of cards) card.el.classList.toggle('cur', card.matches.some(i => indexes.includes(i)));
    seriesTarget();
  }
  send.addEventListener('click', async () => {
    failed.hidden = true;
    const shown = new Set(visible(answers).map(c => c.key));
    const out = {};
    for (const k of shown) if (answers[k] !== undefined) out[k] = answers[k];
    const missing = [];
    if (!reviewer.value.trim()) missing.push(nameRow);
    for (const c of form.components) if (c.type && c.required && shown.has(c.key) && out[c.key] === undefined) missing.push(rows.get(c.key));
    if (missing.length) {
      missing.forEach(mark);
      missing[0].scrollIntoView({block: 'center', behavior: 'smooth'});
      prog.className = 'prog bad';
      progress.textContent = missing.length === 1 ? 'One answer is missing.' : missing.length + ' answers are missing.';
      return;
    }
    const name = reviewer.value.trim();
    send.disabled = true;
    try {
      const r = await api('submit', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session: session.id, series: seriesTarget(), reviewer: name, answers: out})});
      remember(name);
      session.reviews = r.reviews;
      const fresh = buildForm(session, views, viewer, {name, at: r.sent_at});
      el.replaceWith(fresh.el); current = fresh;
      fresh.shownSeries(views.map(v => v.index));
    } catch (err) {
      failed.textContent = err.message + (/still here/.test(err.message) ? '' : ' Your answers are still here.');
      failed.hidden = false; scroll.scrollTop = 0;
      refresh(); send.disabled = false;
    }
  });
  refresh();
  return {el, seriesTarget, shownSeries, keep};
}
let current = null;

async function openSession(id, restore) {
  main.className = ''; main.replaceChildren($('p', {class: 'page muted'}, 'Loading ...'));
  let session;
  try {
    [session, form] = await Promise.all([api('session?id=' + id), form ? Promise.resolve(form) : api('form')]);
  } catch (e) {
    if (restore && e.status === 404) dropDraft();  // the session is gone, not just out of reach for now
    back.hidden = false; main.replaceChildren($('p', {class: 'page bad'}, e.message)); return;
  }
  back.hidden = false;
  meta.textContent = session.when + ' · ID ' + (session.patient_id ?? 'not known');
  days.textContent = daysLeft(session.days_left); days.hidden = false;
  const views = [];
  let active = null;
  const rail = $('nav', {class: 'rail', 'aria-label': 'Series'}, $('h2', {}, 'Series'));
  const thumbs = session.series.map((s, i) => {
    const middle = s.slices[Math.floor(s.slices.length / 2)];
    const b = $('button', {type: 'button', class: 'series', onclick: () => (active || views[0]).pick(i)},
      $('div', {class: 'thumb'}, middle ? $('img', {src: frameUrl(middle, s.window), alt: '', loading: 'lazy'}) : null),
      $('div', {class: 'name'}, $('b', {}, s.number ? $('span', {class: 'n'}, s.number + ' ') : null, s.label || 'Series'),
        $('span', {class: 'n'}, s.slices.length + (s.slices.length === 1 ? ' slice' : ' slices'))));
    rail.append(b);
    return b;
  });
  // The runs of each sequence on the form (first, repeat): two runs side by side are labelled First and Repeat.
  const seqs = new Map();
  for (const c of form.components) { const q = c.type && sequenceOf(c.key); if (q) seqs.set(q.join('_').toLowerCase(), q); }
  const runs = [...seqs.values()].map(q => seriesFor(q, session.series)).filter(m => m.length > 1);
  const shown = () => {
    thumbs.forEach((b, i) => b.classList.toggle('on', !!active && active.index === i));
    for (const v of views) {
      if (!v.series) continue;
      const other = views.find(x => x !== v && x.series && x.index !== v.index);
      const of = other && runs.find(m => m.includes(v.index) && m.includes(other.index));
      const n = of ? of.indexOf(v.index) : -1;
      v.title.textContent = (n < 0 ? '' : n === 0 ? 'First · ' : n === 1 ? 'Repeat · ' : 'Repeat ' + n + ' · ') + seriesName(v.series);
    }
    if (current) current.shownSeries(views.map(v => v.index));
  };
  const setActive = v => { active = activeView = v; views.forEach(x => x.el.classList.toggle('active', x === v)); shown(); levels(); };
  // With the Contrast tool, the selected image shows Brightness and Contrast sliders in its slice slider's place.
  const levels = () => views.forEach(v => v.showLevels(tool === 'contrast' && v === (active || views[0])));
  // Linked scrolling: side by side, the other image follows the slice (by position in the body when both series
  // face the same way, else the same fraction through the stack), zoom and move. Contrast stays each side's own.
  const link = {on: true, offset: 0};
  const mode = () => {
    if (views.length < 2 || !views[0].series || !views[1].series) return null;
    const [a, b] = views.map(v => v.series);
    if (a.normal && b.normal) {
      const dot = a.normal[0] * b.normal[0] + a.normal[1] * b.normal[1] + a.normal[2] * b.normal[2];
      if (Math.abs(dot) < 0.99) return 'off';  // different planes, e.g. AXI and SAG
      if (a.positions && b.positions && [...a.positions, ...b.positions].every(p => p !== null)) return 'position';
    }
    return 'fraction';
  };
  const flip = () => {  // the right side's positions in the left side's direction
    const [a, b] = views.map(v => v.series);
    return a.normal[0] * b.normal[0] + a.normal[1] * b.normal[1] + a.normal[2] * b.normal[2] < 0 ? -1 : 1;
  };
  const at = (v, i, m) => m === 'position' ? v.series.positions[i] * (v === views[1] ? flip() : 1)
    : (v.series.slices.length > 1 ? i / (v.series.slices.length - 1) : 0);
  const nearest = (v, value, m) => {
    let best = 0;
    for (let j = 1; j < v.series.slices.length; j++) if (Math.abs(at(v, j, m) - value) < Math.abs(at(v, best, m) - value)) best = j;
    return best;
  };
  const follow = (src, what) => {
    const m = mode();
    if (!link.on || !m || m === 'off') return;
    const dst = views.find(v => v !== src);
    if (what === 'slice') {
      const j = nearest(dst, at(src, src.slice, m) + (src === views[0] ? link.offset : -link.offset), m);
      if (j !== dst.slice) dst.go(j, true);
    } else {
      dst.zoom = src.zoom; dst.panX = src.panX; dst.panY = src.panY; dst.place();
    }
  };
  const linkButton = $('button', {type: 'button', class: 'pill on', 'aria-pressed': 'true', hidden: true,
                                  title: 'Scroll, zoom and move both images together', onclick: () => {
    link.on = !link.on;
    const m = mode();
    if (link.on && m && m !== 'off') link.offset = at(views[1], views[1].slice, m) - at(views[0], views[0].slice, m);
    linkState();
  }}, 'Linked');
  const linkNote = $('span', {class: 'linknote', hidden: true}, 'Different planes, so each scrolls on its own.');
  const linkState = () => {
    const m = mode(), pair = views.length === 2;
    linkButton.hidden = !pair; linkNote.hidden = !(pair && m === 'off');
    linkButton.disabled = m === 'off';
    const on = link.on && m !== 'off';
    linkButton.classList.toggle('on', on); linkButton.setAttribute('aria-pressed', on);
  };
  const picked = v => {  // a new series on one side: no offset, and it follows the other side
    link.offset = 0; linkState();
    const other = views.find(x => x !== v && x.series);
    if (other) { follow(other, 'slice'); follow(other, 'view'); }
  };
  const makeView = () => { const v = new View(session, setActive); v.onMove = follow; v.onPick = picked; return v; };
  views.push(makeView());
  const box = $('div', {class: 'views'}, views[0].el);
  const autoButton = $('button', {type: 'button', class: 'pill', title: 'Set the contrast from this slice', hidden: tool !== 'contrast',
                                  onclick: () => (active || views[0]).auto()}, 'Auto');
  const seg = $('div', {class: 'seg', role: 'group', 'aria-label': 'Drag to'});
  for (const [k, label] of [['scroll', 'Scroll'], ['contrast', 'Contrast'], ['move', 'Move']])
    seg.append($('button', {type: 'button', class: k === tool ? 'on' : '', onclick: e => {
      tool = k; for (const b of seg.children) b.classList.toggle('on', b === e.currentTarget);
      autoButton.hidden = k !== 'contrast'; levels(); }}, label));
  const compare = $('button', {type: 'button', class: 'pill', onclick: () => {
    if (views.length === 1) {
      two(); views[1].pick(Math.min(views[0].index + 1, session.series.length - 1));
    } else {
      const v = views.pop(); v.clear(); v.el.remove(); box.classList.remove('two'); compare.classList.remove('on'); setActive(views[0]);
      linkState();
    }
  }}, 'Side by side');
  const tools = $('div', {class: 'tools'}, seg, autoButton, $('span', {class: 'gap'}),
    $('button', {type: 'button', class: 'icon', title: 'Zoom out', 'aria-label': 'Zoom out', onclick: () => (active || views[0]).zoomBy(1 / 1.25)}, '−'),
    $('button', {type: 'button', class: 'icon', title: 'Zoom in', 'aria-label': 'Zoom in', onclick: () => (active || views[0]).zoomBy(1.25)}, '+'),
    $('button', {type: 'button', class: 'pill', onclick: () => (active || views[0]).reset()}, 'Reset'),
    session.series.length > 1 ? [$('span', {class: 'gap'}), compare, linkButton, linkNote] : null);
  const viewer = $('section', {class: 'viewer', 'aria-label': 'Viewer'},
    session.series.length ? [tools, box] : $('div', {class: 'nothing'}, 'No images of this session are kept on the Pi any more.'));
  const two = () => {
    if (views.length === 2) return;
    const v = makeView(); views.push(v); box.append(v.el); box.classList.add('two'); compare.classList.add('on');
    link.on = true; link.offset = 0; linkState();
  };
  closeExample(); exampleHost = session.series.length ? box : null;
  const show = i => (active || views[0]).pick(i);
  const sideBySide = (first, repeat) => { two(); views[0].pick(first); views[1].pick(repeat); };
  current = buildForm(session, views, {show, compare: sideBySide}, null, restore && restore.answers);
  main.className = 'session';
  main.replaceChildren(rail, viewer, current.el);
  if (session.series.length) views[0].pick(Math.max(0, session.series.findIndex(s => restore && s.uid === restore.series)));
  if (restore) dropDraft();
}

document.addEventListener('keydown', e => {
  const focus = document.activeElement;
  if (['INPUT', 'TEXTAREA'].includes(focus.tagName) || focus.closest('.form')) return;  // keys in the form stay there
  const view = activeView;
  if (!view || !view.el.isConnected || !view.series) return;
  if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') { view.go(view.slice - 1); e.preventDefault(); }
  if (e.key === 'ArrowDown' || e.key === 'ArrowRight') { view.go(view.slice + 1); e.preventDefault(); }
});
back.addEventListener('click', () => { activeView = null; current = null; showSessions(); });
const kept = draft();
if (!kept) dropDraft();
if (kept && kept.session != null) openSession(kept.session, kept); else showSessions();
"""
