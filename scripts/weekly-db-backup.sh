#!/usr/bin/env bash
# weekly-db-backup.sh — 주간 DB 백업의 **단계들** (사용자 결정 2026-12-30 「일주일에 한 번 새벽」).
#
# 사람이 부르는 스크립트가 아니다. alphablock-backup.service 가 아래 단계를 순서대로 부른다.
# 백업 자체(임시 이름 → 검증 → 최종 이름)는 scripts/db-backup.sh 가 그대로 맡는다(WAN-318 §4).
#
#   preflight      멈추기 **전에** DB·sqlite3·빈 공간을 본다. 여기서 실패하면 아무것도 안 멈춘다.
#                  통과하면 「백업 시작」 텔레그램을 보낸다(못 보내도 백업은 그대로 간다).
#   pause          수집기·러너·점검 타이머를 멈춘다. 멈추기 전에 「돌던 것」만 적어 둔다.  [root]
#   copy           db-backup.sh 로 사본을 뜬다(30분 상한).
#   resume-core    적어 둔 수집기·러너를 다시 켠다.                                        [root]
#   settle         수집이 따라잡을 때까지(최대 5분) 워치를 켜지 않고 기다린다.
#   resume-timers  점검 타이머를 다시 켠다.                                                [root]
#   finish         사본에 quick_check 를 돌리고, **통과했을 때만** 지난 주간 백업을 지운다.
#
# 🚨 지키는 계약 둘:
#   1) 백업이 어디서 어떻게 실패해도 서비스는 다시 켜진다 — resume-* 는 정상 경로에서 한 번,
#      그리고 유닛의 ExecStopPost(실패·시간 초과·강제 종료에도 돈다)에서 한 번 더 불린다.
#   2) 새 사본이 quick_check 까지 통과하기 전에는 옛 사본을 지우지 않는다. 사본이 하나뿐이라,
#      깨진 원본을 그대로 베낀 백업(크기·스키마는 멀쩡하다)이 성한 옛 사본을 밀어내면 끝이다.
#
# 지우는 대상은 이 스크립트가 만든 `<db>.bak-weekly-YYYYmmdd-HHMMSS` 뿐이다. 손으로 뜬
# `<db>.bak-YYYYmmdd-HHMMSS`(db-backup.sh·paper-reset.sh)는 절대 건드리지 않는다.
#
# 설치: ./scripts/install-systemd.sh backup    런북: docs/ops/server-migration.md §4c-1
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DB="${ALPHABLOCK_DB:-data/ohlcv.db}"
# systemd 의 RuntimeDirectory= 가 만들어 주고, 유닛이 끝나면 지운다(= 상태가 다음 주로 안 샌다).
STATE_DIR="${RUNTIME_DIRECTORY:-}"
COPY_TIMEOUT="${ALPHABLOCK_BACKUP_COPY_TIMEOUT:-30m}"
RETRY_SECONDS="${ALPHABLOCK_BACKUP_RETRY_SECONDS:-5}"
NOTIFY_TIMEOUT="${ALPHABLOCK_BACKUP_NOTIFY_TIMEOUT:-60s}"

CORE_UNITS="alphablock-collector.service alphablock-live.service"
TIMER_UNITS="alphablock-watch.timer alphablock-doctor.timer alphablock-doctor-light.timer"
# 타이머만 멈추면 이미 돌고 있는 점검은 계속 돈다 — 서비스도 함께 세운다(런북 §4c).
CHECK_UNITS="alphablock-watch.service alphablock-doctor.service alphablock-doctor-light.service"

STAMP_RE='[0-9]{8}-[0-9]{6}'

log() { printf '%s %s\n' "$(date '+%F %T')" "$*"; }
err() { printf '%s ❌ %s\n' "$(date '+%F %T')" "$*" >&2; }

# root 단계와 사용자 단계가 같은 디렉터리를 쓴다 — 남이 만든 파일은 덮어쓸 수 없으므로
# 늘 새로 만들어 이름을 바꾼다.
put() {
    printf '%s\n' "$2" > "$STATE_DIR/.$1.tmp.$$"
    mv -f "$STATE_DIR/.$1.tmp.$$" "$STATE_DIR/$1"
}
get() { if [[ -f "$STATE_DIR/$1" ]]; then cat "$STATE_DIR/$1"; fi; }

is_running() {
    case "$(systemctl is-active "$1" 2>/dev/null || true)" in
        active | activating | reloading | deactivating) return 0 ;;
        *) return 1 ;;
    esac
}
was_paused() { [[ -f "$STATE_DIR/paused" ]] && grep -qxF "$1" "$STATE_DIR/paused"; }

# 이 스크립트가 만든 이름만 고른다. $1 = 접미사 정규식('' 이면 완성된 백업).
weekly_files() {
    local dir base
    dir="$(dirname "$DB")"
    base="$(basename "$DB")"
    find "$dir" -maxdepth 1 -type f -name "${base}.bak-weekly-*" -printf '%f\n' \
        | grep -E "\.bak-weekly-${STAMP_RE}${1}\$" | sort | sed "s|^|${dir}/|" || true
}

preflight() {
    command -v sqlite3 >/dev/null || { err "sqlite3 가 없습니다: sudo apt install -y sqlite3"; return 1; }
    [[ -f "$DB" ]] || { err "DB 파일이 없습니다: $DB"; return 1; }

    # 지난 실행이 남긴 실패·중단 산출물은 백업이 아니다. 매주 11GB 씩 쌓이지 않게 여기서 치운다
    # (마지막 실패 하나는 다음 실행 전까지 남아 있으니 조사할 수 있다).
    local f
    while IFS= read -r f; do
        [[ -n "$f" ]] || continue
        log "지난 실패·중단 산출물 정리: $f"
        rm -f -- "$f"
    done < <(weekly_files '\.(FAILED|inprogress)(-journal|-wal|-shm)?')

    local need free
    need=$(( $(wc -c < "$DB") * 11 / 10 + 2 * 1024 * 1024 * 1024 ))
    free=$(( $(df -Pk "$(dirname "$DB")" | awk 'NR == 2 { print $4 }') * 1024 ))
    if [[ "$free" -lt "$need" ]]; then
        put reason "디스크 공간 부족: 빈 공간 $(( free / 1024 / 1024 ))MB, 필요 $(( need / 1024 / 1024 ))MB"
        err "$(get reason) — 서비스를 멈추지 않고 끝냅니다."
        return 1
    fi
    log "사전 점검 통과(빈 공간 $(( free / 1024 / 1024 ))MB)"
    announce_start
}

# 결과 메시지는 다 끝나야 가서, 그동안은 도는 중인지 알 길이 없었다(사용자 지적 2026-12-31).
# 유닛에 단계를 더하지 않고 여기서 부르는 이유: 이미 설치한 서버는 git pull 만으로 반영된다.
# 알림은 백업보다 덜 중요하다 — 실패해도, 매달려도(상한 뒤 강제 종료) 백업을 막지 않는다.
announce_start() {
    timeout --kill-after=5s "$NOTIFY_TIMEOUT" \
        uv run -- python -m scripts.weekly_backup_report start \
        || log "시작 알림을 보내지 못했습니다(종료 코드 $?) — 백업은 계속합니다."
}

pause() {
    local unit list=""
    for unit in $CORE_UNITS $TIMER_UNITS $CHECK_UNITS; do
        if is_running "$unit"; then list="${list}${unit}"$'\n'; fi
    done
    # 멈추기 **전에** 적는다 — 멈추는 도중에 죽어도 무엇을 켜야 하는지 남는다.
    put paused "${list%$'\n'}"
    put paused_at "$(date +%s)"
    log "멈춤: $(tr '\n' ' ' < "$STATE_DIR/paused")"
    # 타이머를 먼저 내려야 멈춘 점검이 그 사이 다시 뜨지 않는다.
    # shellcheck disable=SC2086  # 유닛 이름 목록이라 일부러 나눈다
    systemctl stop $TIMER_UNITS
    # shellcheck disable=SC2086
    systemctl stop $CHECK_UNITS $CORE_UNITS
}

copy() {
    local out rc=0
    out="${DB}.bak-weekly-$(date +%Y%m%d-%H%M%S)"
    put out "$out"
    timeout --kill-after=30s "$COPY_TIMEOUT" "$SCRIPT_DIR/db-backup.sh" --db "$DB" --out "$out" || rc=$?
    if [[ "$rc" -ne 0 ]]; then
        if [[ "$rc" -eq 124 || "$rc" -eq 137 ]]; then
            put reason "복사가 ${COPY_TIMEOUT} 안에 끝나지 않았습니다"
        fi
        # 끊긴 조각과 검사 때 생긴 곁파일을 치운다(`.FAILED` 본체는 조사용으로 남긴다).
        rm -f -- "$out.inprogress" "$out.inprogress-journal" "$out.inprogress-wal" "$out.inprogress-shm"
        err "사본 만들기 실패(종료 코드 $rc)"
        return 1
    fi
}

start_with_retry() {
    local unit="$1" attempt
    for attempt in 1 2 3; do
        if systemctl start "$unit" && is_running "$unit"; then return 0; fi
        err "$unit 시작 실패($attempt/3)"
        if [[ "$attempt" -lt 3 ]]; then sleep "$RETRY_SECONDS"; fi
    done
    return 1
}

# 멈추기 전에 돌던 것만 켠다. 사람이 일부러 꺼 둔 유닛을 백업이 되살리지 않는다.
resume_core() {
    local unit failed=0
    if [[ ! -f "$STATE_DIR/paused" || -f "$STATE_DIR/core_resumed" ]]; then return 0; fi
    for unit in $CORE_UNITS; do
        if was_paused "$unit"; then start_with_retry "$unit" || failed=1; fi
    done
    [[ "$failed" -eq 0 ]] || return 1
    put core_resumed "$(date +%s)"
    log "수집기·러너를 다시 켰습니다."
}

# 워치를 곧바로 켜면 아직 밀려 있는 봉을 보고 거짓 「수집 지연」을 보내고, 수집기를 재시작까지
# 시킬 수 있다(WAN-470). 러너·수집기가 실제로 켜졌을 때만 기다린다(종료 중이면 안 기다린다).
settle() {
    if [[ ! -f "$STATE_DIR/core_resumed" || -f "$STATE_DIR/timers_resumed" ]]; then return 0; fi
    timeout 420 uv run -- python -m scripts.weekly_backup_report settle
}

resume_timers() {
    local unit failed=0
    if [[ ! -f "$STATE_DIR/paused" || -f "$STATE_DIR/timers_resumed" ]]; then return 0; fi
    for unit in $CHECK_UNITS; do
        if was_paused "$unit"; then
            # 우리가 중간에 세운 점검은 `failed` 로 남는다 — 진짜 이상과 섞이지 않게 지운다.
            systemctl reset-failed "$unit" 2>/dev/null || true
        fi
    done
    for unit in $TIMER_UNITS; do
        if was_paused "$unit"; then start_with_retry "$unit" || failed=1; fi
    done
    # 하루 한 번인 점검이 우리 때문에 끊겼으면 다음 차례까지 기다리지 않고 다시 돌린다.
    for unit in alphablock-doctor.service alphablock-doctor-light.service; do
        if was_paused "$unit"; then systemctl start --no-block "$unit" || failed=1; fi
    done
    [[ "$failed" -eq 0 ]] || return 1
    put timers_resumed "$(date +%s)"
    log "점검 타이머를 다시 켰습니다."
}

finish() {
    local out old pruned=""
    out="$(get out)"
    [[ -n "$out" && -f "$out" ]] || { err "이번 백업 파일이 없습니다."; return 1; }
    # 서비스가 이미 돌고 있으므로 디스크를 양보한다.
    if ! nice -n 19 ionice -c 3 "$SCRIPT_DIR/db-backup.sh" --quick-check --verify-only "$out"; then
        mv -f -- "$out" "$out.FAILED"
        rm -f -- "$out-wal" "$out-shm"
        put reason "새 사본이 무결성 검사(quick_check)를 통과하지 못했습니다 — 원본 DB도 점검하세요(alphablock doctor)"
        err "$(get reason)"
        return 1
    fi
    put verified "$out"
    while IFS= read -r old; do
        # 이름이 시각이라 문자열 비교가 곧 시간 비교다. 이번 것보다 **오래된** 것만 지운다.
        if [[ -n "$old" && "$old" < "$out" ]]; then
            rm -f -- "$old" "$old-wal" "$old-shm" "$old-journal"
            log "지난 주간 백업 삭제: $old"
            pruned="${pruned}$(basename "$old")"$'\n'
        fi
    done < <(weekly_files '')
    put pruned "${pruned%$'\n'}"
    log "✅ 주간 백업 완료: $out"
}

PHASE="${1:-}"
case "$PHASE" in
    preflight | pause | copy | resume-core | settle | resume-timers | finish) ;;
    *) echo "사용법: $0 preflight|pause|copy|resume-core|settle|resume-timers|finish (systemd 전용)" >&2; exit 2 ;;
esac
if [[ -z "$STATE_DIR" || ! -d "$STATE_DIR" ]]; then
    err "RUNTIME_DIRECTORY 가 없습니다 — 직접 부르지 말고: sudo systemctl start alphablock-backup.service"
    exit 2
fi
# 실패 보고가 「어느 단계였나」를 말할 수 있게 남긴다. 뒷정리 단계는 원인을 덮어쓰지 않는다.
case "$PHASE" in
    preflight | pause | copy | finish) put stage "$PHASE" ;;
esac
"${PHASE//-/_}"
