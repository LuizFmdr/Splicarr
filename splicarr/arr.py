"""Small v3 Sonarr/Radarr client. No queue deletion or download-client writes.

The one app setting it can change is the list of folders that count as still unpacking.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .disc import (
    Gone,
    Review,
    StaleSelection,
    choices,
    features,
    film_fits,
    is_dvd,
    movie,
    parse,
    require,
    season_map,
    split_movie,
)

NOT_DISC = re.compile(
    r"(?i)\b(remux|x26[45]|xvid|divx|(bd|br|dvd)-?rip)\b|\.(mkv|mp4|m4v|avi|ts|m2ts|wmv)$"
)

# The apps import nothing below a folder that counts as still unpacking.
DISC_FOLDERS = ("BDMV", "VIDEO_TS")


def disc_guess(row):
    """Judge a queue entry by its labels. The files of an unfinished download prove nothing."""
    quality = (row.get("quality") or {}).get("quality") or {}
    if quality.get("name") == "BR-DISK":
        return "likely"
    # Sonarr has no quality for discs. It files them with ordinary Blu-ray and DVD encodes.
    source = quality.get("source", "unknown") in ("bluray", "dvd", "unknown")
    return "possible" if source and not NOT_DISC.search(row.get("title", "")) else None


def words(text):
    return set(re.findall(r"[^\W_]+", text.casefold()))


def named(film):
    return safe(film["title"]) + f" ({film['year']})"


def without_file(film):
    return film.get("hasFile") is False and not film.get("movieFile")


def safe(text):
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", text).strip(". ")
    return clean.encode()[:180].decode(errors="ignore")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Arr:
    timeout = 90

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.app = endpoint.name
        self.tv = self.app == "sonarr"
        self.id_field = "seriesId" if self.tv else "movieId"
        self.url = endpoint.url + "/api/v3/"
        self.key = endpoint.secret or endpoint.key_file.read_text().strip()
        if not self.key or len(self.key.split()) != 1:
            raise ValueError(f"Invalid {self.app} key file")
        self.http = urllib.request.build_opener(NoRedirect)

    def api(self, endpoint, body=None, method=None, **params):
        url = self.url + endpoint + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(
            url,
            headers={"X-Api-Key": self.key, "Content-Type": "application/json"},
            data=None if body is None else json.dumps(body).encode(),
            method=method,
        )
        with self.http.open(req, timeout=self.timeout) as response:
            return json.load(response)

    def queue(self):
        groups = {}
        page = 1
        while True:
            q = self.api(
                "queue",
                page=page,
                pageSize=500,
                includeUnknownSeriesItems="true",
                includeUnknownMovieItems="true",
            )
            for entry in q["records"]:
                token = entry.get("downloadId")
                if token:
                    groups.setdefault(token, []).append(entry)
            if page * q["pageSize"] >= q["totalRecords"]:
                allowed = self.endpoint.clients
                return {
                    token: rows
                    for token, rows in groups.items()
                    if not allowed or all(r.get("downloadClient") in allowed for r in rows)
                }
            require(q["pageSize"] > 0 and q["records"], "incomplete queue page")
            page += 1

    def holding(self):
        """Whether disc folders wait in the app's queue instead of being imported raw."""
        folders = self.api("config/downloadclient").get("downloadClientWorkingFolders") or ""
        return set(DISC_FOLDERS) <= set(folders.split("|"))

    def hold(self, on):
        config = self.api("config/downloadclient")
        folders = (config.get("downloadClientWorkingFolders") or "").split("|")
        folders = [name for name in folders if name and name not in DISC_FOLDERS]
        if on:
            folders += DISC_FOLDERS
        # An empty name matches every folder and would stop all imports. Use the apps' default.
        config["downloadClientWorkingFolders"] = "|".join(folders) or "_UNPACK_|_FAILED_"
        self.api(f"config/downloadclient/{config['id']}", config, method="PUT")

    def raw_file(self, target, number):
        """The movie's current file if it is still this raw import and not, say, an upgrade."""
        file = self.existing({"target": target})
        raw = file and file["path"].lower().endswith((".m2ts", ".iso"))
        if raw and str(file["id"]) == str(number):
            return {key: file[key] for key in ("id", "path", "size")}
        return None

    def raw_import(self, event):
        """Describe the bare disc stream or image behind an event while it is the library file."""
        data = event.get("data") or {}
        stream = Path(data.get("droppedPath") or "")
        image = stream.suffix.lower() == ".iso"
        clients = self.endpoint.clients
        if (
            event.get("eventType") != "downloadFolderImported"
            or not event.get("downloadId")
            or not image
            and (stream.suffix.lower() != ".m2ts" or stream.parts[-3:-1] != ("BDMV", "STREAM"))
            or not stream.is_relative_to(self.endpoint.downloads)
            or (clients and data.get("downloadClientName") not in clients)
        ):
            return None
        try:
            file = self.raw_file(event["movieId"], data.get("fileId"))
        except Gone:
            file = None  # One movie that is gone must not hide the imports after it.
        if not file:
            return None
        release = stream if image else stream.parents[2]
        return {
            "clip": stream.stem,
            "file": file,
            # The queue no longer lists the download. This stands in for its row.
            "row": {
                "title": release.name,
                "movieId": event["movieId"],
                "outputPath": str(release),
                "downloadClient": data.get("downloadClientName"),
                "downloadId": event["downloadId"],
            },
        }

    def film(self, target):
        try:
            return self.api(f"movie/{target}")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            raise Gone("the movie is no longer in Radarr") from None

    def movies(self, discs, label):
        """List the movies without a file. Those that fit the discs or the release name lead.

        Runtime and name only put the list in order. The user has to say which movie it is.
        """
        found, seen = features(discs), words(label)

        def order(film):
            runtime = film.get("runtime") or 0
            fit = any(film_fits(*cut, runtime) for cut in found) if runtime else False
            titles = [words(film.get(key) or "") for key in ("title", "originalTitle")]
            told = any(title and title <= seen for title in titles)
            miss = min(abs(s - runtime * 60) for cut in found for s in cut) if fit else 0
            return not fit, not told, miss, film["title"].casefold()

        films = sorted((order(f), f["id"], f) for f in self.api("movie") if without_file(f))
        return [
            {"target": f["id"], "name": named(f), "runtime": f.get("runtime"), "fits": not unfit}
            for (unfit, *_), _, f in films
        ]

    def plan(self, entries, discs, root, picks=None, raw=None, chosen=None):
        """Turn a release into items. The user can choose the movie if Radarr did not match one."""
        ids = {e.get(self.id_field) or None for e in entries}
        app = self.app.capitalize()
        kinds = "series" if self.tv else "movies"
        require(len(ids) == 1, f"{app} matches parts of this release to different {kinds}")
        target = ids.pop()
        unmatched = target is None
        if chosen and unmatched:
            target = chosen["target"]
        if not target:
            error = Review(f"{app} did not match this release to a {kinds if self.tv else 'movie'}")
            if not self.tv:
                error.choices = {"movies": self.movies(discs, entries[0]["title"])}
            raise error
        if chosen and target != chosen["target"]:
            raise StaleSelection("Radarr now matches this release to another movie")
        if picks and any(i["target"] != target for i in picks):
            raise StaleSelection("queue target changed")
        if not self.tv:
            details = self.film(target)
            item = {"target": target, "name": named(details)}
            if chosen and chosen["name"] != item["name"]:
                raise StaleSelection("movie changed")
            if chosen and not without_file(details):
                raise StaleSelection("the chosen movie already has a file")
            require(raw or without_file(details), "existing movie protected")
            if raw:
                item["replaces"] = raw["file"]
            if picks:
                if len(picks) != 1 or picks[0]["name"] != item["name"]:
                    raise StaleSelection("movie changed")
                if picks[0].get("replaces") != item.get("replaces"):
                    raise StaleSelection("library file changed since this decision")
                return picks
            try:
                if len(discs) == 1:
                    paths = [movie(discs[0], details["runtime"])]
                else:
                    paths = split_movie(discs, details["runtime"], root)
                # Every disc numbers its clips from zero, so look on the one Radarr took it from.
                source = raw and Path(raw["row"]["outputPath"]).name
                require(
                    not raw
                    or is_dvd(paths[0])
                    or any(
                        path.parents[2].name == source
                        and raw["clip"] in {clip for clip, _, _ in parse(path)}
                        for path in paths
                    ),
                    "the raw import is not part of the matching playlist",
                )
                if len(paths) == 1:
                    return [{**item, "playlist": str(paths[0])}]
                return [{**item, "parts": [{"playlist": str(path)} for path in paths]}]
            except Review as error:
                error.choices = choices([item], discs, details["runtime"])
                if error.choices and unmatched:
                    # The movie can be the wrong one. Leave a way to correct that.
                    error.choices["movies"] = self.movies(discs, entries[0]["title"])
                raise

        require(len({row["title"] for row in entries}) == 1, "mixed episode labels")
        series = self.api(f"series/{target}")
        require(series["seriesType"] != "daily", "date-ordered series")
        catalog = self.api("episode", seriesId=target)
        seasons = {e.get("seasonNumber") for e in entries} - {None}
        require(0 not in seasons, "specials require review")

        def targets():
            ids = {e.get("episodeId") for e in entries}
            labelled = re.search(r"(?i)S[0-9]+E[0-9]+", entries[0]["title"])
            for e in catalog:
                if e["id"] in ids or (not labelled and e["seasonNumber"] in seasons):
                    yield e

        if picks:
            # A restart can include already imported episodes. publish protects their files.
            eligible = {e["id"]: self.item(target, series, e)["name"] for e in targets()}
            if any(eligible.get(i.get("episode")) != i["name"] for i in picks):
                raise StaleSelection("series or episode changed")
            return picks
        try:
            playlists = self.match(entries, discs, root, series, catalog, seasons)
        except Review as error:
            wanted = [self.item(target, series, e) for e in targets() if not e["hasFile"]]
            error.choices = choices(wanted, discs)
            raise
        return [
            {**self.item(target, series, e), "playlist": str(playlists[e["id"]])}
            for e in catalog
            if e["id"] in playlists and not e["hasFile"]
        ]

    def item(self, target, series, episode):
        number = f"S{episode['seasonNumber']:02}E{episode['episodeNumber']:02}"
        return {
            "target": target,
            "episode": episode["id"],
            "name": safe(series["title"]) + " - " + number,
        }

    def match(self, entries, discs, root, series, catalog, seasons):
        hint = next(iter(seasons)) if len(seasons) == 1 else None
        expected = {e["episodeId"] for e in entries if e.get("episodeId")}
        singles = [e for e in catalog if e["id"] in expected]
        match = re.search(
            r"(?i)S(\d{1,3})E(\d{1,4})(?!\d|E|[-_. ]+E?\d{1,3}\b)", entries[0]["title"]
        )
        if match:
            require(
                len(re.findall(r"(?i)S[0-9]+E[0-9]+", entries[0]["title"])) == 1,
                "multiple episode labels",
            )
            require(len(discs) == len(expected) == len(singles) == 1, "ambiguous single episode")
            episode = singles[0]
            require(
                episode["seasonNumber"] > 0
                and (not seasons or seasons == {episode["seasonNumber"]}),
                "season label differs from queue",
            )
            require(
                tuple(map(int, match.groups()))
                == (episode["seasonNumber"], episode["episodeNumber"]),
                "episode label differs from queue",
            )
            playlists = {
                episode["id"]: movie(discs[0], episode.get("runtime") or series["runtime"])
            }
        else:
            require(
                not re.search(r"(?i)S[0-9]+E[0-9]+", entries[0]["title"]), "multi-episode label"
            )
            playlists = season_map(discs, catalog, hint, series["runtime"], root)
        require(expected.issubset(playlists), "queue and disc episode IDs differ")
        require(expected or hint, "no episode or season match")
        planned = [e for e in catalog if e["id"] in playlists and not e["hasFile"]]
        require(planned, "existing episodes protected")
        require(
            all(e["seasonNumber"] in seasons for e in planned)
            if seasons
            else expected == set(playlists),
            "unexpected season",
        )
        return playlists

    def existing(self, item):
        if self.tv:
            episode = self.api(f"episode/{item['episode']}")
            require(
                episode["seriesId"] == item["target"]
                and item["name"].endswith(
                    f"S{episode['seasonNumber']:02}E{episode['episodeNumber']:02}"
                ),
                "series or episode changed",
            )
            file_id = episode.get("episodeFileId")
            require(file_id or episode.get("hasFile") is False, "uncertain episode file status")
            return self.api(f"episodefile/{file_id}") if file_id else None
        film = self.film(item["target"])
        require(film.get("id") == item["target"], "movie changed")
        if film["hasFile"] or film.get("movieFile"):
            return film.get("movieFile") or self.api("moviefile", movieId=item["target"])[0]
        return None

    def importing(self):
        return any(
            c["name"] == "ManualImport" and c["status"] in ("queued", "started", "running")
            for c in self.api("command")
        )

    def payload(self, item, token, path, height, languages):
        label = f"Bluray-{height}p Remux" if self.tv else f"Remux-{height}p"
        if height < 720:
            # Radarr defines DVD-R as the DVD remux. Sonarr has a single DVD quality.
            label = "DVD" if self.tv else "DVD-R"
        quality = next(
            (q["quality"] for q in self.api("qualitydefinition") if q["quality"]["name"] == label),
            None,
        )
        require(quality, "unsupported quality " + label)
        media = {
            "path": str(path),
            "folderName": path.parent.name,
            "downloadId": token,
            "quality": {
                "quality": quality,
                "revision": {"version": 1, "real": 0, "isRepack": False},
            },
            "languages": languages,
            "indexerFlags": 0,
        }
        media[self.id_field] = item["target"]
        if self.tv:
            media.update(episodeIds=[item["episode"]], releaseType="singleEpisode")
        return {"name": "ManualImport", "importMode": "copy", "files": [media]}

    def languages(self, tags):
        # Preserve the actual track tags in the MKV even for languages unknown to *arr.
        names = {
            "eng": "English",
            "jpn": "Japanese",
            "por": "Portuguese",
            "spa": "Spanish",
            "deu": "German",
            "ger": "German",
            "ita": "Italian",
            "fre": "French",
            "fra": "French",
            "kor": "Korean",
            "chi": "Chinese",
            "zho": "Chinese",
            "hin": "Hindi",
            "rus": "Russian",
            "dut": "Dutch",
            "nld": "Dutch",
            "pol": "Polish",
            "ara": "Arabic",
            "swe": "Swedish",
            "dan": "Danish",
            "fin": "Finnish",
            "nor": "Norwegian",
            "tha": "Thai",
            "tur": "Turkish",
        }
        want = {names.get(tag) for tag in tags}
        available = self.api("language")
        return [x for x in available if x["name"] in want] or [x for x in available if x["id"] == 0]
