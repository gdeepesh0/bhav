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
