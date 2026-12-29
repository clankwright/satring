"""A payment proof buys one thing, once.

Each request gets its own database session, as in production. The shared
session in the other fixtures hides records that were never committed.
"""

import hashlib
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.database import get_db
from app.l402 import mint_macaroon
from app.main import app, limiter
from app.models import ConsumedPayment, Service
from tests.conftest import _make_db, _teardown_db

PREIMAGE = b"\x07" * 32
PAYMENT_HASH = hashlib.sha256(PREIMAGE).hexdigest()
INVOICE = {"payment_hash": "ab" * 32, "payment_request": "lnbc1mock"}

API_REPORTS = [
    "/api/v1/analytics", "/api/v1/services/bulk", "/api/v1/services/paid/reputation",
    "/api/v1/services/paid/analytics", "/api/v1/services/paid/audience",
]
WEB_REPORTS = ["/analytics-result", "/services/paid/reputation-result", "/services/paid/analytics-result"]


@pytest_asyncio.fixture
async def shop():
    """(client, session factory) with payments on and every invoice paid."""
    engine, session = await _make_db()
    session.add(Service(name="Paid", slug="paid", url="https://paid.example/api", description="x"))
    await session.commit()
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def per_request_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = per_request_db
    limiter.reset()
    paid, invoice = AsyncMock(return_value=(True, 10**6)), AsyncMock(return_value=INVOICE)
    with patch.object(settings, "AUTH_ROOT_KEY", "reuse-test-key"), \
         patch("app.l402.check_payment_status", paid), patch("app.routes.web.check_payment_status", paid), \
         patch("app.l402.create_invoice", invoice), patch("app.payment.create_invoice", invoice), \
         patch("app.mpp.create_invoice", invoice):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    app.dependency_overrides.clear()
    await _teardown_db(engine, session)


def l402() -> dict:
    return {"Authorization": f"L402 {mint_macaroon(PAYMENT_HASH)}:{PREIMAGE.hex()}"}


async def used(factory) -> bool:
    async with factory() as s:
        return (await s.execute(select(ConsumedPayment.payment_hash))).scalars().all() == [PAYMENT_HASH]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", API_REPORTS)
async def test_l402_buys_one_report(shop, url):
    client, factory = shop
    assert (await client.get(url, headers=l402())).status_code == 200
    assert await used(factory)
    assert (await client.get(url, headers=l402())).status_code == 402
    assert (await client.get("/api/v1/analytics", headers=l402())).status_code == 402


@pytest.mark.asyncio
@pytest.mark.parametrize("url", WEB_REPORTS)
async def test_web_payment_buys_one_report(shop, url):
    client, factory = shop
    params = {"payment_hash": PAYMENT_HASH}
    assert (await client.get(url, params=params)).status_code == 200
    assert await used(factory)
    assert (await client.get(url, params=params)).status_code == 402


@pytest.mark.asyncio
async def test_exhausted_free_quota_payment_is_used_once(shop):
    client, _ = shop
    with patch("app.routes.api._check_and_consume_quota", return_value=0):
        for url in ("/api/v1/services/paid", "/api/v1/services"):
            first = await client.get(url, headers=l402())
            assert first.status_code == (200 if url.endswith("paid") else 402)


@pytest.mark.asyncio
async def test_x402_report_is_recorded_as_used(shop):
    client, factory = shop
    settlement = {"success": True, "transaction": PAYMENT_HASH}
    with patch("app.payment.x402_enabled", return_value=True), \
         patch("app.payment.require_x402", AsyncMock(side_effect=lambda **kw: dict(settlement))):
        headers = {"PAYMENT-SIGNATURE": "x"}
        assert (await client.get("/api/v1/analytics", headers=headers)).status_code == 200
        assert await used(factory)
        assert (await client.get("/api/v1/analytics", headers=headers)).status_code == 402


@pytest.mark.asyncio
async def test_mpp_report_is_recorded_as_used(shop):
    client, factory = shop
    with patch("app.mpp.parse_mpp_credential", return_value={"x": 1}), \
         patch("app.mpp.verify_mpp_credential", return_value=True), \
         patch("app.mpp._extract_amount_from_credential", return_value=10**6), \
         patch("app.mpp._extract_payment_hash_from_credential", return_value=PAYMENT_HASH):
        headers = {"Authorization": "Payment x"}
        assert (await client.get("/api/v1/analytics", headers=headers)).status_code == 200
        assert await used(factory)
        assert (await client.get("/api/v1/analytics", headers=headers)).status_code == 402


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "/api/v1/services/none/reputation", "/api/v1/services/none/analytics",
    "/services/none/reputation-result", "/services/none/analytics-result",
])
async def test_unknown_listing_does_not_use_up_payment(shop, url):
    client, factory = shop
    resp = await client.get(url, headers=l402() if "/api/" in url else {}, params={"payment_hash": PAYMENT_HASH})
    assert resp.status_code == 404
    assert not await used(factory)


@pytest.mark.asyncio
async def test_failed_rating_keeps_payment_and_saved_rating_uses_it(shop):
    client, factory = shop
    body = {"score": 5, "comment": "good", "reviewer_name": "a"}
    assert (await client.post("/api/v1/services/none/ratings", json=body, headers=l402())).status_code == 404
    assert not await used(factory)
    assert (await client.post("/api/v1/services/paid/ratings", json=body, headers=l402())).status_code == 201
    assert await used(factory)
    assert (await client.post("/api/v1/services/paid/ratings", json=body, headers=l402())).status_code == 402
