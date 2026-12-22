# Contributing to Splicarr

Bug reports, ideas and pull requests are welcome. Everyone who takes part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Report a problem

- **Bug or wrong match.** Open a [bug report](https://github.com/LuizFmdr/Splicarr/issues/new?template=bug_report.yml).
- **Idea.** Open a [feature request](https://github.com/LuizFmdr/Splicarr/issues/new?template=feature_request.yml).
- **Question.** Open a blank issue from the [issue page](https://github.com/LuizFmdr/Splicarr/issues/new/choose).
- **Security problem.** Do not open an issue. Follow the [security policy](SECURITY.md).

Issues are public. Remove API keys, passwords, server addresses, private paths and download identifiers before you post. Never upload video, audio or subtitles from a real disc.

## What fits the project

Open an issue before you start on a large change, so that nobody spends time on work that will not be merged. These limits are deliberate:

- Splicarr does not decrypt discs or bypass copy protection. Pull requests that add this will be closed.
- Splicarr copies streams and does not re-encode them.
- Dry run stays on by default. When a match is unclear, the job goes to **Review** instead of the library.
- The code uses only the Python standard library, and the web interface is plain JavaScript without a build step.

## Set up and test

You need Python 3.11 or newer on Linux or macOS. The full suite also needs Docker.

1. Fork the repository and create a branch from `main`.
2. Run the unit tests. Tests that need MKVToolNix or FFmpeg are skipped when those tools are missing.

   ```sh
   python3 -B -m unittest -v
   ```

3. If you changed `splicarr/static/app.js`, check its syntax with Node.js.

   ```sh
   node --check splicarr/static/app.js
   ```

4. Run the full suite in the container. GitHub runs the same script on every pull request.

   ```sh
   sh test-container.sh
   ```

To try a change by hand, build the image and follow [First run with the web interface](README.md#first-run-with-the-web-interface). Keep dry run on. If you turn it off, use a disposable library.

## Open a pull request

- Keep one topic per pull request.
- Add a test that fails without your change when you fix a bug or change behavior.
- Generate test media and queue data in the test. Do not commit files from real discs, real API responses or real library paths.
- Update the README when you change a setting, a status or something the user sees.
- Say in the description what you tested and what you did not.

The maintainers squash a pull request into one commit. Write the title as a plain sentence, for example `Keep scanning subtitles when the library has a dead link`.

## License

Splicarr is licensed under the [GNU General Public License, version 3](LICENSE). By contributing, you agree to license your work under the same terms.
