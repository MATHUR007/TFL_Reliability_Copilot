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


# ---------------------------------------------------------------------------------------
# In-memory S3 (the subset of the boto3 client the project uses)
# ---------------------------------------------------------------------------------------
import hashlib  # noqa: E402
from datetime import UTC, datetime  # noqa: E402


class FakeClientError(Exception):
    """Looks like botocore.exceptions.ClientError (has .response['Error']['Code'])."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Body:
    def __init__(self, data: bytes):
        self._d = data

    def read(self) -> bytes:
        return self._d


class FakeS3Client:
    """Deterministic, paginating, call-counting stand-in for a boto3 S3 client."""

    def __init__(self, page_size: int = 1000):
        self.objects: dict[str, bytes] = {}
        self.page_size = page_size
        self.calls: dict[str, int] = {}
        self.fail_next: dict[str, Exception] = {}

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1
        if name in self.fail_next:
            raise self.fail_next.pop(name)

    def put_object(self, Bucket, Key, Body, **kw):  # noqa: N803
        self._count("put")
        self.objects[Key] = Body if isinstance(Body, bytes) else bytes(Body)
        return {}

    def get_object(self, Bucket, Key):  # noqa: N803
        self._count("get")
        if Key not in self.objects:
            raise FakeClientError("NoSuchKey")
        return {"Body": _Body(self.objects[Key])}

    def head_object(self, Bucket, Key):  # noqa: N803
        self._count("head")
        if Key not in self.objects:
            raise FakeClientError("404")
        d = self.objects[Key]
        return {"ContentLength": len(d), "ETag": f'"{hashlib.md5(d).hexdigest()}"',
                "LastModified": datetime.now(UTC)}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self._count("delete")
        self.objects.pop(Key, None)

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, ContinuationToken=None, **kw):  # noqa: N803
        self._count("list")
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        prefixes: list[str] = []
        if Delimiter:
            files = []
            for k in keys:
                rest = k[len(Prefix):]
                if Delimiter in rest:
                    p = Prefix + rest.split(Delimiter)[0] + Delimiter
                    if p not in prefixes:
                        prefixes.append(p)
                else:
                    files.append(k)
            keys = files
        start = int(ContinuationToken or 0)
        page = keys[start:start + self.page_size]
        out = {"Contents": [{"Key": k, "Size": len(self.objects[k]),
                             "LastModified": datetime.now(UTC)} for k in page],
               "CommonPrefixes": [{"Prefix": p} for p in prefixes] if start == 0 else [],
               "IsTruncated": start + self.page_size < len(keys)}
        if out["IsTruncated"]:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out
