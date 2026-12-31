"""주간 DB 백업(`alphablock-backup.timer`) 회귀 테스트.

계약 둘을 동작으로 잠근다.

1. 백업이 어떻게 실패해도 **멈췄던 서비스는 다시 켜진다**.
2. 새 사본이 `quick_check` 까지 통과하기 전에는 **옛 사본을 지우지 않는다**.

실제 bash 단계 스크립트를 유닛에 적힌 순서 그대로 돌리되 `systemctl` 만 파일로 흉내 낸다.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from scripts import weekly_backup_report as report

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "weekly-db-backup.sh"
_SERVICE = _REPO / "scripts" / "systemd" / "alphablock-backup.service.template"
_TIMER = _REPO / "scripts" / "systemd" / "alphablock-backup.timer.template"

_CORE = ("alphablock-collector.service", "alphablock-live.service")
_TIMERS = (
    "alphablock-watch.timer",
    "alphablock-doctor.timer",
    "alphablock-doctor-light.timer",
)
_OLD = "ohlcv.db.bak-weekly-20260101-040200"
_MANUAL = "ohlcv.db.bak-20260101-080000"

_MISSING = [t for t in ("bash", "sqlite3", "timeout", "ionice") if shutil.which(t) is None]
_needs_cli = pytest.mark.skipif(bool(_MISSING), reason=f"필요한 CLI 없음: {', '.join(_MISSING)}")

#: 유닛 상태 = $UNITS/<이름> 파일의 내용. 호출은 순서대로 $CALLS 에 남긴다.
_FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "$CALLS"
verb="$1"; shift
[[ "${1:-}" == --no-block ]] && shift
case "$verb" in
    is-active)
        state=$(cat "$UNITS/$1" 2>/dev/null || echo inactive)
        echo "$state"
        [[ "$state" == active ]] || exit 3 ;;
    stop) for u in "$@"; do echo inactive > "$UNITS/$u"; done ;;
    start)
        if [[ -s "$FAILS/$1" ]]; then
            n=$(cat "$FAILS/$1")
            echo $((n - 1)) > "$FAILS/$1"
            [[ "$n" -gt 0 ]] && exit 1
        fi
        echo active > "$UNITS/$1" ;;
esac
exit 0
"""


class _Server:
    """임시 디렉터리에 만든 작은 서버 — DB 하나, 옛 주간 백업 하나, 손 백업 하나."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.data = root / "data"
        self.state = root / "run"
        self.units = root / "units"
        self.fails = root / "fails"
        self.bin = root / "bin"
        self.calls = root / "calls"
        for path in (self.data, self.state, self.units, self.fails, self.bin):
            path.mkdir()
        self.calls.touch()
        self.shim("systemctl", _FAKE_SYSTEMCTL)
        # settle 은 따로 잰다. 호출은 systemctl 과 같은 곳에 남겨 순서를 볼 수 있게 한다.
        self.shim("uv", '#!/usr/bin/env bash\necho "uv $*" >> "$CALLS"\n')
        self.db = self.data / "ohlcv.db"
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("CREATE TABLE ohlcv (v TEXT)")
            conn.executemany("INSERT INTO ohlcv VALUES (?)", [("x" * 200,)] * 5_000)
            conn.commit()
        finally:
            conn.close()
        shutil.copy(self.db, self.data / _OLD)
        shutil.copy(self.db, self.data / _MANUAL)
        for unit in (*_CORE, *_TIMERS):
            self.set_unit(unit, "active")

    def set_unit(self, unit: str, state: str) -> None:
        (self.units / unit).write_text(f"{state}\n")

    def shim(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)

    def phase(self, name: str) -> int:
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "RUNTIME_DIRECTORY": str(self.state),
            "ALPHABLOCK_DB": str(self.db),
            "ALPHABLOCK_BACKUP_RETRY_SECONDS": "0",
            "ALPHABLOCK_BACKUP_COPY_TIMEOUT": "2s",
            "ALPHABLOCK_BACKUP_NOTIFY_TIMEOUT": "1s",
            "UNITS": str(self.units),
            "FAILS": str(self.fails),
            "CALLS": str(self.calls),
        }
        return subprocess.run(
            [str(_SCRIPT), name], env=env, check=False, capture_output=True
        ).returncode

    def run_unit(self) -> bool:
        """유닛 파일의 ExecStart → ExecStopPost 를 systemd 규칙대로 돈다. 성공이면 True."""
        ok = True
        for prefix, name in _unit_steps("ExecStart"):
            if self.phase(name) != 0 and "-" not in prefix:
                ok = False
                break
        for _, name in _unit_steps("ExecStopPost"):
            self.phase(name)
        return ok

    def running(self) -> set[str]:
        return {p.name for p in self.units.iterdir() if p.read_text().strip() == "active"}

    def backups(self) -> list[str]:
        return sorted(p.name for p in self.data.iterdir() if p.name != "ohlcv.db")


def _unit_steps(directive: str) -> list[tuple[str, str]]:
    """유닛에서 단계 스크립트를 부르는 줄만 (접두사, 단계 이름)으로 뽑는다."""
    steps = []
    for line in _SERVICE.read_text().splitlines():
        if line.startswith(f"{directive}=") and "weekly-db-backup.sh" in line:
            command, _, name = line.removeprefix(f"{directive}=").partition(" ")
            steps.append((command.split("__WORKDIR__")[0], name))
    return steps


@pytest.fixture
def server(tmp_path: Path) -> _Server:
    return _Server(tmp_path)


@_needs_cli
def test_success_replaces_the_old_weekly_copy_only(server: _Server) -> None:
    assert server.run_unit()

    weekly = [n for n in server.backups() if "bak-weekly" in n]
    assert len(weekly) == 1 and weekly[0] != _OLD
    # 손으로 뜬 백업은 우리 것이 아니다.
    assert _MANUAL in server.backups()
    assert server.running() == {*_CORE, *_TIMERS}


@_needs_cli
def test_services_are_down_only_while_copying(server: _Server) -> None:
    """복사 순간에는 전부 꺼져 있고, 오래 걸리는 quick_check 때는 이미 켜져 있다."""
    snapshot = f'grep -lx active "{server.units}"/* 2>/dev/null'
    server.shim(
        "sqlite3",
        "#!/usr/bin/env bash\n"
        'case "$2" in\n'
        f'  .backup*) {snapshot} > "{server.root}/at-copy" ;;\n'
        f'  *quick_check*) {snapshot} > "{server.root}/at-check" ;;\n'
        "esac\n"
        f'exec {shutil.which("sqlite3")} "$@"\n',
    )
    assert server.run_unit()
    assert (server.root / "at-copy").read_text() == ""
    at_check = {Path(p).name for p in (server.root / "at-check").read_text().split()}
    assert at_check == {*_CORE, *_TIMERS}


@_needs_cli
@pytest.mark.parametrize(
    "backup_body",
    [
        pytest.param('head -c 4096 "$1" > "$t"; exit 0', id="truncated"),
        pytest.param("exit 1", id="error"),
        pytest.param('head -c 4096 "$1" > "$t"; sleep 30', id="timeout"),
    ],
)
def test_failed_copy_keeps_old_backup_and_restores_services(
    server: _Server, backup_body: str
) -> None:
    server.shim(
        "sqlite3",
        "#!/usr/bin/env bash\n"
        'if [[ "$2" == .backup* ]]; then\n'
        "  t=${2#.backup \\'}; t=${t%\\'}\n"
        f"  {backup_body}\nfi\n"
        f'exec {shutil.which("sqlite3")} "$@"\n',
    )
    assert not server.run_unit()
    assert _OLD in server.backups()
    assert not [n for n in server.backups() if ".inprogress" in n]
    assert server.running() == {*_CORE, *_TIMERS}


@_needs_cli
def test_corrupt_source_never_pushes_out_the_good_copy(server: _Server) -> None:
    """🚨 깨진 원본의 사본은 크기·스키마가 멀쩡하다 — quick_check 만이 가른다."""
    with server.db.open("r+b") as fh:
        fh.seek(4096 * 50)
        fh.write(b"\xff" * 4096 * 4)

    assert not server.run_unit()
    assert _OLD in server.backups()
    assert [n for n in server.backups() if n.endswith(".FAILED")]
    assert server.running() == {*_CORE, *_TIMERS}


@_needs_cli
def test_full_disk_is_refused_before_anything_stops(server: _Server) -> None:
    server.shim("df", '#!/usr/bin/env bash\necho h\necho "d 1 1 1000 1% /"\n')
    assert not server.run_unit()
    calls = server.calls.read_text().splitlines()
    assert not [c for c in calls if c.startswith("stop")]
    # 시작하지도 않은 백업을 「시작」이라고 알리지 않는다(실패 메시지만 간다).
    assert not [c for c in calls if c.endswith("weekly_backup_report start")]
    assert _OLD in server.backups()


@_needs_cli
def test_start_is_announced_once_before_anything_stops(server: _Server) -> None:
    assert server.run_unit()
    calls = server.calls.read_text().splitlines()
    starts = [i for i, c in enumerate(calls) if c.endswith("weekly_backup_report start")]
    stops = [i for i, c in enumerate(calls) if c.startswith("stop")]
    assert len(starts) == 1
    assert starts[0] < min(stops)


@_needs_cli
@pytest.mark.parametrize("body", ["exit 1", "exec sleep 30"], ids=["fails", "hangs"])
def test_start_notice_never_blocks_the_backup(server: _Server, body: str) -> None:
    server.shim("uv", f'#!/usr/bin/env bash\n[[ "$*" == *" start" ]] || exit 0\n{body}\n')
    assert server.run_unit()
    assert _OLD not in server.backups()
    assert server.running() == {*_CORE, *_TIMERS}


@_needs_cli
def test_deliberately_stopped_unit_stays_stopped(server: _Server) -> None:
    server.set_unit("alphablock-live.service", "inactive")
    assert server.run_unit()
    assert server.running() == {"alphablock-collector.service", *_TIMERS}


@_needs_cli
def test_unit_that_fails_to_start_is_retried(server: _Server) -> None:
    """정상 경로에서 3번 다 실패해도 ExecStopPost 가 다시 시도한다."""
    (server.fails / "alphablock-collector.service").write_text("4\n")
    assert not server.run_unit()
    assert server.running() == {*_CORE, *_TIMERS}
    assert _OLD in server.backups()


@_needs_cli
def test_interrupted_doctor_is_run_again(server: _Server) -> None:
    server.set_unit("alphablock-doctor.service", "active")
    assert server.run_unit()
    calls = server.calls.read_text().splitlines()
    assert "reset-failed alphablock-doctor.service" in calls
    assert "start --no-block alphablock-doctor.service" in calls


@_needs_cli
def test_failed_leftovers_do_not_pile_up(server: _Server) -> None:
    leftover = server.data / "ohlcv.db.bak-weekly-20260108-040200.FAILED"
    leftover.write_bytes(b"x")
    foreign = server.data / "ohlcv.db.bak-20260108-040200.FAILED"
    foreign.write_bytes(b"x")
    assert server.run_unit()
    assert not leftover.exists()
    assert foreign.exists()


# -- 유닛·설치 스크립트 -------------------------------------------------------


def test_resume_steps_also_run_after_any_failure() -> None:
    """🚨 ExecStopPost 에서 빠지면 실패한 주에 수집기가 꺼진 채 남는다."""
    post = [name for _, name in _unit_steps("ExecStopPost")]
    assert post == ["resume-core", "settle", "resume-timers"]
    for directive in ("ExecStart", "ExecStopPost"):
        for prefix, name in _unit_steps(directive):
            # systemctl 을 부르는 단계만 root 다. 복사가 root 로 돌면 -wal 소유자가 바뀐다.
            assert ("+" in prefix) == (name in ("pause", "resume-core", "resume-timers"))


def test_timer_runs_weekly_at_dawn_without_daytime_catch_up() -> None:
    install = (_REPO / "scripts" / "install-systemd.sh").read_text()
    assert "Sun *-*-* 04:02:00 Asia/Seoul" in install
    assert "s|__BACKUP_SCHEDULE__|" in install
    timer = _TIMER.read_text()
    assert "OnCalendar=__BACKUP_SCHEDULE__" in timer
    assert not [line for line in timer.splitlines() if line.startswith("Persistent=")]


def test_install_and_uninstall_all_include_the_backup() -> None:
    for name, call in (("install", "install_backup"), ("uninstall", "uninstall_backup")):
        text = (_REPO / "scripts" / f"{name}-systemd.sh").read_text()
        assert "    backup)" in text
        assert call in text.split("    all)", 1)[1].split(";;", 1)[0]


def test_backup_failure_stays_visible_to_systemd() -> None:
    directives = [ln for ln in _SERVICE.read_text().splitlines() if not ln.startswith("#")]
    assert not [ln for ln in directives if ln.startswith("SuccessExitStatus")]
    assert _SCRIPT.stat().st_mode & 0o111


# -- 결과 알림 ----------------------------------------------------------------


def _message(state: Path, db: Path, *, result: str, down: tuple[str, ...] = ()) -> str:
    return report.build_message(
        state,
        service_result=result,
        db_path=db,
        now_ms=1_798_585_200_000,
        is_active=lambda unit: unit not in down,
    )


class _FakeTelegram:
    def __init__(self, ok: bool) -> None:
        self.ok = ok
        self.sent: list[tuple[str, str | None]] = []

    def send_message(self, text: str, *, parse_mode: str | None = "Markdown") -> bool:
        self.sent.append((text, parse_mode))
        return self.ok


@pytest.mark.parametrize(("ok", "code"), [(True, 0), (False, 1)])
def test_start_command_sends_one_plain_message(
    monkeypatch: pytest.MonkeyPatch, ok: bool, code: int
) -> None:
    client = _FakeTelegram(ok)
    monkeypatch.setattr(report, "build_telegram_client", lambda _settings: client)
    assert report.main(["start"]) == code
    [(text, parse_mode)] = client.sent
    assert text.startswith("⏳ 주간 DB 백업 시작")
    assert parse_mode is None


def test_start_command_says_when_telegram_is_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(report, "build_telegram_client", lambda _settings: None)
    assert report.main(["start"]) == 2


def test_success_message_names_the_new_and_removed_copy(tmp_path: Path) -> None:
    new = tmp_path / "ohlcv.db.bak-weekly-20270103-040200"
    new.write_bytes(b"x")
    for key, value in {
        "verified": str(new),
        "pruned": _OLD,
        "paused": "\n".join((*_CORE, *_TIMERS)),
        "paused_at": "1000",
        "core_resumed": "1290",
    }.items():
        (tmp_path / key).write_text(value + "\n")
    text = _message(tmp_path, tmp_path / "ohlcv.db", result="success")
    assert text.startswith("✅")
    assert new.name in text and _OLD in text
    assert "4분 50초" in text
    assert "모두 다시 켜졌어요" in text


def test_failure_message_says_where_it_stopped_and_what_is_down(tmp_path: Path) -> None:
    (tmp_path / _OLD).write_bytes(b"x")
    (tmp_path / f"{_OLD}.FAILED").write_bytes(b"x")
    (tmp_path / "stage").write_text("copy\n")
    (tmp_path / "paused").write_text("\n".join(_CORE) + "\n")
    text = _message(tmp_path, tmp_path / "ohlcv.db", result="exit-code", down=(_CORE[0],))
    assert text.startswith("🚨")
    assert "사본 만들기" in text
    assert f"남아 있는 주간 백업: {_OLD}\n" in text
    assert f"다시 안 켜진 것: {_CORE[0]}" in text
    assert "모두 다시 켜졌어요" not in text


def test_success_result_without_a_verified_copy_is_not_success(tmp_path: Path) -> None:
    assert _message(tmp_path, tmp_path / "ohlcv.db", result="success").startswith("🚨")


def test_settle_waits_until_quiet_and_gives_up_at_the_limit() -> None:
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    remaining = iter([3, 1, 0])
    assert report.settle(lambda: next(remaining), clock=lambda: now[0], sleep=sleep)
    assert now[0] == 2 * report.SETTLE_POLL_SECONDS

    now[0] = 0.0
    assert not report.settle(lambda: 1, clock=lambda: now[0], sleep=sleep)
    assert now[0] <= report.SETTLE_LIMIT_SECONDS
