"""펀딩비(funding rate) 수집·저장·조회.

무기한 선물의 펀딩비를 과거 백필 + 지속 최신화하여 SQLite에 저장하고, 백테스트·
실행에서 재사용할 조회/비용 헬퍼를 제공한다. 네트워크 의존부는 `FundingRateSource`
프로토콜로 추상화해 테스트에서 가짜 구현을 주입할 수 있다.

WAN-6의 거래소 클라이언트·SQLite UPSERT·지수 백오프 패턴을 그대로 따른다.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Protocol

import pandas as pd

from common.timefmt import kst_log_format, use_kst_logging
from config.settings import Settings, get_settings
from data.exchange import create_exchange
from data.models import (
    FundingRate,
    funding_from_ccxt_current,
    funding_from_ccxt_history,
)
from data.sqlite_util import configure_connection

logger = logging.getLogger(__name__)

# ccxt fetch_funding_rate_history 페이지 최대 크기(바이낸스).
DEFAULT_LIMIT = 1000

# 바이낸스 무기한 선물 펀딩 정산 간격(8시간, 하루 3회). 정산 시각은 UTC 00:00/08:00/
# 16:00으로 8시간 경계(에폭 기준 interval의 배수)에 정렬된다. 커버리지 계산에 쓴다.
FUNDING_INTERVAL_MS = 8 * 3_600_000

#: 같은 정산의 예측 행과 확정 행을 같은 것으로 묶는 해상도(ms). 거래소 이력 API는 정산
#: 시각보다 **1~5ms 늦은** 타임스탬프를 주고(WAN-422 PM 진단) 예측 행은 정각이라, 받은 그대로
#: 저장하면 기본키 `(symbol, funding_time)`로는 둘이 다른 행이 된다. 1분 버킷이면 둘이 같은
#: 정산으로 묶이고, 정산 간격(1h/4h/8h)보다 훨씬 작아 서로 다른 정산이 섞일 일은 없다.
#: 저장(`settlement_time_ms`)과 읽기(`pick_settled`)가 **같은 버킷**을 쓴다(WAN-427).
SETTLEMENT_MATCH_MS = 60_000

_HOUR_MS = 3_600_000


def settlement_time_ms(funding_time: int) -> int:
    """거래소가 몇 ms 늦게 준 정산 시각을 **정각**으로 맞춘다(WAN-427).

    정각에서 1분(`SETTLEMENT_MATCH_MS`) 안쪽으로 늦은 값만 정각으로 내린다. 그 밖의 값은
    우리가 모르는 모양이므로 건드리지 않는다. 같은 1분 버킷 안에서만 움직이므로 정산을
    짝짓는 결과(`pick_settled`)는 바뀌지 않는다.
    """
    minute = funding_time - funding_time % SETTLEMENT_MATCH_MS
    return minute if minute % _HOUR_MS == 0 else funding_time


Direction = Literal["long", "short"]

# 재시도 대상 예외. ccxt는 네트워크/레이트리밋 오류를 이 계층으로 던진다.
_RETRYABLE: tuple[type[Exception], ...]
try:  # pragma: no cover - import 형태만 분기
    import ccxt

    _RETRYABLE = (ccxt.NetworkError, ccxt.DDoSProtection, ccxt.RateLimitExceeded)
except Exception:  # pragma: no cover
    _RETRYABLE = (Exception,)


# --------------------------------------------------------------------------- #
# 저장소
# --------------------------------------------------------------------------- #

_SCHEMA = """
CREATE TABLE IF NOT EXISTS funding_rate (
    symbol            TEXT    NOT NULL,
    funding_time      INTEGER NOT NULL,
    rate              REAL    NOT NULL,
    mark_price        REAL,
    next_funding_time INTEGER,
    is_predicted      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, funding_time)
)
"""

# 확정값(is_predicted=0)은 예측값을 덮어써 예측→확정 전환을 반영한다. 반대로 이미
# 확정된 행을 나중에 들어온 예측값이 덮어쓰지 않도록 WHERE 로 가드한다.
# mark_price/next_funding_time 은 새 값이 NULL이면 기존 값을 보존(COALESCE)한다.
_UPSERT = """
INSERT INTO funding_rate
    (symbol, funding_time, rate, mark_price, next_funding_time, is_predicted)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(symbol, funding_time) DO UPDATE SET
    rate              = excluded.rate,
    mark_price        = COALESCE(excluded.mark_price, funding_rate.mark_price),
    next_funding_time = COALESCE(excluded.next_funding_time, funding_rate.next_funding_time),
    is_predicted      = excluded.is_predicted
WHERE excluded.is_predicted = 0 OR funding_rate.is_predicted = 1
"""

# `load`가 반환하는 컬럼 순서.
_COLUMNS = [
    "symbol",
    "funding_time",
    "rate",
    "mark_price",
    "next_funding_time",
    "is_predicted",
]


class FundingRateStore:
    """펀딩비를 저장·조회하는 SQLite 래퍼.

    `(symbol, funding_time)`을 기본키로 두고 UPSERT하므로 재수집/중복이 무해하다. 정산 시각은
    저장할 때 정각으로 맞춘다(`_storage_time`, WAN-427).
    컨텍스트 매니저로 사용할 수 있다::

        with FundingRateStore("data/ohlcv.db") as store:
            store.upsert_rates(rates)
    """

    def __init__(self, db_path: str | Path) -> None:
        self._path = str(db_path)
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: 주기적 최신화 루프가 asyncio.to_thread(직렬 실행)로
        # 워커 스레드에서 저장소를 사용한다. 동시 접근은 없으므로 안전하다.
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        configure_connection(self._conn)  # WAL + busy_timeout (WAN-156 §4)
        self._conn.execute(_SCHEMA)
        self._conn.commit()

    def __enter__(self) -> FundingRateStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def upsert_rates(self, rates: Iterable[FundingRate]) -> int:
        """펀딩비들을 UPSERT하고 처리한 행 수를 반환한다.

        거래소 이력은 정각보다 1~5ms 늦은 시각을 준다. 그대로 넣으면 정각에 있는 예측 행과
        키가 달라 UPSERT가 닿지 않고 한 정산이 두 행으로 쌓인다. 그래서 시각을 정각으로 맞춰
        넣는다(WAN-427) — 확정이 예측을 실제로 덮는다.
        """
        rows = [
            replace(r, funding_time=self._storage_time(r.symbol, r.funding_time)).as_row()
            for r in rates
        ]
        if not rows:
            return 0
        with self._conn:  # 트랜잭션 자동 커밋/롤백
            self._conn.executemany(_UPSERT, rows)
        return len(rows)

    def _storage_time(self, symbol: str, funding_time: int) -> int:
        """이 정산을 저장할 키(`funding_time`) — 정각, 단 옛 확정 행이 있으면 그 행의 시각.

        🚨 WAN-427 이전에 저장한 확정 행은 `정각+1~5ms` 키로 남아 있다. 전 구간 재백필이 같은
        정산을 정각 키로 또 넣으면 **확정이 둘**이 되고, 확정을 전부 세는 백테스트가 펀딩을
        두 번 문다. 그래서 그 정산의 확정 행이 이미 있으면 그 행을 갱신한다(옛 키는 안 옮긴다).
        """
        exact = settlement_time_ms(funding_time)
        if exact % _HOUR_MS != 0:
            return exact  # 정각 정산으로 보이지 않는 값은 받은 그대로 둔다.
        row = self._conn.execute(
            "SELECT MIN(funding_time) FROM funding_rate WHERE symbol = ? AND is_predicted = 0 "
            "AND funding_time >= ? AND funding_time < ?",
            (symbol, exact, exact + SETTLEMENT_MATCH_MS),
        ).fetchone()
        return exact if row[0] is None else int(row[0])

    def last_funding_time(self, symbol: str, *, confirmed_only: bool = True) -> int | None:
        """해당 심볼의 가장 최근 `funding_time`. 없으면 None.

        `confirmed_only=True`(기본)면 확정값만 대상으로 한다(백필 재시작 기준).
        """
        query = "SELECT MAX(funding_time) FROM funding_rate WHERE symbol = ?"
        if confirmed_only:
            query += " AND is_predicted = 0"
        cur = self._conn.execute(query, (symbol,))
        (value,) = cur.fetchone()
        return int(value) if value is not None else None

    def latest(self, symbol: str) -> FundingRate | None:
        """가장 최근 `funding_time`의 펀딩비(예측 포함). 없으면 None.

        현재 펀딩비/다음 정산 시각을 조회할 때 사용한다.
        """
        cur = self._conn.execute(
            "SELECT " + ", ".join(_COLUMNS) + " FROM funding_rate "
            "WHERE symbol = ? ORDER BY funding_time DESC LIMIT 1",
            (symbol,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return _row_to_funding(row)

    def count(self, symbol: str | None = None) -> int:
        """저장된 펀딩비 개수. 심볼로 선택 필터링."""
        if symbol is None:
            cur = self._conn.execute("SELECT COUNT(*) FROM funding_rate")
        else:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM funding_rate WHERE symbol = ?", (symbol,)
            )
        (value,) = cur.fetchone()
        return int(value)

    def get_rates(
        self,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        include_predicted: bool = True,
    ) -> list[FundingRate]:
        """심볼·기간으로 `FundingRate` 목록을 `funding_time` 오름차순 반환한다."""
        query = "SELECT " + ", ".join(_COLUMNS) + " FROM funding_rate WHERE symbol = ?"
        params: list[object] = [symbol]
        if start_ms is not None:
            query += " AND funding_time >= ?"
            params.append(start_ms)
        if end_ms is not None:
            query += " AND funding_time < ?"
            params.append(end_ms)
        if not include_predicted:
            query += " AND is_predicted = 0"
        query += " ORDER BY funding_time ASC"
        cur = self._conn.execute(query, params)
        return [_row_to_funding(row) for row in cur.fetchall()]

    def load(
        self,
        symbol: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        include_predicted: bool = True,
    ) -> pd.DataFrame:
        """심볼·기간(+예측 포함 여부)으로 조회해 `funding_time` 오름차순 DataFrame 반환.

        `funding_datetime` 컬럼(UTC)을 파생해 함께 제공한다. 결과가 없으면 동일한
        컬럼 스키마의 빈 DataFrame을 반환한다.
        """
        query = "SELECT " + ", ".join(_COLUMNS) + " FROM funding_rate WHERE symbol = ?"
        params: list[object] = [symbol]
        if start_ms is not None:
            query += " AND funding_time >= ?"
            params.append(start_ms)
        if end_ms is not None:
            query += " AND funding_time < ?"
            params.append(end_ms)
        if not include_predicted:
            query += " AND is_predicted = 0"
        query += " ORDER BY funding_time ASC"

        df = pd.read_sql_query(query, self._conn, params=params)
        if df.empty:
            df = pd.DataFrame(columns=_COLUMNS)
        df["is_predicted"] = df["is_predicted"].astype(bool)
        df["funding_datetime"] = pd.to_datetime(df["funding_time"], unit="ms", utc=True)
        return df

    def close(self) -> None:
        """연결을 닫는다."""
        self._conn.close()


def _row_to_funding(row: Sequence[Any]) -> FundingRate:
    """`_COLUMNS` 순서의 SQLite 행을 `FundingRate`로 변환한다."""
    symbol, funding_time, rate, mark_price, next_funding_time, is_predicted = row
    return FundingRate(
        symbol=str(symbol),
        funding_time=int(funding_time),
        rate=float(rate),
        mark_price=float(mark_price) if mark_price is not None else None,
        next_funding_time=int(next_funding_time) if next_funding_time is not None else None,
        is_predicted=bool(is_predicted),
    )


# --------------------------------------------------------------------------- #
# 수집 (현재값 / 이력 백필)
# --------------------------------------------------------------------------- #


class FundingRateSource(Protocol):
    """펀딩비 조회 최소 인터페이스 (ccxt 거래소가 만족)."""

    def fetch_funding_rate(
        self,
        symbol: str,
        params: dict[str, Any] = ...,
    ) -> dict[str, Any]: ...

    def fetch_funding_rate_history(
        self,
        symbol: str = ...,
        since: int | None = ...,
        limit: int | None = ...,
        params: dict[str, Any] = ...,
    ) -> list[dict[str, Any]]: ...


def _fetch_current_with_retry(
    exchange: FundingRateSource,
    symbol: str,
    *,
    max_retries: int,
    backoff_base: float,
    sleeper: Callable[[float], None],
) -> dict[str, Any]:
    """지수 백오프로 `fetch_funding_rate`를 재시도한다."""
    attempt = 0
    while True:
        try:
            return exchange.fetch_funding_rate(symbol)
        except _RETRYABLE as exc:
            attempt += 1
            if attempt > max_retries:
                logger.error("펀딩 현재값 조회 실패(재시도 소진) %s: %s", symbol, exc)
                raise
            delay = backoff_base * (2 ** (attempt - 1))
            logger.warning(
                "fetch_funding_rate 재시도 %d/%d (%s): %s — %.1fs 대기",
                attempt,
                max_retries,
                symbol,
                exc,
                delay,
            )
            sleeper(delay)


def _fetch_history_with_retry(
    exchange: FundingRateSource,
    symbol: str,
    since: int,
    limit: int,
    *,
    max_retries: int,
    backoff_base: float,
    sleeper: Callable[[float], None],
) -> list[dict[str, Any]]:
    """지수 백오프로 `fetch_funding_rate_history`를 재시도한다."""
    attempt = 0
    while True:
        try:
            return exchange.fetch_funding_rate_history(symbol, since, limit)
        except _RETRYABLE as exc:
            attempt += 1
            if attempt > max_retries:
                logger.error("펀딩 이력 조회 실패(재시도 소진) %s since=%s: %s", symbol, since, exc)
                raise
            delay = backoff_base * (2 ** (attempt - 1))
            logger.warning(
                "fetch_funding_rate_history 재시도 %d/%d (%s): %s — %.1fs 대기",
                attempt,
                max_retries,
                symbol,
                exc,
                delay,
            )
            sleeper(delay)


def fetch_current_funding(
    exchange: FundingRateSource,
    symbol: str,
    *,
    max_retries: int = 5,
    backoff_base: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> FundingRate:
    """심볼의 현재(예측) 펀딩비 + 다음 정산 시각을 조회한다."""
    data = _fetch_current_with_retry(
        exchange,
        symbol,
        max_retries=max_retries,
        backoff_base=backoff_base,
        sleeper=sleeper,
    )
    return funding_from_ccxt_current(symbol, data)


def refresh_funding(
    exchange: FundingRateSource,
    store: FundingRateStore,
    symbols: Sequence[str],
    *,
    max_retries: int = 5,
    backoff_base: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, FundingRate]:
    """모든 심볼의 현재 펀딩비를 조회해 저장하고 (심볼→FundingRate) 맵을 반환한다.

    한 심볼이 실패해도 나머지는 계속 갱신한다.
    """
    results: dict[str, FundingRate] = {}
    for symbol in symbols:
        try:
            fr = fetch_current_funding(
                exchange,
                symbol,
                max_retries=max_retries,
                backoff_base=backoff_base,
                sleeper=sleeper,
            )
        except _RETRYABLE as exc:  # pragma: no cover - 개별 심볼 실패 격리
            logger.error("펀딩 최신화 건너뜀 %s: %s", symbol, exc)
            continue
        store.upsert_rates([fr])
        results[symbol] = fr
    return results


def backfill_funding_symbol(
    exchange: FundingRateSource,
    store: FundingRateStore,
    symbol: str,
    since_ms: int,
    *,
    until_ms: int | None = None,
    limit: int = DEFAULT_LIMIT,
    max_retries: int = 5,
    backoff_base: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
    now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
) -> int:
    """`since_ms`부터 `until_ms`(기본 현재)까지 펀딩 이력을 페이징 백필한다.

    저장한 확정 펀딩비 수를 반환한다. 진행이 없으면(빈 응답/커서 정체) 종료한다.
    """
    end = until_ms if until_ms is not None else now_ms()
    since = since_ms
    total = 0

    while since < end:
        batch = _fetch_history_with_retry(
            exchange,
            symbol,
            since,
            limit,
            max_retries=max_retries,
            backoff_base=backoff_base,
            sleeper=sleeper,
        )
        if not batch:
            break

        rates = [funding_from_ccxt_history(symbol, e) for e in batch if int(e["timestamp"]) < end]
        total += store.upsert_rates(rates)

        last_ts = int(batch[-1]["timestamp"])
        next_since = last_ts + 1
        # 커서가 전진하지 않으면(거래소가 같은 항목 반환) 무한루프 방지.
        if next_since <= since:
            break
        since = next_since

        # 마지막 페이지(가득 차지 않음)면 종료.
        if len(batch) < limit:
            break

    logger.info("펀딩 백필 완료 %s: %d 건", symbol, total)
    return total


def _resolve_backfill_start(
    settings: Settings,
    *,
    lookback_days: int | None,
    start_ms: int | None,
    now_ms: Callable[[], int],
) -> int:
    """저장분이 없는 심볼의 백필 시작 시각(ms)을 결정한다.

    우선순위: 명시 `start_ms` > 명시 `lookback_days` > 설정 `funding_backfill_start`
    (ISO 날짜) > 설정 룩백일수(기본 30일). 백테스트 구간 전체를 커버하려면
    `funding_backfill_start`를 백테스트 시작일로 두는 것이 핵심이다(WAN-63).
    """
    if start_ms is not None:
        return start_ms
    if lookback_days is not None:
        return now_ms() - lookback_days * 86_400_000
    if settings.funding_backfill_start:
        return int(pd.Timestamp(settings.funding_backfill_start, tz="UTC").timestamp() * 1000)
    return now_ms() - settings.funding_backfill_lookback_days * 86_400_000


def backfill_funding_all(
    exchange: FundingRateSource,
    store: FundingRateStore,
    symbols: Sequence[str],
    *,
    settings: Settings | None = None,
    lookback_days: int | None = None,
    start_ms: int | None = None,
    limit: int = DEFAULT_LIMIT,
    max_retries: int = 5,
    backoff_base: float = 1.0,
    sleeper: Callable[[float], None] = time.sleep,
    now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
) -> dict[str, int]:
    """모든 심볼의 펀딩 이력을 백필한다.

    각 심볼은 저장된 마지막 확정 펀딩 다음부터(재시작 복구), 없으면 `start_ms`/설정
    `funding_backfill_start`/룩백일수 순으로 결정한 과거 시점부터 수집한다.
    (심볼→저장 건수) 맵을 반환한다.
    """
    settings = settings or get_settings()
    default_since = _resolve_backfill_start(
        settings, lookback_days=lookback_days, start_ms=start_ms, now_ms=now_ms
    )
    results: dict[str, int] = {}

    for symbol in symbols:
        last = store.last_funding_time(symbol, confirmed_only=True)
        # 다음 1분부터 — 저장 키는 정각인데 거래소 시각은 몇 ms 늦어서, `last + 1`이면 이미
        # 가진 정산을 매 주기 다시 받아 온다(WAN-427).
        since = (
            (last // SETTLEMENT_MATCH_MS + 1) * SETTLEMENT_MATCH_MS
            if last is not None
            else default_since
        )
        results[symbol] = backfill_funding_symbol(
            exchange,
            store,
            symbol,
            since,
            limit=limit,
            max_retries=max_retries,
            backoff_base=backoff_base,
            sleeper=sleeper,
            now_ms=now_ms,
        )
    return results


def catch_up_confirmed(
    exchange: FundingRateSource,
    store: FundingRateStore,
    symbols: Sequence[str],
    *,
    settings: Settings | None = None,
    now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
) -> dict[str, int]:
    """확정 펀딩 이력을 심볼마다 **마지막 확정 다음부터** 이어받는다(WAN-422 §3-b).

    🚨 **왜 필요한가** — 현재값 최신화(`refresh_funding`)는 거래소의 「현재 펀딩비」 =
    **다음 정산의 예측값**만 저장한다. 확정 이력은 `backfill_funding_all`에서만 들어오는데
    그게 **수집기 기동 때 한 번**이었다. 그래서 「마지막 확정 시각 ≈ 마지막 기동 시각」이
    됐고(2026-09-07 · 09-18 두 번), 그 뒤 정산은 **예측 행으로만** 남았다 — 확정만 읽는
    페이퍼 장부는 그 구간 펀딩을 0으로 냈다(WAN-422 §1).

    수집 루프가 매 주기 이걸 부른다. 대개 새 행이 없어 심볼당 이력 조회 1회로 끝난다.
    ⚠️ **한 심볼의 실패가 루프를 죽이지 않게** 심볼 단위로 격리한다 — 재시도를 다 쓴
    예외는 `ERROR`로 남기고 다음 주기에 다시 시도한다(조용히 삼키지 않는다).
    """
    results: dict[str, int] = {}
    for symbol in symbols:
        try:
            results.update(
                backfill_funding_all(exchange, store, [symbol], settings=settings, now_ms=now_ms)
            )
        except Exception:  # noqa: BLE001 — 한 심볼 실패가 수집 루프를 멈추지 않도록.
            logger.exception("펀딩 확정 이력 이어받기 실패 %s (다음 주기에 재시도)", symbol)
    return results


# --------------------------------------------------------------------------- #
# 비용 헬퍼
# --------------------------------------------------------------------------- #


def pick_settled(rows: Sequence[FundingRate]) -> list[FundingRate]:
    """정산마다 한 행만 고른다 — 확정 우선, 확정이 없으면 예측(`settled_funding_rates`의 규칙).

    한 심볼의 행만 넘겨야 한다. 중복 청소(`scripts.funding_dedupe`)도 「지워도 같은 값을
    고르는가」를 이 함수로 확인한다 — 규칙이 두 벌이면 그 확인이 뜻을 잃는다.
    """
    confirmed_buckets = {r.funding_time // SETTLEMENT_MATCH_MS for r in rows if not r.is_predicted}
    picked = [
        r
        for r in rows
        if not r.is_predicted or r.funding_time // SETTLEMENT_MATCH_MS not in confirmed_buckets
    ]
    return sorted(picked, key=lambda r: r.funding_time)


def settled_funding_rates(
    store: FundingRateStore,
    symbol: str,
    *,
    start_ms: int,
    end_ms: int,
) -> list[FundingRate]:
    """`[start_ms, end_ms)`에 **정산된** 펀딩 — 정산마다 한 행, 확정 우선(WAN-422 §1).

    확정 행이 있는 정산은 확정값을 쓰고, **확정 행이 아직 없는 정산**(이력 수집이 그
    정산을 아직 못 가져온 경우)은 그 정산 시각의 **마지막 예측값**으로 채운다. 예측 행의
    `funding_time`은 곧 그 정산 시각이고 수집기가 정산 직전까지 5분마다 덮어쓰므로, 정산이
    지난 예측 행 = **정산 직전 마지막으로 관측한 적용 요율**이다.

    🚨 **왜 확정만 읽으면 안 되는가** — 장부는 **청산 순간** 비용을 확정한다(지갑이 그 행으로
    정산된다, WAN-392). 그 순간에 방금 지난 정산은 확정 이력이 아직 안 들어와 있을 수 있고
    (최소 한 수집 주기 · 옛 수집기는 다음 기동까지), 확정만 읽으면 그 정산을 **조용히 0**으로
    낸다 — 롱 온리라 성과가 좋게 나오는 방향이다. 옛 장부 186거래가 전부 0이었던 이유다.

    ⚠️ 같은 정산의 확정·예측 행은 `SETTLEMENT_MATCH_MS` 버킷으로 짝짓는다(한 번만 센다 —
    이중 계상 금지). 반환 행의 `is_predicted`는 **그대로 둔다**(대체 사실을 숨기지 않는다) —
    그래서 비용 계산에는 `include_predicted=True`로 넘겨야 한다(여기서 이미 정산 단위로
    골랐다).
    """
    return pick_settled(
        store.get_rates(symbol, start_ms=start_ms, end_ms=end_ms, include_predicted=True)
    )


def cumulative_funding_cost(
    rates: Iterable[FundingRate],
    *,
    position_notional: float,
    direction: Direction = "long",
    start_ms: int | None = None,
    end_ms: int | None = None,
    include_predicted: bool = False,
) -> float:
    """보유 구간에 정산된 펀딩들의 누적 비용을 계산한다.

    각 정산 비용 = `position_notional * rate * sign`.
    - 롱(long): rate>0면 지불(양수 비용), rate<0면 수취(음수).
    - 숏(short): 부호가 반대.

    `[start_ms, end_ms)` 구간(end 배타적)의 정산만 포함한다. 기본은 확정값만 집계하며
    (`include_predicted=False`), 명목가(`position_notional`)는 구간 내 일정하다고 가정한다.
    """
    sign = 1.0 if direction == "long" else -1.0
    total = 0.0
    for r in rates:
        if start_ms is not None and r.funding_time < start_ms:
            continue
        if end_ms is not None and r.funding_time >= end_ms:
            continue
        if r.is_predicted and not include_predicted:
            continue
        total += position_notional * r.rate * sign
    return total


def expected_funding_count(
    start_ms: int,
    end_ms: int,
    *,
    interval_ms: int = FUNDING_INTERVAL_MS,
) -> int:
    """`[start_ms, end_ms)` 구간에 **기대되는** 펀딩 정산 횟수.

    바이낸스 정산 시각은 8시간 경계(`interval_ms`의 배수)에 정렬되므로, 구간에
    포함되는 배수의 개수를 정확히 센다. `end_ms <= start_ms`이면 0.
    """
    if end_ms <= start_ms:
        return 0
    first = math.ceil(start_ms / interval_ms) * interval_ms
    if first >= end_ms:
        return 0
    return (end_ms - 1 - first) // interval_ms + 1


def funding_coverage(
    rates: Iterable[FundingRate],
    start_ms: int,
    end_ms: int,
    *,
    interval_ms: int = FUNDING_INTERVAL_MS,
    include_predicted: bool = False,
) -> float:
    """`[start_ms, end_ms)` 구간의 펀딩 데이터 커버리지 비율(0.0~1.0).

    분모는 그 구간에 **기대되는** 정산 횟수(`expected_funding_count`), 분자는 실제로
    보유한 (구간 내) 정산 시각의 개수다. 데이터가 하나도 없으면 0.0, 빠짐없이 있으면
    1.0. 기대 정산이 0인 짧은 구간은 결측이 아니므로 1.0을 돌려준다.

    이 값이 1.0 미만이면 백테스트·페이퍼가 결측 구간의 펀딩비를 0으로 때우고 있다는
    뜻이다 — **조용한 실패를 드러내기 위한 신호**로 쓴다(WAN-63).
    """
    expected = expected_funding_count(start_ms, end_ms, interval_ms=interval_ms)
    if expected <= 0:
        return 1.0
    seen = {
        r.funding_time
        for r in rates
        if start_ms <= r.funding_time < end_ms and (include_predicted or not r.is_predicted)
    }
    return min(1.0, len(seen) / expected)


def funding_cost_for_position(
    store: FundingRateStore,
    symbol: str,
    *,
    start_ms: int,
    end_ms: int,
    position_notional: float,
    direction: Direction = "long",
    include_predicted: bool = False,
) -> float:
    """저장소에서 `[start_ms, end_ms)` 펀딩을 읽어 누적 비용을 계산한다(편의 함수)."""
    rates = store.get_rates(
        symbol,
        start_ms=start_ms,
        end_ms=end_ms,
        include_predicted=include_predicted,
    )
    return cumulative_funding_cost(
        rates,
        position_notional=position_notional,
        direction=direction,
        start_ms=start_ms,
        end_ms=end_ms,
        include_predicted=include_predicted,
    )


# --------------------------------------------------------------------------- #
# 주기적 최신화 루프 / CLI
# --------------------------------------------------------------------------- #


async def _default_async_sleep(delay: float) -> None:  # pragma: no cover - 얇은 래퍼
    await asyncio.sleep(delay)


async def run_funding_refresh(
    settings: Settings | None = None,
    *,
    exchange: FundingRateSource | None = None,
    store: FundingRateStore | None = None,
    backfill: bool = True,
    confirmed_catchup: bool = True,
    max_cycles: int | None = None,
    sleeper: Callable[[float], Awaitable[None]] = _default_async_sleep,
) -> None:
    """펀딩비를 백필한 뒤 설정 간격으로 현재 펀딩비를 지속 최신화한다.

    `backfill`은 **기동 때 1회** 전 구간 이어받기이고, `confirmed_catchup`(기본 켬,
    WAN-422 §3-b)은 **매 주기** 마지막 확정 다음부터 확정 이력을 이어받는다. 끄면 옛
    동작(확정은 기동 때만)이다 — 그 동작이 페이퍼 장부 펀딩 0의 원인이었다.

    `funding_enabled=False`이면 즉시 반환한다. `max_cycles`를 주면 그만큼만 갱신하고
    종료한다(테스트/일회성). 동기 ccxt 호출은 스레드로 오프로딩해 루프를 막지 않는다.
    """
    settings = settings or get_settings()
    if not settings.funding_enabled:
        logger.info("펀딩 수집 비활성화 (funding_enabled=False)")
        return

    owns_store = store is None
    exchange = exchange if exchange is not None else create_exchange(settings)
    store = store if store is not None else FundingRateStore(settings.db_path)
    interval = float(settings.funding_refresh_interval_seconds)

    try:
        if backfill:
            results = await asyncio.to_thread(
                backfill_funding_all, exchange, store, settings.symbols, settings=settings
            )
            logger.info("펀딩 백필 총 %d 건 저장", sum(results.values()))

        cycles = 0
        while True:
            await asyncio.to_thread(refresh_funding, exchange, store, settings.symbols)
            if confirmed_catchup:
                # 확정 이력도 매 주기 이어받는다(WAN-422 §3-b) — 기동 백필만으로는 「마지막
                # 확정 = 마지막 기동」이 되어 그 뒤 정산이 예측 행으로만 남는다.
                await asyncio.to_thread(
                    catch_up_confirmed, exchange, store, settings.symbols, settings=settings
                )
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            await sleeper(interval)
    finally:
        if owns_store:
            store.close()


# --------------------------------------------------------------------------- #
# 일회성 백필 (CLI · 서버 운영용, WAN-292)
# --------------------------------------------------------------------------- #


def parse_symbols_arg(raw: str) -> list[str]:
    """콤마로 구분된 심볼 문자열을 목록으로 파싱한다(빈 항목·공백 무시)."""
    return [s.strip() for s in raw.split(",") if s.strip()]


def iso_to_ms(iso: str) -> int:
    """ISO 날짜/시각(UTC 가정)을 epoch ms로 변환한다."""
    return int(pd.Timestamp(iso, tz="UTC").timestamp() * 1000)


@dataclass(frozen=True)
class CoverageRow:
    """심볼별 펀딩 커버리지 요약 한 줄."""

    symbol: str
    count: int
    first_ms: int | None
    last_ms: int | None
    coverage: float


def symbol_coverage_row(
    store: FundingRateStore,
    symbol: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> CoverageRow:
    """저장된 확정 펀딩으로 심볼의 커버리지 한 줄을 만든다.

    `start_ms`/`end_ms`를 둘 다 주면 그 창의 커버리지를 재고, 없으면 그 심볼이 실제로
    가진 구간 `[first, last + interval)`에서 결측(구멍) 여부를 잰다 — 수집한 시계열이
    8시간 간격으로 빠짐없이 이어지는지 확인하는 용도다.
    """
    rates = store.get_rates(symbol, start_ms=start_ms, end_ms=end_ms, include_predicted=False)
    count = len(rates)
    first = rates[0].funding_time if rates else None
    last = rates[-1].funding_time if rates else None
    if start_ms is not None and end_ms is not None:
        cov = funding_coverage(rates, start_ms, end_ms)
    elif first is not None and last is not None:
        cov = funding_coverage(rates, first, last + FUNDING_INTERVAL_MS)
    else:
        cov = 0.0
    return CoverageRow(symbol, count, first, last, cov)


def _fmt_coverage_ms(ms: int | None) -> str:
    """커버리지 표에 쓰는 UTC 시각 포매터(데이터 열이라 UTC 유지, WAN-172)."""
    if ms is None:
        return "-"
    return str(pd.Timestamp(ms, unit="ms", tz="UTC").strftime("%Y-%m-%d %H:%M"))


def format_coverage_table(rows: Iterable[CoverageRow]) -> str:
    """커버리지 행들을 사람이 읽는 표 문자열로 만든다(UTC 표기)."""
    header = f"{'symbol':<16}{'count':>8}  {'first (UTC)':<18}{'last (UTC)':<18}{'coverage':>10}"
    lines = [header, "-" * len(header)]
    for r in rows:
        lines.append(
            f"{r.symbol:<16}{r.count:>8}  "
            f"{_fmt_coverage_ms(r.first_ms):<18}{_fmt_coverage_ms(r.last_ms):<18}"
            f"{r.coverage * 100:>9.2f}%"
        )
    return "\n".join(lines)


def run_backfill_once(
    symbols: Sequence[str],
    *,
    start_ms: int | None,
    until_ms: int | None = None,
    settings: Settings | None = None,
    exchange: FundingRateSource | None = None,
    store: FundingRateStore | None = None,
    limit: int = DEFAULT_LIMIT,
    now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
) -> dict[str, int]:
    """지정 심볼을 `start_ms`부터 **전 구간** 백필한다(재시작 재개 아님).

    `backfill_funding_all`은 저장된 마지막 확정값 **다음부터** 이어받으므로 과거
    구멍(예: 라이브 수집분보다 앞선 상장~현재 구간)을 못 메운다. 이 함수는 각 심볼을
    `start_ms`부터 통째로 페이징하고, 겹치는 라이브 수집 행은 기본키 UPSERT로 자연히
    중복 제거된다(WAN-292). `start_ms`가 None이면 설정 기반 시작점을 쓴다. 거래소가
    상장 이전 `start_ms`에는 상장 시점부터 반환하므로 「상장~현재」가 그대로 채워진다.

    (심볼→저장 건수) 맵을 반환한다.
    """
    settings = settings or get_settings()
    if start_ms is None:
        start_ms = _resolve_backfill_start(
            settings, lookback_days=None, start_ms=None, now_ms=now_ms
        )
    owns_store = store is None
    exchange = exchange if exchange is not None else create_exchange(settings)
    store = store if store is not None else FundingRateStore(settings.db_path)
    try:
        results: dict[str, int] = {}
        for symbol in symbols:
            results[symbol] = backfill_funding_symbol(
                exchange,
                store,
                symbol,
                start_ms,
                until_ms=until_ms,
                limit=limit,
                now_ms=now_ms,
            )
        return results
    finally:
        if owns_store:
            store.close()


def main(argv: Sequence[str] | None = None) -> None:
    """CLI 엔트리포인트: `python -m data.funding`.

    인자 없이 실행하면 예전과 똑같이 백필 후 지속 최신화 루프를 돈다. `--backfill-only`를
    주면 지정 심볼(기본: 설정 수집 유니버스)을 `--start`부터 **한 번만** 전 구간 백필하고
    커버리지 표를 출력한 뒤 종료한다(서버 운영·일회성 백필용, WAN-292).
    """
    parser = argparse.ArgumentParser(description="펀딩비 수집·백필")
    parser.add_argument(
        "--backfill-only",
        action="store_true",
        help="지속 최신화 루프 없이 지정 심볼을 한 번만 백필하고 종료",
    )
    parser.add_argument(
        "--symbols",
        default=None,
        help="콤마로 구분한 심볼(기본: 설정 수집 유니버스). 예: DOGE/USDT:USDT,LINK/USDT:USDT",
    )
    parser.add_argument(
        "--start",
        default=None,
        help="백필 시작 ISO 날짜(UTC). 상장 이전이면 거래소가 상장 시점부터 반환한다.",
    )
    args = parser.parse_args(argv)

    use_kst_logging()  # 로그 시각도 KST(WAN-172)
    logging.basicConfig(level=logging.INFO, format=kst_log_format())

    if not args.backfill_only:
        # 예전과 동일: 백필 + 지속 최신화 루프.
        asyncio.run(run_funding_refresh())
        return

    settings = get_settings()
    symbols = parse_symbols_arg(args.symbols) if args.symbols else list(settings.symbols)
    start_ms = iso_to_ms(args.start) if args.start else None
    results = run_backfill_once(symbols, start_ms=start_ms, settings=settings)
    logger.info("펀딩 백필 완료: %s", dict(results))

    with FundingRateStore(settings.db_path) as store:
        rows = [symbol_coverage_row(store, s) for s in symbols]
    print(format_coverage_table(rows))


if __name__ == "__main__":
    main()
