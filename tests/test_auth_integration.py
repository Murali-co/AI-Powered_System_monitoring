from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from healing import auth
from healing.config import Settings
from healing.db import now
from healing.remediation import eligible_operation


def staged_settings(**overrides):
    values = dict(
        environment="staging",
        rollout="shadow",
        mode="live",
        gateway_token="gateway-fixture",
        database_url="postgresql+psycopg://app@localhost/staging",
        oidc_issuer="https://identity.example",
        oidc_audience="incident-app",
        oidc_jwks_url="https://identity.example/jwks",
        inventory_file="assets.json",
        service_monitor_token="monitor-fixture-with-24-chars",
    )
    return Settings(_env_file=None, **(values | overrides))


def test_verified_asset_scoped_oidc(monkeypatch):
    config = staged_settings()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(auth, "settings", lambda: config)
    monkeypatch.setattr(
        auth,
        "jwks",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=private_key.public_key())
        ),
    )
    time = int(now().timestamp())
    claims = {
        "iss": config.oidc_issuer,
        "aud": config.oidc_audience,
        "sub": "verified",
        "iat": time,
        "exp": time + 120,
        "healing_grants": {"staging": {"read": ["orders"], "approve": ["orders"]}},
    }

    def verify(changes):
        token = jwt.encode(claims | changes, private_key, algorithm="RS256")
        return auth.authenticate(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token))

    principal = verify({})
    assert principal.subject == "oidc:verified"
    assert principal.permits("approve", "staging", "orders")
    assert not principal.permits("approve", "staging", "inventory")
    assert not principal.permits("approve", "production", "orders")
    for change in ({"aud": "elsewhere"}, {"iss": "https://untrusted.example"}, {"exp": time - 1}):
        with pytest.raises(HTTPException, match="Identity verification failed"):
            verify(change)


def test_production_startup_and_shadow_have_explicit_dispatch_policy():
    with pytest.raises(ValidationError):
        Settings(environment="production", rollout="active", mode="live")
    shadow = staged_settings()
    assert eligible_operation(shadow, "restart_orders", "orders")
    assert not eligible_operation(shadow, "restart_orders", "orders", dispatch=True)
    with pytest.raises(ValidationError):
        staged_settings(rollout="active", write_allowlist={"orders:restart_orders"})
    token = "adapter-fixture-long-scoped-token"
    active = staged_settings(
        rollout="active",
        write_allowlist={"orders:restart_orders"},
        read_adapter_url="https://read.example",
        read_adapter_token=token,
        change_adapter_url="https://change.example",
        change_adapter_token=token,
        probe_adapter_url="https://probe.example",
        probe_adapter_token=token,
    )
    assert eligible_operation(active, "restart_orders", "orders", dispatch=True)
    assert not eligible_operation(active, "restart_inventory", "inventory", dispatch=True)
