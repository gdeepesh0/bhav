"""INDstocks historical-data client implementing Bhav's data-client interface."""
from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import httpx

BASE_URL = "https://api.indstocks.com"
IST = ZoneInfo("Asia/Kolkata")
DEFAULT_TIMEOUT = 20.0


class IndstocksError(Exception):
    """Raised when INDstocks returns an unusable response."""


@dataclass(frozen=True)
class OptionContract:
    instrument_key: str  # INDstocks expired trading_symbol
    strike: int
    option_type: str
    expiry: date


def _underlying_symbol(key: str) -> str:
    """Convert Bhav's Upstox-style index key into INDstocks underlying symbol."""
    value = key.rsplit("|", 1)[-1].strip().upper()
    aliases = {
        "NIFTY 50": "NIFTY",
        "NIFTY BANK": "BANKNIFTY",
        "BANK NIFTY": "BANKNIFTY",
        "NIFTY BANK": "BANKNIFTY",
        "NIFTY BANK ": "BANKNIFTY",
        "NIFTY FIN SERVICE": "FINNIFTY",
        "NIFTY MID SELECT": "MIDCPNIFTY",
        "NIFTY NEXT 50": "NIFTYNXT50",
        "SENSEX": "SENSEX",
        "BANKEX": "BANKEX",
        "SENSEX 50": "SENSEX50",
    }
    return aliases.get(value, value.replace(" ", ""))


def _epoch_ms(day: date) -> int:
    return int(datetime.combine(day, dt_time.min, tzinfo=IST).timestamp() * 1000)


def _candles_as_rows(candles: list[dict] | None) -> list[list]:
    """Convert INDstocks {ts,o,h,l,c,v} rows to Bhav's canonical candle rows."""
    rows: list[list] = []
    for candle in candles or []:
        stamp = datetime.fromtimestamp(int(candle["ts"]), tz=IST).isoformat()
        rows.append([
            stamp, candle["o"], candle["h"], candle["l"], candle["c"],
            candle.get("v", 0), 0,
        ])
    return rows


class IndstocksClient:
    """Thin authenticated client for INDstocks spot-index and expired-option candles.

    INDstocks uses NIDX_<security_id> for live index candles and stable
    trading_symbol values for expired derivative candles.
    """

    def __init__(
        self,
        token: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = 3,
        backoff: float = 0.5,
    ) -> None:
        if not token:
            raise IndstocksError("Missing INDSTOCKS_TOKEN")
        self._client = httpx.Client(
            base_url=BASE_URL,
            timeout=timeout,
            headers={"Authorization": token, "Accept": "application/json"},
        )
        self._retries = retries
        self._backoff = backoff
        self._index_codes: dict[str, str] | None = None
        self._expiry_cache: dict[str, list[date]] = {}

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> IndstocksClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = self._client.get(path, params=params)
                if response.status_code == 200:
                    return response
                if response.status_code == 429 or response.status_code >= 500:
                    time.sleep(self._backoff * (2 ** attempt))
                    continue
                detail = response.text[:300]
                raise IndstocksError(f"INDstocks HTTP {response.status_code} on {path}: {detail}")
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_error = exc
                if attempt + 1 < self._retries:
                    time.sleep(self._backoff * (2 ** attempt))
        raise IndstocksError(f"INDstocks request failed after {self._retries} attempts: {last_error}") from last_error

    def _json(self, path: str, params: dict[str, Any] | None = None) -> dict:
        payload = self._get(path, params).json()
        if payload.get("success") is False or payload.get("status") == "error":
            raise IndstocksError(str(payload.get("debug_info") or payload.get("message") or payload))
        return payload

    def _index_code(self, underlying_key: str) -> str:
        if self._index_codes is None:
            response = self._get("/market/instruments", {"source": "index"})
            reader = csv.reader(io.StringIO(response.text))
            rows = list(reader)
            # Index master is positional: EXCH, index name, SECURITY_ID.
            self._index_codes = {
                row[1].strip().upper(): f"NIDX_{row[2].strip()}"
                for row in rows[1:]
                if len(row) >= 3 and row[2].strip()
            }
        wanted = underlying_key.rsplit("|", 1)[-1].strip().upper()
        aliases = {
            "NIFTY 50": "NIFTY 50",
            "NIFTY BANK": "NIFTY BANK",
            "NIFTY FIN SERVICE": "NIFTY FIN SERVICE",
            "NIFTY MID SELECT": "NIFTY MID SELECT",
            "NIFTY NEXT 50": "NIFTY NEXT 50",
            "SENSEX": "SENSEX",
        }
        name = aliases.get(wanted, wanted)
        code = self._index_codes.get(name)
        if not code:
            raise IndstocksError(
                f"Index '{name}' was not found in INDstocks source=index instrument master"
            )
        return code

    def get_index_candles(
        self, instrument_key: str, interval: str, from_date: date, to_date: date
    ) -> list[list]:
        code = self._index_code(instrument_key)
        payload = self._json(
            f"/market/historical/{interval}",
            {
                "scrip-codes": code,
                "start_time": _epoch_ms(from_date),
                "end_time": _epoch_ms(to_date + timedelta(days=1)),
            },
        )
        item = payload.get("data", {}).get(code)
        if item is None:
            errors = payload.get("errors", {})
            raise IndstocksError(f"No index candle data for {code}: {errors.get(code, errors)}")
        return _candles_as_rows(item.get("candles"))

    def get_expired_expiries(self, underlying_key: str) -> list[date]:
        symbol = _underlying_symbol(underlying_key)
        if symbol in self._expiry_cache:
            return self._expiry_cache[symbol]
        # INDstocks limits this endpoint to a one-year window per request.
        today = date.today()
        first = today - timedelta(days=365 * 5)
        expiries: set[date] = set()
        cursor = first
        while cursor <= today:
            end = min(cursor + timedelta(days=364), today)
            payload = self._json(
                "/market/instruments/expired/expiries",
                {
                    "underlying": symbol,
                    "segment": "DERIVATIVE",
                    "expiry_from": cursor.isoformat(),
                    "expiry_to": end.isoformat(),
                },
            )
            expiries.update(date.fromisoformat(value) for value in payload.get("data", []) if value)
            cursor = end + timedelta(days=1)
        result = sorted(expiries)
        self._expiry_cache[symbol] = result
        return result

    def get_expired_contracts(
        self, underlying_key: str, expiry: date
    ) -> list[OptionContract]:
        payload = self._json(
            "/market/instruments/expired/contracts",
            {
                "underlying": _underlying_symbol(underlying_key),
                "segment": "DERIVATIVE",
                "expiry": expiry.isoformat(),
                "instrument_type": "OPTIDX",
            },
        )
        contracts: list[OptionContract] = []
        for item in payload.get("data", []):
            option_type = item.get("option_type")
            symbol = item.get("trading_symbol")
            strike = item.get("strike_price")
            if option_type not in ("CE", "PE") or not symbol or strike is None:
                continue
            contracts.append(
                OptionContract(
                    instrument_key=symbol,
                    strike=int(float(strike)),
                    option_type=option_type,
                    expiry=date.fromisoformat(item.get("expiry", expiry.isoformat())),
                )
            )
        return contracts

    def get_expired_option_candles(
        self, expired_key: str, interval: str, from_date: date, to_date: date
    ) -> list[list]:
        payload = self._json(
            f"/market/historical/expired/{interval}",
            {
                "trading-symbols": expired_key,
                "start_time": _epoch_ms(from_date),
                "end_time": _epoch_ms(to_date + timedelta(days=1)),
                "segment": "NFO",
            },
        )
        item = payload.get("data", {}).get(expired_key)
        if item is None:
            return []
        return _candles_as_rows(item.get("candles"))
