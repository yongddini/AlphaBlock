"""WAN-467: 지갑 화면 — 엔진별 누적 · 화면 정리 · 팔 포지션 · 월별 수익률.

숫자는 실제 지갑(`ws._Rig` = 실제 실행기 + 실제 리밸런서)으로 맞추고, 화면 모양은 사용자가 고른 화면
(2026-12-31 12:38 실제 값)으로 고정한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from paper.wallet_summary import _signed, build_balance_reply, read_wallet_snapshot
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
