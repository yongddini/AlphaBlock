"""존-지정가 + 실시간 RSI(B안) 백테스트 파이프라인 (WAN-41).

`backtest.substep`(1분봉 서브스텝 시뮬레이터)과 `strategy.realtime_rsi`(봉내 실시간
RSI)를 오더블록 탐지(`strategy.order_blocks`)에 **배선**해, `entry_mode=zone_limit`
+ `rsi_mode=realtime` 진입이 실제로 동작하는 end-to-end 백테스트를 제공한다. A안
(종가/확정봉, `backtest.sweep.evaluate` → `BacktestEngine`)과 **같은 공용 비용 모델**
(`common.costs.CostModel`)·리스크 사이징을 쓴다. 다만 B안은 **지정가(메이커) 진입**
이라 진입에 슬리피지가 붙지 않고 메이커 수수료가 적용되는 반면, A안은 시장가(테이커)
진입이라 테이커 수수료+슬리피지가 붙는다 — 이 비대칭이 A vs B 비교(`backtest.ab_run`)
를 실제 체결 비용에 맞게 공정하게 만든다(WAN-37).

## 파이프라인

1. 상위TF OHLCV로 오더블록을 탐지한다(A안과 동일 탐지기·동일 오더블록 재사용 가능).
2. 활성(비-breaker) 오더블록 각각에 대해 존 근단(`ConfluenceParams.zone_limit_price`)에
   지정가를 예약한다. 손절 참조가는 존 원단(무효화 경계, 롱=존 하단·숏=존 상단).
   익절 목표는 탭 봉에서 진입가 너머 **가장 가까운 EMA/VWMA 선**(스냅샷)으로 둔다
   (`use_line_take_profit`).
3. 그 오더블록의 탭 봉부터 **1분봉 서브스텝**(`build_substeps`)으로 봉 내부를
   재구성하고, 직전까지 확정봉 종가로 시딩한 `RealtimeRsi`를 실어
   `simulate_zone_limit_trade`로 지정가 대기 → (실시간 RSI 조건 충족 시) 체결 →
   청산(같은 스텝 관통 손절 포함)을 1분 해상도로 시뮬레이션한다.
4. 체결·청산된 셋업을 A안과 동일한 비용 모델로 `Trade`로 변환하고, **동시 1포지션**
   제약(WAN-23) 아래 시간순으로 배치해 `BacktestResult`를 만든다.
   `run_zone_limit_portfolio_backtest`로 들어오면 이 4단계만 동시 다중 포지션 회계
   (`backtest.portfolio`, WAN-103)로 바뀐다 — 1~3단계(셋업·체결 판정)는 같으므로 두
   실행의 차이는 **오직 포지션 제약**이다. 기본 진입점은 여전히 동시 1포지션이다.

## 1분봉이 없는 구간

1분봉이 커버하지 않는 상위TF 봉의 셋업은 서브스텝이 비어 `NO_TOUCH`로 평가에서
제외된다(이슈 WAN-41의 "1분봉이 없는 구간은 평가에서 제외" 폴백). 따라서 B안 결과는
1분봉이 존재하는 기간으로 자연히 한정된다.
"""

from __future__ import annotations

import bisect
import copy
import logging
import math
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

import pandas as pd

from backtest.metrics import build_metrics
from backtest.models import (
    BacktestConfig,
    BacktestResult,
    EquityPoint,
    ExitReason,
    PositionSide,
    Trade,
    TradeFill,
)
from backtest.multi_tf_overlap import (
    MultiTfOverlapParams,
    ZoneProvider,
    find_refinement,
)
from backtest.portfolio import PortfolioParams, PortfolioStats, sequence_portfolio
from backtest.substep import (
    HoldPathProbe,
    PartialExit,
    SubStep,
    ZoneLimitStatus,
    build_substeps,
    simulate_zone_limit_trade,
)
from backtest.sweep import bars_per_year, default_backtest_config, timeframe_to_ms
from common.costs import Liquidity
from data.funding import Direction, cumulative_funding_cost, funding_coverage
from data.models import FundingRate
from execution.sizing import position_size
from strategy.confluence import ConfluenceStrategy, entry_candidate_signals
from strategy.indicators import atr, emas, vwma
from strategy.models import (
    ConfluenceParams,
    InvalidationCancel,
    OrderBlock,
    OrderBlockDirection,
    OrderBlockParams,
    OrderBlockResult,
    RsiGateMode,
    SignalExitReason,
    deviation_entry_price,
)
from strategy.order_blocks import OrderBlockDetector
from strategy.realtime_band import RealtimeBand
from strategy.realtime_macd import (
    DEFAULT_MACD_PARAMS,
    MacdColor,
    MacdParams,
    RealtimeMacd,
    macd_color,
)
from strategy.realtime_rsi import RealtimeRsi

logger = logging.getLogger(__name__)

_HTF_COLUMNS = ("open_time", "open", "high", "low", "close", "volume")

#: 서브스텝 청산 사유 → 백테스트 청산 사유.
_EXIT_REASON: dict[SignalExitReason, ExitReason] = {
    SignalExitReason.STOP_LOSS: ExitReason.STOP_LOSS,
    SignalExitReason.TAKE_PROFIT: ExitReason.TAKE_PROFIT,
}


def is_same_step_take_profit(entry_time: int, exit_time: int, reason: ExitReason) -> bool:
    """진입과 익절이 **같은 1분 스텝**인가 (WAN-336의 단일 정의).

    후보 층(`_Candidate.same_step_take_profit`)과 북 거래 층(`Trade`)이 같은 술어를 써야
    두 표가 같은 것을 센다 — 두 곳에 따로 쓰면 「같은 이름 다른 정의」로 갈라진다
    (WAN-91/95/112/123/159가 반복해 경계한 자리).
    """
    return reason is ExitReason.TAKE_PROFIT and exit_time == entry_time


@dataclass(frozen=True)
class _Candidate:
    """체결·청산이 확정된 한 셋업(비용 미반영 원가 정보)."""

    side: PositionSide
    entry_time: int
    entry_price: float
    exit_time: int
    exit_price: float
    reason: ExitReason
    stop_price: float
    """리스크 사이징의 손절 참조가(존 원단, 무효화 경계)."""
    take_profit_price: float | None = None
    """이 셋업에 적용된 익절 목표가(WAN-346, 순수 관측 — 시뮬레이터가 낸 값 그대로).

    체결·청산·손익 어디에도 쓰이지 않는다. 북 거래별 CSV(WAN-346 §0)가 「익절가」 열을
    지어내지 않게 하려고 싣는다 — 손절가는 `stop_price`가 이미 그렇게 하고 있었다."""
    entry_liquidity: Liquidity = Liquidity.MAKER
    """이 후보의 **진입** 체결 유동성 (WAN-386 §0).

    B안 채택 진입은 존 근단에 지정가를 걸어 두고 가격이 내려오면 체결이라 **메이커**
    (슬리피지 0 · 2bp)이고, 그것이 기본값이라 예전 CSV가 비트 재현된다. 확인 진입 팔
    (WAN-383/386)은 가격이 **올라갈 때** 발동하는 트리거라 지정가로 걸면 즉시 시장가로
    체결된다 — 주문 종류가 물리적으로 다르므로 **테이커**(4bp + 슬리피지 5bp)를 문다.

    🚨 이 필드가 없으면 확인 팔이 「메이커 라벨로 테이커 매매」를 하게 된다 — 이 이슈가
    지는 가장 흔한 방식이 「비용을 실제보다 싸게 잡는 것」이다(WAN-370). 청산 쪽 분기는
    `cfg.exit_liquidity(reason)`가 이미 한 곳에서 하고 있고, 이것이 그 진입 판이다."""
    is_reentry: bool = False
    """이 후보가 「익절 후 존 내 재진입」인지(WAN-346 · 라벨 전용).

    재진입 후보는 별도 경로(`wan228_reentry_census.reentry_candidates`)에서 만들어져
    `_segment_cells`가 base 재탭 후보와 **합쳐** 북에 넣는데(WAN-273 채택), 합쳐진 뒤에는
    둘을 되가를 방법이 없었다. 순수 라벨이라 체결·청산·손익·후보 집합 어디에도 안 쓰이고,
    기본 `False`라 예전과 비트 단위로 같다(라이브 장부 `live_limit_orders.origin`의 백테 판)."""
    penetration: bool = False
    """진입과 손절이 **같은 1분 스텝**에서 일어났는지(관통). 낙관 편향 감사용(WAN-46).

    참이면 가격이 존 근단을 지나 손절선까지 관통한 봉에서 체결됐다는 뜻으로, "좋은
    진입가만 챙기고 손실은 피한" 결과가 아님을 드러낸다.
    """
    same_step_take_profit: bool = False
    """진입과 **익절**이 같은 1분 스텝에서 일어났는지 (WAN-336 · 위 `penetration`의 거울).

    참이면 그 1분 안에서 **저가가 먼저(체결) · 고가가 나중(익절)** 이었다고 가정한 거래다 —
    1분봉은 봉 안의 순서를 모르므로 이건 측정이 아니라 **가정**이고, 방향은 낙관이다.
    손절 쪽은 `stop_before_tp`(동시 도달 시 손절 우선)가 반대 방향으로 눌러 두는데 익절
    쪽에는 그 장치가 없다 — 그래서 이 카운터가 필요하다.

    **순수 관측이다** — 체결·청산·손익 어디에도 쓰이지 않고, 값을 세는 것만으로는 어떤
    기존 수치도 움직이지 않는다(WAN-90 `mfe_r` · WAN-276 `exit_extreme`과 같은 부류).
    반사실의 크기는 옵트인 팔 `no_same_step_tp`(WAN-336 §2)가 잰다.
    """
    entry_after_invalidation: bool = False
    """체결이 **존 무효화 봉 안에서** 일어났는지 (WAN-364 · 순수 관측).

    참이면 옛 팔(`invalidation_cancel="bar_open"`)에서는 **존재할 수 없는 거래**다 —
    그쪽은 그 봉의 시작부터 주문을 취소된 것으로 보기 때문이다. 채택 팔
    (`"bar_close"`, WAN-365)에서 되살아난 거래가 정확히 이 집합이고, 그래서 「이 룩어헤드가
    무엇을 지웠나」를 거래 단위로 귀속할 수 있다.

    **순수 관측이다** — 체결·청산·손익 어디에도 쓰이지 않는다(WAN-90 `mfe_r` ·
    WAN-336 `same_step_take_profit`과 같은 부류). 옛 팔에서는 정의상 항상 거짓이라
    옛 CSV가 비트 단위로 재현된다."""

    order_block: OrderBlock | None = None
    """이 셋업의 근거 오더블록(WAN-77). 체결·청산 로직에는 쓰이지 않고, 사후 분석
    (예: `ob_volume` 기반 성과 분해)이 거래를 원본 존에 조인할 때만 참조한다."""
    tap_index: int = 0
    """이 셋업의 탭 순번(`OrderBlockSignal.tap_index` 그대로, WAN-83). 진단 전용."""
    zone_key: frozenset[int] | None = None
    """이 셋업이 속한 존의 안정적 식별자(`OrderBlockSignal.zone_key` 그대로, WAN-83).
    포지션 충돌로 스킵된 첫 탭이 같은 존에서 재탭됐는지 사후에 그룹핑할 때 쓴다.
    진단 전용이며 체결·청산 로직에는 쓰이지 않는다."""
    zone_width_atr: float | None = None
    """이 셋업의 존폭 ÷ ATR14 — **엔진이 존폭 필터에 실제로 쓰는 그 값**(WAN-376, 순수 관측).

    `observe_zone_width_atr=True`일 때만 채워지고 그 밖에는 항상 `None`이라 예전 CSV가
    비트 단위로 재현된다. 필터가 켜져 있든 꺼져 있든 **같은 산식**이다:
    `(seed_ob.top − seed_ob.bottom) ÷ ATR14[pos−1]`(탭 봉 **직전 확정봉** — 탭 봉 자신의
    ATR은 그 봉 종가를 알아야 나오므로 룩어헤드다). 판정 불가(워밍업 NaN·비양수 ATR)는
    `None`이고, 그 부류를 엔진은 **기각**하므로(WAN-158) 후처리 컷도 `None`을 버려야
    같은 집합이 된다.

    🚨 **밖에서 ATR을 다시 계산하지 말라고 있는 필드다** — 사본을 만들면 엔진과 갈라진다
    (WAN-77의 사본이 실제로 그렇게 갈라졌다). 체결·청산·손익 어디에도 쓰이지 않는 순수
    관측이다(WAN-90 `mfe_r` · WAN-276 `exit_extreme` · WAN-328 `path_fill_price`와 같은 부류)."""
    macd_hist: float | None = None
    """체결 순간의 **봉내 라이브** MACD 히스토그램 (WAN-372, `observe_macd` 옵트인 · 순수 관측).

    `ZoneLimitOutcome.macd_hist` 그대로다 — 안 켜면 항상 `None`이라 예전 CSV가 비트 재현되고,
    켜도 후보·체결·손익이 하나도 안 움직인다(WAN-90 `mfe_r` · WAN-376 `zone_width_atr`와 같은
    부류). 색은 `macd_hist_prev`와 함께 `strategy.realtime_macd.macd_color`가 낸다."""
    macd_hist_prev: float | None = None
    """직전 **확정봉**의 MACD 히스토그램(`hist[1]`) (WAN-372). 위와 한 쌍이다."""
    confirmation: ConfirmationProbe | None = None
    """확인 진입 트리거 관측 (WAN-383 §0, `observe_confirmation` 옵트인 · 순수 관측).

    체결된 셋업에만 값이 있고, 안 켜면 항상 `None`이라 예전 CSV가 비트 재현된다. 켜도
    후보·체결·손익이 하나도 안 움직인다(`zone_width_atr` WAN-376과 같은 부류)."""
    trigger_time: int = 0
    """이 셋업의 탭이 발생한 상위TF 봉 시각(`OrderBlockSignal.trigger_time` 그대로).

    `SetupDiagnostic.trigger_time`과 같은 값이라, 거래를 그 셋업의 진단 레코드에 **정확히**
    조인하는 키다(WAN-104). `entry_time`은 탭 봉 *내부*의 체결 시각이라 이 값과 다르고,
    `(zone_key, tap_index)`는 유일하지 않다 — 병합 존은 새로 편입된 구성 존이 같은
    클러스터 안에서 다시 `tap_index=0`을 받을 수 있기 때문이다(WAN-81 §5). 진단 전용이며
    체결·청산 로직에는 쓰이지 않는다."""
    mfe_r: float | None = None
    """보유 구간의 최대유리이탈(MFE), R 단위(WAN-90). 시뮬레이터가 낸 값 그대로 싣는다."""
    hold_path: HoldPathProbe | None = None
    """보유 구간 경로 관측 (WAN-375, `observe_hold_path` 옵트인 · 순수 관측).

    `ZoneLimitOutcome.hold_path` 그대로다 — 안 켜면 항상 `None`이라 예전 CSV가 비트 재현되고,
    켜도 후보·체결·손익이 하나도 안 움직인다(`mfe_r` WAN-90 · `zone_width_atr` WAN-376과 같은
    부류). ⚠️ 재진입 후보 경로(`wan228_reentry_census`)에는 배선하지 않았다 — 이 관측을 쓰는
    측정(WAN-375)은 **익절을 끈** 실행이라 재진입(익절 후 재무장)이 정의상 생기지 않는다."""
    mae_r: float | None = None
    """보유 구간의 최대불리이탈(MAE), R 단위(WAN-90). 시뮬레이터가 낸 값 그대로 싣는다."""
    exit_at_breakeven: bool = False
    """손절 청산이 **본절 스탑**에서 났는지 (WAN-323) — 참이면 존은 아직 살아 있다.

    재진입 배선(WAN-228/273)이 「익절이면 재무장」으로 갈라지는데, 본절 청산은 사유가
    `STOP_LOSS`라 그대로 두면 **무효화되지도 않은 존이 죽는다**. 그 게이트가 이 값을 함께
    본다. 래더를 안 켜면 항상 거짓이라 기존 재진입 CSV가 비트 재현된다."""
    partial_exits: tuple[PartialExit, ...] = ()
    """부분 청산 체결들 (WAN-323 반익절 래더, 옵트인). 래더를 안 켜면 항상 비어 있다.

    시뮬레이터가 낸 값 그대로다. `exit_price`/`reason`은 **잔량**의 최종 청산이고,
    `_to_trade`가 진입 수량 × 각 `fraction`으로 수량·수수료·펀딩을 환산한다."""
    exit_extreme: float | None = None
    """손절 청산 봉의 불리 극값(롱=저가, 숏=고가) (WAN-276). 손절 청산일 때만 값이 있다.

    시장가 손절 슬리피지 α를 후보 재시뮬 없이 사후 변환으로 얹을 수 있게 하는 순수
    관측값이다(`backtest.wan276_stop_gap_fill.apply_stop_slippage`). 있어도 손익·체결에는
    영향이 없어 후보 생성은 예전과 비트 단위로 같다."""
    refinement_tf: str | None = None
    """겹침을 찾은 하위TF(WAN-126 캐스케이드가 멈춘 칸). 겹침 미적용(`A`·overlap=None)이면
    None. 바닥 TF별 성과 분해(어느 TF에서 찾은 겹침이 좋은가)를 위한 진단 전용 필드다."""
    adv_usd: float | None = None
    """탭 시점의 평균 일 달러거래량(ADV, USD, WAN-244 유동성 한도). 탭 봉 **직전까지 완료된**
    일자들에서만 잰 룩어헤드-안전 값이다. `cfg.risk_sizing.max_notional_adv_fraction`이
    설정됐을 때만 `build_zone_limit_candidates`가 채우고, 그때 `_to_trade`가 이 값을
    `position_size(adv_usd=...)`로 넘겨 포지션 명목을 시장 용량에 맞춰 clamp한다. 상한이
    꺼져 있으면(기본) `None`이라 사이징이 이 값을 무시한다 — 순수 메타데이터라 체결·청산
    로직에는 쓰이지 않고, 있어도 없어도 거래는 비트 단위로 같다(상한이 꺼진 한)."""


@dataclass(frozen=True)
class ZoneLimitStats:
    """B안 파이프라인 실행 진단 통계 (WAN-46 낙관 편향 감사·지정가 체결률).

    `eligible`는 탭 봉이 1분봉으로 커버돼 실제 시뮬레이션에 들어간 활성 오더블록
    셋업 수, `filled`는 그중 지정가가 체결된 수다. `penetrations`는 체결된 셋업 중
    같은 스텝에서 손절까지 간(관통) 수로, 단일 포지션 시퀀싱으로 최종 거래에서
    빠진 것도 포함한 원(raw) 감사 수치다. `same_step_take_profits`(WAN-336)는 그 **거울**로,
    진입과 **익절**이 같은 1분 스텝인 수다 — 두 카운터가 나란히 있어야 「같은 분 청산」의
    낙관·보수 양쪽이 한 표에서 읽힌다.
    """

    eligible: int = 0
    filled: int = 0
    penetrations: int = 0
    same_step_take_profits: int = 0
    """진입과 익절이 **같은 1분 스텝**인 체결 수 (WAN-336). `penetrations`의 거울이고
    같은 원(raw) 규약이다(시퀀싱으로 최종 거래에서 빠진 것도 포함).

    ⚠️ 「그만큼이 부풀려진 수익」이라는 뜻이 **아니다** — 순서가 반대였다면 그 거래는 손실이
    아니라 **더 오래 보유**이고 결과는 미지다. 이 열은 **노출된 표본의 크기**이지 손익 보정이
    아니다(크기는 옵트인 팔 `no_same_step_tp`가 잰다)."""
    dropped: int = 0
    """`fill_dropout_rate`(WAN-96)로 탈락시킨 체결 건수. 기본 실행에서는 항상 0이다.

    `filled`에는 포함되지 않는다 — `filled`는 보수화를 **적용한 뒤** 실제로 거래가 된
    셋업 수이므로, `fill_rate`가 곧 보수화된 체결률이다.
    """

    @property
    def fill_rate(self) -> float | None:
        """지정가 체결률 = filled / eligible. 대상 셋업이 없으면 None."""
        return self.filled / self.eligible if self.eligible else None


@dataclass(frozen=True)
class UnrestedTap:
    """주문이 **한 번도 주문판에 안 걸린** 탭 (WAN-375, `unrested_sink` 옵트인 · 순수 관측).

    봉내 라이브 밴드가 탭부터 만료·무효화까지 줄곧 워밍업이거나 존 전체보다 불리(WAN-75 규칙 3)
    했던 셋업이다. `SetupDiagnostic`은 이 부류를 **일부러 안 담는다**(체결률 분모를 모드 간에
    맞추려고, WAN-119) — 그래서 따로 모은다."""

    trigger_time: int
    tap_index: int
    zone_key: frozenset[int] | None


@dataclass(frozen=True)
class SetupDiagnostic:
    """eligible 셋업 하나의 체결 여부 기록 (WAN-96 체결 편향 진단).

    체결률이 28%라면 **나머지 72%는 어떤 셋업이었나**를 물어야 한다. 체결된 것만 성과가
    좋은 방향으로 골라졌다면 수익률이 통째로 착시이기 때문이다. 이 레코드는 체결/미체결
    양쪽에 동일한 사후 분석(가상 진입가 부여 → 기대 손익)을 적용할 수 있도록 셋업의
    원본 조건을 남긴다. 체결·청산 로직에는 전혀 쓰이지 않는 순수 진단용이다.
    """

    trigger_time: int
    """탭이 발생한 상위TF 봉의 `open_time`(ms)."""
    tap_bar_time: int
    """탭 봉의 상위TF 슬롯 시각(ms). 가상 진입은 이 봉이 마감된 뒤부터 평가한다."""
    tap_close: float
    """탭 봉 종가 = 가상 진입가(= A안이 실제로 지불했을 가격)."""
    side: PositionSide
    limit_price: float | None
    """주문이 걸린 지정가. `band_bar="intrabar_live"`(WAN-119)에서는 밴드가 봉내에
    움직여 **미체결 셋업에 단일 주문 가격이 존재하지 않으므로**, 체결됐으면 실제 체결가,
    아니면 `None`이다. 다른 모드에서는 항상 값이 있다(탭 봉에서 상수로 정해진다)."""
    stop_price: float
    filled: bool
    """보수화를 적용한 뒤 최종적으로 체결됐는지."""
    dropped: bool
    """`fill_dropout_rate`로 탈락했는지(탈락했다면 `filled`는 False)."""
    status: ZoneLimitStatus
    tap_index: int = 0
    """이 셋업의 탭 순번(`OrderBlockSignal.tap_index` 그대로, WAN-83). 진단 전용."""
    zone_key: frozenset[int] | None = None
    """이 셋업이 속한 존의 안정적 식별자(`OrderBlockSignal.zone_key` 그대로, WAN-83).
    진단 전용이며 체결·청산 로직에는 쓰이지 않는다."""
    zone_start_time: int | None = None
    """근거 오더블록이 시작되는(박스 왼쪽 변) 봉의 `open_time`(ms) (`ob.start_time`, WAN-295).

    `zone_confirmed_time`·`tap_index`와 함께 라이브 주문 장부(`live_limit_orders`의 동명
    컬럼)와 **셋업 단위 1:1 조인 키**를 이룬다 — 페이퍼↔백테 대조(`live.setup_compare`)가
    체결 시각(틱 vs 1분봉으로 갈린다)이 아니라 존 정체성으로 짝짓게 한다. 진단 전용이며
    체결·청산 로직에는 쓰이지 않아, 채워도 후보·거래·통계는 비트 단위로 같다."""
    zone_confirmed_time: int | None = None
    """근거 오더블록이 확정된 봉의 `open_time`(ms) (`ob.confirmed_time`, WAN-295).
    `zone_start_time`과 한 쌍의 조인 키다."""
    zone_height: float | None = None
    """근거 오더블록의 높이(`|top − bottom|`, 가격 단위) (WAN-328, 진단 전용).

    진입가는 존 안으로 클램프되고(`deviation_entry_price`) 손절 참조가는 존 무효화
    경계라, **손절폭 ≤ 존 높이**가 항상 성립한다. 즉 `존 높이 / 진입가`는 그 셋업이
    가질 수 있는 손절폭의 **구조적 천장**이다 — 그 천장이 손절폭 가드(0.3%, WAN-79)보다
    낮으면 진입가를 어디에 잡아도 가드에 걸린다. 「존이 얇아서」와 「진입가가 깊어서」를
    가르는 열이다."""
    path_fill_price: float | None = None
    """같은 체결 봉을 틱 추종으로 봤을 때의 체결가 (WAN-328, `observe_path_fill` 옵트인).

    `ZoneLimitOutcome.path_fill_price` 그대로다 — 안 켜면 항상 `None`이고 체결·손익에
    쓰이지 않는다."""
    zone_width_atr: float | None = None
    """존폭 ÷ ATR14 (WAN-376, `observe_zone_width_atr` 옵트인 · 진단 전용).

    `_Candidate.zone_width_atr`와 **같은 값·같은 산식**이다. 후보는 체결된 셋업만 남으므로
    미체결 셋업의 존폭까지 보려면 이쪽을 읽는다. 안 켜면 항상 `None`이다."""


_MS_PER_DAY = 86_400_000


def _trailing_adv_usd_by_pos(
    times: Sequence[int],
    closes: Sequence[float],
    volumes: Sequence[float],
    window_days: int,
) -> list[float | None]:
    """봉 pos마다 「탭 봉 **직전까지 완료된** 일자들의 평균 일 달러거래량」(WAN-244 유동성 한도).

    ⚠️ **룩어헤드 금지가 이 함수의 핵심이다** — 탭 봉이 속한 날(및 그 이후)은 아직
    완료되지 않았으므로 ADV에서 **통째로 제외**하고, 그 날 **직전**의 최근 `window_days`
    완료일만 평균한다. 존폭 필터가 ATR을 `pos-1`(직전 확정봉)에서 읽는 것과 같은 규칙을
    일(day) 해상도로 옮긴 것이다.

    일 달러거래량 = Σ(봉 volume × 봉 close). ⚠️ ccxt `volume`은 **base 자산 수량**이므로
    `× 가격`으로 USD 환산해야 한다(WAN-112/158 단위 함정). TF와 무관하게 하루의 봉들을
    합치면 같은 일 달러거래량이 나온다(15m·1h·2h·4h가 같은 상한을 본다).

    완료된 직전 일자가 하나도 없으면(창 초입) `None` — 사이징이 그 진입에 유동성 한도를
    걸지 않는다(워밍업 처리, `position_size(adv_usd=None)`).
    """
    # 1) 일별 달러거래량 합. 봉이 시간 오름차순이 아니어도 dict 집계라 안전하다.
    daily_usd: dict[int, float] = {}
    for t, close, vol in zip(times, closes, volumes, strict=True):
        day = int(t) // _MS_PER_DAY
        daily_usd[day] = daily_usd.get(day, 0.0) + float(vol) * float(close)

    # 2) 각 일자에 대해 「그 날 직전」의 최근 window_days 완료일 평균을 미리 계산.
    ordered_days = sorted(daily_usd)
    ordered_vals = [daily_usd[d] for d in ordered_days]
    adv_for_day: dict[int, float | None] = {}
    for i, day in enumerate(ordered_days):
        lo = max(0, i - window_days)
        prior = ordered_vals[lo:i]  # [lo, i) = day 직전의 완료일들(최대 window_days개).
        adv_for_day[day] = (sum(prior) / len(prior)) if prior else None

    # 3) 봉 pos → 그 봉이 속한 날의 사전계산 값.
    return [adv_for_day[int(t) // _MS_PER_DAY] for t in times]


def _prepare_htf(df: pd.DataFrame) -> pd.DataFrame:
    missing = [c for c in _HTF_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"상위TF OHLCV DataFrame에 필요한 컬럼이 없습니다: {missing}")
    frame = df
    if "closed" in frame.columns:
        frame = frame[frame["closed"].astype(bool)]
    return frame.sort_values("open_time").reset_index(drop=True)


def _line_snapshots(params: ConfluenceParams, df: pd.DataFrame) -> list[list[float]] | None:
    """전 구간의 익절 목표선(EMA/VWMA) 값 스냅샷을 위치(pos)별로 1회만 계산한다.

    이전에는 시그널마다 `emas`/`vwma`를 다시 계산해 오더블록 셋업 수만큼 같은 EMA/VWMA
    시리즈를 중복 산출했다(WAN-78 성능). `use_line_take_profit=False`면 애초에 필요
    없으므로 None을 반환해 호출부가 빈 리스트를 쓰게 한다.
    """
    if not params.use_line_take_profit:
        return None
    columns: list[list[float]] = []
    ema_lengths = params.sorted_tp_ema_lengths
    if ema_lengths:
        ema_frame = emas(df, lengths=ema_lengths, source=params.source)
        for length in ema_lengths:
            columns.append(ema_frame[f"ema_{length}"].astype(float).tolist())
    if params.tp_vwma_length is not None:
        vwma_series = vwma(df, length=params.tp_vwma_length, source=params.source)
        columns.append(vwma_series.astype(float).tolist())
    if not columns:
        return [[] for _ in range(len(df))]
    return [[col[pos] for col in columns if not math.isnan(col[pos])] for pos in range(len(df))]


def _take_profit_price(is_long: bool, entry_price: float, lines: list[float]) -> float | None:
    """진입가 너머 가장 가까운 선. 없으면 None(익절 목표 없음)."""
    if is_long:
        beyond = [v for v in lines if v > entry_price]
        return min(beyond) if beyond else None
    beyond = [v for v in lines if v < entry_price]
    return max(beyond) if beyond else None


@dataclass
class _IntrabarLiveLimit:
    """봉내 지정가 공급자 — `LiveLimitProvider` 구현 (WAN-119 · WAN-120).

    시뮬레이터는 오더블록·밴드·오프셋 규칙을 모르므로(셋업 하나의 체결·청산만 본다),
    "지금 이 순간 주문판에 걸려 있는 가격"을 이 객체가 낸다. 가격 확정 순서는 정적
    경로(WAN-99)와 **완전히 같다**: 밴드 → `deviation_entry_price`(볼린저가 이김,
    기각 시 주문 없음) → `apply_zone_limit_offset`. 달라지는 건 밴드가 상수가 아니라
    **매 서브스텝 다시 계산된다**는 것뿐이다.

    `pending_price`(WAN-120 `intrabar_causal`)를 주면 밴드의 20번째 표본으로 **직전
    서브스텝 종가**를 쓴다 — `intrabar_live`가 남긴 잔여 1분 룩어헤드를 0으로 만든
    변형이다(그 분이 시작될 때 이미 알던 가격만 쓴다). `None`이면 현재가를 그대로 쓰는
    `intrabar_live`다.

    ⚠️ **인과 모드는 호출부가 `limit_price`를 서브스텝마다 정확히 한 번, 시간 순서대로
    부른다는 계약에 기댄다** — 지연선(delay line)이 그 호출로 굴러가기 때문이다.
    `simulate_zone_limit_trade`의 미체결 루프가 그 계약이고, 테스트가 고정한다.

    WAN-143: 손절·익절 오버라이드(`stop_loss_override`·`take_profit_override`)를 받으면
    `resolve_exits`가 **체결 순간의 진입가**로 그 훅을 부른다 — 정적 경로가 탭 봉에서
    하던 것과 같은 규칙이고, 다른 건 진입가가 그때야 정해진다는 것뿐이다.
    """

    band: RealtimeBand
    order_block: OrderBlock
    is_long: bool
    params: ConfluenceParams
    stop_price: float
    """오버라이드가 없을 때의 손절 참조가(존 무효화 경계) — 탭 봉에서 이미 정해진다."""
    lines: list[float]
    trigger_time: int = 0
    """이 셋업의 탭 시각. 오버라이드 문맥(`TakeProfitContext`·`StopLossContext`)의 키다."""
    take_profit_override: TakeProfitOverride | None = None
    stop_loss_override: StopLossOverride | None = None
    pending_price: float | None = None
    """인과 모드의 지연선: 다음 `limit_price` 호출이 밴드 표본으로 쓸 가격.

    셋업 첫 서브스텝 직전 1분봉 종가로 시딩된다(= 그 분이 시작될 때 이미 알던 마지막
    가격). `None`이면 인과 모드가 아니거나(현재가 사용) 아직 아는 가격이 없다.
    """
    causal: bool = False

    @property
    def _direction_sign(self) -> int:
        return 1 if self.is_long else -1

    def commit(self, closed_price: float) -> None:
        self.band.commit(closed_price)

    def limit_price(self, live_price: float) -> float | None:
        # WAN-120: 인과 모드는 **직전** 서브스텝 종가로 밴드를 낸다. 지연선을 먼저 굴려
        # 이번 호출이 쓸 표본을 정하고(`sample`), 현재가는 다음 호출 몫으로 남긴다.
        sample = live_price
        if self.causal:
            sample_or_none, self.pending_price = self.pending_price, live_price
            if sample_or_none is None:
                return None  # 아직 아는 가격이 없다 — 주문을 낼 근거가 없다.
            sample = sample_or_none
        return self._limit_from_sample(sample)

    def _limit_from_sample(self, sample: float) -> float | None:
        """밴드 표본 `sample` 하나로 지정가를 낸다 — 상태를 굴리지 않는 순수 계산."""
        d_sign = self._direction_sign
        band = self.band.value(sample, d_sign)
        if band is None:
            return None  # WAN-75: 워밍업이라 판정 불가.
        price = deviation_entry_price(d_sign, self.order_block, band)
        if price is None:
            return None  # WAN-75 규칙 3: 밴드가 존 전체보다 불리 — 지금은 주문이 없다.
        deviation = self.params.deviation_filter
        if deviation is not None and deviation.select_only:
            # WAN-131 B팔: 밴드는 **선별(위 규칙 3 기각)** 에만 쓰고 가격은 존 근단 그대로.
            # 규칙 3을 통과한 셋업이라 선별은 `select_only=False`와 동일하고, 진입가만
            # 볼린저 재산정을 건너뛴다 — 이 한 줄이 「선별」과 「가격」을 가른다.
            price = self.params.zone_limit_price(self.order_block)
        return self.params.apply_zone_limit_offset(price, is_long=self.is_long)

    def probe_limit(self, live_price: float) -> float | None:
        """부작용 없는 지정가 조회 (WAN-328 측정 전용) — 인과 모드에서는 정의되지 않는다.

        `limit_price`와 같은 사슬(밴드 → `deviation_entry_price` → 오프셋)을 타되 인과
        모드의 지연선(`pending_price`)을 굴리지 않는다. 인과 모드는 표본이 **직전** 서브스텝
        종가라 「이 틱이 p였다면」이라는 질문 자체가 성립하지 않으므로 거부한다.
        """
        if self.causal:
            raise ValueError(
                "probe_limit은 intrabar_causal 밴드에서 정의되지 않습니다(표본이 직전 "
                "서브스텝 종가라 「이 틱이 p였다면」이 성립하지 않는다, WAN-328)."
            )
        return self._limit_from_sample(live_price)

    def limit_bound(self) -> float | None:
        """지정가가 가장 체결되기 쉬운 쪽으로 갈 수 있는 한계 (WAN-484 성능 전용 · 판정 불변).

        `deviation_entry_price`는 근단 · 밴드(존 안) · 없음 중 하나를 내므로 지정가는 존 근단보다
        체결 쉬운 쪽으로 못 간다. `select_only`면 `zone_limit_price`(근단 · 중앙 · 원단)라 역시
        근단을 못 넘는다. 오프셋은 양의 배율 곱이라 순서를 보존한다 — 그래서 한계는
        「근단 + 오프셋」이다. 인과 모드는 `limit_price`가 지연선을 굴려 건너뛸 수 없으므로 `None`.
        """
        if self.causal:
            return None
        proximal = self.order_block.top if self.is_long else self.order_block.bottom
        return self.params.apply_zone_limit_offset(float(proximal), is_long=self.is_long)

    def hold_break_screen(self) -> tuple[float, float] | None:
        """보유 중 밴드 무너짐 판정의 **걸러내기 구간** (WAN-375 성능 전용 · 판정 불변).

        현재가가 이 구간 안이면 `probe_limit`이 `None`이 아님(= 밴드가 존 원단의 유리한 쪽)이
        보장된다 — 시뮬레이터는 구간 **밖**에서만 `probe_limit`을 정확히 부르므로 판정은 매
        스텝 부른 것과 같다(`RealtimeBand.safe_price_interval`). 인과 모드는 표본이 직전
        스텝 종가라 이 질문이 없어 `None`(= 매번 정확히)이다.
        """
        if self.causal:
            return None
        distal = self.order_block.bottom if self.is_long else self.order_block.top
        return self.band.safe_price_interval(float(distal), self._direction_sign)

    def resolve_exits(self, limit_price: float) -> tuple[float, float | None] | None:
        """체결 순간의 (손절 참조가, 익절 목표가). None이면 이 셋업은 진입하지 않는다.

        오버라이드가 없으면(기본) 손절은 존 무효화 경계 그대로이고 익절은
        `_resolve_take_profit`(고정 R)이라 WAN-119/120/132 수치가 비트 단위로 재현된다.
        """
        stop_price = self.stop_price
        if self.stop_loss_override is not None:
            new_stop = self.stop_loss_override(
                StopLossContext(
                    is_long=self.is_long,
                    entry_price=limit_price,
                    default_stop=stop_price,
                    trigger_time=self.trigger_time,
                    order_block=self.order_block,
                )
            )
            if new_stop is None:
                return None  # 유효 장벽 불가 — 정적 경로의 `continue`에 대응한다.
            stop_price = new_stop
        if self.take_profit_override is not None:
            tp_price = self.take_profit_override(
                TakeProfitContext(
                    is_long=self.is_long,
                    entry_price=limit_price,
                    stop_price=stop_price,
                    trigger_time=self.trigger_time,
                    order_block=self.order_block,
                )
            )
        else:
            tp_price = _resolve_take_profit(
                self.params, self.is_long, limit_price, stop_price, self.lines
            )
        return stop_price, tp_price


#: 라이브 러너(WAN-45)가 쓰는 공개 이름. **별칭이지 사본이 아니다** — 라이브·페이퍼가
#: 백테스트와 같은 밴드→`deviation_entry_price`→`apply_zone_limit_offset` 사슬을 돌게
#: 하는 장치이고, `tests/test_limit_engine.py`가 동일 객체임을(`is`) 고정한다. 라이브용
#: 재구현을 새로 만들면 두 벌이 갈라져 어느 쪽이 맞는지 알 수 없게 된다(WAN-100의 교훈:
#: 「첫 탭 면제」가 A안에만 구현되고 B안에 빠져 몇 달치 수치가 문서와 다른 규칙으로 나왔다).
IntrabarLiveLimit = _IntrabarLiveLimit


@dataclass(frozen=True)
class TakeProfitContext:
    """익절 목표를 외부 규칙이 정할 때 넘기는 셋업 문맥 (WAN-137 Phase 2, 옵트인).

    `entry_price`는 볼린저·오프셋까지 확정된 지정가(= 체결가)이고 `stop_price`는 무효화
    경계다 — 이 둘로 1R을 재고 저항 목표까지의 거리를 낼 수 있다. `trigger_time`은 저항
    아카이브를 룩어헤드-안전하게 클리핑하는 키다(WAN-126 provider). 진입 결정·체결 판정은
    익절과 무관하므로, 이 문맥을 받아 목표만 갈아끼워도 셋업·체결 집합은 기본 익절과 같다.
    """

    is_long: bool
    entry_price: float
    stop_price: float
    trigger_time: int
    order_block: OrderBlock


#: 셋업 문맥 → 익절 목표가(없으면 None = 익절 목표 없음, 무효화까지 홀딩). 정적 경로는 탭
#: 봉에서, 봉내 라이브 밴드는 **체결 순간**에 부른다(WAN-143) — 규칙은 같고 시점만 다르다.
TakeProfitOverride = Callable[["TakeProfitContext"], float | None]


@dataclass(frozen=True)
class StopLossContext:
    """손절(1R 참조가)을 외부 규칙이 정할 때 넘기는 셋업 문맥 (WAN-133, 옵트인).

    `TakeProfitContext`의 손절 판(版)이다 — `entry_price`는 볼린저·오프셋까지 확정된
    지정가(= 체결가), `default_stop`은 이 훅이 없을 때 쓰였을 무효화 경계(존 원단)다.
    이 훅은 손절 거리를 존폭에서 **떼어내** ATR 등 다른 축으로 고정할 때 쓴다(WAN-133
    「기하 대 선별」 분리 — 존폭/ATR 상관이 장벽 거리 기하에서 오는지 선별에서 오는지).

    ⚠️ 손절은 익절과 달리 **진입 결정 자체를 바꾸지 않는다**(체결은 지정가 터치·RSI
    게이트로만 정해지고 손절선을 보지 않는다) — 그래서 체결(`filled`) 셋업 집합은 훅을
    걸어도 **비트 단위로 같다**. 달라지는 건 각 셋업의 **청산**(손절선·거기서 파생되는
    고정 R 익절 목표·따라서 뚫림/버팀 라벨)과 1R 사이징뿐이다. 미체결 주문의 무효화
    취소(`invalidation_time`)는 훅과 무관하게 유지되므로(존폭 기하지만 두 팔 공통) 체결
    집합의 동일성을 깨지 않는다.
    """

    is_long: bool
    entry_price: float
    default_stop: float
    trigger_time: int
    order_block: OrderBlock


#: 셋업 문맥 → 손절 참조가(1R 기준). None이면 이 셋업을 제외한다(유효 장벽을 못 만듦).
#: 봉내 라이브 밴드에서는 **체결 순간**에 부르고, None이면 그 주문은 체결되지 않는다(WAN-143).
StopLossOverride = Callable[["StopLossContext"], float | None]


#: 채택 기본값 = `ConfluenceParams.invalidation_cancel`의 기본값(WAN-365: `"bar_close"` = 인과).
#:
#: 🚨 **여기서 리터럴을 다시 적지 않는다** — 옛 코드가 이 상수에 값을 박아 두는 바람에
#: 「채택 기본값」이 두 곳에 살았다. 파라미터에서 읽으면 기본값이 움직여도 두 곳이 갈라질 수
#: 없다(WAN-91/95/112/123/159가 반복해 겪은 조용한 갈라짐 방지). 뜻·근거·전환 비용은
#: `ConfluenceParams.invalidation_cancel` 독스트링이 정본이고, 옛 동작 재현은
#: `harness.LEGACY_INVALIDATION_CANCEL`(= `"bar_open"`)로 **명시 고정**한다.
ADOPTED_INVALIDATION_CANCEL: InvalidationCancel = ConfluenceParams().invalidation_cancel


def invalidation_cutoff(
    break_time: int | None,
    *,
    htf_ms: int,
    mode: InvalidationCancel = ADOPTED_INVALIDATION_CANCEL,
) -> int | None:
    """무효화 취소가 발효되는 시각 (WAN-364 · 기본값 WAN-365).

    `bar_close`(**채택 기본값**)는 그 봉의 **마감**(`break_time + htf_ms`)이라, 무효화 봉
    **안에서**의 체결은 살아남고 그 뒤 손절 규칙이 결과를 낸다. `bar_open`(옛 동작)은
    `break_time` 그대로 = 무효화 봉의 시작이라 그 봉 안의 체결이 **소급 취소**된다.
    봉이 닫힌 뒤에는 두 값 모두 취소한다 — 존이 죽은 걸 안 다음에도 주문을 걸어 두는
    것은 인과가 아니라 다른 엔진이다.
    """
    if break_time is None:
        return None
    return break_time if mode == "bar_open" else break_time + htf_ms


def _resolve_take_profit(
    params: ConfluenceParams,
    is_long: bool,
    entry_price: float,
    stop_price: float,
    lines: list[float],
) -> float | None:
    """`take_profit_mode`에 따른 익절 목표가(WAN-73).

    `fixed_r`: 진입가~손절 참조가(위험 1R)의 `take_profit_r`배를 진입가 너머에 고정.
    `line`(기본): 현행대로 `use_line_take_profit`이면 진입가 너머 가장 가까운 선.
    """
    if params.take_profit_mode == "fixed_r":
        risk = entry_price - stop_price if is_long else stop_price - entry_price
        if risk <= 0:
            return None
        signed_risk = risk * params.take_profit_r
        return entry_price + (signed_risk if is_long else -signed_risk)
    if not params.use_line_take_profit:
        return None
    return _take_profit_price(is_long, entry_price, lines)


def run_zone_limit_backtest(
    htf_df: pd.DataFrame,
    df_1m: pd.DataFrame,
    timeframe: str,
    *,
    confluence_params: ConfluenceParams | None = None,
    order_block_params: OrderBlockParams | None = None,
    backtest_config: BacktestConfig | None = None,
    order_block_result: OrderBlockResult | None = None,
    funding_rates: Sequence[FundingRate] | None = None,
) -> BacktestResult:
    """존-지정가 + 실시간 RSI(B안) 백테스트를 실행한다.

    `htf_df`는 상위TF OHLCV(오더블록 탐지·지표·시딩용, 전체 히스토리), `df_1m`은 봉
    내부 재구성용 1분봉이다. `order_block_result`를 주면 오더블록 탐지를 재실행하지
    않고 재사용한다(A/B가 동일 오더블록으로 비교되도록). 반환값은 A안과 같은
    `BacktestResult`라 `backtest.ab_report`가 그대로 소비한다. 진단 통계(체결률·관통)가
    필요하면 `run_zone_limit_backtest_verbose`를 쓴다.

    `funding_rates`(WAN-95)를 주고 `backtest_config.funding_enabled=True`이면 보유
    구간 펀딩비가 손익에 반영된다 — A안 `evaluate()`와 동일하게 **호출부가 심볼별
    펀딩 데이터를 직접 넘겨야** 한다. 안 넘기면 `funding_missing_policy`에 따라
    커버리지 0%가 결과에 드러난다(조용히 0으로 때우지 않는다).
    """
    result, _ = run_zone_limit_backtest_verbose(
        htf_df,
        df_1m,
        timeframe,
        confluence_params=confluence_params,
        order_block_params=order_block_params,
        backtest_config=backtest_config,
        order_block_result=order_block_result,
        funding_rates=funding_rates,
    )
    return result


def run_zone_limit_backtest_verbose(
    htf_df: pd.DataFrame,
    df_1m: pd.DataFrame,
    timeframe: str,
    *,
    confluence_params: ConfluenceParams | None = None,
    order_block_params: OrderBlockParams | None = None,
    backtest_config: BacktestConfig | None = None,
    order_block_result: OrderBlockResult | None = None,
    funding_rates: Sequence[FundingRate] | None = None,
    setup_sink: list[SetupDiagnostic] | None = None,
    eval_from_ms: int | None = None,
) -> tuple[BacktestResult, ZoneLimitStats]:
    """`run_zone_limit_backtest`와 동일하되 진단 통계도 함께 반환한다(WAN-46).

    반환 통계 `ZoneLimitStats`는 지정가 체결률(체결/대상)과 관통(같은 스텝 진입+손절)
    건수를 담아 낙관 편향 감사에 쓴다. `setup_sink`(WAN-96)를 주면 eligible 셋업별
    체결 여부 레코드를 채워 체결 편향 진단에 쓸 수 있다.

    `eval_from_ms`(WAN-166 따뜻한 연속 OOS)를 주면 **셋업 탐색·체결 시뮬레이션은 넘겨받은
    창 전체에서 그대로 하되**(워밍업 — 경계 이전에 형성된 존과 데워진 지표가 살아 있다),
    **탭(`trigger_time`)이 그 시각 이후인 셋업만** 신선한 초기자본으로 시퀀싱하고, 통계
    (`ZoneLimitStats`)·`setup_sink`·펀딩 커버리지도 같은 평가 창으로 좁힌다. 워밍업 구간의
    셋업은 배치조차 하지 않으므로 평가 창 수익률이 워밍업 손익·자본에 오염되지 않는다
    (`Segment` 독스트링의 그 원칙). ⚠️ 경계에 걸친 워밍업 포지션이 평가 초입의 슬롯을
    잠그는 실전 효과는 모델링하지 않는다 — WAN-155/161의 전체창 라벨링과 같은 규약이다.
    `None`(기본)이면 예전과 비트 단위로 같다.
    """
    params = confluence_params or ConfluenceParams()
    if params.entry_mode != "zone_limit":
        raise ValueError(
            f'run_zone_limit_backtest()는 지정가 진입(B안) 전용인데 entry_mode="'
            f'{params.entry_mode}"가 들어왔습니다. 종가 진입은 backtest.sweep.evaluate()를 '
            "쓰세요(WAN-95)."
        )
    cfg = backtest_config or default_backtest_config(timeframe)
    rates = list(funding_rates) if funding_rates else []
    if cfg.funding_enabled and not rates and cfg.funding_missing_policy == "error":
        raise ValueError(
            "funding_enabled=True인데 펀딩비 데이터가 없습니다. "
            "funding_missing_policy='zero'로 두거나 펀딩비를 전달하세요."
        )
    if cfg.risk_sizing is None:
        logger.warning(
            "risk_sizing=None — B안(존-지정가) 백테스트가 전액 진입 모드"
            "(position_fraction=%.0f%%)로 실행됩니다. 손절 거리와 무관하게 매 거래가 "
            "동일 비율의 자본을 쓰므로 성과가 리스크 정규화되지 않습니다(WAN-65).",
            cfg.position_fraction * 100.0,
        )
    # 평가 창 통계 재계산에는 셋업별 진단이 필요하다 — 호출부가 sink를 안 줬어도 내부용을 쓴다.
    sink = setup_sink if setup_sink is not None or eval_from_ms is None else []
    candidates, stats = build_zone_limit_candidates(
        htf_df,
        df_1m,
        timeframe,
        params=params,
        cfg=cfg,
        order_block_params=order_block_params,
        order_block_result=order_block_result,
        setup_sink=sink,
    )
    coverage_frame = htf_df
    if eval_from_ms is not None:
        assert sink is not None  # 위에서 보장 — mypy용
        candidates = [c for c in candidates if c.trigger_time >= eval_from_ms]
        kept = [d for d in sink if d.trigger_time >= eval_from_ms]
        if setup_sink is not None:
            setup_sink[:] = kept
        # 통계도 평가 창 기준으로 다시 센다 — 전 창 체결률에 평가 창 수익률이 붙으면
        # 두 숫자가 다른 모집단을 가리키는 표가 된다(WAN-95 부류의 조용한 어긋남).
        stats = ZoneLimitStats(
            eligible=len(kept),
            filled=sum(1 for d in kept if d.filled),
            penetrations=sum(1 for c in candidates if c.penetration),
            same_step_take_profits=sum(1 for c in candidates if c.same_step_take_profit),
            dropped=sum(1 for d in kept if d.dropped),
        )
        times = htf_df["open_time"].astype("int64")
        coverage_frame = htf_df[times >= eval_from_ms]
    trades = _sequence_and_cost(candidates, cfg, rates)
    coverage = _check_funding_coverage(coverage_frame, rates, cfg)
    result = build_result_from_trades(trades, cfg, timeframe, funding_coverage_value=coverage)
    return result, stats


def apply_portfolio_leverage(cfg: BacktestConfig, portfolio: PortfolioParams) -> BacktestConfig:
    """`portfolio.leverage`를 사이징 파라미터에 싣는다 (WAN-103).

    레버리지 축이 `PortfolioParams` 한 곳에만 있어야 "어느 레버리지로 돈 결과인가"가
    한 곳에서 읽힌다 — `cfg.risk_sizing.leverage`와 `portfolio.leverage`가 각각 값을
    들면 둘이 조용히 갈라지고, 그때 실제로 쓰인 값이 무엇인지 CSV만 봐서는 알 수 없다.
    """
    if cfg.risk_sizing is None:
        return cfg
    sizing = cfg.risk_sizing.model_copy(update={"leverage": portfolio.leverage})
    return cfg.model_copy(update={"risk_sizing": sizing})


def run_zone_limit_portfolio_backtest(
    htf_df: pd.DataFrame,
    df_1m: pd.DataFrame,
    timeframe: str,
    *,
    portfolio: PortfolioParams,
    confluence_params: ConfluenceParams | None = None,
    order_block_params: OrderBlockParams | None = None,
    backtest_config: BacktestConfig | None = None,
    order_block_result: OrderBlockResult | None = None,
    funding_rates: Sequence[FundingRate] | None = None,
) -> tuple[BacktestResult, ZoneLimitStats, PortfolioStats]:
    """동시 다중 포지션(WAN-103)으로 B안 백테스트를 실행한다.

    셋업 탐색·체결 시뮬레이션은 `run_zone_limit_backtest_verbose`와 **완전히 동일**하고
    (같은 `build_zone_limit_candidates`를 탄다), 다른 것은 그 후보를 배치하는 회계뿐이다:
    동시 1포지션 시퀀서 대신 `backtest.portfolio.sequence_portfolio`가 여러 포지션을
    동시에 굴린다. 그래서 이 함수와 단일 포지션 실행의 차이는 **오직 포지션 제약**이며,
    대조표의 두 열이 같은 셋업 풀에서 나온다.

    `PortfolioParams(leverage=1.0, max_concurrent=1)`은 동시 1포지션 규칙과 **같은 거래를
    낸다**(`tests/test_portfolio.py`가 채택 엔진과의 일치를 고정한다) — 슬롯이 하나뿐이면
    존 제약은 어차피 걸릴 일이 없고, 명목 상한도 플랫 상태의 per-trade clamp와 같아지기
    때문이다. 그래서 pooled 대조군은 이 경로로 낼 수 있다. 다만 series 대조군은 여전히
    `sequence_with_candidates`(채택 엔진 그 자체)로 내는 게 안전하다 — 시퀀서에 버그가
    생기면 대조군과 실험군이 **함께** 틀어져 차이가 0으로 보일 수 있다.
    """
    params = confluence_params or ConfluenceParams()
    if params.entry_mode != "zone_limit":
        raise ValueError(
            f'run_zone_limit_portfolio_backtest()는 지정가 진입(B안) 전용인데 entry_mode="'
            f'{params.entry_mode}"가 들어왔습니다(WAN-95).'
        )
    cfg = apply_portfolio_leverage(backtest_config or default_backtest_config(timeframe), portfolio)
    rates = list(funding_rates) if funding_rates else []
    candidates, stats = build_zone_limit_candidates(
        htf_df,
        df_1m,
        timeframe,
        params=params,
        cfg=cfg,
        order_block_params=order_block_params,
        order_block_result=order_block_result,
    )
    paired, portfolio_stats = sequence_portfolio(
        candidates,
        cfg,
        _to_trade,
        portfolio=portfolio,
        funding_rates=rates,
    )
    coverage = _check_funding_coverage(htf_df, rates, cfg)
    result = build_result_from_trades(
        [trade for _, trade in paired], cfg, timeframe, funding_coverage_value=coverage
    )
    return result, stats, portfolio_stats


def _check_funding_coverage(
    htf_df: pd.DataFrame, rates: list[FundingRate], cfg: BacktestConfig
) -> float | None:
    """백테스트 구간의 펀딩 커버리지(WAN-63/WAN-95). 펀딩 미사용이면 None.

    A안 엔진(`BacktestEngine._check_funding_coverage`)과 같은 규칙으로, 커버리지가
    100% 미만이면 경고하고 정책이 `"error"`면 중단한다 — "net"이라 이름 붙은 성과가
    실은 펀딩을 빠뜨린 값이라는 조용한 실패를 드러내기 위해서다.
    """
    if not cfg.funding_enabled:
        return None
    frame = _prepare_htf(htf_df)
    if len(frame) == 0:
        return 1.0
    times = [int(t) for t in frame["open_time"].astype("int64").tolist()]
    coverage = funding_coverage(
        rates, times[0], times[-1], include_predicted=cfg.funding_include_predicted
    )
    if coverage < 1.0:
        logger.warning(
            "펀딩 데이터 커버리지 %.1f%% (<100%%) — 결측 구간 펀딩비를 0으로 처리합니다. "
            "비용이 과소 계상되어 성과가 부풀려질 수 있습니다. 구간=[%d, %d)",
            coverage * 100.0,
            times[0],
            times[-1],
        )
        if cfg.funding_missing_policy == "error":
            raise ValueError(
                "funding_missing_policy='error'인데 펀딩 데이터 커버리지가 "
                f"{coverage:.1%}로 100% 미만입니다. 백테스트 구간 전체의 펀딩 이력을 "
                "백필하거나 정책을 'zero'로 두세요."
            )
    return coverage


def build_zone_limit_candidates(
    htf_df: pd.DataFrame,
    df_1m: pd.DataFrame,
    timeframe: str,
    *,
    params: ConfluenceParams,
    cfg: BacktestConfig,
    order_block_params: OrderBlockParams | None = None,
    order_block_result: OrderBlockResult | None = None,
    rsi_oversold: float | None = None,
    rsi_overbought: float | None = None,
    rsi_gate_mode: RsiGateMode | None = None,
    setup_sink: list[SetupDiagnostic] | None = None,
    overlap: MultiTfOverlapParams | None = None,
    zone_provider: ZoneProvider | None = None,
    take_profit_override: TakeProfitOverride | None = None,
    stop_loss_override: StopLossOverride | None = None,
    stop_slippage_alpha: float = 0.0,
    limit_stop_nonfill: bool = False,
    partial_take_profit_r: float | None = None,
    partial_take_profit_fraction: float = 0.5,
    breakeven_after_partial: bool = False,
    observe_path_fill: bool = False,
    observe_zone_width_atr: bool = False,
    observe_macd: bool = False,
    observe_confirmation: bool = False,
    macd_params: MacdParams = DEFAULT_MACD_PARAMS,
    no_same_step_tp: bool = False,
    no_same_step_tp_minutes: frozenset[int] | None = None,
    invalidation_cancel: InvalidationCancel | None = None,
    observe_hold_path: bool = False,
    hold_path_target_r: float | None = None,
    unrested_sink: list[UnrestedTap] | None = None,
) -> tuple[list[_Candidate], ZoneLimitStats]:
    """B안 셋업 순회 → 1분 서브스텝 시뮬레이션까지(비용 반영 전 원가 후보 목록).

    `run_zone_limit_backtest_verbose`의 핵심 루프를 재사용 가능하게 뺀 것이다.
    `rsi_oversold`/`rsi_overbought`/`rsi_gate_mode`를 지정하면 `params`의 실시간 RSI
    게이트 값을 덮어쓴다 — 오더블록 존·손절·익절·비용·1분 서브스텝은 동일하게 두고
    RSI 진입 조건만 무력화(예: `rsi_gate_mode="none"`은 RSI가 유효하기만 하면 항상
    통과)한 "무작위 대조군" 풀을 만들 때 쓴다(WAN-70).

    `setup_sink`(WAN-96)를 주면 eligible 셋업마다 `SetupDiagnostic`을 append한다 —
    체결/미체결을 같은 기준으로 사후 비교하는 편향 진단용이며, 체결 로직에는 영향이 없다.

    `overlap`/`zone_provider`(WAN-126, 옵트인)를 주면 다중TF 겹침 캐스케이드를 적용한다:
    상위TF 탭 시점에 하위TF 겹침 존을 찾아(`find_refinement`, 룩어헤드 가드는
    `zone_provider`가 책임), `overlap.arm`에 따라 진입을 건다. `A`는 겹침을 무시하는
    대조(= 기본 동작), `B`는 겹침이 있는 셋업만 상위TF 존으로 진입(선별만), `C`는 겹치는
    **하위TF 존**을 씨앗으로 삼아 진입가·손절·1R을 재계산(선별+가격)한다. 볼린저·오프셋
    사슬은 세 팔이 동일하고 씨앗 존만 갈아끼운다(WAN-126 확정 사양). `overlap`이 None이면
    (기본) 이 경로는 통째로 비활성이라 엔진이 비트 단위로 예전과 같다.

    `take_profit_override`(WAN-137 Phase 2, 옵트인)를 주면 익절 목표를 `_resolve_take_profit`
    (고정 R/선) 대신 그 콜러블이 정한다 — 저항 OB를 목표로 파는 변형 C 손익 격자용이다.
    익절은 청산만 바꾸고 진입 결정·체결 판정에는 전혀 안 쓰이므로, 오버라이드를 걸어도
    셋업·체결 집합(따라서 후보 수·`ZoneLimitStats`)은 기본 익절과 **비트 단위로 같고**
    달라지는 건 각 후보의 청산(`exit_time`·`exit_price`·`reason`)뿐이다. None이면(기본)
    이 경로도 비활성이라 엔진이 예전과 같다.

    `stop_loss_override`(WAN-133, 옵트인)를 주면 손절 참조가(1R 기준)를 존 무효화 경계
    (`seed_ob.bottom`/`top`) 대신 그 콜러블이 정한다 — 손절 거리를 존폭에서 떼어 ATR 등
    으로 고정해 「기하 대 선별」을 가르는 실험용이다. 손절은 **진입·체결 판정에 쓰이지
    않으므로**(체결은 지정가 터치·RSI 게이트로만) 체결 셋업 집합(`filled`·`ZoneLimitStats`)은
    기본과 **비트 단위로 같고**, 달라지는 건 청산(손절선·거기서 파생되는 고정 R 익절 목표·
    뚫림/버팀)과 1R 사이징뿐이다. 콜러블이 None을 돌려주면(유효 장벽 불가) 그 셋업만
    제외한다. None이면(기본) 이 경로도 비활성이라 엔진이 예전과 같다.

    `stop_slippage_alpha`(WAN-276, 옵트인)와 `limit_stop_nonfill`(WAN-276, 옵트인)은 손절
    체결 모델을 보수화한다 — 시뮬레이터로 그대로 흘려보낸다. α=0 · 미체결 끔(기본)이면
    체결·청산이 예전과 **비트 단위로 같다**. 진입·체결 집합은 두 옵션과 무관하고
    (손절은 청산만 바꾼다), 달라지는 건 손절 후보의 청산가(팔 1)·청산시각/홀드(팔 2)뿐이다.

    ⚠️ **두 훅은 봉내 라이브 밴드(`intrabar_live`/`intrabar_causal`)에서도 동작한다**
    (WAN-143 §0 = 구 WAN-144, 사용자 결정 `배선-새밴드`). 그 밴드는 진입가가 봉 안에서
    정해져 탭 봉 시점에 훅을 걸 지점이 없으므로, 훅을 **체결 순간**으로 옮겼다
    (`_IntrabarLiveLimit.resolve_exits` → 시뮬레이터가 체결 스텝에서 부른다). 정적 경로와
    규칙은 같고 시점만 다르다. 다만 `stop_loss_override`가 `None`을 돌려줄 때의 처리가
    갈린다: 정적 경로는 탭 봉에서 셋업을 빼(분모에도 안 들어간다), 봉내 경로는 이미 주문이
    걸린 뒤라 `CANCELLED_CONDITION_FAILED`(미체결)로 끝난다 — 오버라이드를 안 주면 두
    경로 모두 예전과 비트 단위로 같다.

    `invalidation_cancel`(WAN-364 · 기본값 WAN-365)은 **미체결 지정가를 「존이 깨졌다」로
    취소하는 시점**을 정한다. `None`(기본)이면 `params.invalidation_cancel`을 읽고, 값을 주면
    그것을 덮어쓴다(`rsi_gate_mode` 오버라이드와 같은 규약 — 팔을 나란히 도는 측정 모듈용).
    채택 기본값 `"bar_close"`는 무효화 봉의 탭도 후보로 받고 취소는 그 봉이 **닫힐 때**
    발효한다 — 봉 안의 체결은 살아남아 손절 규칙이 결과를 낸다. `"bar_open"`(옛 동작)은
    무효화 봉의 `open_time`부터 취소된 것으로 보고 그 봉에서 난 탭(시그널
    `status="cancelled"`)도 후보에서 뺀다 — 봉이 끝나야 아는 사실을 봉 처음으로 되돌려 쓰는
    **룩어헤드**이고, 그렇게 지워지는 셋업은 무작위가 아니라 **정의상 손절로 끝났을 것**이다
    (WAN-364 순서 논증). 옛 리포트는 `harness.LEGACY_INVALIDATION_CANCEL`로 명시 고정한다.

    `partial_take_profit_r`·`partial_take_profit_fraction`·`breakeven_after_partial`
    (WAN-323 반익절 래더, 옵트인)은 시뮬레이터로 그대로 흘려보낸다. 래더는 **청산만**
    바꾸므로 진입 결정·체결 판정에는 전혀 안 쓰이고, 따라서 셋업·체결 집합(후보 수·
    `ZoneLimitStats`)은 기본과 **비트 단위로 같다** — 달라지는 건 각 후보의 부분 청산
    (`partial_exits`)과 잔량의 최종 청산뿐이다. 안 주면(기본) 엔진이 예전과 같다.

    `observe_zone_width_atr`(WAN-376, 옵트인)를 켜면 후보·진단에 **존폭 ÷ ATR14**(필터가
    보는 그 값)를 실어 준다. 필터가 꺼져 있어도 ATR을 계산해 같은 산식으로 채우므로, 「필터
    끔으로 한 번 만들고 밖에서 컷」이라는 지름길이 「처음부터 필터 켜고 만들기」와 같은
    집합인지 검산할 수 있다. **순수 관측이라 값을 싣는 것만으로는 후보·체결·손익이 하나도
    안 움직인다** — 끄면(기본) 필드가 전부 `None`이라 예전과 비트 단위로 같다.

    `observe_macd`(WAN-372, 옵트인)를 켜면 후보에 **체결 순간의 MACD 히스토그램**(봉내 라이브 ·
    직전 확정봉)을 실어 준다. 색은 그 두 값에서만 파생된다(`strategy.realtime_macd`). 존폭 관측과
    같은 부류의 **순수 관측이라 켜도 후보·체결·손익이 하나도 안 움직이고**, 끄면(기본) 필드가
    전부 `None`이라 예전과 비트 단위로 같다. `macd_params`는 사용자의 트레이딩뷰 설정
    (12/26/9)이 기본값이며 **스윕 대상이 아니다**(WAN-161: 앞구간 승자를 찾는 기계가 된다).

    `observe_confirmation`(WAN-383 §0, 옵트인)을 켜면 **체결된 셋업마다** 탭부터 존 무효화까지
    한 번 더 훑어 확인 진입 세 팔의 트리거 시각을 후보에 실어 준다(`ConfirmationProbe`). 별도
    훑기가 필요한 이유는 시뮬레이터가 **청산에서 멈추는데** WAN-383 §1이 묻는 것은 「트리거가
    왔을 때 기준 팔은 이미 나갔는가」라 청산 이후까지 봐야 하기 때문이다. **순수 관측이라 켜도
    후보·체결·손익이 하나도 안 움직이고**, 끄면(기본) 필드가 `None`이라 예전과 비트 단위로 같다.

    `no_same_step_tp`(WAN-336, 옵트인)는 **진입한 그 1분 스텝에서 익절을 판정하지 않는**
    보수적 반사실이다 — 시뮬레이터로 그대로 흘려보낸다. ⚠️ 위 훅들과 달리 **체결 집합도
    바뀔 수 있다**: 익절이 미뤄지면 그 셋업이 다음 스텝부터 다른 청산(손절·만료·홀드)을 탈
    수 있고, 단일 포지션·북 시퀀싱에서는 슬롯 점유 시간이 달라져 **뒤따르는 후보까지**
    갈린다. 그래서 이건 「청산만 바꾸는 오버라이드」가 아니라 **팔**이다. 끄면(기본) 엔진이
    예전과 비트 단위로 같다.

    `observe_hold_path`·`hold_path_target_r`(WAN-375, 옵트인)를 켜면 체결된 후보마다 **청산
    이전 스텝만의 MFE · 목표 배수 도달 시각 · 보유 중 밴드가 진입 규칙 3에 처음 걸린 시각**을
    실어 준다(`HoldPathProbe`). 밴드 판정이 봉내 라이브 밴드의 조회를 쓰므로 그 밴드 모드에서만
    받고 그 밖에서는 거부한다. **순수 관측이라 켜도 후보·체결·손익이 하나도 안 움직이고**,
    끄면(기본) 필드가 `None`이라 예전과 비트 단위로 같다.

    `unrested_sink`(WAN-375, 옵트인)를 주면 **주문이 끝까지 한 번도 안 걸린 탭**(봉내 밴드가
    워밍업이거나 줄곧 존보다 불리 = 규칙 3)을 `UnrestedTap`으로 모은다. 그 탭은 `setup_sink`에도
    안 들어가므로(체결률 분모에서 빠진다, WAN-119) 이것 없이는 「첫 탭이 볼린저에 막혔다」를 셀
    수 없다. 순수 관측이라 후보·통계는 그대로다."""
    if hold_path_target_r is not None and not observe_hold_path:
        raise ValueError(
            "hold_path_target_r은 observe_hold_path와 함께만 뜻이 있습니다(WAN-375) — "
            "라벨만 붙고 아무것도 안 재는 실행을 막습니다."
        )
    if overlap is not None and overlap.arm != "A" and zone_provider is None:
        raise ValueError(
            "overlap.arm이 'B'/'C'면 zone_provider가 필요합니다 — 하위TF 겹침 존을 "
            "룩어헤드-안전하게 공급해야 합니다(WAN-126)."
        )
    frame = _prepare_htf(htf_df)
    if len(frame) == 0:
        return [], ZoneLimitStats()

    htf_ms = timeframe_to_ms(timeframe)
    times = [int(t) for t in frame["open_time"].astype("int64").tolist()]
    closes = [float(v) for v in frame["close"].astype(float).tolist()]
    time_to_pos = {t: i for i, t in enumerate(times)}

    # 유동성 한도(WAN-244, 옵트인). 꺼져 있으면(기본) ADV를 아예 계산하지 않으므로 기본
    # 실행은 예전과 비트 단위로 같다 — 후보의 `adv_usd`가 전부 None이라 사이징이 무시한다.
    adv_usd_by_pos: list[float | None] | None = None
    risk_sizing = cfg.risk_sizing
    if risk_sizing is not None and risk_sizing.max_notional_adv_fraction is not None:
        volumes = [float(v) for v in frame["volume"].astype(float).tolist()]
        adv_usd_by_pos = _trailing_adv_usd_by_pos(
            times, closes, volumes, risk_sizing.adv_window_days
        )

    ob_result = order_block_result or OrderBlockDetector(order_block_params).run(htf_df)
    substeps = build_substeps(df_1m, htf_ms)
    substep_times = [s.time for s in substeps]
    deviation_ema: pd.Series | None = None
    if params.long_max_deviation is not None:
        dev_length = params.long_deviation_gate_ema_length
        dev_frame = emas(htf_df, lengths=(dev_length,), source=params.source)
        deviation_ema = dev_frame[f"ema_{dev_length}"]

    # WAN-119/120: 봉내 밴드(`intrabar_live`·`intrabar_causal`)는 값이 봉 안에서 움직이므로
    # 봉 단위 시리즈로 표현할 수 없다 — 정적 밴드 대신 서브스텝마다 값을 내는
    # `RealtimeBand`를 셋업별로 만들어 쓴다. 두 모드는 밴드 표본으로 현재가를 쓰느냐
    # 직전 서브스텝 종가를 쓰느냐만 다르고, 아래 제약은 똑같이 적용된다.
    deviation = params.deviation_filter
    causal_band_mode = deviation is not None and deviation.band_bar == "intrabar_causal"
    live_band_mode = deviation is not None and (
        deviation.band_bar == "intrabar_live" or causal_band_mode
    )
    if observe_hold_path and not (live_band_mode and not causal_band_mode):
        # 밴드 무너짐 판정은 `probe_limit`(부작용 없는 조회)으로 하는데, 그건 봉내 라이브
        # 밴드에서만 정의된다(인과 모드는 표본이 직전 스텝 종가라 거부 — WAN-328).
        raise ValueError(
            "observe_hold_path는 band_bar='intrabar_live'(채택 진입가)에서만 씁니다(WAN-375)."
        )
    if live_band_mode:
        assert deviation is not None
        mode = deviation.band_bar
        if params.min_rr is not None:
            raise ValueError(
                f"band_bar={mode!r}는 min_rr 게이트를 지원하지 않습니다 — "
                "손익비는 진입가에 달렸는데 진입가가 봉내에 정해지므로 탭 봉 시점에 "
                "판정할 수 없습니다(채택 기본값은 min_rr=None)."
            )
        if params.source != "close":
            raise ValueError(
                f"band_bar={mode!r}는 source='close'만 지원합니다: {params.source!r} — "
                "서브스텝이 공급하는 현재가는 체결 가격이라 hl2 같은 합성 소스의 "
                "실시간 대응값이 없습니다."
            )

    filter_components: tuple[list[float], list[float]] | None = None
    if deviation is not None and not live_band_mode:
        filter_components = ConfluenceStrategy.deviation_filter_components(
            htf_df, deviation, params.source
        )
    line_snapshots = _line_snapshots(params, htf_df)

    # 존폭 필터(WAN-158, 옵트인). 필터도 관측(WAN-376)도 꺼져 있으면(기본) ATR을 아예
    # 계산하지 않으므로 기본 실행은 예전과 비트 단위로 같다 — 관측 절을 빼면 조건이 예전과
    # 글자 그대로 같다. 프레임은 `_prepare_htf`가 정렬한 것 그대로라 측정 모듈
    # (`wan117._FeatureExtractor`)이 읽는 위치와 pos가 일치한다.
    # WAN-376(옵트인 관측): 필터가 꺼져 있어도 **같은 산식의 비율**을 후보에 실으려면 ATR이
    # 필요하다. 값을 싣기만 할 뿐 어떤 판정에도 안 쓰이므로 결과는 그대로다.
    zone_width_atr14: list[float] | None = None
    if params.max_zone_width_atr is not None or observe_zone_width_atr:
        zone_width_atr14 = [
            float(v) for v in atr(frame, length=params.zone_width_atr_length).tolist()
        ]

    effective_oversold = params.rsi_oversold if rsi_oversold is None else rsi_oversold
    effective_overbought = params.rsi_overbought if rsi_overbought is None else rsi_overbought
    effective_gate_mode = params.rsi_gate_mode if rsi_gate_mode is None else rsi_gate_mode
    rsi_seed = rsi_seeder(closes, params.rsi_length)
    # WAN-372 관측 전용 — 안 켜면 만들지도 않아 비용이 0이다.
    macd_seed = macd_seeder(closes, macd_params) if (observe_macd or observe_confirmation) else None
    # 체결률 하향 민감도(WAN-96). rate=0이면 난수를 아예 뽑지 않아 기본 실행은 WAN-95와
    # 비트 단위로 동일하다.
    dropout_rng = random.Random(params.fill_dropout_seed) if params.fill_dropout_rate > 0 else None

    candidates: list[_Candidate] = []
    eligible = 0
    filled = 0
    penetrations = 0
    same_step_take_profits = 0
    dropped = 0
    # WAN-364: `status="cancelled"`는 **무효화 봉에서 난 탭**이라는 뜻이다(그 뒤의 탭은
    # 시그널로 나오지도 않는다 — `strategy/order_blocks.py`). 인과 팔은 그 탭을 받아야
    # 한다: 탭 시점에는 그 봉이 존을 깰지 아직 모른다.
    cancel_mode = params.invalidation_cancel if invalidation_cancel is None else invalidation_cancel
    accept_break_bar_taps = cancel_mode == "bar_close"
    for signal in entry_candidate_signals(ob_result, params, times, closes, time_to_pos):
        if signal.status != "active" and not (
            accept_break_bar_taps and signal.status == "cancelled"
        ):
            continue
        pos = time_to_pos.get(signal.trigger_time)
        if pos is None:
            continue
        ob = signal.order_block
        is_long = ob.direction is OrderBlockDirection.BULLISH
        side = PositionSide.LONG if is_long else PositionSide.SHORT
        if (is_long and not cfg.allow_long) or (not is_long and not cfg.allow_short):
            continue
        if not is_long and not params.short_enabled:
            continue  # WAN-68: 숏 완전 제거 게이트.

        # WAN-126: 다중TF 겹침 캐스케이드(옵트인). `A`(또는 overlap=None)는 상위TF 존을
        # 그대로 쓰고, `B`/`C`는 상위TF 탭 시점(`signal.trigger_time`)에 하위TF 겹침 존을
        # 찾는다 — 없으면 진입하지 않는다(규칙의 핵심). 씨앗 존만 갈아끼우고 아래 볼린저·
        # 오프셋 사슬은 세 팔이 동일하다.
        seed_ob = ob
        refinement_tf: str | None = None
        if overlap is not None and overlap.arm != "A":
            assert zone_provider is not None  # 위 가드가 보장.
            refinement = find_refinement(ob, signal.trigger_time, overlap, zone_provider)
            if refinement is None:
                continue  # 겹침 없음 → 진입하지 않음.
            refinement_tf = refinement.timeframe
            if overlap.arm == "C":
                seed_ob = refinement.zone  # 하위TF 존으로 진입가·손절·1R 재계산.

        limit_price: float | None = params.zone_limit_price(seed_ob)
        if filter_components is not None:
            assert deviation is not None
            anchor_vals, width_vals = filter_components
            d_sign = 1 if is_long else -1
            # WAN-115: `band_bar="prev_closed"`면 직전 확정봉의 밴드를 읽는다 — 탭 봉
            # 자신의 SMA20은 그 봉 종가를 포함하는데 체결은 봉 **내부**라 룩어헤드다.
            band = ConfluenceStrategy.deviation_band_at(
                pos, d_sign, anchor_vals, width_vals, deviation.band_bar
            )
            if band is None:
                continue  # WAN-75: 워밍업 중이라 판정 불가(WAN-115: 구간 첫 봉 포함).
            new_price = deviation_entry_price(d_sign, seed_ob, band)
            if new_price is None:
                continue  # WAN-75: 밴드가 존 전체보다 불리한 쪽 — 진입하지 않음(규칙 3).
            if not deviation.select_only:
                # WAN-131 B팔(`select_only=True`)이면 규칙 3 기각(위 `continue`)만 물려받고
                # 진입가는 존 근단(`limit_price` 초깃값) 그대로 둔다 — 밴드를 선별에만 쓴다.
                limit_price = new_price
        lines = line_snapshots[pos] if line_snapshots is not None else []
        if live_band_mode:
            # WAN-119: 지정가·1R·익절 목표가 전부 봉내 체결 순간에 정해진다 — 탭 봉
            # 시점에는 값이 없다. 지어내지 않고 `None`으로 두고 아래에서 공급자를 만든다.
            limit_price = None
        else:
            # WAN-99: 체결 오프셋은 **볼린저 재산정 뒤에** 얹는다 — WAN-95의 "볼린저가
            # 이긴다" 규칙을 깨지 않기 위해서다. 위 `continue`(밴드가 "진입 없음" 판정)를
            # 지나온 셋업에만 적용되므로 오프셋이 진입 자체를 되살리는 일도 없다. 여기서
            # 확정된 가격이 아래 min_rr 게이트·손절 거리(1R)·익절 목표의 기준이 된다.
            assert limit_price is not None  # live 모드에서만 None이고 여기는 그 반대 갈래다.
            limit_price = params.apply_zone_limit_offset(limit_price, is_long=is_long)
            lines_by_key = {str(i): v for i, v in enumerate(lines)}
            if params.min_rr is not None and not ConfluenceStrategy._passes_min_rr(
                1 if is_long else -1, limit_price, seed_ob, lines_by_key, params.min_rr
            ):
                continue  # WAN-68: 최소 손익비 게이트.
        if is_long and params.long_max_deviation is not None:
            assert deviation_ema is not None
            if not ConfluenceStrategy._passes_deviation_gate(
                pos, closes, deviation_ema.tolist(), params.long_max_deviation
            ):
                continue  # WAN-68: 롱 이격도 게이트.
        observed_width_atr: float | None = None
        if zone_width_atr14 is not None:
            # WAN-158(옵트인): 존폭 ÷ ATR가 문턱보다 넓은 셋업은 주문을 걸지 않는다.
            # ATR은 **직전 확정봉**(pos-1)에서 읽는다 — 탭 봉 자신의 ATR은 그 봉 종가를
            # 알아야 나오므로 룩어헤드다(측정 모듈 `wan117._FeatureExtractor`와 같은 규칙).
            # 판정 대상은 `ob`가 아니라 **`seed_ob`**다: 겹침 캐스케이드 팔 `C`(WAN-126)는
            # 하위TF 존으로 진입·손절하므로 그 존의 폭이 실제로 감수하는 폭이다.
            width_atr = zone_width_atr14[pos - 1] if pos >= 1 else None
            if (
                observe_zone_width_atr
                and width_atr is not None
                and not math.isnan(width_atr)
                and width_atr > 0.0
            ):
                # WAN-376 순수 관측: 필터가 보는 그 비율 그대로. 판정 불가(NaN·비양수)는
                # `None`으로 두고 지어내지 않는다 — 엔진은 그 부류를 기각하므로 후처리
                # 컷도 `None`을 버려야 같은 집합이 된다.
                observed_width_atr = (seed_ob.top - seed_ob.bottom) / width_atr
            if not params.zone_width_filter_passes(seed_ob, width_atr):
                continue

        # 이 셋업의 서브스텝: 탭 봉부터 데이터 끝까지. 단, **탭 봉이 1분봉으로
        # 커버돼야** 한다 — 탭 봉의 상위TF 슬롯에 1분봉이 없으면(미커버·갭) 이
        # 셋업은 평가에서 제외한다(이슈 WAN-41의 "1분봉이 없는 구간 제외" 폴백).
        start = bisect.bisect_left(substep_times, signal.trigger_time)
        # WAN-203 성능: `substeps[start:]`로 잘라 넘기면 후보마다 수백만 서브스텝을 복사해
        # 15m·긴 창이 초선형으로 느려진다(list_subscript 핫스팟). 전체 리스트 + `start`
        # 오프셋만 넘기고 시뮬레이터가 그 번호부터 순회한다 — 비트 단위로 동일하다.
        if start >= len(substeps):
            continue
        tap_htf = (signal.trigger_time // htf_ms) * htf_ms
        if substeps[start].htf_bar_time != tap_htf:
            continue  # 탭 봉에 1분봉 커버 없음 → 평가 제외.

        stop_price = seed_ob.bottom if is_long else seed_ob.top
        if stop_loss_override is not None and limit_price is not None:
            # WAN-133: 손절 참조가를 존 무효화 경계에서 떼어 외부 규칙(예: ATR 고정 거리)이
            # 정한다. 여기는 **정적 경로**(탭 봉에 진입가가 확정된 경우)이고, 봉내 라이브
            # 밴드는 `limit_price is None`이라 이 블록을 건너뛴 뒤 체결 순간에 같은 훅을
            # 부른다(WAN-143 `_IntrabarLiveLimit.resolve_exits`). None이면 유효한 장벽을
            # 못 만든 것이라 이 셋업을 제외한다.
            new_stop = stop_loss_override(
                StopLossContext(
                    is_long=is_long,
                    entry_price=limit_price,
                    default_stop=stop_price,
                    trigger_time=signal.trigger_time,
                    order_block=seed_ob,
                )
            )
            if new_stop is None:
                continue
            stop_price = new_stop
        if limit_price is None:
            tp_price = None  # live 밴드: 익절은 체결 순간 산출(위 가드가 오버라이드를 막는다).
        elif take_profit_override is not None:
            # WAN-137 Phase 2: 익절 목표를 외부 규칙(저항 OB)이 정한다. 진입·체결 판정은
            # 익절과 무관하므로 후보·체결 집합은 기본 익절과 같고 청산만 달라진다.
            tp_price = take_profit_override(
                TakeProfitContext(
                    is_long=is_long,
                    entry_price=limit_price,
                    stop_price=stop_price,
                    trigger_time=signal.trigger_time,
                    order_block=seed_ob,
                )
            )
        else:
            tp_price = _resolve_take_profit(params, is_long, limit_price, stop_price, lines)

        cut = bisect.bisect_left(times, substeps[start].htf_bar_time)
        rsi_state = rsi_seed.seed(cut)
        macd_state = macd_seed.seed(cut) if (macd_seed is not None and observe_macd) else None
        live_limit: _IntrabarLiveLimit | None = None
        if live_band_mode:
            assert deviation is not None
            # 탭 봉 **직전까지의** 확정봉으로 시딩한다 — 탭 봉 종가를 넣는 순간 그것이
            # 곧 WAN-115가 잡아낸 룩어헤드다. 20번째 표본 자리는 현재가 몫으로 비운다.
            #
            # WAN-120 인과 모드의 지연선은 셋업 **직전 1분봉 종가**로 시딩한다 — 첫 분이
            # 시작될 때 봇이 이미 알던 마지막 가격이다. 비워 두면 첫 분에만 주문이 없어
            # `intrabar_live`와 체결 기회가 어긋나고, 그 차이가 밴드 표본 차이로 오인된다.
            pending = float(substeps[start - 1].close) if causal_band_mode and start > 0 else None
            live_limit = _IntrabarLiveLimit(
                band=RealtimeBand.seed_from_closed(closes, deviation, end=cut),
                order_block=seed_ob,
                is_long=is_long,
                params=params,
                stop_price=stop_price,
                lines=lines,
                trigger_time=signal.trigger_time,
                take_profit_override=take_profit_override,
                stop_loss_override=stop_loss_override,
                pending_price=pending,
                causal=causal_band_mode,
            )
        # WAN-100 갭A: 첫 탭 면제는 `tap_index`를 아는 여기서만 판정할 수 있다 —
        # 시뮬레이터는 셋업 하나만 보므로 몇 번째 탭인지 모른다. A안
        # (`ConfluenceStrategy._evaluate_entry`)과 같은 조건이며, 병합 존이면
        # `signal.tap_index`가 이미 병합 존 기준으로 매겨져 있다(WAN-81 §5).
        first_tap_free = effective_gate_mode == "first_tap_free" and signal.tap_index == 0
        invalidation_at = (
            invalidation_cutoff(ob.break_time, htf_ms=htf_ms, mode=cancel_mode)
            if params.use_order_block_stop
            else None
        )
        outcome = simulate_zone_limit_trade(
            direction=ob.direction,
            limit_price=limit_price,
            live_limit=live_limit,
            stop_price=stop_price,
            substeps=substeps,
            start=start,
            rsi_state=rsi_state,
            rsi_oversold=effective_oversold,
            rsi_overbought=effective_overbought,
            take_profit_price=tp_price,
            limit_valid_bars=params.limit_valid_bars,
            invalidation_time=invalidation_at,
            cancel_on_condition_fail=params.cancel_limit_on_condition_fail,
            stop_before_tp=params.stop_before_take_profit,
            rsi_gate_mode=effective_gate_mode,
            rsi_neutral_band=params.rsi_neutral_band,
            penetration_bps=params.fill_penetration_bps,
            first_tap_free=first_tap_free,
            stop_slippage_alpha=stop_slippage_alpha,
            limit_stop_nonfill=limit_stop_nonfill,
            partial_take_profit_r=partial_take_profit_r,
            partial_take_profit_fraction=partial_take_profit_fraction,
            breakeven_after_partial=breakeven_after_partial,
            observe_path_fill=observe_path_fill and live_limit is not None,
            no_same_step_tp=no_same_step_tp,
            no_same_step_tp_minutes=no_same_step_tp_minutes,
            macd_state=macd_state,
            observe_hold_path=observe_hold_path,
            hold_path_target_r=hold_path_target_r,
        )

        confirmation: ConfirmationProbe | None = None
        if (
            observe_confirmation
            and macd_seed is not None
            and outcome.entry_time is not None
            and outcome.entry_price is not None
        ):
            # WAN-383 §0: 시뮬레이터가 청산에서 멈추므로 트리거 시각은 **별도로** 훑어야
            # 안다. 시뮬레이터가 굴린 상태가 아니라 같은 `cut`의 **새 사본**을 준다.
            confirmation = scan_confirmation(
                substeps,
                start,
                macd_state=macd_seed.seed(cut),
                entry_time=outcome.entry_time,
                entry_price=outcome.entry_price,
                invalidation_time=invalidation_at,
            )

        if not outcome.order_rested:
            if unrested_sink is not None:
                # WAN-375 순수 관측: 체결률 분모에서 빠지는 탭도 「그 탭에서 진입이 없었다」의
                # 한 갈래라 따로 센다(분모 규약은 그대로 둔다).
                unrested_sink.append(
                    UnrestedTap(
                        trigger_time=signal.trigger_time,
                        tap_index=signal.tap_index,
                        zone_key=signal.zone_key,
                    )
                )
            # WAN-119: live 밴드가 이 셋업에 **끝까지 주문을 걸지 못했다**(워밍업이거나
            # 밴드가 줄곧 존보다 불리 = WAN-75 규칙 3). 정적 모드는 같은 셋업을 탭 봉에서
            # `continue`로 걸러내 분모(eligible)에 넣지 않으므로, 여기서도 세지 않아야
            # 체결률이 모드 간 같은 것을 잰다.
            continue

        eligible += 1
        is_filled = (
            outcome.filled and outcome.entry_time is not None and outcome.entry_price is not None
        )
        # 큐 근사(WAN-96): 낙관적 모델이 "체결"이라 본 셋업을 일정 비율로 탈락시킨다.
        # 탈락한 셋업은 거래가 되지 않으므로 단일 포지션 슬롯이 비어 다른 셋업이 그
        # 자리를 채울 수 있다 — 실거래에서 미체결이 다음 기회를 여는 것과 같다.
        is_dropped = (
            is_filled
            and dropout_rng is not None
            and dropout_rng.random() < params.fill_dropout_rate
        )
        if is_dropped:
            is_filled = False
            dropped += 1
        if setup_sink is not None:
            setup_sink.append(
                SetupDiagnostic(
                    trigger_time=signal.trigger_time,
                    tap_bar_time=tap_htf,
                    tap_close=closes[pos],
                    side=side,
                    # WAN-119 live 모드엔 상수 주문 가격이 없다 — 체결됐으면 그때 걸려
                    # 있던 실제 가격, 아니면 `None`(지어내지 않는다).
                    limit_price=limit_price if limit_price is not None else outcome.entry_price,
                    stop_price=stop_price,
                    filled=is_filled,
                    dropped=is_dropped,
                    status=outcome.status,
                    tap_index=signal.tap_index,
                    zone_key=signal.zone_key,
                    # WAN-295: 셋업 단위 라이브 조인 키. 씨앗 존(겹침 캐스케이드)이 아니라
                    # **원본 존**의 시각을 싣는다 — 라이브 장부의 `zone_start_time`도 원본
                    # 오더블록 기준이라 두 축이 같은 존을 가리켜야 조인이 성립한다.
                    zone_start_time=ob.start_time,
                    zone_confirmed_time=ob.confirmed_time,
                    # WAN-328: 손절폭의 구조적 천장(진입가는 존 안, 손절은 존 경계).
                    zone_height=abs(float(ob.top) - float(ob.bottom)),
                    path_fill_price=outcome.path_fill_price,
                    zone_width_atr=observed_width_atr,
                )
            )
        if not is_filled or outcome.entry_time is None or outcome.entry_price is None:
            continue

        filled += 1
        penetration = False
        same_step_tp = False
        if outcome.status is ZoneLimitStatus.FILLED_EXITED:
            assert outcome.exit_time is not None and outcome.exit_price is not None
            exit_time, exit_price = outcome.exit_time, outcome.exit_price
            reason = (
                _EXIT_REASON[outcome.exit_reason] if outcome.exit_reason else ExitReason.STOP_LOSS
            )
            # 관통: 같은 1분 스텝에서 진입 + 손절(낙관 편향 감사, WAN-46).
            if reason is ExitReason.STOP_LOSS and exit_time == outcome.entry_time:
                penetration = True
                penetrations += 1
            # 그 거울: 같은 1분 스텝에서 진입 + **익절**(WAN-336). 순수 관측이라 아래
            # `_Candidate`에 라벨로만 실리고 체결·청산·손익 어디에도 안 쓰인다.
            elif is_same_step_take_profit(outcome.entry_time, exit_time, reason):
                same_step_tp = True
                same_step_take_profits += 1
        else:
            # 데이터 종료까지 보유 → 마지막 1분봉 종가로 강제 청산. `setup_substeps`가 끝까지
            # 가는 슬라이스였으므로 그 마지막 원소 = 전체 `substeps[-1]`(WAN-203 무복사 후 동일).
            exit_time, exit_price = substeps[-1].time, substeps[-1].close
            reason = ExitReason.END_OF_DATA
        candidates.append(
            _Candidate(
                side=side,
                entry_time=outcome.entry_time,
                entry_price=outcome.entry_price,
                exit_time=exit_time,
                exit_price=exit_price,
                reason=reason,
                # WAN-143: live 밴드는 손절도 체결 순간에 정해질 수 있다(오버라이드).
                # 시뮬레이터가 실제로 쓴 값을 돌려주므로 1R 사이징이 그것과 일치한다.
                stop_price=outcome.stop_price if outcome.stop_price is not None else stop_price,
                # WAN-346: 익절 목표도 시뮬레이터가 실제로 쓴 값 그대로(순수 관측).
                take_profit_price=outcome.take_profit_price,
                penetration=penetration,
                same_step_take_profit=same_step_tp,
                # WAN-364 순수 관측: 채택 팔에서는 정의상 항상 거짓이다(그 봉의 주문은
                # 봉 시작부터 취소된 것으로 보므로 체결 자체가 없다).
                entry_after_invalidation=(
                    ob.break_time is not None and outcome.entry_time >= ob.break_time
                ),
                order_block=ob,
                tap_index=signal.tap_index,
                zone_key=signal.zone_key,
                # WAN-376 순수 관측 — 안 켜면 `None`이라 예전과 비트 단위로 같다.
                zone_width_atr=observed_width_atr,
                # WAN-372 순수 관측 — 안 켜면 `None`이라 예전과 비트 단위로 같다.
                macd_hist=outcome.macd_hist,
                macd_hist_prev=outcome.macd_hist_prev,
                # WAN-383 순수 관측 — 안 켜면 `None`이라 예전과 비트 단위로 같다.
                confirmation=confirmation,
                trigger_time=signal.trigger_time,
                mfe_r=outcome.mfe_r,
                mae_r=outcome.mae_r,
                # WAN-375 순수 관측 — 안 켜면 `None`이라 예전과 비트 단위로 같다.
                hold_path=outcome.hold_path,
                partial_exits=outcome.partial_exits,
                exit_at_breakeven=outcome.exit_at_breakeven,
                exit_extreme=outcome.exit_extreme,
                refinement_tf=refinement_tf,
                # WAN-244: 탭 봉 pos의 룩어헤드-안전 ADV. 상한이 꺼져 있으면 None(무시).
                adv_usd=adv_usd_by_pos[pos] if adv_usd_by_pos is not None else None,
            )
        )

    stats = ZoneLimitStats(
        eligible=eligible,
        filled=filled,
        penetrations=penetrations,
        same_step_take_profits=same_step_take_profits,
        dropped=dropped,
    )
    return candidates, stats


# --------------------------------------------------------------------------- #
# WAN-383 §0 — 확인 진입 트리거 관측 (옵트인 · 순수 관측)
# --------------------------------------------------------------------------- #

#: 팔 `C`(고정 오프셋)의 사다리를 어디까지 기록할지 — 진입가 대비 상대 상한.
#: 이보다 더 올라간 뒤의 고점은 어떤 그럴듯한 오프셋도 이미 지난 뒤라 기록해도 안 쓰인다.
CONFIRMATION_MAX_OFFSET = 0.05
#: 사다리 기록의 상대 해상도(1bp) — 이보다 촘촘한 신고점은 같은 칸으로 본다.
#: 사다리 길이를 `ln(1.05)/1e-4 ≈ 488`로 묶으면서 오프셋 조회 오차를 1bp 안으로 가둔다.
CONFIRMATION_LADDER_STEP = 1e-4


@dataclass(frozen=True)
class ConfirmationProbe:
    """한 체결 셋업의 「확인 진입 트리거가 언제 왔나」 관측 (WAN-383 §0).

    **순수 관측이다** — 체결·청산·손익 어디에도 쓰이지 않고, 켜도 후보 집합과 숫자가 하나도
    안 움직인다(`mfe_r` WAN-90 · `exit_extreme` WAN-276 · `path_fill_price` WAN-328 ·
    `zone_width_atr` WAN-376과 같은 부류). 안 켜면 항상 `None`이라 예전 CSV가 비트 재현된다.

    🚨 **이 관측이 필요한 이유는 시뮬레이터가 청산에서 멈추기 때문이다.** WAN-383 §1이 묻는
    것은 *「트리거가 왔을 때 기준 팔은 이미 나갔는가」*라, **청산 이후**까지 봐야 답이 나온다.
    그래서 시뮬레이션과 **별도로** 탭부터 존 무효화까지 한 번 더 훑는다(대기 길이는
    파라미터가 아니라 「존 무효화까지」 하나다 — 사용자 확인).

    세 팔의 트리거를 한 번에 잰다:

    | 팔 | 트리거 | 이 레코드 |
    | -- | -- | -- |
    | `1` | 상위TF 봉이 **연한 빨강으로 마감** | `bar_close_time` · `bar_close_price` |
    | `2` | 진한 빨강을 벗어나는 가격 `P*` 터치 | `cross_time` · `cross_price` |
    | `C` | 진입가 대비 **고정 오프셋** 터치 | `rise_ladder`(오프셋을 나중에 고르려고) |

    📌 팔 `C`의 오프셋은 **팔 `2`의 평균 거리에 맞춰야** 하는데 그 평균은 전수를 다 재야
    나온다. 그래서 오프셋 하나를 미리 박지 않고 **신고점 사다리**를 싣는다 — 어떤 오프셋이든
    `first_touch(사다리, 수준)`로 정확히(1bp 해상도) 답이 나오므로 격자를 두 번 돌 필요가 없다.
    """

    entry_time: int
    """기준 팔의 체결 시각 — 트리거 시각을 비교할 원점이자 사다리의 기준 시점."""
    entry_price: float
    """기준 팔의 체결가 — 사다리 수준(`진입가 × (1 + 오프셋)`)의 분모."""
    bar_close_time: int | None = None
    """팔 `1` 트리거 시각 = **연한 빨강으로 마감한 첫 상위TF 봉**의 다음 봉 첫 1분 스텝 시각.

    ⚠️ 「탭 봉의 다음 봉부터」가 아니라 **탭 봉의 마감부터** 센다 — 탭 봉이 연한 빨강으로
    닫히면 그것이 가장 이른 확인이고, 그 봉을 건너뛰면 규칙이 근거 없이 한 봉 늦어진다.
    """
    bar_close_price: float | None = None
    """그 봉의 확정 종가 = 팔 `1`의 진입가(시장가 진입)."""
    cross_time: int | None = None
    """팔 `2` 트리거 시각 — `P*`를 처음 터치한 1분 스텝."""
    cross_price: float | None = None
    """그 순간의 `P*`(원값). 이미 그 위였으면 현재가보다 **아래**일 수 있다."""
    cross_ref_price: float | None = None
    """트리거 직전의 현재가(직전 스텝 종가, 없으면 체결가).

    🚨 `cross_price <= cross_ref_price`이면 **가격이 오르지 않았는데 발동한 것**이다 —
    시그널선 따라잡기(EMA 산수)이지 반등 확인이 아니다. WAN-383 §1의 열 하나이고, 그
    부류의 실제 진입가는 `P*`가 아니라 `max(P*, 현재가)`다."""
    rise_ladder: tuple[tuple[int, float], ...] = ()
    """체결 이후 **신고점**의 (시각, 가격) 사다리 — 팔 `C`의 첫 터치를 어떤 오프셋으로든
    되짚을 수 있게 한다. 진입가 × (1 + `CONFIRMATION_MAX_OFFSET`)에서 끊고 1bp로 성글게 한다."""
    scan_end_time: int = 0
    """실제로 훑은 마지막 1분 스텝 시각."""
    window_closed: bool = False
    """훑기가 **데이터가 끝나서**가 아닌 이유로 끝났는가 — 즉 「트리거가 안 왔다」가 뜻을
    갖는가.

    참인 경우 둘: 존 무효화까지 다 봤거나(대기 창이 실제로 닫혔다), 세 팔이 전부 결판나
    더 볼 것이 없었다. 거짓이면 **창 오른쪽이 잘린 것**이라 그 셋업의 「안 옴」은 「끝까지
    안 왔다」가 아니라 「아직 모른다」다."""

    def first_touch(self, offset: float) -> tuple[int, float] | None:
        """진입가 대비 `offset`(상대) 위를 처음 터치한 (시각, 수준). 못 닿았으면 `None`.

        `offset`이 `CONFIRMATION_MAX_OFFSET`을 넘으면 사다리가 그 위를 기록하지 않았으므로
        **답을 지어내지 않고 `None`**을 낸다(못 닿은 것과 구분되지 않으니 호출부가 가드한다).
        """
        level = self.entry_price * (1.0 + offset)
        for time_ms, high in self.rise_ladder:
            if high >= level:
                return time_ms, level
        return None


def scan_confirmation(
    substeps: Sequence[SubStep],
    start: int,
    *,
    macd_state: RealtimeMacd,
    entry_time: int,
    entry_price: float,
    invalidation_time: int | None,
    max_offset: float = CONFIRMATION_MAX_OFFSET,
) -> ConfirmationProbe:
    """탭부터 존 무효화까지 훑어 세 팔의 트리거 시각을 잰다 (WAN-383 §0 · 순수 관측).

    `macd_state`는 **탭 봉 직전까지로 시딩된 사본**이어야 한다(`simulate_zone_limit_trade`에
    넘기는 것과 같은 것 — 시뮬레이터가 자기 사본을 굴리므로 여기엔 별도 사본을 준다). 상위TF
    봉 커밋은 시뮬레이터와 **글자 그대로 같은 자리**에서 한다(`step.htf_bar_time`이 바뀌는
    순간, 직전 봉의 마지막 종가로) — 두 경로가 어긋나면 색이 체결 순간의 색과 갈라진다.

    ⚠️ 트리거 판정은 **체결 스텝(포함)부터** 한다. 그 1분 안의 순서(체결이 먼저인지 반등이
    먼저인지)는 1분봉이 모르지만, 기준 팔의 익절 판정이 이미 같은 낙관 위에 서 있으므로
    (WAN-336) 같은 자를 쓴다 — 대신 호출부가 「같은 1분」 건수를 따로 세어 보인다.
    """
    macd = macd_state.copy()
    current_htf = substeps[start].htf_bar_time
    running_close: float | None = None
    bar_close_time: int | None = None
    bar_close_price: float | None = None
    cross_time: int | None = None
    cross_price: float | None = None
    cross_ref_price: float | None = None
    ladder: list[tuple[int, float]] = []
    ladder_cap = entry_price * (1.0 + max_offset)
    last_high = 0.0
    prev_close: float | None = None
    scan_end = substeps[start].time
    window_closed = False

    # WAN-484: `islice(substeps, start, None)`은 복사는 없지만 앞의 `start`개를 하나씩
    # 넘긴다(후보마다 O(start)). 번호로 바로 시작한다 — 같은 순서 · 같은 원소라 비트 동일.
    for step_index in range(start, len(substeps)):
        step = substeps[step_index]
        if invalidation_time is not None and step.time >= invalidation_time:
            window_closed = True
            break
        if step.htf_bar_time != current_htf:
            if running_close is not None:
                hist_before = macd.closed_hist
                macd.commit(running_close)
                if (
                    bar_close_time is None
                    and step.time >= entry_time
                    and hist_before is not None
                    and macd.closed_hist is not None
                    and macd.ready
                    and macd_color(macd.closed_hist, hist_before) is MacdColor.WEAK_RED
                ):
                    # 팔 `1`: 그 봉이 **연한 빨강으로 닫혔다**. 진입가는 그 확정 종가이고,
                    # 시각은 그 사실을 알 수 있는 첫 순간 = 다음 봉의 첫 1분 스텝이다.
                    bar_close_time = step.time
                    bar_close_price = running_close
            current_htf = step.htf_bar_time
        scan_end = step.time
        if step.time >= entry_time:
            if cross_time is None:
                p_star = macd.strong_red_exit_price()
                if p_star is not None and step.high >= p_star:
                    cross_time = step.time
                    cross_price = p_star
                    cross_ref_price = prev_close if prev_close is not None else entry_price
            if step.high > last_high:
                last_high = step.high
                if not ladder or step.high >= ladder[-1][1] * (1.0 + CONFIRMATION_LADDER_STEP):
                    ladder.append((step.time, step.high))
        prev_close = running_close = step.close
        if (
            cross_time is not None
            and bar_close_time is not None
            and ladder
            and ladder[-1][1] >= ladder_cap
        ):
            # 세 팔이 전부 결판났다 — 더 훑어도 기록할 것이 없다. 「안 옴」이 없으므로
            # 창 오른쪽 절단 걱정도 없다(그래서 `window_closed`가 참이다).
            window_closed = True
            break

    return ConfirmationProbe(
        entry_time=entry_time,
        entry_price=entry_price,
        bar_close_time=bar_close_time,
        bar_close_price=bar_close_price,
        cross_time=cross_time,
        cross_price=cross_price,
        cross_ref_price=cross_ref_price,
        rise_ladder=tuple(ladder),
        scan_end_time=scan_end,
        window_closed=window_closed,
    )


def _seed_rsi(
    params: ConfluenceParams, times: list[int], closes: list[float], first_htf: int
) -> RealtimeRsi:
    """탭 봉(first_htf) **직전까지**의 확정봉 종가로 시딩한 실시간 RSI 상태."""
    cut = bisect.bisect_left(times, first_htf)
    return RealtimeRsi.seed_from_closed(closes[:cut], length=params.rsi_length)


S = TypeVar("S")

#: 체크포인트 간격(WAN-484). 이 봉 수마다 상태 사본을 하나씩 남긴다 — 과거 지점으로 돌아가는
#: 시딩은 가장 가까운 체크포인트에서 최대 `_SEED_CHECKPOINT_STRIDE - 1`번만 커밋하면 된다.
#: 값은 결과에 영향이 없다(어느 간격이든 같은 접두사를 같은 순서로 커밋한다) — 메모리와
#: 재커밋 수의 교환일 뿐이다(6년 15m ≈ 21만 봉 → 사본 약 820개).
_SEED_CHECKPOINT_STRIDE = 256


class CheckpointSeeder(Generic[S]):
    """확정봉 종가 접두사 `closes[:cut]`로 시딩한 지표 상태를 내는 공용 시더 (WAN-78 → WAN-484).

    재귀 지표(RSI의 Wilder RMA · MACD의 EMA)는 창이 없어 상태가 처음부터의 모든 표본에
    의존한다 — 셋업마다 0부터 재커밋하면 O(신호수 × n)이다. 옛 증분 시더(WAN-78)는
    「`cut`이 지금까지 커밋한 지점 이상이면 이어서 커밋, 미만이면 처음부터」였는데, 존
    목록이 **최신이 앞**(`strategy/order_blocks.py`의 `insert(0, …)`)이라 시그널이 시간
    역순으로 와서 거의 매번 처음부터 다시 돌았다(실측 867회 중 861회).

    이제 앞으로 굴러가는 동안 `_SEED_CHECKPOINT_STRIDE` 봉마다 상태 **사본**을 남기고, 과거
    지점은 가장 가까운 앞 체크포인트에서 이어서 커밋한다. 어느 경로든 결과는
    `closes[:cut]`을 처음부터 순서대로 커밋한 것과 **정확히 같다** — 커밋은 같은 접두사를
    같은 순서로 밟는 결정적 연산이고, 체크포인트는 그 중간 상태의 사본일 뿐이다.

    `seed()`는 언제나 **사본**을 낸다 — 시뮬레이터가 반환값을 굴리므로 다음 시그널의
    시딩이 오염되면 안 된다. `commits`는 지금까지 한 커밋 수다(회귀 테스트가 「처음부터
    다시 돌지 않는다」를 횟수로 잰다).
    """

    def __init__(
        self,
        closes: Sequence[float],
        fresh: Callable[[], S],
        clone: Callable[[S], S],
        commit: Callable[[S, float], None],
        *,
        stride: int = _SEED_CHECKPOINT_STRIDE,
    ) -> None:
        if stride < 1:
            raise ValueError(f"stride는 1 이상이어야 합니다: {stride}")
        self._closes = closes
        self._clone = clone
        self._commit = commit
        self._stride = stride
        self._state = fresh()
        self._committed = 0
        #: `_checkpoints[j]` = `closes[: j * stride]`를 커밋한 상태의 사본.
        self._checkpoints: list[S] = [clone(self._state)]
        self.commits = 0

    def seed(self, cut: int) -> S:
        cut = max(0, min(cut, len(self._closes)))
        if cut >= self._committed:
            while self._committed < cut:
                self._commit(self._state, float(self._closes[self._committed]))
                self._committed += 1
                self.commits += 1
                if self._committed % self._stride == 0:
                    self._checkpoints.append(self._clone(self._state))
            return self._clone(self._state)
        base = cut // self._stride
        state = self._clone(self._checkpoints[base])
        for i in range(base * self._stride, cut):
            self._commit(state, float(self._closes[i]))
            self.commits += 1
        return state


def _rsi_commit(state: RealtimeRsi, close: float) -> None:
    state.commit(close)


def _macd_commit(state: RealtimeMacd, close: float) -> None:
    state.commit(close)


def rsi_seeder(closes: Sequence[float], length: int) -> CheckpointSeeder[RealtimeRsi]:
    """RSI 시더 — `RealtimeRsi.seed_from_closed(closes[:cut], length)`와 같은 상태를 낸다."""
    return CheckpointSeeder(
        closes,
        fresh=lambda: RealtimeRsi(length=length),
        clone=copy.copy,
        commit=_rsi_commit,
    )


def macd_seeder(
    closes: Sequence[float], params: MacdParams = DEFAULT_MACD_PARAMS
) -> CheckpointSeeder[RealtimeMacd]:
    """MACD 시더(WAN-372) — `RealtimeMacd.seed_from_closed(closes, params, end=cut)`와 같다."""
    return CheckpointSeeder(
        closes,
        fresh=lambda: RealtimeMacd(params=params),
        clone=RealtimeMacd.copy,
        commit=_macd_commit,
    )


def sequence_with_candidates(
    candidates: list[_Candidate],
    cfg: BacktestConfig,
    funding_rates: Sequence[FundingRate] | None = None,
) -> list[tuple[_Candidate, Trade]]:
    """시퀀싱 + 비용 반영 결과를 **원본 셋업과 짝지어** 반환한다.

    본체는 `_sequence_and_cost`와 같고, 거래를 낸 셋업이 무엇이었는지를 함께 돌려준다 —
    사후 분석(예: WAN-104의 오프셋 증분 거래 분해)이 `Trade`를 원본 셋업·오더블록에
    조인해야 하는데, `Trade`에는 그 링크가 없기 때문이다. 진입 시각으로 역매칭하면
    같은 시각에 두 셋업이 있을 때 조용히 어긋나므로 시퀀서가 직접 짝을 알려준다.

    분해용 함수를 따로 두지 않고 시퀀싱을 **여기 한 곳에만** 두는 이유: 리포트가 같은
    규칙을 복제하면 그 복제본이 본체와 갈라진다(WAN-77의 사본은 실제로 `funding_rates`를
    빠뜨린 채 남아 있다 — 펀딩 배선이 WAN-91에서 뒤늦게 들어왔기 때문이다).
    """
    ordered = sorted(candidates, key=lambda c: (c.entry_time, c.exit_time))
    cash = cfg.initial_capital
    busy_until = -1
    paired: list[tuple[_Candidate, Trade]] = []
    for cand in ordered:
        if cand.entry_time < busy_until:
            continue
        trade = _to_trade(cand, cash, cfg, funding_rates)
        if trade is None:
            continue
        cash += trade.realized_pnl
        busy_until = cand.exit_time
        paired.append((cand, trade))
    return paired


def _sequence_and_cost(
    candidates: list[_Candidate],
    cfg: BacktestConfig,
    funding_rates: Sequence[FundingRate] | None = None,
) -> list[Trade]:
    """동시 1포지션 제약으로 셋업을 시간순 배치하고 비용 모델로 `Trade`를 만든다.

    진입 시각 오름차순으로 훑으며, 직전 포지션의 청산 시각 이후에 진입하는 셋업만
    채택한다(겹치면 스킵 — WAN-23의 단일 포지션 규칙). 사이징 자본은 A안 엔진과
    동일하게 진행 중 현금을 쓴다. `funding_rates`를 주면 보유 구간 펀딩비를 A안
    엔진과 같은 산식으로 손익에서 차감한다(WAN-95).
    """
    return [trade for _, trade in sequence_with_candidates(candidates, cfg, funding_rates)]


def _to_trade(
    cand: _Candidate,
    equity: float,
    cfg: BacktestConfig,
    funding_rates: Sequence[FundingRate] | None = None,
    open_notional: float = 0.0,
) -> Trade | None:
    """공용 비용 모델로 셋업을 `Trade`로 변환한다(WAN-37).

    B안은 **지정가(메이커) 진입**이므로 진입에는 슬리피지가 붙지 않고 메이커 수수료가
    적용된다 — 다만 그 유동성은 후보가 `entry_liquidity`로 들고 온다(WAN-386: 확인 진입
    팔은 올라갈 때 발동하는 트리거라 **테이커**다). 기본값이 메이커라 예전과 비트 동일.
    청산은 **사유별로 갈린다**(WAN-370): 익절(부분 익절 포함)은 목표가를 미리
    아는 청산이라 지정가 reduce-only = **메이커(슬리피지 0)**, 손절·만료·데이터 종료는
    시장가 성격이라 **테이커(수수료+슬리피지)** 다. 분기는 `cfg.exit_liquidity` 한 곳에
    있고, 옛 동작(익절도 테이커)은 `harness.LEGACY_TAKE_PROFIT_LIQUIDITY`로 고정한다.

    보유 구간 `[진입시각, 청산시각)`의 펀딩비는 A안 엔진(`BacktestEngine._funding_cost`)
    과 동일하게 진입 명목가 기준으로 산출해 실현손익에서 뺀다(WAN-95). 반익절 래더
    (WAN-323, 옵트인)로 부분 청산이 있으면 명목이 도중에 줄므로 구간을 나눠 각 구간의
    잔량 명목으로 매긴다 — 래더를 안 켜면 구간이 하나라 예전과 비트 단위로 같다.

    ⚠️ **부분 청산도 전량 익절과 같은 취급**이다(WAN-370 이후 둘 다 메이커) — 래더는
    청산이 2회라 **수수료가 늘고**, 그 비용이 표에 그대로 드러나는 것이 WAN-323 §3-3의
    요구다. 그 성질은 요율이 내려가도 유지된다(2회 × 2bp > 1회 × 2bp).

    `open_notional`(WAN-103)은 이미 열린 포지션들의 명목 합이다. 명목 상한이 포트폴리오
    전체에 걸리므로 사이징이 그 여유분만 새 포지션에 배정한다 — 동시 1포지션 경로는
    항상 0을 넘기므로 예전과 동일하다.
    """
    side = cand.side
    is_long = side is PositionSide.LONG
    costs = cfg.cost_model
    # WAN-386: 진입 유동성은 후보가 들고 온다 — 기본값이 메이커라 예전과 비트 단위로 같다.
    entry_liquidity = cand.entry_liquidity
    entry_fill = costs.entry_fill(cand.entry_price, is_long=is_long, liquidity=entry_liquidity)
    if cfg.risk_sizing is not None:
        qty = position_size(
            equity=equity,
            entry_price=entry_fill,
            stop_price=cand.stop_price,
            params=cfg.risk_sizing,
            open_notional=open_notional,
            # WAN-244 유동성 한도: 후보가 실은 룩어헤드-안전 ADV를 넘긴다. 상한이 꺼져 있거나
            # (`max_notional_adv_fraction=None`) ADV가 없으면(`None`) 사이징이 무시한다.
            adv_usd=cand.adv_usd,
        )
        if qty <= 0.0:
            return None
    else:
        # 고정 비율 사이징에는 레버리지가 없다(`position_size`를 타지 않으므로 clamp도 없다).
        # 포트폴리오 실행에서 명목 상한을 거는 건 시퀀서 쪽 `_notional_cap`이며, 여기서
        # 또 다른 규칙으로 clamp하면 두 상한이 갈라진다 — 그래서 이 경로는 `open_notional`을
        # 보지 않는다(WAN-65가 경고하는 대로 이 모드 자체가 리스크 정규화되지 않은 경로다).
        qty = (equity * cfg.position_fraction) / entry_fill
    entry_notional = entry_fill * qty
    entry_fee = costs.fee(entry_notional, entry_liquidity)

    # WAN-323: 부분 청산(있으면)을 먼저 체결시키고 **잔량**으로 최종 청산한다. 래더를
    # 안 켜면 `partial_exits`가 비어 있어 아래 루프가 돌지 않고 remaining == qty라
    # 예전 식과 글자 그대로 같다.
    fills: list[TradeFill] = []
    gross = 0.0
    remaining = qty
    for partial in cand.partial_exits:
        part_qty = min(qty * partial.fraction, remaining)
        if part_qty <= 0.0:
            continue
        part_reason = _EXIT_REASON[partial.reason]
        # WAN-370: 청산 유동성은 **사유별**로 갈린다(익절=지정가, 손절=시장가). 분기 자체는
        # `cfg.exit_liquidity` 한 곳에만 있다 — 여기서 `Liquidity.TAKER`를 그대로 쓰면
        # 「부분 익절도 지정가」라는 결정이 라벨로만 남는다.
        part_liquidity = cfg.exit_liquidity(part_reason)
        part_fill = costs.exit_fill(partial.price, is_long=is_long, liquidity=part_liquidity)
        part_fee = costs.fee(part_fill * part_qty, part_liquidity)
        gross += side.sign * (part_fill - entry_fill) * part_qty
        fills.append(
            TradeFill(
                time=partial.time,
                price=part_fill,
                quantity=part_qty,
                fee=part_fee,
                reason=part_reason,
            )
        )
        remaining -= part_qty
    exit_liquidity = cfg.exit_liquidity(cand.reason)
    exit_fill = costs.exit_fill(cand.exit_price, is_long=is_long, liquidity=exit_liquidity)
    exit_fee = costs.fee(exit_fill * remaining, exit_liquidity)
    gross += side.sign * (exit_fill - entry_fill) * remaining
    fills.append(
        TradeFill(
            time=cand.exit_time,
            price=exit_fill,
            quantity=remaining,
            fee=exit_fee,
            reason=cand.reason,
        )
    )
    total_exit_fee = sum(f.fee for f in fills)
    funding_cost = _funding_cost_for(cand, entry_notional, cfg, funding_rates)
    realized = gross - entry_fee - total_exit_fee - funding_cost
    return Trade(
        side=side,
        entry_time=cand.entry_time,
        entry_price=entry_fill,
        quantity=qty,
        entry_fee=entry_fee,
        # WAN-396: 체결가·수수료를 만든 그 유동성을 거래가 들고 나간다 — 사후 비용 분해가
        # `cfg.entry_liquidity`(기본 테이커)를 보고 붙지도 않은 슬리피지를 계상하던 자리다.
        entry_liquidity=entry_liquidity,
        exits=fills,
        funding_cost=funding_cost,
        realized_pnl=realized,
        return_pct=realized / entry_notional if entry_notional else 0.0,
        mfe_r=cand.mfe_r,
        mae_r=cand.mae_r,
    )


def _funding_cost_for(
    cand: _Candidate,
    entry_notional: float,
    cfg: BacktestConfig,
    funding_rates: Sequence[FundingRate] | None,
) -> float:
    """셋업 보유 구간의 누적 펀딩비용(양수=지불, 음수=수취). 미사용/무데이터면 0.

    부분 청산(WAN-323)이 있으면 그 시각에 명목이 줄므로 구간을 나눠 각 구간의 잔량
    명목으로 매긴다. 부분 청산이 없으면(기본) 구간이 하나라 예전과 비트 단위로 같다.
    """
    if not cfg.funding_enabled or not funding_rates:
        return 0.0
    direction: Direction = "long" if cand.side is PositionSide.LONG else "short"

    def _segment(notional: float, start_ms: int, end_ms: int) -> float:
        if notional <= 0.0 or end_ms <= start_ms:
            return 0.0
        return cumulative_funding_cost(
            funding_rates,
            position_notional=notional,
            direction=direction,
            start_ms=start_ms,
            end_ms=end_ms,
            include_predicted=cfg.funding_include_predicted,
        )

    if not cand.partial_exits:
        return _segment(entry_notional, cand.entry_time, cand.exit_time)

    total = 0.0
    fraction = 1.0
    cursor = cand.entry_time
    for partial in cand.partial_exits:
        total += _segment(entry_notional * fraction, cursor, partial.time)
        fraction = max(0.0, fraction - partial.fraction)
        cursor = max(cursor, partial.time)
    return total + _segment(entry_notional * fraction, cursor, cand.exit_time)


def build_result_from_trades(
    trades: list[Trade],
    cfg: BacktestConfig,
    timeframe: str,
    *,
    funding_coverage_value: float | None = None,
) -> BacktestResult:
    """시간순 `Trade` 리스트로 자본곡선·지표를 만들어 `BacktestResult`를 낸다.

    자본곡선은 각 거래의 청산 시각에 실현손익을 순차 반영한 점들로 구성한다(진입
    시작점 포함). MDD·샤프는 이 거래 단위 곡선에서 산출한다.

    `funding_coverage_value`는 결과에 그대로 실어 "펀딩을 얼마나 반영했는지"가
    리포트에 드러나게 한다(WAN-63/WAN-95).
    """
    equity = cfg.initial_capital
    curve: list[EquityPoint] = []
    ordered = sorted(trades, key=lambda t: t.exit_time)
    if ordered:
        curve.append(EquityPoint(time=ordered[0].entry_time, equity=equity))
    for trade in ordered:
        equity += trade.realized_pnl
        curve.append(EquityPoint(time=trade.exit_time, equity=equity))

    annualization = (
        bars_per_year(timeframe) if cfg.annualization_factor is None else cfg.annualization_factor
    )
    metrics = build_metrics(
        initial_capital=cfg.initial_capital,
        equities=[p.equity for p in curve] or [cfg.initial_capital],
        trades=ordered,
        annualization_factor=annualization,
        funding_coverage=funding_coverage_value,
    )
    return BacktestResult(config=cfg, trades=ordered, equity_curve=curve, metrics=metrics)


def _empty_result(cfg: BacktestConfig) -> BacktestResult:
    metrics = build_metrics(
        initial_capital=cfg.initial_capital,
        equities=[cfg.initial_capital],
        trades=[],
    )
    return BacktestResult(config=cfg, trades=[], equity_curve=[], metrics=metrics)
