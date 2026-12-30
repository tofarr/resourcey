"""The OAuth / OIDC client-config block (issue #151, Part 4 of the auth roadmap).

An OAuth client row is declared once with **full storage truth** — the fields
split into two roles that must not be conflated:

* **verification** (what ``OAuthAuthenticator`` reads per request): ``issuer``,
  ``jwks_uri``, ``audience``, ``algorithms``;
* **flow** (what the *app* reads, not the authenticator): ``auth_url``,
  ``token_url``, ``refresh_url``, ``client_secret``, ``redirect_uri``,
  ``scopes``.

A deployment may declare its clients entirely through the environment
(``APP_OAUTH_CLIENTS_<n>_*``) instead of a table; the same declaration backs the
DB rung, so the authenticator never branches on which one is in play.

``refresh_url`` (the provider's *token* endpoint) is unrelated to
``CookieAuthenticator.refresh_after`` (the framework's own cookie-staleness
margin) — do not conflate them.

This module is part of ``resourcey.auth``; it imports only lower framework layers.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, SecretStr, model_validator

from resourcey.config.config_base import BaseConfig

# The default signature algorithms an OAuth client accepts. The allowlist is
# authoritative — the token header's ``alg`` is never trusted.
DEFAULT_ALGORITHMS: tuple[str, ...] = ("RS256",)

# The explicit opt-out from the ``aud`` check: accept any audience from the
# client's issuer. Only for an issuer dedicated to this one application — if it
# also mints tokens for a sibling app, this reopens the confused-deputy hole
# ``aud`` closes.
ANY_AUDIENCE = "*"


def effective_audience(client: Any) -> str | None:
    """The audience a token is verified against.

    An OIDC ID token's ``aud`` is the client's ``client_id``, so a client that
    names one need not repeat it as ``audience``. A token whose ``aud`` is an API
    identifier rather than the ``client_id`` (a resource server verifying access
    tokens) must state ``audience`` explicitly. ``ANY_AUDIENCE`` (``"*"``) is an
    explicit opt-out from the check, for an issuer dedicated to this application.
    """
    audience = getattr(client, "audience", None)
    if isinstance(audience, str) and audience.strip():
        return audience.strip()
    client_id = getattr(client, "client_id", None)
    if isinstance(client_id, str) and client_id.strip():
        return client_id.strip()
    return None


def jwks_hosts(clients: list[OAuthClientConfig]) -> list[str]:
    """The distinct hosts declared by ``clients``' ``jwks_uri`` values."""
    hosts: list[str] = []
    for client in clients:
        host = urlparse(client.jwks_uri).hostname if client.jwks_uri else None
        if host is not None and host not in hosts:
            hosts.append(host)
    return hosts


class OAuthClientConfig(BaseModel):
    """One configured OAuth / OIDC client.

    ``issuer`` selects the row for a presented token and is validated against
    it. ``jwks_uri`` ``None`` disables inbound verification (a pure outbound /
    flow client). ``audience`` is what binds a token to this application; when it
    is omitted it defaults to ``client_id`` (the ``aud`` of an OIDC ID token), so
    only a client whose tokens carry a different audience — an API identifier for
    a resource server — must state it explicitly. A verifying client with neither
    is a configuration error. A client may set ``audience`` to
    :data:`ANY_AUDIENCE` (``"*"``) to opt out of the check entirely, for an
    issuer dedicated to this application that issues tokens with no ``aud``;
    that is explicit and logged, and reopens the cross-app risk if the issuer
    also serves other applications. ``client_secret`` is ``None`` for a public
    client (PKCE).
    """

    id: str
    provider: str | None = None
    issuer: str
    jwks_uri: str | None = None
    audience: str | None = None
    algorithms: list[str] = Field(default_factory=lambda: list(DEFAULT_ALGORITHMS))
    client_id: str | None = None
    client_secret: SecretStr | None = None
    auth_url: str | None = None
    token_url: str | None = None
    refresh_url: str | None = None
    redirect_uri: str | None = None
    scopes: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    refresh_rotates_token: bool = False
    refresh_is_single_use: bool = False

    @model_validator(mode="after")
    def _verifying_client_has_an_audience(self) -> OAuthClientConfig:
        """A verifying client must have an audience to bind tokens to this app.

        ``aud`` binds a token to the application it was issued for; skipping the
        check accepts any token from the issuer, including one minted for a
        sibling app or a console session. An OIDC ID token's ``aud`` is the
        ``client_id``, so it is derived from that rather than demanded twice; a
        client whose tokens carry a different audience states it explicitly.
        """
        if self.jwks_uri is None:
            return self
        effective = effective_audience(self)
        if effective == ANY_AUDIENCE:
            self.audience = ANY_AUDIENCE
            return self
        if effective is None:
            raise ValueError(
                f"OAuth client {self.id!r} has a jwks_uri but no audience and no "
                "client_id: set the audience this client's tokens carry (its "
                "client_id for an OIDC ID token, or the API identifier for an "
                "access token)"
            )
        if self.audience != effective:
            self.audience = effective
        return self


class IdpConfig(BaseConfig):
    """The OAuth / OIDC config block, parsed under the process-wide prefix.

    ``oauth_clients`` is the config-rung client list
    (``APP_OAUTH_CLIENTS_0_ID`` / ``_ISSUER`` / ``_JWKS_URI`` / …). The block
    also carries the flow-route paths and the refresh-lease / flow-state /
    JWKS-cache tuning. ``oauth_jwks_allowed_hosts`` bounds the SSRF surface of
    a DB-backed client row.
    """

    oauth_clients: list[OAuthClientConfig] = Field(default_factory=list)
    oauth_login_path: str = "oauth/login"
    oauth_callback_path: str = "oauth/callback"
    oauth_refresh_path: str = "oauth/refresh"
    oauth_state_cookie_name: str = "oauth_state"
    oauth_flow_state_ttl_seconds: int = 600
    oauth_refresh_lease_seconds: int = 30
    oauth_jwks_cache_ttl_seconds: int = 300
    oauth_jwks_allowed_hosts: list[str] | None = None

    @property
    def jwks_allowed_hosts(self) -> list[str]:
        """The hosts a JWKS may be fetched from: the explicit list, else the config rung's.

        An operator who declares clients in the environment has already named the
        hosts they trust, so those are the default. A row written to the
        ``oauth_clients`` table is *not* operator-declared, so its ``jwks_uri``
        must be allowlisted explicitly to be fetched at all.
        """
        if self.oauth_jwks_allowed_hosts is not None:
            return list(self.oauth_jwks_allowed_hosts)
        return jwks_hosts(self.oauth_clients)
