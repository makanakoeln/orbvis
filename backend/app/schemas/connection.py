"""Pydantic schemas for monitoring connection configuration."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas._validators import credentialed_url_allowed, normalize_host

# Hosts that should never be reached via the credentialed outbound HTTP path:
# cloud-provider metadata services that would happily hand back IAM tokens to
# anyone who knows to ask. See OWASP SSRF cheatsheet.
_BLOCKED_HOSTS = frozenset(
    {
        "169.254.169.254",  # AWS / GCP / Azure IMDS v1/v2
        "metadata.google.internal",
        "metadata",
    }
)


def _validate_socket_path(value: str | None) -> str | None:
    """Reject Unix-socket paths that an admin shouldn't be able to set.

    Defense in depth: the FormSpec / API endpoints are already admin-gated, but
    the path is fed to the Livestatus client without any further check. Without
    these rules a careless admin could probe arbitrary files (``/etc/shadow``)
    via the connection-test endpoint, or break the connection-storage layer
    with a path containing NULs.
    """
    if value is None or value == "":
        return value
    if "\x00" in value:
        raise ValueError("Socket path must not contain NUL byte")
    if not value.startswith("/"):
        raise ValueError("Socket path must be absolute")
    if ".." in value.split("/"):
        raise ValueError("Socket path must not contain '..'")
    return value


def _validate_safe_url(value: str | None) -> str | None:
    """Restrict checkmk_url / icinga2_url to safe forms.

    Accepts:
      - empty / None
      - absolute path (``/<site>/check_mk``) — OrbVis prepends ``http://127.0.0.1``
      - http(s) URL to a non-metadata host
    Rejects ``javascript:``, ``file:``, ``data:``, userinfo (``user:pass@``),
    and known cloud-metadata hosts.
    """
    if not value:
        return value
    if len(value) > 2048:
        raise ValueError("URL too long")
    s = value.strip()
    if s.startswith("/"):
        if ".." in s.split("/"):
            raise ValueError("URL must not contain '..'")
        return s
    parsed = urlparse(s)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise ValueError("URL must not contain userinfo")
    if normalize_host(parsed.hostname or "") in _BLOCKED_HOSTS:
        raise ValueError("URL host is blocked")
    return s


# Sentinel returned in API responses in place of real secrets. Frontend echoes
# this back unchanged on edit; the route preserves the existing secret in that
# case (see app.api.v1.connections.update_backend).
REDACTED_SECRET = "***REDACTED***"

# A stored secret is kept only while it still goes where it went when it was
# entered: the URL and user it authenticates against.
_SECRET_TARGETS: dict[str, tuple[str, str]] = {
    "automation_secret": ("checkmk_url", "automation_user"),
    "icinga2_password": ("icinga2_url", "icinga2_username"),
}


def keep_stored_secrets(payload: dict[str, object], existing: ConnectionConfig) -> None:
    """Replace echoed redaction sentinels in *payload* with the stored secrets.

    Raises ``ValueError`` when the sentinel comes with a changed target, so a
    secret can never be sent to a URL it was not entered for.
    """
    for field, targets in _SECRET_TARGETS.items():
        if payload.get(field) != REDACTED_SECRET:
            continue
        if any(_norm(payload.get(t)) != _norm(getattr(existing, t)) for t in targets):
            raise ValueError(
                f"Enter {field} again: the stored one is only kept while "
                f"{' and '.join(targets)} stay unchanged"
            )
        payload[field] = getattr(existing, field)


def require_bound_credentials(cfg: ConnectionConfig) -> None:
    """Refuse REST credentials that would go anywhere but the connection's site.

    Checked when a connection is saved; a stored one that predates the rule
    keeps loading, and its client simply sends no credentials.
    """
    if (
        cfg.checkmk_url
        and cfg.automation_user
        and cfg.automation_secret
        and not credentialed_url_allowed(cfg.checkmk_url, cfg.host)
    ):
        raise ValueError(
            "With REST API credentials, the Checkmk URL must be a path on this site "
            "or name the connection's host"
        )


def _norm(value: object) -> str:
    return str(value or "").strip().rstrip("/")


class ConnectionConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: str = Field(..., max_length=64, pattern=r"^[a-zA-Z0-9_\-]+$")
    type: Literal["livestatus", "icinga2", "test"] = "livestatus"
    label: str = Field(default="", max_length=200)
    # Livestatus connection (Unix socket OR TCP, not both)
    socket_path: str | None = Field(default=None, max_length=512)
    host: str | None = Field(default=None, max_length=255)
    # Optional: unix-socket-only setups have no port; UI also emits null when cleared.
    port: int | None = Field(default=None, ge=1, le=65535)
    # TLS for the TCP livestatus path (OMD's `LIVESTATUS_TLS=on` ships stunnel
    # on the 6557 listener). Ignored for unix-socket connections. Defaults to
    # on because every supported OMD version enables TLS by default in current
    # site setups, and a plain TCP connect against a TLS port looks "open" but
    # silently returns garbage — see livestatus.py _query_raw.
    tls: bool = True
    # Default off: OMD ships a self-signed per-site CA which would otherwise
    # need an explicit CA bundle to verify. Admins running with a properly
    # signed cert can opt in.
    tls_verify: bool = False
    timeout: float = Field(default=10.0, ge=0.1, le=300.0)
    checkmk_url: str | None = Field(default=None, description="e.g. /<site>/check_mk")
    automation_user: str | None = Field(default=None, max_length=200)
    automation_secret: str | None = Field(default=None, max_length=512, repr=False)
    # Icinga2 REST API connection
    icinga2_url: str | None = Field(default=None, description="e.g. https://<host>:5665")
    icinga2_username: str | None = Field(default=None, max_length=200)
    icinga2_password: str | None = Field(default=None, max_length=512, repr=False)
    icinga2_verify_ssl: bool = True

    @field_validator("checkmk_url", "icinga2_url")
    @classmethod
    def _safe_url(cls, v: str | None) -> str | None:
        return _validate_safe_url(v)

    @field_validator("socket_path")
    @classmethod
    def _safe_socket_path(cls, v: str | None) -> str | None:
        return _validate_socket_path(v)

    @model_validator(mode="after")
    def _require_type_targets(self) -> ConnectionConfig:
        _require_type_targets(self)
        return self


def _require_type_targets(cfg: ConnectionConfig | ConnectionUpdate) -> None:
    if cfg.type == "livestatus":
        has_socket = bool((cfg.socket_path or "").strip())
        has_host = bool((cfg.host or "").strip())
        if not has_socket and not has_host:
            raise ValueError("Livestatus connection needs either a Unix socket path or a TCP host")
    elif cfg.type == "icinga2":
        if not (cfg.icinga2_url or "").strip():
            raise ValueError("Icinga2 connection needs an API URL")


def _redact(cfg: ConnectionConfig) -> ConnectionConfig:
    """Return a copy of *cfg* with secrets replaced by ``REDACTED_SECRET``.

    Used for API responses so credentials never leave the server. The
    redaction sentinel is recognised by ``update_backend`` to mean
    "keep the stored value".
    """
    return cfg.model_copy(
        update={
            "automation_secret": REDACTED_SECRET if cfg.automation_secret else None,
            "icinga2_password": REDACTED_SECRET if cfg.icinga2_password else None,
        }
    )


ConnectionCreate = ConnectionConfig


class ConnectionUpdate(BaseModel):
    """Full replacement of all mutable fields (id stays fixed)."""

    model_config = ConfigDict(hide_input_in_errors=True)

    type: Literal["livestatus", "icinga2", "test"] = "livestatus"
    label: str = Field(default="", max_length=200)
    socket_path: str | None = Field(default=None, max_length=512)
    host: str | None = Field(default=None, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    tls: bool = True
    tls_verify: bool = False
    timeout: float = Field(default=10.0, ge=0.1, le=300.0)
    checkmk_url: str | None = None
    automation_user: str | None = Field(default=None, max_length=200)
    automation_secret: str | None = Field(default=None, max_length=512, repr=False)
    icinga2_url: str | None = None
    icinga2_username: str | None = Field(default=None, max_length=200)
    icinga2_password: str | None = Field(default=None, max_length=512, repr=False)
    icinga2_verify_ssl: bool = True

    @field_validator("checkmk_url", "icinga2_url")
    @classmethod
    def _safe_url(cls, v: str | None) -> str | None:
        return _validate_safe_url(v)

    @field_validator("socket_path")
    @classmethod
    def _safe_socket_path(cls, v: str | None) -> str | None:
        return _validate_socket_path(v)

    @model_validator(mode="after")
    def _require_type_targets_update(self) -> ConnectionUpdate:
        _require_type_targets(self)
        return self
