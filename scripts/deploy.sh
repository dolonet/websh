#!/bin/bash
# Install a reviewed copy at /usr/local/sbin/websh-deploy first.
# See docs/deployment.md for the dedicated repository, unit and drop-in.
#   websh-deploy <full expected origin/main SHA>
#   websh-deploy rollback
# Never run an installer from a checkout writable by the service.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
umask 077
cd /

ROOT=/opt/websh-managed
SOURCE=/var/lib/websh-deploy
UNIT=websh.service
FILES=(server.py websh.js index.html assets/websh-logo.svg)

fail() { echo "websh-deploy: $*" >&2; exit 1; }
trusted() {
    local path=$1 owner=$2 mode
    [[ ! -L $path && $(stat -c %u -- "$path") == "$owner" ]] || fail "unsafe owner or link: $path"
    mode=$(stat -c %a -- "$path")
    (( (8#$mode & 0022) == 0 )) || fail "unsafe permissions: $path"
}
source_git() {
    runuser -u websh-deploy -- env -i PATH="$PATH" HOME="$SOURCE" \
        git --no-replace-objects --git-dir="$SOURCE/repo.git" "$@"
}
verify_release() {
    local dir=$ROOT/$1 f
    trusted "$dir" 0
    trusted "$dir/assets" 0
    for f in "${FILES[@]}" SHA256SUMS; do
        trusted "$dir/$f" 0
        [[ -f $dir/$f ]] || fail "invalid release file: $f"
    done
    (cd "$dir" && sha256sum -- "${FILES[@]}" | cmp -s - SHA256SUMS) || fail "damaged release: $1"
}

[[ $# == 1 && ( $1 == rollback || $1 =~ ^[0-9a-f]{40}$ ) ]] || fail "expected full commit SHA or rollback"
[[ $EUID == 0 && $0 == /usr/local/sbin/websh-deploy ]] || fail "use the installed root-owned installer"
[[ -z ${WEBSH_APP_DIR+x}${WEBSH_UNIT+x}${WEBSH_STATE_DIR+x} ]] || fail "legacy layout overrides unsupported"
for path in / /usr /usr/local /usr/local/sbin "$0" /opt "$ROOT"; do trusted "$path" 0; done
exec 9<"$ROOT"
flock -n 9 || fail "another deployment is running"
service_uid=$(id -u websh)
[[ $service_uid != 0 && $(systemctl show -p User --value "$UNIT") == websh ]] || fail "unexpected service user"
command_line=$(systemctl show -p ExecStart --value "$UNIT")
[[ $command_line == *" /opt/websh-managed/current/server.py "* ]] || fail "install the managed unit drop-in first"

# Run even the readiness client without root privileges. Never pass a
# password or token. The optional trusted header carries a probe identity.
client=(runuser -u websh -- env -i PATH="$PATH" curl -q --noproxy '*' -s)
port=${WEBSH_PORT:-8765}
[[ $port =~ ^[0-9]{1,5}$ && 10#$port -gt 0 && 10#$port -le 65535 ]] || fail "invalid WEBSH_PORT"
url=http://127.0.0.1:$port
if [[ -n ${WEBSH_SOCKET:-} ]]; then
    [[ $WEBSH_SOCKET == /* ]] || fail "expected an absolute WEBSH_SOCKET"
    client+=(--unix-socket "$WEBSH_SOCKET")
    url=http://localhost
fi
auth=()
if [[ -n ${WEBSH_AUTH_HEADER:-} ]]; then
    [[ $WEBSH_AUTH_HEADER =~ ^[A-Za-z0-9_-]+$ ]] || fail "expected an authentication header name"
    auth=(-H "$WEBSH_AUTH_HEADER: websh-readiness")
fi

# The backend controls the reply. Parse a small JSON object with the
# same unprivileged account as curl, without loading user site packages.
ping_ready() {
    runuser -u websh -- env -i PATH="$PATH" python3 -I -S -c '
import json, sys
raw = sys.stdin.buffer.read(4097)
try:
    reply = json.loads(raw) if len(raw) <= 4096 else None
except (ValueError, RecursionError):
    reply = None
sys.exit(0 if isinstance(reply, dict) and reply.get("ok") is True else 1)'
}

for link in current previous .pending-previous; do
    [[ ! -e $ROOT/$link || -L $ROOT/$link ]] || fail "unexpected file at $link"
done
prev=
if [[ -L $ROOT/current ]]; then
    prev=$(readlink "$ROOT/current")
    [[ $prev =~ ^[0-9a-f]{40}$ ]] || fail "invalid current release"
fi
# The current rename commits a switch. Under the deployment lock a
# pending link either still names current (interrupted before commit),
# or names the old release we must finish recording as previous.
if [[ -L $ROOT/.pending-previous ]]; then
    pending=$(readlink "$ROOT/.pending-previous")
    [[ -n $prev && $pending =~ ^[0-9a-f]{40}$ ]] || fail "invalid pending release"
    if [[ $pending == "$prev" ]]; then
        rm -- "$ROOT/.pending-previous"
    else
        mv -T "$ROOT/.pending-previous" "$ROOT/previous"
        echo "recovered interrupted switch: $pending -> $prev"
    fi
fi
work=$(mktemp -d "$ROOT/.stage.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
if [[ $1 == rollback ]]; then
    [[ -n $prev && -L $ROOT/previous ]] || fail "nothing to roll back to"
    target=$(readlink "$ROOT/previous")
    [[ $target =~ ^[0-9a-f]{40}$ ]] || fail "invalid rollback release"
    [[ $target != "$prev" ]] || fail "rollback release is already current"
else
    if [[ -n $prev ]]; then verify_release "$prev"; fi
    deploy_uid=$(id -u websh-deploy)
    [[ $deploy_uid != 0 && $deploy_uid != "$service_uid" ]] || fail "need a separate deployment user"
    trusted /var 0
    trusted /var/lib 0
    trusted "$SOURCE" "$deploy_uid"
    trusted "$SOURCE/repo.git" "$deploy_uid"
    source_git fetch -q --no-tags --no-recurse-submodules origin '+refs/heads/main:refs/remotes/origin/main'
    target=$(source_git rev-parse --verify 'refs/remotes/origin/main^{commit}')
    [[ $target == "$1" ]] || fail "origin/main differs from the requested revision"
    # No working-tree files, hooks or unit files are installed. Extract
    # only known blobs, verify them against that commit, then publish.
    stage=$work/release
    mkdir -p "$stage/assets"
    for f in "${FILES[@]}"; do
        blob=$(source_git rev-parse --verify "$target:$f")
        [[ $blob =~ ^[0-9a-f]{40}$ ]] || fail "missing blob: $f"
        source_git cat-file blob "$blob" > "$stage/$f"
        [[ -s $stage/$f && $(source_git hash-object --stdin < "$stage/$f") == "$blob" ]] || fail "bad blob: $f"
    done
    (cd "$stage" && sha256sum -- "${FILES[@]}" > SHA256SUMS)
    chmod -R u=rwX,go=rX "$stage"
    if [[ -d $ROOT/$target ]]; then
        verify_release "$target"
        cmp -s "$stage/SHA256SUMS" "$ROOT/$target/SHA256SUMS" || fail "release content differs"
    else
        mv -T "$stage" "$ROOT/$target"
    fi
fi
verify_release "$target"
if [[ $target != "$prev" ]]; then
    ln -s "$target" "$work/current"
    if [[ -n $prev ]]; then ln -sT "$prev" "$ROOT/.pending-previous"; fi
    mv -T "$work/current" "$ROOT/current"
    if [[ -n $prev ]]; then mv -T "$ROOT/.pending-previous" "$ROOT/previous"; fi
fi

echo "selected: $target (before: ${prev:-none})"
[[ ! -L $ROOT/previous ]] || echo "to revert with the same probe settings: $0 rollback"
since=$(date '+%Y-%m-%d %H:%M:%S')
systemctl restart "$UNIT"
up=
for i in {1..50}; do
    if "${client[@]}" -f --max-time 2 "$url/api/ping" | ping_ready; then
        up=1
        break
    fi
    sleep 0.2
done
[[ -n $up ]] || fail "ping failed"
if (( ${#auth[@]} )); then
    code=$("${client[@]}" --max-time 5 -o /dev/null -w '%{http_code}' "$url/")
    [[ $code == 401 ]] || fail "expected HTTP 401 without identity"
fi
for f in websh.js index.html assets/websh-logo.svg; do
    "${client[@]}" -f --max-time 5 "${auth[@]}" "$url/${f#index.html}" |
        cmp -s - "$ROOT/$target/$f" || fail "cannot verify served $f"
done
sleep 2
systemctl is-active --quiet "$UNIT" || fail "service inactive"
journalctl -u "$UNIT" --since "$since" --no-pager -o cat |
    awk '/\[(WARN|ERROR)\]|Traceback/ { bad=1 } END { exit bad }' || fail "inspect the service journal"
echo "DEPLOYED $target"
