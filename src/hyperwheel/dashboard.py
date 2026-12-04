"""The Upload Monitor: a small read-only web page on the Pi's hotspot, and on the Pi itself.

Operators use it (often on an iPad) to see when everything from the scanner is
on the Pi; data managers use it to see what reached GRIP and what needs
attention. It reads the state store, never the logs, and changes nothing.

It runs as its own unprivileged service and listens on the hotspot address,
and on 127.0.0.1 for the Pi's own browser (which works even when the hotspot
isn't up). Studies from logins with no routing entry are never shown.

On a newly flashed Pi (no site settings yet) it serves one other page instead,
where the Pi joins Raspberry Pi Connect: the sign-in link for the site to send to
the admin, who opens it. That page changes nothing either.
"""

from __future__ import annotations

import json
import re
import shutil
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__, connect, hostkeys, reach, speed
from .config import DashboardSettings, Routing, SiteConfig
from .ids import login_from_operators_name
from .organiser import STUCK_S
from .rawpull import listing_due
from .state import DONE_FILE_STATES, PENDING_FILE_STATES, Store

log = logging.getLogger("hyperwheel.dashboard")

HEARTBEAT = "service_heartbeat"
_HIDDEN = ("unrouted", "purged", "archived")
# A session says "Transferring" until every one of its files is on GRIP. Only a problem has its own words.
HELD_TEXT = "Held for a check. Ask your Hyperwheel admin."
REFUSED_TEXT = "Not everything is on GRIP. GRIP refused some files."  # the headline's and the flag's words
KEY_TEXT = {
    "working": "Working",
    "rejected": "Rejected by GRIP (wrong, disabled or expired)",
    "missing": "No key stored",
    "unreadable": "Key file can't be read",
}


def _on_grip(files: list) -> int:
    return sum(f.state in ("confirmed", "deleted") for f in files)


def _strip(state: str, dicom: list, rrdf: list, waiting: list, raw_pending: bool, *, receiving_ok: bool,
           fetching_ok: bool, offline: bool, key_blocked: bool) -> dict | None:
    """Where a session's files are: on the scanner, on the Pi, on GRIP. None once everything is on GRIP.

    "in" and "out" say whether files are moving now (scanner to Pi, Pi to GRIP), "in_held" that files wait on the
    scanner because it can't be read, "held" that files on the Pi wait for a person (refused by GRIP, held for a
    check, or no working key). DICOM starts on the Pi: the Pi can't
    count what the scanner hasn't sent. RRDF counts every file in the scanner folder from the first listing, so
    its total never counts up. A count of None isn't known yet, and an RRDF row of None means no RRDF. "bytes" is
    [on GRIP, all], from the sizes the Pi recorded (DICOM on arrival, RRDF at the first listing)."""
    raw_waiting = len(waiting)
    arriving = state in ("receiving", "stable", "checking")
    on_pi = {kind: [f for f in files if f.state not in DONE_FILE_STATES] for kind, files in (("dicom", dicom),
                                                                                              ("rrdf", rrdf))}
    if not (arriving or raw_pending or on_pi["dicom"] or on_pi["rrdf"]):
        return None
    held = state == "held"

    def out(files: list) -> dict:
        moving = not (held or key_blocked or offline) and any(f.state in PENDING_FILE_STATES for f in files)
        stopped = bool(files) and (held or key_blocked or any(f.state == "refused" for f in files))
        return {"pi": len(files), "out": moving, "held": stopped}

    dicom_row = {"in": arriving and receiving_ok, "in_held": arriving and not receiving_ok, **out(on_pi["dicom"]),
                 "grip": _on_grip(dicom)}
    if arriving and not dicom:
        dicom_row["pi"] = None  # images arrive in Orthanc first and are counted once the session is complete
    rrdf_row = {"scanner": raw_waiting, "in": raw_pending and fetching_ok, "in_held": raw_pending and not fetching_ok,
                **out(on_pi["rrdf"]), "grip": _on_grip(rrdf)}
    if (arriving or raw_pending) and not raw_waiting and not rrdf:
        rrdf_row["scanner"] = None  # its folder isn't listed yet
    elif not (raw_pending or raw_waiting or rrdf):
        rrdf_row = None  # no RRDF for this session
    done = [f for f in dicom + rrdf if f.state in DONE_FILE_STATES]
    return {"dicom": dicom_row, "rrdf": rrdf_row, "bytes": [sum(f.size or 0 for f in done),
                                                            sum(f.size or 0 for f in dicom + rrdf + waiting)]}


def strip_text(strip: dict | None) -> str:
    """The progress strip in words, for ``hyperwheel status``. Empty once everything is on GRIP."""
    if strip is None:
        return ""

    def n(value: int | None) -> str:
        return "not counted yet" if value is None else str(value)

    d, r = strip["dicom"], strip["rrdf"]
    text = f"DICOM {n(d['pi'])} on the Pi, {d['grip']} on GRIP."
    if r is None:
        return text + " No RRDF."
    return text + f" RRDF {n(r['scanner'])} on the scanner, {r['pi']} on the Pi, {r['grip']} on GRIP."


# How long the finished transfer view stays after the last file reached GRIP.
FINISHED_SHOWN_S = 60


def _transfer(cards: list[dict], newest_done_at: float | None, now: float) -> dict | None:
    """The Pi's one transfer view: where the files of the sessions still in progress are, Scanner -> Pi -> GRIP.
    With nothing in progress, the newest session as finished, for a minute after its last file reached GRIP.
    None otherwise."""
    moving = [c["strip"] for c in cards if c["strip"]]
    if not moving:
        if not cards or newest_done_at is None or now - newest_done_at > FINISHED_SHOWN_S:
            return None
        newest = cards[0]
        dicom = sum(x["on_grip"] for x in newest["series"])
        return {"scanner": {"dicom": 0, "rrdf": 0}, "pi": {"dicom": 0, "rrdf": 0},
                "grip": {"dicom": dicom, "rrdf": len(newest["rrdf_files"])}, "in": False, "out": False,
                "in_held": False, "out_held": False, "done": True, "bar": 1.0}

    def total(rows: list, key: str) -> int | None:
        values = [row[key] for row in rows]
        return None if None in values and not any(values) else sum(v or 0 for v in values)

    dicoms, rrdfs = [s["dicom"] for s in moving], [s["rrdf"] for s in moving if s["rrdf"]]
    rows = dicoms + rrdfs
    out = any(row["out"] for row in rows)
    # The scanner's DICOM isn't known while a send arrives (the Pi counts only what it has), and is 0 after.
    arriving = any(row["in"] or row["in_held"] for row in dicoms)
    return {"scanner": {"dicom": None if arriving else 0, "rrdf": total(rrdfs, "scanner") if rrdfs else 0},
            "pi": {"dicom": total(dicoms, "pi"), "rrdf": total(rrdfs, "pi") if rrdfs else 0},
            "grip": {"dicom": total(dicoms, "grip"), "rrdf": total(rrdfs, "grip") if rrdfs else 0},
            "in": any(row["in"] for row in rows), "out": out,
            "in_held": not any(row["in"] for row in rows) and any(row["in_held"] for row in rows),
            "out_held": not out and any(row["held"] for row in rows), "done": False, "bar": _bar(moving)}


def _bar(strips: list[dict]) -> float | None:
    """How much is on GRIP, by bytes: RRDF files are far bigger than DICOM, so a count would race ahead and then
    crawl. None until every count is known (images all in, folders listed), so it never jumps back for a session.
    shortcut: it covers the sessions still in progress, so it drops when an older one finishes while a newer one is
    still uploading. Keeping finished sessions in the sum would need stored state."""
    if any(s["dicom"]["pi"] is None or (s["rrdf"] and s["rrdf"]["scanner"] is None) for s in strips):
        return None
    on_grip, total = (sum(s["bytes"][i] for s in strips) for i in (0, 1))
    return on_grip / total if total else None


def _old_counts(state: str, dicom: list, rrdf: list, raw_pending: bool) -> dict:
    """The count pills of an Upload Monitor page opened before 0.1.28, so it keeps working across the update."""
    arriving = state in ("receiving", "stable", "checking")
    dicom_text = "DICOM receiving" if arriving and not dicom else f"DICOM {_on_grip(dicom)}/{len(dicom)} on GRIP"
    if not rrdf:
        raw_text = "RRDF still to come" if arriving or raw_pending else "No RRDF"
    else:
        raw_text = f"RRDF {_on_grip(rrdf)}/{len(rrdf)} on GRIP" + (" (still fetching)" if raw_pending else "")
    return {"dicom": {"total": len(dicom), "on_grip": _on_grip(dicom), "text": dicom_text},
            "raw": {"total": len(rrdf), "on_grip": _on_grip(rrdf), "still_fetching": raw_pending, "text": raw_text}}


_RRDF_NAME = re.compile(r"^(.*)_rrdf_(\d{8}_\d{6})\.h5$")
_NOT_DIAGNOSTIC = re.compile(r"\s*-\s*NOT FOR DIAGNOSTIC USE\s*$", re.IGNORECASE)


def _sequences(dicom: list, rrdf: list) -> tuple[list[dict], list[dict]]:
    """A session's DICOM series and RRDF files, for its "Show sequences" lists. Only what the Pi recorded, so the
    lists still work once the local copies are deleted. Not paired up: any linking happens on GRIP."""
    by_series: dict[str, list] = {}
    for f in dicom:
        by_series.setdefault(f.series_uid or "", []).append(f)
    series = []
    for files in by_series.values():
        number = next((f.series_number.strip() for f in files if f.series_number), "")
        started = min((f.acquisition_time for f in files if f.acquisition_time), default="")
        series.append(((int(number) if number.isdecimal() else float("inf"), started),
                       {"number": number, "description": _NOT_DIAGNOSTIC.sub("", files[0].series_description or ""),
                        "total": len(files), "on_grip": _on_grip(files)}))
    files = []
    for f in rrdf:
        m = _RRDF_NAME.match(f.name)
        files.append(((m.group(2) if m else "", f.name),
                      {"name": m.group(1) if m else f.name, "on_grip": f.state in ("confirmed", "deleted")}))
    # A sequence run more than once: its runs told apart by the time in their names.
    names = Counter(r["name"] for _, r in files)
    for (run, _), r in files:
        if run and names[r["name"]] > 1:
            r["name"] += f" · {run[9:11]}:{run[11:13]}:{run[13:15]}"
    return [s for _, s in sorted(series, key=lambda x: x[0])], [r for _, r in sorted(files, key=lambda x: x[0])]


# Key states that stop a project's uploads (see uploader.check_keys).
_KEY_BLOCKED = ("missing", "unreadable", "rejected")


def _waiting_for_key(store: Store, routing: Routing, pending_files: list) -> list[str]:
    """The projects whose files wait for a working GRIP key, if every file still to upload is one of them
    (otherwise something is uploading, and the key alert names the project that isn't). A project no longer
    in the routing settings doesn't count: a key can't be set for it, and its own alert says so."""
    project_of = {s.id: s.project for s in store.studies()}
    projects = {project_of.get(f.study_id) for f in pending_files}
    if None in projects:
        return []
    for name in projects:
        if name not in routing.projects:
            return []
        status = store.key_status(name)
        if not (status and status[0] in _KEY_BLOCKED):
            return []
    return sorted(projects)


def _and_list(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _routed_project(routing: Routing, operators_name: str | None) -> str | None:
    """The project a study's login routes to, for a study not routed yet (its images are still arriving)."""
    project = routing.project_for_login(login_from_operators_name(operators_name))
    return project.short if project else None


def snapshot(store: Store, site: SiteConfig, routing: Routing, *, now: float,
             free_bytes: Callable[[Path], int] | None = None, clock_synced: bool | None = None,
             update_hold: Callable[[], str | None] | None = None,
             connect_state: Callable[[], dict | None] = connect.read_state) -> dict:
    """Everything the page shows, as plain data."""
    if update_hold is None:
        from .updater import Paths, hold_text
        update_hold = lambda: hold_text(Paths())  # noqa: E731
    free_bytes = free_bytes or (lambda p: shutil.disk_usage(p).free)
    # A session sent again after it was deleted on the Pi waits, hidden, until Orthanc says it's complete: it's
    # still arriving, so the page mustn't say it's safe to switch off.
    resent = any(s.stable_at is None and now - s.updated_at <= STUCK_S for s in store.studies(states=("unrouted",)))
    studies = [s for s in store.studies() if s.state not in _HIDDEN]
    links = reach.read(store)
    heartbeat = store.cursor(HEARTBEAT)
    running = bool(heartbeat) and now - heartbeat <= 300
    scanner_down = running and links.scanner_down(now)
    # Uploads can't move now: the service isn't running, there's no internet, or the clock isn't set.
    offline = not running or scanner_down or links.internet_down(now) or clock_synced is False
    receiving_ok = running and not scanner_down
    fetching_ok = receiving_ok and not any(f.code in ("RAW_LOGIN_REFUSED", "RAW_PULL_FAILING")
                                           for f in store.open_flags())
    cards, receiving, fetching = [], resent, False
    newest_done_at = None  # when the newest shown session's last file changed: for the finished transfer view
    stuck = False  # something of a shown session isn't on GRIP and isn't waiting to upload (refused, or held)
    for s in sorted(studies, key=lambda s: (s.study_date or "", s.study_time or ""), reverse=True):
        project = routing.short(s.project) if s.project else _routed_project(routing, s.operators_name)
        if project is None and s.state in ("receiving", "stable"):
            # Images still arriving from a login with no routing entry: never shown. They still count as
            # arriving, so the page never says it's safe to switch off while the scanner is sending (the first
            # image's login may not be every image's).
            receiving = True
            continue
        files = store.files(s.id)
        dicom = [f for f in files if f.kind == "dicom"]
        rrdf = [f for f in files if f.kind == "rrdf" and f.state != "seen"]
        folder = f"rrdf_{s.study_date}_{(s.study_time or '')[:6]}"
        waiting = [f for f in store.files(kind="rrdf", states=("seen",)) if f.scanner_folder == folder]
        raw_waiting = len(waiting)
        raw_pending = site.rrdf.enabled and (raw_waiting > 0 or (listing_due(s) and bool(s.project)))
        if s.state in ("receiving", "stable", "checking"):
            receiving = True
        elif raw_pending and s.state != "held":
            fetching = True
        if s.state == "held" or any(f.state == "refused" for f in files):
            stuck = True
        flags = store.open_flags(study_id=s.id)
        key = store.key_status(s.project) if s.project else None
        strip = _strip(s.state, dicom, rrdf, waiting, raw_pending, receiving_ok=receiving_ok,
                       fetching_ok=fetching_ok, offline=offline, key_blocked=bool(key and key[0] in _KEY_BLOCKED))
        series, rrdf_files = _sequences(dicom, rrdf)
        # The DICOM of the latest send, once it has all arrived: its files are staged right after stable_at is set.
        batch = None
        if s.stable_at is not None and s.state not in ("receiving", "stable"):
            if n := sum(f.created_at >= s.stable_at for f in dicom):
                batch = {"key": f"{s.id}:{s.stable_at}", "dicom": n}
        if not cards:
            newest_done_at = max((f.updated_at for f in files), default=s.updated_at)
        cards.append({
            "id": s.id,
            "session": _label(s.study_date, s.study_time),
            "project": project or "",
            "patient_id": s.patient_id if s.patient_id is not None else "",
            "state": (HELD_TEXT if s.state == "held" else REFUSED_TEXT if any(f.state == "refused" for f in files)
                      else "Transferring" if strip else "On GRIP"),
            "strip": strip,
            "batch": batch,
            "flags": [{"level": f.level, "text": f.detail} for f in flags],
            "series": series,
            "rrdf_files": rrdf_files,
            # shortcut: kept for pages opened on 0.1.26, which have no reload. Remove in the release after 0.1.28.
            **_old_counts(s.state, dicom, rrdf, raw_pending),
        })

    # Files that can still upload by themselves. Those of a session held for a check wait for a person, like a
    # refused file (both count as "stuck" above).
    held_ids = {s.id for s in studies if s.state == "held"}
    pending_files = [f for f in store.files(states=PENDING_FILE_STATES) if f.study_id not in held_ids]
    pending = len(pending_files)
    general = [{"level": f.level, "text": f.detail} for f in store.open_flags() if f.study_id is None]
    if held := update_hold():
        general.append({"level": "flag", "text": held})
    if not running:
        general.insert(0, {"level": "alert", "text": "The Hyperwheel service is not running. Nothing is being "
                                                     "fetched or uploaded. Please contact your Hyperwheel admin."})
    else:
        general[:0] = reach.messages(links, now)
    if clock_synced is False:
        general.append({"level": "flag", "text": "The Pi's clock isn't set yet. Uploads wait until it is."})
    general += [{"level": "notice", "text": text} for text in hostkeys.new_key_notices(store, now)]
    try:
        free_gb = free_bytes(site.staging_dir if site.staging_dir.exists() else Path("/")) / 1024 ** 3
    except OSError:
        free_gb = None
    disk_low = free_gb is not None and free_gb < site.disk.warn_free_gb
    if disk_low:
        general.append({"level": "alert", "text": f"The Pi's disk is nearly full ({free_gb:.1f} GB free)."})

    attention = any(f["level"] in ("hold", "alert") for f in general) or any(
        f["level"] in ("hold", "alert") for c in cards for f in c["flags"])
    files = f"{pending} file{'s' if pending != 1 else ''}"
    # The Pi reaches the internet through the scanner and isn't meant to keep data: it's safe to switch the scanner
    # off only once everything is on GRIP.
    keep_on = "Please keep the scanner on until everything is on GRIP: the Pi's internet goes through it."
    if not running:
        headline, sub = "Hyperwheel is not running", "Contact your Hyperwheel admin."
    elif scanner_down and (receiving or fetching):
        headline = "Can't reach the scanner"
        sub = ("Images or RRDF are still to come from the scanner. Please check that the scanner is on and "
               "the cable is connected.")
    elif receiving:
        headline, sub = "Receiving images from the scanner", ""  # the badge says to keep the scanner on
    elif fetching:
        headline, sub = "Fetching RRDF from the scanner", ""
    elif pending and (no_key := _waiting_for_key(store, routing, pending_files)):
        headline = "Waiting for a GRIP key"
        sub = (f"Everything from the scanner is on the Pi. {files} still to upload. Uploads for "
               f"{_and_list(sorted(routing.label(n) for n in no_key))} start once a working GRIP key is set. "
               f"{keep_on}")
    elif pending:
        offline = scanner_down or links.internet_down(now)
        headline = "Waiting to upload to GRIP" if offline else "Uploading to GRIP"
        sub = f"Everything from the scanner is on the Pi. {files} still to upload. {keep_on}"
    elif stuck:
        headline = "Not everything is on GRIP"
        sub = ("Everything that can upload is on GRIP. GRIP refused some files, or some are held for a check. "
               "Refused files are tried again once a day. If they stay, ask your Hyperwheel admin. "
               "You can switch the scanner off.")
    else:
        headline, sub = "Everything is on GRIP", "Nothing is waiting on the Pi."
    on_pi_complete = running and not receiving and not fetching
    # Safe once everything that can upload is on GRIP. Green only if that's everything: refused files (tried
    # again once a day) and sessions held for a check get a badge of their own.
    safe = on_pi_complete and not pending
    if safe and not stuck:
        badge, badge_style = "Everything is on GRIP: safe to switch off", "yes"
    elif safe:
        badge, badge_style = "Safe to switch off. Some files are not on GRIP. Ask your Hyperwheel admin if they stay.", "admin"
    elif scanner_down and not on_pi_complete:
        badge, badge_style = "Waiting for the scanner", "no"
    else:
        badge, badge_style = "Please keep the scanner on", "no"

    keys = []
    for name, dataset in routing.projects.items():
        status = store.key_status(name)
        keys.append({"project": dataset.label,
                     "status": KEY_TEXT.get(status[0], status[0]) if status else "Not checked yet",
                     "ok": bool(status and status[0] == "working")})

    connect_result, connect_text = connect.describe(connect_state(), now, set_up=True)
    return {
        "site": site.site,
        "version": __version__,
        "headline": headline,
        "connect": {"ok": connect_result == connect.OK, "problem": connect_result == connect.PROBLEM,
                    "text": connect_text},
        "subline": sub,
        "on_pi_complete": on_pi_complete,
        "safe_to_switch_off": safe,
        "badge_style": badge_style,
        "badge": badge,
        "attention": attention,
        "general": general,
        "studies": cards,
        "transfer": _transfer(cards, newest_done_at, now),
        # DICOM sends that have all arrived, for the page to count over from Scanner to Pi once each. Every
        # session's, even with the transfer view hidden, so the page knows at its first draw what is old.
        "batches": [c["batch"] for c in cards if c["batch"]],
        "keys": keys,
        "free_gb": round(free_gb, 1) if free_gb is not None else None,
        "upload_mb_s": speed.average_mb_s(store),
        "updated": time.strftime("%H:%M:%S", time.localtime(now)),
    }


def _label(date: str | None, t: str | None) -> str:
    d, t = date or "", (t or "")[:6]
    if len(d) == 8 and len(t) == 6:
        return f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}"
    return f"{d} {t}".strip()


def clock_synced() -> bool:
    """systemd-timesyncd creates this file once the clock has been set from the network."""
    return Path("/run/systemd/timesync/synchronized").exists()


LOOPBACK = "127.0.0.1"


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        reach.allow_unassigned_address(self.socket)  # the hotspot's address may not be up yet
        super().server_bind()


# Binds that already include the Pi itself: a second listener on 127.0.0.1 would clash with them.
_COVERS_LOOPBACK = {LOOPBACK, "localhost", "0.0.0.0", ""}


def addresses(bind: str) -> list[str]:
    """Where the Upload Monitor listens: the hotspot address, and the Pi itself."""
    return [bind] if bind in _COVERS_LOOPBACK or bind.startswith("127.") else [bind, LOOPBACK]


def _serve_all(servers: list[ThreadingHTTPServer]) -> None:
    for server in servers[1:]:
        threading.Thread(target=_serve_logged, args=(server,), daemon=True).start()
    servers[0].serve_forever()


def _serve_logged(server: ThreadingHTTPServer) -> None:
    try:
        server.serve_forever()
    except Exception:  # noqa: BLE001 - the other address keeps working, so say so and carry on
        log.exception("Upload Monitor: stopped answering on %s", server.server_address[0])


def serve(site: SiteConfig, routing: Routing, *, bind: str | None = None, port: int | None = None) -> None:
    _serve_all([make_server(site, routing, bind=address, port=port or site.dashboard.port)
                for address in addresses(bind or site.dashboard.bind)])


# ---- a newly flashed Pi ----------------------------------------------------------------------------------


def not_set_up_status(state: dict | None, now: float) -> dict:
    """What the page on a newly flashed Pi shows."""
    signed_in = connect.describe(state, now, set_up=False)[0] == connect.OK
    return {"signed_in": signed_in, "link": None if signed_in else (state or {}).get("link")}


def make_not_set_up_server(*, bind: str, port: int, folder: Path = Path(connect.FOLDER),
                           now: Callable[[], float] = time.time) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/":
                return _send(self, 200, NOT_SET_UP_PAGE.encode(), "text/html; charset=utf-8")
            if self.path == "/setup.js":
                return _send(self, 200, NOT_SET_UP_SCRIPT.encode(), "text/javascript; charset=utf-8")
            if self.path == "/api/status":
                body = not_set_up_status(connect.read_state(folder), now())
                return _send(self, 200, json.dumps(body).encode(), "application/json")
            return _send(self, 404, b"Not found", "text/plain")

    server = Server((bind, port), Handler)
    return server


def serve_not_set_up(*, bind: str | None = None, port: int | None = None) -> None:
    defaults = DashboardSettings()
    _serve_all([make_not_set_up_server(bind=address, port=port or defaults.port)
                for address in addresses(bind or defaults.bind)])


def _send(handler: BaseHTTPRequestHandler, status: int, body: bytes, ctype: str) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


def make_server(site: SiteConfig, routing: Routing, *, bind: str, port: int,
                now: Callable[[], float] = time.time, synced: Callable[[], bool] = clock_synced) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/":
                return _send(self, 200, PAGE.encode(), "text/html; charset=utf-8")
            if self.path == "/app.js":
                return _send(self, 200, SCRIPT.encode(), "text/javascript; charset=utf-8")
            if self.path == "/api/status":
                store = Store(site.state_db, readonly=True)
                try:
                    body = snapshot(store, site, routing, now=now(), clock_synced=synced())
                finally:
                    store.close()
                return _send(self, 200, json.dumps(body).encode(), "application/json")
            return _send(self, 404, b"Not found", "text/plain")

    server = Server((bind, port), Handler)
    return server


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload Monitor</title>
<style>
  :root { --bg:#f2f2f7; --card:#fff; --text:#111; --sub:#6e6e73; --line:#e5e5ea;
          --ok:#248a3d; --warn:#b25000; --bad:#d70015; --blue:#0066cc; }
  * { box-sizing: border-box; }
  body { margin:0; padding:16px; background:var(--bg); color:var(--text);
         font: 17px/1.4 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  main { max-width: 1100px; margin: 0 auto; }
  .card { background:var(--card); border-radius:12px; padding:20px; margin-bottom:16px;
          box-shadow:0 1px 3px rgba(0,0,0,.06); }
  h1 { font-size:28px; margin:0 0 6px; }
  .sub { color:var(--sub); margin:0; }
  .safe { display:inline-block; margin-top:12px; padding:6px 12px; border-radius:8px; font-weight:600; }
  .safe.yes { background:#e3f5e8; color:var(--ok); } .safe.no { background:#fff1e0; color:var(--warn); }
  .safe.admin { background:#e6f0fb; color:var(--blue); }
  h2 { font-size:15px; text-transform:uppercase; letter-spacing:.4px; color:var(--sub); margin:24px 4px 8px; }
  .flag { padding:10px 12px; border-radius:8px; margin-top:8px; background:#f5f5f7; }
  .flag.hold, .flag.alert { background:#ffeceb; color:#8a1010; }
  .flag.notice { background:#eef4ff; }
  .study-head { display:flex; justify-content:space-between; gap:12px; flex-wrap:wrap; align-items:baseline; }
  .study-title { font-weight:600; font-size:19px; overflow-wrap:anywhere; }
  .meta { color:var(--sub); font-size:15px; }
  .twrap { overflow:hidden; transition:height .5s ease, opacity .5s ease; }
  @media (prefers-reduced-motion: reduce) { .twrap { transition:none; } }
  .transfer { padding-top:18px; max-width:420px; margin:0 auto; }
  .transfer svg { display:block; width:100%; grid-column:2 / 5; }
  .transfer .leg { stroke:#d3d1c7; stroke-width:2; fill:none; }
  .transfer .leg.held { stroke:#ef9f27; }
  .transfer .flow { stroke:#378add; stroke-width:2.6; fill:none; stroke-linecap:round; stroke-dasharray:0 12;
                    opacity:0; }
  .transfer .flow.on { opacity:1; }
  .transfer .ic { fill:none; stroke:#5f5e5a; stroke-width:1.6; stroke-linejoin:round; stroke-linecap:round; }
  .transfer .tick { stroke:#3b6d11; stroke-width:2; }
  .tgrid { display:grid; grid-template-columns:56px repeat(3, minmax(0, 1fr)); align-items:center; }
  .tgrid > div { text-align:center; font-size:14px; padding:3px 0; font-variant-numeric:tabular-nums; }
  .tgrid > div.tlab, .thead > div { font-size:12px; color:var(--sub); }
  .tgrid > div.tlab { text-align:left; }
  .trow { border-top:1px solid var(--line); } .trow.last { border-bottom:1px solid var(--line); }
  .tbar { margin-top:12px; height:5px; border-radius:3px; background:var(--line); overflow:hidden; }
  .tbar > div { height:100%; width:0; background:#378add; border-radius:3px; transition:width .4s; }
  .tbar > div.done { background:#639922; }
  .tsum { margin-top:6px; font-size:12px; color:var(--sub); text-align:right; min-height:1.4em; }
  details.seq { margin-top:10px; }
  details.seq > summary { cursor:pointer; color:var(--blue); font-weight:600; font-size:15px; padding:8px 0; }
  .seq-lists { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:8px 24px; }
  .seq-title { font-size:13px; text-transform:uppercase; letter-spacing:.4px; color:var(--sub); margin:6px 0 2px; }
  .seq-row { display:flex; justify-content:space-between; gap:12px; padding:6px 0; border-top:1px solid var(--line);
             font-size:15px; }
  .seq-row > span:first-child { min-width:0; overflow-wrap:anywhere; }
  .seq-row > span:last-child { flex-shrink:0; color:var(--sub); } .seq-row > span.ok { color:var(--ok); }
  .keys { display:grid; gap:8px; }
  .key { display:flex; flex-wrap:wrap; justify-content:space-between; gap:2px 12px; }
  .key .bad { color:var(--bad); font-weight:600; } .key .ok { color:var(--ok); }
  .key > span { min-width:0; overflow-wrap:anywhere; } .key > span:last-child { margin-left:auto; text-align:right; }
  footer { color:var(--sub); font-size:13px; margin:16px 4px; }
</style>
</head>
<body>
<main>
  <section class="card">
    <h1 id="headline">Loading…</h1>
    <p class="sub" id="subline"></p>
    <div id="safe" class="safe" hidden></div>
    <div id="transfer" class="twrap" hidden><div class="transfer">
      <div class="tgrid"><div></div>
        <svg viewBox="0 0 300 56" aria-hidden="true">
          <line id="leg-in" class="leg" x1="72" y1="28" x2="128" y2="28"/>
          <line id="leg-out" class="leg" x1="172" y1="28" x2="228" y2="28"/>
          <line id="flow-in" class="flow" x1="72" y1="28" x2="128" y2="28"/>
          <line id="flow-out" class="flow" x1="172" y1="28" x2="228" y2="28"/>
          <g class="ic"><rect x="32" y="6" width="36" height="5" rx="2.5"/><rect x="32" y="24" width="36" height="5" rx="2.5"/>
            <path d="M36 11v13"/><path d="M45 24a5 5 0 0 1 10 0"/><rect x="38" y="33" width="24" height="14" rx="4"/>
            <circle cx="42" cy="50" r="1.8"/><circle cx="58" cy="50" r="1.8"/></g>
          <g class="ic"><rect x="132" y="16" width="36" height="24" rx="4"/><path d="M161 21h4M161 27h4M161 33h4"/>
            <circle cx="138" cy="34" r="1.8" fill="#97c459" stroke="none"/></g>
          <g class="ic"><path d="M236 40h34a9 9 0 0 0 0-18 12 12 0 0 0-23-3 8.5 8.5 0 0 0-11 21z"/>
            <path id="t-arrow" d="M253 35v-11m-4.5 4.5l4.5-4.5 4.5 4.5"/>
            <path id="t-tick" class="tick" d="M247 30l4.5 4.5 9-9" opacity="0"/></g>
        </svg>
      </div>
      <div class="tgrid thead"><div></div><div>Scanner</div><div>Pi</div><div>GRIP</div></div>
      <div class="tgrid trow"><div class="tlab">DICOM</div><div id="t-sd"></div><div id="t-pd"></div><div id="t-gd"></div></div>
      <div class="tgrid trow last"><div class="tlab">RRDF</div><div id="t-sr"></div><div id="t-pr"></div><div id="t-gr"></div></div>
      <div class="tbar"><div id="t-bar"></div></div>
      <div class="tsum" id="t-sum"></div>
    </div></div>
    <div id="general"></div>
  </section>
  <h2>Sessions</h2>
  <div id="studies"></div>
  <h2>GRIP datasets</h2>
  <section class="card keys" id="keys"></section>
  <h2>Raspberry Pi Connect</h2>
  <section class="card keys"><div class="key"><span>Remote access</span><span id="connect"></span></div></section>
  <footer id="footer"></footer>
</main>
<script src="/app.js"></script>
</body>
</html>
"""

SCRIPT = """
"use strict";
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
function flags(parent, list) {
  for (const f of list) parent.appendChild(el("div", "flag " + f.level, f.text));
}
// The one transfer view: built once in the page, so the refresh changes only numbers and classes and a moving
// line never starts over. A number the Pi doesn't know yet shows as a dash.
function num(n) {
  return n === null ? "\u2013" : String(n);
}
// Fades and collapses (or fades in and grows) over half a second, so the sessions below glide. Under reduced
// motion, or at the first draw, it just appears or disappears.
let transferShown = null;
function showTransfer(show) {
  const box = document.getElementById("transfer");
  if (show === transferShown) return;
  const first = transferShown === null;
  transferShown = show;
  if (first || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    box.hidden = !show;
    box.style.height = box.style.opacity = "";
    return;
  }
  box.hidden = false;
  box.style.height = (show ? 0 : box.scrollHeight) + "px";
  box.style.opacity = show ? "0" : "1";
  box.getBoundingClientRect();  // start the transition from here
  box.style.height = (show ? box.scrollHeight : 0) + "px";
  box.style.opacity = show ? "1" : "0";
  box.addEventListener("transitionend", function done(e) {
    if (e.propertyName !== "height") return;
    box.removeEventListener("transitionend", done);
    if (transferShown !== show) return;  // turned round meanwhile
    box.style.height = "";
    if (!show) box.hidden = true;
  });
}
// DICOM sends already counted over from Scanner to Pi, or already there at the first draw: each plays once.
const played = new Set();
let firstDraw = true, counting = null;
function setText(id, text) { document.getElementById(id).textContent = text; }
function transfer(t, batches) {
  showTransfer(!!t);
  const fresh = batches.filter(b => !played.has(b.key));
  for (const b of fresh) played.add(b.key);
  const n = firstDraw ? 0 : fresh.reduce((sum, b) => sum + b.dicom, 0);
  firstDraw = false;
  if (counting) { counting.t = t; return; }  // the real counts follow once the count is over
  if (!t) return;
  draw(t);
  // From what was on the Pi before this send: the Pi may already show some of it, copied while it arrived.
  const from = Math.max(0, (t.pi.dicom || 0) - n);
  if (n && !matchMedia("(prefers-reduced-motion: reduce)").matches) countOver(t, n, from);
}
// A send that has all arrived: its full count under Scanner, counted over to the Pi in 1.5 s.
function countOver(t, n, from) {
  counting = {t};
  const start = performance.now();
  const step = now => {
    const moved = Math.round(n * Math.min(1, (now - start) / 1500));
    setText("t-sd", String(n - moved));
    setText("t-pd", String(from + moved));
    if (moved < n) return requestAnimationFrame(step);
    setTimeout(() => {  // the 0 stays a moment, then the real counts
      const latest = counting.t;
      counting = null;
      if (latest) draw(latest);
    }, 500);
  };
  step(start);  // at once: the real counts never show first
}
// The dots move by script, not by a CSS animation, which Safari on an iPad didn't run. They stand still under
// reduced motion, and the loop stops while no line is moving or the view is hidden.
let flowing = false;
function flow(now) {
  const moving = transferShown && document.querySelector(".flow.on");
  if (!moving || matchMedia("(prefers-reduced-motion: reduce)").matches) { flowing = false; return; }
  const offset = String(-(now / 800 * 12 % 12));
  for (const id of ["flow-in", "flow-out"]) document.getElementById(id).style.strokeDashoffset = offset;
  requestAnimationFrame(flow);
}
function draw(t) {
  const set = setText;
  set("t-sd", num(t.scanner.dicom));
  set("t-pd", num(t.pi.dicom));
  set("t-gd", num(t.grip.dicom));
  // Before a session's folder is listed, nothing of its RRDF is known.
  const unlisted = t.scanner.rrdf === null;
  set("t-sr", num(t.scanner.rrdf));
  set("t-pr", unlisted && !t.pi.rrdf ? "\u2013" : num(t.pi.rrdf));
  set("t-gr", unlisted && !t.grip.rrdf ? "\u2013" : num(t.grip.rrdf));
  document.getElementById("flow-in").classList.toggle("on", t.in);
  document.getElementById("flow-out").classList.toggle("on", t.out);
  document.getElementById("leg-in").classList.toggle("held", t.in_held);
  document.getElementById("leg-out").classList.toggle("held", t.out_held);
  if (!flowing && (t.in || t.out)) { flowing = true; requestAnimationFrame(flow); }
  const total = (t.scanner.rrdf || 0) + (t.pi.dicom || 0) + (t.pi.rrdf || 0) + (t.grip.dicom || 0) +
                (t.grip.rrdf || 0);
  const onGrip = (t.grip.dicom || 0) + (t.grip.rrdf || 0);
  const bar = document.getElementById("t-bar");
  // By bytes, and only once every count is known, so it never jumps back.
  bar.style.width = (t.bar || 0) * 100 + "%";
  bar.classList.toggle("done", t.done);
  document.getElementById("t-arrow").setAttribute("opacity", t.done ? "0" : "1");
  document.getElementById("t-tick").setAttribute("opacity", t.done ? "1" : "0");
  set("t-sum", t.bar === null ? "" : onGrip + " of " + total + " files on GRIP");
}
// Sessions whose "Show sequences" is open: the page is redrawn every 5 s, and an open list stays open.
const openLists = new Set();
function seqList(title, rows) {
  const box = el("div");
  box.appendChild(el("div", "seq-title", title));
  for (const [name, status, done] of rows) {
    const row = el("div", "seq-row");
    row.appendChild(el("span", "", name));
    row.appendChild(el("span", done ? "ok" : "", status));
    box.appendChild(row);
  }
  return box;
}
function sequences(st) {
  const det = el("details", "seq");
  det.open = openLists.has(st.id);
  det.addEventListener("toggle", () => { if (det.open) openLists.add(st.id); else openLists.delete(st.id); });
  det.appendChild(el("summary", "", "Show sequences"));
  const lists = el("div", "seq-lists");
  // A series is on GRIP once all its files are, and says so in the RRDF rows' words.
  const row = (name, done) => [name, done ? "On GRIP" : "Not on GRIP yet", done];
  if (st.series.length) lists.appendChild(seqList("DICOM series", st.series.map(x => row(
    (x.number ? x.number + " " : "") + (x.description || "(no description)"), x.total > 0 && x.on_grip === x.total))));
  if (st.rrdf_files.length) lists.appendChild(seqList("RRDF files", st.rrdf_files.map(x => row(x.name, x.on_grip))));
  det.appendChild(lists);
  return det;
}
function render(s) {
  document.getElementById("headline").textContent = s.headline;
  document.getElementById("subline").textContent = s.subline;
  const safe = document.getElementById("safe");
  safe.hidden = false;
  safe.className = "safe " + (s.badge_style || (s.safe_to_switch_off ? "yes" : "no"));
  safe.textContent = s.badge;
  const general = document.getElementById("general");
  general.replaceChildren();
  flags(general, s.general);
  transfer(s.transfer, s.batches);

  const studies = document.getElementById("studies");
  studies.replaceChildren();
  if (!s.studies.length) studies.appendChild(el("section", "card meta", "No sessions on the Pi."));
  for (const st of s.studies) {
    const card = el("section", "card");
    const head = el("div", "study-head");
    head.appendChild(el("span", "study-title", st.project ? st.session + " · " + st.project : st.session));
    head.appendChild(el("span", "meta", st.state));
    card.appendChild(head);
    card.appendChild(el("div", "meta", "ID: " + (st.patient_id.trim() ? st.patient_id : "(blank)")));
    flags(card, st.flags);
    if (st.series.length || st.rrdf_files.length) card.appendChild(sequences(st));
    studies.appendChild(card);
  }

  const keys = document.getElementById("keys");
  keys.replaceChildren();
  if (!s.keys.length) keys.appendChild(el("div", "meta", "No GRIP datasets on this Pi yet."));
  for (const k of s.keys) {
    const row = el("div", "key");
    row.appendChild(el("span", "", k.project));
    row.appendChild(el("span", k.ok ? "ok" : "bad", k.status));
    keys.appendChild(row);
  }
  const connect = document.getElementById("connect");
  connect.textContent = s.connect.text;
  connect.className = s.connect.ok ? "ok" : (s.connect.problem ? "bad" : "");
  document.getElementById("footer").textContent =
    s.site + " · updated " + s.updated + (s.free_gb !== null ? " · " + s.free_gb + " GB free" : "") +
    (s.upload_mb_s != null ? " · \u2191 " + s.upload_mb_s + " MB/s" : "");
}
let version = null;
async function refresh() {
  try {
    const r = await fetch("/api/status", {cache: "no-store"});
    if (!r.ok) return;
    const s = await r.json();
    if (version && s.version !== version) return location.reload();  // a new release: load its page
    version = s.version;
    render(s);
  } catch (e) {
    document.getElementById("headline").textContent = "Can't reach the Pi";
  }
}
refresh();
setInterval(refresh, 5000);
"""

NOT_SET_UP_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload Monitor</title>
<style>
  :root { --bg:#f2f2f7; --card:#fff; --text:#111; --sub:#6e6e73; --ok:#248a3d; --bad:#d70015; --blue:#0066cc; }
  * { box-sizing: border-box; }
  body { margin:0; padding:16px; background:var(--bg); color:var(--text);
         font: 17px/1.4 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
  main { max-width: 700px; margin: 0 auto; }
  .card { background:var(--card); border-radius:12px; padding:20px; margin-bottom:16px;
          box-shadow:0 1px 3px rgba(0,0,0,.06); }
  h1 { font-size:28px; margin:0 0 6px; }
  h2 { font-size:19px; margin:0 0 8px; }
  p { margin:0 0 10px; }
  .sub { color:var(--sub); }
  .link { overflow-wrap:anywhere; font-weight:600; }
  .ok { color:var(--ok); font-weight:600; } .bad { color:var(--bad); font-weight:600; }
</style>
</head>
<body>
<main>
  <section class="card">
    <h1>This Pi isn't set up yet</h1>
    <p class="sub">Your Hyperwheel admin sets it up over Raspberry Pi Connect, so the Pi has to sign in first.</p>
    <p id="state"></p>
  </section>
  <section class="card" id="link-card" hidden>
    <p>Send this link to your Hyperwheel admin.</p>
    <p class="link" id="link"></p>
  </section>
</main>
<script src="/setup.js"></script>
</body>
</html>
"""

NOT_SET_UP_SCRIPT = """
"use strict";
const $ = id => document.getElementById(id);
function render(s) {
  const state = $("state");
  if (s.signed_in) {
    state.className = "ok";
    state.textContent = "Raspberry Pi Connect: signed in. Your Hyperwheel admin can set up this Pi now.";
  } else {
    state.className = "";
    state.textContent = "Raspberry Pi Connect: not signed in yet. The Pi needs the scanner cable for the internet.";
  }
  $("link-card").hidden = s.signed_in;
  $("link").textContent = s.link || "The link shows here once the Pi has the internet.";
}
async function refresh() {
  try {
    const r = await fetch("/api/status", {cache: "no-store"});
    if (r.ok) render(await r.json());
  } catch (e) {
    $("state").textContent = "Can't reach the Pi";
  }
}
refresh();
setInterval(refresh, 5000);
"""
