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

import html
import json
import logging
import os
import re
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import qc
from .config import Routing, SiteConfig
from .ids import is_uid, quote_path
from .orthanc import OrthancClient, OrthancError, OrthancNotFound
from .state import Store, Study, _make
from .viewer import (ADDRESSES, MAX_PASSWORD, SHARED_FAILURES, BaseHandler, Gate, Sessions, SharedFailures,
                     SystemHashes, _nobody, make_server, same_origin, tls_context)

log = logging.getLogger("hyperwheel.qc")

PORT = 8444
ROOT = "/qc"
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
                                           "label": _NOT_DIAGNOSTIC.sub("", description), "ids": ids}))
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
            slices, window, bits = self._slices(orthanc, s["ids"])
            shown.append({"uid": s["uid"], "number": s["number"], "label": s["label"], "slices": slices,
                          "window": window, "bits": bits})
        return {"id": study.id, "when": _when(study.study_date, study.study_time), "patient_id": patient_id,
                "days_left": qc.days_left(until, self.clock()), "series": shown, "reviews": reviews}
    @staticmethod
    def _slices(orthanc: OrthancClient, ids: list[str]) -> tuple[list[list], dict, int]:
        """Frames in slice order (Orthanc's), only of kept images, the series' default window and its bits (for the
        page's automatic contrast)."""
        kept = set(ids)
        frames: list[list] = []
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
        return frames, _window(tags), int(_number(tags.get("BitsStored")) or 12)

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
        return {"name": d.form, "level": d.level, "components": [_public(c) for c in components]}

    def submit(self, dataset: str, body: object) -> dict:
        """Check a finished form, and leave it in the inbox for Hyperwheel to file (it checks it again)."""
        if not isinstance(body, dict):
            raise Refused(400, "Send the form from the QC page.")
        reviewer = " ".join(str(body.get("reviewer") or "").split())
        if not reviewer or len(reviewer) > qc.MAX_REVIEWER or not reviewer.isprintable():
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
                            series_uid=series_uid, reviewer=reviewer, answers=answers, submitted_at=self.clock())
            except OSError as e:
                log.error("QC page: a form for %s couldn't be saved in the inbox (%s)", dataset, e)
                raise Refused(503, NOT_SAVED) from None
            return {"reviews": self._reviews(store, {study.study_uid: study.id}).get(study.study_uid, [])}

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
                page = APP_PAGE.replace("{dataset}", html.escape(self.label(dataset)))
                return h._send(200, page.encode(), "text/html; charset=utf-8", {"Content-Security-Policy": CSP})
            if path == ROOT + "/app.js" and h.command == "GET":
                h._drain()
                return h._send(200, APP_JS.encode(), "text/javascript; charset=utf-8")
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
            links = [u for u in instruction.get("images") or [] if isinstance(u, str) and u.startswith("https://")]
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
    page = QcPage(site=site, routing=routing, datasets=datasets, hashes=hashes, orthanc=orthanc,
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
</style>
</head>
<body>
<main>
  <h1>QC</h1>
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
  :root { --blue:#0066cc; --line:#d1d1d6; --muted:#6e6e73; --ok:#1d7d36; --bad:#d70015; }
  * { box-sizing:border-box; }
  body { margin:0; background:#f2f2f7; color:#111; font: 15px/1.4 -apple-system, "Segoe UI", Roboto, Helvetica,
         Arial, sans-serif; }
  header { display:flex; align-items:center; gap:12px; padding:10px 16px; background:#fff;
           border-bottom:1px solid var(--line); }
  header h1 { font-size:18px; margin:0; flex:1; }
  button, .btn { font:inherit; padding:6px 12px; border:1px solid var(--line); border-radius:8px; background:#fff;
                 color:#111; cursor:pointer; }
  button.on { background:var(--blue); color:#fff; border-color:var(--blue); }
  button.primary { background:var(--blue); color:#fff; border:0; padding:10px 18px; font-size:16px; }
  button:disabled { opacity:.5; }
  main { padding:12px 16px; }
  .muted { color:var(--muted); }
  .list { display:grid; gap:8px; max-width:760px; }
  .card { background:#fff; border-radius:10px; padding:12px 14px; border:1px solid var(--line); cursor:pointer; }
  .card:hover { border-color:var(--blue); }
  .card .top { display:flex; gap:12px; font-weight:600; } .card .top span:last-child { margin-left:auto; }
  .work { display:grid; grid-template-columns: minmax(0,1fr) 400px; gap:14px; align-items:start; }
  @media (max-width: 1050px) { .work { grid-template-columns: minmax(0,1fr); } }
  .panel { background:#fff; border-radius:10px; border:1px solid var(--line); padding:12px; }
  .chips { display:flex; flex-wrap:wrap; gap:6px; margin:6px 0 10px; }
  .chips button { padding:4px 10px; font-size:14px; }
  .tools { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin-bottom:8px; }
  .views { display:grid; grid-template-columns: 1fr; gap:10px; }
  .views.two { grid-template-columns: 1fr 1fr; }
  .view { min-width:0; }
  .screen { position:relative; background:#000; aspect-ratio: 1 / 1; width:min(100%, 70vh); margin:0 auto;
            overflow:hidden; border-radius:8px; touch-action:none; user-select:none; -webkit-user-select:none;
            outline:none; }
  .view.active .screen { box-shadow: 0 0 0 3px var(--blue); }
  .screen img { position:absolute; left:0; top:0; width:100%; height:100%; object-fit:contain;
                transform-origin:center; pointer-events:none; -webkit-user-drag:none; }
  .overlay { position:absolute; left:8px; right:8px; bottom:6px; color:#fff; font-size:13px;
             text-shadow:0 0 3px #000; display:flex; justify-content:space-between; pointer-events:none; }
  .title { position:absolute; left:8px; top:6px; color:#fff; font-size:13px; text-shadow:0 0 3px #000;
           pointer-events:none; }
  input[type=range] { width:100%; margin-top:6px; }
  form .q { margin:14px 0; } form .q > .label { font-weight:600; margin-bottom:6px; }
  .req { color:var(--bad); }
  .opt { display:flex; gap:8px; align-items:flex-start; padding:4px 0; }
  .opt input { margin-top:3px; width:18px; height:18px; flex:none; }
  .hint { color:var(--muted); font-size:13px; }
  .hint a { color:var(--blue); }
  .banner { background:#fff7e0; border-radius:8px; padding:8px 10px; }
  textarea, input[type=text] { width:100%; font:inherit; padding:8px; border:1px solid var(--line);
                               border-radius:8px; }
  textarea { min-height:80px; }
  .msg { margin-top:10px; font-weight:600; } .msg.ok { color:var(--ok); } .msg.bad { color:var(--bad); }
  .reviews { margin:6px 0 0; padding-left:18px; }
</style>
</head>
<body>
<header>
  <h1>QC: {dataset}</h1>
  <button id="back" hidden>&larr; Sessions</button>
  <form method="post" action="/qc/sign-out"><button type="submit">Sign out</button></form>
</header>
<main id="main"><p class="muted">Loading ...</p></main>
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
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined) e.append(kid);
  return e;
};
const main = document.getElementById('main');
const back = document.getElementById('back');
let form = null;

async function api(path, options) {
  let r;
  try { r = await fetch('/qc/api/' + path, Object.assign({credentials: 'same-origin'}, options || {})); }
  catch (e) { throw new Error("The Pi didn't answer. Anything you typed is still here. Try again in a minute."); }
  if (r.status === 401) { location.href = '/qc/sign-in'; throw new Error('Sign in again.'); }
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.message || ('The Pi answered ' + r.status));
  return body;
}

// ---- the sessions ----
async function showSessions() {
  back.hidden = true;
  main.replaceChildren($('p', {class: 'muted'}, 'Loading ...'));
  let data;
  try { data = await api('sessions'); } catch (e) { main.replaceChildren($('p', {class: 'msg bad'}, e.message)); return; }
  const list = $('div', {class: 'list'});
  if (!data.sessions.length) list.append($('p', {class: 'muted'}, 'No sessions of this dataset are on the Pi for QC.'));
  for (const s of data.sessions) {
    const sent = s.reviews.length ? s.reviews.map(r => r.form + ' by ' + r.reviewer + ', ' + r.at).join(' · ')
                                  : 'No QC sent yet';
    list.append($('div', {class: 'card', tabindex: 0, onclick: () => openSession(s.id),
                          onkeydown: e => { if (e.key === 'Enter') openSession(s.id); }},
      $('div', {class: 'top'}, $('span', {}, s.when), $('span', {}, 'ID ' + (s.patient_id ?? 'not known')),
        $('span', {class: 'muted'}, s.days_left + (s.days_left === 1 ? ' day' : ' days') + ' left for QC')),
      $('div', {class: 'muted'}, sent)));
  }
  main.replaceChildren($('p', {class: 'muted'}, 'Sessions of the last 30 days. Pick one to review it.'), list);
}

// ---- one viewport ----
class View {
  constructor(session, onActive) {
    this.session = session; this.cache = new Map(); this.onActive = onActive;
    this.img = $('img', {alt: ''});
    this.title = $('div', {class: 'title'});
    this.pos = $('span'); this.win = $('span');
    this.screen = $('div', {class: 'screen', tabindex: 0}, this.img, this.title, $('div', {class: 'overlay'}, this.pos, this.win));
    this.slider = $('input', {type: 'range', min: 0, max: 0, value: 0, 'aria-label': 'Slice'});
    this.chips = $('div', {class: 'chips'});
    this.el = $('div', {class: 'view'}, this.chips, this.screen, this.slider);
    this.slider.addEventListener('input', () => this.go(+this.slider.value));
    this.screen.addEventListener('wheel', e => this.wheel(e), {passive: false});
    this.screen.addEventListener('pointerdown', e => this.down(e));
    this.screen.addEventListener('pointermove', e => this.move(e));
    for (const t of ['pointerup', 'pointercancel', 'pointerleave']) this.screen.addEventListener(t, e => this.up(e));
    this.screen.addEventListener('focus', () => this.onActive(this));
    this.pointers = new Map();
    for (const [i, s] of session.series.entries())
      this.chips.append($('button', {type: 'button', onclick: () => this.pick(i)}, (s.number ? s.number + ' · ' : '') + (s.label || 'Series')));
  }
  pick(i) {
    this.series = this.session.series[i]; this.index = i;
    [...this.chips.children].forEach((c, n) => c.classList.toggle('on', n === i));
    this.window = Object.assign({}, this.series.window); this.base = Object.assign({}, this.series.window);
    this.zoom = 1; this.panX = 0; this.panY = 0;
    this.slider.max = Math.max(0, this.series.slices.length - 1);
    this.title.textContent = (this.series.number ? 'Series ' + this.series.number + ': ' : '') + this.series.label;
    this.clear(); this.go(Math.floor(this.series.slices.length / 2)); this.preload();
    this.onActive(this);
  }
  clear() { for (const u of this.cache.values()) if (typeof u === 'string') URL.revokeObjectURL(u); this.cache.clear(); }
  url(n) {
    const [i, f] = this.series.slices[n];
    let u = '/qc/api/frame?i=' + encodeURIComponent(i) + '&f=' + f;
    return u + '&wc=' + this.window.center.toFixed(2) + '&ww=' + this.window.width.toFixed(2);
  }
  async load(n) {
    const key = this.url(n);
    if (this.cache.has(key)) return this.cache.get(key);
    const p = fetch(key, {credentials: 'same-origin'}).then(r => r.ok ? r.blob() : Promise.reject())
      .then(b => { const u = URL.createObjectURL(b); this.cache.set(key, u); return u; })
      .catch(() => { this.cache.delete(key); return null; });
    this.cache.set(key, p);
    return p;
  }
  async go(n) {
    if (!this.series || !this.series.slices.length) return;
    this.slice = Math.max(0, Math.min(this.series.slices.length - 1, n));
    this.slider.value = this.slice;
    this.pos.textContent = 'Slice ' + (this.slice + 1) + ' / ' + this.series.slices.length;
    this.win.textContent = 'W ' + Math.round(this.window.width) + ' L ' + Math.round(this.window.center);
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
    this.timer = setTimeout(() => { this.clear(); this.go(this.slice); this.preload(); }, 120);
    this.win.textContent = 'W ' + Math.round(this.window.width) + ' L ' + Math.round(this.window.center);
  }
  async auto() {
    // From this slice's own pixels: rendered over the full range its bits allow, then the 1st to 99th percentile
    // of what isn't background.
    if (!this.series) return;
    const full = 2 ** (this.series.bits || 12), [i, f] = this.series.slices[this.slice];
    const r = await fetch('/qc/api/frame?i=' + encodeURIComponent(i) + '&f=' + f + '&wc=' + full / 2 + '&ww=' + full,
                          {credentials: 'same-origin'});
    if (!r.ok) return;
    const bitmap = await createImageBitmap(await r.blob());
    const canvas = document.createElement('canvas');
    canvas.width = bitmap.width; canvas.height = bitmap.height;
    const ctx = canvas.getContext('2d'); ctx.drawImage(bitmap, 0, 0);
    const px = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    const counts = new Array(256).fill(0); let total = 0;
    for (let n = 0; n < px.length; n += 4) if (px[n] > 2) { counts[px[n]]++; total++; }
    if (total < 16) return;
    const at = q => { let seen = 0; for (let v = 0; v < 256; v++) { seen += counts[v]; if (seen >= q * total) return v; } return 255; };
    const lo = (at(0.01) / 255) * full, hi = ((at(0.99) + 1) / 255) * full;
    this.setWindow((lo + hi) / 2, Math.max(hi - lo, full / 256));
  }
  reset() {
    this.zoom = 1; this.panX = 0; this.panY = 0; this.place();
    if (this.window.center !== this.base.center || this.window.width !== this.base.width) {
      this.window = Object.assign({}, this.base); this.clear(); this.go(this.slice); this.preload();
    }
  }
  wheel(e) {
    e.preventDefault();
    if (e.ctrlKey) { this.zoom = Math.max(1, Math.min(8, this.zoom * Math.exp(-e.deltaY / 200))); this.place(); return; }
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
    if (!this.pointers.has(e.pointerId) || !this.start) return;
    this.pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
    if (this.pointers.size === 2) {
      if (!this.start.dist) { this.start.dist = this.spread(); this.start.zoom = this.zoom; }
      this.zoom = Math.max(1, Math.min(8, this.start.zoom * this.spread() / this.start.dist)); this.place(); return;
    }
    const dx = e.clientX - this.start.x, dy = e.clientY - this.start.y;
    if (tool === 'contrast') {
      const w = this.start.window, k = Math.max(w.width, 1) / 300;
      this.setWindow(w.center - dy * k, w.width + dx * k);
    } else if (tool === 'move') {
      this.panX = this.start.panX + dx; this.panY = this.start.panY + dy; this.place();
    } else {
      this.go(this.start.slice + Math.round(dy / 12));
    }
  }
  up(e) { this.pointers.delete(e.pointerId); this.start = null; }
}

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
function same(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
function visible(answers) {
  let shown = form.components;
  for (let n = 0; n <= form.components.length; n++) {
    const data = {};
    for (const c of shown) if (answers[c.key] !== undefined) data[c.key] = answers[c.key];
    const now = form.components.filter(c => !c.condition || (x => Array.isArray(x) ? x.length > 0 : !!x)(logic(c.condition, data)));
    if (now.map(c => c.key).join() === shown.map(c => c.key).join()) return now;
    shown = now;
  }
  return shown;
}

function buildForm(session, views) {
  const answers = {};
  const rows = new Map();
  const reviewer = $('input', {type: 'text', id: 'reviewer', maxlength: 80, autocomplete: 'name'});
  reviewer.value = sessionStorage.getItem('qc-reviewer') || '';
  const target = $('div', {class: 'muted'});
  const message = $('div', {class: 'msg'});
  const send = $('button', {type: 'submit', class: 'primary'}, 'Send to GRIP');
  const el = $('form', {novalidate: true},
    $('div', {class: 'q'}, $('div', {class: 'label'}, 'Your name ', $('span', {class: 'req'}, '*')), reviewer),
    target);
  const hint = v => {
    const parts = [];
    if (v.directive) parts.push(v.directive + ' ');
    if (v.links) for (const u of v.links.urls) parts.push($('a', {href: u, target: '_blank', rel: 'noopener noreferrer'}, v.links.label + ' ↗'), ' ');
    return parts.length ? $('div', {class: 'hint'}, ...parts) : null;
  };
  for (const c of form.components) {
    const name = 'q_' + c.key;
    let body;
    if (!c.type) body = $('div', {class: 'banner'}, c.label || '');
    else {
      const label = $('div', {class: 'label'}, c.label || c.key, c.required ? $('span', {class: 'req'}, ' *') : null);
      let input;
      if (c.type === 'radio' || c.type === 'selectboxes') {
        input = $('div', {}, (c.values || []).map(v => {
          const box = $('input', {type: c.type === 'radio' ? 'radio' : 'checkbox', name, value: v.value});
          box.addEventListener('change', () => {
            if (c.type === 'radio') answers[c.key] = v.value;
            else {
              const ticked = [...el.querySelectorAll('input[name="' + name + '"]:checked')].map(x => x.value);
              if (ticked.length) answers[c.key] = ticked; else delete answers[c.key];
            }
            refresh();
          });
          return $('label', {class: 'opt'}, box, $('span', {}, v.label, hint(v)));
        }));
      } else {
        input = c.type === 'textarea' ? $('textarea', {name, maxlength: 4000}) : $('input', {type: 'text', name, maxlength: 4000});
        input.addEventListener('input', () => { if (input.value.trim()) answers[c.key] = input.value; else delete answers[c.key]; refresh(); });
      }
      body = $('div', {}, label, input);
    }
    const row = $('div', {class: 'q'}, body);
    rows.set(c.key, row); el.append(row);
  }
  el.append(send, message);
  function refresh() {
    const shown = new Set(visible(answers).map(c => c.key));
    for (const [k, row] of rows) row.hidden = !shown.has(k);
  }
  function seriesTarget() {
    if (form.level !== 'series') { target.textContent = 'One form for the whole session.'; return null; }
    const s = views[0].series;
    target.textContent = s ? 'This form is about series ' + (s.number || '') + ': ' + s.label + ' (the left image).' : 'Pick a series.';
    return s ? s.uid : null;
  }
  el.addEventListener('submit', async e => {
    e.preventDefault();
    message.className = 'msg'; message.textContent = '';
    const shown = new Set(visible(answers).map(c => c.key));
    const sent = {};
    for (const k of shown) if (answers[k] !== undefined) sent[k] = answers[k];
    const missing = form.components.find(c => c.type && c.required && shown.has(c.key) && sent[c.key] === undefined);
    if (!reviewer.value.trim()) { message.className = 'msg bad'; message.textContent = 'Please type your name.'; reviewer.focus(); return; }
    if (missing) { message.className = 'msg bad'; message.textContent = 'Please answer: ' + (missing.label || missing.key); rows.get(missing.key).scrollIntoView({block: 'center'}); return; }
    sessionStorage.setItem('qc-reviewer', reviewer.value.trim());
    send.disabled = true;
    try {
      const r = await api('submit', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session: session.id, series: seriesTarget(), reviewer: reviewer.value, answers: sent})});
      message.className = 'msg ok';
      message.textContent = 'Sent. It goes to GRIP with this session.';
      session.reviews = r.reviews; showReviews(session);
      for (const k of Object.keys(answers)) delete answers[k];
      el.querySelectorAll('input[type=radio], input[type=checkbox]').forEach(x => { x.checked = false; });
      el.querySelectorAll('textarea, input[type=text]:not(#reviewer)').forEach(x => { x.value = ''; });
      refresh();
    } catch (err) { message.className = 'msg bad'; message.textContent = err.message; }
    finally { send.disabled = false; }
  });
  refresh();
  return {el, seriesTarget};
}

const reviewsBox = $('div');
function showReviews(session) {
  reviewsBox.replaceChildren(session.reviews.length
    ? $('ul', {class: 'reviews'}, session.reviews.map(r => $('li', {}, r.form + ' by ' + r.reviewer + ', ' + r.at +
        (r.series ? ' (series ' + ((session.series.find(s => s.uid === r.series) || {}).number || '?') + ')' : ''))))
    : $('div', {class: 'muted'}, 'No QC sent yet for this session.'));
}

async function openSession(id) {
  main.replaceChildren($('p', {class: 'muted'}, 'Loading ...'));
  let session;
  try {
    [session, form] = await Promise.all([api('session?id=' + id), form ? Promise.resolve(form) : api('form')]);
  } catch (e) { main.replaceChildren($('p', {class: 'msg bad'}, e.message)); return; }
  back.hidden = false;
  let active = null, f = null;
  const views = [];
  const setActive = v => { active = activeView = v; views.forEach(x => x.el.classList.toggle('active', x === v)); if (f) f.seriesTarget(); };
  views.push(new View(session, setActive));
  f = buildForm(session, views);
  const box = $('div', {class: 'views'}, views[0].el);
  const tools = $('div', {class: 'tools'});
  const toolButtons = {};
  const autoButton = $('button', {type: 'button', title: 'Set the contrast from this slice', hidden: tool !== 'contrast',
                                  onclick: () => (active || views[0]).auto()}, 'Auto');
  for (const [k, label] of [['scroll', 'Scroll'], ['contrast', 'Contrast'], ['move', 'Move']]) {
    toolButtons[k] = $('button', {type: 'button', class: k === tool ? 'on' : '', onclick: () => {
      tool = k; for (const [n, b] of Object.entries(toolButtons)) b.classList.toggle('on', n === k);
      autoButton.hidden = k !== 'contrast'; }}, label);
    tools.append(toolButtons[k]);
    if (k === 'contrast') tools.append(autoButton);
  }
  tools.append(
    $('button', {type: 'button', onclick: () => { const v = active || views[0]; v.zoom = Math.min(8, v.zoom * 1.25); v.place(); }}, 'Zoom +'),
    $('button', {type: 'button', onclick: () => { const v = active || views[0]; v.zoom = Math.max(1, v.zoom / 1.25); v.place(); }}, 'Zoom −'),
    $('button', {type: 'button', onclick: () => (active || views[0]).reset()}, 'Reset'));
  const compare = $('button', {type: 'button', onclick: () => {
    if (views.length === 1) {
      const v = new View(session, setActive); views.push(v); box.append(v.el); box.classList.add('two');
      v.pick(Math.min(views[0].index + 1, session.series.length - 1)); compare.classList.add('on');
    } else {
      const v = views.pop(); v.clear(); v.el.remove(); box.classList.remove('two'); compare.classList.remove('on'); setActive(views[0]);
    }
  }}, 'Side by side');
  if (session.series.length) tools.append(compare);
  showReviews(session);
  const head = $('div', {class: 'panel'},
    $('div', {}, $('b', {}, session.when), ' · ID ' + (session.patient_id ?? 'not known') + ' · ' + session.days_left + ' days left for QC'),
    $('div', {class: 'muted'}, 'QC sent:'), reviewsBox);
  const left = $('div', {}, head, $('div', {class: 'panel', style: 'margin-top:12px'},
    session.series.length ? [tools, box, $('div', {class: 'hint'}, 'Scroll with the mouse wheel, the arrow keys, the slider, or by dragging (Scroll). Contrast: drag left and right for width, up and down for level, or press Auto. Pinch or Ctrl + wheel to zoom.')]
                          : $('p', {class: 'muted'}, 'No images of this session are kept on the Pi any more.')));
  main.replaceChildren($('div', {class: 'work'}, left, $('div', {class: 'panel'}, $('h2', {style: 'margin:0 0 6px;font-size:18px'}, 'QC form'), f.el)));
  if (session.series.length) views[0].pick(0);
}

document.addEventListener('keydown', e => {
  if (['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
  const view = activeView;
  if (!view || !view.el.isConnected || !view.series) return;
  if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') { view.go(view.slice - 1); e.preventDefault(); }
  if (e.key === 'ArrowDown' || e.key === 'ArrowRight') { view.go(view.slice + 1); e.preventDefault(); }
});
back.addEventListener('click', () => { activeView = null; showSessions(); });
showSessions();
"""
