"""Small test doubles for the HTTP layer."""


class FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if self._payload is ValueError:
            raise ValueError("bad json")
        return self._payload


class FakeSession:
    """Plays back queued responses/exceptions and records the calls."""

    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {}), timeout))
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
