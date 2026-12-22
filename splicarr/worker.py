"""Serial queue worker. Only a persisted submission intent may precede a POST."""

import hashlib
import json
import os
import shutil
import time
from functools import partial
from pathlib import Path

from . import media
from .disc import Review, check_source, discover, require


def save(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(value, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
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


def locate(rows, remote, local):
    paths = {row.get("outputPath") for row in rows}
    require(len(paths) == 1 and None not in paths, "missing or mixed client paths")
    root = Path(paths.pop())
    require(
        root.is_relative_to(remote) and root != remote and ".." not in root.parts,
        "unexpected download path",
    )
    mapped = local / root.relative_to(remote)
    require(mapped.resolve() == mapped and mapped.exists(), "missing or linked download path")
    return mapped


def plan(app, rows, cfg):
    root = locate(rows, app.endpoint.downloads, cfg.downloads)
    require(root.suffix.lower() != ".iso", "ISO requires review")
    if not root.is_dir():
        return []
    discs = discover(root)
    if not discs:
        return []
    items = app.plan(rows, discs, root)
    for item in items:
        check_source(Path(item["playlist"]))
    return items


def ticket(app, token):
    return app + "-" + hashlib.sha256(token.encode()).hexdigest()[:24]


def reconcile(app, item, folder, persist, heartbeat):
    if "command" in item:
        for _ in range(180):
            heartbeat()
            status = app.api(f"command/{item['command']}")["status"]
            if status not in ("queued", "started", "running"):
                break
            time.sleep(10)
        require(status == "completed", "import command failed or timed out, inspect staging")
    record = app.existing(item)
    require(
        record
        and record.get("size") == item["size"]
        and record.get("path", "").lower().endswith(".mkv"),
        "import unconfirmed, inspect library and staging",
    )
    require("command" in item, "unknown command, verify import manually")
    output = Path(item["output"])
    require(
        output.parent == folder and output.suffix == ".mkv" and output.resolve() == output,
        "unexpected staging path",
    )
    item.update(done="imported", fileId=record["id"])
    persist()
    output.unlink(missing_ok=True)


def publish(app, job, item, cfg, persist, heartbeat):
    if item.get("done"):
        return
    folder = cfg.stage / job["id"]
    require(folder.resolve() == folder, "invalid staging directory")
    if not item.get("submitting"):
        if app.existing(item):
            item["done"] = "already present"
            persist()
            return
        source = Path(item["playlist"])
        require(
            source.is_relative_to(cfg.downloads) and source.resolve() == source, "source changed"
        )
        size, info, height = media.inspect(source, heartbeat)
        require(shutil.disk_usage(cfg.stage).free > size * 1.15 + cfg.reserve, "low staging space")
        folder.mkdir(mode=0o750, exist_ok=True)
        output = folder / (item["name"] + f" - {height}p BluRay REMUX.mkv")
        require(output.parent == folder, "unsafe filename")
        tags = media.convert(source, output, info, heartbeat)
        item["output"] = str(output)
        persist()
        remote = app.endpoint.stage / output.relative_to(cfg.stage)
        body = app.payload(item, job["token"], remote, height, app.languages(tags))
        rows = app.queue().get(job["token"])
        require(
            ready(rows) and identity(rows, app) == job["identity"], "queue changed during remux"
        )
        require(not app.existing(item), "library file appeared during remux")
        item.update(submitting=True, output=str(output), size=output.stat().st_size)
        persist()
        item["command"] = app.api("command", body)["id"]
        persist()
    reconcile(app, item, folder, persist, heartbeat)


def identity(rows, app):
    fields = ("outputPath", app.id_field, "downloadClient", "seasonNumber", "episodeId", "title")
    return sorted({json.dumps([r.get(k) for k in fields]) for r in rows})


def process(app, job, rows, cfg, persist, heartbeat):
    for item in job.get("items", []):
        if item.get("submitting") and not item.get("done"):
            publish(app, job, item, cfg, persist, heartbeat)
    if "items" not in job or any(not i.get("done") for i in job["items"]):
        require(ready(rows) and identity(rows, app) == job["identity"], "queue missing or changed")
        items = plan(app, rows, cfg)
        if "items" not in job:
            job.update(items=items, status="active")
            persist()
        for item in job["items"]:
            if item.get("done"):
                continue
            if "output" in item:
                raise Review("interrupted before submission, inspect staged MKV")
            require(item in items, "match changed on restart")
            heartbeat()
            publish(app, job, item, cfg, persist, heartbeat)
    job["status"] = "complete" if job["items"] else "ignored"
    persist()
    folder = cfg.stage / job["id"]
    if folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()


def preview(app, groups, cfg):
    report = []
    for token, rows in groups.items():
        if not ready(rows):
            continue
        job = {"id": ticket(app.app, token), "label": rows[0].get("title", "")[:120]}
        try:
            items = plan(app, rows, cfg)
            if not items:
                continue
            job.update(status="planned", items=items)
        except Review as error:
            job.update(status="review", reason=str(error))
        report.append(job)
    save(cfg.state / (app.app + ".preview.json"), report)
    return report


def poll(app, cfg, heartbeat):
    groups = app.queue()
    if cfg.dry_run:
        return preview(app, groups, cfg)
    baseline = cfg.state / (app.app + ".baseline.json")
    if not baseline.exists():
        require(not any(cfg.state.glob(app.app + "-*.json")), "missing baseline for existing jobs")
        excluded = [ticket(app.app, t) for t, rows in groups.items() if completed(rows)]
        save(baseline, {"url": app.url, "excluded": excluded})
        print(app.app, "excluded", len(excluded), "existing completions")
    base = json.loads(baseline.read_text())
    require(base["url"] == app.url, "changed app URL, check state")
    excluded = set(base["excluded"])
    jobs = {p.stem: json.loads(p.read_text()) for p in cfg.state.glob(app.app + "-*.json")}
    for token, rows in groups.items():
        key = ticket(app.app, token)
        if key in excluded or key in jobs or not completed(rows):
            continue
        jobs[key] = {
            "id": key,
            "token": token,
            "label": rows[0].get("title", "")[:120],
            "identity": identity(rows, app),
            "status": "waiting",
            "seen": time.time(),
        }
        save(cfg.state / (key + ".json"), jobs[key])
    for key, job in jobs.items():
        if job["status"] not in ("waiting", "active"):
            continue
        require(key == job["id"] == ticket(app.app, job["token"]), "invalid job ID")
        rows = groups.get(job["token"], [])
        if job["status"] == "waiting":
            if not rows:
                job.update(status="ignored")
                save(cfg.state / (key + ".json"), job)
                continue
            if time.time() - job["seen"] < cfg.grace_seconds or not ready(rows):
                continue

        persist = partial(save, cfg.state / (key + ".json"), job)

        try:
            process(app, job, rows, cfg, persist, heartbeat)
        except Review as error:
            job.update(status="review", reason=str(error))
            persist()
        except Exception as error:  # noqa: BLE001 - isolate each job and retain submission state
            job["errors"] = job.get("errors", 0) + 1
            if job["errors"] >= 5:
                job.update(status="review", reason=type(error).__name__)
            print(key, "error", type(error).__name__)
            persist()
        print(key, job["status"])
