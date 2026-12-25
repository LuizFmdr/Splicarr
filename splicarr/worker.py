"""Serial queue worker. Only a persisted submission intent may precede a POST."""

import hashlib
import json
import os
import shutil
import threading
import time
from functools import partial
from pathlib import Path

from . import media, sidecars
from .arr import named
from .disc import (
    Gone,
    Later,
    Review,
    StaleSelection,
    check_source,
    cut_id,
    discover,
    is_dvd,
    other_discs,
    parse,
    playlists,
    require,
)

PATIENCE = 24 * 3600
# What the user picked for a job, and what there was to pick from.
DECISION = ("movie", "picks", "choices")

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


def plan(app, rows, cfg, picks=None, raw=None, chosen=None):
    root = locate(rows, app.endpoint.downloads, cfg.downloads)
    image = root.suffix.lower() == ".iso"
    require(not (image and root.is_symlink()), "linked ISO image")
    discs = discover(root) if image or root.is_dir() else []
    require(discs or not picks, "disc left the download")
    if not discs:
        return []
    try:
        items = app.plan(rows, discs, root, picks, raw, chosen)
    except Review:
        others = rest_of_release(app, raw, root, cfg) if raw and not image else []
        if not others:
            raise
        discs += others
        items = app.plan(rows, discs, root.parent, picks, raw)
    else:
        chosen = [Path(part["playlist"]) for item in items for part in parts(item)]
        if raw and not all(path.is_relative_to(root) for path in chosen):
            discs += rest_of_release(app, raw, root, cfg)
    offered = {path for disc in discs for path in playlists(disc)}
    for part in (part for item in items for part in parts(item)):
        path = Path(part["playlist"])
        if path not in offered:
            raise StaleSelection("playlist left the download")
        cuts = parse(path)
        cut = cut_id(cuts)
        if picks and part.get("cut") != cut:
            raise StaleSelection("chosen playlist changed")
        check_source(path, cuts)
        part["cut"] = cut
    return items


def rest_of_release(app, raw, root, cfg):
    """Find the other discs of a raw import. Radarr's history names only the one it took."""
    if root.parent == cfg.downloads:
        return []
    disc = Path(raw["row"]["outputPath"])
    queued = [row.get("outputPath") or "/" for rows in app.queue().values() for row in rows]
    # A download that holds only one of two discs shows that they do not belong together.
    folders = [
        folder
        for folder in other_discs(root)
        if all(
            disc.is_relative_to(path) == disc.with_name(folder.name).is_relative_to(path)
            for path in queued
        )
    ]
    try:
        return [found for folder in folders for found in discover(folder)]
    except Review:
        return []  # The disc that Radarr took can still be handled without them.


def parts(item):
    """List what to join, in order. A film split across discs has parts, all else one playlist."""
    return item.get("parts") or [item]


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


def imported(record, item):
    """Whether a library file is the MKV this item staged."""
    return (
        record
        and record.get("size") == item.get("size")
        and record.get("path", "").lower().endswith(".mkv")
    )


def reconcile(app, job, item, cfg, persist, heartbeat):
    if "command" in item and "fileId" not in item:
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
    if "fileId" not in item:
        require(
            record or not job.get("sent"),
            "Radarr removed the raw file but did not import the MKV, Retry sends it again",
        )
        require(imported(record, item), "import unconfirmed, inspect library and staging")
        # A raw import that turned into exactly this MKV leaves no doubt about who sent it.
        require("command" in item or "replaces" in item, "unknown command, verify import manually")
        item["fileId"] = record["id"]
        persist()
    if job.get("subtitles"):
        folder = cfg.state / "kept" / job["id"]
        if record and record["id"] == item["fileId"]:
            aside = sidecars.restore(app, item["target"], record, job["subtitles"], folder)
            notes = [f"Another file was already there. The old one is in {c}" for c in aside]
        else:
            notes = [f"The library file changed again. Its old subtitles are kept in {folder}"]
        item.setdefault("warnings", []).extend(notes)
    item["done"] = "imported"
    persist()
    discard(item, cfg.stage / job["id"])


def publish(app, job, item, cfg, persist, heartbeat):
    folder = cfg.stage / job["id"]
    require(folder.resolve() == folder, "invalid staging directory")
    if not item.get("submitting") and "fileId" not in item:
        found = blocker(app, job, item)
        if found and "replaces" in item:
            item["fileId"] = found["id"]  # An earlier attempt got through after all.
            return reconcile(app, job, item, cfg, persist, heartbeat)
        if found:
            item["done"] = "already present"
            persist()
            discard(item, folder)
            return
        source, *more = (Path(part["playlist"]) for part in parts(item))
        for path in (source, *more):
            require(path.is_relative_to(cfg.downloads) and path.resolve() == path, "source changed")
        size, info, height = media.inspect(source, heartbeat, more)
        folder.mkdir(mode=0o750, exist_ok=True)
        kind = "DVD" if is_dvd(source) else "BluRay"
        output = folder / (item["name"] + f" - {height}p {kind} REMUX.mkv")
        require(output.parent == folder, "unsafe filename")
        require(output.resolve() == output and not output.is_symlink(), "unsafe staging path")
        if item.get("output") == str(output) and output.exists():
            require(output.is_file(), "invalid staged file")
            staged = output.stat()
            require(
                staged.st_size > 0 and staged.st_size == item.get("size", staged.st_size),
                "staged file size changed",
            )
            media.validate(source, output, info, heartbeat, more)
        else:
            if shutil.disk_usage(cfg.stage).free <= size * 1.15 + cfg.reserve:
                raise Later("low staging space")
            job.pop("reason", None)
            item["sourceSize"] = size
            persist()
            warnings = media.convert(source, output, info, heartbeat, more)
            staged = output.stat()
            item.update(output=str(output), warnings=warnings, size=staged.st_size)
            persist()
        tags = [
            t["properties"].get("language", "und") for t in info["tracks"] if t["type"] == "audio"
        ]
        remote = app.endpoint.stage / output.relative_to(cfg.stage)
        body = app.payload(item, job["token"], remote, height, app.languages(tags))
        subtitles = check_release(app, job, cfg)
        if "raw" in job:
            aside = cfg.state / "kept" / job["id"]
            kept = sidecars.keep(subtitles, item["replaces"], aside)
            # The remux and the copies took a while. Everything the approval covers has to hold.
            plan(app, [job["raw"]["row"]], cfg, job["picks"], job["raw"])
            if sidecars.keep(check_release(app, job, cfg), item["replaces"], aside) != kept:
                raise Later("the external subtitles are changing")
            # A second attempt may still owe the subtitles that went with the first.
            owed = [entry for entry in job.get("subtitles", []) if entry not in kept]
            job["subtitles"] = kept + owed
        if any(cut_id(parse(Path(part["playlist"]))) != part["cut"] for part in parts(item)):
            raise StaleSelection("playlist changed during remux")
        current = output.lstat()
        require(
            output.resolve() == output
            and os.path.samestat(current, staged)
            and current.st_size == staged.st_size
            and current.st_mtime_ns == staged.st_mtime_ns,
            "staged file changed before import",
        )
        # Radarr replaces whatever is there, so nothing slow may come after this check.
        require(not blocker(app, job, item), "library file appeared during remux")
        if "raw" in job:
            job["sent"] = True
        item.update(submitting=True, size=staged.st_size)
        persist()
        item["command"] = app.api("command", body)["id"]
        persist()
    reconcile(app, job, item, cfg, persist, heartbeat)


def identity(rows, app):
    fields = ("outputPath", app.id_field, "downloadClient", "seasonNumber", "episodeId", "title")
    # Library IDs are local to an app. A preview can predate the first live baseline.
    return [app.url, *sorted({json.dumps([r.get(k) for k in fields]) for r in rows})]


def check_queue(app, job, rows):
    """The app's queue is empty after a restart. A different release never changes back."""
    if not ready(rows):
        raise Later("waiting for the release in the app's queue")
    if "movie" in job:
        target = job["movie"]["target"]
        if {row.get("movieId") or target for row in rows} != {target}:
            raise StaleSelection("Radarr now matches this release to another movie")
        if named(app.film(target)) != job["movie"]["name"]:
            raise StaleSelection("the chosen movie was renamed in Radarr")
        # The user chose while there was no match. The same match from Radarr is no change.
        rows = [{**row, "movieId": None} if row.get("movieId") else row for row in rows]
    if identity(rows, app) != job["identity"]:
        raise StaleSelection("queue changed")


def blocker(app, job, item):
    """The library file that rules out an import. A raw import may go once that is approved."""
    found = app.existing(item)
    raw = item.get("replaces")
    if not raw:
        return found
    # Radarr deletes the old file before it copies. After a failed import there may be none.
    if job.get("sent") and (not found or imported(found, item)):
        return found
    if not found or {key: found.get(key) for key in raw} != raw:
        raise StaleSelection("library file changed since the raw import")
    return None


def check_raw(app, job, cfg, rows):
    """Recheck the download, the stream Radarr took from it and the library file.

    Returns the external subtitles that Radarr would delete or orphan with that file.
    """
    raw = job["raw"]
    folder = Path(raw["row"]["outputPath"])
    clients = app.endpoint.clients
    require(
        not clients or raw["row"]["downloadClient"] in clients,
        "this download client is not enabled in Splicarr",
    )
    # The queue usually forgets an imported download. If not, it must still tell the same story.
    require(
        not rows
        or completed(rows)
        and all(
            row.get("movieId") in (None, 0, raw["row"]["movieId"])
            and folder.is_relative_to(row.get("outputPath") or "/")
            for row in rows
        ),
        "the queue shows another state or movie for this download",
    )
    root = locate([raw["row"]], app.endpoint.downloads, cfg.downloads)
    clip = root if root.is_file() else root / "BDMV" / "STREAM" / (raw["clip"] + ".m2ts")
    require(
        clip.is_file() and clip.stat().st_size == raw["file"]["size"],
        "the download no longer holds the stream Radarr imported",
    )
    require(
        not Path(raw["file"]["path"]).is_relative_to(folder),
        "the library file is part of the download",
    )
    item = {"target": raw["row"]["movieId"], "replaces": raw["file"]}
    blocker(app, job, item)
    if not app.existing(item):
        return []
    return sidecars.find(app, item["target"], raw["file"], cfg.library)


def check_release(app, job, cfg, rows=None):
    if rows is None:
        rows = app.queue().get(job["token"], [])
    return check_raw(app, job, cfg, rows) if "raw" in job else check_queue(app, job, rows)


def pending(job):
    return [item for item in job.get("items", []) if not item.get("done")]


def match(item):
    keys = ("target", "episode", "playlist", "parts", "name", "cut", "replaces")
    return {k: item[k] for k in keys if k in item}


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
    if not job.keys() & {"picks", "movie"}:
        job.pop("choices", None)


def process(app, job, rows, cfg, persist, heartbeat):
    folder = cfg.stage / job["id"]
    raw = job.get("raw")
    chosen = job.get("movie")
    movie = raw and raw["row"]["movieId"]
    if not raw and (chosen or job.get("replan")):
        matched = next((row["movieId"] for row in rows if row.get("movieId")), None)
        movie = matched or chosen and chosen["target"]
    if raw and "picks" not in job:
        # A new plan covers the file as it is now, also with an MKV that is already staged.
        raw["file"] = app.raw_file(movie, raw["file"]["id"]) or raw["file"]
        for item in pending(job):
            if item["target"] == movie:
                item["replaces"] = raw["file"]
    for item in pending(job):
        try:
            settled = item.get("submitting") or "fileId" in item or blocker(app, job, item)
        except Gone:
            continue  # The plan below no longer has this movie, or says that it is gone.
        if settled:
            publish(app, job, item, cfg, persist, heartbeat)
    # Items for another movie can be left from before the user or Radarr named this one.
    unplanned = movie and all(item["target"] != movie for item in job.get("items", []))
    if "items" not in job or pending(job) or unplanned:
        check_release(app, job, cfg, rows)
        if "picks" in job:
            # Older jobs may have saved remux or submission fields in the selection.
            job["picks"] = [match(i) for i in job["picks"]]
        items = plan(app, [raw["row"]] if raw else rows, cfg, job.get("picks"), raw, chosen)
        if (
            raw
            and "picks" not in job
            # Retry asked first, and this is still the file it named.
            and (job.pop("confirmed", None) == raw["file"] or cfg.replace_raw)
        ):
            job.update(picks=items, replan=True)
        if raw and "picks" not in job:
            # Nothing gives up a library file until the user has agreed to that.
            adopt(job, items, folder)
            for key in ("reason", "since", "errors"):
                job.pop(key, None)
            job["status"] = "planned"
            persist()
            return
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
    for key in ("reason", "since", "errors", "replan", "approved", "confirmed", *DECISION):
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
    """Detect changes to hidden queue IDs and cuts as well as visible fields.

    The movies to pick from follow the library and say nothing about the release.
    """
    if "movies" in (record.get("choices") or {}):
        offered = {k: v for k, v in record["choices"].items() if k != "movies"}
        record = {**record, "choices": offered}
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def request_id(request):
    # Also support withdrawing requests written before unique IDs were introduced.
    return request.get("requestId") or revision(request)


def activate(app, job, rows, request):
    for item in pending(job):
        if item.pop("submitting", None):
            item.pop("command", None)
    for field in ("reason", "since", "errors", "approved", "confirmed"):
        job.pop(field, None)
    if "confirmed" in request:
        job["confirmed"] = request["confirmed"]
    action = request["action"]
    if action in ("approve", "choose"):
        # A decision belongs to the queue the reviewer saw, even across dry runs.
        job["identity"] = request.get("identity")
        for field in DECISION:
            job.pop(field, None)
        if action == "choose":
            job["choices"] = request["choices"]
            if "movie" in request:
                job["movie"] = request["movie"]
            if request.get("items"):
                job["picks"] = request["items"]
        elif "raw" in job:
            job["picks"] = request["items"]
        else:
            job["approved"] = request["items"]
    elif rows and not job.get("picks"):
        job["identity"] = identity(rows, app)
        if "movie" in job and {row.get("movieId") for row in rows} == {job["movie"]["target"]}:
            # Radarr agrees by now, so there is nothing left to choose.
            del job["movie"]
            job.pop("choices", None)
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
            and (job["status"] == "review" or decided and job["status"] in ("waiting", "planned"))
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


def reopen(app, raw, old):
    """Start a job over for a raw import, keeping only staged files and unsettled submissions."""
    row = raw["row"]
    job = {**record(app, row["downloadId"], [row]), "status": "active", "raw": raw}
    job.update({key: old[key] for key in ("lastRequestId", "subtitles") if key in old})
    if items := pending(old):
        for item in items:
            if item.pop("fileId", None):  # That import went through. This is about the next one.
                item.pop("submitting", None)
                item.pop("command", None)
        job["items"] = items
        job["sent"] = any(i.get("submitting") and i["target"] == row["movieId"] for i in items)
    return job


def find_raw_imports(app, cfg, file, excluded, jobs):
    """Radarr can finish a download and import a bare stream or image between two polls."""
    seen = json.loads(file.read_text())
    events = app.api("history/since", date=seen[0])
    events = [e for e in events if [e["date"], e["id"]] > seen]
    for event in events:
        raw = app.raw_import(event)
        if not raw:
            continue
        key = ticket(app.app, event["downloadId"])
        old = jobs.get(key)
        if old is None and key in excluded or old and old.get("raw") == raw:
            continue
        jobs[key] = reopen(app, raw, old or {})
        save(cfg.state / (key + ".json"), jobs[key])
    if events:
        save(file, max([e["date"], e["id"]] for e in events))


def preview(app, groups, cfg):
    report = []
    for token, rows in groups.items():
        live = cfg.state / (ticket(app.app, token) + ".json")
        # A raw import already has its own live entry in Review.
        if not ready(rows) or live.exists() and "raw" in json.loads(live.read_text()):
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
    history = cfg.state / (app.app + ".history.json")
    if not app.tv and not history.exists():
        # Live mode starts now, or started when an older version wrote its baseline.
        start = baseline.stat().st_mtime if baseline.exists() else time.time()
        save(history, [time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)), 0])
    jobs = {p.stem: json.loads(p.read_text()) for p in cfg.state.glob(app.app + "-*.json")}
    base = {"url": app.url, "excluded": []}
    if baseline.exists():
        base = json.loads(baseline.read_text())
    else:
        # Raw imports are found without the queue.
        require(all("raw" in j for j in jobs.values()), "missing baseline for existing jobs")
        # A restarted app reports an empty queue until it has asked its download clients.
        if groups:
            base["excluded"] = [ticket(app.app, t) for t, r in groups.items() if completed(r)]
            save(baseline, base)
            print(app.app, "excluded", len(base["excluded"]), "existing completions")
    require(base["url"] == app.url, "changed app URL, check state")
    excluded = set(base["excluded"])
    failure = None
    if not app.tv:
        try:
            find_raw_imports(app, cfg, history, excluded, jobs)
        except Exception as error:  # noqa: BLE001 - report it once the queue has been handled
            failure = error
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
                for key in DECISION:
                    job.pop(key, None)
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
    if failure:
        raise failure
    return None
