from dataclasses import dataclass
import math
import os
from pathlib import Path
import re


CHILD_MODES = ("loop", "loop_day", "scalp")


def readonly_token_problem(config):
    """Which rule an optional READONLY_API_TOKEN breaks; never repeats the token or another secret."""
    token = config.readonly_token
    if not token:
        return ""
    if len(token) < 32:
        return f"READONLY_API_TOKEN is {len(token)} characters long; it needs at least 32"
    bad = sorted({c if c.isprintable() and c != " " else repr(c) for c in token if not re.fullmatch(r"[A-Za-z0-9_\-.~]", c)})
    if bad:
        return f"READONLY_API_TOKEN may only contain letters, digits and - _ . ~ (found {' '.join(bad)})"
    others = {"DASHBOARD_PASSWORD": config.password, "ALPACA_API_KEY": config.api_key, "ALPACA_SECRET_KEY": config.api_secret,
              "FREELLM_API_KEY": config.llm_key, "TRADING212_API_KEY": config.trading212_key,
              "TRADING212_API_SECRET": config.trading212_secret, "TWELVEDATA_API_KEY": config.twelvedata_key}
    same = [name for name, value in others.items() if value and value == token]
    if same:
        return f"READONLY_API_TOKEN must be its own random value, not the same as {', '.join(same)}"
    return ""


def env_value(name, default=""):
    """A value from the environment; quotes around it (KEY="abc" in a Docker env file) are removed."""
    value = os.getenv(name, default).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def flag(name, default=False):
    value = os.getenv(name, str(default)).lower().strip()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


@dataclass(frozen=True)
class Config:
    data_dir: Path = Path("data")
    symbols: tuple = ("SPY", "QQQ", "IWM")
    # Scalper (app/scalper.py): very liquid stocks traded all day for a small profit target per share.
    scalp_symbols: tuple = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMD", "TSLA", "AMZN", "META", "GOOGL")
    scalp_horizon: int = 10             # minutes until the time exit
    scalp_min_profit: float = .05       # take-profit at least this many dollars per share
    scalp_atr_mult: float = 1.          # ... or this many one-minute ATRs, whichever is larger
    scalp_stop_ratio: float = 1.        # stop distance = take-profit distance × this
    scalp_min_probability: float = .6   # model probability that the take-profit comes first
    scalp_cost: float = .02             # assumed spread + slippage per share and round trip, in dollars
    scalp_max_positions: int = 3
    scalp_max_entries: int = 6          # per stock and day
    # Paper account only: also trade stocks whose model lost money in the morning test (to watch it live).
    scalp_trade_unvalidated: bool = False
    trading_mode: str = "daily"
    daytrade_capital_share: float = .5
    queue_daily_orders: bool = True
    # Internal child-strategy settings; the public mode may run both together.
    coordinated: bool = False
    strategy_fraction: float = 1.
    universe_mode: str = "market"
    scan_candidates: int = 20
    scan_interval_minutes: int = 30
    scan_min_price: float = 5
    scan_min_dollar_volume: float = 1000000
    daytrade_max_positions: int = 3
    daytrade_max_entries: int = 3
    daytrade_cooldown_minutes: int = 5
    daytrade_hold_minutes: int = 15
    daytrade_stop_loss: float = .01
    daytrade_take_profit: float = .02
    daytrade_close_minutes: int = 10
    # Winners may outlive the base holding period while their votes stay bullish.
    daytrade_run_minutes: int = 60
    daytrade_trail_trigger: float = .006
    daytrade_trail_gap: float = .004
    # Of four voters (three models plus LLM news or the day-trading setup).
    min_votes: int = 3
    # In a 20-session replay only the two published setups had a positive gross edge.
    daytrade_strategies: tuple = ("orb", "noise_breakout")
    api_key: str = ""
    api_secret: str = ""
    paper: bool = True
    allow_live: bool = False
    password: str = ""
    host: str = "127.0.0.1"
    port: int = 1337
    feed: str = "iex"
    history_days: int = 1800
    max_bars: int = 1500
    retrain_hours: int = 24
    # Expire each stock's trained model independently, even if its inputs are recent.
    model_max_age_hours: int = 168
    training_timeout: int = 900
    training_memory_mb: int = 4096
    # Sizing follows the account: this share of current equity, optionally capped in dollars (0 = no cap).
    capital_fraction: float = 1.
    capital: float = 0
    position_fraction: float = .10
    gross_fraction: float = .30
    # Risk-based sizing (app/sizing.py): a stop-out costs at most this share of the bot's budget,
    # and all of a bot's open positions together risk at most portfolio_heat.
    risk_per_trade: float = .01
    portfolio_heat: float = .06
    # Market posture (app/regime.py): share of gross_fraction usable in a cautious / defensive market.
    benchmark: str = "SPY"
    regime_caution: float = .6
    regime_defensive: float = .3
    # Losing-streak cooldown: after this many losing trades in a row a bot pauses new buys (0 = off).
    cooldown_losses: int = 3
    cooldown_hours: float = 24.
    daily_loss: float = .02
    stop_loss: float = .05
    take_profit: float = .10
    cost_bps: float = 10
    edge_bps: float = 10
    max_drawdown: float = .15
    min_trades: int = 5
    feedback_weight: float = 2.0
    validation_bars: int = 30
    llm_url: str = "https://ai.bastiwood.com/v1"
    llm_key: str = ""
    llm_models: tuple = ()
    origins: tuple = ("https://trade.bastiwood.com",)
    # Read-only API for an external assistant (e.g. a GPT Action); empty = disabled.
    readonly_token: str = ""
    readonly_daily_limit: int = 100
    # Why an unusable READONLY_API_TOKEN was switched off (shown at startup and in the dashboard).
    readonly_problem: str = ""
    # Trading-loop folder (strategien/, berichte/, risiko.py); None = no loop strategies available.
    loop_dir: Path = None
    loop_timeout: int = 900
    # Join a trade the strategy opened at most this many bars ago (0 = only fresh entry signals),
    # as long as the price is at most loop_join_max_gain above the strategy's own entry price.
    loop_join_bars: int = 3
    loop_join_max_gain: float = .02
    trading212_enabled: bool = False
    trading212_key: str = ""
    trading212_secret: str = ""
    trading212_paper: bool = True
    trading212_allow_live: bool = False
    trading212_instruments: Path = None
    trading212_capital_fraction: float = 1.
    trading212_capital_cap: float = 0.
    trading212_prediction_share: float = .5
    # Of the three models (no news vote exists for non-US listings): 2 = majority.
    trading212_min_votes: int = 2
    # Demo account only: models that have not passed validation may still trade on a majority vote,
    # so the prediction book gathers real results. Never applies to a live account.
    trading212_research_trades: bool = True
    # Index listing for the European market posture (app/regime.py); must be in the instruments file.
    trading212_benchmark: str = "EXS1d_EQ"
    # Internal data/training identity; the public account remains Alpaca by default.
    broker_name: str = "alpaca"
    trading212_allow_fx: bool = False
    twelvedata_key: str = ""
    # Non-US candles/prices: "yahoo" (free, covers European exchanges) or "twelvedata" (paid plans for Europe).
    trading212_data_source: str = "yahoo"
    # Free European prices can lag a few minutes; older prices never size an order.
    trading212_max_quote_age: int = 1200
    reporting_currency: str = "EUR"
    def __post_init__(self):
        if self.broker_name not in {"alpaca", "trading212"}:
            raise ValueError("Unknown broker context")
        if not math.isfinite(self.trading212_prediction_share) or not 0 <= self.trading212_prediction_share <= 1:
            raise ValueError("TRADING212_PREDICTION_SHARE must be between 0 and 1")
        if self.trading212_min_votes not in {2, 3}:
            raise ValueError("TRADING212_MIN_AGREEING_VOTES must be 2 or 3")
        if self.trading212_enabled and self.trading_mode != "both" and not self.coordinated:
            raise ValueError("Trading 212's trading-loop requires TRADING_MODE=both")
        if not re.fullmatch(r"[A-Z]{3}", self.reporting_currency):
            raise ValueError("REPORTING_CURRENCY must be a three-letter currency code")
        if not math.isfinite(self.trading212_capital_fraction) or not .01 <= self.trading212_capital_fraction <= 1:
            raise ValueError("TRADING212_CAPITAL_FRACTION must be between .01 and 1")
        if self.trading212_data_source not in {"yahoo", "twelvedata"}:
            raise ValueError("TRADING212_DATA_SOURCE must be yahoo or twelvedata")
        if not 60 <= self.trading212_max_quote_age <= 3600:
            raise ValueError("TRADING212_MAX_QUOTE_AGE_SECONDS must be between 60 and 3600")
        if not math.isfinite(self.trading212_capital_cap) or not 0 <= self.trading212_capital_cap <= 10000000:
            raise ValueError("TRADING212_CAPITAL_CAP must be between 0 and 10000000 in account currency")
        if not self.symbols or len(self.symbols) > 50 or len(set(self.symbols)) != len(self.symbols):
            raise ValueError("Configure 1 to 50 unique US equity/ETF symbols")
        # "loop" is an internal child strategy of TRADING_MODE=both, never standalone modes.
        if self.trading_mode not in {"daily", "daytrade", "both", *CHILD_MODES} or self.universe_mode not in {"watchlist", "market"}:
            raise ValueError("TRADING_MODE must be daily/daytrade/both; UNIVERSE_MODE must be watchlist/market")
        if self.trading_mode in CHILD_MODES and not self.coordinated:
            raise ValueError("The trading-loop and scalper strategies run only inside TRADING_MODE=both")
        if (not self.scalp_symbols or len(self.scalp_symbols) > 30
                or any(not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", s) for s in self.scalp_symbols)):
            raise ValueError("SCALP_SYMBOLS needs 1 to 30 US stock/ETF symbols")
        if self.trading_mode in {"daytrade", "both", *CHILD_MODES} and not self.paper:
            raise ValueError("The daytrade and trading-loop strategies are currently paper-only")
        if any(not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", s) for s in self.symbols):
            raise ValueError("Only US equity/ETF symbols are supported")
        if self.feed not in ({"iex", "sip"} if self.broker_name == "alpaca" else {"trading212-yahoo", "trading212-twelvedata"}):
            raise ValueError("ALPACA_DATA_FEED must be iex or sip")
        if not self.llm_url.startswith(("http://", "https://")) or len(self.llm_models) > 1:
            raise ValueError("Set an HTTP FreeLLM base URL and at most one Llama model")
        if not self.paper and not self.allow_live:
            raise ValueError("Live trading requires ALLOW_LIVE_TRADING=true as well as ALPACA_PAPER=false")
        if self.host not in {"127.0.0.1", "localhost", "::1"} and not self.password:
            raise ValueError("DASHBOARD_PASSWORD is required for a non-loopback host")
        if not math.isfinite(self.capital) or self.capital != 0 and not 100 <= self.capital <= 10000000:
            raise ValueError("MAX_CAPITAL_USD must be 0 (no cap) or between 100 and 10000000")
        if not set(self.daytrade_strategies) <= {"orb", "noise_breakout", "vwap_pullback", "vwap_reversion"}:
            raise ValueError("DAYTRADE_STRATEGIES may contain orb, noise_breakout, vwap_pullback, vwap_reversion")
        bounds = {"capital_fraction": (.01, 1), "position_fraction": (.01, .20),
                  "gross_fraction": (.01, .80), "daily_loss": (.001, .10),
                  "stop_loss": (.005, .10), "take_profit": (.01, .30),
                  "cost_bps": (1, 100), "edge_bps": (0, 100),
                  "training_memory_mb": (256, 4096), "training_timeout": (10, 1800),
                  "history_days": (400, 3000), "max_bars": (300, 2000),
                  "retrain_hours": (12, 168), "model_max_age_hours": (12, 720), "port": (1, 65535), "feedback_weight": (1, 3),
                  "validation_bars": (20, 120), "scan_candidates": (1, 50),
                  "scan_interval_minutes": (15, 1440), "scan_min_price": (1, 10000),
                  "scan_min_dollar_volume": (100000, 10000000000),
                  "daytrade_max_positions": (1, 10), "daytrade_max_entries": (1, 20),
                  "daytrade_cooldown_minutes": (5, 120), "daytrade_hold_minutes": (5, 60),
                  "daytrade_stop_loss": (.005, .05), "daytrade_take_profit": (.01, .10),
                  "daytrade_close_minutes": (5, 60), "daytrade_capital_share": (.05, .95),
                  "strategy_fraction": (.05, 1), "min_votes": (2, 4),
                  "daytrade_run_minutes": (5, 240), "daytrade_trail_trigger": (.001, .05),
                  "daytrade_trail_gap": (.001, .05), "loop_timeout": (10, 1800),
                  "loop_join_bars": (0, 20), "loop_join_max_gain": (0, .10),
                  "scalp_horizon": (2, 60), "scalp_min_profit": (.01, 5), "scalp_atr_mult": (0, 10),
                  "scalp_stop_ratio": (.25, 4), "scalp_min_probability": (.5, .95), "scalp_cost": (0, 1),
                  "scalp_max_positions": (1, 20), "scalp_max_entries": (1, 50),
                  "risk_per_trade": (.001, .05), "portfolio_heat": (.01, .30), "regime_caution": (0, 1),
                  "regime_defensive": (0, 1), "cooldown_losses": (0, 20), "cooldown_hours": (1, 336)}
        for name, (lo, hi) in bounds.items():
            value = getattr(self, name)
            if not math.isfinite(value) or not lo <= value <= hi:
                raise ValueError(f"{name} must be between {lo} and {hi}")
        problem = readonly_token_problem(self)
        if problem:
            # The read-only API is optional: an unusable token switches only that API off, never the bot.
            object.__setattr__(self, "readonly_token", "")
            object.__setattr__(self, "readonly_problem", problem)
        if not 1 <= self.readonly_daily_limit <= 5000:
            raise ValueError("READONLY_API_DAILY_LIMIT must be between 1 and 5000")
        if self.position_fraction > self.gross_fraction:
            raise ValueError("Position limit cannot exceed gross exposure limit")
        if self.daytrade_run_minutes < self.daytrade_hold_minutes:
            raise ValueError("DAYTRADE_LET_WINNERS_RUN_MINUTES cannot be shorter than DAYTRADE_MAX_HOLD_MINUTES")
        if self.daytrade_trail_gap > self.daytrade_trail_trigger:
            raise ValueError("DAYTRADE_TRAIL_GAP cannot exceed DAYTRADE_TRAIL_TRIGGER; the trail would lock in a loss")

    def sizing_capital(self, equity):
        """The capital this bot may use at the current account equity."""
        base = max(0., equity) * self.capital_fraction
        return min(base, self.capital) if self.capital else base

    @property
    def loop(self):
        """Trades tested trading-loop stock strategy files (daily or intraday candles)."""
        return self.trading_mode in {"loop", "loop_day"}

    @property
    def loop_intraday(self):
        """The intraday trading-loop: strategy files with ZEITRAHMEN below one day."""
        return self.trading_mode == "loop_day"

    @property
    def same_day(self):
        """Strategies that trade inside one session and are flat before the close."""
        return self.trading_mode in {"daytrade", "loop_day", "scalp"}

    @property
    def scalp(self):
        """The scalper: many short trades a day on a fixed list of liquid stocks."""
        return self.trading_mode == "scalp"


    @property
    def configured(self):
        if self.broker_name == "trading212":
            return self.trading212_configured
        return all(v and not v.lower().startswith(("your_", "changeme")) for v in (self.api_key, self.api_secret))

    @property
    def trading212_configured(self):
        return self.trading212_enabled and all(v and not v.lower().startswith(("your_", "changeme"))
                                              for v in (self.trading212_key, self.trading212_secret))

    @property
    def threshold(self):
        return (2 * self.cost_bps + self.edge_bps) / 10000

    @property
    def intraday(self):
        return self.trading_mode == "daytrade"

    @property
    def effective_stop(self):
        return self.daytrade_stop_loss if self.intraday else self.stop_loss

    @property
    def effective_take_profit(self):
        return self.daytrade_take_profit if self.intraday else self.take_profit

    @property
    def poll_seconds(self):
        return 60 if self.trading_mode == "daily" else 15

    @classmethod
    def from_env(cls):
        return cls(
            data_dir=Path(os.getenv("DATA_DIR", "data-daytrade" if os.getenv("TRADING_MODE") == "daytrade" else "data")),
            symbols=tuple(s.strip().upper() for s in os.getenv("SYMBOLS", "SPY,QQQ,IWM").split(",") if s.strip()),
            scalp_symbols=tuple(s.strip().upper() for s in env_value("SCALP_SYMBOLS", "SPY,QQQ,AAPL,MSFT,NVDA,AMD,TSLA,AMZN,META,GOOGL").split(",") if s.strip()),
            scalp_horizon=int(env_value("SCALP_HOLD_MINUTES", "10")),
            scalp_min_profit=float(env_value("SCALP_MIN_PROFIT_USD", ".05")),
            scalp_atr_mult=float(env_value("SCALP_ATR_MULTIPLE", "1")),
            scalp_stop_ratio=float(env_value("SCALP_STOP_RATIO", "1")),
            scalp_min_probability=float(env_value("SCALP_MIN_PROBABILITY", ".6")),
            scalp_cost=float(env_value("SCALP_COST_USD", ".02")),
            scalp_max_positions=int(env_value("SCALP_MAX_POSITIONS", "3")),
            scalp_max_entries=int(env_value("SCALP_MAX_ENTRIES_PER_STOCK", "6")),
            scalp_trade_unvalidated=flag("SCALP_PAPER_TRADE_UNVALIDATED"),
            trading_mode=os.getenv("TRADING_MODE", "daily"), universe_mode=os.getenv("UNIVERSE_MODE", "market"),
            daytrade_capital_share=float(os.getenv("DAYTRADE_CAPITAL_SHARE", ".5")),
            queue_daily_orders=flag("QUEUE_DAILY_ORDERS", True),
            scan_candidates=int(os.getenv("SCAN_CANDIDATES", "20")),
            scan_interval_minutes=int(os.getenv("SCAN_INTERVAL_MINUTES", "30")),
            scan_min_price=float(os.getenv("SCAN_MIN_PRICE", "5")),
            scan_min_dollar_volume=float(os.getenv("SCAN_MIN_DOLLAR_VOLUME", "1000000")),
            daytrade_max_positions=int(os.getenv("DAYTRADE_MAX_POSITIONS", "3")),
            daytrade_max_entries=int(os.getenv("DAYTRADE_MAX_ENTRIES_PER_SYMBOL", "3")),
            daytrade_cooldown_minutes=int(os.getenv("DAYTRADE_COOLDOWN_MINUTES", "5")),
            daytrade_hold_minutes=int(os.getenv("DAYTRADE_MAX_HOLD_MINUTES", "15")),
            daytrade_stop_loss=float(os.getenv("DAYTRADE_STOP_LOSS", ".01")),
            daytrade_take_profit=float(os.getenv("DAYTRADE_TAKE_PROFIT", ".02")),
            daytrade_close_minutes=int(os.getenv("DAYTRADE_FLATTEN_MINUTES", "10")),
            daytrade_run_minutes=int(os.getenv("DAYTRADE_LET_WINNERS_RUN_MINUTES", "60")),
            daytrade_trail_trigger=float(os.getenv("DAYTRADE_TRAIL_TRIGGER", ".006")),
            daytrade_trail_gap=float(os.getenv("DAYTRADE_TRAIL_GAP", ".004")),
            min_votes=int(os.getenv("MIN_AGREEING_VOTES", "3")),
            daytrade_strategies=tuple(s.strip() for s in os.getenv("DAYTRADE_STRATEGIES", "orb,noise_breakout").split(",") if s.strip()),
            api_key=os.getenv("ALPACA_API_KEY", "").strip(), api_secret=os.getenv("ALPACA_SECRET_KEY", "").strip(),
            paper=flag("ALPACA_PAPER", True), allow_live=flag("ALLOW_LIVE_TRADING"),
            password=os.getenv("DASHBOARD_PASSWORD", ""), host=os.getenv("HOST", "127.0.0.1"),
            port=int(os.getenv("PORT", "1337")), feed=os.getenv("ALPACA_DATA_FEED", "iex"),
            history_days=int(os.getenv("HISTORY_DAYS", "1800")), max_bars=int(os.getenv("MAX_BARS", "1500")),
            retrain_hours=int(os.getenv("RETRAIN_HOURS", "24")),
            model_max_age_hours=int(os.getenv("MODEL_MAX_AGE_HOURS", "168")),
            training_timeout=int(os.getenv("TRAINING_TIMEOUT_SECONDS", "900")),
            training_memory_mb=int(os.getenv("TRAINING_MEMORY_MB", "4096")),
            feedback_weight=float(os.getenv("FEEDBACK_SAMPLE_WEIGHT", "2")),
            validation_bars=int(os.getenv("VALIDATION_BARS", "30")),
            capital=float(os.getenv("MAX_CAPITAL_USD", "0")),
            capital_fraction=float(os.getenv("CAPITAL_FRACTION", "1")),
            position_fraction=float(os.getenv("MAX_POSITION_FRACTION", ".10")),
            gross_fraction=float(os.getenv("MAX_GROSS_FRACTION", ".30")),
            risk_per_trade=float(env_value("RISK_PER_TRADE", ".01")),
            portfolio_heat=float(env_value("PORTFOLIO_HEAT", ".06")),
            benchmark=env_value("MARKET_BENCHMARK", "SPY").upper(),
            regime_caution=float(env_value("REGIME_CAUTION_SHARE", ".6")),
            regime_defensive=float(env_value("REGIME_DEFENSIVE_SHARE", ".3")),
            cooldown_losses=int(env_value("COOLDOWN_LOSING_TRADES", "3")),
            cooldown_hours=float(env_value("COOLDOWN_HOURS", "24")),
            daily_loss=float(os.getenv("MAX_DAILY_LOSS", ".02")),
            stop_loss=float(os.getenv("STOP_LOSS", ".05")), take_profit=float(os.getenv("TAKE_PROFIT", ".10")),
            cost_bps=float(os.getenv("COST_BPS_PER_SIDE", "10")), edge_bps=float(os.getenv("MIN_EDGE_BPS", "10")),
            llm_url=os.getenv("FREELLM_BASE_URL", "https://ai.bastiwood.com/v1").rstrip("/"),
            llm_key=os.getenv("FREELLM_API_KEY", ""),
            llm_models=tuple(s.strip() for s in os.getenv("FREELLM_MODELS", "").split(",") if s.strip()),
            # Relative paths start at the trading-bot folder, whatever the working directory.
            loop_dir=(Path(__file__).resolve().parent.parent / os.getenv("TRADING_LOOP_DIR", "trading-loop")).resolve(),
            loop_timeout=int(os.getenv("TRADING_LOOP_TIMEOUT_SECONDS", "900")),
            loop_join_bars=int(env_value("LOOP_JOIN_OPEN_TRADE_BARS", "3")),
            loop_join_max_gain=float(env_value("LOOP_JOIN_MAX_GAIN", ".02")),
            trading212_enabled=flag("TRADING212_ENABLED"),
            trading212_key=env_value("TRADING212_API_KEY"),
            trading212_secret=env_value("TRADING212_API_SECRET"),
            trading212_paper=flag("TRADING212_PAPER", True),
            trading212_allow_live=flag("TRADING212_ALLOW_LIVE_TRADING"),
            trading212_instruments=(Path(__file__).resolve().parent.parent / os.getenv("TRADING212_INSTRUMENTS_FILE", "config/trading212-instruments.json")).resolve(),
            trading212_capital_fraction=float(os.getenv("TRADING212_CAPITAL_FRACTION", "1")),
            trading212_capital_cap=float(os.getenv("TRADING212_CAPITAL_CAP", "0")),
            trading212_prediction_share=float(os.getenv("TRADING212_PREDICTION_SHARE", ".5")),
            trading212_min_votes=int(os.getenv("TRADING212_MIN_AGREEING_VOTES", "2")),
            trading212_allow_fx=flag("TRADING212_ALLOW_FX"),
            trading212_research_trades=flag("TRADING212_PAPER_RESEARCH_TRADES", True),
            trading212_benchmark=env_value("TRADING212_BENCHMARK", "EXS1d_EQ"),
            twelvedata_key=os.getenv("TWELVEDATA_API_KEY", "").strip(),
            trading212_data_source=env_value("TRADING212_DATA_SOURCE", "yahoo").lower(),
            trading212_max_quote_age=int(env_value("TRADING212_MAX_QUOTE_AGE_SECONDS", "1200")),
            reporting_currency=os.getenv("REPORTING_CURRENCY", "EUR").strip().upper(),
            origins=tuple(s.strip().rstrip("/").lower() for s in os.getenv("DASHBOARD_ORIGINS", "https://trade.bastiwood.com").split(",") if s.strip()),
            readonly_token=env_value("READONLY_API_TOKEN"),
            readonly_daily_limit=int(os.getenv("READONLY_API_DAILY_LIMIT", "100")))
