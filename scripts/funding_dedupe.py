"""펀딩비 중복 청소 — 확정값이 온 뒤에도 남은 예측 행을 지운다 (WAN-427).

거래소 이력 API가 정산 시각을 1~5ms 늦게 줘서, WAN-427 이전에는 확정값이 정각의 예측 행을 덮지
못하고 옆에 새 행으로 쌓였다. 새 수집기는 더 쌓지 않는다(`data.funding._storage_time`). 이 도구는
**이미 쌓인 것**을 치운다.

지우는 행은 하나뿐이다: **같은 정산(1분 버킷)에 확정 행이 있는 예측 행.** 장부(`pick_settled`)는
그런 예측을 이미 버리고, 백테스트는 예측을 아예 안 읽는다. 확정 행은 지우지도, 시각을 옮기지도
않는다. 확정이 아직 없는 예측 행도 남긴다(장부가 대신 쓰는 값이다).

사용 (서버 저장소 루트):

    uv run python -m scripts.funding_dedupe                          # 세기만 한다(읽기 전용)
    uv run python -m scripts.funding_dedupe --apply --backup <백업>   # 지운다
    uv run python -m scripts.funding_dedupe --undo <되돌리기 파일>     # 지운 행을 되살린다

`--apply`가 지키는 것:

1. 백업 파일이 온전하고, 지울 행이 **그 안에 똑같이 있어야** 시작한다.
2. 지우기 전에 지울 행을 되돌리기 파일(JSON)로 쓰고 다시 읽어 대조한다.
3. 한 트랜잭션 안에서 지우고 센다. 확정 행(개수와 내용)과 정산별로 고르는 값이 전과 똑같지
   않으면 취소하고 아무것도 안 바꾼다.

자동으로 부르는 곳은 없다(WAN-194: 자동 삭제 · 자동 VACUUM 금지). VACUUM도 하지 않는다 — 몇 천
행이라 파일 크기는 그대로다. 수집기와 러너는 켜 둔 채로 돌려도 된다(잠금은 아주 짧다).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from common.timefmt import KST
from config.settings import get_settings
from data.funding import (
    SETTLEMENT_MATCH_MS,
    cumulative_funding_cost,
    iso_to_ms,
    pick_settled,
)
from data.models import FundingRate
from data.sqlite_util import DEFAULT_BUSY_TIMEOUT_MS
from strategy.tsmom import DAY_MS

_COLUMNS = "symbol, funding_time, rate, mark_price, next_funding_time, is_predicted"
_SELECT = f"SELECT {_COLUMNS} FROM funding_rate"

#: 채택 창의 끝(`backtest.harness.DEFAULT_END`). 엔진 전체를 불러오지 않으려고 값만 적고,
#: 같은 값인지는 테스트가 지킨다.
ADOPTED_END = "2026-07-22"

#: `funding_rate` 한 행(열 순서는 `_COLUMNS`).
Row = tuple[str, int, float, float | None, int | None, int]


class DedupeError(RuntimeError):
    """안전 조건이 안 맞아 멈췄다 — DB는 바뀌지 않았다."""


@dataclass(frozen=True)
class SymbolPlan:
    """한 심볼의 청소 계획."""

    symbol: str
    confirmed: int
    predicted: int
    doomed: tuple[Row, ...]
    """지울 행 = 같은 정산에 확정이 있는 예측."""
    late_confirmed: int
    """정각이 아닌 확정 행 수(그대로 둔다)."""
    double_confirmed: int
    """확정이 둘 이상인 정산 수(0이어야 정상 · 손대지 않고 알리기만 한다)."""


@dataclass(frozen=True)
class Snapshot:
    """청소 전후로 같아야 하는 것들."""

    total: int
    confirmed: int
    confirmed_digest: str
    """확정 행 전부의 내용 해시 — 개수만 같고 값이 바뀐 경우를 잡는다."""
    settled_digest: str
    """장부가 정산마다 고르는 행의 해시(전 심볼 · 전 기간)."""
    tsmom_windows: int
    tsmom_funding: float
    """추세추종 원장의 보유 구간마다 다시 계산한 펀딩의 합."""


def _connect(path: Path, *, mode: str, immutable: bool = False) -> sqlite3.Connection:
    """없는 파일을 새로 만들지 않고 연다(`mode=ro`/`rw`)."""
    if not path.is_file():
        raise DedupeError(f"DB 파일이 없습니다: {path}")
    uri = f"{path.resolve().as_uri()}?mode={mode}" + ("&immutable=1" if immutable else "")
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    query = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
    return conn.execute(query, (name,)).fetchone() is not None


def _load(conn: sqlite3.Connection) -> dict[str, list[Row]]:
    if not _has_table(conn, "funding_rate"):
        raise DedupeError("funding_rate 테이블이 없습니다 — DB 경로를 확인하세요.")
    rows: dict[str, list[Row]] = defaultdict(list)
    for row in conn.execute(f"{_SELECT} ORDER BY symbol, funding_time"):
        rows[row[0]].append(row)
    return dict(rows)


def _to_rate(row: Row) -> FundingRate:
    return FundingRate(row[0], row[1], row[2], row[3], row[4], bool(row[5]))


def _digest(rows: Sequence[Row]) -> str:
    return hashlib.sha256(repr(list(rows)).encode()).hexdigest()


def build_plan(by_symbol: dict[str, list[Row]]) -> list[SymbolPlan]:
    """심볼마다 무엇을 지울지 정한다(순수 계산)."""
    plans = []
    for symbol, rows in by_symbol.items():
        per_bucket: dict[int, int] = defaultdict(int)
        for row in rows:
            if not row[5]:
                per_bucket[row[1] // SETTLEMENT_MATCH_MS] += 1
        plans.append(
            SymbolPlan(
                symbol=symbol,
                confirmed=sum(per_bucket.values()),
                predicted=sum(1 for r in rows if r[5]),
                doomed=tuple(r for r in rows if r[5] and r[1] // SETTLEMENT_MATCH_MS in per_bucket),
                late_confirmed=sum(1 for r in rows if not r[5] and r[1] % SETTLEMENT_MATCH_MS),
                double_confirmed=sum(1 for n in per_bucket.values() if n > 1),
            )
        )
    return plans


def _tsmom_funding(conn: sqlite3.Connection, by_symbol: dict[str, list[Row]]) -> tuple[int, float]:
    """추세추종 원장의 보유 구간마다 펀딩을 다시 계산해 더한다(`plan_rebalance`와 같은 식).

    장부에 적힌 값은 읽지도 고치지도 않는다. 그때는 예측으로 계산한 정산이 있을 수 있어 지금 다시
    계산한 값과 다를 수 있다 — 여기서 보는 것은 청소 **전후**가 같은가뿐이다.
    """
    if not _has_table(conn, "tsmom_rebalances"):
        return 0, 0.0
    windows, total = 0, 0.0
    prev_as_of: dict[str, int] = {}
    query = (
        "SELECT asset, as_of_ms, executed_ms, prev_qty, prev_price FROM tsmom_rebalances "
        "ORDER BY asset, as_of_ms"
    )
    for asset, as_of, executed, qty, price in conn.execute(query):
        held_from = prev_as_of.get(asset)
        prev_as_of[asset] = as_of
        if held_from is None or not qty or price is None:
            continue
        start = held_from + DAY_MS
        window = [_to_rate(r) for r in by_symbol.get(asset, []) if start <= r[1] < executed]
        total += cumulative_funding_cost(
            pick_settled(window),
            position_notional=abs(qty) * price,
            direction="long" if qty > 0 else "short",
            include_predicted=True,
        )
        windows += 1
    return windows, total


def take_snapshot(conn: sqlite3.Connection, by_symbol: dict[str, list[Row]]) -> Snapshot:
    everything = [r for rows in by_symbol.values() for r in rows]
    confirmed = [r for r in everything if not r[5]]
    settled = [s.as_row() for rows in by_symbol.values() for s in pick_settled(_rates(rows))]
    windows, funding = _tsmom_funding(conn, by_symbol)
    return Snapshot(
        total=len(everything),
        confirmed=len(confirmed),
        confirmed_digest=_digest(confirmed),
        settled_digest=_digest(settled),
        tsmom_windows=windows,
        tsmom_funding=funding,
    )


def _rates(rows: Sequence[Row]) -> list[FundingRate]:
    return [_to_rate(r) for r in rows]


# --------------------------------------------------------------------------- #
# 보고
# --------------------------------------------------------------------------- #


def format_report(plans: Sequence[SymbolPlan], before: Snapshot) -> str:
    """무엇을 지우고 무엇을 남기는지 한 표로 보인다."""
    adopted_end = iso_to_ms(ADOPTED_END)
    lines = [
        f"{'종목':<16}{'확정':>8}{'예측':>7}{'지울 것':>8}"
        f"{'채택창안':>8}{'남는예측':>8}{'늦은확정':>8}"
    ]
    for p in plans:
        inside = sum(1 for r in p.doomed if r[1] < adopted_end)
        lines.append(
            f"{p.symbol:<16}{p.confirmed:>9}{p.predicted:>8}{len(p.doomed):>10}{inside:>11}"
            f"{p.predicted - len(p.doomed):>11}{p.late_confirmed:>11}"
        )
    doomed = sum(len(p.doomed) for p in plans)
    lines += [
        "",
        f"지울 것: {doomed}행 (같은 정산에 확정값이 있는 예측 행)",
        f"그대로 두는 것: 확정 {before.confirmed}행 · 확정이 없는 예측 "
        f"{before.total - before.confirmed - doomed}행",
        f"백테스트 영향(채택 창 ~{ADOPTED_END} 포함 전 기간): 없음 — 백테스트는 확정 행만 읽고, "
        "확정 행은 안 바뀐다",
        f"추세추종 원장: 보유 구간 {before.tsmom_windows}개의 펀딩을 다시 계산한 합 "
        f"{before.tsmom_funding:+.6f}",
    ]
    doubled = sum(p.double_confirmed for p in plans)
    if doubled:
        lines.append(
            f"⚠️ 확정이 둘 이상인 정산이 {doubled}건 있습니다 — 이 도구는 손대지 않습니다. "
            "백테스트가 그 펀딩을 두 번 셀 수 있으니 이 줄을 알려 주세요."
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 지우기 · 되돌리기
# --------------------------------------------------------------------------- #


def check_backup(backup: Path, db: Path, doomed: Sequence[Row]) -> None:
    """백업이 온전하고 지울 행을 전부 똑같이 갖고 있는지 본다. 아니면 `DedupeError`."""
    if backup.resolve() == db.resolve():
        raise DedupeError("--backup 이 지울 DB 자신입니다. 백업 파일을 지정하세요.")
    # 백업은 아무도 안 쓰는 파일이라 immutable로 연다 — 옆에 -wal/-shm 파일을 안 만든다.
    conn = _connect(backup, mode="ro", immutable=True)
    try:
        (pages,) = conn.execute("PRAGMA page_count").fetchone()
        (page_size,) = conn.execute("PRAGMA page_size").fetchone()
        if backup.stat().st_size < pages * page_size:
            raise DedupeError(f"백업이 잘려 있습니다: {backup}")
        if not _has_table(conn, "funding_rate"):
            raise DedupeError(f"백업에 funding_rate 테이블이 없습니다: {backup}")
        query = f"{_SELECT} WHERE symbol = ? AND funding_time = ?"
        missing = sum(1 for r in doomed if conn.execute(query, (r[0], r[1])).fetchone() != r)
    except sqlite3.DatabaseError as exc:
        raise DedupeError(f"백업을 읽을 수 없습니다: {backup} ({exc})") from exc
    finally:
        conn.close()
    if missing:
        raise DedupeError(
            f"지울 {len(doomed)}행 중 {missing}행이 백업에 없거나 값이 다릅니다 — 백업이 더 "
            "오래됐습니다. 새 백업을 뜬 뒤 다시 돌리세요."
        )


def _write_undo(path: Path, db: Path, doomed: Sequence[Row]) -> None:
    payload = {"issue": "WAN-427", "db": str(db.resolve()), "rows": doomed}
    with path.open("x", encoding="utf-8") as f:  # 있는 파일은 덮어쓰지 않는다
        json.dump(payload, f)
    if _read_undo(path) != list(doomed):
        raise DedupeError(f"되돌리기 파일을 다시 읽으니 다릅니다: {path}")


def _read_undo(path: Path) -> list[Row]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return [
            (str(s), int(t), float(rate), mark, nxt, int(pred))
            for s, t, rate, mark, nxt, pred in payload["rows"]
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DedupeError(f"되돌리기 파일을 읽을 수 없습니다: {path} ({exc})") from exc


def apply_dedupe(db: Path, backup: Path, undo: Path) -> tuple[Snapshot, Snapshot]:
    """중복 예측 행을 지운다. (전, 후)를 돌려주고, 하나라도 어긋나면 되돌리고 예외를 낸다."""
    conn = _connect(db, mode="rw")
    try:
        checked = [r for p in build_plan(_load(conn)) for r in p.doomed]
        if not checked:
            raise DedupeError("지울 중복이 없습니다.")
        check_backup(backup, db, checked)  # 큰 파일을 읽으므로 잠그기 전에 한다

        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = _load(conn)
            doomed = [r for p in build_plan(rows) for r in p.doomed]
            if doomed != checked:
                raise DedupeError("확인하는 사이 펀딩 행이 바뀌었습니다. 다시 돌리세요.")
            before = take_snapshot(conn, rows)
            _write_undo(undo, db, doomed)
            conn.executemany(
                "DELETE FROM funding_rate "
                "WHERE symbol = ? AND funding_time = ? AND is_predicted = 1",
                [(r[0], r[1]) for r in doomed],
            )
            after = take_snapshot(conn, _load(conn))
            expected = Snapshot(
                total=before.total - len(doomed),
                confirmed=before.confirmed,
                confirmed_digest=before.confirmed_digest,
                settled_digest=before.settled_digest,
                tsmom_windows=before.tsmom_windows,
                tsmom_funding=before.tsmom_funding,
            )
            if after != expected:
                raise DedupeError(f"지운 뒤 값이 예상과 다릅니다: {after} != {expected}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return before, after


def undo_dedupe(db: Path, undo: Path) -> int:
    """되돌리기 파일의 행을 되살린다. 이미 같은 행이 있으면 건너뛰고, 다른 값이면 멈춘다."""
    rows = _read_undo(undo)
    conn = _connect(db, mode="rw")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            restored = 0
            for row in rows:
                query = f"{_SELECT} WHERE symbol = ? AND funding_time = ?"
                current = conn.execute(query, (row[0], row[1])).fetchone()
                if current == row:
                    continue
                if current is not None:
                    raise DedupeError(f"그 자리에 다른 값이 있습니다: {current} (되살릴 값 {row})")
                conn.execute(
                    f"INSERT INTO funding_rate ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)", row
                )
                restored += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return restored


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="펀딩비 중복(확정이 온 예측 행) 청소 (WAN-427)")
    parser.add_argument("--db", type=Path, default=None, help="DB 경로(기본: 설정의 db_path)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="실제로 지운다(--backup 필요)")
    action.add_argument("--undo", type=Path, metavar="FILE", help="지운 행을 되살린다")
    parser.add_argument("--backup", type=Path, help="지울 행이 들어 있는 DB 백업 파일")
    args = parser.parse_args(argv)
    if args.apply and args.backup is None:
        parser.error("--apply 에는 --backup <백업 파일>이 필요합니다.")
    db: Path = args.db if args.db is not None else Path(get_settings().db_path)

    try:
        if args.undo is not None:
            print(f"✅ {undo_dedupe(db, args.undo)}행을 되살렸습니다: {db}")
            return 0

        conn = _connect(db, mode="ro")
        try:
            rows = _load(conn)
            plans = build_plan(rows)
            print(f"DB: {db}\n\n{format_report(plans, take_snapshot(conn, rows))}\n")
        finally:
            conn.close()
        if not args.apply:
            print("세기만 했습니다. 아무것도 지우지 않았습니다.")
            return 0
        if not any(p.doomed for p in plans):
            print("✅ 지울 중복이 없습니다. 아무것도 바꾸지 않았습니다.")
            return 0

        stamp = datetime.now(KST).strftime("%Y%m%d-%H%M%S")
        undo = db.parent / f"funding-dedupe-undo-{stamp}.json"
        try:
            before, after = apply_dedupe(db, args.backup, undo)
        except BaseException:
            undo.unlink(missing_ok=True)  # 지운 것이 없으니 되돌릴 것도 없다
            raise
    except (DedupeError, sqlite3.Error) as exc:
        print(f"❌ {exc}\n아무것도 바꾸지 않았습니다.", file=sys.stderr)
        return 1

    print(f"✅ 예측 행 {before.total - after.total}개를 지웠습니다.")
    print(f"  • 확정 행: {before.confirmed} → {after.confirmed} (개수와 내용 모두 같음)")
    print("  • 정산마다 장부가 고르는 값: 같음")
    print(f"  • 추세추종 펀딩 합: {before.tsmom_funding:+.6f} → {after.tsmom_funding:+.6f}")
    print(f"되돌리려면: uv run python -m scripts.funding_dedupe --undo {undo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
