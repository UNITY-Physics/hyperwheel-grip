"""Command line: ``hyperwheel help``, ``status``, ``doctor``, ``keys``, ``scanner``, ``grip``, ``update``, ``setup``, and the
services' ``run`` and ``dashboard``. See ``cli`` for the help and for how root commands go through sudo."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from . import cli, unexpected
from .config import ConfigError, load_routing, load_site
from .dashboard import clock_synced, serve, serve_not_set_up, snapshot, strip_text
from .state import Store


def main(argv: list[str] | None = None) -> int:
    """Every command, with no traceback ever shown: see ``unexpected``."""
    return unexpected.guarded(_main, sys.argv[1:] if argv is None else list(argv))


def _main(argv: list[str]) -> int:
    if not argv or argv[0] in ("help", "-h", "--help"):
        print(cli.help_text(cli.is_admin(), cli.setup_pending()))
        return 0
    wrong = cli.problem(argv)
    if wrong:
        print(wrong)
        print()
        print(cli.help_text(cli.is_admin(), cli.setup_pending()))
        return 2
    if cli.needs_root(argv) and os.geteuid() != 0:
        return cli.run_as_root(argv)
    if argv[:1] == ["setup"]:  # runs as root, before there are site settings to read
        from . import sitesetup
        return sitesetup.main(argv[1:])
    if argv[:1] == ["first-boot"]:  # the unit that runs once on a newly flashed Pi
        from . import firstboot
        return firstboot.main(argv[1:])
    if argv[:1] == ["firewall"]:  # the unit that loads the firewall, from early in the boot
        from . import firewall
        return firewall.main(argv[1:])
    if argv[:1] == ["viewer"]:  # the service that serves Orthanc Explorer 2, also before setup
        from . import viewer
        return viewer.main(argv[1:])
    if argv[:1] == ["qc-page"]:  # the QC page's service, also before setup (it then has no datasets)
        from . import qcpage
        return qcpage.main(argv[1:])
    if argv[:1] == ["connect-watch"]:  # the unit that looks after Raspberry Pi Connect, also before setup
        from . import connect
        return connect.main(argv[1:])
    if argv[:1] == ["update"]:  # runs as root, also on a Pi that isn't set up yet
        from . import updater
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
        return updater.main(argv[1:])
    ap = argparse.ArgumentParser(prog="hyperwheel", description="Hyperwheel: scanner -> GRIP uploads")
    ap.add_argument("--site", type=Path, default=Path("/etc/hyperwheel/site.toml"))
    ap.add_argument("--routing", type=Path, default=Path("/etc/hyperwheel/routing.toml"))
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the pipeline (the hyperwheel service)")
    sub.add_parser("dashboard", help="run the Upload Monitor web page")
    sub.add_parser("status", help="show what the Upload Monitor shows, as text")
    sub.add_parser("doctor", help="check the scanner, GRIP, Orthanc, clock, disk and keys")
    datasets = sub.add_parser("datasets", help="GRIP datasets: list, add, change or remove one (as root)")
    datasets.add_argument("action", choices=["list", "add", "change", "remove"])
    scanner = sub.add_parser("scanner", help="set the scanner's RRDF password (as root)")
    scanner.add_argument("action", choices=["password"])
    qc = sub.add_parser("qc", help="visual QC: setup, reviewers (list, add, remove) and report (as root)")
    qc.add_argument("action", choices=["setup", "reviewers", "report"])
    qc.add_argument("more", nargs="*")
    uploads = sub.add_parser("uploads", help="a dataset's sessions and what of them is on GRIP, as a CSV (as root)")
    uploads.add_argument("action", choices=["report"])
    uploads.add_argument("more", nargs="*")
    grip = sub.add_parser("grip", help="show or change GRIP's address on this Pi (as root)")
    grip.add_argument("action", choices=["address"])
    sub.add_parser("update", help="updates: check, now, hold, release-hold, status, channel (as root)")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    if args.command == "dashboard" and not args.site.exists():
        serve_not_set_up()  # a newly flashed Pi: the page where it signs in to Connect
        return 0
    try:
        site = load_site(args.site)
        routing = load_routing(args.routing, test_mode=site.test_mode, grip=site.grip)
    except ConfigError as e:
        print(f"Configuration problem: {e}", file=sys.stderr)
        return 2

    if args.command == "run":
        from .service import AlreadyRunning, Service
        service = Service(site, routing)
        try:
            service.run()
        except AlreadyRunning as e:
            print(f"Not started: {e}.", file=sys.stderr)
            return 3
        return 1 if service.failed else 0
    if args.command == "dashboard":
        serve(site, routing)
        return 0
    if args.command == "datasets":
        from . import datasetscmd
        return datasetscmd.main(site, [args.action], routing_path=args.routing)
    if args.command == "scanner":
        from . import scannercmd
        return scannercmd.main(site, [args.action])
    if args.command == "qc":
        from . import qccmd
        return qccmd.main(site, [args.action, *args.more], routing_path=args.routing)
    if args.command == "uploads":
        from . import uploadsreport
        return uploadsreport.main(site, routing, args.more)
    if args.command == "grip":
        from . import gripcmd
        return gripcmd.main(site, [args.action], site_path=args.site, routing_path=args.routing)
    if args.command == "doctor":
        from . import doctor
        results, code = doctor.run(site, routing)
        doctor.print_report(site, results)
        return code

    store = Store(site.state_db, readonly=True)
    try:
        s = snapshot(store, site, routing, now=time.time(), clock_synced=clock_synced())
    finally:
        store.close()
    print(s["headline"])
    if s["subline"]:
        print(f"  {s['subline']}")
    print(f"  {s['badge']}")
    for f in s["general"]:
        print(f"  [{f['level']}] {f['text']}")
    for st in s["studies"]:
        print(f"\n{st['session']}  {st['project']}  {st['state']}")
        if text := strip_text(st["strip"]):
            print(f"  {text}")
        for f in st["flags"]:
            print(f"  [{f['level']}] {f['text']}")
    print("\nGRIP datasets:" if s["keys"] else "\nGRIP datasets: none yet")
    for k in s["keys"]:
        print(f"  {k['project']}: {k['status']}")
    print(f"\nRaspberry Pi Connect: {s['connect']['text']}")
    from .installer import VIEWER_CERT
    from .viewer import fingerprint
    print("Orthanc Explorer 2: https://192.168.99.1:8443")
    if print_fingerprint := fingerprint(Path(VIEWER_CERT)):
        print(f"  Its certificate's SHA-256 fingerprint, to compare with the browser's: {print_fingerprint}")
    from . import qc
    if qc.load_settings():
        print("QC page: https://192.168.99.1:8444/qc/ (same certificate)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
