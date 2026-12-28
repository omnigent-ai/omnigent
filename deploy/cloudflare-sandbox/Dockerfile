# The sandbox image: the official Omnigent host image plus an entrypoint that
# starts the host from the launch the controller Worker passes in.
#
# `wrangler deploy` builds this and pushes it to your account's registry. Pin
# the base by digest (ghcr.io/omnigent-ai/omnigent-host@sha256:...) when a
# rollout must stay on fixed image contents; keep it at the version of your
# Omnigent server.
FROM ghcr.io/omnigent-ai/omnigent-host:latest
USER root
RUN command -v omnigent && command -v setpriv && id -u sandbox
COPY start_host.sh /usr/local/bin/omnigent-cloudflare-start-host
RUN chmod 755 /usr/local/bin/omnigent-cloudflare-start-host
USER sandbox
ENV HOME=/sandbox
WORKDIR /sandbox
ENTRYPOINT ["/usr/local/bin/omnigent-cloudflare-start-host"]
