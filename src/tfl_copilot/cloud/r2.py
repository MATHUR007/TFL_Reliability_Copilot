"""Configuration and client for Cloudflare R2 (or any S3-compatible endpoint).

Secrets rules enforced here:
* credentials come only from environment variables / ``st.secrets`` - never from files in the repo
* ``repr()``/``str()`` of a config never contains the secret
* error messages list the NAMES of missing settings, never their values
* a non-HTTPS endpoint is refused unless it is loopback (used by the local fake S3 in tests)
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
ENV_NAMES = ("R2_ACCOUNT_ID (or R2_ENDPOINT_URL)", "R2_BUCKET", "R2_ACCESS_KEY_ID",
             "R2_SECRET_ACCESS_KEY")


class ConfigError(RuntimeError):
    """Cloud settings are missing or invalid. The message never contains a secret value."""


def _clean(v: Any) -> str:
    return str(v).strip() if v is not None else ""


@dataclass(frozen=True)
class R2Config:
    endpoint_url: str
    bucket: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)
    raw_prefix: str = "raw"
    compacted_prefix: str = "compacted"
    published_prefix: str = "published"

    def __post_init__(self) -> None:
        u = urlparse(self.endpoint_url)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in LOOPBACK):
            raise ConfigError("The storage endpoint must be an https:// URL "
                              "(plain http is only accepted for localhost).")
        if not u.hostname:
            raise ConfigError("The storage endpoint URL has no host name.")

    def __repr__(self) -> str:  # explicit: never print credentials
        return f"R2Config(endpoint_url={self.endpoint_url!r}, bucket={self.bucket!r}, ...)"

    __str__ = __repr__

    # ---- constructors -------------------------------------------------------------------
    @classmethod
    def from_mapping(cls, m: Mapping[str, Any]) -> R2Config:
        """Keys: endpoint_url | account_id, bucket, access_key_id, secret_access_key,
        optional raw_prefix / compacted_prefix / published_prefix."""
        endpoint = _clean(m.get("endpoint_url"))
        account = _clean(m.get("account_id"))
        if not endpoint and account:
            endpoint = f"https://{account}.r2.cloudflarestorage.com"
        missing = []
        if not endpoint:
            missing.append(ENV_NAMES[0])
        for key, label in (("bucket", ENV_NAMES[1]), ("access_key_id", ENV_NAMES[2]),
                           ("secret_access_key", ENV_NAMES[3])):
            if not _clean(m.get(key)):
                missing.append(label)
        if missing:
            raise ConfigError("Missing cloud storage settings: " + ", ".join(missing))
        extra = {k: _clean(m[k]).strip("/") for k in
                 ("raw_prefix", "compacted_prefix", "published_prefix") if _clean(m.get(k))}
        return cls(endpoint, _clean(m["bucket"]), _clean(m["access_key_id"]),
                   _clean(m["secret_access_key"]), **extra)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> R2Config:
        env = os.environ if env is None else env
        return cls.from_mapping({
            "endpoint_url": env.get("R2_ENDPOINT_URL"), "account_id": env.get("R2_ACCOUNT_ID"),
            "bucket": env.get("R2_BUCKET"), "access_key_id": env.get("R2_ACCESS_KEY_ID"),
            "secret_access_key": env.get("R2_SECRET_ACCESS_KEY"),
            "raw_prefix": env.get("R2_RAW_PREFIX"),
            "compacted_prefix": env.get("R2_COMPACTED_PREFIX"),
            "published_prefix": env.get("R2_PUBLISHED_PREFIX"),
        })

    @property
    def db_key(self) -> str:
        return f"{self.published_prefix}/dashboard.duckdb"

    @property
    def meta_key(self) -> str:
        return f"{self.published_prefix}/latest.json"


def make_client(cfg: R2Config) -> Any:
    """boto3 S3 client pointed at R2. boto3 is imported lazily (it is an optional group)."""
    import boto3
    from botocore.config import Config

    kwargs: dict[str, Any] = dict(
        signature_version="s3v4",
        retries={"max_attempts": 5, "mode": "standard"},
        connect_timeout=10, read_timeout=60,
        s3={"addressing_style": "path"},
    )
    # boto3 >= 1.36 adds optional checksum headers by default; R2 documents turning them off
    # unless required, so request/response checksums are only used when an operation needs one.
    kwargs.update(request_checksum_calculation="when_required",
                  response_checksum_validation="when_required")
    try:
        conf = Config(**kwargs)
    except TypeError:  # older botocore without those options
        kwargs.pop("request_checksum_calculation")
        kwargs.pop("response_checksum_validation")
        conf = Config(**kwargs)
    return boto3.client(
        "s3", endpoint_url=cfg.endpoint_url, aws_access_key_id=cfg.access_key_id,
        aws_secret_access_key=cfg.secret_access_key, region_name="auto", config=conf)
