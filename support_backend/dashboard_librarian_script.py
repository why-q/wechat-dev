from __future__ import annotations

import base64
import hashlib

from .dashboard_librarian_script_history import _LIBRARIAN_SCRIPT_HISTORY
from .dashboard_librarian_script_operations import _LIBRARIAN_SCRIPT_OPERATIONS
from .dashboard_librarian_script_queue import _LIBRARIAN_SCRIPT_QUEUE

_LIBRARIAN_TABS_SCRIPT = "".join((
    _LIBRARIAN_SCRIPT_QUEUE,
    _LIBRARIAN_SCRIPT_HISTORY,
    _LIBRARIAN_SCRIPT_OPERATIONS,
))

_LIBRARIAN_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_LIBRARIAN_TABS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
