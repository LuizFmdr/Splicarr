# Security policy

## Report a vulnerability

Do not open a public issue. Send a [private report on GitHub](https://github.com/LuizFmdr/Splicarr/security/advisories/new) instead. Only you and the maintainers can read it.

Include the image tag or commit, your setup, the steps to reproduce the problem and what an attacker gains. Remove real API keys and passwords.

There is no guaranteed response time. After a fix, the maintainers publish an advisory that credits you, unless you prefer not to be named.

## Supported versions

Splicarr is in early development. Fixes go to `main` and the next release. Older versions get no separate fixes.

## Known limits

The README documents these limits, so they are not vulnerabilities on their own:

- The web interface uses the development HTTP server from Python and has no HTTPS. Keep it on loopback or behind a trusted HTTPS reverse proxy, and do not expose its port to the internet.
- API keys saved in the web interface are stored in plain text in `/state/private/settings.json`.
- Anyone who can inspect the container can read `WEB_PASSWORD`. Use the password file to avoid that.

A way to get past the login, read a saved key through the web interface, or write outside the mounted staging, state and library directories is a vulnerability. Report it.

Report problems in MKVToolNix, FFmpeg, LAPSE, Sonarr, Radarr or Bazarr to those projects, unless the way Splicarr calls them causes the problem.
