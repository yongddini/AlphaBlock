#!/usr/bin/env bash
#
# AlphaBlock systemd 서비스 해제 (WAN-174, 리눅스)
#
# scripts/install-systemd.sh 로 등록한 서비스를 정지·비활성화하고 유닛 파일을
# 지운다. 로그(logs/*.log)와 DB 는 남긴다. macOS launchd 판은
# scripts/uninstall-daemons.sh.
#
# 사용:
#   ./scripts/uninstall-systemd.sh               # 전부
#   ./scripts/uninstall-systemd.sh collector     # 수집기만
#   ./scripts/uninstall-systemd.sh live          # 러너만
#   ./scripts/uninstall-systemd.sh dashboard     # 대시보드만
#   ./scripts/uninstall-systemd.sh doctor        # DB 점검 타이머 두 쌍(전수 + 싼 점검)
#   ./scripts/uninstall-systemd.sh watch         # 운영 상태 워치 타이머(WAN-344)
#   ./scripts/uninstall-systemd.sh backup        # 주간 DB 백업 타이머(백업 파일은 남긴다)
#
# ⚠️ 워치를 지우면 **러너 정지를 알 장치가 하나도 남지 않는다**(수집기와 러너는 별개
# 프로세스라 러너만 죽으면 봉은 계속 신선하다 — WAN-344).
set -euo pipefail

if [[ "$(uname -s)" != "Linux" ]] || ! command -v systemctl >/dev/null; then
    echo "❌ 리눅스 systemd 환경이 아닙니다." >&2
    exit 1
fi

UNIT_DIR="/etc/systemd/system"

uninstall_one() {
    local label="$1"
    local unit="alphablock-${label}.service"

    if [[ -f "$UNIT_DIR/$unit" ]]; then
        sudo systemctl disable --now "$unit" || true
        sudo rm -f "$UNIT_DIR/$unit"
        echo "🗑️  해제: $unit"
    else
        echo "ℹ️  설치돼 있지 않음: $unit"
    fi
}

uninstall_timer_pair() {
    local name="$1"
    local timer="${name}.timer"
    local svc="${name}.service"
    if [[ -f "$UNIT_DIR/$timer" || -f "$UNIT_DIR/$svc" ]]; then
        sudo systemctl disable --now "$timer" || true
        sudo rm -f "$UNIT_DIR/$timer" "$UNIT_DIR/$svc"
        echo "🗑️  해제: $timer + $svc"
    else
        echo "ℹ️  설치돼 있지 않음: $timer"
    fi
}

# 전수 + 싼 점검 두 쌍을 함께 해제한다(WAN-318 §2). 한쪽만 지우면 유닛이 남아 계속 돈다.
uninstall_doctor() {
    uninstall_timer_pair alphablock-doctor
    uninstall_timer_pair alphablock-doctor-light
}

# 운영 상태 워치(WAN-344) 해제.
uninstall_watch() {
    uninstall_timer_pair alphablock-watch
}

# 주간 DB 백업 해제. 이미 떠 둔 백업 파일(data/*.bak-weekly-*)은 지우지 않는다.
uninstall_backup() {
    uninstall_timer_pair alphablock-backup
}

TARGET="${1:-all}"
case "$TARGET" in
    collector)
        uninstall_one collector
        ;;
    live)
        uninstall_one live
        ;;
    dashboard)
        uninstall_one dashboard
        ;;
    doctor)
        uninstall_doctor
        ;;
    watch)
        uninstall_watch
        ;;
    backup)
        uninstall_backup
        ;;
    all)
        uninstall_one collector
        uninstall_one live
        uninstall_one dashboard
        uninstall_doctor
        uninstall_watch
        uninstall_backup
        ;;
    *)
        echo "사용법: $0 [collector|live|dashboard|doctor|watch|backup|all]" >&2
        exit 1
        ;;
esac

sudo systemctl daemon-reload
