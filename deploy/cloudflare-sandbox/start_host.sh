#!/bin/sh
# Entrypoint of the sandbox container: prepare the workspace, then run
# `omnigent host`, which opens an OUTBOUND tunnel to the server. The controller
# Worker passes the launch in the environment: OMNIGENT_HOST_ID /
# OMNIGENT_HOST_NAME / OMNIGENT_HOST_TOKEN / OMNIGENT_SERVER, optionally
# OMNIGENT_HOST_CONFIG_JSON and OMNIGENT_REPO_URL (+ _BRANCH / _NAME), plus
# whatever `sandbox.cloudflare.env` names on the server.
set -eu

: "${OMNIGENT_SERVER:?missing server URL}"
: "${OMNIGENT_HOST_ID:?missing host identity}"
: "${OMNIGENT_HOST_NAME:?missing host name}"
: "${OMNIGENT_HOST_TOKEN:?missing launch token}"

# The interpreter of the image's omnigent install.
PYTHON="$(dirname "$(readlink -f "$(command -v omnigent)")")/python"
[ -x "$PYTHON" ] || PYTHON=python3

# Deployment-supplied host config. There is no exec transport to install it
# from the server side, so it rides the launch and the image's omnigent renders
# the shared write command. It may hold credentials: drop it from the
# environment so the runner and the agent do not inherit it.
if [ -n "${OMNIGENT_HOST_CONFIG_JSON:-}" ]; then
  HOST_CONFIG_CMD="$("$PYTHON" -c '
import json
import os

from omnigent.onboarding.sandboxes.base import render_host_config_write_command

print(render_host_config_write_command(json.loads(os.environ["OMNIGENT_HOST_CONFIG_JSON"])))
')"
  unset OMNIGENT_HOST_CONFIG_JSON
  eval "$HOST_CONFIG_CMD"
fi
unset OMNIGENT_HOST_CONFIG_JSON

WORKSPACE="$HOME/workspace"
mkdir -p "$WORKSPACE"
cd "$WORKSPACE"

if [ -n "${OMNIGENT_REPO_URL:-}" ]; then
  # Keep in step with workspacePath() in src/protocol.js, which tells the
  # server where the agent starts: a name that is not a plain directory name
  # becomes "repo", so the clone cannot land outside the workspace.
  REPO_DIR_NAME="${OMNIGENT_REPO_NAME:-}"
  case "$REPO_DIR_NAME" in
    "" | [!A-Za-z0-9]* | *[!A-Za-z0-9._-]*) REPO_DIR_NAME=repo ;;
  esac
  if [ -n "${OMNIGENT_REPO_BRANCH:-}" ]; then
    git clone --branch "$OMNIGENT_REPO_BRANCH" --single-branch -- "$OMNIGENT_REPO_URL" "$WORKSPACE/$REPO_DIR_NAME"
  else
    git clone -- "$OMNIGENT_REPO_URL" "$WORKSPACE/$REPO_DIR_NAME"
  fi
  cd "$WORKSPACE/$REPO_DIR_NAME"
fi

# Cloudflare gives even a non-root user a full ambient capability set. bwrap,
# which Omnigent uses to confine an agent's tools, refuses to run like that
# ("Unexpected capabilities but not setuid"). Nothing here needs a capability,
# so the host starts without them.
exec setpriv --inh-caps=-all --ambient-caps=-all omnigent host --server "$OMNIGENT_SERVER"
