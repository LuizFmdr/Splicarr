<img src="icon.svg" alt="Splicarr filmstrip logo" width="88">

# Splicarr

**From Blu-ray playlists and DVD titles to library-ready MKVs.**

Splicarr (pronounced “splicer”) watches Sonarr and Radarr for completed downloads containing unencrypted Blu-ray or DVD folders, or ISO images of DVDs. It follows the disc playlist, copies the streams into Matroska with MKVToolNix (FFmpeg for DVDs), checks the result and requests a copy import through the matching app.

**Early development. Dry run is on by default.** Build from source for local testing. There is no published container image or Unraid Community Applications listing yet. The [Unraid template](templates/splicarr.xml) references a planned beta image.

```sh
git clone https://github.com/LuizFmdr/Splicarr.git
cd Splicarr
```

## What qualifies

- Use only material you are entitled to process. Supply an intact `BDMV` tree with `index.bdmv`, `PLAYLIST`, `CLIPINF` and `STREAM`. The worker checks referenced clip sizes against their metadata. Recognized protection layouts, multi-angle playlists and symlinks inside a disc download go to review. There is no decryption.
- For a DVD, supply an intact `VIDEO_TS` folder. Splicarr plans whole titles and names them by their number on the disc, for example `VIDEO_TS/title-03`. It checks that every part of the title is present and in place. Encrypted or damaged discs and titles with several angles, interleaved versions, shuffled chapters, or pauses, jumps or commands that change the order of scenes go to review. Titles with the same scenes but other audio or subtitle settings count as different cuts. A download that also contains a `BDMV` folder uses only the Blu-ray.
- Splicarr sends a disc download to **Review** if it contains a program, shortcut or script with a [blocked filename](splicarr/disc.py). This includes DVD-ROM extras in the UDF directory tree of a DVD image. Splicarr reads names without mounting the image or running its contents. This check does not inspect other archives, scan file contents or prevent Radarr from importing a raw image on its own.
- A DVD can also be an ISO image. Splicarr reads the disc straight from the `.iso` file, without extracting or mounting it, and names its titles `Film.iso/VIDEO_TS/title-03`. Everything above applies to it too. In a season, the file names can number the discs, for example `Show S02 D01.iso`. A folder that was extracted from an image in the same download counts as the same disc. Blu-ray images, images of anything else and links to an image go to review, even next to a readable disc. An image needs the UDF file system, which every DVD-Video has, because FFmpeg finds the disc through it.
- The queue needs a download ID, a completed status with zero bytes left, a mapped output path and one library match. If Radarr did not match the release to a movie, you can [choose the movie](#releases-without-a-movie). Splicarr has no download-client credentials. Files outside eligible queues are never picked up, except for the [raw imports](#raw-imports-in-radarr) described below. Ordinary video downloads are ignored, including linked files. Completed downloads outside the mapped path are skipped and counted under **System → Status**.
- A movie needs one distinct cut within three minutes or 4% of the listed runtime, whichever is greater. It can be on one disc or [split across several Blu-rays](#films-split-across-discs). PAL DVDs play most films about 4% faster, so a title on one also fits if it is within three minutes of the runtime at film speed. Some PAL films are not sped up, so either length counts. If two cuts fit, the job goes to review. Playlists with identical clip IDs and exact in/out times count once. A single TV episode also needs an explicit SxxExx label matching the queue.
- A season needs contiguous episode metadata, ordered discs (for example `Show S02 D01`, `Show S02 D02`) and one unambiguous play-all sequence per disc. Each episode must also exist as a separate single-clip playlist, or as a separate title on a DVD. DVD folders can be named `DVD1`, but `DVD5`, `DVD9`, `DVD10`, `DVD14` and `DVD18` are read as disc formats, so use `D05` for a fifth disc. Counts must agree. Extra discs, specials and daily series require review. **Disc order can differ from Sonarr order even with a perfect count.** Check the plan against the edition before enabling live mode.
- Live processing accepts one 1080p or 2160p video stream with audio. It checks track types, language tags, channel counts, chapter count and duration (under two seconds of deviation). A paired AC-3 compatibility stream embedded with TrueHD is omitted. DVDs need one 480 or 576 line video stream with audio. LPCM audio becomes FLAC, which is lossless, because Matroska cannot hold the DVD form. Audio and subtitle tracks that the disc lists but does not contain are omitted. DVDs import as `DVD` in Sonarr and `DVD-R`, the DVD remux quality, in Radarr. Metadata checks cannot establish episode identity, playback integrity or subtitle timing.

### Films split across discs

Splicarr joins a film that continues on the next Blu-ray into one MKV, in the order of the disc numbers. It does this by itself only when all of these are true:

- The folders inside the download number every disc once, starting at 1 without a gap, for example `Film D1` and `Film D2`. Their names differ only in that number. If they state a total, as in `Disc 1 of 2`, it has to match.
- No disc has a cut that matches the listed runtime by itself.
- The longest cuts of all discs, one per disc, add up to the listed runtime within the limits above. No other combination of cuts does.
- Each part is at least two thirds as long as an equal share of the film. With two discs, that is a third of the film.

Everything else goes to review, such as a film with a bonus disc, two versions of a film, a box set, a split film with an extra bonus disc, or missing disc numbers. Use **Choose** there to pick one playlist, or one per disc in the order they play. A single playlist is imported as the whole film, whatever its length.

Before joining, Splicarr compares the tracks of every clip in their order (format, language, speaker layout, sample rate and picture size) and the video settings. If anything differs, the release goes to review, also after a choice, because the joined file could change language or stop playing at the disc change. The finished MKV also needs the chapters of each disc in the right place and no gap of a second or more in picture or sound where two discs meet.

Split films on DVD are not supported and go to review.

## First run with the web interface

For a new installation, start in dry run and connect the apps from the browser. The optional interface is a private, single-administrator development service. It uses [Python’s built-in HTTP server](https://docs.python.org/3/library/http.server.html) and a login page like Sonarr and Radarr. Signing in sets an HttpOnly session cookie, which lasts until the browser closes, or 30 days with **Remember me**. Sessions are kept in memory, so a restart signs everyone out. Keep it on loopback or behind a trusted HTTPS reverse proxy. Do not expose the HTTP port to the internet or send passwords over an untrusted network.

Create separate, private directories outside this checkout for keys, state and staging. Create a plain file named `web` in the keys directory containing a unique, randomly generated password of at least 12 printable ASCII characters. You can set `WEB_PASSWORD` instead, as the Unraid template does. Anyone who can inspect the container can read that variable. Give the container user read access to the password file and downloads and write access to state and staging. Adapt these paths and the user to your system.

```sh
docker build -t splicarr:local .
docker run -d --name splicarr \
  --user 1000:1000 --read-only --tmpfs /tmp --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -p 127.0.0.1:8790:8790 -e WEB_PORT=8790 \
  -v /srv/downloads:/downloads:ro \
  -v /srv/splicarr/keys:/keys:ro \
  -v /srv/splicarr/state:/state:rw \
  -v /srv/media/staging:/stage:rw splicarr:local
```

1. Open [Splicarr](http://127.0.0.1:8790/) locally. Sign in as `admin` with your password. **Log out** is at the top right. Restart after changing the file.
2. In **Settings → Connect**, choose Sonarr or Radarr. Enter the base URL, API key and both path mappings. **Test** checks the app identity and credentials using its status endpoint. **Save** applies changes at the next poll. Use **Show Advanced** to restrict client names. Then use **Hold Discs** on the same page, so that the app does not [import raw discs](#keep-raw-discs-out-of-the-library) before Splicarr gets to them.
3. Visit **Activity → Queue** to follow releases from download to import, running jobs first. Blu-ray and DVD downloads appear as soon as Sonarr or Radarr lists them, with progress and time left. Splicarr goes by the release name and quality until the download finishes, so they show as labelled or possible discs. Downloads that are clearly something else, such as WEB-DL or x264 releases, are left out. Select a title to see the playlist mapping. **Review** lists dry-run plans to approve and held jobs. When only the match is unclear, **Choose** lets you pick the playlist for the movie or for each episode. It also lets you pick the movie when Radarr did not match the release to one. **History** shows completed live jobs. **System → Status** reports worker health, staging space and poll results.
4. In **Settings → General**, review the reserve and advanced polling options. After checking the plans, choose **Approve** in **Review** for each existing download you want imported. Then clear **Dry Run**, click **Save Changes** and confirm to enable live processing. A settings change does not interrupt work already running.

The web UI saves configuration, including API keys in plain text, in `/state/private/settings.json`. Protect state and backups. The browser receives no saved keys. Changing an app URL requires re-entering its key. Explicit environment variables override saved values and lock the corresponding controls. For connections configured by environment, provide the key files described below. Removing a connection leaves job records in place.

## Subtitle check

Splicarr can also check the external subtitles in your library against the sound of their videos. This part is off by default and separate from disc processing. It works with subtitles from [Bazarr](https://www.bazarr.media/) or any other source. Bazarr can stay the first tool: Splicarr [waits until it has finished](#together-with-bazarr) and changes a file only when a problem remains.

| Finding | What **fix** mode does |
| --- | --- |
| Shifted, drifting, or off from some point onward | Moves the lines with [LAPSE](https://github.com/Schwponaco-org/lapse). When the subtitle has to jump back, Splicarr picks the pause where the jump fits, because LAPSE can cut a few lines early. Shifts of up to half a second are left alone. |
| Belongs to another episode | Looks for the right subtitle among the other episodes in the folder and puts it in place. If none fits, it has Bazarr [get another one](#together-with-bazarr), up to three times. |
| Segments missing or in another order, for example a file for a whole broadcast next to videos of single cartoons | With `WHISPER_URL` set, finds the subtitle in the folder that has the words, cuts out the lines this video needs and moves each segment to where it is said. Lines that the video has no room for belong to another one and are left out. |
| Unclear from the sound alone | With `WHISPER_URL` set, compares the words with a transcript. That settles most of these files, including subtitles with several jumps or the wrong speed. |
| Right words, but fewer than 80% of the lines in time even after a repair, for example a subtitle for another cut | With `WHISPER_URL` and `BAZARR_URL` set, has Bazarr [get another one](#together-with-bazarr), up to three times, and keeps the closest. |
| Still unclear | Nothing. The file is listed for you to look at. |

A subtitle counts as wrong only when it clearly matches a different video in the same folder, or when the transcript is in its language and hardly any words match. A repair made from the sound is measured again and dropped unless it lands within 0.3 seconds. A repair made from a transcript has to place at least 80% of the lines it was not based on within half a second. When segments are moved or cut out, Splicarr listens again while a sample of the lines is shown, and at least half of their words must be said right then. A line that was not heard keeps its place between the lines around it. If that is more than a quarter of the file, Splicarr listens to a sample of these lines too. When fewer than half of their words are said on time, the file stays as it is and is listed as `held`. The report names the file the lines came from, how many fit, how many were placed by the lines around them, how many were dropped and how much detected speech has no line. The original of each file is kept under `/state/replaced`. When something else replaces a repaired file, such as an upgrade in Bazarr, the new file is checked again and becomes the original. The older one stays next to it with a number added to its name. Use **Undo** on the Subtitles page or put it back by hand, and Splicarr leaves that file alone.

Subtitle tracks inside the video are ignored on purpose. Many external files are extracted from them and share their mistakes.

The transcript needs a Whisper server that speaks the [Wyoming protocol](https://github.com/OHF-Voice/wyoming), such as the one Home Assistant uses for voice. It works only when the soundtrack and the subtitle are in the same language. Allow one to two minutes per unclear episode on a small GPU.

Set `SUBTITLES=check` first, mount the library at the same paths Bazarr uses and read the report. Use `fix` with a writable library mount once you agree with it. Bazarr's automatic synchronization can stay on when `BAZARR_URL` is set.

```sh
docker exec splicarr python3 -m splicarr subtitles
docker exec splicarr python3 -m splicarr subtitles "/tv/Example Show/Season 01"
```

The first command prints the findings. The second checks one folder now. Splicarr looks for new files about every 10 minutes and starts with the newest. The first pass reads the audio of every video that has an external subtitle, so a large library can take days. To check only new files, set `SUBTITLES_SINCE` to today's date, for example `2026-12-31`. Splicarr then skips subtitles it has not checked before when neither they nor their videos changed since that day. The second command above ignores the date. Videos without any external subtitle are not touched, even when another file has their lines.

The web interface shows the same findings under **Activity → Subtitles**. Files that need a look come first, then the repaired ones. Files that are `ok` are only counted. Select a file to read the whole reason.

**Undo** puts the first original of a `fixed` file back and sets its status to `restored`. Splicarr refuses when the video or the subtitle changed after the repair, when one of them or the original is gone, and while it checks that folder. There is no **Undo** unless `SUBTITLES=fix` is set and the library mount is writable. It is also missing for files that Bazarr has replaced, because their original is the one that was wrong.

Statuses are `ok`, `off` (would be moved or replaced), `wrong` (another episode), `unmatched` (another episode, no replacement here and no Bazarr set), `fixed`, `requested` (asked Bazarr for another one), `waiting` (Bazarr is unavailable, its provider is paused or it finds no other subtitle, asked again after six hours), `unsure` (seems right, speech too unclear to move it), `suspect` (no clear match with any video in the folder), `held` (a repair did not check out, no download was in time, too many lines have no sure place or Bazarr could not help), `restored` and `failed`. Shows with constant music, laughter or little dialogue often end up `unsure`. Forced subtitles are skipped. Two languages are never mixed.

### Together with Bazarr

Set `BAZARR_URL` and put the API key in the key file. Both tools can then stay on, including Bazarr's synchronization and upgrades. Use Bazarr 1.5.4 or newer, because older versions do not show their running syncs.

- **Waiting.** A new file is left alone for two minutes and for as long as Bazarr has a job queued or running that names it, such as a sync. If the sync is off, skipped or failed, there is no such job and the check starts. Splicarr looks again right before it writes. If the file changed or Bazarr has started on it, nothing is written and the file is checked again later.
- **Good files stay as they are.** Splicarr steps in only when the result is still out of sync, belongs to another episode or misses segments.
- **Wrong files.** Splicarr first has Bazarr list the subtitles it could download. If there is no other one, the current file stays. Otherwise it is blacklisted, which makes Bazarr delete it and search again. If nothing arrives within an hour, for example because of Bazarr's minimum score, the original is put back. An hour later Splicarr picks from the list itself, preferably a release that has the episode title in its name, and has Bazarr download it over the old file. If it arrives under another name, such as `.en.hi.srt`, the wrong file that was put back is removed, and its original stays under `/state/replaced`. Whatever arrives is checked too.
- **Loose files.** A subtitle with the right words at the wrong times is replaced in the same way. Splicarr remembers each one, with its repair if that helped, and the share of its lines within half a second of the speech. When one is in time, it stays. When Bazarr has nothing else to offer or after three downloads, the one with the highest share is put back.
- **Outages.** While Bazarr does not answer, Splicarr checks nothing and tries again after 10 minutes.

## Command-line dry run

Build locally with Docker. Prepare separate private directories for state, keys and staging outside the source tree. Give the worker read access to the downloads and keys, and write access to staging and state. Use the same UID/GID as the importing apps where practical. The image defaults to 1000:1000.

Put the raw Sonarr API key in a file named `sonarr` under the key directory. Only the worker needs to read this file. To use Radarr, supply `radarr` and configure the corresponding variables. Enable either app or both. Use a reachable trusted base URL, including any reverse proxy prefix, without `/api/v3`. HTTPS is preferable. Redirects are refused.

Adapt the example paths and URL. Here the queue reports `/incoming/Example`, the worker reads `/downloads/Example` and Sonarr sees the staging mount at `/media/staging`.

```sh
docker build -t splicarr:local .
docker run --rm --name splicarr-check \
  --user 1000:1000 --read-only --tmpfs /tmp --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -v /srv/downloads:/downloads:ro \
  -v /srv/splicarr/keys:/keys:ro \
  -v /srv/splicarr/state:/state:rw \
  -v /srv/media/staging:/stage:rw \
  -e SONARR_URL=https://sonarr.example.org \
  -e SONARR_DOWNLOADS=/incoming -e SONARR_STAGE=/media/staging \
  -e DRY_RUN=true splicarr:local once
```

The preview uses GET requests and reads playlist and clip metadata. It writes a local report, lock and heartbeat under `/state`. It never creates MKVs, sends import commands or advances live job state. Check the report for path and order mistakes. Preview does not test codec compatibility, scratch space, write permissions or import access.

For continuous monitoring, replace `--rm --name splicarr-check` with `-d --name splicarr` and omit `once`. No port, web UI, Docker socket or privileged mode is needed.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEB_PORT` | 0 | A positive port enables the UI in serve mode. The Unraid draft uses 8790. |
| `WEB_BIND` | `127.0.0.1` locally, `0.0.0.0` in Docker | Listen address inside the process namespace. Limit host exposure separately. |
| `WEB_PASSWORD` | empty | Web interface password. Takes priority over the file. |
| `WEB_PASSWORD_FILE` | `/keys/web` | Required when the web interface is enabled and `WEB_PASSWORD` is empty. |
| `SONARR_URL`, `RADARR_URL` | empty | A blank URL disables that app. Headless mode requires at least one configured app. |
| `SONARR_KEY_FILE`, `RADARR_KEY_FILE` | `/keys/sonarr`, `/keys/radarr` | Read-only API key files. Restart after rotation. |
| `DOWNLOADS`, `STAGE`, `STATE` | `/downloads`, `/stage`, `/state` | Absolute, separate existing directories inside the worker. Use a private local filesystem with locking and atomic rename for state. |
| `SONARR_DOWNLOADS`, `RADARR_DOWNLOADS` | value of `DOWNLOADS` | Prefix of the queue's output paths. Each maps to the same worker download root. |
| `SONARR_STAGE`, `RADARR_STAGE` | value of `STAGE` | Where each importing app sees the worker's staging directory. |
| `SONARR_CLIENTS`, `RADARR_CLIENTS` | all | Optional comma-separated exact names from the queue's downloadClient field. |
| `DRY_RUN` | `true` | Only `false` enables remux and import. |
| `SUBTITLES` | `off` | `check` reports subtitle problems, `fix` repairs them. Independent of `DRY_RUN`. |
| `LIBRARY` | `/library` | Library directories, separated by colons. Used by the subtitle check and to keep external subtitles when a [raw import](#raw-imports-in-radarr) is replaced. |
| `SUBTITLES_SINCE` | empty | Optional date such as `2026-12-31`. Skips files that have not changed since then and were never checked. |
| `BAZARR_URL`, `BAZARR_KEY_FILE` | empty, `/keys/bazarr` | Optional. Makes the check [wait for Bazarr](#together-with-bazarr) and lets `fix` replace a wrong download. Bazarr must see the library at the same paths. |
| `WHISPER_URL` | empty | Optional Wyoming speech-to-text server, for example `tcp://whisper:10300`. |
| `REPLACE_RAW` | `false` | `true` replaces a [raw import](#raw-imports-in-radarr) without an approval when the match is clear. |
| `POLL_SECONDS` | 90 | Time between polls, at least 10 seconds. One worker processes jobs serially. |
| `GRACE_SECONDS` | 120 | Live delay after first seeing completion, giving native import a chance. |
| `RESERVE_GIB` | 20 | Extra free space required beyond 115% of the selected clips' total size, or 230% for a DVD title, which is first copied to staging. |

Use POSIX paths. Keep the actual directories separate on the host as well as in the container. Keep completed media stable during inspection. Mount only the necessary download tree. Never share writable job state with another service. API keys grant broad access even during dry run.

## Live operation and review

For environment-managed setups, recreate the worker with the same persistent mounts and `DRY_RUN=false` only after checking dry runs. **The first live poll per app that finds a nonempty queue excludes all already completed downloads, except plans you approved in the web interface.** An approval covers only the exact plan shown and waits until dry run is off. If the match has changed by then, the job goes to review. Existing files are protected. Only a raw import can be replaced, and only after you approve it, confirm a retry or turn on **Replace Raw Imports**. Changing the app URL for an existing live ledger stops that app's poll. Preserve the ledger across restarts.

```sh
docker exec splicarr python3 -m splicarr status
docker exec splicarr python3 -m splicarr review
docker exec splicarr python3 -m splicarr health
docker logs --tail 50 splicarr
```

- `status` separates the last dry-run snapshot from live jobs. `review` filters both to held jobs and shows reasons, playlist paths and any recorded output or command. Dry-run snapshots refresh each successful preview. Live holds persist until you choose **Retry**. Health checks worker liveness only. Check last successful polls for app connectivity.
- In **Review**, use **Undo** to withdraw a queued approval, choice or retry while it still says **Not started**. Open the title and select **Update Choice** to change a queued movie or playlist. If a release disappears from the preview, its pending decision stays visible and can still be withdrawn. Once the worker takes a decision, Undo cannot cancel the job or stop an import. Withdrawing a decision leaves the usual rules for new live downloads in place.
- Review the job ID, source and selected order. Inspect the matching app's command history and library before manually importing or cleaning up a held file. If the outcome is uncertain, leave staging intact. **Retry** in the web interface matches the release again. It removes only obsolete MKVs recorded by that job. Before reusing a staged file, Splicarr checks its size, tracks, chapters and duration. Untracked files, including leftover `.partial` files and `.dvd` folders, stay in place for inspection. It sends an import again only when the library has no file and the app reports no manual import queued or running. There is no automatic resubmission after an uncertain import and no force-overwrite switch. [Raw imports](#raw-imports-in-radarr) are the one case where an import replaces a file.
- **Choose** lists every distinct playlist over one minute with its length. Movies show the runtime that Radarr lists and the closest playlist first, allowing for PAL speed on DVDs. If one playlist or title stopped the automatic match, the reason starts with its name. It is not in the list when Splicarr cannot copy it. A movie on several Blu-rays has a field for each disc, so that you can choose the parts of a [split film](#films-split-across-discs). Titles left empty are not imported. The chosen files still pass every source, track, library and queue check. A choice replaces automatic matching for that job. During a dry run it waits until dry run is off. Splicarr checks the queue, library target and exact playlist cuts again before importing. **Retry** keeps a valid choice. If the selection has gone stale, **Retry** matches the release again so you can review any new options.
- Low staging space, a slow import and a release missing from the queue are temporary. The job stays active, shows the reason and tries again at each poll. It goes to review after 24 hours without progress.
- Warnings from mkvmerge appear in the job details. The file must still pass every check.
- A submission intent is saved before sending ManualImport. After an interruption the worker checks known commands and the target record. An unknown command, unsuccessful import or mismatched file goes to review. Staging cleanup requires a completed command and a matching MKV size in the expected library record. A crash can leave a staging file behind. Never reset the ledger to retry an import.
- The source stays mounted read-only. Independent app and download-client cleanup policies still apply. Copy mode can use hardlinks when enabled in the importing app and staging and library share a filesystem, compatible permissions and a common mount in that app. Otherwise allow space for a second copy. The source files always occupy separate space. Retained review files also consume space. On pooled storage check free space on the actual target disk.

### Releases without a movie

Radarr sometimes cannot tell which movie a release belongs to, for example when the name starts with a translated title. It then reports `Movie title mismatch, automatic import is not possible`, and Splicarr puts the disc in **Review** as `Radarr did not match this release to a movie`. Use **Choose** there to pick the movie.

- The list has every movie in Radarr that has no file. Movies come first when their runtime fits a long cut on the disc, or the longest cuts of several discs together. Within that, titles that appear in the release name lead. This only sorts the list. Many films have the same length, so nothing is selected or imported until you choose.
- If the movie is missing from the list, add it in Radarr and use **Retry**.
- From then on Splicarr treats the disc as if Radarr had matched it. If one playlist fits, the remux and the import start without another question. If not, choose the playlist next. The movie can still be changed there.
- Splicarr checks the choice again before the remux and before the import, also after a restart. If Radarr matches the release to the same movie in the meantime, nothing changes. If Radarr matches it to another movie, or the chosen movie was renamed or deleted, the job goes back to review. **Retry** then follows Radarr's match, or shows the list again if there is none.
- If the chosen movie gets a file from elsewhere, that file stays. The job goes to review, or ends as `already present` when the remux was already planned.
- Sonarr releases without a series cannot be fixed this way, because the season and the episodes are unknown too. Rename the download so that Sonarr recognizes it, or import it by hand in Sonarr.

### Keep raw discs out of the library

Sonarr and Radarr check completed downloads about once a minute and can import a raw stream from a disc before Splicarr gets to it. **Settings → Connect → Hold Discs** stops that for disc folders. It adds `BDMV` and `VIDEO_TS` to the names that the app treats as folders that are still being unpacked. The app then leaves such a download in its queue with the message `File is still being unpacked`, and Splicarr imports the MKV from there. Other downloads import as usual.

- This is the only setting that Splicarr changes in an app, and only when you click the button. The apps do not show it on their own pages, and saving there keeps it. **Stop Holding** removes the two names and leaves the rest of the list alone.
- While discs are held, nothing else imports them. They wait in the queue during a dry run, while Splicarr is stopped and when it cannot match a disc. Use **Stop Holding** before you stop using Splicarr.
- Splicarr does not replace a library file that is not a raw import. If the movie or episode already has a file, a held disc goes to review as `existing movie protected` or `existing episodes protected`, also when it would be an upgrade. Delete the old file and use **Retry** to import the disc.
- The app can report once per disc that a manual import is needed, if you have that notification turned on.
- ISO images are not held. Sonarr does not import them by itself. Radarr does, and the next section covers that.

### Raw imports in Radarr

Radarr can finish a download and import it on its own before Splicarr's next poll or during the grace period. For a Blu-ray folder it takes the largest stream as a bare `.m2ts` file, without chapters and language labels. Radarr also imports an `.iso` file as it is. In live mode Splicarr reads Radarr's import history at every poll and puts such imports in **Review**. What follows is the same for an image, except that it can be anywhere inside the mapped downloads path.

- The import must come from a `BDMV/STREAM` folder inside the mapped downloads path, have a download ID and still be the movie's library file. Imports from before the first live poll and downloads excluded by it are left out. A file that was upgraded in the meantime needs no review. While discs are not held, the details of such an import point to **Hold Discs**.
- **Needs approval** means that one playlist matches the movie and contains the imported stream. **Approve** starts the remux. If the match is unclear, **Choose** a playlist. Until then nothing changes.
- Radarr can take one half of a [film split across discs](#films-split-across-discs). Splicarr then also looks at the folders next to that disc whose names differ only in the disc number, and plans the whole film. Folders directly in the downloads path and folders that Radarr's queue lists as separate downloads are not combined.
- With **Settings → General → Replace Raw Imports** a clear match does not wait for an approval. All checks below still apply, and an unclear match still needs a choice. Entries that already wait for approval keep waiting.
- If something is missing, the entry shows the reason. **Retry** asks you to confirm the replacement and checks again. If one playlist matches, the remux starts without a separate approval. The confirmation covers only the library file it names. If that file has changed, the entry needs approval again.
- Before the remux and again before the import, Splicarr compares the download, the size of the stream, the playlist, the movie and the library file with what you approved. If the library file has changed, it stays in place and the entry says so. The MKV has to pass the usual checks for tracks, languages, chapters and duration first.
- Radarr replaces the file. It moves the raw file to its recycle bin, or deletes it if none is set, **before** it copies the MKV. If the copy fails, the movie has no library file for the time being. The disc and the staged MKV are still there and **Retry** sends the MKV again. The download itself is not changed.
- Radarr also deletes the external subtitles and other extra files it tracks for the old file. Splicarr copies them to `/state/kept` first and puts them back under the name of the new file. An existing file is never overwritten. Metadata files are left to Radarr. This needs the library mounted read-write at the path Radarr uses and `LIBRARY` set to that path. Without it, a raw import with such files stays in review. Other raw imports need no library mount.
- Splicarr checks the library file right before it sends the import. Radarr has no way to make the import depend on that check, so avoid importing another release of the same movie at that moment.

Stop the worker to pause. Keep state and staging together for recovery. Treat reports, state, paths, raw logs and download identifiers as private. Share only redacted diagnostics.

## Development

Run `python3 -B -m unittest -v` on Linux or macOS with Python 3.11 or newer. The media integration test skips when tools are missing. Run `sh test-container.sh` to build locally and run the full suite with no external network at test time. Tests generate their own playlists, clips and queue data. The real remux tests use a generated 1080p stream and a generated DVD, also as an ISO image. The container script adds `dvdauthor` and `genisoimage` to a separate test image for this. Import tests simulate the v3 APIs. The GitHub Actions test workflow checks JavaScript syntax and runs the container suite on pull requests and pushes to `main`. It builds the image locally on the runner and does not publish it. Pushing a `v*` tag runs the publish workflow, which builds and tests the image, pushes it to `ghcr.io/luizfmdr/splicarr` and creates a prerelease.

See the [release checklist](RELEASE.md) for integration tests, image distribution and Unraid submission steps. To report a bug, suggest a feature or send a change, read the [contributing guide](CONTRIBUTING.md). Report vulnerabilities through the [security policy](SECURITY.md).

## License

Copyright © 2026 LuizFmdr and Splicarr contributors.

Splicarr is licensed under the [GNU General Public License, version 3](LICENSE). It comes without warranty. External tools, including MKVToolNix, FFmpeg and LAPSE, retain their respective licenses.
