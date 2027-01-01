"""Discs that Radarr did not match to a movie. The user names the movie in Review."""

import json
import os
import shutil
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from splicarr import web, worker
from splicarr.arr import Arr
from splicarr.disc import features
from tests.test_disc import make_clip, make_dvd, make_pl
from tests.test_worker import WorkerCase

UNMATCHED = "Radarr did not match this release to a movie"


class MovieChoiceTests(WorkerCase):
    def setUp(self):
        super().setUp()
        self.row.pop("movieId")
        self.row.update(title="Фильм.Feature.2001.BDRemux", trackedDownloadState="importBlocked")
        self.films = {
            number: {"id": number, "hasFile": False, "title": title, "runtime": runtime, "year": 2001}
            for number, title, runtime in (
                (1, "Feature", 100),
                (2, "Another", 100),
                (3, "Short", 20),
                (4, "Present", 100),
            )
        }
        self.film = self.films[1]
        self.films[4].update(hasFile=True, movieFile={"id": 9, "path": "/films/p.mkv", "size": 1})

    def api(self, endpoint, body=None, **params):
        if endpoint == "movie":
            return list(self.films.values())
        if endpoint.startswith("movie/"):
            film = self.films.get(int(endpoint.split("/")[1]))
            if not film:
                raise HTTPError(endpoint, 404, "Not Found", {}, None)
            return film
        return super().api(endpoint, body, **params)

    def imported(self):
        file = {"id": 41, "path": "/films/title.mkv", "size": 5}
        self.films[self.posts[-1]["files"][0]["movieId"]].update(hasFile=True, movieFile=file)

    def shown(self):
        return next(web.jobs(self.cfg))

    def choose(self, **choice):
        return web.act({**self.shown(), "action": "choose", **choice})

    def held(self, reason, posts=0):
        self.assertEqual(self.job()["status"], "review")
        self.assertIn(reason, self.job()["reason"])
        self.assertEqual(len(self.posts), posts)

    def completed(self, movie):
        self.assertEqual(self.job()["status"], "complete")
        self.assertEqual(self.posts[-1]["files"][0]["movieId"], movie)
        self.assertEqual(self.posts[-1]["files"][0]["downloadId"], "sample")
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.job().keys() & set(worker.DECISION))
        self.assertFalse(list(self.cfg.stage.iterdir()))

    def test_nothing_is_imported_until_the_user_names_the_movie(self):
        self.start()
        self.poll()
        self.held(UNMATCHED)
        self.convert.assert_not_called()
        offered = self.shown()["choices"]
        listed = [(m["name"], m["runtime"], m["fits"]) for m in offered["movies"]]
        # The title in the release name decides between two movies of the same length.
        fitting = [("Feature (2001)", 100, True), ("Another (2001)", 100, True)]
        self.assertEqual(listed, [*fitting, ("Short (2001)", 20, False)])
        self.assertIsNone(offered["movie"])
        self.assertIn("Movie chosen", self.choose(movie=2)["message"])
        self.assertEqual(self.shown()["choices"]["movie"], 2)
        self.poll()
        self.completed(2)

    def test_only_listed_movies_can_be_chosen(self):
        self.start()
        for movie in (4, 99, "1", [], {}, 0):
            with self.subTest(movie=movie), self.assertRaisesRegex(ValueError, "listed movie"):
                self.choose(movie=movie)
        with self.assertRaisesRegex(ValueError, "listed playlist"):
            self.choose(picks={"Feature (2001)": str(self.pl)})
        self.assertFalse(list(self.cfg.state.glob("requests/*")))

    def test_movie_and_playlist(self):
        other = make_pl(self.bd, 2, (2, 5999))
        make_clip(self.bd, 2)
        self.start()
        self.choose(movie=1)
        self.poll()
        self.held("2 distinct cuts")
        offered = self.shown()["choices"]
        self.assertEqual((offered["movie"], offered["names"]), (1, ["Feature (2001)"]))
        self.assertEqual(offered["runtime"], 100)
        self.choose(picks={"Feature (2001)": str(other)})
        self.poll()
        self.completed(1)
        self.assertEqual(self.convert.call_args.args[0], other)

    def test_wrong_movie_can_be_corrected_at_the_playlist_step(self):
        self.start()
        self.choose(movie=3)
        self.poll()
        self.held("0 distinct cuts")
        self.choose(movie=1)
        # The playlists were offered for the movie before.
        self.assertEqual(self.shown()["choices"]["names"], [])
        self.poll()
        self.completed(1)

    def test_movie_of_a_film_split_across_discs(self):
        shutil.rmtree(self.bd)
        for n, seconds in ((1, 3100), (2, 2900)):
            folder = self.bd.parent / f"FEATURE D{n}" / "BDMV"
            make_pl(folder, 1, (1, seconds))
            make_clip(folder, 1)
        self.start()
        self.assertTrue(self.shown()["choices"]["movies"][0]["fits"])
        self.choose(movie=1)
        self.poll()
        self.completed(1)
        self.assertEqual(len(self.convert.call_args.args[-1]), 1)

    def test_restart_after_the_choice(self):
        self.start()
        self.choose(movie=1)
        self.convert.side_effect = TimeoutError
        self.poll()
        self.assertEqual(self.job()["status"], "active")
        self.convert.side_effect = self.write_video
        # A new process has only the saved state, and an app that restarted has an empty queue.
        self.app = Arr(self.app.endpoint)
        self.app.api = Mock(side_effect=self.api)
        rows = list(self.rows)
        self.rows.clear()
        self.poll()
        self.assertFalse(self.posts)
        self.rows.extend(rows)
        self.poll()
        self.completed(1)

    def test_outage_after_the_remux_reuses_the_mkv(self):
        self.start()
        self.choose(movie=1)

        def outage(endpoint, *args, **kwargs):
            if endpoint == "language":
                raise TimeoutError
            return self.api(endpoint, *args, **kwargs)

        self.app.api.side_effect = outage
        self.poll()
        self.app.api.side_effect = self.api
        self.poll()
        self.completed(1)
        self.convert.assert_called_once()

    def during_remux(self, change):
        def convert(*args):
            change()
            return self.write_video(*args)

        self.convert.side_effect = convert
        self.start()
        self.choose(movie=1)
        self.poll()
        self.convert.side_effect = self.write_video

    def test_radarr_agrees_later(self):
        self.during_remux(lambda: self.row.update(movieId=1))
        self.completed(1)

    def test_radarr_agrees_before_a_retry(self):
        self.convert.side_effect = worker.Review("unsupported stream")
        self.start()
        self.choose(movie=1)
        self.poll()
        self.held("unsupported stream")
        self.convert.side_effect = self.write_video
        self.row.update(movieId=1)
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.completed(1)

    def test_radarr_names_another_movie_while_the_job_is_held(self):
        """Retry must say so before it follows Radarr instead of the user."""
        self.convert.side_effect = worker.Review("unsupported stream")
        self.start()
        self.choose(movie=1)
        self.poll()
        self.convert.side_effect = self.write_video
        self.row.update(movieId=2)
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.held("another movie")
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.completed(2)

    def test_radarr_names_another_movie_before_the_remux(self):
        self.start()
        self.choose(movie=1)
        self.row["movieId"] = 2
        self.poll()
        self.held("another movie")
        self.convert.assert_not_called()

    def test_radarr_names_another_movie_during_the_remux(self):
        self.during_remux(lambda: self.row.update(movieId=2))
        self.held("another movie")
        self.poll()
        self.held("another movie")
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.completed(2)

    def test_movie_gets_a_file_before_the_remux(self):
        self.start()
        self.choose(movie=1)
        self.film.update(hasFile=True, movieFile={"id": 7, "path": "/films/x.mkv", "size": 1})
        self.poll()
        self.held("already has a file")
        self.convert.assert_not_called()
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.held(UNMATCHED)
        self.assertNotIn(1, [m["target"] for m in self.shown()["choices"]["movies"]])

    def test_movie_gets_a_file_during_the_remux(self):
        file = {"id": 7, "path": "/films/x.mkv", "size": 1}
        self.during_remux(lambda: self.film.update(hasFile=True, movieFile=file))
        self.held("library file appeared")

    def test_other_movie_after_the_first_one_got_a_file(self):
        """The leftover plan for the first movie must not count as the whole job."""
        file = {"id": 7, "path": "/films/x.mkv", "size": 1}
        self.during_remux(lambda: self.film.update(hasFile=True, movieFile=file))
        self.choose(movie=2)
        self.poll()
        self.completed(2)

    def test_first_movie_got_a_file_before_the_retry_follows_radarr(self):
        self.during_remux(lambda: self.row.update(movieId=2))
        self.held("another movie")
        self.film.update(hasFile=True, movieFile={"id": 7, "path": "/films/x.mkv", "size": 1})
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.completed(2)

    def test_file_and_another_match_during_the_remux(self):
        file = {"id": 7, "path": "/films/x.mkv", "size": 1}

        def outage():
            self.film.update(hasFile=True, movieFile=file)
            self.row.update(movieId=2)
            raise TimeoutError

        self.during_remux(outage)
        self.poll()
        self.held("another movie")

    def test_movie_renamed(self):
        for when in ("before", "during"):
            with self.subTest(when=when):
                self.film["title"] = "Feature"
                rename = lambda: self.film.update(title="Replacement")  # noqa: E731
                if when == "during":
                    web.act({**self.shown(), "action": "retry"})
                    self.poll()
                    self.held(UNMATCHED)
                    self.convert.side_effect = lambda *a: (rename(), self.write_video(*a))[1]
                    self.choose(movie=1)
                else:
                    self.start()
                    self.choose(movie=1)
                    rename()
                self.poll()
                self.held("renamed")

    def test_queued_movie_shows_no_playlist_of_an_earlier_choice(self):
        make_pl(self.bd, 2, (2, 5999))
        make_clip(self.bd, 2)
        self.start()
        self.choose(movie=1)
        self.poll()
        self.convert.side_effect = worker.Review("unsupported stream")
        self.choose(picks={"Feature (2001)": str(self.pl)})
        self.poll()
        self.held("unsupported stream")
        self.assertTrue(self.shown()["choices"]["picks"])
        self.choose(movie=2)
        self.choose(movie=1)
        self.assertEqual(self.shown()["choices"]["picks"], {})

    def test_movie_deleted_before_the_remux(self):
        self.start()
        self.choose(movie=1)
        self.films.pop(1)
        self.poll()
        self.held("no longer in Radarr")
        self.convert.assert_not_called()

    def test_movie_deleted_during_the_remux(self):
        self.during_remux(lambda: self.films.pop(1))
        self.held("no longer in Radarr")
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.held(UNMATCHED)
        self.choose(movie=2)
        self.poll()
        self.completed(2)

    def test_job_that_an_older_version_held(self):
        self.start()
        file = next(self.cfg.state.glob("radarr-*.json"))
        old = {key: self.job()[key] for key in ("id", "token", "label", "identity", "seen")}
        old.update(status="review", reason="missing or mixed library match")
        file.write_text(json.dumps(old))
        self.assertIsNone(self.shown()["choices"])
        self.poll()
        self.assertEqual(self.job(), old)
        web.act({**self.shown(), "action": "retry"})
        self.poll()
        self.held(UNMATCHED)
        self.choose(movie=1)
        self.poll()
        self.completed(1)

    def test_choice_in_a_dry_run_waits_for_live_mode(self):
        self.rows.append(self.row)
        dry = replace(self.cfg, dry_run=True)
        with patch.dict(os.environ, {"DRY_RUN": "true"}):
            worker.poll(self.app, dry, Mock())
            web.act({**next(web.jobs(dry)), "action": "choose", "movie": 1})
            # The list follows the library. That says nothing about this release.
            self.films.pop(2)
            worker.poll(self.app, dry, Mock())
            (queued,) = web.jobs(dry)
        self.assertEqual((queued["request"], queued["choices"]["movie"]), ("choose", 1))
        self.assertFalse(self.posts)
        self.poll()
        self.completed(1)

    def test_reason_tells_no_match_from_several(self):
        rows = [dict(self.row, movieId=1), dict(self.row, movieId=2)]
        with self.assertRaisesRegex(worker.Review, "different movies") as held:
            worker.plan(self.app, rows, self.cfg)
        self.assertIsNone(held.exception.choices)
        with self.assertRaisesRegex(worker.Review, "Sonarr did not match.* a series") as held:
            worker.plan(self.tv, [self.row], self.cfg)
        self.assertIsNone(held.exception.choices)

    def test_extras_do_not_suggest_a_movie(self):
        make_pl(self.bd, 2, (2, 1200))
        self.assertEqual(features([self.bd]), [(6000, 6000)])

    def test_pal_dvd_suggests_by_film_speed(self):
        dvd = self.bd.with_name("VIDEO_TS")
        make_dvd(dvd, [(0, 5760)])
        self.assertEqual(features([dvd]), [(5760, 6000)])
