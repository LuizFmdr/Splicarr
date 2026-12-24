"""Splicarr worker and command-line interface."""

import argparse
import fcntl
import json
import os
import threading
import time

from . import subtitles
from .arr import Arr
from .config import number, path, settings
from .config import subtitles as subtitle_settings
from .disc import Review
from .web import Server
from .worker import parts, poll


def show(job):
    print(job["id"], job["status"], json.dumps(job["label"]), json.dumps(job.get("reason", "")))
    if "raw" in job:
        print("  raw import", json.dumps(job["raw"]["file"]["path"]))
    for item in job.get("items", []):
        state = item.get("done") or ("check import" if item.get("submitting") else "pending")
        sources = " + ".join(json.dumps(part["playlist"]) for part in parts(item))
        print(" ", state, json.dumps(item["name"]), "<-", sources)
        for warning in item.get("warnings", []):
            print("   ", json.dumps(warning))
        if item.get("output"):
            print(
                "    staged path",
                json.dumps(item["output"]),
                "command",
                item.get("command", "unknown"),
            )


def status(state, review_only):
    for name in ("sonarr", "radarr"):
        ok = state / (name + ".ok")
        if ok.exists():
            print(name, "last poll", time.ctime(ok.stat().st_mtime))
            if int(ok.read_text() or 0):
                print(name, "skipped outside the mapped downloads path:", ok.read_text())
        preview = state / (name + ".preview.json")
        if preview.exists():
            print(name, "dry run as of", time.ctime(preview.stat().st_mtime))
            for job in json.loads(preview.read_text()):
                if not review_only or job["status"] == "review":
                    show(job)
        print(name, "live jobs")
        for file in sorted(state.glob(name + "-*.json")):
            job = json.loads(file.read_text())
            # A live plan is a raw import that waits for an approval.
            held = job["status"] in ("review", "planned")
            if held or (not review_only and job["status"] != "ignored"):
                show(job)


def main():
    parser = argparse.ArgumentParser(description="Splicarr Blu-ray and DVD worker")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=("serve", "once", "status", "review", "health", "subtitles"),
    )
    parser.add_argument(
        "folder", nargs="?", help="with subtitles: check this folder now instead of reporting"
    )
    args = parser.parse_args()
    os.umask(0o027)
    state = path("STATE", "/state")
    beat = state / "heartbeat"
    if args.command == "health":
        return int(not beat.exists() or time.time() - beat.stat().st_mtime > 360)
    if args.command in ("status", "review"):
        status(state, args.command == "review")
        return 0
    if args.command == "subtitles":
        if not args.folder:
            subtitles.report(state)
            return 0
        cfg = subtitle_settings()
        if not cfg:
            raise ValueError("Set SUBTITLES to check or fix")
        folder = path("folder", None, {"folder": args.folder})
        if not any(folder.is_relative_to(root) for root in cfg.library) or not folder.is_dir():
            raise ValueError("The folder must be inside LIBRARY")
        return int(not all(subtitles.scan(subtitles.checker(cfg, state), [folder])))
    subs = subtitle_settings() if args.command == "serve" else None
    port = number("WEB_PORT", 0) if args.command == "serve" else 0
    if port > 65535:
        raise ValueError("Invalid WEB_PORT")
    settings(allow_empty=bool(port or subs))
    wake = threading.Event()
    errors = {}
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if port:
            file = path("WEB_PASSWORD_FILE", "/keys/web")
            password = (os.getenv("WEB_PASSWORD") or file.read_text()).strip()
            server = Server((os.getenv("WEB_BIND", "127.0.0.1"), port), password, wake, errors)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            print("Splicarr UI listening on port", port)
        if subs:
            threading.Thread(target=subtitles.watch, args=(subs, state), daemon=True).start()
        while True:
            wake.clear()
            cfg = settings(allow_empty=bool(port or subs))
            failed = False
            for endpoint in cfg.apps:
                if wake.is_set():
                    break
                beat.touch()
                try:
                    app = Arr(endpoint)
                    report = poll(app, cfg, beat.touch)
                    (state / (app.app + ".ok")).write_text(str(app.skipped))
                    errors.pop(app.app, None)
                    if report is not None and args.command == "once":
                        for job in report:
                            show(job)
                except Exception as error:  # noqa: BLE001 - keep the other queue polling during outages
                    failed = True
                    errors[endpoint.name] = (
                        str(error) if isinstance(error, Review) else type(error).__name__
                    )
                    print(
                        endpoint.name,
                        "poll failed",
                        errors[endpoint.name],
                        getattr(error, "code", ""),
                    )
            if args.command == "once":
                return int(failed)
            remaining = cfg.poll_seconds
            while remaining:
                beat.touch()
                interval = min(remaining, 60)
                if wake.wait(interval):
                    break
                remaining -= interval


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BlockingIOError:
        raise SystemExit("Another worker is using this state directory") from None
    except (OSError, ValueError) as error:
        raise SystemExit(f"Startup failed: {error}") from None
