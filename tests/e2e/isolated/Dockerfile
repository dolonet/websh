FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium openssh-client openssh-server python3 python3-cryptography \
      tmux iproute2 iptables sudo nginx libnginx-mod-stream curl openssl \
      procps ca-certificates fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash e2e \
    && printf 'e2e ALL=(ALL) NOPASSWD: ALL\n' >/etc/sudoers.d/websh-e2e \
    && chmod 440 /etc/sudoers.d/websh-e2e \
    && printf '#!/bin/sh\nexec /usr/bin/chromium --headless=new "$@"\n' >/usr/local/bin/chromium-headless \
    && chmod +x /usr/local/bin/chromium-headless
ENV E2E_CHROME=/usr/local/bin/chromium-headless E2E_CHROME_FULL=/usr/bin/chromium
COPY entrypoint.sh /usr/local/bin/websh-e2e-entrypoint
ENTRYPOINT ["/usr/local/bin/websh-e2e-entrypoint"]
