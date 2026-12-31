"""지갑 요약 — 「지금 지갑이 얼마이고 왜 바뀌었나」를 텔레그램 한 통으로 (WAN-457).

엔진 C(WAN-451)가 붙은 뒤로 지갑은 **두 엔진이 같이 쓴다**: 팔은 `paper_trades`(왕복 1행)에,
엔진 C는 `tsmom_rebalances`(하루 자산당 1행)에 손익을 남긴다. 팔 청산 알림의 「잔고」는 그사이
엔진 C 정산이 섞여 팔 거래만으로는 설명되지 않게 움직이고, 엔진 C 알림의 「지갑 자본」은 어제
대비·내역을 안 보여 준다. 이 모듈이 그 둘을 한 장으로 묶는다.

- §1 하루 1회 「💰 지갑 요약」 — 엔진 C 리밸런싱 직후(`live.tsmom_runner`가 부른다).
- §2 「/잔고」 언제든 조회 — `live.telegram_commands`가 같은 포맷 함수를 그대로 쓴다.

## 숫자의 정의 (새 계산 규칙을 만들지 않는다)

* **실현 잔고** = 초기 자본 + 팔 실현손익 합 + 엔진 C 정산 합. 대시보드 「지갑 잔고(팔 + 엔진 C)」
  (`dashboard.app._render_engine_c`)와 **같은 공식**이다. 엔진 C는 매일 정산이라 미실현이 없다.
* **평가 포함 총자산** = 실현 잔고 + 열린 팔 포지션 평가손익. `paper_equity_marks.equity`
  (`paper.tsmom_ledger.EquityMark`)와 **같은 정의**다 — 하루 요약은 그 장부 값을 그대로 찍는다.
* **엔진 C 정산 이후 평가손익(참고)** — §2 전용. 보유 수량 × (최신 1분봉 종가 − 정산가). 엔진 C는
  하루 1번만 정산하므로 낮에 조회하면 그사이 BTC·ETH 움직임이 장부에 0으로 보인다 — 그래서 따로
  계산해 화면의 **미확정**에 넣는다. 장부에는 쓰지 않는다.

## 화면 (WAN-467 · 사용자가 고른 모양)

맨 위는 **총자산** 하나(= 확정 + 미확정)다. **확정** = 실현 잔고 · **미확정** = 팔 평가손익 +
추세추종 정산 이후 평가손익. 0인 내역 줄은 숨기고, 가격이 없으면 지어내지 않고 빠졌다고 적는다.
하루 요약과 「/잔고」가 같은 함수를 쓴다. 표시만 정하는 규칙이고 위 숫자의 정의는 그대로다.

## 내역 = 변화 (숫자 일치)

두 평가 시점 A → B 사이의 총자산 변화를 팔 실현 · 팔 평가손익 변화 · 엔진 C(가격 / 펀딩 / 비용)로
쪼갠다. 화면의 「○○ 이후」는 **평가 포함**(확정 + 팔 평가손익 변화 + 추세추종 미정산 평가손익)이다 —
추세추종은 하루 1번만 정산하므로 낮에는 확정이 거의 늘 0이다(WAN-459).
실현 쪽 변화 중 장부 행으로 설명되지 않는 몫은 **잔차**로 따로 낸다(지우지 않는다). 정상이면
0이고, 0이 아니면 그 자체가 경보다 — 시각 경계에 걸친 청산(평가 시각 뒤 같은 폴링에서 처리된 청산)
이거나 지갑과 장부가 어긋났다는 뜻이다(WAN-367: 칼 같은 0과 마찬가지로 설명 안 되는 몫을 숨기지
않는다).

🚨 **읽기 전용이다** — 모든 조회는 `mode=ro` 연결이다. 테이블이 없으면(한 번도 안 켠 DB) 빈 값을
낸다. `PaperTradeStore`·`TsmomLedgerStore`는 생성 시 테이블을 만들므로 여기서 쓰지 않는다.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from common.timefmt import format_kst_short, kst_day_key
from paper.tsmom_ledger import EquityMark
from strategy.models import OrderBlockDirection
from strategy.tsmom import DAY_MS

#: 평가가를 찾을 1분봉 창 — `live.tsmom_runner.TsmomRebalancer._last_price`와 같은 10분.
DEFAULT_PRICE_WINDOW_MS = 10 * 60_000
#: 이 이상이면 잔차 줄을 찍는다(달러). 부동소수 끝자리는 숨기고 센트 단위부터 보인다.
RESIDUAL_DISPLAY_EPS = 0.005

#: 팔 평가손익이 확정되는 때 — 추세추종과 달리 매일 정산하지 않는다.
_ARM_SETTLES = "청산할 때 확정"
#: 이만큼 지나야 연수익률(연환산)을 보인다 — 짧은 기간의 연환산은 크게 부풀거나 꺼진다(WAN-467 §2).
ANNUALIZE_MIN_DAYS = 90

PriceAt = Callable[[str, int], float | None]
"""`(심볼, 시각 ms) -> 그 시각 직전 1분봉 종가 | None`."""


# -- 조회 ---------------------------------------------------------------------


def _connect_ro(db_path: str | Path) -> sqlite3.Connection | None:
    path = Path(db_path)
    if not path.exists():
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _ledger_start(conn: sqlite3.Connection) -> int | None:
    """장부의 첫 기록 시각 — 리셋하면 장부가 비므로 「이번 규칙으로 시작한 때」와 같다(WAN-467)."""
    firsts: list[int] = []
    for table, column in (
        ("paper_equity_marks", "mark_ms"),
        ("paper_trades", "entry_time"),
        ("open_positions", "entry_time"),
        ("tsmom_rebalances", "executed_ms"),
    ):
        if _has_table(conn, table):
            got = conn.execute(f"SELECT MIN({column}) FROM {table}").fetchone()[0]
            if got is not None:
                firsts.append(int(got))
    return min(firsts) if firsts else None


def last_close(
    db_path: str | Path, symbol: str, at_ms: int, *, window_ms: int = DEFAULT_PRICE_WINDOW_MS
) -> float | None:
    """`[at − window, at)`에서 마지막 1분봉 종가(읽기 전용).

    `TsmomRebalancer._last_price`(`OhlcvStore.load(start, end)` = `open_time ∈ [start, end)`)와
    **같은 창 규칙**이다 — 하루 요약의 포지션별 평가손익 합이 장부 `paper_equity_marks.unrealized`
    와 같은 가격으로 계산되게 하려는 것이다.
    """
    conn = _connect_ro(db_path)
    if conn is None:
        return None
    try:
        if not _has_table(conn, "ohlcv"):
            return None
        row = conn.execute(
            "SELECT close FROM ohlcv WHERE symbol = ? AND timeframe = '1m' "
            "AND open_time >= ? AND open_time < ? ORDER BY open_time DESC LIMIT 1",
            (symbol, at_ms - window_ms, at_ms),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else float(row[0])


@dataclass(frozen=True)
class ArmPositionLine:
    """열린 팔 포지션 한 줄."""

    symbol: str
    timeframe: str
    direction: OrderBlockDirection
    quantity: float
    entry_price: float
    mark_price: float | None
    """평가가(그 시각 직전 1분봉 종가). 없으면 None — 평가손익을 지어내지 않는다."""
    stop_price: float | None = None
    take_profit_price: float | None = None

    @property
    def notional(self) -> float:
        """산 금액 = 수량 × 진입가."""
        return self.quantity * self.entry_price

    @property
    def stop_loss_amount(self) -> float | None:
        """손절가에 닿으면 잃는 돈(수수료 전) = 수량 × |진입가 − 손절가|. 손절가가 없으면 None.

        보통 `open_positions.risk_amount`와 같다(수량을 그 금액에서 역산하므로). 명목 상한에 걸려
        수량이 잘린 포지션만 다른데, 그때 실제로 잃는 돈은 이쪽이다.
        """
        if self.stop_price is None:
            return None
        return self.quantity * abs(self.entry_price - self.stop_price)

    @property
    def unrealized(self) -> float | None:
        if self.mark_price is None:
            return None
        sign = 1.0 if self.direction is OrderBlockDirection.BULLISH else -1.0
        return sign * (self.mark_price - self.entry_price) * self.quantity


@dataclass(frozen=True)
class EngineCLine:
    """엔진 C 보유 한 줄(자산별 마지막 리밸런싱 행)."""

    asset: str
    qty: float
    settle_price: float
    """마지막으로 정산·거래한 가격."""
    live_price: float | None = None
    """§2 참고 평가가(최신 1분봉 종가). 하루 요약에서는 None."""

    @property
    def notional(self) -> float:
        return self.qty * self.settle_price

    @property
    def unsettled(self) -> float | None:
        """정산 이후 평가손익(참고) — 장부에 없는 값."""
        if self.live_price is None:
            return None
        return self.qty * (self.live_price - self.settle_price)


@dataclass(frozen=True)
class WalletSnapshot:
    """한 시각의 지갑 — 장부만으로 재구성한다."""

    at_ms: int
    initial_equity: float
    arm_realized_total: float
    """팔 실현손익 합(`paper_trades.realized_pnl` 전체)."""
    engine_c_total: float
    """엔진 C 정산 합(`settled_pnl − funding − cost` 전체)."""
    arm_positions: list[ArmPositionLine] = field(default_factory=list)
    engine_c: list[EngineCLine] = field(default_factory=list)
    arm_closed: int = 0
    """`arm_realized_total`에 들어간 팔 청산 건수(달러 손익이 있는 행)."""
    started_ms: int | None = None
    """장부 첫 기록 시각(첫 평가 · 첫 팔 진입 · 첫 리밸런싱 중 이른 것). 기록이 없으면 None."""
    legacy_rows: int = 0
    """`realized_pnl`이 NULL인 옛 %-only 행 수(있으면 실현 잔고가 그만큼 모자란다)."""

    @property
    def realized(self) -> float:
        """실현 잔고 = 초기 자본 + 팔 실현 합 + 엔진 C 정산 합(대시보드와 같은 공식)."""
        return self.initial_equity + self.arm_realized_total + self.engine_c_total

    @property
    def arm_unrealized(self) -> float:
        """평가가가 있는 팔 포지션의 평가손익 합."""
        return sum(p.unrealized for p in self.arm_positions if p.unrealized is not None)

    @property
    def unpriced_positions(self) -> int:
        return sum(1 for p in self.arm_positions if p.mark_price is None)

    @property
    def equity(self) -> float:
        """평가 포함 총자산 = 실현 잔고 + 팔 평가손익(`paper_equity_marks.equity`와 같은 정의)."""
        return self.realized + self.arm_unrealized

    @property
    def engine_c_unsettled(self) -> float | None:
        """엔진 C 정산 이후 평가손익 합(참고). 보유가 없으면 0, 가격이 하나라도 없으면 None."""
        total = 0.0
        for line in self.engine_c:
            if line.qty == 0.0:
                continue
            value = line.unsettled
            if value is None:
                return None
            total += value
        return total

    @property
    def elapsed_days(self) -> int | None:
        """장부 첫 기록부터 지금까지 지난 날(내림). 기록이 없으면 None."""
        return None if self.started_ms is None else (self.at_ms - self.started_ms) // DAY_MS

    @property
    def arm_gain(self) -> float:
        """시작 이후 팔이 총자산에 더한 돈(실현 + 평가손익)."""
        return self.arm_realized_total + self.arm_unrealized

    @property
    def trend_gain(self) -> float:
        """시작 이후 추세추종이 총자산에 더한 돈(정산 + 이후 평가손익 · 가격이 없으면 정산만)."""
        return self.engine_c_total + (self.engine_c_unsettled or 0.0)

    def as_mark(self) -> EquityMark:
        """이 스냅샷을 `EquityMark` 모양으로 — 「직전 평가 대비 변화」 계산에 쓴다."""
        return EquityMark(
            mark_ms=self.at_ms,
            realized=self.realized,
            unrealized=self.arm_unrealized,
            open_positions=len(self.arm_positions),
        )


def read_wallet_snapshot(
    db_path: str | Path,
    *,
    initial_equity: float,
    at_ms: int,
    price_at: PriceAt | None = None,
    live_engine_c: bool = False,
) -> WalletSnapshot:
    """장부에서 지갑 스냅샷을 읽는다(읽기 전용 · 테이블이 없으면 빈 값).

    `price_at`이 없으면 `last_close(db_path, …)`를 쓴다. `live_engine_c=True`면 엔진 C 보유에도
    `at_ms` 직전 가격을 붙여 정산 이후 평가손익(참고)을 낸다(§2).
    """
    prices: PriceAt = price_at or (lambda symbol, t: last_close(db_path, symbol, t))
    conn = _connect_ro(db_path)
    if conn is None:
        return WalletSnapshot(at_ms, initial_equity, 0.0, 0.0)
    try:
        arm_total = 0.0
        arm_closed = 0
        legacy = 0
        if _has_table(conn, "paper_trades"):
            n, n_pnl, s = conn.execute(
                "SELECT COUNT(*), COUNT(realized_pnl), COALESCE(SUM(realized_pnl), 0.0) "
                "FROM paper_trades"
            ).fetchone()
            arm_total = float(s)
            arm_closed = int(n_pnl)
            legacy = int(n) - arm_closed
        positions: list[tuple[str, str, str, float, float, float | None, float | None]] = []
        if _has_table(conn, "open_positions"):
            positions = [
                (
                    str(a),
                    str(b),
                    str(c),
                    float(d),
                    float(e),
                    None if stop is None else float(stop),
                    None if target is None else float(target),
                )
                for a, b, c, d, e, stop, target in conn.execute(
                    "SELECT symbol, timeframe, direction, quantity, entry_price, stop_price, "
                    "take_profit_price FROM open_positions ORDER BY symbol, timeframe"
                ).fetchall()
            ]
        ec_total = 0.0
        holdings: list[tuple[str, float, float]] = []
        if _has_table(conn, "tsmom_rebalances"):
            got = conn.execute(
                "SELECT COALESCE(SUM(settled_pnl - funding - cost), 0.0) FROM tsmom_rebalances"
            ).fetchone()
            ec_total = float(got[0])
            holdings = [
                (str(a), float(q), float(p))
                for a, q, p in conn.execute(
                    "SELECT asset, new_qty, price FROM tsmom_rebalances t WHERE as_of_ms = "
                    "(SELECT MAX(as_of_ms) FROM tsmom_rebalances u WHERE u.asset = t.asset) "
                    "ORDER BY asset"
                ).fetchall()
            ]
        started_ms = _ledger_start(conn)
    finally:
        conn.close()
    arm_lines = [
        ArmPositionLine(
            symbol=sym,
            timeframe=tf,
            direction=OrderBlockDirection(direction),
            quantity=qty,
            entry_price=entry,
            mark_price=prices(sym, at_ms),
            stop_price=stop,
            take_profit_price=target,
        )
        for sym, tf, direction, qty, entry, stop, target in positions
    ]
    ec_lines = [
        EngineCLine(
            asset=asset,
            qty=qty,
            settle_price=price,
            live_price=prices(asset, at_ms) if live_engine_c and qty != 0.0 else None,
        )
        for asset, qty, price in holdings
    ]
    return WalletSnapshot(
        at_ms=at_ms,
        initial_equity=initial_equity,
        arm_realized_total=arm_total,
        engine_c_total=ec_total,
        arm_positions=arm_lines,
        engine_c=ec_lines,
        arm_closed=arm_closed,
        started_ms=started_ms,
        legacy_rows=legacy,
    )


def read_marks_before(db_path: str | Path, before_ms: int) -> EquityMark | None:
    """`before_ms` **이전**(엄격) 마지막 시가평가 자본. 없으면 None."""
    conn = _connect_ro(db_path)
    if conn is None:
        return None
    try:
        if not _has_table(conn, "paper_equity_marks"):
            return None
        row = conn.execute(
            "SELECT mark_ms, realized, unrealized, open_positions FROM paper_equity_marks "
            "WHERE mark_ms < ? ORDER BY mark_ms DESC LIMIT 1",
            (before_ms,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return EquityMark(int(row[0]), float(row[1]), float(row[2]), int(row[3]))


def read_latest_mark(db_path: str | Path, at_ms: int) -> EquityMark | None:
    """`at_ms` 이하 마지막 시가평가 자본."""
    return read_marks_before(db_path, at_ms + 1)


# -- 변화 내역 ------------------------------------------------------------------


@dataclass(frozen=True)
class WalletChange:
    """두 평가 시점 A → B 사이 총자산 변화와 그 내역."""

    since_ms: int | None
    """A의 시각. None이면 「시작 대비」(초기 자본 · 평가손익 0)."""
    before_equity: float
    after_equity: float
    arm_realized: float
    """`exit_time ∈ (A, B]` 팔 청산의 실현손익 합."""
    arm_unrealized_change: float
    engine_c_settled: float
    """`executed_ms ∈ (A, B]` 엔진 C 행의 가격 손익 합."""
    engine_c_funding: float
    """같은 행들의 펀딩 지갑 기여(지불이면 음수)."""
    engine_c_cost: float
    """같은 행들의 거래 비용 지갑 기여(언제나 0 이하)."""
    residual: float
    """실현 변화 중 위 장부 행으로 설명되지 않는 몫(정상 0)."""
    engine_c_unsettled: float | None = 0.0
    """B 시각 추세추종 정산 이후 평가손익(참고 · 장부 밖). 가격이 없으면 None (WAN-459).

    A는 언제나 정산 직후 장부 값(`paper_equity_marks`는 리밸런싱 직후에만 남는다)이라 A의 미정산
    평가손익은 0이다 — 그래서 B의 값 하나가 곧 「정산 이후 움직임」이다. 하루 요약(B = 방금
    정산)은 0.
    """

    @property
    def total(self) -> float:
        """장부 총자산 변화(실현 + 팔 평가손익 변화). `confirmed + arm_unrealized_change`."""
        return self.after_equity - self.before_equity

    @property
    def confirmed(self) -> float:
        """확정 변화 — 실현 잔고 변화(팔 실현 + 추세추종 정산 + 잔차). 평가손익 제외(WAN-459)."""
        return self.arm_realized + self.engine_c_net + self.residual

    @property
    def with_marks(self) -> float | None:
        """평가 포함 변화 = 확정 + 팔 평가손익 변화 + 추세추종 미정산 평가손익(WAN-459).

        낮에는 추세추종이 정산되지 않아 `confirmed`가 거의 늘 0이다 — 실제 움직임은 이 값에 있다.
        추세추종 가격이 없으면 None(지어내지 않는다).
        """
        if self.engine_c_unsettled is None:
            return None
        return self.confirmed + self.arm_unrealized_change + self.engine_c_unsettled

    @property
    def engine_c_net(self) -> float:
        return self.engine_c_settled + self.engine_c_funding + self.engine_c_cost

    @property
    def explained(self) -> float:
        """내역의 합(잔차 포함) — `total`과 같아야 한다(테스트가 고정)."""
        return self.arm_realized + self.arm_unrealized_change + self.engine_c_net + self.residual


def wallet_change(
    db_path: str | Path,
    *,
    current: EquityMark,
    previous: EquityMark | None,
    initial_equity: float,
    engine_c_unsettled: float | None = 0.0,
) -> WalletChange:
    """`previous → current` 총자산 변화를 장부 행으로 쪼갠다(읽기 전용).

    `engine_c_unsettled`는 `current` 시각의 추세추종 정산 이후 평가손익(참고)이다 — 「평가 포함」
    변화에만 더한다(WAN-459). 하루 요약은 방금 정산했으니 0이다.
    """
    lo = None if previous is None else previous.mark_ms
    hi = current.mark_ms
    arm = 0.0
    settled = funding = cost = 0.0
    conn = _connect_ro(db_path)
    if conn is not None:
        try:
            if _has_table(conn, "paper_trades"):
                sql = (
                    "SELECT COALESCE(SUM(realized_pnl), 0.0) FROM paper_trades "
                    "WHERE realized_pnl IS NOT NULL AND exit_time <= ?"
                )
                params: list[int] = [hi]
                if lo is not None:
                    sql += " AND exit_time > ?"
                    params.append(lo)
                arm = float(conn.execute(sql, params).fetchone()[0])
            if _has_table(conn, "tsmom_rebalances"):
                sql = (
                    "SELECT COALESCE(SUM(settled_pnl), 0.0), COALESCE(SUM(funding), 0.0), "
                    "COALESCE(SUM(cost), 0.0) FROM tsmom_rebalances WHERE executed_ms <= ?"
                )
                params = [hi]
                if lo is not None:
                    sql += " AND executed_ms > ?"
                    params.append(lo)
                s, f, c = conn.execute(sql, params).fetchone()
                settled, funding, cost = float(s), float(f), float(c)
        finally:
            conn.close()
    before_realized = initial_equity if previous is None else previous.realized
    before_unrealized = 0.0 if previous is None else previous.unrealized
    ec_net = settled - funding - cost
    residual = (current.realized - before_realized) - (arm + ec_net)
    return WalletChange(
        since_ms=lo,
        before_equity=before_realized + before_unrealized,
        after_equity=current.equity,
        arm_realized=arm,
        arm_unrealized_change=current.unrealized - before_unrealized,
        engine_c_settled=settled,
        engine_c_funding=0.0 - funding,
        engine_c_cost=0.0 - cost,
        residual=residual,
        engine_c_unsettled=engine_c_unsettled,
    )


# -- 포맷(평문 — 텔레그램 parse_mode=None) ---------------------------------------


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def _signed(value: float) -> str:
    rounded = round(value, 2)
    if rounded == 0:
        rounded = 0.0  # −0.00을 찍지 않는다.
    return f"{'+' if rounded >= 0 else '−'}${abs(rounded):,.2f}"


def _pct(value: float, base: float) -> str:
    if base <= 0:
        return "-"
    rounded = round(value / base * 100.0, 2)
    if rounded == 0:
        rounded = 0.0  # −0.00을 찍지 않는다.
    return f"{'+' if rounded >= 0 else '−'}{abs(rounded):.2f}%"


def _shows(value: float) -> bool:
    """센트 단위로 0이 아닌가 — 0인 내역 줄은 화면에서 숨긴다(WAN-467 §3)."""
    return round(value, 2) != 0


def _when(ms: int, *, now_ms: int) -> str:
    """`오늘 09:00` · `내일 09:00` · `어제 09:00`, 그 밖은 `MM/DD HH:MM`(KST)."""
    text = format_kst_short(ms)
    for days, name in ((0, "오늘"), (1, "내일"), (-1, "어제")):
        if kst_day_key(ms) == kst_day_key(now_ms + days * DAY_MS):
            return f"{name} {text.split(' ')[1]}"
    return text


def _short(symbol: str) -> str:
    return symbol.split("/", 1)[0]


def _side(qty: float) -> str:
    return "롱" if qty > 0 else ("숏" if qty < 0 else "없음")


def _price(value: float) -> str:
    """가격 크기에 맞춘 자릿수 — 유효숫자 5자리(56,411 · 3,142.2 · 0.78761 · 0.000012346)."""
    if value <= 0:
        return f"{value:g}"
    decimals = max(0, 4 - math.floor(math.log10(value)))
    text = f"{value:,.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _tf(timeframe: str) -> str:
    """`15m` → `15분봉` · `4h` → `4시간봉` · `1d` → `1일봉` · `1w` → `1주봉`."""
    unit = {"m": "분봉", "h": "시간봉", "d": "일봉", "w": "주봉"}.get(timeframe[-1:])
    return timeframe if unit is None else f"{timeframe[:-1]}{unit}"


def annualized(gain: float, initial: float, days: int) -> float | None:
    """`days`일 동안 번 돈을 1년 기준으로 환산한 수익률(CAGR · 0.1 = 10%).

    `ANNUALIZE_MIN_DAYS`보다 짧거나 자본이 바닥나면 None — 환산하지 않는다.
    """
    if days < ANNUALIZE_MIN_DAYS or initial <= 0 or initial + gain <= 0:
        return None
    return float((1.0 + gain / initial) ** (365.0 / days) - 1.0)


def annualized_line(snapshot: WalletSnapshot) -> str | None:
    """연수익률 한 줄(합계 · 엔진별 · 「N일 기준」). 아직 짧으면 None."""
    days = snapshot.elapsed_days
    if days is None or days < ANNUALIZE_MIN_DAYS:
        return None
    parts = []
    for name, gain in (
        ("합계", snapshot.arm_gain + snapshot.trend_gain),
        ("스토캐스틱 팔", snapshot.arm_gain),
        ("추세추종", snapshot.trend_gain),
    ):
        rate = annualized(gain, snapshot.initial_equity, days)
        parts.append(f"{name} {'-' if rate is None else _pct(rate, 1.0)}")
    return f"연수익률({days}일 기준)  {' · '.join(parts)}"


def _cumulative_lines(snapshot: WalletSnapshot) -> list[str]:
    """시작 이후 엔진별 누적(WAN-467) — 두 줄의 합 + 초기 자본 = 실현 잔고."""
    days = snapshot.elapsed_days
    lines = [
        "📊 시작 이후 누적" + ("" if days is None else f" ({days}일)"),
        f" · 스토캐스틱 팔(급락 매수)  {_signed(snapshot.arm_realized_total)}"
        f" ({snapshot.arm_closed}건)",
        f" · 추세추종  {_signed(snapshot.engine_c_total)}",
    ]
    yearly = annualized_line(snapshot)
    if yearly is not None:
        lines.append(f" · {yearly}")
    return lines


def _total_lines(
    *,
    total: float,
    confirmed: float,
    initial: float,
    pending: list[tuple[str, float, str]],
) -> list[str]:
    """맨 위 「총자산」 하나 + 확정 / 미확정. `pending` = (엔진, 평가손익, 언제 확정되나)."""
    lines = [
        f"총자산  {_usd(total)}  (시작 대비 {_pct(total - initial, initial)})",
        f" ├ 확정  {_usd(confirmed)}  ({_pct(confirmed - initial, initial)})",
    ]
    if not pending:
        lines.append(" └ 미확정  없음")
    elif len(pending) == 1:
        _, value, when = pending[0]
        lines.append(f" └ 미확정  {_signed(value)}  {when}")
    else:
        lines.append(f" └ 미확정  {_signed(sum(value for _, value, _ in pending))}")
        lines += [f"     {name} {_signed(value)}  {when}" for name, value, when in pending]
    return lines


def _ledger_warnings(snapshot: WalletSnapshot) -> list[str]:
    lines: list[str] = []
    if snapshot.unpriced_positions:
        lines.append(
            f"⚠️ 지금 가격이 없는 스토캐스틱 팔 포지션 {snapshot.unpriced_positions}건"
            " — 평가손익에서 빠짐"
        )
    if snapshot.legacy_rows:
        lines.append(f"⚠️ 달러 손익이 없는 옛 장부 행 {snapshot.legacy_rows}건 — 확정에서 빠짐")
    return lines


def _trend_side(snapshot: WalletSnapshot) -> str:
    """보유가 한 방향뿐이면 `롱 ` / `숏 `, 섞였거나 없으면 빈 문자열."""
    sides = {_side(line.qty) for line in snapshot.engine_c if line.qty != 0.0}
    return f"{sides.pop()} " if len(sides) == 1 else ""


def _change_lines(change: WalletChange, *, now_ms: int, trend_side: str) -> list[str]:
    """지난 정산 이후 총자산 변화(평가 포함) + 0이 아닌 내역만 — 하루 요약과 「/잔고」 공용."""
    since = "시작" if change.since_ms is None else _when(change.since_ms, now_ms=now_ms)
    marked = change.with_marks
    if marked is None:
        head = f"📈 {since} 이후  확정 {_signed(change.confirmed)} · 추세추종은 지금 가격 없음"
    else:
        head = f"📈 {since} 이후  {_signed(marked)} ({_pct(marked, change.before_equity)})"
    pieces: list[tuple[str, float]] = []
    if _shows(change.arm_realized):
        pieces.append(("스토캐스틱 팔 청산 손익", change.arm_realized))
    parts = [
        f"{name} {_signed(value)}"
        for name, value in (
            ("가격", change.engine_c_settled),
            ("펀딩", change.engine_c_funding),
            ("비용", change.engine_c_cost),
        )
        if _shows(value)
    ]
    if parts:
        pieces.append(("추세추종 정산", change.engine_c_net))
    if _shows(change.arm_unrealized_change):
        pieces.append(("스토캐스틱 팔 평가손익 변화", change.arm_unrealized_change))
    unsettled = change.engine_c_unsettled
    if unsettled is not None and _shows(unsettled):
        kind = "평가이익" if unsettled > 0 else "평가손실"
        pieces.append((f"추세추종 {trend_side}{kind}", unsettled))
    odd = abs(change.residual) >= RESIDUAL_DISPLAY_EPS
    if len(pieces) == 1 and not odd and not parts and marked is not None:
        return [head, f" 전부 {pieces[0][0]}"]
    lines = [head]
    for name, value in pieces:
        detail = f" ({' · '.join(parts)})" if name == "추세추종 정산" else ""
        lines.append(f" · {name} {_signed(value)}{detail}")
    if odd:
        lines.append(
            f" · ⚠️ 장부로 설명 안 되는 몫 {_signed(change.residual)}"
            " (평가 시각 경계의 청산 또는 지갑·장부 불일치)"
        )
    if len(lines) == 1 and marked is not None:
        lines.append(" 변화 없음")
    return lines


def _position_lines(snapshot: WalletSnapshot, *, live_engine_c: bool) -> list[str]:
    lines = ["📌 들고 있는 것"]
    held = [line for line in snapshot.engine_c if line.qty != 0.0]
    for line in held:
        text = f" · {_short(line.asset)} {_side(line.qty)}  {_usd(abs(line.notional))}"
        if live_engine_c:
            unsettled = line.unsettled
            text += f" → {'지금 가격 없음' if unsettled is None else _signed(unsettled)}"
        lines.append(text)
    if snapshot.engine_c and not held:
        lines.append(" · 추세추종: 없음")
    if not snapshot.arm_positions:
        lines.append(" · 스토캐스틱 팔: 없음")
        return lines
    lines.append(f" · 스토캐스틱 팔: {len(snapshot.arm_positions)}건")
    for p in snapshot.arm_positions:
        lines += _arm_position_lines(p)
    return lines


def _arm_position_lines(p: ArmPositionLine) -> list[str]:
    side = "롱" if p.direction is OrderBlockDirection.BULLISH else "숏"
    value = p.unrealized
    tail = "지금 가격 없음" if value is None else _signed(value)
    loss = p.stop_loss_amount
    if p.stop_price is None or loss is None:
        stop = "손절 없음"
    else:
        stop = f"손절 {_price(p.stop_price)} (닿으면 약 {_signed(-loss)})"
    target = "익절 없음" if p.take_profit_price is None else f"익절 {_price(p.take_profit_price)}"
    return [
        f"   {_short(p.symbol)} {_tf(p.timeframe)} {side}  {_usd(p.notional)} → {tail}",
        f"     진입 {_price(p.entry_price)} · {stop} · {target}",
    ]


def _screen(*blocks: list[str]) -> str:
    """덩어리 사이를 한 줄씩 띄운다(빈 덩어리는 뺀다)."""
    return "\n\n".join("\n".join(block) for block in blocks if block)


def format_daily_wallet_summary(
    snapshot: WalletSnapshot, *, mark: EquityMark, change: WalletChange
) -> str:
    """하루 1회 「💰 지갑 요약」 — 추세추종 리밸런싱 직후. 「/잔고」와 같은 모양 · 평문.

    총자산은 방금 남긴 장부 값(`mark.equity`)을 그대로 찍는다. 확정은 장부 행 합(대시보드 「지갑
    잔고」와 같은 공식)이고, 지갑과 어긋나면 그 사실을 따로 찍는다. 추세추종은 방금 정산해 미확정이
    없다.
    """
    pending = [("스토캐스틱 팔", mark.unrealized, _ARM_SETTLES)] if snapshot.arm_positions else []
    top = _total_lines(
        total=mark.equity,
        confirmed=snapshot.realized,
        initial=snapshot.initial_equity,
        pending=pending,
    )
    gap = mark.realized - snapshot.realized
    if abs(gap) >= RESIDUAL_DISPLAY_EPS:
        top.append(f"⚠️ 지갑 자본과 장부 합이 {_signed(gap)} 어긋남")
    return _screen(
        [f"💰 지갑 요약 · {format_kst_short(mark.mark_ms)}"],
        top + _ledger_warnings(snapshot),
        _cumulative_lines(snapshot),
        _change_lines(change, now_ms=mark.mark_ms, trend_side=_trend_side(snapshot)),
        _position_lines(snapshot, live_engine_c=False),
    )


def format_balance_reply(snapshot: WalletSnapshot, *, change: WalletChange | None) -> str:
    """「/잔고」 답 — 그 시각 기준 · 평문(WAN-467 §3 화면).

    총자산 = 확정(실현 잔고) + 미확정(팔 평가손익 + 추세추종 정산 이후 평가손익). 추세추종 몫은
    장부에 없는 값이라 다음 정산(매일 09:00) 때 확정된다. 가격이 없으면 지어내지 않고 뺀 뒤 밝힌다.
    """
    now = snapshot.at_ms
    unsettled = snapshot.engine_c_unsettled
    pending: list[tuple[str, float, str]] = []
    if unsettled is not None and any(line.qty != 0.0 for line in snapshot.engine_c):
        settle_ms = (now // DAY_MS + 1) * DAY_MS  # 다음 00:00 UTC = 09:00 KST.
        when = f"{_when(settle_ms, now_ms=now)} 정산 때 확정"
        pending.append(("추세추종", unsettled, when))
    if snapshot.arm_positions:
        pending.append(("스토캐스틱 팔", snapshot.arm_unrealized, _ARM_SETTLES))
    top = _total_lines(
        total=snapshot.equity + (unsettled or 0.0),
        confirmed=snapshot.realized,
        initial=snapshot.initial_equity,
        pending=pending,
    )
    if unsettled is None:
        top.append("⚠️ 추세추종은 지금 가격이 없어 총자산에 평가손익이 빠짐")
    return _screen(
        [f"💰 지갑 · {format_kst_short(now)}"],
        top + _ledger_warnings(snapshot),
        _cumulative_lines(snapshot),
        []
        if change is None
        else _change_lines(change, now_ms=now, trend_side=_trend_side(snapshot)),
        _position_lines(snapshot, live_engine_c=True),
    )


# -- 진입점 --------------------------------------------------------------------


def build_daily_wallet_summary(
    db_path: str | Path,
    *,
    mark: EquityMark,
    initial_equity: float,
    price_at: PriceAt | None = None,
) -> str:
    """§1 — 방금 남긴 `mark` 기준 하루 요약 문자열(읽기 전용)."""
    snapshot = read_wallet_snapshot(
        db_path, initial_equity=initial_equity, at_ms=mark.mark_ms, price_at=price_at
    )
    previous = read_marks_before(db_path, mark.mark_ms)
    change = wallet_change(db_path, current=mark, previous=previous, initial_equity=initial_equity)
    return format_daily_wallet_summary(snapshot, mark=mark, change=change)


def build_balance_reply(
    db_path: str | Path,
    *,
    initial_equity: float,
    now_ms: int,
    price_at: PriceAt | None = None,
) -> str:
    """§2 — 지금 기준 「/잔고」 답(읽기 전용)."""
    snapshot = read_wallet_snapshot(
        db_path,
        initial_equity=initial_equity,
        at_ms=now_ms,
        price_at=price_at,
        live_engine_c=True,
    )
    last_mark = read_latest_mark(db_path, now_ms)
    change = None
    if last_mark is not None:
        change = wallet_change(
            db_path,
            current=snapshot.as_mark(),
            previous=last_mark,
            initial_equity=initial_equity,
            engine_c_unsettled=snapshot.engine_c_unsettled,
        )
    return format_balance_reply(snapshot, change=change)
