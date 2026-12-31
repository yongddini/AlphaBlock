"""애플리케이션 설정.

`.env` 파일 또는 환경변수에서 설정을 로드한다. API 키 등 비밀정보는
절대 코드에 하드코딩하지 않으며, `.env`는 `.gitignore`로 커밋을 막는다.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from common.costs import CostModel
from execution.leverage import LeverageBookParams
from execution.risk import RiskParams
from execution.sizing import PositionSizingParams
from strategy.models import ConfluenceParams


def _default_symbols() -> list[str]:
    """수집 대상 기본 심볼 (USDT 무기한 선물).

    WAN-111에서 BNB·XRP·TRX를 더해 6심볼, WAN-182(= WAN-179 결정)에서 DOGE·LINK·LTC를
    더해 9종목, **WAN-307(사용자 결정 2026-08-14)에서 ADA·DOT·BCH를 더해 12종목**이 됐다.
    합류 순서는 못 박은 창의 일중 달러 거래대금 내림차순으로 **동결된 유동성 규칙**이다
    (`wan300_universe_size.CANDIDATE_SYMBOLS` 상위 3 — 자유 파라미터가 아니다).
    **수집 대상**일 뿐 실거래 대상이 아니다(실거래는 `ALPHABLOCK_LIVE_TRADING=false` 불변 —
    유니버스 확장은 측정·수집 대상이지 실거래 승인이 아니다). 실시간 페이퍼 **감시** 대상
    (`live_signal_symbols`)은 이 목록을 상속하므로 함께 12종목이 된다(WAN-191 설계 —
    여전히 페이퍼).

    신규 심볼을 여기에 올리지 않으면 수집기가 기존 심볼만 갱신해 **신규 심볼만 낡는다** —
    그러면 다음 격자에서 12종목이 서로 다른 창을 보게 되고, 심볼 편중을 가르려던 표에
    기간 차이가 섞인다.

    펀딩: 12종목 전부 확정 펀딩 데이터가 채택 창을 덮는다(DOGE·LINK·LTC는 WAN-292 백필,
    ADA·DOT·BCH는 상장 초기부터 수집분 존재 — 2026-08-14 실측). WAN-180 대리 규칙은
    존치하되 데이터가 있으면 자동 무동작이다.
    """
    return [
        "BTC/USDT:USDT",
        "ETH/USDT:USDT",
        "SOL/USDT:USDT",
        "BNB/USDT:USDT",
        "XRP/USDT:USDT",
        "TRX/USDT:USDT",
        "DOGE/USDT:USDT",
        "LINK/USDT:USDT",
        "LTC/USDT:USDT",
        "ADA/USDT:USDT",
        "DOT/USDT:USDT",
        "BCH/USDT:USDT",
    ]


def _default_timeframes() -> list[str]:
    """수집 대상 기본 타임프레임."""
    return ["1m", "5m", "15m", "1h", "4h", "1d"]


def _default_backfill_lookback_days() -> dict[str, int]:
    """타임프레임별 백필 룩백(일). 과도한 과거 요청을 막기 위한 기본값.

    6h·8h·12h·1w는 스토캐스틱 팔(WAN-451 ③)이 처음 받는 종목에 쓴다 — 러너의 탐지 창
    (`live_signal_lookback_bars` 1500봉)을 채울 만큼이다(1w는 상장일부터). 1h는 120 → 190일로
    늘렸다 — 3h를 1h에서 접으므로(`data.derived_bars`) 3h도 1500봉을 갖게 하려는 것이다. 룩백은
    **저장분이 없을 때만** 쓰이므로 이미 수집 중인 종목은 영향이 없다.
    """
    return {
        "1m": 3,
        "5m": 10,
        "15m": 30,
        "1h": 190,
        "4h": 365,
        "6h": 375,
        "8h": 500,
        "12h": 750,
        "1d": 1825,
        "1w": 3650,
    }


def _default_live_signal_symbols() -> list[str]:
    """실시간 페이퍼 러너(WAN-25)가 감시할 기본 심볼 = 수집 유니버스 전부(WAN-307 이후 12종목).

    **WAN-191(사용자 결정 2026-07-25)에서 BTC 단독 → 9종목으로 확대**했다. 옛 BTC 단독은
    WAN-111 원칙("유니버스 확장은 측정·수집 대상이지 실거래 승인이 아니다") 때문에 좁게
    뒀던 것인데, 사용자가 페이퍼 감시 대상을 9종목 전부로 넓히기로 했다 — **여전히 페이퍼**
    이므로 그 원칙과 충돌하지 않는다(실거래 `LIVE_TRADING=true` 승인은 별개, 불변).

    `_default_symbols()`를 그대로 물려받아 수집 유니버스와 항상 일치시킨다 — 두 목록이
    갈라지면 감시 대상에 든 심볼이 수집되지 않아 조용히 낡은 데이터를 본다.
    ⚠️ 신규 3종목(DOGE·LINK·LTC)은 펀딩 데이터가 아직 0행이라(WAN-178 백필 전) 페이퍼
    손익에서 펀딩비가 0으로 잡혀 롱 손익이 소폭 부풀 수 있다 — **시그널 자체엔 무관**하고
    손익 추적에만 영향, 백필되면 저절로 해소된다.
    """
    return _default_symbols()


def _default_live_signal_timeframes() -> list[str]:
    """실시간 페이퍼 러너(WAN-25)가 감시할 기본 타임프레임 = 작업 TF 4개.

    **WAN-191(사용자 결정 2026-07-25)에서 1h 단독 → 15m·1h·4h로 확대**했고,
    **WAN-246(WAN-252 흡수, 2026-08-05)에서 2h를 추가**해 15m·1h·2h·4h가 됐다(채택 좌표의
    작업 TF, WAN-182 4h 승격 + WAN-252 2h 승격). 9종목 × 4TF = 36 조합을 감시한다.

    ⚠️ **2h는 DB에 물리 적재하지 않는다** — `OhlcvStore.load`가 1h 두 봉을 무손실
    리샘플로 파생하므로(WAN-24, `data.storage._DERIVED_TIMEFRAMES={"2h":"1h"}`) 1h만
    신선하면 2h는 공짜다. 러너의 상위TF 로딩(`self._store.load(symbol, timeframe)`)이 이
    파생 경로를 그대로 타고, 봉 마감·만료 계수는 `timeframe_to_ms("2h")`(=7,200,000ms)로
    2시간 경계를 일반 처리한다(TF 특수 분기 없음).
    """
    return ["15m", "1h", "2h", "4h"]


def _default_paper_trade_notify_events() -> list[str]:
    """존-지정가 페이퍼 러너 매매 알림(WAN-189)의 기본 이벤트.

    실시간은 체결·청산만, 만료·예약은 일일 요약 한 줄에만 실린다(스팸 방지 — 9종목 ×
    3TF면 하루 수십 건이라 만료를 매번 알리면 시끄럽다).
    """
    return ["filled", "exit", "daily_summary"]


#: 저장소 루트(= 이 패키지의 부모 디렉터리).
#:
#: WAN-354: `env_file=".env"`는 **CWD 기준 상대 경로**라, 저장소 밖에서 실행하면 `.env`가
#: 조용히 무시되고 코드 기본값으로 돈다(실측: `cd /tmp` → `backtest_jobs` 4). 서버에서
#: 크론은 `cd <저장소>`를 하고 systemd 유닛은 `WorkingDirectory=<저장소>`를 두므로 오늘은
#: 우연히 맞지만, 그 우연이 깨지는 순간 **「설정했다고 믿으면서 기본값으로 도는」** 상태가
#: 된다(WAN-91/95/112/123/159와 같은 부류의 조용한 실패). 그래서 저장소 루트의 `.env`를
#: **폴백으로** 함께 읽는다.
_REPO_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """환경변수/.env 기반 설정 값."""

    model_config = SettingsConfigDict(
        # 뒤쪽 파일이 이긴다(pydantic-settings 규약) — 즉 **CWD의 `.env`가 여전히 최우선**
        # 이고 저장소 루트 판은 그것이 없을 때만 쓰인다. 기존 동작은 그대로 두고 구멍만
        # 막는 순수 추가다(WAN-354 §1). 실제 환경변수는 어느 `.env`보다도 이긴다.
        env_file=(_REPO_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        env_prefix="ALPHABLOCK_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    # 바이낸스 API 자격 증명 (없으면 공개 데이터만 사용)
    binance_api_key: str = Field(default="")
    binance_api_secret: str = Field(default="")

    # 바이낸스 선물 테스트넷(WAN-27). 실계좌 실거래 전 안전 검증용.
    # use_testnet=True면 create_exchange가 set_sandbox_mode로 테스트넷 엔드포인트를 쓰고
    # 아래 testnet 키만 주입한다. **실계좌 키는 테스트넷 경로로 절대 새지 않는다**(별도 필드).
    use_testnet: bool = Field(default=False)
    testnet_api_key: str = Field(default="")
    testnet_api_secret: str = Field(default="")

    # 거래 시장: 현물(spot) 또는 선물(future). 본 프로젝트는 USDⓈ-M 무기한 선물이 기본.
    market_type: Literal["spot", "future"] = Field(default="future")

    # 레거시 단일 심볼 / 타임프레임 (엔트리포인트 요약 등에서 사용)
    symbol: str = Field(default="BTC/USDT:USDT")
    timeframe: str = Field(default="1h")

    # 수집 대상 심볼·타임프레임 목록 (설정으로 추가·변경 가능)
    symbols: list[str] = Field(default_factory=_default_symbols)
    timeframes: list[str] = Field(default_factory=_default_timeframes)

    # 타임프레임별 백필 룩백(일). 저장된 데이터가 없을 때 이만큼 과거부터 수집한다.
    backfill_lookback_days: dict[str, int] = Field(default_factory=_default_backfill_lookback_days)

    # 수집 데이터 SQLite 경로 (OHLCV·펀딩비 공용)
    db_path: str = Field(default="data/ohlcv.db")

    # 펀딩비(funding rate) 수집 설정
    funding_enabled: bool = Field(default=True)  # 펀딩 수집 on/off
    funding_refresh_interval_seconds: int = Field(default=300)  # 현재 펀딩비 갱신 간격(초)
    funding_backfill_lookback_days: int = Field(default=30)  # 저장분 없을 때 백필 룩백(일)
    # 저장분이 없을 때 이 날짜(ISO, 예 "2023-07-01")부터 펀딩을 백필한다. 설정하면
    # 룩백일수 대신 우선한다 — 백테스트 구간 전체를 커버하려면 이 값을 쓴다(WAN-63).
    # None이면 기존 룩백(30일) 동작을 유지한다.
    funding_backfill_start: str | None = Field(default=None)

    # 팔의 후보 풀 일봉 수집 + 매주 종목 목록 계산(WAN-451 ③ 단계 · 결정 ①나 ②나).
    # 켜면 수집기가 지금 상장된 USDT 무기한 전체의 **1d만** REST로 모으고(하루 1회 ·
    # 00:00 UTC + 지연) 월요일마다 거래대금 상위 31종목 목록을 `universe_rotations`에 남긴다.
    # 첫 적재는 수백 종목 × 1~2쪽이라 요청 간격을 둔다(바이낸스 가중치 한도). 기본 꺼짐 —
    # 켜도 1분봉 수집 종목·러너 감시 종목은 아직 안 바뀐다(다음 단계).
    universe_enabled: bool = Field(default=False)
    universe_refresh_delay_seconds: float = Field(default=120.0, ge=0)
    universe_request_interval_seconds: float = Field(default=0.5, ge=0)
    # 팔 수집 계획(그 주 목록 + 보유 종목)이 바뀌었는지 수집기가 다시 보는 간격(초).
    universe_plan_check_seconds: float = Field(default=60.0, gt=0)

    # 백테스트 손익에 펀딩비를 반영할지(WAN-91). 위 `funding_enabled`(수집 on/off)와
    # 별개 개념이다 — 이 값은 `BacktestConfig.funding_enabled`에 실린다
    # (`risk_sizing_enabled`와 동일 패턴, `default_backtest_config`가 배선).
    # 기본 True: 무기한선물은 보통 펀딩비가 손익에 실제로 걸리므로, 반영을 기본으로
    # 켜서 호출부가 깜빡 빠뜨려도 조용히 비용이 누락되지 않게 한다(WAN-65의 risk_sizing
    # 조용한 실패와 같은 유형). 단, 이 플래그만으로는 아무 것도 바뀌지 않는다 — 실제
    # 펀딩비 반영에는 호출부가 `data.FundingRateStore.get_rates(symbol, ...)`로 조회한
    # `funding_rates`를 `evaluate`/`run_backtest`에 별도로 전달해야 한다(심볼별 데이터라
    # `default_backtest_config`가 알 수 없다). 전달하지 않으면 `funding_missing_policy`에
    # 따라 커버리지 0%로 명시적으로 드러난다(비용을 0으로 채우고 "반영했다"고 하지 않음).
    backtest_funding_enabled: bool = Field(default=True)
    # 펀딩비 데이터가 없는 구간의 정책. "zero"=0으로 채우고 진행(커버리지는 낮게
    # 보고됨), "error"=중단. 기본은 기존 리포트들을 깨지 않도록 "zero".
    backtest_funding_missing_policy: Literal["zero", "error"] = Field(default="zero")

    # 백테스트 병렬 워커 기본 수(WAN-294). `backtest.run`·리포트 모듈이 `--jobs`를
    # 명시하지 않았을 때 이 값으로 fan-out한다(`harness.default_jobs`가 읽는다). 기본 4는
    # 애플 실리콘 M1의 성능 코어 수 — `--jobs auto`(=os.cpu_count())는 M1에서 효율 코어까지
    # 8을 세 오버서브되므로(WAN-121 각주), 실효 상한인 성능 코어 수를 기본으로 고정한다.
    # ⚠️ 리터럴이 아니라 설정값이라 코어 수가 다른 리눅스 서버(WAN-174)에선
    # `ALPHABLOCK_BACKTEST_JOBS`로 덮는다. 명시적 `--jobs N`/`--jobs auto`는 이 값을 이긴다.
    # `--jobs`는 결과를 안 바꾸는 순수 성능 노브라(WAN-121: 직렬=병렬 비트 동일) 이 기본값
    # 변경도 측정값·재현성을 흔들지 않는다.
    backtest_jobs: int = Field(default=4, ge=1)

    # 전략 규칙(WAN-23): 진입=오더블록+RSI, 익절=EMA/VWMA 선 도달, 손절=오더블록 무효화.
    # 기본값은 트레이딩뷰 설정과 일치. 개별 필드는 ALPHABLOCK_CONFLUENCE__<필드명>로 덮어쓴다.
    # 예: ALPHABLOCK_CONFLUENCE__RSI_OVERSOLD=25
    confluence: ConfluenceParams = Field(default_factory=ConfluenceParams)

    # 실시간 시그널 러너 + 텔레그램 알림 (WAN-25, 페이퍼 모드).
    # 텔레그램 봇 토큰/대화 ID는 비밀이므로 코드에 두지 않고 env로만 주입한다.
    # 예: ALPHABLOCK_TELEGRAM_BOT_TOKEN=123:abc, ALPHABLOCK_TELEGRAM_CHAT_ID=123456
    telegram_bot_token: str = Field(default="")
    telegram_chat_id: str = Field(default="")
    # 「/잔고」 · 「/월별」 언제든 조회(WAN-457 §2) — 러너 안 데몬 스레드가 getUpdates 롱폴링으로
    # 받는다.
    # 읽기 전용 조회뿐이고 위 chat_id에서 온 메시지에만 답한다. 텔레그램이 설정돼 있어야
    # 돈다. 같은 봇 토큰을 다른 곳(웹훅 · 다른 봇 프로세스)에서 읽고 있으면 끈다.
    telegram_commands_enabled: bool = Field(default=True)
    # 옛 오더블록 페이퍼의 고정 감시 좌표(수집 대상의 부분집합). ⚠️ 러너는 더 이상 이 값으로
    # 시리즈를 만들지 않는다 — 팔은 매주 종목 목록 × 팔 TF로 감시한다(WAN-451 옛 규칙 정리).
    # 대시보드 표시 범위·좌표 드리프트 점검·러너 주기 예산(Health)이 아직 읽는다.
    live_signal_symbols: list[str] = Field(default_factory=_default_live_signal_symbols)
    live_signal_timeframes: list[str] = Field(default_factory=_default_live_signal_timeframes)
    # 폴링 간격(초). 새 확정봉이 저장됐는지 이 주기로 확인한다.
    live_poll_interval_seconds: int = Field(default=60, ge=1)
    # 📌 옛 오더블록 페이퍼의 설정(`live_tick_feed_enabled`·`live_tick_feed_exchange`·
    # `live_reentry_entry_rule`)은 WAN-451 옛 규칙 정리로 없어졌다. 서버 `.env`에 남아 있어도
    # 아무 일도 안 한다(`extra="ignore"` — 모르는 키는 무시된다, 회귀 테스트가 고정).
    # 「팔 + 추세추종」 페이퍼 단계 스위치(WAN-451 · 사용자 결정 2026-10-14 범위 B 단계적).
    # ② 단계 = 옛 오더블록 페이퍼를 끄고(⑦ 병행 없음) 엔진 C만 돌린다:
    #   ALPHABLOCK_LIVE_ZONE_LIMIT_ENABLED=false + ALPHABLOCK_LIVE_TSMOM_ENABLED=true
    # 🚨 기본값은 손대지 않았다(오더블록 켬 · 엔진 C 끔 · 팔 끔) — 이 스위치를 넘기는 순간이
    # 규칙이 바뀌는 리셋 이음매(`scripts/paper-reset.sh`, WAN-392/399)라 배포만으로 조용히
    # 바뀌면 안 된다. ⚠️ 옛 오더블록 페이퍼는 없어졌으므로(WAN-451 옛 규칙 정리) **오더블록을
    # 켜고 팔을 끈 조합은 러너가 기동을 거부한다** — 팔을 켜거나(③) 오더블록을 끈다(②).
    # 엔진 C·팔을 켜면 일 손실 서킷브레이커는 **꺼진다**(⑧ — 정본에 없는 규칙).
    live_zone_limit_enabled: bool = Field(default=True)
    live_tsmom_enabled: bool = Field(default=False)
    # ③ 단계 = 스토캐스틱 팔 진입·청산 규칙(WAN-451). 켜면 러너가 함께 맞아야 하는 설정
    # (첫 탭만 · 5bp 관통 · 거래당 리스크 2.552%)을 기동 때 검사하고 어긋나면
    # **기동을 거부**한다(조용히 덮어쓰지 않는다 — 라벨만 붙는 사고 방지). 서킷브레이커도 끈다(⑧).
    # 종목 목록 스위치(UNIVERSE_ENABLED)도 켜야 기동한다(매주 목록 · 목록 밖은 새 진입 거부).
    # 몰림 규칙(직전 24h 신호 수 · BTC 4h −2.5% · 예산 10)도 함께 돈다(탭별 주문의 체결을 센다).
    live_arm_enabled: bool = Field(default=False)
    # 오래된 존 기억(WAN-451): 팔은 시리즈를 처음 볼 때 이 일수만큼의 확정봉으로 오더블록을 찾고
    # (정본 팔 후보의 98.4%가 존 나이 730일 이내), 그 뒤로는 창 밖으로 밀린 살아 있는 존을 엔진이
    # 기억한다. 수집기는 팔 종목의 이 일수만큼 상위TF 이력을 갖춘다.
    live_zone_memory_days: int = Field(default=730, ge=0)
    # 전략 재평가 시 각 시리즈에서 사용할 최근 봉 수(최장 EMA 365봉 워밍업 여유 포함).
    live_signal_lookback_bars: int = Field(default=1500, ge=1)
    # 이미 보낸 신호를 기록해 재시작 시 중복 발송을 막는 상태 파일 경로.
    live_signal_state_path: str = Field(default="data/live_signals_state.json")
    # 러너 운영 상태(하트비트·페이퍼 포지션·최근 신호)를 남겨 Health 대시보드(WAN-30)가
    # 읽는 파일 경로. 러너가 매 폴링마다 갱신한다.
    live_runtime_state_path: str = Field(default="data/live_runtime_state.json")
    # 재시작 공백 따라잡기 재생 한도(시간, WAN-306). 러너가 죽어 있던 구간이 이 한도
    # 이내면 저장된 1분봉으로 그 사이의 체결·청산·만료를 페이퍼 집행해 「끊긴 적
    # 없는 것처럼」 잇고, 넘으면 명시적으로 초기화한다(대기 주문은 `discarded_restart`,
    # 조용한 재구성 금지).
    live_catchup_max_hours: float = Field(default=48.0, gt=0)
    # 데이터 신선도(수집 멈춤)를 stale로 볼 지연 배수. TF 주기 대비 이 배수를 넘으면 경고.
    health_stale_multiplier: float = Field(default=2.5, gt=0)

    # 존-지정가 페이퍼 러너 매매 알림(WAN-189). 체결·청산을 텔레그램으로 보낸다(WAN-32/25
    # 경로 재사용, 페이퍼 한정). 텔레그램 미설정이면 드라이런(로그만). 기본은 켬 — 이 러너의
    # 매매 이벤트가 폰에 안 오던 빈틈을 메우는 게 이 이슈의 목적이라 기본으로 흐르게 한다.
    # 이벤트 종류는 아래 목록으로 켠다(만료·예약은 실시간 없이 일일 요약 한 줄에만).
    paper_trade_notify_enabled: bool = Field(default=True)
    paper_trade_notify_events: list[str] = Field(default_factory=_default_paper_trade_notify_events)

    # 상시 구동 수집기 하트비트(WAN-31). 수집기가 살아있음을 남기는 파일과, Health가
    # 생존 판정에 쓰는 기대 하트비트 간격(초). min_interval은 파일 쓰기 스로틀.
    collector_heartbeat_path: str = Field(default="data/collector_heartbeat.json")
    collector_heartbeat_interval_seconds: int = Field(default=60, ge=1)
    collector_heartbeat_min_interval_seconds: int = Field(default=5, ge=0)

    # 스트림 자동 복구 워치독(WAN-173). 조용히 멈춘(half-open) 웹소켓을 스스로 재접속·재시작.
    # (1) 스트림 유휴 타임아웃(초): 이 시간 안에 메시지가 없으면 stall로 보고 강제 재접속한다.
    #     바이낸스 kline은 미확정 봉 갱신을 수초 간격으로 밀어 주므로 90s 무수신은 확실한
    #     half-open이다 — 정상 봉 간격보다 넉넉해 오탐하지 않는다.
    collector_stream_idle_timeout_seconds: float = Field(default=90.0, gt=0)
    # (1′) 「저장 없음」 여유(초, WAN-461): 연결마다 「가장 짧은 TF + 이 값」 동안 메시지는 오는데
    #     확정봉을 하나도 저장하지 못하면 그 연결이 멎은 것으로 보고 전 연결을 다시 붙인다.
    #     1분봉이 섞인 연결이면 60+120 = 180초. 유휴 감시(메시지가 안 옴)와 짝을 이룬다.
    collector_stream_progress_grace_seconds: float = Field(default=120.0, gt=0)
    # 재접속 백오프 상한(초). 지수 백오프로 재시작 폭주를 막되 상한을 둬 복구를 포기하지 않는다.
    collector_reconnect_max_backoff_seconds: float = Field(default=60.0, gt=0)
    # 이만큼(초) 버틴 접속은 정상으로 보고 연속 재접속 카운터(백오프·「재접속 #N」)를
    # 리셋한다(WAN-461).
    collector_reconnect_healthy_after_seconds: float = Field(default=120.0, gt=0)
    # (2) 프로세스 레벨 워치독. 하트비트가 이 시간(초) 넘게 안 갱신되면 이벤트 루프가 통째로
    #     멎은 것으로 보고 프로세스를 종료해 systemd/launchd 재시작을 유도한다(hang→exit).
    #     스트림 유휴 타임아웃보다 넉넉해 in-process 재접속이 먼저 시도되게 한다.
    collector_watchdog_timeout_seconds: float = Field(default=300.0, gt=0)
    # 프로세스 워치독 폴링 주기(초).
    collector_watchdog_poll_seconds: float = Field(default=15.0, gt=0)
    # 프로세스 레벨 워치독 on/off. 끄면 스트림 유휴 재접속만 동작한다.
    collector_watchdog_enabled: bool = Field(default=True)
    # ⚠️ (2)의 「진행」은 WAN-470부터 **메시지 수신이 아니라 새 봉(웹소켓 새 확정봉 · REST 수집 ·
    #     기동 백필 진척)**이다 — 메시지만 오고 새 봉이 없던 2026-10-22 4.5시간 정지를 못 잡았다.
    # (3) 웹소켓 워치독(WAN-470): 웹소켓이 이 시간(초) 넘게 **새** 확정봉을 하나도 못 주면 종료한다.
    #     REST 이중 수집이 데이터를 메우는 동안에도 웹소켓 경로가 조용히 죽어 있지 않게 하는
    #     상한이다
    #     (재접속은 「저장 없음」 감시가 먼저 시도한다 — 이건 그래도 안 살아날 때).
    collector_stream_watchdog_timeout_seconds: float = Field(default=900.0, gt=0)

    # 확정봉 REST 이중 수집(WAN-470 §0). 매 분 마감 + 오프셋(초)마다 수집 계획의 시리즈 중
    # 「닫혔는데 아직 없는 봉」을 REST로 받는다. 웹소켓이 건강하면 확정 이벤트가 먼저 와
    # 요청이 거의 안 나간다.
    collector_rest_poll_enabled: bool = Field(default=True)
    collector_rest_poll_offset_seconds: float = Field(default=5.0, ge=0, lt=60)
    # 한 시리즈를 한 번에 거슬러 받는 최대 봉 수(그보다 긴 구멍은 접속 직후 따라잡기·갭 복구 몫).
    collector_rest_poll_max_bars: int = Field(default=500, ge=1)

    # GC 진단·손잡이(WAN-477) — 둘 다 기본 꺼짐 · 수집 결과 불변.
    # (1) 세대 2(전체) 수거가 이 시간(ms) 이상 걸리면 WARNING 한 줄(None = 끔). 서버 09:03 「43초
    #     동시 공백」이 GC 전체 수거(스왑 재읽기)인지 가리는 측정용이다.
    collector_gc_log_min_ms: float | None = Field(default=None, ge=0)
    # (2) 기동 백필이 끝나면 그때까지의 객체를 `gc.freeze()`로 얼린다 — 이후 전체 수거가 건드리지
    #     않는다. 얼린 객체의 순환 쓰레기는 수거되지 않으므로 손잡이로만 둔다.
    collector_gc_freeze_after_start: bool = Field(default=False)

    # OHLCV 갭 자동 탐지·복구 백필(WAN-35). 저장된 시리즈의 내부 누락 봉을 찾아 그
    # 구간만 재수집한다. 수집 데몬(`alphablock collect`) 시작 시 1회 자동 점검을 켜는
    # 기본값(repair_on_start=True)과, 마지막 복구 요약을 남겨 Health 뷰가 읽는 파일 경로.
    repair_on_start: bool = Field(default=True)
    repair_state_path: str = Field(default="data/repair_state.json")
    # 시작 점검이 보는 창(일). 6년 DB에서 전 구간 갭 스캔은 45 시리즈에 ~40초(콜드)라
    # 웹소켓 접속을 그만큼 늦춘다(WAN-187) — 시작 시엔 최근 창만 보고, 전 구간 점검은
    # `alphablock backfill --repair`/`verify`가 맡는다. 0이면 예전처럼 전 구간.
    repair_on_start_lookback_days: int = Field(default=7, ge=0)

    # 운영 상태(Health) 워치(WAN-32). WAN-30 판정을 주기적으로 점검해 이상 시 텔레그램
    # 경고를 보낸다. stale 판정 배수는 위 health_stale_multiplier를 공유한다.
    # 점검 주기(초): 이 간격마다 상태를 점검한다.
    health_watch_interval_seconds: int = Field(default=600, ge=1)
    # 쿨다운(초): 동일 이상은 이 시간 내 1회만 경고(플래핑 방지).
    health_watch_cooldown_seconds: int = Field(default=3600, ge=0)
    # 발효 중인 경고 상태를 남겨 재시작 시 중복/누락을 막는 상태 파일 경로.
    health_watch_state_path: str = Field(default="data/health_watch_state.json")
    # 수집기 자동 재시작 백스톱(WAN-470). 기본 격자(설정 심볼 × 설정 TF — 팔 목록 교체와 무관)의
    # 시리즈가 「다음 봉이 닫힌 지 이 시간(초)」 넘게 비어 있으면 워치가 수집기에 SIGTERM을 보낸다
    # (systemd `Restart=always`가 다시 띄우고 기동 백필·꼬리 따라잡기가 공백을 메운다). 쿨다운·하루
    # 상한으로 재시작 고리를 막는다. 수집기 안 원인이 무엇이든 공백을 수십 분 안으로 닫는
    # 바깥 상한이다.
    health_watch_collector_restart_enabled: bool = Field(default=True)
    health_watch_collector_restart_after_seconds: int = Field(default=600, ge=60)
    health_watch_collector_restart_cooldown_seconds: int = Field(default=1800, ge=0)
    health_watch_collector_restart_max_per_day: int = Field(default=6, ge=0)

    # 대시보드 상시 구동·자동 새로고침(WAN-48). launchd 데몬으로 상주시켜 터미널
    # 없이 북마크(http://localhost:<port>)로 확인한다. port는 설치 스크립트가
    # 읽어 plist에 싣고, refresh_seconds는 대시보드가 읽어 운영 상태 탭을 주기적으로
    # 자동 갱신한다(0이면 자동 갱신 끔). 로컬(127.0.0.1) 바인딩만 하며 외부 노출은 안 한다.
    dashboard_port: int = Field(default=8501, ge=1, le=65535)
    dashboard_refresh_seconds: int = Field(default=60, ge=0)

    # 리스크 기반 포지션 사이징(WAN-26). 손절 거리에 반비례해 수량을 역산한다.
    # 백테스트·실행이 공용으로 쓰며, 기본은 켬(risk_sizing_enabled=True).
    # 개별 필드는 ALPHABLOCK_RISK_SIZING__<필드명>로 덮어쓴다.
    # 예: ALPHABLOCK_RISK_SIZING__RISK_PER_TRADE=0.02
    risk_sizing_enabled: bool = Field(default=True)
    risk_sizing: PositionSizingParams = Field(default_factory=PositionSizingParams)

    # 실시간 페이퍼 러너의 레버리지 북(WAN-171 = WAN-45의 2단계). 칸=(종목,TF)마다
    # 1포지션 · 여러 칸 동시 · 한 지갑(공유 자본) · 배수 N. 기본값 = 채택 북(cap_only 5배,
    # WAN-213 재-베이스라인). 러너가 이 설정을 백테스트와 **같은** `resolve_book_sizing`으로
    # 집행에 배선한다(로직 이중화 금지). 개별 필드는 ALPHABLOCK_LIVE_LEVERAGE_BOOK__<필드명>로
    # 덮어쓴다 — 예: WAN-45 단일 포지션 회귀는 ALPHABLOCK_LIVE_LEVERAGE_BOOK__LEVERAGE_MULTIPLE=1
    # + ALPHABLOCK_LIVE_LEVERAGE_BOOK__LEVERAGE_MODE=combined(= LEGACY_BOOK_PARAMS).
    # ⚠️ 페이퍼 한정 검증이다 — 배수를 올려도 실주문은 안 나가고(ALPHABLOCK_LIVE_TRADING=false
    # 불변) 「엣지 없음」도 불변이다. 레버리지는 위험의 모양만 바꾼다(WAN-90/169 · "5배가
    # 안전"으로 읽지 말 것).
    live_leverage_book: LeverageBookParams = Field(default_factory=LeverageBookParams)

    # 실행 리스크 한도(WAN-9). 사이징(WAN-26)과 별개로 신규 진입을 차단하는 상한:
    # 최대 명목/레버리지, 동시 포지션 수, 일일 손실 서킷브레이커.
    # 개별 필드는 ALPHABLOCK_RISK_LIMITS__<필드명>로 덮어쓴다.
    # 예: ALPHABLOCK_RISK_LIMITS__DAILY_LOSS_LIMIT_FRACTION=0.03
    risk_limits: RiskParams = Field(default_factory=RiskParams)
    # 실행 엔진(페이퍼) 시작 자본. 리스크·사이징·손익 정산의 기준.
    paper_equity: float = Field(default=10_000.0, gt=0)

    # 체결 비용 모델(WAN-37). 메이커/테이커 수수료 + 슬리피지의 **단일 소스**로,
    # 백테스트와 페이퍼가 같은 값을 공유해 두 경로의 손익이 같은 산식으로 나오게 한다(
    # live.runner 가 이 값을 읽어 손익 비용을 산정한다). 펀딩비는 funding_enabled
    # 수집분(WAN-16/20)을 별도로 가감한다. 개별 필드는 ALPHABLOCK_COSTS__<필드명>로
    # 덮어쓴다. 예: ALPHABLOCK_COSTS__TAKER_FEE_RATE=0.0005
    costs: CostModel = Field(default_factory=CostModel)

    # 페이퍼 성과 다이제스트(WAN-36). paper_trades(WAN-33)에서 한 기간의 성과 요약을
    # 만들어 텔레그램(WAN-32 경로)으로 주기적으로 보낸다(`scripts/paper_digest.py`).
    # 실제 발송은 이 값이 True이고 텔레그램이 설정된 경우에만 한다(기본 끔).
    paper_digest_enabled: bool = Field(default=False)
    # --since 미지정 시 기본 집계 창(일). 주 1회 실행이면 7이 자연스럽다.
    paper_digest_days: int = Field(default=7, ge=1)
    # 발송 요일(0=월 … 6=일)·시각(UTC 시). 스케줄러(cron/launchd)가 참고하는 값으로,
    # 스크립트 자체는 스케줄링하지 않는다. README "페이퍼 다이제스트" 절 참고.
    paper_digest_weekday: int = Field(default=0, ge=0, le=6)
    paper_digest_hour_utc: int = Field(default=0, ge=0, le=23)

    # 안전장치: 실제 주문 실행 여부. 기본은 반드시 False. live_trading=True여도
    # 실행 엔진은 실거래 브로커를 자동 생성하지 않고 명시적 주입을 요구한다(WAN-27).
    live_trading: bool = Field(default=False)

    @property
    def has_credentials(self) -> bool:
        """API 키와 시크릿이 모두 설정됐는지 여부."""
        return bool(self.binance_api_key) and bool(self.binance_api_secret)

    @property
    def has_testnet_credentials(self) -> bool:
        """테스트넷 API 키와 시크릿이 모두 설정됐는지 여부(WAN-27)."""
        return bool(self.testnet_api_key) and bool(self.testnet_api_secret)

    @property
    def telegram_configured(self) -> bool:
        """텔레그램 봇 토큰과 chat_id가 모두 설정됐는지 여부."""
        return bool(self.telegram_bot_token) and bool(self.telegram_chat_id)

    @property
    def effective_risk_sizing(self) -> PositionSizingParams | None:
        """활성화됐을 때만 사이징 파라미터를, 아니면 None을 반환한다.

        `BacktestConfig(risk_sizing=...)`에 그대로 넘길 수 있다. None이면 백테스트는
        `position_fraction` 고정 사이징으로 되돌아간다.
        """
        return self.risk_sizing if self.risk_sizing_enabled else None

    def lookback_days_for(self, timeframe: str, *, default: int = 30) -> int:
        """타임프레임의 백필 룩백(일)을 반환한다. 없으면 `default`."""
        return self.backfill_lookback_days.get(timeframe, default)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """설정 싱글턴을 반환한다."""
    return Settings()
