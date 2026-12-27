"""Rutas públicas de eBay para los avisos de cuentas borradas."""

import logging

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from rastro.ebay_deletion import (
    InvalidNotice,
    KeyUnavailable,
    challenge_response,
    verification_token,
)

_log = logging.getLogger(__name__)

router = APIRouter()

MAX_NOTICE_BYTES = 16 * 1024


@router.get("/ebay/account-deletion")
def account_deletion_challenge(request: Request, challenge_code: str = "") -> Response:
    state = request.app.state
    endpoint = state.config.ebay_deletion_endpoint
    if not endpoint:
        return Response(status_code=404)
    if not challenge_code:
        return Response(status_code=400)
    token = verification_token(state.db)
    return JSONResponse(
        {"challengeResponse": challenge_response(challenge_code, token, endpoint)}
    )


@router.post("/ebay/account-deletion")
async def account_deletion_notice(request: Request) -> Response:
    state = request.app.state
    if not state.config.ebay_deletion_endpoint:
        return Response(status_code=404)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_NOTICE_BYTES:
            return Response(status_code=413)
    signature = request.headers.get("x-ebay-signature")
    try:
        await run_in_threadpool(state.deletion_notices.handle, bytes(body), signature)
    except InvalidNotice:
        return Response(status_code=412)
    except KeyUnavailable as exc:
        _log.warning("No se pudo atender un aviso de eBay: %s", exc)
        return Response(status_code=503)
    return Response(status_code=204)
