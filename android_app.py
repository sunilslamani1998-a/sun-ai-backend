"""Android dashboard and optional, server-verified WebAuthn approval gate.

WebAuthn delegates biometric matching to Android/Chrome. This module never
receives or stores fingerprint/face images; it stores only a public key.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.responses import Response

import database
import learning
import research
from main import app
from security import AuthenticatedUser


DASHBOARD = Path(__file__).parent / "static" / "index.html"
CHALLENGE_TTL = 180
APPROVAL_TICKET_TTL = 90
_challenges: dict[str, dict[str, Any]] = {}
_approval_tickets: dict[str, tuple[str, float]] = {}


def _rp_settings(request: Request) -> tuple[str, str]:
    origin = os.getenv("WEBAUTHN_ORIGIN", "").strip().rstrip("/")
    rp_id = os.getenv("WEBAUTHN_RP_ID", "").strip()
    if not origin:
        origin = f"{request.url.scheme}://{request.url.netloc}".rstrip("/")
    if not rp_id:
        rp_id = request.url.hostname or "localhost"
    return rp_id, origin


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _ensure_credentials_table() -> None:
    with database.get_connection() as connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS webauthn_credentials (
                user_id TEXT PRIMARY KEY,
                credential_id TEXT NOT NULL,
                public_key TEXT NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)


def _get_credential(user_id: str) -> dict[str, Any] | None:
    _ensure_credentials_table()
    with database.get_connection() as connection:
        row = connection.execute(
            "SELECT credential_id, public_key, sign_count FROM webauthn_credentials WHERE user_id=?",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


class WebLearningRequest(BaseModel):
    topic: str = Field(min_length=1, max_length=500)
    max_results: int = Field(default=5, ge=1, le=10)


class ChallengeRequest(BaseModel):
    challenge_id: str = Field(min_length=20, max_length=100)


class CredentialRequest(ChallengeRequest):
    credential: dict[str, Any]


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(DASHBOARD)


@app.post("/api/web-learning")
async def learn_from_web(
    body: WebLearningRequest,
    user_id: AuthenticatedUser,
) -> dict[str, Any]:
    """Search an explicit request and queue excerpts for owner approval."""
    topic = body.topic.strip()
    if not topic:
        raise HTTPException(status_code=422, detail="Research topic cannot be empty.")
    try:
        sources = await research.search_web(topic, body.max_results)
    except research.ResearchConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except research.ResearchProviderError as exc:
        raise HTTPException(status_code=502, detail="Internet search is temporarily unavailable.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not sources:
        return {"topic": topic, "summary": "No useful search results were found.", "sources": [], "approval_status": None, "ai_model_used": False}

    excerpts: list[str] = []
    urls: list[str] = []
    visible_sources: list[dict[str, Any]] = []
    for index, source in enumerate(sources, start=1):
        title = str(source.get("title") or "Untitled source").strip()[:300]
        content = str(source.get("content") or "").strip()[:1500]
        url = str(source.get("url") or "").strip()[:2000]
        excerpts.append(f"[{index}] {title}\n{content}")
        urls.append(url)
        visible_sources.append({"index": index, "title": title, "url": url, "content": content, "published_date": source.get("published_date")})

    summary = "Web search excerpts (no generative AI was used). Verify claims at the sources:\n\n" + "\n\n".join(excerpts)
    record_id = learning.save_learning_record(user_id, topic[:200], summary[:12000], "\n".join(urls)[:1000])
    return {"topic": topic, "summary": summary, "sources": visible_sources, "learning_record_id": record_id, "approval_status": "pending", "ai_model_used": False}


def _webauthn():
    try:
        from webauthn import (
            generate_authentication_options,
            generate_registration_options,
            options_to_json,
            verify_authentication_response,
            verify_registration_response,
        )
        from webauthn.helpers.structs import (
            AuthenticatorSelectionCriteria,
            PublicKeyCredentialDescriptor,
            ResidentKeyRequirement,
            UserVerificationRequirement,
        )
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Passkey support is unavailable; install the webauthn dependency.") from exc
    return (generate_authentication_options, generate_registration_options, options_to_json,
            verify_authentication_response, verify_registration_response,
            AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
            ResidentKeyRequirement, UserVerificationRequirement)


@app.get("/api/biometric/status")
async def biometric_status(request: Request, user_id: AuthenticatedUser) -> dict[str, Any]:
    rp_id, _ = _rp_settings(request)
    return {"available": request.url.scheme == "https" or request.url.hostname in {"localhost", "127.0.0.1"},
            "registered": _get_credential(user_id) is not None, "rp_id": rp_id,
            "method": "Android/Chrome passkey (biometric prompt when supported)"}


@app.post("/api/biometric/register/options")
async def biometric_register_options(request: Request, user_id: AuthenticatedUser) -> dict[str, Any]:
    (_, generate_registration_options, options_to_json, _, _, AuthenticatorSelectionCriteria,
     _, ResidentKeyRequirement, UserVerificationRequirement) = _webauthn()
    rp_id, _ = _rp_settings(request)
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name="SUN.AI · Bittu",
        user_id=user_id.encode("utf-8"),
        user_name=user_id,
        user_display_name="SUN.AI owner",
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    challenge_id = secrets.token_urlsafe(24)
    _challenges[challenge_id] = {"challenge": options.challenge, "kind": "register", "user": user_id, "expires": time.monotonic() + CHALLENGE_TTL}
    return {"challenge_id": challenge_id, "publicKey": json.loads(options_to_json(options))}


@app.post("/api/biometric/register/verify")
async def biometric_register_verify(body: CredentialRequest, request: Request, user_id: AuthenticatedUser) -> dict[str, Any]:
    (_, _, _, _, verify_registration_response, _, _, _, _) = _webauthn()
    pending = _challenges.pop(body.challenge_id, None)
    if not pending or pending["kind"] != "register" or pending["user"] != user_id or pending["expires"] < time.monotonic():
        raise HTTPException(status_code=400, detail="Registration challenge expired; try again.")
    rp_id, origin = _rp_settings(request)
    try:
        verification = verify_registration_response(
            credential=body.credential,
            expected_challenge=pending["challenge"],
            expected_rp_id=rp_id,
            expected_origin=origin,
            require_user_verification=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Passkey verification failed.") from exc
    _ensure_credentials_table()
    with database.get_connection() as connection:
        connection.execute(
            "INSERT INTO webauthn_credentials(user_id,credential_id,public_key,sign_count,created_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET credential_id=excluded.credential_id, public_key=excluded.public_key, sign_count=excluded.sign_count, created_at=excluded.created_at",
            (user_id, _b64(verification.credential_id), _b64(verification.credential_public_key), verification.sign_count, database.utc_now()),
        )
    return {"success": True, "message": "Passkey registered. Android may request fingerprint, face, or device PIN based on your device settings."}


@app.post("/api/biometric/auth/options")
async def biometric_auth_options(request: Request, user_id: AuthenticatedUser) -> dict[str, Any]:
    (generate_authentication_options, _, options_to_json, _, _, _, PublicKeyCredentialDescriptor, _, UserVerificationRequirement) = _webauthn()
    saved = _get_credential(user_id)
    if not saved:
        raise HTTPException(status_code=409, detail="Register a passkey first.")
    rp_id, _ = _rp_settings(request)
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=[PublicKeyCredentialDescriptor(id=_unb64(saved["credential_id"]))],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    challenge_id = secrets.token_urlsafe(24)
    _challenges[challenge_id] = {"challenge": options.challenge, "kind": "approval", "user": user_id, "expires": time.monotonic() + CHALLENGE_TTL}
    return {"challenge_id": challenge_id, "publicKey": json.loads(options_to_json(options))}


@app.post("/api/biometric/auth/verify")
async def biometric_auth_verify(body: CredentialRequest, request: Request, user_id: AuthenticatedUser) -> dict[str, Any]:
    (_, _, _, verify_authentication_response, _, _, _, _, _) = _webauthn()
    pending = _challenges.pop(body.challenge_id, None)
    saved = _get_credential(user_id)
    if not pending or pending["kind"] != "approval" or pending["user"] != user_id or pending["expires"] < time.monotonic() or not saved:
        raise HTTPException(status_code=400, detail="Approval challenge expired; try again.")
    rp_id, origin = _rp_settings(request)
    try:
        verification = verify_authentication_response(
            credential=body.credential,
            expected_challenge=pending["challenge"],
            expected_rp_id=rp_id,
            expected_origin=origin,
            credential_public_key=_unb64(saved["public_key"]),
            credential_current_sign_count=int(saved["sign_count"]),
            require_user_verification=True,
        )
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Biometric/passkey approval was not verified.") from exc
    with database.get_connection() as connection:
        connection.execute("UPDATE webauthn_credentials SET sign_count=? WHERE user_id=?", (verification.new_sign_count, user_id))
    ticket = secrets.token_urlsafe(32)
    _approval_tickets[ticket] = (user_id, time.monotonic() + APPROVAL_TICKET_TTL)
    return {"success": True, "approval_ticket": ticket, "expires_in": APPROVAL_TICKET_TTL}


@app.middleware("http")
async def require_passkey_for_review(request: Request, call_next):
    """Require a recent, one-use passkey check for approval/status mutations when enrolled."""
    protected = request.method == "PATCH" and (
        request.url.path.startswith("/api/learning/") or request.url.path.startswith("/api/improvements/")
    )
    if protected:
        _ensure_credentials_table()
        with database.get_connection() as connection:
            enrolled = connection.execute("SELECT 1 FROM webauthn_credentials LIMIT 1").fetchone() is not None
        if enrolled:
            ticket = request.headers.get("X-Biometric-Approval", "")
            entry = _approval_tickets.pop(ticket, None)
            if not entry or entry[0] != "owner" or entry[1] < time.monotonic():
                return Response(content='{"detail":"Biometric approval is required."}', status_code=403, media_type="application/json")
    return await call_next(request)
