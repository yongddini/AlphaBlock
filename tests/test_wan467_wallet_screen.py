"""WAN-467: 지갑 화면 — 엔진별 누적 · 화면 정리 · 팔 포지션 · 월별 수익률.

숫자는 실제 지갑(`ws._Rig` = 실제 실행기 + 실제 리밸런서)으로 맞추고, 화면 모양은 사용자가 고른 화면
(2026-12-31 12:38 실제 값)으로 고정한다.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from config.settings import Settings
from live.telegram_commands import TelegramCommandPoller
from live.zone_limit_runner import start_balance_commands
from paper.monthly_returns import build_monthly_reply, monthly_returns
from paper.store import PaperTradeStore
from paper.tsmom_ledger import EquityMark, RebalanceRow, TsmomLedgerStore
from paper.wallet_summary import (
    _price,
    _signed,
    annualized,
    build_balance_reply,
    read_wallet_snapshot,
)
from strategy.tsmom import DAY_MS
from tests import test_wan457_wallet_summary as ws

HOUR = 3_600_000


# -- §1 시작 이후 누적 ------------------------------------------------------------


def test_cumulative_lines_add_up_to_the_realized_balance(tmp_path: Path) -> None:
    """두 누적 + 초기 자본 == 실현 잔고. 장부 행·러너 지갑이라는 독립된 두 경로와 맞춘다."""
    rig = ws._Rig(tmp_path)
    rig.day_one_then_arm_then_day_two()
    mark = rig.ledger.marks()[-1]
    snap = read_wallet_snapshot(rig.db, initial_equity=ws.INITIAL, at_ms=mark.mark_ms)

    records = rig.wallet._store.list_records()  # noqa: SLF001
    arm = sum(r.realized_pnl or 0.0 for r in records)
    trend = sum(r.net_pnl for r in rig.ledger.rows())
    assert arm != 0.0 and trend != 0.0
    assert snap.arm_realized_total == pytest.approx(arm)
    assert snap.engine_c_total == pytest.approx(trend)
    assert ws.INITIAL + snap.arm_realized_total + snap.engine_c_total == pytest.approx(
        rig.wallet.equity, abs=1e-6
    )
    assert snap.arm_closed == len(records) == 1
    assert snap.started_ms == rig.ledger.marks()[0].mark_ms

    reply = build_balance_reply(rig.db, initial_equity=ws.INITIAL, now_ms=mark.mark_ms + HOUR)
    for text in (rig.sent[-1], reply):  # 하루 요약과 「/잔고」 둘 다
        assert f" · 스토캐스틱 팔(급락 매수)  {_signed(arm)} (1건)" in text
        assert f" · 추세추종  {_signed(trend)}" in text


# -- §3 화면 ---------------------------------------------------------------------

#: 사용자가 고른 화면의 실제 값 — 2026-12-31 12:38 KST(= 03:38 UTC).
NOW = int(datetime(2026, 12, 31, 3, 38, tzinfo=UTC).timestamp() * 1000)
SETTLED = NOW // DAY_MS * DAY_MS
STARTED = int(datetime(2026, 10, 16, tzinfo=UTC).timestamp() * 1000)
PRICE = {"BTC/USDT:USDT": 87_500.0, "ETH/USDT:USDT": 2_950.0}
SHORT = {"BTC/USDT:USDT": (1_032.86, -21.61), "ETH/USDT:USDT": (1_018.17, -32.19)}


def _real_wallet(tmp_path: Path, *, arm_pnls: list[float]) -> tuple[Path, dict[str, float]]:
    """실제 화면과 같은 장부 — 추세추종 +918.57 · BTC/ETH 숏 · 마지막 정산 오늘 09:00."""
    db = tmp_path / "ohlcv.db"
    PaperTradeStore(db).close()
    ledger = TsmomLedgerStore(db)
    live: dict[str, float] = {}
    for asset, (notional, unsettled) in SHORT.items():
        price = PRICE[asset]
        qty = -notional / price
        live[asset] = price + unsettled / qty
        for as_of, new_qty, settled in (
            (STARTED - DAY_MS, 0.0, 0.0),
            (SETTLED - DAY_MS, qty, 918.57 / 2),
        ):
            ledger.append(
                RebalanceRow(
                    asset=asset,
                    as_of_ms=as_of,
                    executed_ms=as_of + DAY_MS,
                    price=price,
                    prev_price=None,
                    signal=0.0,
                    annual_vol=0.5,
                    weight=0.0,
                    equity_basis=10_000.0,
                    target_notional=new_qty * price,
                    prev_qty=0.0,
                    new_qty=new_qty,
                    traded_notional=0.0,
                    settled_pnl=settled,
                    funding=0.0,
                    cost=0.0,
                )
            )
    realized = 10_000.0 + 918.57 + sum(arm_pnls)
    ledger.record_mark(EquityMark(STARTED, 10_000.0, 0.0, 0))
    ledger.record_mark(EquityMark(SETTLED, realized, 0.0, 0))
    ledger.close()
    conn = sqlite3.connect(db)
    for i, pnl in enumerate(arm_pnls):
        t = STARTED + (i + 1) * DAY_MS
        conn.execute(
            "INSERT INTO paper_trades (symbol, timeframe, direction, entry_time, entry_price,"
            " exit_time, exit_price, reason, gross_pct, fee_pct, funding_pct, net_pct,"
            " realized_pnl) VALUES ('X/USDT:USDT', '1h', 'bull', ?, 1, ?, 1, 'time_exit',"
            " 0, 0, 0, 0, ?)",
            (t, t + HOUR, pnl),
        )
    conn.commit()
    conn.close()
    return db, live


def _reply(db: Path, live: dict[str, float], *, now: int = NOW) -> str:
    return build_balance_reply(
        db, initial_equity=10_000.0, now_ms=now, price_at=lambda symbol, _t: live.get(symbol)
    )


def test_balance_screen_is_the_one_the_user_chose(tmp_path: Path) -> None:
    db, live = _real_wallet(tmp_path, arm_pnls=[-803.39 / 28] * 28)
    assert _reply(db, live) == "\n".join(
        [
            "💰 지갑 · 12/31 12:38",
            "",
            "총자산  $10,061.38  (시작 대비 +0.61%)",
            " ├ 확정  $10,115.18  (+1.15%)",
            " └ 미확정  −$53.80  내일 09:00 정산 때 확정",
            "",
            "📊 시작 이후 누적 (76일)",
            " · 스토캐스틱 팔(급락 매수)  −$803.39 (28건)",
            " · 추세추종  +$918.57",
            "",
            "📈 오늘 09:00 이후  −$53.80 (−0.53%)",
            " 전부 추세추종 숏 평가손실",
            "",
            "📌 들고 있는 것",
            " · BTC 숏  $1,032.86 → −$21.61",
            " · ETH 숏  $1,018.17 → −$32.19",
            " · 스토캐스틱 팔: 없음",
        ]
    )


def test_settlement_day_words_follow_the_korean_clock(tmp_path: Path) -> None:
    """새벽 3시에는 다음 정산이 「오늘 09:00」이고 지난 정산은 「어제 09:00」이다."""
    db, live = _real_wallet(tmp_path, arm_pnls=[-10.0])
    reply = _reply(db, live, now=SETTLED + 18 * HOUR)
    assert "오늘 09:00 정산 때 확정" in reply and "📈 어제 09:00 이후" in reply
    later = _reply(db, live, now=SETTLED + 4 * DAY_MS)  # 러너가 며칠 멈춘 경우
    assert "📈 12/31 09:00 이후" in later


def test_missing_trend_price_leaves_the_total_without_it_and_says_so(tmp_path: Path) -> None:
    db, live = _real_wallet(tmp_path, arm_pnls=[-10.0])
    del live["ETH/USDT:USDT"]
    reply = _reply(db, live)
    assert "총자산  $10,908.57" in reply  # BTC 몫만 넣은 반쪽 합을 찍지 않는다
    assert "⚠️ 추세추종은 지금 가격이 없어 총자산에 평가손익이 빠짐" in reply
    assert " · ETH 숏  $1,018.17 → 지금 가격 없음" in reply


# -- §4 스토캐스틱 팔 포지션 --------------------------------------------------------


def test_arm_position_shows_size_stop_and_loss_at_stop(tmp_path: Path) -> None:
    rig = ws._Rig(tmp_path)
    rig.day_one_then_arm_then_day_two()
    mark = rig.ledger.marks()[-1]
    snap = read_wallet_snapshot(rig.db, initial_equity=ws.INITIAL, at_ms=mark.mark_ms)
    (line,) = snap.arm_positions
    stored = rig.wallet._store.get_open_position(ws.DOGE, "1h")  # noqa: SLF001
    assert stored is not None
    assert line.notional == pytest.approx(stored.position.notional)
    # 손절되면 잃는 돈 == 진입 때 저장한 리스크 금액(명목 상한에 안 걸린 포지션).
    assert line.stop_loss_amount == pytest.approx(stored.risk_amount)
    assert line.stop_loss_amount is not None and line.unrealized is not None
    text = rig.sent[-1]
    assert " · 스토캐스틱 팔: 1건" in text
    assert f"   DOGE 1시간봉 롱  ${line.notional:,.2f} → {_signed(line.unrealized)}" in text
    assert (
        f"     진입 0.2 · 손절 0.19 (닿으면 약 {_signed(-line.stop_loss_amount)}) · 익절 0.24"
        in text
    )
    assert "청산할 때 확정" in text


def test_missing_stop_and_target_are_said_not_invented(tmp_path: Path) -> None:
    db, live = _real_wallet(tmp_path, arm_pnls=[-10.0])
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO open_positions (symbol, timeframe, direction, quantity, entry_price,"
        " entry_time) VALUES ('BTC/USDT:USDT', '1d', 'bull', 0.01, 56411.21206833, ?)",
        (SETTLED,),
    )
    conn.commit()
    conn.close()
    reply = _reply(db, {**live, "BTC/USDT:USDT": 61_487.21206833})
    assert "   BTC 1일봉 롱  $564.11 → +$50.76" in reply
    assert "     진입 56,411 · 손절 없음 · 익절 없음" in reply


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (56_411.21206833, "56,411"),
        (100_000.0, "100,000"),
        (3_142.15, "3,142.2"),
        (110.0, "110"),
        (0.787614, "0.78761"),
        (0.0000123456, "0.000012346"),
    ],
)
def test_price_digits_follow_the_size_of_the_price(value: float, text: str) -> None:
    assert _price(value) == text


# -- §2 월별 수익률 · 연수익률 ------------------------------------------------------


def _utc(*ymd: int) -> int:
    return int(datetime(*ymd, tzinfo=UTC).timestamp() * 1000)  # type: ignore[misc, arg-type]


def _trade(conn: sqlite3.Connection, exit_ms: int, pnl: float) -> None:
    conn.execute(
        "INSERT INTO paper_trades (symbol, timeframe, direction, entry_time, entry_price,"
        " exit_time, exit_price, reason, gross_pct, fee_pct, funding_pct, net_pct, realized_pnl)"
        " VALUES ('X/USDT:USDT', '1h', 'bull', ?, 1, ?, 1, 'time_exit', 0, 0, 0, 0, ?)",
        (exit_ms - HOUR, exit_ms, pnl),
    )


def _three_months(tmp_path: Path) -> tuple[Path, dict[str, float]]:
    """10월 팔 −100 · 11월 추세추종 +300, 팔 평가 +50 · 12월 그 포지션 청산 +80, 숏 미정산 −20."""
    db = tmp_path / "ohlcv.db"
    PaperTradeStore(db).close()
    asset = "BTC/USDT:USDT"
    with TsmomLedgerStore(db) as ledger:
        for executed, qty, settled in (
            (STARTED, 0.0, 0.0),
            (_utc(2026, 11, 20), 0.0, 310.0),
            (SETTLED, -0.01, 0.0),
        ):
            ledger.append(
                RebalanceRow(
                    asset=asset,
                    as_of_ms=executed - DAY_MS,
                    executed_ms=executed,
                    price=90_000.0,
                    prev_price=None,
                    signal=0.0,
                    annual_vol=0.5,
                    weight=0.0,
                    equity_basis=10_000.0,
                    target_notional=0.0,
                    prev_qty=0.0,
                    new_qty=qty,
                    traded_notional=0.0,
                    settled_pnl=settled,
                    funding=6.0 if settled else 0.0,
                    cost=4.0 if settled else 0.0,
                )
            )
        for mark in (
            EquityMark(STARTED, 10_000.0, 0.0, 0),
            EquityMark(_utc(2026, 11, 1), 9_900.0, 0.0, 0),
            EquityMark(_utc(2026, 12, 1), 10_200.0, 50.0, 1),
            EquityMark(SETTLED, 10_280.0, 0.0, 0),
        ):
            ledger.record_mark(mark)
    conn = sqlite3.connect(db)
    _trade(conn, _utc(2026, 10, 20), -100.0)
    _trade(conn, _utc(2026, 12, 2), 80.0)
    conn.commit()
    conn.close()
    return db, {asset: 92_000.0}


def test_months_add_up_and_engine_shares_match_the_total(tmp_path: Path) -> None:
    db, live = _three_months(tmp_path)
    snap = read_wallet_snapshot(
        db,
        initial_equity=10_000.0,
        at_ms=NOW,
        price_at=lambda s, _t: live.get(s),
        live_engine_c=True,
    )
    rows = monthly_returns(db, snap)
    assert [r.arm for r in rows] == pytest.approx([-100.0, 50.0, 30.0])  # 30 = 80 확정 − 평가 50
    assert [r.trend for r in rows] == pytest.approx([0.0, 300.0, -20.0])
    for r in rows:
        assert r.arm + r.trend + r.residual == pytest.approx(r.total) and r.residual == 0.0
    # 달을 이으면 「/잔고」의 총자산이 된다(더하기로도, 곱하기로도).
    now_total = snap.equity + (snap.engine_c_unsettled or 0.0)
    assert now_total == pytest.approx(10_260.0)
    assert 10_000.0 + sum(r.total for r in rows) == pytest.approx(now_total)
    chained = 10_000.0
    for r in rows:
        chained *= 1.0 + r.total / r.before_equity
    assert chained == pytest.approx(now_total)


def test_monthly_screen(tmp_path: Path) -> None:
    db, live = _three_months(tmp_path)
    before = db.read_bytes()
    reply = build_monthly_reply(
        db, initial_equity=10_000.0, now_ms=NOW, price_at=lambda s, _t: live.get(s)
    )
    assert reply == "\n".join(
        [
            "🗓 월별 수익률 · 12/31 12:38",
            "",
            "2026년 12월 (지금까지)  +0.10% (+$10.00)",
            " · 스토캐스틱 팔 +0.29% · 추세추종 −0.20%",
            "",
            "2026년 11월  +3.54% (+$350.00)",
            " · 스토캐스틱 팔 +0.51% · 추세추종 +3.03%",
            "",
            "2026년 10월 (10/16 09:00부터)  −1.00% (−$100.00)",
            " · 스토캐스틱 팔 −1.00% · 추세추종 +0.00%",
            "",
            "시작 이후 76일  +2.60% (+$260.00)",
            " · 스토캐스틱 팔 −0.20% · 추세추종 +2.80%",
            " · 연수익률은 90일이 지나면 나와요 (01/14부터)",
            "",
            "한 달은 1일 09:00 정산부터 다음 달 1일 09:00 정산까지예요.",
        ]
    )
    assert db.read_bytes() == before  # 읽기 전용


def test_month_without_a_settlement_is_not_invented(tmp_path: Path) -> None:
    """12월 1일 09:00 기록이 없으면(러너 정지) 11월은 마지막 기록까지로 자르고 날짜를 적는다."""
    db, live = _three_months(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE paper_equity_marks SET mark_ms = ? WHERE mark_ms = ?",
        (_utc(2026, 11, 28), _utc(2026, 12, 1)),
    )
    conn.commit()
    conn.close()
    reply = build_monthly_reply(
        db, initial_equity=10_000.0, now_ms=NOW, price_at=lambda s, _t: live.get(s)
    )
    assert "2026년 11월 (11/28 09:00까지)  +3.54%" in reply
    assert "2026년 12월 (11/28 09:00부터 지금까지)  +0.10%" in reply


def test_monthly_reply_on_an_empty_db(tmp_path: Path) -> None:
    missing = tmp_path / "none.db"
    assert "아직 기록이 없어요" in build_monthly_reply(missing, initial_equity=1.0, now_ms=NOW)
    assert not missing.exists()


def test_yearly_rate_appears_only_after_ninety_days(tmp_path: Path) -> None:
    assert annualized(300.0, 10_000.0, 89) is None
    assert annualized(300.0, 10_000.0, 365) == pytest.approx(0.03)
    assert annualized(300.0, 10_000.0, 90) == pytest.approx(1.03 ** (365 / 90) - 1)
    assert annualized(-10_000.0, 10_000.0, 120) is None  # 바닥난 자본은 환산하지 않는다

    db, live = _real_wallet(tmp_path, arm_pnls=[-803.39 / 28] * 28)
    assert "연수익률" not in _reply(db, live)  # 76일
    day90 = STARTED + 90 * DAY_MS
    reply = _reply(db, live, now=day90)
    assert "📊 시작 이후 누적 (90일)" in reply
    assert " · 연수익률(90일 기준)  합계 +2.51% · 스토캐스틱 팔 −28.80% · 추세추종 +39.99%" in reply
    monthly = build_monthly_reply(
        db, initial_equity=10_000.0, now_ms=day90, price_at=lambda s, _t: live.get(s)
    )
    assert "연수익률(90일 기준)  합계 +2.51%" in monthly


def test_poller_answers_monthly_and_balance_separately() -> None:
    sent: list[str] = []

    def send(text: str) -> bool:
        sent.append(text)
        return True

    def update(text: str) -> dict[str, object]:
        return {"message": {"chat": {"id": 1}, "text": text, "date": NOW // 1000}}

    def boom(_: int) -> str:
        raise RuntimeError("DB 잠김")

    poller = TelegramCommandPoller(
        bot_token="t",
        chat_id="1",
        reply_builder=lambda _: "잔고답",
        monthly_builder=lambda _: "월별답",
        send=send,
        now_ms=lambda: NOW,
    )
    for text in ("/월별", "/monthly@Bot", "/잔고"):
        poller.handle_update(update(text))
    assert sent == ["월별답", "월별답", "잔고답"]
    poller._monthly_builder = boom  # noqa: SLF001
    assert poller.handle_update(update("/월별")) == "⚠️ 월별 수익률 조회 실패: DB 잠김"


def test_runner_wires_both_commands_to_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _ = _real_wallet(tmp_path, arm_pnls=[-10.0])
    monkeypatch.setattr(TelegramCommandPoller, "start", lambda self: None)  # 네트워크 없이
    poller = start_balance_commands(
        Settings(telegram_bot_token="t", telegram_chat_id="1", db_path=str(db), paper_equity=10_000)
    )
    assert poller is not None and poller._monthly_builder is not None  # noqa: SLF001
    assert poller._reply_builder(NOW).startswith("💰 지갑 · 12/31 12:38")  # noqa: SLF001
    assert poller._monthly_builder(NOW).startswith("🗓 월별 수익률 · 12/31 12:38")  # noqa: SLF001
