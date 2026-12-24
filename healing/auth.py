import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from healing.config import settings

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    subject: str
    environment: str
    grants: dict
    expires_at: datetime | None = None

    def permits(self, action, environment, asset_id=None):
        allowed = self.grants.get(action, ())
        return self.environment == environment and ("*" in allowed or asset_id in allowed)


@lru_cache
def jwks(url):
    return jwt.PyJWKClient(url, timeout=3)


def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if not credentials or len(credentials.credentials) > 16000:
        raise HTTPException(401, "Bearer identity required")
    token = credentials.credentials
    config = settings()
    if config.environment == "lab":
        operators = {"read": ["*"], "report": ["*"], "approve": ["*"], "pause": ["*"]}
        entries = (
            (config.lab_operator_token, "lab:operator", operators),
            (config.lab_second_token, "lab:second", operators),
            (config.lab_monitor_token, "lab:alertmanager", {"alert": ["*"]}),
        )
    else:
        entries = (
            (config.service_monitor_token, f"{config.environment}:alertmanager", {"alert": ["*"]}),
        )
    for secret, subject, grants in entries:
        value = secret.get_secret_value()
        if value and secrets.compare_digest(token.encode(), value.encode()):
            return Principal(subject, config.environment, grants)
    if config.environment == "lab":
        raise HTTPException(401, "Invalid lab credential")
    try:
        key = jwks(config.oidc_jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256", "ES256"],
            issuer=config.oidc_issuer,
            audience=config.oidc_audience,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
        grants = claims.get("healing_grants", {}).get(config.environment, {})
        if not isinstance(grants, dict) or any(
            not isinstance(assets, list) or any(not isinstance(a, str) for a in assets)
            for assets in grants.values()
        ):
            raise ValueError("invalid grants")
        subject = claims["sub"]
        if not isinstance(subject, str) or not 1 <= len(subject) <= 270:
            raise ValueError("invalid subject")
        return Principal(
            f"oidc:{subject}",
            config.environment,
            grants,
            datetime.fromtimestamp(claims["exp"], UTC),
        )
    except (jwt.PyJWTError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise HTTPException(401, "Identity verification failed") from exc


def require(principal, action, environment, asset_id=None):
    if not principal.permits(action, environment, asset_id):
        raise HTTPException(403, "Scope denied")
