"""Typed worker configuration. Explicit environment settings take priority."""

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Endpoint:
    name: str
    url: str
    key_file: Path
    downloads: Path
    stage: Path
    clients: tuple[str, ...]
    secret: str = field(default="", repr=False)


@dataclass(frozen=True)
class Settings:
    apps: tuple[Endpoint, ...]
    downloads: Path
    stage: Path
    state: Path
    dry_run: bool
    poll_seconds: int
    grace_seconds: int
    reserve: int
    library: tuple[Path, ...]
    replace_raw: bool


@dataclass(frozen=True)
class Subtitles:
    library: tuple[Path, ...]
    fix: bool
    bazarr_url: str
    bazarr_key_file: Path
    whisper_url: str
    since: float = 0


def path(key, default, values=os.environ):
    value = Path(values.get(key, default))
    if not value.is_absolute() or ".." in value.parts or value == Path(value.anchor):
        raise ValueError(f"{key} must be an absolute path below /")
    return value


def number(key, default, minimum=0, values=os.environ):
    raw = values.get(key, str(default))
    if not raw.isdecimal() or int(raw) < minimum:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return int(raw)


APPS = ("SONARR", "RADARR")


def read_preferences():
    file = path("STATE", "/state") / "private" / "settings.json"
    return json.loads(file.read_text()) if file.exists() else {"revision": 0}


def options(prefs):
    defaults = {
        "DRY_RUN": "true",
        "POLL_SECONDS": "90",
        "GRACE_SECONDS": "120",
        "RESERVE_GIB": "20",
        "REPLACE_RAW": "false",
    }
    for name in APPS:
        defaults.update(
            {
                name + "_URL": "",
                name + "_DOWNLOADS": os.getenv("DOWNLOADS", "/downloads"),
                name + "_STAGE": os.getenv("STAGE", "/stage"),
                name + "_CLIENTS": "",
            }
        )
    return {key: os.getenv(key, prefs.get(key, default)) for key, default in defaults.items()}


def subtitles():
    """Subtitle checks are set by environment only. None means they are off."""
    mode = os.getenv("SUBTITLES", "off").lower()
    if mode not in ("off", "check", "fix"):
        raise ValueError("SUBTITLES must be off, check or fix")
    if mode == "off":
        return None
    library = tuple(
        path("LIBRARY", "/library", {"LIBRARY": part})
        for part in os.getenv("LIBRARY", "/library").split(":")
    )
    for root in library:
        if not root.is_dir():
            raise ValueError(f"Missing LIBRARY directory {root}")
    url = os.getenv("BAZARR_URL", "").strip()
    if url and urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("Invalid BAZARR_URL")
    whisper = os.getenv("WHISPER_URL", "").strip()
    if whisper and (urlsplit(whisper).scheme != "tcp" or not urlsplit(whisper).port):
        raise ValueError("WHISPER_URL must look like tcp://host:10300")
    key = path("BAZARR_KEY_FILE", "/keys/bazarr")
    since = os.getenv("SUBTITLES_SINCE", "").strip()
    try:
        moment = datetime.fromisoformat(since).timestamp() if since else 0
    except ValueError:
        raise ValueError("SUBTITLES_SINCE must be a date like 2026-12-31") from None
    return Subtitles(library, mode == "fix", url, key, whisper, moment)


def settings(prefs=None, *, allow_empty=False):
    if prefs is None:
        prefs = read_preferences()
    values = options(prefs)
    for key in ("DRY_RUN", "REPLACE_RAW"):
        if values[key].lower() not in ("true", "false"):
            raise ValueError(f"{key} must be true or false")
    downloads = path("DOWNLOADS", "/downloads")
    stage = path("STAGE", "/stage")
    state = path("STATE", "/state")
    roots = (downloads, stage, state)
    for root in roots:
        if root.resolve() != root or not root.is_dir():
            raise ValueError(f"Missing directory or symlink in {root}")
        if sum(root.is_relative_to(other) for other in roots) != 1:
            raise ValueError("DOWNLOADS, STAGE and STATE must be separate directories")
    apps = []
    for name in APPS:
        url = values[name + "_URL"].strip().rstrip("/")
        if not url:
            continue
        parsed = urlsplit(url)
        if any(c.isspace() for c in url) or parsed.port == 0:
            raise ValueError(f"Invalid {name}_URL")
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"Provide a base {name}_URL without credentials, query or fragment")
        clients = tuple(c.strip() for c in values[name + "_CLIENTS"].split(",") if c.strip())
        source = path(name + "_DOWNLOADS", downloads, values)
        dest = path(name + "_STAGE", stage, values)
        if source.is_relative_to(dest) or dest.is_relative_to(source):
            raise ValueError(f"{name} downloads and staging paths overlap")
        apps.append(
            Endpoint(
                name.lower(),
                url,
                path(name + "_KEY_FILE", "/keys/" + name.lower()),
                source,
                dest,
                clients,
                "" if name + "_URL" in os.environ else prefs.get(name + "_KEY", ""),
            )
        )
    if not apps and not allow_empty:
        raise ValueError("Set SONARR_URL or RADARR_URL")
    return Settings(
        tuple(apps),
        downloads,
        stage,
        state,
        values["DRY_RUN"].lower() == "true",
        number("POLL_SECONDS", 90, 10, values),
        number("GRACE_SECONDS", 120, values=values),
        number("RESERVE_GIB", 20, values=values) * 1024**3,
        tuple(Path(part) for part in os.getenv("LIBRARY", "/library").split(":") if part),
        values["REPLACE_RAW"].lower() == "true",
    )
