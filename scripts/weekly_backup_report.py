"""주간 DB 백업의 「시작 알림」·「기다리기」·「결과 알림」 (alphablock-backup.service 전용).

* `start` — 서비스를 멈추기 직전에 「백업 시작」을 텔레그램으로 보낸다. 종료 코드는 `report` 와
  같지만, 부르는 쪽(`weekly-db-backup.sh`)이 실패를 무시한다(알림이 백업을 막지 않게).
* `settle` — 수집기·러너를 다시 켠 뒤, 워치가 보낼 경고가 없어질 때까지 최대 5분 기다린다.
  판정은 워치와 **같은 함수**(`evaluate_alerts`)를 쓴다. 워치 상태 파일은 건드리지 않는다.
* `report` — 결과를 텔레그램으로 보낸다. 성공·실패 모두 보낸다(조용한 실패 금지, WAN-318 §4).
  종료 코드는 워치와 같다: 0 전송됨 · 1 전송 실패 · 2 텔레그램 미설정.

단계별 상태는 `scripts/weekly-db-backup.sh` 가 `$RUNTIME_DIRECTORY` 에 남긴 파일로 읽고,
성패는 systemd 가 ExecStopPost 에 넘겨주는 `$SERVICE_RESULT` 로 판정한다.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from common.telegram import build_telegram_client
from common.timefmt import format_kst_zoned, kst_log_format, use_kst_logging
from config.settings import get_settings
from live.health_watch import (
    WATCH_DELIVERY_FAILED,
    WATCH_OK,
    WATCH_TELEGRAM_UNCONFIGURED,
    build_view_provider,
    evaluate_alerts,
)

_logger = logging.getLogger(__name__)

SETTLE_LIMIT_SECONDS = 300.0
SETTLE_POLL_SECONDS = 20.0

_STAGE_LABELS = {
    "preflight": "사전 점검(서비스는 멈추지 않았어요)",
    "pause": "서비스 멈추기",
    "copy": "사본 만들기",
    "finish": "새 사본 무결성 검사",
}


def read_state(state_dir: Path, key: str) -> str:
    """단계 스크립트가 남긴 값 하나. 없으면 빈 문자열."""
    try:
        return (state_dir / key).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def unit_is_active(unit: str) -> bool:
    proc = subprocess.run(
        ["systemctl", "is-active", "--quiet", unit], check=False, capture_output=True
    )
    return proc.returncode == 0


def settle(
    pending_alerts: Callable[[], int],
    *,
    limit_seconds: float = SETTLE_LIMIT_SECONDS,
    poll_seconds: float = SETTLE_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """경고가 0건이 되면 True, 상한까지 남아 있으면 False(그때는 워치가 알리는 게 맞다)."""
    deadline = clock() + limit_seconds
    while True:
        remaining = pending_alerts()
        if remaining == 0:
            _logger.info("수집이 따라잡았습니다.")
            return True
        if clock() + poll_seconds > deadline:
            _logger.warning("%d건이 아직 밀려 있습니다 — 워치에 맡깁니다.", remaining)
            return False
        sleep(poll_seconds)


def _downtime(state_dir: Path) -> str:
    try:
        seconds = int(read_state(state_dir, "core_resumed")) - int(
            read_state(state_dir, "paused_at")
        )
    except ValueError:
        return ""
    return f"수집기·러너 멈춘 시간: {seconds // 60}분 {seconds % 60}초"


def _weekly_backups(db_path: Path) -> list[Path]:
    """지금 디스크에 있는 완성된 주간 백업(실패·중단 산출물 제외), 오래된 순."""
    return sorted(
        p
        for p in db_path.parent.glob(f"{db_path.name}.bak-weekly-*")
        if p.name.removeprefix(f"{db_path.name}.bak-weekly-").replace("-", "").isdigit()
    )


def build_message(
    state_dir: Path,
    *,
    service_result: str,
    db_path: Path,
    now_ms: int,
    is_active: Callable[[str], bool] = unit_is_active,
) -> str:
    """텔레그램으로 보낼 평문 메시지를 만든다."""
    verified = read_state(state_dir, "verified")
    succeeded = service_result == "success" and bool(verified)
    at = format_kst_zoned(now_ms)
    lines: list[str]
    if succeeded:
        path = Path(verified)
        size = f" ({path.stat().st_size / 1024**3:.1f}GB)" if path.exists() else ""
        lines = [f"✅ 주간 DB 백업 완료 · {at}", f"새 백업: {path.name}{size}, 무결성 검사 통과"]
        pruned = read_state(state_dir, "pruned").splitlines()
        lines.append(f"지운 지난 백업: {', '.join(pruned)}" if pruned else "지운 지난 백업: 없음")
    else:
        stage = read_state(state_dir, "stage")
        lines = [
            f"🚨 주간 DB 백업 실패 · {at}",
            f"멈춘 단계: {_STAGE_LABELS.get(stage, stage or '알 수 없음')} [{service_result}]",
        ]
        reason = read_state(state_dir, "reason")
        if reason:
            lines.append(f"이유: {reason}")
        kept = _weekly_backups(db_path)
        lines.append(
            f"남아 있는 주간 백업: {', '.join(p.name for p in kept)}"
            if kept
            else "남아 있는 주간 백업: 없음"
        )
        lines.append("자세한 기록: logs/backup.log")

    paused = [
        unit
        for unit in read_state(state_dir, "paused").splitlines()
        if unit in ("alphablock-collector.service", "alphablock-live.service")
        or unit.endswith(".timer")
    ]
    if paused:
        downtime = _downtime(state_dir)
        if downtime:
            lines.append(downtime)
        down = [unit for unit in paused if not is_active(unit)]
        if down:
            lines.append(f"🚨 다시 안 켜진 것: {', '.join(down)}")
            lines.append(f"켜기: sudo systemctl start {' '.join(down)}")
        else:
            lines.append("멈췄던 서비스는 모두 다시 켜졌어요.")
    return "\n".join(lines)


def build_start_message(now_ms: int) -> str:
    """서비스를 멈추기 직전에 보내는 평문 메시지."""
    return "\n".join(
        (
            f"⏳ 주간 DB 백업 시작 · {format_kst_zoned(now_ms)}",
            "수집기·러너가 몇 분 멈췄다가 저절로 다시 켜져요.",
            "새 백업 검사까지 끝나면 결과를 다시 보낼게요.",
        )
    )


def _send(message: str) -> int:
    client = build_telegram_client(get_settings())
    if client is None:
        _logger.error("텔레그램 미설정(ALPHABLOCK_TELEGRAM_*) — 알림을 보낼 곳이 없습니다.")
        return WATCH_TELEGRAM_UNCONFIGURED
    # 파일 이름의 밑줄이 서식으로 읽히지 않게 평문으로 보낸다(WAN-321 §2).
    return WATCH_OK if client.send_message(message, parse_mode=None) else WATCH_DELIVERY_FAILED


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    use_kst_logging()
    logging.basicConfig(level=logging.INFO, format=kst_log_format())
    if args not in (["start"], ["settle"], ["report"]):
        print("사용법: python -m scripts.weekly_backup_report start|settle|report", file=sys.stderr)
        return 2
    if args == ["start"]:
        return _send(build_start_message(int(time.time() * 1000)))

    settings = get_settings()
    if args == ["settle"]:
        provider = build_view_provider(settings)
        settle(lambda: len(evaluate_alerts(provider())))
        return 0

    message = build_message(
        Path(os.environ["RUNTIME_DIRECTORY"]),
        service_result=os.environ.get("SERVICE_RESULT", "unknown"),
        db_path=Path(settings.db_path),
        now_ms=int(time.time() * 1000),
    )
    _logger.info("백업 결과:\n%s", message)
    return _send(message)


if __name__ == "__main__":
    raise SystemExit(main())
