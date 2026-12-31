"""x402 protocol implementation: build challenges, parse signatures, facilitator calls.

Implements the x402 v2 protocol directly (no heavy web3/ethers deps).
The protocol is JSON + base64 + HTTP calls to a facilitator (see X402_FACILITATOR_URLS).
"""

import asyncio
import base64
import hashlib
import json
import logging
import re

import httpx
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import X402Payment

logger = logging.getLogger("satring.x402")


def _usd_to_usdc_units(price_usd: str) -> str:
    """Convert a USD price string (e.g. '0.50') to USDC base units (6 decimals).

    '0.50' -> '500000', '0.01' -> '10000', '2.50' -> '2500000'
    """
    from decimal import Decimal
    return str(int(Decimal(price_usd) * 10**6))


# EIP-712 domain (name, version) of known x402 assets, keyed by lowercase
# address. Read on chain with name() and version(); the name differs between
# networks, and a payment signed for the wrong name is refused.
_KNOWN_ASSET_DOMAINS: dict[str, tuple[str, str]] = {
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USD Coin", "2"),  # USDC, Base mainnet
    "0x036cbd53842c5426634e7929541ec2318f3dcf7e": ("USDC", "2"),      # USDC, Base Sepolia
}


def asset_domain() -> tuple[str, str]:
    """EIP-712 (name, version) for X402_ASSET: settings first, then the
    known-asset table, then USDC mainnet's values with a warning."""
    known = _KNOWN_ASSET_DOMAINS.get(settings.X402_ASSET.lower())
    if known is None and not settings.X402_ASSET_NAME:
        logger.warning(
            f"x402 asset {settings.X402_ASSET} is not in the known-asset table and "
            "X402_ASSET_NAME is unset; offering name 'USD Coin', which may not match the token"
        )
    name = settings.X402_ASSET_NAME or (known[0] if known else "USD Coin")
    version = settings.X402_ASSET_VERSION or (known[1] if known else "2")
    return name, version


def _build_requirements_object(price_usd: str) -> dict:
    """Build a single PaymentRequirements dict per x402 v2 spec.

    In v2, requirements contain only payment parameters (no resource/description).
    Amount is in USDC base units (6 decimals).
    """
    return {
        "scheme": "exact",
        "network": settings.X402_NETWORK,
        "asset": settings.X402_ASSET,
        "amount": _usd_to_usdc_units(price_usd),
        "payTo": settings.X402_PAY_TO,
        "maxTimeoutSeconds": 300,
        "extra": dict(zip(("name", "version"), asset_domain())),
    }


def _build_bazaar_info(method: str) -> dict:
    """Build bazaar extension info block. GET uses queryParams, POST uses body."""
    if method in ("POST", "PUT", "PATCH"):
        return {
            "input": {
                "type": "http",
                "method": method,
                "bodyType": "json",
                "body": {},
            },
            "output": {"type": "json"},
        }
    return {
        "input": {
            "type": "http",
            "method": method,
            "queryParams": {},
        },
        "output": {"type": "json"},
    }


def _build_bazaar_schema(method: str) -> dict:
    """Build JSON Schema for bazaar info. Validator requires body or queryParams."""
    if method in ("POST", "PUT", "PATCH"):
        input_props = {
            "type": {"type": "string", "const": "http"},
            "method": {"type": "string"},
            "bodyType": {"type": "string"},
            "body": {"type": "object"},
        }
    else:
        input_props = {
            "type": {"type": "string", "const": "http"},
            "method": {"type": "string"},
            "queryParams": {"type": "object"},
        }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["input", "output"],
        "properties": {
            "input": {
                "type": "object",
                "required": ["type", "method"],
                "properties": input_props,
            },
            "output": {
                "type": "object",
                "required": ["type"],
                "properties": {
                    "type": {"type": "string", "const": "json"},
                    "example": {"type": "object"},
                },
            },
        },
    }


def build_payment_required(
    price_usd: str,
    description: str,
    resource_url: str = "https://satring.com/api",
    method: str = "GET",
    error: str | None = None,
) -> str:
    """Build base64-encoded PaymentRequired JSON per x402 v2 spec.

    Returns the value for the PAYMENT-REQUIRED response header.
    In v2, resource is a ResourceInfo object (not a plain string).
    Includes Coinbase Bazaar extensions for x402scan discovery.
    """
    payload = {
        "x402Version": 2,
        **({"error": error} if error else {}),
        "resource": {
            "url": resource_url,
            "description": description,
            "mimeType": "application/json",
        },
        "accepts": [_build_requirements_object(price_usd)],
        "extensions": {
            "bazaar": {
                "info": _build_bazaar_info(method),
                "schema": _build_bazaar_schema(method),
            },
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


def parse_payment_signature(header_value: str) -> dict | None:
    """Base64-decode and JSON-parse the PAYMENT-SIGNATURE header.

    Returns the parsed dict, or None on any failure or when the JSON is not
    an object (an array, string, number, null or boolean).
    """
    try:
        decoded = base64.b64decode(header_value)
        parsed = json.loads(decoded)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def encode_payment_response(settlement: dict) -> str:
    """Base64-encoded JSON for the PAYMENT-RESPONSE header (x402 v2)."""
    clean = {k: v for k, v in settlement.items() if not k.startswith("_")}
    return base64.b64encode(json.dumps(clean).encode()).decode()


def payment_ref(payment_payload: dict) -> str:
    """Stable key for one signed payment: sha256 of its scheme payload."""
    inner = payment_payload.get("payload")
    canonical = json.dumps(inner, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def payment_label(payment_payload: dict) -> str:
    """What the buyer can reconcile against: the EVM authorization nonce,
    else the signed transaction, else our payment_ref."""
    inner = payment_payload.get("payload") or {}
    auth = inner.get("authorization") if isinstance(inner, dict) else None
    if isinstance(auth, dict) and isinstance(auth.get("nonce"), str):
        return auth["nonce"]
    if isinstance(inner, dict) and isinstance(inner.get("transaction"), str):
        return inner["transaction"][:128]
    return payment_ref(payment_payload)


def _well_formed(payment_payload: dict) -> bool:
    """A v2 PaymentPayload: a non-empty `payload` object and an `accepted` object."""
    return (
        isinstance(payment_payload.get("payload"), dict)
        and bool(payment_payload["payload"])
        and isinstance(payment_payload.get("accepted"), dict)
    )


def facilitator_urls() -> list[str]:
    """Configured facilitators, in order of preference."""
    return [u.strip().rstrip("/") for u in settings.X402_FACILITATOR_URLS.split(",") if u.strip()]


def _json_object(resp) -> dict:
    """The response's JSON object, or {} if it isn't one."""
    try:
        data = resp.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _refusal(status: int, data: dict) -> str:
    """Why the facilitator refused the payment, or "" if that isn't what it said.

    Some report their own outage as isValid: false, with a sentence such as
    "This facilitator cannot settle on Base right now". A fault in the payment
    is a code (insufficient_funds) or starts with "invalid" or "insufficient".
    """
    if data.get("isValid") is not False or status >= 500 or status == 429:
        return ""
    reason = str(data.get("invalidReason") or "unknown")
    if re.match(r"(?i)(invalid|insufficient)[ _]", reason):
        return reason
    is_code = re.fullmatch(r"[a-z0-9_]+", reason) and not reason.startswith("unexpected_")
    return reason if is_code else ""


async def _verify(client: httpx.AsyncClient, request_body: dict) -> str:
    """Verify a payment and return the facilitator that accepted it.

    Moves to the next facilitator only when one gives no verdict (down, rate
    limited, can't settle, garbage reply). A verdict is final: a refused payment
    is never tried elsewhere. Nothing has been charged at this stage.
    """
    refused_request = ""
    for facilitator in facilitator_urls():
        try:
            resp = await client.post(f"{facilitator}/verify", json=request_body)
        except httpx.HTTPError as e:
            logger.warning(f"x402 facilitator down: {facilitator} ({type(e).__name__})")
            continue

        data = _json_object(resp)
        if data.get("isValid") is True and resp.status_code == 200:
            return facilitator
        if reason := _refusal(resp.status_code, data):
            logger.warning(f"x402 verify rejected: {reason}")
            raise HTTPException(status_code=402, detail=f"x402 payment invalid: {reason}")

        logger.warning(f"x402 facilitator down: {facilitator} (HTTP {resp.status_code}): {resp.text[:200]}")
        if resp.status_code in (400, 422) and "isValid" not in data:
            refused_request = resp.text[:200]

    if refused_request:
        raise HTTPException(status_code=402, detail=f"x402 payment verification failed: {refused_request}")
    logger.error("x402 unavailable: no facilitator could verify a payment")
    raise HTTPException(
        status_code=503,
        detail="x402 payments are temporarily unavailable. You have not been charged. Retry later or pay with Lightning.",
    )


async def verify_and_settle_x402(
    payment_payload: dict,
    requirements_object: dict,
) -> dict:
    """Verify, then settle with the same facilitator. Return settlement response.

    Args:
        payment_payload: Decoded JSON from the PAYMENT-SIGNATURE header.
        requirements_object: Decoded PaymentRequirements dict (not base64).

    Raises HTTPException on failure. Settlement is never retried elsewhere: a
    failed answer doesn't prove the payment wasn't collected.
    """
    request_body = {
        "x402Version": 2,
        "paymentPayload": payment_payload,
        "paymentRequirements": requirements_object,
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
        facilitator = await _verify(client, request_body)

        unconfirmed = HTTPException(
            status_code=502,
            detail="x402 settlement could not be confirmed. Check your wallet for the transfer before paying again.",
        )
        try:
            settle_resp = await client.post(f"{facilitator}/settle", json=request_body)
        except httpx.HTTPError as e:
            logger.error(f"x402 settle unconfirmed: {facilitator} ({type(e).__name__})")
            raise unconfirmed

        settle_data = _json_object(settle_resp)
        if settle_resp.status_code >= 500 or (settle_resp.status_code == 200 and "success" not in settle_data):
            logger.error(f"x402 settle unconfirmed: {facilitator} (HTTP {settle_resp.status_code}): {settle_resp.text[:200]}")
            raise unconfirmed

        if settle_resp.status_code != 200:
            detail = settle_resp.text[:200] if settle_resp.text else "Settlement failed"
            logger.error(f"x402 settle HTTP error: {facilitator}: {detail}")
            raise HTTPException(status_code=402, detail=f"x402 settlement failed: {detail}")

        if not settle_data.get("success"):
            reason = settle_data.get("errorReason", "unknown")
            logger.error(f"x402 settle rejected: {reason} | full response: {settle_data}")
            raise HTTPException(
                status_code=402,
                detail=f"x402 settlement rejected: {reason}",
                headers={"X-Settle-Transaction": str(settle_data.get("transaction") or "")},
            )

        tx_hash = settle_data.get("transaction", "")
        payer = settle_data.get("payer", "")
        logger.info(f"x402 settlement OK via {facilitator}: tx={tx_hash} payer={payer}")

        return settle_data


def _x402_error(
    status: int,
    error: str,
    request: Request,
    price_usd: str,
    description: str,
    **extra,
) -> HTTPException:
    """An x402 refusal with a structured body and a PAYMENT-REQUIRED header
    carrying `error`, per the v2 HTTP transport's error handling."""
    headers = {
        "PAYMENT-REQUIRED": build_payment_required(
            price_usd, description, str(request.url), request.method, error=error,
        ),
        "Cache-Control": "no-store",
    }
    if status == 503:
        headers["Retry-After"] = "300"
    settlement = extra.pop("settlement", None)
    if settlement:
        headers["PAYMENT-RESPONSE"] = encode_payment_response(settlement)
    body = {"x402Version": 2, "error": error, **{k: v for k, v in extra.items() if v}}
    return HTTPException(status_code=status, detail=body, headers=headers)


async def _settle_and_record(
    payload: dict, requirements: dict, ref: str, bind,
) -> dict:
    """Verify and settle, then store the settlement under the payment's ref.

    Runs shielded from request cancellation, on its own session, so a client
    that disconnects mid-settlement still has its settlement recorded and
    can fetch it by resending the same payment.
    """
    settlement = await verify_and_settle_x402(payload, requirements)
    tx = settlement.get("transaction", "")
    if tx and bind is not None:
        async with AsyncSession(bind=bind, expire_on_commit=False) as s:
            s.add(X402Payment(payment_ref=ref, transaction=tx, settlement=json.dumps(settlement)))
            try:
                await s.commit()
            except IntegrityError:
                await s.rollback()
    return settlement


async def require_x402(
    request: Request,
    price_usd: str,
    description: str,
    db: AsyncSession | None = None,
) -> dict | None:
    """Check for PAYMENT-SIGNATURE header. If absent, raise 402 with PAYMENT-REQUIRED.

    If present, verify and settle via facilitator. Return settlement dict on success.
    A resend of a payment that already settled is refused with 402 and a
    PAYMENT-RESPONSE naming the original transaction (never served twice).
    """
    sig_header = request.headers.get("payment-signature")

    if not sig_header:
        # No payment: issue x402 challenge
        resource_url = str(request.url)
        payment_required = build_payment_required(price_usd, description, resource_url, request.method)
        raise HTTPException(
            status_code=402,
            detail="Payment Required (x402)",
            headers={"PAYMENT-REQUIRED": payment_required},
        )

    # Parse and validate before any facilitator call.
    payload = parse_payment_signature(sig_header)
    if payload is None or not _well_formed(payload):
        raise _x402_error(400, "invalid_payment", request, price_usd, description)

    ref = payment_ref(payload)
    label = payment_label(payload)

    # A payment we already settled: name its transaction instead of a bare refusal.
    if db is not None:
        prior = (await db.execute(
            select(X402Payment).where(X402Payment.payment_ref == ref)
        )).scalar_one_or_none()
        if prior is not None:
            logger.info(f"x402 resend of settled payment: tx={prior.transaction}")
            raise _x402_error(
                402, "payment_already_used", request, price_usd, description,
                payment=label, transaction=prior.transaction,
                settlement=json.loads(prior.settlement),
            )

    requirements = _build_requirements_object(price_usd)
    task = asyncio.ensure_future(_settle_and_record(
        payload, requirements, ref, db.bind if db is not None else None,
    ))
    try:
        return await asyncio.shield(task)
    except HTTPException as e:
        tx = (e.headers or {}).get("X-Settle-Transaction", "")
        raise _x402_error(
            e.status_code, str(e.detail), request, price_usd, description,
            payment=label, transaction=tx,
        )
