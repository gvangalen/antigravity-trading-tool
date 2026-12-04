from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from backend.schemas.market_provider_schema import AssetRecord, OHLCVCandleDTO, PriceSnapshotDTO


def _float_or_none(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


class BinanceMarketDataAdapter:
    provider_name = "binance"
    base_url = "https://api.binance.com/api/v3"

    def _provider_symbol(self, asset: AssetRecord) -> str:
        provider_symbol = str(asset.provider_symbol or "").strip().upper()
        if provider_symbol.endswith(("USDT", "USDC", "BUSD", "FDUSD", "EUR", "USD")):
            return provider_symbol
        quote_currency = str(asset.quote_currency or "USDT").strip().upper() or "USDT"
        return f"{asset.symbol.upper()}{quote_currency}"

    async def fetch_latest_trade(self, asset: AssetRecord) -> dict[str, Any]:
        """Return the venue's last executed price and its actual trade time."""
        provider_symbol = self._provider_symbol(asset)
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{self.base_url}/trades", params={"symbol": provider_symbol, "limit": 1},
            )
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, list) or len(payload) != 1:
            raise ValueError(f"Geen recente Binance-trade voor {provider_symbol}.")
        trade = payload[0]
        return {
            "provider_symbol": provider_symbol,
            "price": float(trade["price"]),
            "observed_at": datetime.fromtimestamp(int(trade["time"]) / 1000, timezone.utc),
        }

    async def fetch_latest_snapshot(self, asset: AssetRecord) -> PriceSnapshotDTO:
        provider_symbol = self._provider_symbol(asset)
        url = f"{self.base_url}/ticker/24hr"
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, params={"symbol": provider_symbol})
            response.raise_for_status()
            payload = response.json()

        observed_at = None
        try:
            if payload.get("closeTime") is not None:
                observed_at = datetime.fromtimestamp(int(payload["closeTime"]) / 1000, timezone.utc)
        except (TypeError, ValueError, OverflowError):
            pass

        return PriceSnapshotDTO(
            symbol=asset.symbol,
            provider=self.provider_name,
            provider_symbol=provider_symbol,
            price=_float_or_none(payload.get("lastPrice")),
            open=_float_or_none(payload.get("openPrice")),
            high=_float_or_none(payload.get("highPrice")),
            low=_float_or_none(payload.get("lowPrice")),
            previous_close=_float_or_none(payload.get("prevClosePrice")),
            change_absolute=_float_or_none(payload.get("priceChange")),
            change_percent=_float_or_none(payload.get("priceChangePercent")),
            volume=_float_or_none(payload.get("quoteVolume")),
            currency=asset.quote_currency,
            exchange=asset.exchange or "BINANCE",
            observed_at=observed_at,
            is_delayed=False,
            raw_payload=payload,
        )

    async def fetch_candles(
        self,
        asset: AssetRecord,
        timeframe: str,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        limit: int | None = None,
    ) -> list[OHLCVCandleDTO]:
        provider_symbol = self._provider_symbol(asset)
        params: dict[str, Any] = {
            "symbol": provider_symbol,
            "interval": timeframe,
            "limit": limit or 100,
        }
        if start_at is not None:
            params["startTime"] = int(start_at.timestamp() * 1000)
        if end_at is not None:
            params["endTime"] = int(end_at.timestamp() * 1000)

        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(f"{self.base_url}/klines", params=params)
            response.raise_for_status()
            payload = response.json()

        candles: list[OHLCVCandleDTO] = []
        for item in payload:
            period_start = datetime.fromtimestamp(int(item[0]) / 1000, timezone.utc)
            period_end = datetime.fromtimestamp(int(item[6]) / 1000, timezone.utc)
            candles.append(
                OHLCVCandleDTO(
                    symbol=asset.symbol,
                    provider=self.provider_name,
                    provider_symbol=provider_symbol,
                    timeframe=timeframe,
                    open=float(item[1]),
                    high=float(item[2]),
                    low=float(item[3]),
                    close=float(item[4]),
                    volume=_float_or_none(item[7]),
                    period_start=period_start,
                    period_end=period_end,
                    raw_payload={"kline": item},
                )
            )
        return candles
