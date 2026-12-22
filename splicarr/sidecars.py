"""Keep external subtitles when Radarr replaces a library file.

Radarr deletes the subtitles and other extras it tracks for the old file, for good unless it has a
recycle bin. It leaves other subtitles under the old name, where players no longer find them.
"""

import filecmp
import hashlib
import os
import shutil
from pathlib import Path

from .disc import Later, require

SUFFIXES = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".smi"}


def named_after(path, video):
    return path.parent == video.parent and path.name.startswith(video.stem + ".")


def find(app, target, file, library):
    """List what would go with a library file. Hold when it could not be put back."""
    video = Path(file["path"])

    def listing(folder):
        files = app.api("filesystem", path=f"{folder}/", includeFiles="true")["files"]
        return {folder / f["name"]: f["size"] for f in files}

    beside = listing(video.parent)
    require(beside.get(video) == file["size"], "the library folder does not show the raw import")
    found = {p for p in beside if named_after(p, video) and p.suffix.lower() in SUFFIXES}
    folder = Path(app.api(f"movie/{target}")["path"])
    for extra in app.api("extrafile", movieId=target):
        path = folder / extra["relativePath"]
        # Radarr writes metadata again. It can still list a file that somebody has deleted.
        if (
            extra["type"] != "metadata"
            and extra.get("movieFileId") == file["id"]
            and (path.is_file() or path in listing(path.parent))
        ):
            found.add(path)
    require(
        not found
        or any(video.is_relative_to(root) for root in library)
        and visible(file)
        and all(p.is_file() and os.access(p.parent, os.W_OK) for p in found)
        and os.access(video.parent, os.W_OK),
        "external subtitles or extras would be lost, mount the library read-write at the path"
        " Radarr uses and set LIBRARY to it",
    )
    return sorted(found)


def visible(file):
    """Whether the worker sees the same library file as Radarr."""
    path = Path(file["path"])
    return path.is_file() and path.stat().st_size == file["size"]


def keep(files, old, folder):
    """Copy the files aside. Different versions of one subtitle never share a copy."""
    kept = []
    for file in files:
        mark = hashlib.sha256(str(file).encode() + b"\0" + file.read_bytes()).hexdigest()[:16]
        copy = folder / mark / file.name
        # An earlier attempt can have left the copy, which is as read-only as its original.
        if not copy.is_file() or not filecmp.cmp(file, copy, shallow=False):
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, copy)
            with copy.open("rb") as stream:
                os.fsync(stream.fileno())
            require(filecmp.cmp(file, copy, shallow=False), "could not copy external subtitles")
        kept.append({"old": old, "path": str(file), "copy": str(copy)})
    return kept


def restore(app, target, new, kept, folder):
    """Put the copies next to the new file, under its name. Never overwrite a subtitle.

    Returns the copies that stay aside because another subtitle has their place.
    """
    # Radarr deletes in the background, and the old and new subtitle can share one name. After a
    # failed import the copies can come from more than one old file.
    gone = {entry["old"]["id"] for entry in kept}
    if any(e.get("movieFileId") in gone for e in app.api("extrafile", movieId=target)):
        raise Later("Radarr is still removing the old file")
    if not visible(new):
        raise Later("waiting for the library mount to put the external subtitles back")
    after = Path(new["path"])
    aside = []
    for entry in kept:
        video, path, copy = Path(entry["old"]["path"]), Path(entry["path"]), Path(entry["copy"])
        if not copy.exists():
            continue  # Restored before an interruption.
        if named_after(path, video):
            path = after.with_name(after.stem + path.name[len(video.stem) :])
        elif path.is_relative_to(video.parent):  # The movie folder can have a new name.
            path = after.parent / path.relative_to(video.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as stream:
                stream.write(copy.read_bytes())
            shutil.copystat(copy, path)
        except FileExistsError:
            pass
        if filecmp.cmp(copy, path, shallow=False):
            copy.unlink()
        else:
            aside.append(str(copy))
    if not aside:
        shutil.rmtree(folder, ignore_errors=True)
    return aside
