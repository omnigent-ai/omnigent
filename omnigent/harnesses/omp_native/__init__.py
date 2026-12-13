"""Native omp (oh-my-pi) harness support.

omp is a pi-RPC-compatible TUI: it speaks the same ``--mode rpc``
protocol as pi, so the pi-native bridge extension drives it unchanged.
This package gives omp a first-class harness identity so that model
scoping, telemetry labels, and failure attribution say ``omp-native``
instead of borrowing ``pi-native``.
"""
