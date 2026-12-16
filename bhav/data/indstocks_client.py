"""INDstocks historical-data client implementing Bhav's data-client interface."""
from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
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
        stamp = datetime.fromtimestamp(int(candle["ts"]), tz=IST).strftime("%Y-%m-%dT%H:%M:%S")
        rows.append([
            stamp, candle["o"], candle["h"], candle["l"], candle["c"],
            candle.get("v", 0), 0,
        ])
    return rows


class IndstocksClient:
    """Thin authenticated client for INDstocks spot, futures and option candles.

    INDstocks uses NIDX_<security_id> for live index candles, NFO_/BFO_ security
    IDs for active derivatives, and trading_symbol values for expired derivatives.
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
                row[1].strip().upper(): (
                    f"{'NIDX' if row[0].strip().upper() == 'NSE' else 'BIDX'}_{row[2].strip()}"
                )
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
        # Active contracts use security IDs; expired contracts use their stable
        # trading symbols. Spot indices are resolved through source=index master.
        code = instrument_key.strip()
        is_active_derivative = code.startswith(("NFO_", "BFO_"))
        is_expired_derivative = (
            not is_active_derivative and code.endswith("FUT")
        )
        if is_expired_derivative:
            payload = self._json(
                f"/market/historical/expired/{interval}",
                {
                    "trading-symbols": code,
                    "start_time": _epoch_ms(from_date),
                    "end_time": _epoch_ms(to_date + timedelta(days=1)),
                    "segment": "BFO" if code.startswith(("SENSEX", "BANKEX")) else "NFO",
                },
            )
        else:
            if not is_active_derivative:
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
            instrument_type = (
                "expired derivative" if is_expired_derivative
                else ("derivative" if is_active_derivative else "index")
            )
            raise IndstocksError(
                f"No {instrument_type} candle data for {code}: {errors.get(code, errors)}"
            )
        return _candles_as_rows(item.get("candles"))

    def get_futures_contracts(
        self, underlying_key: str, start_date: date, end_date: date
    ) -> list[tuple[date, str]]:
        """Return dated NIFTY-style index futures keys for a historical roll.

        Expired contracts are identified by trading_symbol; currently-trading
        contracts use NFO_/BFO_ security IDs. We fetch a small expiry buffer
        beyond end_date so the front-month resolver can select the next contract
        when the last backtest day is near an expiry.
        """
        symbol = _underlying_symbol(underlying_key)
        today = datetime.now(IST).date()
        contracts: dict[date, str] = {}

        expired_to = min(end_date + timedelta(days=45), today - timedelta(days=1))
        if start_date <= expired_to:
            page = 1
            rows_seen = 0
            while True:
                payload = self._json(
                    "/market/instruments/expired/search",
                    {
                        "underlying": symbol,
                        "segment": "DERIVATIVE",
                        "instrument_type": "FUTIDX",
                        "expiry_from": start_date.isoformat(),
                        "expiry_to": expired_to.isoformat(),
                        "page": page,
                        "page_size": 100,
                    },
                )
                page_data = payload.get("data", {})
                batch = page_data.get("instruments", [])
                rows_seen += len(batch)
                for item in batch:
                    expiry_raw = item.get("expiry")
                    trading_symbol = item.get("trading_symbol")
                    if expiry_raw and trading_symbol:
                        expiry = date.fromisoformat(expiry_raw)
                        if expiry >= start_date:
                            contracts[expiry] = trading_symbol
                count = int(page_data.get("count", rows_seen))
                if not batch or rows_seen >= count:
                    break
                page += 1

        # Include active contracts, including the next expiry after end_date.
        page = 1
        while True:
            payload = self._json(
                "/market/instruments/search",
                {
                    "underlying": symbol,
                    "segment": "DERIVATIVE",
                    "instrument_type": "FUTIDX",
                    "page": page,
                    "page_size": 100,
                },
            )
            page_data = payload.get("data", {})
            batch = page_data.get("instruments", [])
            for item in batch:
                expiry_raw = item.get("expiry")
                security_id = item.get("security_id")
                if expiry_raw and security_id:
                    expiry = date.fromisoformat(expiry_raw)
                    if expiry >= start_date:
                        prefix = "BFO" if symbol in ("SENSEX", "BANKEX", "SENSEX50") else "NFO"
                        contracts[expiry] = f"{prefix}_{security_id}"
            count = int(page_data.get("count", len(batch)))
            if not batch or page * 100 >= count:
                break
            page += 1

        if not contracts:
            raise IndstocksError(
                f"No {symbol} FUTIDX contracts found for backtest "
                f"{start_date} to {end_date}"
            )
        return sorted((expiry, key) for expiry, key in contracts.items())

    def get_expired_expiries(self, underlying_key: str) -> list[date]:
        symbol = _underlying_symbol(underlying_key)
        if symbol in self._expiry_cache:
            return self._expiry_cache[symbol]
        # INDstocks limits this endpoint to a one-year window per request.
        today = datetime.now(IST).date()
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
        # Include still-trading expiries as well, so recent backtests can select
        # contracts that have not expired yet.
        upcoming = self._json(
            "/market/instruments/expiries",
            {"underlying": symbol, "segment": "DERIVATIVE"},
        )
        expiries.update(
            date.fromisoformat(value) for value in upcoming.get("data", []) if value
        )
        result = sorted(expiries)
        self._expiry_cache[symbol] = result
        return result

    def get_expired_contracts(
        self, underlying_key: str, expiry: date
    ) -> list[OptionContract]:
        symbol = _underlying_symbol(underlying_key)
        if expiry < datetime.now(IST).date():
            payload = self._json(
                "/market/instruments/expired/contracts",
                {
                    "underlying": symbol,
                    "segment": "DERIVATIVE",
                    "expiry": expiry.isoformat(),
                    "instrument_type": "OPTIDX",
                },
            )
            raw_contracts = payload.get("data", [])
            is_expired = True
        else:
            raw_contracts = []
            page = 1
            while True:
                payload = self._json(
                    "/market/instruments/search",
                    {
                        "underlying": symbol,
                        "segment": "DERIVATIVE",
                        "instrument_type": "OPTIDX",
                        "expiry": expiry.isoformat(),
                        "page": page,
                        "page_size": 100,
                    },
                )
                page_data = payload.get("data", {})
                batch = page_data.get("instruments", [])
                raw_contracts.extend(batch)
                if len(raw_contracts) >= int(page_data.get("count", len(raw_contracts))) or not batch:
                    break
                page += 1
            is_expired = False

        contracts: list[OptionContract] = []
        for item in raw_contracts:
            option_type = item.get("option_type")
            contract_symbol = item.get("trading_symbol")
            security_id = item.get("security_id")
            strike = item.get("strike_price")
            is_bse = symbol in ("SENSEX", "BANKEX", "SENSEX50")
            instrument_key = (
                contract_symbol if is_expired
                else (f"{'BFO' if is_bse else 'NFO'}_{security_id}" if security_id else None)
            )
            if option_type not in ("CE", "PE") or not instrument_key or strike is None:
                continue
            contracts.append(
                OptionContract(
                    instrument_key=instrument_key,
                    strike=int(float(strike)),
                    option_type=option_type,
                    expiry=date.fromisoformat(item.get("expiry", expiry.isoformat())),
                )
            )
        return contracts

    def get_expired_option_candles(
        self, expired_key: str, interval: str, from_date: date, to_date: date
    ) -> list[list]:
        segment = "BFO" if expired_key.startswith(("BFO_", "SENSEX", "BANKEX")) else "NFO"
        if expired_key.startswith(("NFO_", "BFO_")):
            lookup_key = expired_key
            payload = self._json(
                f"/market/historical/{interval}",
                {
                    "scrip-codes": expired_key,
                    "start_time": _epoch_ms(from_date),
                    "end_time": _epoch_ms(to_date + timedelta(days=1)),
                },
            )
        else:
            lookup_key = expired_key
            payload = self._json(
                f"/market/historical/expired/{interval}",
                {
                    "trading-symbols": expired_key,
                    "start_time": _epoch_ms(from_date),
                    "end_time": _epoch_ms(to_date + timedelta(days=1)),
                    "segment": segment,
                },
            )
        item = payload.get("data", {}).get(lookup_key)
        if item is None:
            return []
        return _candles_as_rows(item.get("candles"))
