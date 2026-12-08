"""Bounded owner-host discovery shared by request callers and background workers."""

import threading
from collections import OrderedDict

from omnigent.db.db_models import current_workspace_id
from omnigent.stores.host_store import HostStore, OwnedHostSelection


class RoleHostDiscovery:
    """Keep pagination progress even on a project plane without background workers."""

    def __init__(self) -> None:
        self._cursors: OrderedDict[tuple[int, str, str], str] = OrderedDict()
        self._lock = threading.Lock()

    def select(self, store: HostStore, owner_id: str, project_id: str) -> OwnedHostSelection:
        key = (current_workspace_id(), owner_id, project_id)
        with self._lock:
            after = self._cursors.get(key)
        selected = store.first_online_owned_host(owner_id, after=after)
        with self._lock:
            # A concurrent caller or availability event may already have advanced/reset it.
            if self._cursors.get(key) == after:
                if selected.next_after is not None:
                    self._cursors[key] = selected.next_after
                    self._cursors.move_to_end(key)
                    while len(self._cursors) > 1000:
                        self._cursors.popitem(last=False)
                else:
                    self._cursors.pop(key, None)
        return selected

    def reset_owner(self, owner_id: str) -> None:
        with self._lock:
            for key in list(self._cursors):
                if key[:2] == (current_workspace_id(), owner_id):
                    self._cursors.pop(key, None)
