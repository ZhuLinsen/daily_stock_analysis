import json
import sqlite3
from dataclasses import asdict
from unittest.mock import Mock

from data_provider.realtime_types import ChipDistribution
from src.services.chip_recovery import fetch_chip_with_recovery, recover_chip


def database(tmp_path, chip):
    path = tmp_path / 'db.sqlite'
    with sqlite3.connect(path) as c:
        c.execute('create table analysis_history(id integer primary key, code text, context_snapshot text)')
        c.execute('insert into analysis_history values(1,?,?)', ('000002.SZ', json.dumps({'chip_distribution_raw': asdict(chip)})))
    return path


def chip():
    return ChipDistribution(code='000002', date='2026-11-27', profit_ratio=.0556, avg_cost=3.38,
                            cost_90_low=2.82, cost_90_high=4.14, concentration_90=.189)


def test_failed_live_attempts_recover_same_session_with_provenance(tmp_path):
    path = database(tmp_path, chip())
    fetch = Mock(return_value=None)
    result = fetch_chip_with_recovery(fetch, '000002', '2026-11-27', path)
    assert fetch.call_count == 2
    assert result.avg_cost == 3.38
    assert result.source == 'akshare:same_session_cache'
    assert result.date == '2026-11-27'


def test_no_old_future_wrong_stock_or_invalid_snapshot(tmp_path):
    path = database(tmp_path, chip())
    assert recover_chip('000002', '2026-11-30', path) is None
    assert recover_chip('000002', '2026-11-26', path) is None
    assert recover_chip('000001', '2026-11-27', path) is None
    bad = chip(); bad.avg_cost = 0
    other = tmp_path / 'other'; other.mkdir()
    assert recover_chip('000002', '2026-11-27', database(other, bad)) is None


def test_retry_success_and_wrong_session_rejection(tmp_path):
    fetch = Mock(side_effect=[None, chip()])
    result = fetch_chip_with_recovery(fetch, '000002', '2026-11-27', tmp_path/'absent')
    assert result.source == 'akshare'
    assert fetch.call_count == 2
    assert fetch_chip_with_recovery(Mock(return_value=chip()), '000002', '2026-11-30', tmp_path/'absent') is None


def test_recovered_chip_is_fallback_not_live_available(tmp_path):
    from types import SimpleNamespace
    from src.services.analysis_context_builder import _build_chip_block
    result = recover_chip('000002', '2026-11-27', database(tmp_path, chip()))
    block = _build_chip_block(SimpleNamespace(chip_data=result, metadata={}))
    assert block.status.value == 'fallback'
    assert block.metadata['date'] == '2026-11-27'
    assert block.items['date'].missing_reason == 'same_session_chip_cache'
