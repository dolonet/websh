#!/bin/bash
# Build only the test fixture. No SSH credentials or host services are mounted.
set -euo pipefail
cd "$(dirname "$0")/../../.."
revision=$(git rev-parse --verify "${1:-HEAD}^{commit}")
if (( $# )); then shift; fi
stage=$(mktemp -d)
cleanup() { rm -rf -- "$stage"; }
trap cleanup EXIT
git archive "$revision" | tar xf - -C "$stage"
# Different revisions ship different scenarios. Read the archive, not
# the checkout. The workspaces fixture serves only the plain API.
if (( $# == 0 )); then
    set -- smoke
    for scenario in releasefaults hostkeytrust workspaces; do
        if [[ "$scenario" == workspaces && "${E2E_SEALED:-0}" == 1 ]]; then continue; fi
        if [[ -f "$stage/tests/e2e/scenarios/$scenario.mjs" ]]; then
            set -- "$@" "$scenario"
        fi
    done
elif [[ $# == 1 && "$1" == --all ]]; then
    shift
fi
# mktemp created the root 0700; the test runner inside runs unprivileged.
chmod 755 "$stage"
image="websh-release-test:$(git rev-parse "$revision:tests/e2e/isolated")"
docker build -q -t "$image" "$stage/tests/e2e/isolated"
docker run --rm --init --cap-add NET_ADMIN --network bridge \
    -v "$stage:/work:ro" -e "WEBSH_HOST_NETNS=$(readlink /proc/self/ns/net)" \
    -e "E2E_SEALED=${E2E_SEALED:-0}" "$image" "$@"
