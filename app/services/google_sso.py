"""Google Sign-In (OAuth 2.0 / OpenID Connect) integration.

Verifies a Google ID token coming from the browser, then looks up or creates the
matching RGBAST account. The ID token is verified against Google's public JWKS;
we do not contact Google with any user secret.
"""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timezone

from dotenv import load_dotenv
import jwt
from jwt import PyJWKClient
from sqlmodel import select

from app.core.database import SessionDep
from app.models.user import User
from app.schemas.auth import LoginResponse
from app.services.auth import AuthService
from app.services.user import UserService

GOOGLE_JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}

_jwk_client: PyJWKClient | None = None


def _get_google_client_id() -> str:
    load_dotenv()
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    if not client_id:
        raise RuntimeError("GOOGLE_CLIENT_ID is not configured on the server.")
    return client_id


def _get_jwk_client() -> PyJWKClient:
    global _jwk_client
    if _jwk_client is None:
        _jwk_client = PyJWKClient(GOOGLE_JWKS_URI, cache_keys=True)
    return _jwk_client


def _verify_id_token(id_token: str) -> dict:
    client_id = _get_google_client_id()
    signing_key = _get_jwk_client().get_signing_key_from_jwt(id_token).key
    claims = jwt.decode(
        id_token,
        signing_key,
        algorithms=["RS256"],
        audience=client_id,
        issuer=list(GOOGLE_ISSUERS),
        options={"require": ["exp", "iat", "aud", "iss", "sub"]},
    )
    if not claims.get("email"):
        raise ValueError("Google account has no email.")
    if claims.get("email_verified") is False:
        raise ValueError("Google account email is not verified.")
    return claims


_USERNAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slugify_username(raw: str) -> str:
    cleaned = _USERNAME_RE.sub("", raw).strip("._-")
    return cleaned[:40] if cleaned else ""


def _generate_unique_username(claims: dict, session: SessionDep) -> str:
    email = claims.get("email", "")
    base_candidates = [
        _slugify_username(email.split("@", 1)[0]),
        _slugify_username(claims.get("name", "")),
    ]
    base = next((b for b in base_candidates if b), "")
    if not base:
        base = f"user{secrets.randbelow(100000):05d}"

    candidate = base
    suffix = 0
    while session.exec(select(User).where(User.username == candidate)).first() is not None:
        suffix += 1
        if suffix >= 50:
            candidate = f"{base}{secrets.randbelow(1_000_000):06d}"
            if session.exec(select(User).where(User.username == candidate)).first() is None:
                return candidate
            continue
        candidate = f"{base}{suffix}"
    return candidate


class GoogleSSOService:
    @staticmethod
    def authenticate(id_token: str, session: SessionDep) -> LoginResponse:
        claims = _verify_id_token(id_token)
        sub = str(claims["sub"])
        email = AuthService._normalize_email(claims["email"])

        user = session.exec(select(User).where(User.google_sub == sub)).first()
        if user is None:
            user = UserService.get_user_model_by_email(email, session)
            if user is not None:
                user.google_sub = sub
                if not user.is_email_verified:
                    user.is_email_verified = True
                    user.email_verified_at = datetime.now(timezone.utc)
                session.add(user)
                session.commit()
                session.refresh(user)

        if user is None:
            username = _generate_unique_username(claims, session)
            firstname = (claims.get("given_name") or None)
            lastname = (claims.get("family_name") or None)
            user = User(
                username=username,
                email=email,
                firstname=firstname,
                lastname=lastname,
                password=None,
                google_sub=sub,
                is_email_verified=True,
                email_verified_at=datetime.now(timezone.utc),
            )
            session.add(user)
            session.commit()
            session.refresh(user)

        access_token = AuthService.create_access_token_for_user(user)
        return LoginResponse(
            access_token=access_token,
            username=user.username,
            firstname=user.firstname,
            lastname=user.lastname,
            email=user.email,
        )
