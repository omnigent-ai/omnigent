"""Agent Host Protocol (AHP) host for Omnigent sessions.

AHP (https://microsoft.github.io/agent-host-protocol/) is the JSON-RPC protocol
VS Code's Agents window speaks to remote agent hosts. This package translates
Omnigent sessions into AHP's root, session and chat channels:

- :mod:`omnigent.ahp.protocol` holds wire constants, URIs and error types.
- :mod:`omnigent.ahp.translate` turns session items and stream events into AHP
  state and actions.
- :mod:`omnigent.ahp.backend` reaches sessions through the public session API.
- :mod:`omnigent.ahp.connection` runs one AHP connection over any transport.

The server exposes the host at ``WS /v1/ahp`` (see
:mod:`omnigent.server.routes.ahp`) behind the ``ahp_host`` release feature.
"""
