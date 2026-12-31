"""월별 수익률 — 텔레그램 「/월별」 (WAN-467 §2 · 읽기 전용).

새 계산을 만들지 않는다. 한 달 = 두 평가 시점 사이의 총자산 변화이고, 엔진별 몫은 하루 요약 ·
「/잔고」가 쓰는 `paper.wallet_summary.wallet_change`가 그대로 쪼갠다. 그래서 달마다의 변화를 전부
더하면 「/잔고」의 총자산 − 초기 자본이고, 엔진별 몫의 합은 합계와 같다(테스트가 고정).

* **한 달의 경계 = 매달 1일 00:00 UTC(= 09:00 KST) 정산.** 총자산 기록(`paper_equity_marks`)이
  남는 시각이라 경계에 어림이 없다. 그 시각 기록이 없으면(러너가 멈춰 있던 날) 직전 기록까지로
  자르고 화면에 날짜를 적는다.
* **엔진별 몫 ÷ 월초 총자산.** 팔은 청산 손익 + 평가손익 변화, 추세추종은 정산 손익이다. 청산
  손익만 쓰면 달을 넘겨 들고 있는 포지션만큼 합계와 어긋난다.
* **이번 달**은 지금까지다 — 추세추종의 정산 이후 평가손익까지 넣어 「/잔고」의 총자산과 맞춘다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from common.timefmt import format_kst_short
from paper.tsmom_ledger import EquityMark
from paper.wallet_summary import (
    ANNUALIZE_MIN_DAYS,
    RESIDUAL_DISPLAY_EPS,
    PriceAt,
    WalletSnapshot,
    _pct,
    _screen,
    _signed,
    annualized_line,
    read_latest_mark,
    read_wallet_snapshot,
    wallet_change,
)
from strategy.tsmom import DAY_MS

#: 한 통에 보이는 달 수(최근부터) — 텔레그램 메시지 길이 안에 넉넉히 든다.
MAX_MONTHS = 12


@dataclass(frozen=True)
class MonthReturn:
    """한 달의 총자산 변화와 엔진별 몫(달러)."""

    start_ms: int
    """그달 1일 00:00 UTC."""
    since_ms: int
    """실제로 잰 구간의 시작(첫 달은 장부 첫 기록)."""
    until_ms: int
    ongoing: bool
    """이번 달(지금까지)인가."""
    before_equity: float
    after_equity: float
    arm: float
    trend: float
    residual: float
    """장부 행으로 설명되지 않는 몫(정상 0)."""

    @property
    def total(self) -> float:
        return self.after_equity - self.before_equity


def _month_start(ms: int) -> int:
    t = datetime.fromtimestamp(ms / 1000, tz=UTC)
    return int(datetime(t.year, t.month, 1, tzinfo=UTC).timestamp() * 1000)


def _next_month(start_ms: int) -> int:
    return _month_start(start_ms + 32 * DAY_MS)


def monthly_returns(db_path: str | Path, snapshot: WalletSnapshot) -> list[MonthReturn]:
    """시작한 달부터 이번 달까지(오래된 달이 먼저). 장부가 비었으면 빈 목록."""
    if snapshot.started_ms is None:
        return []
    out: list[MonthReturn] = []
    previous: EquityMark | None = None
    start = _month_start(snapshot.started_ms)
    while start <= snapshot.at_ms:
        end = _next_month(start)
        ongoing = end > snapshot.at_ms
        unsettled = 0.0
        current: EquityMark | None
        if ongoing:
            current, unsettled = snapshot.as_mark(), snapshot.engine_c_unsettled or 0.0
        else:
            current = read_latest_mark(db_path, end)
        month, start = start, end
        since = snapshot.started_ms if previous is None else previous.mark_ms
        if current is None or current.mark_ms <= since:
            continue  # 그달에 남은 기록이 없다 — 다음 달 구간이 그만큼 길어지고 날짜로 보인다.
        change = wallet_change(
            db_path,
            current=current,
            previous=previous,
            initial_equity=snapshot.initial_equity,
            engine_c_unsettled=unsettled,
        )
        out.append(
            MonthReturn(
                start_ms=month,
                since_ms=since,
                until_ms=current.mark_ms,
                ongoing=ongoing,
                before_equity=change.before_equity,
                after_equity=change.after_equity + unsettled,
                arm=change.arm_realized + change.arm_unrealized_change,
                trend=change.engine_c_net + unsettled,
                residual=change.residual,
            )
        )
        previous = current
    return out


def _month_lines(row: MonthReturn) -> list[str]:
    month = datetime.fromtimestamp(row.start_ms / 1000, tz=UTC)
    notes = []
    if row.since_ms != row.start_ms:
        notes.append(f"{format_kst_short(row.since_ms)}부터")
    if row.ongoing:
        notes.append("지금까지")
    elif row.until_ms != _next_month(row.start_ms):
        notes.append(f"{format_kst_short(row.until_ms)}까지")
    note = f" ({' '.join(notes)})" if notes else ""
    base = row.before_equity
    lines = [
        f"{month.year}년 {month.month}월{note}  {_pct(row.total, base)} ({_signed(row.total)})",
        f" · 스토캐스틱 팔 {_pct(row.arm, base)} · 추세추종 {_pct(row.trend, base)}",
    ]
    if abs(row.residual) >= RESIDUAL_DISPLAY_EPS:
        lines.append(f" · ⚠️ 장부로 설명 안 되는 몫 {_signed(row.residual)}")
    return lines


def format_monthly_reply(snapshot: WalletSnapshot, rows: list[MonthReturn]) -> str:
    """「/월별」 답 — 최근 달이 위. 평문."""
    head = [f"🗓 월별 수익률 · {format_kst_short(snapshot.at_ms)}"]
    days = snapshot.elapsed_days
    if not rows or days is None or snapshot.started_ms is None:
        return _screen(head, ["아직 기록이 없어요."])
    if snapshot.engine_c_unsettled is None:
        head.append("⚠️ 추세추종은 지금 가격이 없어 이번 달에 평가손익이 빠짐")
    if snapshot.unpriced_positions:
        head.append(
            f"⚠️ 지금 가격이 없는 스토캐스틱 팔 포지션 {snapshot.unpriced_positions}건"
            " — 평가손익에서 빠짐"
        )
    initial = snapshot.initial_equity
    gain = sum(row.total for row in rows)
    whole = [
        f"시작 이후 {days}일  {_pct(gain, initial)} ({_signed(gain)})",
        f" · 스토캐스틱 팔 {_pct(snapshot.arm_gain, initial)}"
        f" · 추세추종 {_pct(snapshot.trend_gain, initial)}",
    ]
    yearly = annualized_line(snapshot)
    if yearly is None:
        ready = format_kst_short(snapshot.started_ms + ANNUALIZE_MIN_DAYS * DAY_MS).split(" ")[0]
        yearly = f"연수익률은 {ANNUALIZE_MIN_DAYS}일이 지나면 나와요 ({ready}부터)"
    whole.append(f" · {yearly}")
    shown = rows[-MAX_MONTHS:]
    foot = ["한 달은 1일 09:00 정산부터 다음 달 1일 09:00 정산까지예요."]
    if len(shown) < len(rows):
        foot.append(f"최근 {MAX_MONTHS}달만 보여요.")
    return _screen(head, *(_month_lines(row) for row in reversed(shown)), whole, foot)


def build_monthly_reply(
    db_path: str | Path,
    *,
    initial_equity: float,
    now_ms: int,
    price_at: PriceAt | None = None,
) -> str:
    """지금 기준 「/월별」 답(읽기 전용)."""
    snapshot = read_wallet_snapshot(
        db_path,
        initial_equity=initial_equity,
        at_ms=now_ms,
        price_at=price_at,
        live_engine_c=True,
    )
    return format_monthly_reply(snapshot, monthly_returns(db_path, snapshot))
