"""WAN-427: 펀딩 확정값이 예측 행을 실제로 덮는다 · 이미 쌓인 중복을 안전하게 지운다.

거래소 이력 API는 정산 시각을 1~5ms 늦게 준다. 그대로 저장하면 정각의 예측 행과 기본키가 달라
UPSERT가 닿지 않아 한 정산이 두 행으로 쌓였다. 테스트는 저장된 **행**과 계산된 **비용**으로 건다.
"""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from backtest.harness import DEFAULT_END
from config.settings import Settings
from data.funding import (
    FundingRateStore,
    backfill_funding_all,
    cumulative_funding_cost,
    refresh_funding,
    run_backfill_once,
    settled_funding_rates,
    settlement_time_ms,
)
from data.models import FundingRate, funding_from_ccxt_history
from paper.tsmom_ledger import REBALANCE_COLUMNS, TsmomLedgerStore
from scripts import funding_dedupe as dedupe

BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
H1 = 3_600_000
H8 = 8 * H1
DAY = 24 * H1
#: UTC 자정이자 8시간 정산 경계.
BASE = 20_000 * DAY


class _Exchange:
    """정산을 `late(k)`ms 늦은 시각으로 돌려주는 거래소."""

    def __init__(self, n: int, *, late: Sequence[int] = (1, 0, 4, 2, 5), rate: float = 0.0001):
        self.history: list[dict[str, Any]] = [
            {"symbol": BTC, "timestamp": BASE + k * H8 + late[k % len(late)], "fundingRate": rate}
            for k in range(n)
        ]
        self.next_settlement = BASE
        self.since_calls: list[int | None] = []

    def fetch_funding_rate(
        self, symbol: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return {"fundingRate": 0.009, "fundingTimestamp": self.next_settlement, "markPrice": 100.0}

    def fetch_funding_rate_history(
        self,
        symbol: str = BTC,
        since: int | None = None,
        limit: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.since_calls.append(since)
        return [dict(e) for e in self.history if since is None or e["timestamp"] >= since]


def _insert_raw(db: Path, rates: Sequence[FundingRate]) -> None:
    """옛 저장 방식 그대로(받은 시각을 키로) 심는다 — WAN-427 이전 DB의 모양."""
    with FundingRateStore(db) as store, store._conn as conn:
        conn.executemany(
            "INSERT INTO funding_rate VALUES (?, ?, ?, ?, ?, ?)", [r.as_row() for r in rates]
        )


def _rows(db: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT * FROM funding_rate ORDER BY symbol, funding_time").fetchall()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 저장 — 확정이 예측을 덮는다
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("late", [0, 1, 2, 4, 5, 59_999])
def test_late_timestamp_snaps_to_the_hour(late: int) -> None:
    assert settlement_time_ms(BASE + late) == BASE
    assert settlement_time_ms(BASE + H1 + late) == BASE + H1  # 1시간 정산 종목도 같다


@pytest.mark.parametrize("odd", [BASE - 1, BASE + 60_000, BASE + 30 * 60_000 + 3])
def test_unfamiliar_timestamp_is_left_alone(odd: int) -> None:
    assert settlement_time_ms(odd) == odd


def test_confirmed_history_overwrites_the_predicted_row(tmp_path: Path) -> None:
    """🚨 완료 기준 1: 1~5ms 늦은 확정이 정각의 예측을 **덮는다**. 옛 코드는 두 행을 남겼다."""
    exchange = _Exchange(5)
    with FundingRateStore(tmp_path / "f.db") as store:
        for k in range(5):  # 수집 루프처럼 정산마다 예측을 먼저 저장한다
            exchange.next_settlement = BASE + k * H8
            refresh_funding(exchange, store, [BTC])
        assert all(r.is_predicted for r in store.get_rates(BTC))

        settings = Settings(symbols=[BTC], funding_backfill_start="2024-01-01")
        now = BASE + 5 * H8
        backfill_funding_all(exchange, store, [BTC], settings=settings, now_ms=lambda: now)

        rates = store.get_rates(BTC)
    assert [r.funding_time for r in rates] == [BASE + k * H8 for k in range(5)]
    assert not any(r.is_predicted for r in rates)
    assert {r.rate for r in rates} == {0.0001}
    assert {r.mark_price for r in rates} == {100.0}  # 예측 행이 알던 마크 가격은 잃지 않는다


def test_late_prediction_never_overwrites_confirmed(tmp_path: Path) -> None:
    """옛 키(+3ms)의 확정이 있는 정산에 예측이 뒤늦게 와도 새 행을 만들지 않는다."""
    db = tmp_path / "f.db"
    _insert_raw(db, [FundingRate(BTC, BASE + 3, 0.0001)])
    with FundingRateStore(db) as store:
        store.upsert_rates([FundingRate(BTC, BASE, 0.009, is_predicted=True)])
        [row] = store.get_rates(BTC)
    assert (row.funding_time, row.rate, row.is_predicted) == (BASE + 3, 0.0001, False)


def test_rebackfill_over_old_rows_does_not_double_confirmed(tmp_path: Path) -> None:
    """🚨 옛 DB를 전 구간 다시 백필해도 한 정산의 확정이 둘이 되지 않는다.

    정각으로만 저장하면 옛 `+k ms` 확정 옆에 정각 확정이 또 생기고 백테스트가 두 번 센다.
    """
    db = tmp_path / "f.db"
    exchange = _Exchange(6)
    _insert_raw(db, [funding_from_ccxt_history(BTC, e) for e in exchange.history])
    before = _rows(db)
    with FundingRateStore(db) as store:
        run_backfill_once(
            [BTC],
            start_ms=BASE,
            exchange=exchange,
            store=store,
            settings=Settings(symbols=[BTC]),
            now_ms=lambda: BASE + 6 * H8,
        )
    assert _rows(db) == before


def test_catch_up_does_not_refetch_the_last_settlement(tmp_path: Path) -> None:
    """저장 키가 정각이 되어도 마지막 정산을 매 주기 다시 받지 않는다."""
    exchange = _Exchange(3, late=(3,))
    settings = Settings(symbols=[BTC], funding_backfill_start="2024-01-01")
    with FundingRateStore(tmp_path / "f.db") as store:
        for expected in (3, 0, 0):
            got = backfill_funding_all(
                exchange, store, [BTC], settings=settings, now_ms=lambda: BASE + 3 * H8
            )
            assert got == {BTC: expected}
        exchange.history.append({"symbol": BTC, "timestamp": BASE + 3 * H8 + 2, "fundingRate": 0.1})
        now = BASE + 4 * H8
        got = backfill_funding_all(exchange, store, [BTC], settings=settings, now_ms=lambda: now)
        assert got == {BTC: 1}


def test_costs_do_not_depend_on_which_key_was_stored() -> None:
    """🚨 완료 기준 3: 같은 정산을 정각으로 저장하든 +k ms로 저장하든 거래 펀딩은 같다.

    거래 시각은 1분봉 경계라 `[진입, 청산)`이 정각과 정각+5ms 사이에서 갈리지 않는다. 정산 정각에
    들어가거나 나오는 거래를 일부러 많이 넣는다.
    """
    rng = random.Random(427)
    rates = [rng.uniform(-0.001, 0.001) for _ in range(200)]
    exact = [FundingRate(BTC, BASE + k * H8, r) for k, r in enumerate(rates)]
    late = [FundingRate(BTC, BASE + k * H8 + rng.randint(1, 5), r) for k, r in enumerate(rates)]
    for _ in range(2_000):
        start, end = sorted(BASE + rng.randrange(200) * H8 for _ in range(2))
        start += rng.choice((0, 0, 60_000, -60_000, rng.randrange(480) * 60_000))
        end += rng.choice((0, 0, 60_000, -60_000, rng.randrange(480) * 60_000))
        costs = [
            cumulative_funding_cost(r, position_notional=1_000.0, start_ms=start, end_ms=end)
            for r in (exact, late)
        ]
        assert costs[0] == costs[1]


# --------------------------------------------------------------------------- #
# 이미 쌓인 중복 지우기
# --------------------------------------------------------------------------- #


@pytest.fixture
def old_db(tmp_path: Path) -> Path:
    """WAN-427 이전 모양의 DB: 늦은 확정 옆에 예측이 남고, 끝에는 확정이 없는 예측이 있다."""
    db = tmp_path / "ohlcv.db"
    rows = []
    for symbol, n in ((BTC, 90), (ETH, 60)):
        for k in range(n):
            late = (0, 1, 4, 2, 5)[k % 5]
            rows.append(FundingRate(symbol, BASE + k * H8 + late, 1e-4 * (k % 7 - 3) + 1e-6 * k))
            if late:  # 0ms로 온 확정은 예전에도 예측을 덮었다
                rows.append(FundingRate(symbol, BASE + k * H8, 0.009, 100.0 + k, None, True))
        for k in (n, n + 1):  # 확정 미도착 정산 + 다음 정산의 예측
            rows.append(FundingRate(symbol, BASE + k * H8, 0.0002, 99.5, BASE + k * H8, True))
    _insert_raw(db, rows)

    ledger = TsmomLedgerStore(db)
    placeholders = ", ".join("?" for _ in REBALANCE_COLUMNS)
    with ledger._conn as conn:
        for d in range(20):
            row = dict.fromkeys(REBALANCE_COLUMNS, 0.0) | {
                "asset": BTC,
                "as_of_ms": BASE + (d - 1) * DAY,
                "executed_ms": BASE + d * DAY,
                "price": 100.0 + d,
                "prev_price": 99.0 + d,
                "prev_qty": -2.0 if d % 3 else 1.5,
            }
            conn.execute(
                f"INSERT INTO tsmom_rebalances VALUES ({placeholders})",
                [row[c] for c in REBALANCE_COLUMNS],
            )
    ledger.close()
    return db


@pytest.fixture
def backup(old_db: Path, tmp_path: Path) -> Path:
    path = tmp_path / "ohlcv.db.bak-weekly"
    src, dst = sqlite3.connect(old_db), sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.close()
    return path


def _settled(db: Path, symbol: str) -> list[FundingRate]:
    with FundingRateStore(db) as store:
        return settled_funding_rates(store, symbol, start_ms=0, end_ms=2 * BASE)


def _undo_files(db: Path) -> list[Path]:
    return sorted(db.parent.glob("funding-dedupe-undo-*.json"))


def test_default_run_only_counts(old_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _rows(old_db)
    assert dedupe.main(["--db", str(old_db)]) == 0
    out = capsys.readouterr().out
    assert "지울 것: 120행" in out  # BTC 90 × 4/5 + ETH 60 × 4/5
    assert "확정 150행 · 확정이 없는 예측 4행" in out
    assert "아무것도 지우지 않았습니다" in out
    assert _rows(old_db) == before
    assert _undo_files(old_db) == []


def test_apply_removes_only_redundant_predictions(
    old_db: Path, backup: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """🚨 완료 기준 2: 확정 행은 개수도 내용도 그대로고, 장부가 고르는 값도 같다."""
    before = _rows(old_db)
    settled = {s: _settled(old_db, s) for s in (BTC, ETH)}
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(backup)]) == 0
    after = _rows(old_db)

    assert len(before) - len(after) == 120
    assert [r for r in after if not r[5]] == [r for r in before if not r[5]]
    assert sum(1 for r in after if r[5]) == 4  # 확정이 없는 예측은 남는다
    assert {s: _settled(old_db, s) for s in (BTC, ETH)} == settled
    out = capsys.readouterr().out
    assert "150 → 150" in out
    assert "보유 구간 19개" in out

    # 두 번 돌려도 더 지우지 않는다.
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(backup)]) == 0
    assert _rows(old_db) == after
    assert len(_undo_files(old_db)) == 1


def test_undo_restores_the_exact_rows(old_db: Path, backup: Path) -> None:
    before = _rows(old_db)
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(backup)]) == 0
    [undo] = _undo_files(old_db)
    assert dedupe.main(["--db", str(old_db), "--undo", str(undo)]) == 0
    assert _rows(old_db) == before
    assert dedupe.main(["--db", str(old_db), "--undo", str(undo)]) == 0  # 멱등
    assert _rows(old_db) == before


def test_undo_refuses_to_overwrite_a_different_value(old_db: Path, backup: Path) -> None:
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(backup)]) == 0
    [undo] = _undo_files(old_db)
    last = json.loads(undo.read_text())["rows"][-1]
    _insert_raw(old_db, [FundingRate(last[0], last[1], 0.5)])
    before = _rows(old_db)
    assert dedupe.main(["--db", str(old_db), "--undo", str(undo)]) == 1
    assert _rows(old_db) == before  # 앞서 되살린 행도 함께 취소된다


def _edit(db: Path, sql: str) -> None:
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(sql, (BASE + H8,))
    conn.close()  # 닫아야 WAL 내용이 파일 본체로 들어간다


def _spoil_missing_row(backup: Path) -> None:
    _edit(backup, "DELETE FROM funding_rate WHERE funding_time = ?")


def _spoil_changed_value(backup: Path) -> None:
    _edit(backup, "UPDATE funding_rate SET rate = 0.5 WHERE funding_time = ? AND is_predicted = 1")


def _spoil_truncated(backup: Path) -> None:
    data = backup.read_bytes()
    backup.write_bytes(data[: len(data) // 2])


def _spoil_not_a_db(backup: Path) -> None:
    backup.write_bytes(b"not a database" * 1_000)


@pytest.mark.parametrize(
    "spoil", [_spoil_missing_row, _spoil_changed_value, _spoil_truncated, _spoil_not_a_db]
)
def test_bad_backup_blocks_the_deletion(old_db: Path, backup: Path, spoil: Any) -> None:
    spoil(backup)
    before = _rows(old_db)
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(backup)]) == 1
    assert _rows(old_db) == before
    assert _undo_files(old_db) == []


def test_live_db_is_not_accepted_as_its_own_backup(old_db: Path) -> None:
    before = _rows(old_db)
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(old_db)]) == 1
    assert _rows(old_db) == before


def test_apply_without_backup_is_refused(old_db: Path) -> None:
    with pytest.raises(SystemExit):
        dedupe.main(["--db", str(old_db), "--apply"])


def test_missing_db_is_not_created(tmp_path: Path) -> None:
    db = tmp_path / "typo.db"
    assert dedupe.main(["--db", str(db)]) == 1
    assert not db.exists()


def test_changed_result_rolls_everything_back(
    old_db: Path, backup: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """지운 뒤 대조가 어긋나면 삭제를 취소한다 — 확정 행까지 지우는 버그를 흉내 낸다."""
    real = dedupe.build_plan

    def greedy(rows: dict[str, list[dedupe.Row]]) -> list[dedupe.SymbolPlan]:
        plans = real(rows)
        lonely = [r for r in rows[BTC] if r[5]][-1]  # 확정이 없는 예측까지 지우려 든다
        plans[0] = dedupe.SymbolPlan(BTC, 90, 74, (*plans[0].doomed, lonely), 72, 0)
        return plans

    monkeypatch.setattr(dedupe, "build_plan", greedy)
    before = _rows(old_db)
    assert dedupe.main(["--db", str(old_db), "--apply", "--backup", str(backup)]) == 1
    assert _rows(old_db) == before
    assert _undo_files(old_db) == []


def test_double_confirmed_settlement_is_reported_not_touched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "d.db"
    _insert_raw(db, [FundingRate(BTC, BASE, 0.0001), FundingRate(BTC, BASE + 2, 0.0001)])
    assert dedupe.main(["--db", str(db)]) == 0
    assert "확정이 둘 이상인 정산이 1건" in capsys.readouterr().out


def test_adopted_window_matches_the_harness() -> None:
    assert dedupe.ADOPTED_END == DEFAULT_END
