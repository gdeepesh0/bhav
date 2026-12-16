from datetime import date, datetime
from zoneinfo import ZoneInfo

from bhav.data.indstocks_client import (
    _candles_as_rows,
    _epoch_ms,
    _underlying_symbol,
)


def test_underlying_symbol_maps_supported_indices():
    assert _underlying_symbol("NSE_INDEX|Nifty 50") == "NIFTY"
    assert _underlying_symbol("NSE_INDEX|Nifty Bank") == "BANKNIFTY"
    assert _underlying_symbol("BSE_INDEX|SENSEX") == "SENSEX"


def test_epoch_ms_uses_ist_midnight():
    expected = int(
        datetime(2026, 12, 16, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp() * 1000
    )
    assert _epoch_ms(date(2026, 12, 16)) == expected


def test_indstocks_candles_convert_to_bhav_rows():
    rows = _candles_as_rows([
        {"ts": 1797392700, "o": 100.0, "h": 102.0, "l": 99.0, "c": 101.0, "v": 500}
    ])
    assert len(rows) == 1
    assert rows[0][1:] == [100.0, 102.0, 99.0, 101.0, 500, 0]
    assert rows[0][0].endswith("T09:15:00")


def test_get_index_candles_routes_active_future_key_directly(monkeypatch):
    from bhav.data.indstocks_client import IndstocksClient

    client = IndstocksClient("test-token")
    calls = []

    def fake_json(path, params):
        calls.append((path, params))
        return {
            "data": {
                "NFO_58875": {
                    "candles": [
                        {
                            "ts": 1797306300,
                            "o": 26102.6,
                            "h": 26107.0,
                            "l": 26026.9,
                            "c": 26045.0,
                            "v": 114010,
                        }
                    ]
                }
            }
        }

    monkeypatch.setattr(client, "_json", fake_json)
    monkeypatch.setattr(
        client,
        "_index_code",
        lambda _: (_ for _ in ()).throw(AssertionError("index master must not be used")),
    )

    rows = client.get_index_candles(
        "NFO_58875",
        "1minute",
        date(2026, 12, 15),
        date(2026, 12, 15),
    )

    assert calls[0][0] == "/market/historical/1minute"
    assert calls[0][1]["scrip-codes"] == "NFO_58875"
    assert rows[0][1:] == [26102.6, 26107.0, 26026.9, 26045.0, 114010, 0]
    client.close()


def test_get_index_candles_reports_missing_active_future(monkeypatch):
    import pytest

    from bhav.data.indstocks_client import IndstocksClient, IndstocksError

    client = IndstocksClient("test-token")
    monkeypatch.setattr(
        client,
        "_json",
        lambda *_: {"data": {}, "errors": {"NFO_58875": "not found"}},
    )

    with pytest.raises(IndstocksError, match="No derivative candle data for NFO_58875"):
        client.get_index_candles(
            "NFO_58875",
            "1minute",
            date(2026, 12, 15),
            date(2026, 12, 15),
        )
    client.close()



def test_get_index_candles_routes_expired_future_symbol(monkeypatch):
    from bhav.data.indstocks_client import IndstocksClient

    client = IndstocksClient("test-token")
    calls = []

    def fake_json(path, params):
        calls.append((path, params))
        return {
            "data": {
                "NIFTY26NOV24FUT": {
                    "candles": [
                        {"ts": 1795502100, "o": 26000, "h": 26010, "l": 25990, "c": 26005, "v": 100}
                    ]
                }
            }
        }

    monkeypatch.setattr(client, "_json", fake_json)
    rows = client.get_index_candles(
        "NIFTY26NOV24FUT", "1minute", date(2026, 11, 24), date(2026, 11, 24)
    )

    assert calls[0][0] == "/market/historical/expired/1minute"
    assert calls[0][1]["trading-symbols"] == "NIFTY26NOV24FUT"
    assert calls[0][1]["segment"] == "NFO"
    assert rows[0][1:5] == [26000, 26010, 25990, 26005]
    client.close()


def test_get_futures_contracts_combines_expired_and_active_contracts(monkeypatch):
    import bhav.data.indstocks_client as client_module
    from bhav.data.indstocks_client import IndstocksClient

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 16, tzinfo=tz)

    monkeypatch.setattr(client_module, "datetime", FrozenDateTime)
    client = IndstocksClient("test-token")
    calls = []

    def fake_json(path, params):
        calls.append((path, params))
        if path == "/market/instruments/expired/search":
            return {
                "data": {
                    "count": 2,
                    "instruments": [
                        {"trading_symbol": "NIFTY26JUN30FUT", "expiry": "2026-06-30"},
                        {"trading_symbol": "NIFTY26JUL28FUT", "expiry": "2026-07-28"},
                    ],
                }
            }
        if path == "/market/instruments/search":
            return {
                "data": {
                    "count": 1,
                    "instruments": [
                        {"security_id": "58875", "trading_symbol": "NIFTY26DEC29FUT",
                         "expiry": "2026-12-29"}
                    ],
                }
            }
        raise AssertionError(path)

    monkeypatch.setattr(client, "_json", fake_json)
    contracts = client.get_futures_contracts(
        "NSE_INDEX|Nifty 50", date(2026, 6, 1), date(2026, 11, 30)
    )

    assert contracts == [
        (date(2026, 6, 30), "NIFTY26JUN30FUT"),
        (date(2026, 7, 28), "NIFTY26JUL28FUT"),
        (date(2026, 12, 29), "NFO_58875"),
    ]
    assert calls[0][0] == "/market/instruments/expired/search"
    assert calls[0][1]["instrument_type"] == "FUTIDX"
    assert calls[1][0] == "/market/instruments/search"
    client.close()
