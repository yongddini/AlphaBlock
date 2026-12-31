"""WAN-484 성능 수정 회귀 테스트 — 「빨라지는 것이 숫자를 바꾸면 버그다」.

세 가지를 **동작으로** 고정한다.

1. 체크포인트 시더: 시그널이 최신순(= `cut` 감소)으로 와도 상태가 처음부터 시딩한 것과
   **정확히 같고**, 커밋을 처음부터 다시 돌지 않는다(횟수로 잰다).
2. 존 밖 1분 건너뛰기: `limit_bound`를 내는 공급자와 안 내는 공급자(= 매 스텝 정확히 계산)가
   **같은 결과와 같은 `order_rested`**를 내고, 건너뛰기가 실제로 밴드 계산을 줄인다.
3. 번호 순회: 시작 오프셋이 큰 셋업도 `substeps[start:]`를 순회한 것과 같다(위 2에 포함).
"""

from __future__ import annotations

import random

import pytest

from backtest.substep import SubStep, simulate_zone_limit_trade
from backtest.zone_limit_backtest import (
    _SEED_CHECKPOINT_STRIDE,
    _IntrabarLiveLimit,
    macd_seeder,
    rsi_seeder,
)
from strategy.models import (
    ConfluenceParams,
    DeviationFilterParams,
    OrderBlock,
    OrderBlockDirection,
)
from strategy.realtime_band import RealtimeBand
from strategy.realtime_macd import RealtimeMacd
from strategy.realtime_rsi import RealtimeRsi

# --------------------------------------------------------------------------- #
# 1. 체크포인트 시더
# --------------------------------------------------------------------------- #


def _closes(n: int, seed: int = 7) -> list[float]:
    rng = random.Random(seed)
    price = 100.0
    out = []
    for _ in range(n):
        price *= 1.0 + rng.uniform(-0.02, 0.02)
        out.append(price)
    return out


def test_rsi_seeder_descending_cuts_match_full_reseed_without_restarting() -> None:
    """존 목록이 최신순이라 `cut`이 줄어드는 순서가 정상이다 — 그래도 처음부터 다시 돌지 않는다."""
    n = 5_000
    closes = _closes(n)
    seeder = rsi_seeder(closes, length=14)
    cuts = list(range(n, 0, -37))  # 135개 · 감소 순서(옛 시더는 매번 처음부터 = 약 34만 커밋)
    for cut in cuts:
        assert seeder.seed(cut) == RealtimeRsi.seed_from_closed(closes[:cut], length=14)
    # 앞으로 한 번(n) + 셋업마다 가장 가까운 체크포인트에서 최대 stride-1번.
    assert seeder.commits <= n + len(cuts) * (_SEED_CHECKPOINT_STRIDE - 1)
    old_style = sum(cuts)  # 옛 시더(감소 순서면 매번 처음부터)가 했을 커밋 수
    assert seeder.commits * 5 < old_style


def test_rsi_seeder_mixed_order_and_out_of_range_cuts() -> None:
    closes = _closes(1_000, seed=3)
    seeder = rsi_seeder(closes, length=14)
    for cut in (500, 0, 999, 1, 256, 255, 257, 1_000, 1_500, 600, 512):
        expected = RealtimeRsi.seed_from_closed(closes[: min(cut, len(closes))], length=14)
        assert seeder.seed(cut) == expected


def test_macd_seeder_descending_cuts_match_full_reseed() -> None:
    closes = _closes(3_000, seed=11)
    seeder = macd_seeder(closes)
    for cut in (3_000, 2_999, 1_200, 257, 256, 40, 0, 1_800):
        got, want = seeder.seed(cut), RealtimeMacd.seed_from_closed(closes, end=cut)
        assert (got.fast_ema, got.slow_ema, got.signal_ema, got.closed_hist, got.committed) == (
            want.fast_ema,
            want.slow_ema,
            want.signal_ema,
            want.closed_hist,
            want.committed,
        )


def test_seeder_returns_independent_copies_from_checkpoints() -> None:
    """체크포인트에서 꺼낸 상태를 호출자가 굴려도 체크포인트가 오염되지 않는다."""
    closes = _closes(800, seed=5)
    seeder = rsi_seeder(closes, length=14)
    seeder.seed(800)
    state = seeder.seed(300)  # 체크포인트 256에서 이어 커밋한 사본
    for _ in range(50):
        state.commit(1.0)
    assert seeder.seed(300) == RealtimeRsi.seed_from_closed(closes[:300], length=14)
    assert seeder.seed(256) == RealtimeRsi.seed_from_closed(closes[:256], length=14)


# --------------------------------------------------------------------------- #
# 2. 존 밖 1분 건너뛰기
# --------------------------------------------------------------------------- #


class _CountingLimit(_IntrabarLiveLimit):
    """밴드 계산 횟수를 센다."""

    calls: int = 0

    def _limit_from_sample(self, sample: float) -> float | None:
        self.calls += 1
        return super()._limit_from_sample(sample)


class _NoBoundLimit(_CountingLimit):
    """건너뛰기를 끈 공급자 — 매 스텝 정확히 계산한다(옛 동작)."""

    def limit_bound(self) -> float | None:
        return None


def _provider(
    cls: type[_CountingLimit], *, is_long: bool, offset_bps: float, seed_closes: list[float]
) -> _CountingLimit:
    ob = OrderBlock(
        direction=OrderBlockDirection.BULLISH if is_long else OrderBlockDirection.BEARISH,
        top=100.0,
        bottom=97.0,
        start_time=0,
        confirmed_time=0,
        ob_volume=1.0,
        ob_low_volume=1.0,
        ob_high_volume=1.0,
    )
    filt = DeviationFilterParams(anchor="sma", sma_length=20, width_kind="stdev", width_value=2.0)
    params = ConfluenceParams(
        entry_mode="zone_limit", rsi_mode="realtime", zone_limit_offset_bps=offset_bps
    )
    return cls(
        band=RealtimeBand.seed_from_closed(seed_closes, filt),
        order_block=ob,
        is_long=is_long,
        params=params,
        stop_price=97.0 if is_long else 100.0,
        lines=[],
    )


def _path(rng: random.Random, *, is_long: bool, n: int) -> list[SubStep]:
    """존 근처를 오가는 1분 경로 — 존 밖 분이 많고 가끔 존에 닿는다."""
    price = 104.0 if is_long else 93.0
    steps = []
    for i in range(n):
        price *= 1.0 + rng.uniform(-0.004, 0.004)
        hi = price * (1.0 + rng.uniform(0.0, 0.003))
        lo = price * (1.0 - rng.uniform(0.0, 0.003))
        steps.append(SubStep(time=i * 60_000, high=hi, low=lo, close=price, htf_bar_time=(i // 15)))
    return steps


@pytest.mark.parametrize("is_long", [True, False])
@pytest.mark.parametrize("offset_bps", [0.0, 2.0])
@pytest.mark.parametrize("penetration_bps", [0.0, 5.0])
def test_limit_bound_skip_is_bit_identical(
    is_long: bool, offset_bps: float, penetration_bps: float
) -> None:
    rng = random.Random(484 + int(is_long) + int(offset_bps) * 10 + int(penetration_bps) * 100)
    skipped_any = False
    for trial in range(60):
        steps = _path(rng, is_long=is_long, n=900)
        start = rng.randrange(0, 400)
        seed_closes = [s.close for s in steps[:19]]
        outs = []
        providers: list[_CountingLimit] = []
        for cls in (_CountingLimit, _NoBoundLimit):
            prov = _provider(cls, is_long=is_long, offset_bps=offset_bps, seed_closes=seed_closes)
            out = simulate_zone_limit_trade(
                direction=prov.order_block.direction,
                live_limit=prov,
                stop_price=prov.stop_price,
                substeps=steps,
                start=start,
                rsi_state=RealtimeRsi(length=14),
                rsi_oversold=30.0,
                rsi_overbought=70.0,
                take_profit_price=None,
                limit_valid_bars=24 if trial % 2 else None,
                invalidation_time=None,
                rsi_gate_mode="unconditional",
                penetration_bps=penetration_bps,
            )
            outs.append(out)
            providers.append(prov)
        assert repr(outs[0]) == repr(outs[1])
        assert outs[0].order_rested == outs[1].order_rested
        assert providers[0].calls <= providers[1].calls
        skipped_any = skipped_any or providers[0].calls < providers[1].calls
    assert skipped_any, "건너뛰기가 한 번도 일어나지 않았다 — 테스트가 아무것도 재지 않았다"


def test_causal_band_never_skips() -> None:
    """인과 모드는 `limit_price`가 지연선을 굴리므로 건너뛰면 안 된다 — 한계를 내지 않는다."""
    prov = _provider(_CountingLimit, is_long=True, offset_bps=2.0, seed_closes=[100.0] * 19)
    prov.causal = True
    assert prov.limit_bound() is None


# --------------------------------------------------------------------------- #
# 4. `canon`의 차가운 구간 생략
# --------------------------------------------------------------------------- #


def test_canon_payload_gets_empty_cold_funding_only_when_missing() -> None:
    """차가운 구간을 안 돌린 payload도 배치가 is/oos 펀딩을 읽을 수 있어야 한다."""
    from backtest.wan169_leverage_book import CellPayload
    from live.arm_gate import _with_empty_cold_funding

    bare = CellPayload(
        symbol="BTC/USDT:USDT",
        timeframe="1h",
        boundary_ms=0,
        candidates={"full": ()},
        funding={"full": ()},
        rows=(),
    )
    filled = _with_empty_cold_funding(bare)
    assert filled.funding == {"full": (), "is": (), "oos": ()}
    assert filled.candidates == bare.candidates
    full = _with_empty_cold_funding(filled)
    assert full is filled  # 이미 있으면 건드리지 않는다
