#!/bin/bash
set -euo pipefail
[[ -n "${WEBSH_HOST_NETNS:-}" && "$(readlink /proc/self/ns/net)" != "$WEBSH_HOST_NETNS" ]] ||
    { echo "Disposable network namespace required" >&2; exit 2; }
mkdir -p /run/sshd
password=$(openssl rand -hex 24)
printf 'e2e:%s\n' "$password" | chpasswd
export E2E_SSH_USER=e2e E2E_SSH_HOST=127.0.0.1 E2E_SSH_PASSWORD="$password"
unset E2E_SUDO_PASSWORD
# Generate distinct keys for each run, including the host-identity scenario.
ssh-keygen -q -t ed25519 -N '' -f /run/websh-test-host
cat >/run/websh-test-sshd.conf <<'CONFIG'
ListenAddress 127.0.0.1
Port 22
HostKey /run/websh-test-host
PasswordAuthentication yes
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers e2e
UsePAM no
PrintMotd no
PrintLastLog no
AllowAgentForwarding no
AllowTcpForwarding no
PermitUserRC no
LogLevel ERROR
CONFIG
/usr/sbin/sshd -D -e -f /run/websh-test-sshd.conf >/tmp/websh-sshd.log 2>&1 &
sshd_pid=$!
trap 'kill "$sshd_pid" 2>/dev/null || true' EXIT
cd /work
out=$(mktemp)
set +e
runuser -u e2e -- env HOME=/home/e2e node tests/e2e/run.mjs "$@" | tee "$out"
rc=${PIPESTATUS[0]}
set -e
(( rc == 0 )) || exit "$rc"
grep -Eq 'scenarios run: [1-9][0-9]* +failed: 0 +skipped: 0 ' "$out" ||
    { echo 'Required scenarios skipped or missing' >&2; exit 1; }
