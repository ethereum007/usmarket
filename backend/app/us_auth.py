"""Strict identity boundary for the standalone US product.

No inherited premium pricing, broker connection, Host/Origin trust or automatic
local user. The explicit loopback preview harness owns its test override.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
import os
from uuid import UUID
from threading import BoundedSemaphore

import httpx
from fastapi import HTTPException, Request
from app.config import settings
from app.services.us_target import dedicated_supabase_origin


AUTH_DEADLINE_SECONDS = 5.0
MAX_AUTH_RESPONSE_BYTES = 256 * 1024
# A synchronous nonblocking reservation is safe across event loops/threads and
# never queues private requests behind a slow identity provider.
_AUTH_CAPACITY = BoundedSemaphore(8)


def unique_identity_fields(pairs):
    """Reject ambiguous JSON objects, including escaped keys and metadata."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate identity response field')
        result[key] = value
    return result


def unauthorized():
    return HTTPException(401, 'Sign in to the US workspace', headers={'WWW-Authenticate':'Bearer'})


def configured_invites() -> set[str]:
    raw = os.getenv('US_INVITED_USER_IDS', '')
    members = [value.strip() for value in raw.split(',') if value.strip()]
    if not 1 <= len(members) <= 500 or len(raw) > 20000:
        raise ValueError('Private invitation configuration is invalid')
    return {str(UUID(value)) for value in members}


async def verify_us_token(token: str) -> dict:
    if not _AUTH_CAPACITY.acquire(blocking=False):
        raise HTTPException(503, 'US authentication is temporarily unavailable')
    try:
        return await _verify_us_token(token)
    finally:
        _AUTH_CAPACITY.release()


async def _verify_us_token(token: str) -> dict:
    origin = settings.SUPABASE_URL
    public_key = settings.SUPABASE_ANON_KEY
    if not dedicated_supabase_origin(origin) or not public_key:
        raise HTTPException(503, 'US authentication is not configured')
    origin = origin.rstrip('/')
    try:
        # HTTPX read timeouts apply between chunks; bound the whole verification
        # request as well so a slow provider cannot hold private API requests open.
        async with asyncio.timeout(AUTH_DEADLINE_SECONDS):
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                request = client.build_request('GET', origin + '/auth/v1/user', headers={
                    'Authorization':'Bearer ' + token,
                    'apikey':public_key,
                })
                response = await client.send(request, stream=True)
                try:
                    if response.status_code in {401,403}:
                        raise unauthorized()
                    if response.status_code != 200:
                        raise HTTPException(503, 'US authentication is temporarily unavailable')
                    body = bytearray()
                    # Count decoded bytes; Content-Length can be absent, incorrect
                    # or refer to a much smaller compressed representation.
                    async for chunk in response.aiter_bytes(chunk_size=16384):
                        if len(body) + len(chunk) > MAX_AUTH_RESPONSE_BYTES:
                            raise HTTPException(503, 'US authentication returned an invalid response')
                        body.extend(chunk)
                finally:
                    await response.aclose()
    except (httpx.HTTPError, TimeoutError):
        raise HTTPException(503, 'US authentication is temporarily unavailable') from None
    try:
        user = json.loads(body, object_pairs_hook=unique_identity_fields)
    except (ValueError, RecursionError):
        raise HTTPException(503, 'US authentication returned an invalid response') from None
    if not isinstance(user,dict) or not isinstance(user.get('id'),str) or not user['id'].strip():
        raise HTTPException(503, 'US authentication returned an invalid identity')
    is_anonymous = user.get('is_anonymous', False)
    if not isinstance(is_anonymous, bool):
        raise HTTPException(503, 'US authentication returned an invalid identity')
    if is_anonymous:
        raise unauthorized()
    if not isinstance(user.get('email'), str) or '@' not in user['email'] or not user.get('email_confirmed_at'):
        raise HTTPException(403, 'Confirm your US account email before accessing research')
    try:
        confirmed = datetime.fromisoformat(user['email_confirmed_at'].replace('Z', '+00:00'))
        if confirmed.utcoffset() is None:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(503, 'US authentication returned invalid confirmation evidence') from None
    # Private MVP access follows stable provider user IDs, not request headers,
    # email aliases or frontend signup settings. Missing configuration denies all.
    try:
        invited = configured_invites()
        identity = str(UUID(user['id']))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(503, 'Private US access is not configured') from None
    if identity not in invited:
        raise HTTPException(403, 'This account is not invited to the private US MVP')
    return {'id':identity,'email':user['email'],'auth_source':'supabase'}


async def require_us_user(request: Request) -> dict:
    authorization = request.headers.getlist('Authorization')
    if len(authorization) != 1 or ',' in authorization[0]:
        raise unauthorized()
    parts = authorization[0].split()
    if (len(parts) != 2 or parts[0].lower() != 'bearer' or len(parts[1]) > 8192
            or not all(33 <= ord(character) <= 126 for character in parts[1])):
        raise unauthorized()
    return {**(await verify_us_token(parts[1])), '_access_token': parts[1]}
