"""Request IDs for correlating audit records, access logs and responses."""

from __future__ import annotations

import random


def new_request_id() -> str:
    """A fresh 32-character lowercase hex ID, like ``uuid.uuid4().hex``.

    The ID only correlates a request's logs and audit records; it isn't a secret.
    ``uuid4`` reads the kernel's random source and holds the GIL through that system
    call, which stalls every other request when the host is busy. The ``random``
    module needs no system call and is reseeded in forked children.
    """
    return f"{random.getrandbits(128):032x}"
