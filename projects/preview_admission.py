"""FIFO admission for live preview and an atomic view for the web SSE stream."""

import json
import logging
from pathlib import Path
from time import monotonic

from django.conf import settings

logger = logging.getLogger(__name__)


class PreviewAdmission:
    ticket_lifetime = 24

    def __init__(self):
        self.waiting = {}

    def _prune(self, now):
        self.waiting = {key: (ticket, deadline) for key, (ticket, deadline) in self.waiting.items() if deadline > now}

    def request(self, key, free, *, now=None):
        now = monotonic() if now is None else now
        self._prune(now)
        ticket, _ = self.waiting.get(key, (now, now))
        self.waiting[key] = (ticket, now + self.ticket_lifetime)
        if key in tuple(self.waiting)[:free]:
            self.waiting.pop(key)
            return True
        return False

    def publish(self, free):
        path = settings.TINYMIST_PREVIEW_QUEUE_STATE
        if not path:
            return
        self._prune(monotonic())
        target = Path(path)
        temporary = target.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps({
                "free": free,
                "tickets": [[project, user, ticket, expires] for (project, user), (ticket, expires) in self.waiting.items()],
            }), encoding="utf-8")
            temporary.replace(target)
        except OSError:
            logger.exception("Could not publish live preview availability")


def eligible_preview_ticket(project_id, user_id):
    path = settings.TINYMIST_PREVIEW_QUEUE_STATE
    if not path:
        return None
    try:
        snapshot = json.loads(Path(path).read_text(encoding="utf-8"))
        now = monotonic()
        waiting = [(project, user, ticket) for project, user, ticket, expires in snapshot["tickets"] if expires > now]
        for project, user, ticket in waiting[:snapshot["free"]]:
            if (project, user) == (project_id, user_id):
                return ticket
    except (OSError, ValueError):
        return None
    return None
