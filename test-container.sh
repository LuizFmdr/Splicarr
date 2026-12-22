#!/bin/sh
# Run from this directory. No host media, credentials or external network at test time.
set -eu
docker build -t splicarr:local "$@" .
docker run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=128m \
  --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/templates:/app/templates:ro" \
  -v "$PWD/ca_profile.xml:/app/ca_profile.xml:ro" -v "$PWD/icon.svg:/app/icon.svg:ro" \
  --entrypoint python3 splicarr:local -m unittest -v
