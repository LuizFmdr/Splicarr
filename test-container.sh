#!/bin/sh
# Run from this directory. No host media, credentials or external network at test time.
set -eu
docker build -t splicarr:local "$@" .
# Only the tests author DVDs. Keep the tools for that out of the shipped image.
docker build -t splicarr:test - <<'EOF'
FROM splicarr:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends dvdauthor genisoimage && rm -rf /var/lib/apt/lists/*
USER 1000:1000
EOF
docker run --rm --network none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=640m \
  --cap-drop=ALL --security-opt=no-new-privileges \
  -v "$PWD/tests:/app/tests:ro" -v "$PWD/templates:/app/templates:ro" \
  -v "$PWD/ca_profile.xml:/app/ca_profile.xml:ro" -v "$PWD/icon.svg:/app/icon.svg:ro" \
  --entrypoint python3 splicarr:test -m unittest -v
