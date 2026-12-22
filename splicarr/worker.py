"""Serial queue worker. Only a persisted submission intent may precede a POST."""

import hashlib
import json
import os
import shutil
import threading
import time
from functools import partial
from pathlib import Path

from . import media
from .disc import (
    Later,
    Review,
    StaleSelection,
    check_source,
    cut_id,
    discover,
    parse,
    require,
)

PATIENCE = 24 * 3600

# The server and the sole worker share a process. Serialize taking a decision with Undo.
request_lock = threading.Lock()


def save(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(value, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    sync_directory(path.parent)


def sync_directory(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def completed(rows):
    return bool(rows) and all(
        row.get("status") == "completed" and row.get("sizeleft") == 0 for row in rows
    )


def ready(rows):
    return completed(rows) and not any(
        row.get("trackedDownloadState") in ("importing", "imported") for row in rows
    )


def reachable(rows, remote):
    paths = [row.get("outputPath") for row in rows]
    return not all(paths) or any(Path(p).is_relative_to(remote) for p in paths)


def locate(rows, remote, local):
    paths = {row.get("outputPath") for row in rows}
    require(len(paths) == 1 and None not in paths, "missing or mixed client paths")
    root = Path(paths.pop())
    require(
        root.is_relative_to(remote) and root != remote and ".." not in root.parts,
        "unexpected download path",
    )
    mapped = local / root.relative_to(remote)
    # A linked file is an ordinary download, even when its target is not mounted here.
    linked_file = mapped.is_symlink() and not mapped.is_dir()
    require(
        linked_file or (mapped.exists() and mapped.resolve() == mapped),
        "missing or linked download path",
    )
    return mapped


def plan(app, rows, cfg, picks=None):
    root = locate(rows, app.endpoint.downloads, cfg.downloads)
    require(root.suffix.lower() != ".iso", "ISO requires review")
    discs = discover(root) if root.is_dir() else []
    require(discs or not picks, "disc left the download")
    if not discs:
        return []
    items = app.plan(rows, discs, root, picks)
    folders = {disc / "PLAYLIST" for disc in discs}
    for item in items:
        path = Path(item["playlist"])
        if path.parent not in folders:
            raise StaleSelection("playlist left the download")
        if not path.is_file() or path.suffix != ".mpls":
            raise StaleSelection("playlist missing")
        cuts = parse(path)
        cut = cut_id(cuts)
        if picks and item.get("cut") != cut:
            raise StaleSelection("chosen playlist changed")
        check_source(path, cuts)
        item["cut"] = cut
    return items


def ticket(app, token):
    return app + "-" + hashlib.sha256(token.encode()).hexdigest()[:24]


def discard(item, folder):
    """Remove a staged MKV that the library no longer needs."""
    if "output" not in item:
        return
    output = Path(item["output"])
    require(
        output.parent == folder and output.suffix == ".mkv" and output.resolve() == output,
        "unexpected staging path",
    )
    output.unlink(missing_ok=True)


def reconcile(app, item, folder, persist, heartbeat):
    if "command" in item:
        for _ in range(180):
            heartbeat()
            status = app.api(f"command/{item['command']}")["status"]
            if status not in ("queued", "started", "running"):
                break
            time.sleep(10)
        else:
            raise Later("import still running in the app")
        require(status == "completed", f"import command {status}, inspect staging")
    record = app.existing(item)
    require(
        record
        and record.get("size") == item["size"]
        and record.get("path", "").lower().endswith(".mkv"),
        "import unconfirmed, inspect library and staging",
    )
    require("command" in item, "unknown command, verify import manually")
    item.update(done="imported", fileId=record["id"])
    persist()
    discard(item, folder)


def publish(app, job, item, cfg, persist, heartbeat):
    folder = cfg.stage / job["id"]
    require(folder.resolve() == folder, "invalid staging directory")
    if not item.get("submitting"):
        if app.existing(item):
            item["done"] = "already present"
            persist()
            discard(item, folder)
            return
        source = Path(item["playlist"])
        require(
            source.is_relative_to(cfg.downloads) and source.resolve() == source, "source changed"
        )
        size, info, height = media.inspect(source, heartbeat)
        folder.mkdir(mode=0o750, exist_ok=True)
        output = folder / (item["name"] + f" - {height}p BluRay REMUX.mkv")
        require(output.parent == folder, "unsafe filename")
        require(output.resolve() == output and not output.is_symlink(), "unsafe staging path")
        if item.get("output") == str(output) and output.exists():
            require(output.is_file(), "invalid staged file")
            staged = output.stat()
            require(
                staged.st_size > 0 and staged.st_size == item.get("size", staged.st_size),
                "staged file size changed",
            )
            media.validate(source, output, info, heartbeat)
        else:
            if shutil.disk_usage(cfg.stage).free <= size * 1.15 + cfg.reserve:
                raise Later("low staging space")
            if job.pop("reason", None):
                persist()
            warnings = media.convert(source, output, info, heartbeat)
            staged = output.stat()
            item.update(output=str(output), warnings=warnings, size=staged.st_size)
            persist()
        tags = [
            t["properties"].get("language", "und") for t in info["tracks"] if t["type"] == "audio"
        ]
        remote = app.endpoint.stage / output.relative_to(cfg.stage)
        body = app.payload(item, job["token"], remote, height, app.languages(tags))
        check_queue(app, job, app.queue().get(job["token"], []))
        require(not app.existing(item), "library file appeared during remux")
        if cut_id(parse(source)) != item["cut"]:
            raise StaleSelection("playlist changed during remux")
        current = output.lstat()
        require(
            output.resolve() == output
            and os.path.samestat(current, staged)
            and current.st_size == staged.st_size
            and current.st_mtime_ns == staged.st_mtime_ns,
            "staged file changed before import",
        )
        item.update(submitting=True, size=staged.st_size)
        persist()
        item["command"] = app.api("command", body)["id"]
        persist()
    reconcile(app, item, folder, persist, heartbeat)


def identity(rows, app):
    fields = ("outputPath", app.id_field, "downloadClient", "seasonNumber", "episodeId", "title")
    # Library IDs are local to an app. A preview can predate the first live baseline.
    return [app.url, *sorted({json.dumps([r.get(k) for k in fields]) for r in rows})]


def check_queue(app, job, rows):
    """The app's queue is empty after a restart. A different release never changes back."""
    if not ready(rows):
        raise Later("waiting for the release in the app's queue")
    if identity(rows, app) != job["identity"]:
        raise StaleSelection("queue changed")


def pending(job):
    return [item for item in job.get("items", []) if not item.get("done")]


def match(item):
    return {k: item[k] for k in ("target", "episode", "playlist", "name", "cut") if k in item}


def adopt(job, items, folder):
    """Switch to a new plan. Keep results and staged files that still belong to it."""
    staged = pending(job)
    previous = job.get("items", [])
    done = [i for i in previous if i.get("done") and match(i) not in items]
    planned = [next((o for o in previous if match(o) == i), dict(i)) for i in items]
    keep = {i.get("output") for i in planned}
    require(folder.resolve() == folder, "invalid staging directory")
    for old in staged:
        if old.get("output") not in keep:
            discard(old, folder)
    job["items"] = done + planned
    job["status"] = "active"
    job.pop("replan", None)
    if "picks" not in job:
        job.pop("choices", None)


def process(app, job, rows, cfg, persist, heartbeat):
    folder = cfg.stage / job["id"]
    for item in pending(job):
        if item.get("submitting") or app.existing(item):
            publish(app, job, item, cfg, persist, heartbeat)
    if "items" not in job or pending(job):
        check_queue(app, job, rows)
        if "picks" in job:
            # Older jobs may have saved remux or submission fields in the selection.
            job["picks"] = [match(i) for i in job["picks"]]
        items = plan(app, rows, cfg, job.get("picks"))
        if "items" not in job or job.get("replan"):
            # Until a review hold is durable, a restart must still see the original approval.
            if "approved" in job and job["approved"] != items:
                job.setdefault("items", items)
                raise Review("match changed since approval, check the new plan")
            adopt(job, items, folder)
            job.pop("approved", None)
            persist()
        require(all(match(i) in items for i in pending(job)), "match changed on restart")
        for item in pending(job):
            heartbeat()
            publish(app, job, item, cfg, persist, heartbeat)
            for key in ("reason", "since", "errors"):
                job.pop(key, None)
    for key in ("reason", "since", "errors", "replan", "approved", "picks", "choices"):
        job.pop(key, None)
    job["status"] = "complete" if job["items"] else "ignored"
    persist()
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()


def record(app, token, rows):
    return {
        "id": ticket(app.app, token),
        "token": token,
        "label": rows[0].get("title", "")[:120],
        "identity": identity(rows, app),
        "status": "waiting",
        "seen": time.time(),
    }


def revision(record):
    """Detect changes to hidden queue IDs and cuts as well as visible fields."""
    if record.get("choices"):
        # A new suggestion for the same options must not invalidate a decision.
        offered = {k: v for k, v in record["choices"].items() if k not in ("suggested", "mismatch")}
        record = {**record, "choices": offered}
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def request_id(request):
    # Also support withdrawing requests written before unique IDs were introduced.
    return request.get("requestId") or revision(request)


def activate(app, job, rows, request):
    for item in pending(job):
        if item.pop("submitting", None):
            item.pop("command", None)
    for field in ("reason", "since", "errors", "approved"):
        job.pop(field, None)
    action = request["action"]
    if action in ("approve", "choose"):
        # A decision belongs to the queue the reviewer saw, even across dry runs.
        job["identity"] = request.get("identity")
        job.pop("picks", None)
        job.pop("choices", None)
        if action == "approve":
            job["approved"] = request["items"]
        else:
            job.update(picks=request["items"], choices=request["choices"])
    elif rows and not job.get("picks"):
        job["identity"] = identity(rows, app)
    job.update(status="active", replan=True, lastRequestId=request_id(request))


def apply_requests(app, jobs, groups, cfg):
    """Apply Review decisions here so that only the worker ever writes job records."""
    tokens = {ticket(app.app, token): token for token in groups}
    for file in sorted(cfg.state.glob(f"requests/{app.app}-*.json")):
        key = file.stem
        try:
            request = json.loads(file.read_text())
        except FileNotFoundError:
            continue  # Withdrawn since the directory scan.
        job = jobs.get(key)
        # A crash after saving the job can leave its consumed request on disk.
        taken = job and job.get("lastRequestId") == request_id(request)
        decided = request["action"] in ("approve", "choose")
        rows = groups.get(tokens.get(key))
        if not taken and decided and (not job or job["status"] in ("complete", "ignored")):
            if not rows:
                continue
            job = record(app, tokens[key], rows)
        eligible = (
            not taken
            and job
            and (job["status"] == "review" or decided and job["status"] == "waiting")
        )
        # Keep the lock free during the potentially slow network call.
        if eligible and any(i.get("submitting") for i in pending(job)) and app.importing():
            continue
        with request_lock:
            if not file.exists() or json.loads(file.read_text()) != request:
                continue  # Withdrawn or replaced while checking the importing app.
            if eligible:
                activate(app, job, rows, request)
                jobs[key] = job
                save(cfg.state / (key + ".json"), job)
            file.unlink()
            sync_directory(file.parent)


def preview(app, groups, cfg):
    report = []
    for token, rows in groups.items():
        if not ready(rows):
            continue
        job = {
            "id": ticket(app.app, token),
            "label": rows[0].get("title", "")[:120],
            "identity": identity(rows, app),
        }
        try:
            items = plan(app, rows, cfg)
            if not items:
                continue
            job.update(status="planned", items=items)
        except Review as error:
            job.update(status="review", reason=str(error), choices=error.choices)
        report.append(job)
    save(cfg.state / (app.app + ".preview.json"), report)
    return report


def poll(app, cfg, heartbeat):
    groups = app.queue()
    outside = {t for t, rows in groups.items() if not reachable(rows, app.endpoint.downloads)}
    app.skipped = sum(completed(groups[t]) for t in outside)
    if cfg.dry_run:
        return preview(app, {t: r for t, r in groups.items() if t not in outside}, cfg)
    baseline = cfg.state / (app.app + ".baseline.json")
    if not baseline.exists():
        require(not any(cfg.state.glob(app.app + "-*.json")), "missing baseline for existing jobs")
        # A restarted app reports an empty queue until it has asked its download clients.
        if not groups:
            return None
        excluded = [ticket(app.app, t) for t, rows in groups.items() if completed(rows)]
        save(baseline, {"url": app.url, "excluded": excluded})
        print(app.app, "excluded", len(excluded), "existing completions")
    base = json.loads(baseline.read_text())
    require(base["url"] == app.url, "changed app URL, check state")
    excluded = set(base["excluded"])
    jobs = {p.stem: json.loads(p.read_text()) for p in cfg.state.glob(app.app + "-*.json")}
    apply_requests(app, jobs, groups, cfg)
    for token, rows in groups.items():
        key = ticket(app.app, token)
        if key in excluded or key in jobs or token in outside or not completed(rows):
            continue
        jobs[key] = record(app, token, rows)
        save(cfg.state / (key + ".json"), jobs[key])
    for key, job in jobs.items():
        if job["status"] not in ("waiting", "active"):
            continue
        require(key == job["id"] == ticket(app.app, job["token"]), "invalid job ID")
        rows = groups.get(job["token"], [])
        if job["status"] == "waiting":
            if not rows:
                # Nothing has started. If the release returns, it counts as new.
                (cfg.state / (key + ".json")).unlink()
                continue
            if time.time() - job["seen"] < cfg.grace_seconds or not ready(rows):
                continue

        persist = partial(save, cfg.state / (key + ".json"), job)

        try:
            process(app, job, rows, cfg, persist, heartbeat)
        except Review as error:
            job.update(status="review", reason=str(error))
            if isinstance(error, StaleSelection):
                job.pop("picks", None)
                job.pop("choices", None)
            if error.choices:
                job["choices"] = error.choices
            persist()
        except Later as delay:
            expired = time.time() - job.setdefault("since", time.time()) > PATIENCE
            job.update(status="review" if expired else "active", reason=str(delay))
            persist()
        except Exception as error:  # noqa: BLE001 - isolate each job and retain submission state
            job["errors"] = job.get("errors", 0) + 1
            if job["errors"] >= 5:
                job.update(status="review", reason=type(error).__name__)
            print(key, "error", type(error).__name__)
            persist()
        print(key, job["status"])
    return None
