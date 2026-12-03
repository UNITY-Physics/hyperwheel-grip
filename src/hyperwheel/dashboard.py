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
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import connect, hostkeys, reach, speed
from .config import DashboardSettings, Routing, SiteConfig
from .ids import login_from_operators_name
from .organiser import STUCK_S
from .rawpull import listing_due
from .state import DONE_FILE_STATES, PENDING_FILE_STATES, Store

log = logging.getLogger("hyperwheel.dashboard")

HEARTBEAT = "service_heartbeat"
_HIDDEN = ("unrouted", "purged", "archived")
_STATE_TEXT = {
    "receiving": "Receiving images",
    "stable": "Checking",
    "checking": "Checking",
    "held": "Held for a check. Ask your Hyperwheel admin.",
    "ready": "Waiting to upload",
    "uploading": "Uploading",
    "uploaded": "On GRIP",
}
KEY_TEXT = {
    "working": "Working",
    "rejected": "Rejected by GRIP (wrong, disabled or expired)",
    "missing": "No key stored",
    "unreadable": "Key file can't be read",
}


def _on_grip(files: list) -> int:
    return sum(f.state in ("confirmed", "deleted") for f in files)


def _strip(state: str, dicom: list, rrdf: list, raw_waiting: int, raw_pending: bool, *, scanner_down: bool,
           offline: bool, key_blocked: bool) -> dict | None:
    """Where a session's files are: on the scanner, on the Pi, on GRIP. None once everything is on GRIP.

    "in" and "out" say whether files are moving now (scanner to Pi, Pi to GRIP), "held" that files on the Pi wait
    for a person (refused by GRIP, held for a check, or no working key). DICOM starts on the Pi: the Pi can't
    count what the scanner hasn't sent. RRDF counts every file in the scanner folder from the first listing, so
    its total never counts up. A count of None isn't known yet, and an RRDF row of None means no RRDF."""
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

    dicom_row = {"in": arriving, **out(on_pi["dicom"]), "grip": _on_grip(dicom)}
    if arriving and not dicom:
        dicom_row["pi"] = None  # images arrive in Orthanc first and are counted once the session is complete
    rrdf_row = {"scanner": raw_waiting, "in": raw_pending and not scanner_down, **out(on_pi["rrdf"]),
                "grip": _on_grip(rrdf)}
    if (arriving or raw_pending) and not raw_waiting and not rrdf:
        rrdf_row["scanner"] = None  # its folder isn't listed yet
    elif not (raw_pending or raw_waiting or rrdf):
        rrdf_row = None  # no RRDF for this session
    return {"dicom": dicom_row, "rrdf": rrdf_row}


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


_RRDF_NAME = re.compile(r"^(.*)_rrdf_(\d{8}_\d{6})\.h5$")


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
                       {"number": number, "description": files[0].series_description or "",
                        "total": len(files), "on_grip": _on_grip(files)}))
    files = []
    for f in rrdf:
        m = _RRDF_NAME.match(f.name)
        files.append(((m.group(2) if m else "", f.name),
                      {"name": m.group(1) if m else f.name, "on_grip": f.state in ("confirmed", "deleted")}))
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
    return project.label if project else None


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
    cards, receiving, fetching = [], resent, False
    stuck = False  # something of a shown session isn't on GRIP and isn't waiting to upload (refused, or held)
    for s in sorted(studies, key=lambda s: (s.study_date or "", s.study_time or ""), reverse=True):
        project = routing.label(s.project) if s.project else _routed_project(routing, s.operators_name)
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
        raw_waiting = len([f for f in store.files(kind="rrdf", states=("seen",)) if f.scanner_folder == folder])
        raw_pending = site.rrdf.enabled and (raw_waiting > 0 or (listing_due(s) and bool(s.project)))
        if s.state in ("receiving", "stable", "checking"):
            receiving = True
        elif raw_pending and s.state != "held":
            fetching = True
        if s.state == "held" or any(f.state == "refused" for f in files):
            stuck = True
        flags = store.open_flags(study_id=s.id)
        key = store.key_status(s.project) if s.project else None
        strip = _strip(s.state, dicom, rrdf, raw_waiting, raw_pending, scanner_down=scanner_down, offline=offline,
                       key_blocked=bool(key and key[0] in _KEY_BLOCKED))
        series, rrdf_files = _sequences(dicom, rrdf)
        cards.append({
            "id": s.id,
            "session": _label(s.study_date, s.study_time),
            "project": project or "",
            "patient_id": s.patient_id if s.patient_id is not None else "",
            "state": _STATE_TEXT.get(s.state, s.state),
            "strip": strip,
            "flags": [{"level": f.level, "text": f.detail} for f in flags],
            "series": series,
            "rrdf_files": rrdf_files,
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
  .study-title { font-weight:600; font-size:19px; }
  .meta { color:var(--sub); font-size:15px; }
  .strip { display:grid; grid-template-columns:auto minmax(2.2em, auto) minmax(28px, 1fr) minmax(2.2em, auto)
           minmax(28px, 1fr) minmax(2.2em, auto); align-items:center; gap:6px 8px; margin-top:12px;
           max-width:560px; font-size:16px; }
  .strip .h { font-size:13px; color:var(--sub); text-align:center; }
  .strip .k { font-size:14px; font-weight:600; color:var(--sub); padding-right:4px; }
  .strip .n { text-align:center; font-weight:600; font-variant-numeric:tabular-nums; }
  .strip .n.zero { color:#aeaeb2; } .strip .n.held { color:var(--warn); }
  .strip .none { grid-column:span 5; color:var(--sub); font-size:15px; }
  .arrow { position:relative; height:2px; background:var(--line); }
  .arrow::after { content:""; position:absolute; right:-2px; top:-5px; border:6px solid transparent;
                  border-left:8px solid var(--line); border-right:0; }
  .arrow.moving { background:#b3d1f0; } .arrow.moving::after { border-left-color:#b3d1f0; }
  .dot { position:absolute; top:-4px; left:0; width:10px; height:10px; border-radius:50%; background:var(--blue);
         animation:travel 1.6s linear infinite; }
  @keyframes travel { from { left:0; } to { left:calc(100% - 10px); } }
  @media (prefers-reduced-motion: reduce) { .dot { animation:none; left:calc(50% - 5px); } }
  details.seq { margin-top:10px; }
  details.seq > summary { cursor:pointer; color:var(--blue); font-weight:600; font-size:15px; padding:8px 0; }
  .seq-lists { display:grid; grid-template-columns:repeat(auto-fit, minmax(260px, 1fr)); gap:8px 24px; }
  .seq-title { font-size:13px; text-transform:uppercase; letter-spacing:.4px; color:var(--sub); margin:6px 0 2px; }
  .seq-row { display:flex; justify-content:space-between; gap:12px; padding:6px 0; border-top:1px solid var(--line);
             font-size:15px; }
  .seq-row > span:first-child { min-width:0; overflow-wrap:anywhere; }
  .seq-row > span:last-child { flex-shrink:0; color:var(--sub); } .seq-row > span.ok { color:var(--ok); }
  .keys { display:grid; gap:8px; }
  .key { display:flex; justify-content:space-between; gap:12px; }
  .key .bad { color:var(--bad); font-weight:600; } .key .ok { color:var(--ok); }
  .key > span:first-child { flex:none; } .key > span:last-child { text-align:right; }
  footer { color:var(--sub); font-size:13px; margin:16px 4px; }
</style>
</head>
<body>
<main>
  <section class="card">
    <h1 id="headline">Loading…</h1>
    <p class="sub" id="subline"></p>
    <div id="safe" class="safe" hidden></div>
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
// Every dot keeps time with one clock, so a strip redrawn by the refresh carries on where it was.
const TRAVEL_MS = 1600;
function arrow(moving) {
  const a = el("span", "arrow" + (moving ? " moving" : ""));
  if (moving) {
    const dot = el("span", "dot");
    dot.style.animationDelay = -(performance.now() % TRAVEL_MS) + "ms";
    a.appendChild(dot);
  }
  return a;
}
function count(n, held) {
  return el("span", "n" + (n === 0 ? " zero" : "") + (held ? " held" : ""), n === null ? "\u2026" : String(n));
}
function where(n, place) {
  return n === null ? "not counted yet" : n + " " + place;
}
// Scanner -> Pi -> GRIP, with the number of files at each stage, while a session is still moving.
function strip(x) {
  const g = el("div", "strip");
  for (const h of ["", "Scanner", "", "Pi", "", "GRIP"]) g.appendChild(el("span", "h", h));
  const d = x.dicom, r = x.rrdf;
  g.append(el("span", "k", "DICOM"), el("span", "n"), arrow(d.in), count(d.pi, d.held), arrow(d.out),
           count(d.grip));
  const said = ["DICOM: " + where(d.pi, "on the Pi") + ", " + d.grip + " on GRIP"];
  if (r) {
    g.append(el("span", "k", "RRDF"), count(r.scanner), arrow(r.in), count(r.pi, r.held), arrow(r.out),
             count(r.grip));
    said.push("RRDF: " + where(r.scanner, "on the scanner") + ", " + r.pi + " on the Pi, " + r.grip + " on GRIP");
  } else {
    g.append(el("span", "k", "RRDF"), el("span", "none", "No RRDF"));
    said.push("No RRDF");
  }
  g.setAttribute("role", "img");
  g.setAttribute("aria-label", said.join(". ") + ".");
  return g;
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
  if (st.series.length) lists.appendChild(seqList("DICOM series", st.series.map(x => [
    (x.number ? x.number + " " : "") + (x.description || "(no description)"),
    x.on_grip + "/" + x.total + " on GRIP", x.total > 0 && x.on_grip === x.total])));
  if (st.rrdf_files.length) lists.appendChild(seqList("RRDF files", st.rrdf_files.map(x => [
    x.name, x.on_grip ? "On GRIP" : "Not on GRIP yet", x.on_grip])));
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
    if (st.strip) card.appendChild(strip(st.strip));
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
async function refresh() {
  try {
    const r = await fetch("/api/status", {cache: "no-store"});
    if (r.ok) render(await r.json());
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
