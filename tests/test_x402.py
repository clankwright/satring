"""Unit tests for app/x402.py: x402 protocol implementation."""

import base64
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config import settings
from app.x402 import build_payment_required, parse_payment_signature, verify_and_settle_x402


class TestBuildPaymentRequired:
    def test_returns_base64_json(self):
        result = build_payment_required("0.50", "test")
        decoded = json.loads(base64.b64decode(result))
        assert decoded["x402Version"] == 2
        assert len(decoded["accepts"]) == 1

    def test_payload_fields(self):
        result = build_payment_required("1.00", "Premium access")
        decoded = json.loads(base64.b64decode(result))
        # v2: resource is a ResourceInfo object
        assert decoded["resource"]["url"] == "https://satring.com/api"
        assert decoded["resource"]["description"] == "Premium access"
        assert decoded["resource"]["mimeType"] == "application/json"
        accept = decoded["accepts"][0]
        assert accept["scheme"] == "exact"
        assert accept["amount"] == "1000000"  # $1.00 = 1,000,000 USDC base units
        assert "resource" not in accept
        assert "description" not in accept
        assert accept["maxTimeoutSeconds"] == 300
        assert accept["extra"]["name"] == "USD Coin"
        # Bazaar extensions for x402scan discovery
        bazaar = decoded["extensions"]["bazaar"]
        assert bazaar["info"]["input"]["type"] == "http"
        assert bazaar["info"]["input"]["method"] == "GET"
        assert bazaar["info"]["output"]["type"] == "json"
        assert "schema" in bazaar


class TestParsePaymentSignature:
    def test_valid_payload(self):
        payload = {"txHash": "0xabc123", "amount": "1.00"}
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        result = parse_payment_signature(encoded)
        assert result == payload

    def test_invalid_base64(self):
        assert parse_payment_signature("not-valid-base64!!!") is None

    def test_invalid_json(self):
        encoded = base64.b64encode(b"not json").decode()
        assert parse_payment_signature(encoded) is None

    def test_empty_string(self):
        assert parse_payment_signature("") is None


class TestVerifyAndSettleX402:
    @pytest.mark.anyio
    async def test_successful_verify_and_settle(self):
        mock_verify = MagicMock()
        mock_verify.status_code = 200
        mock_verify.json = MagicMock(return_value={"isValid": True})

        mock_settle = MagicMock()
        mock_settle.status_code = 200
        mock_settle.json = MagicMock(return_value={"txHash": "0xabc", "success": True})

        with patch("app.x402.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.post.side_effect = [mock_verify, mock_settle]
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            result = await verify_and_settle_x402(
                {"txHash": "0xabc"},
                {"scheme": "exact", "maxAmountRequired": "0.50"},
            )
            assert result["txHash"] == "0xabc"

    @pytest.mark.anyio
    async def test_verify_failure(self):
        mock_verify = MagicMock()
        mock_verify.status_code = 400
        mock_verify.text = "Invalid payment"

        with patch("app.x402.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_verify
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            with pytest.raises(HTTPException) as exc_info:
                await verify_and_settle_x402({"txHash": "0xabc"}, {"scheme": "exact"})
            assert exc_info.value.status_code == 402

    @pytest.mark.anyio
    async def test_settle_failure(self):
        mock_verify = MagicMock()
        mock_verify.status_code = 200
        mock_verify.json = MagicMock(return_value={"isValid": True})

        mock_settle = MagicMock()
        mock_settle.status_code = 500
        mock_settle.text = "Internal error"

        with patch("app.x402.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.post.side_effect = [mock_verify, mock_settle]
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            with pytest.raises(HTTPException) as exc_info:
                await verify_and_settle_x402({"txHash": "0xabc"}, {"scheme": "exact"})
            assert exc_info.value.status_code == 402


class TestAssetDomain:
    """The offer's extra.name/version must match the token's own EIP-712 domain."""

    def _extra(self):
        decoded = json.loads(base64.b64decode(build_payment_required("0.01", "x")))
        return decoded["accepts"][0]["extra"]

    def test_base_mainnet_usdc(self):
        with patch.object(settings, "X402_ASSET", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"):
            assert self._extra() == {"name": "USD Coin", "version": "2"}

    def test_base_sepolia_usdc(self):
        with patch.object(settings, "X402_NETWORK", "eip155:84532"), \
             patch.object(settings, "X402_ASSET", "0x036CbD53842c5426634e7929541eC2318f3dCF7e"):
            assert self._extra() == {"name": "USDC", "version": "2"}

    def test_settings_override(self):
        with patch.object(settings, "X402_ASSET", "0x" + "12" * 20), \
             patch.object(settings, "X402_ASSET_NAME", "Other Token"), \
             patch.object(settings, "X402_ASSET_VERSION", "1"):
            assert self._extra() == {"name": "Other Token", "version": "1"}
