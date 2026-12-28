"""Coordinate the Alpaca stock strategies under shared account/order limits."""
from dataclasses import replace
import threading

from . import loop
from .allocation import NAMES, bot_share
from .engine import Engine
from .scalper import ScalpEngine
from .store import StrategyStore, utcnow
from .trend import TrendEngine

STRATEGIES = ("daily", "loop", "scalp", "trend")  # daily first: it records the shared account snapshot
# Removed bots; positions they still own pass to the scalper, which closes them (they were all day trades).
RETIRED = ("daytrade", "loop_day")


def strategy_contexts(config, store):
    if config.trading_mode != "both":
        return [(config, store)]
    contexts = []
    for mode in STRATEGIES:
        # strategy_fraction is the startup weight; sizing reads the live dashboard weights.
        cfg = replace(config, trading_mode=mode, coordinated=True)
        if mode == "loop":
            # Per-symbol tests must see the stress test's window, not the prediction bot's training history.
            cfg = replace(cfg, history_days=loop.HISTORY_DAYS)
        contexts.append((replace(cfg, strategy_fraction=max(.05, bot_share(cfg, store, mode))), StrategyStore(store, mode)))
    return contexts


class PortfolioEngine:
    def __init__(self, config, store):
        if config.trading_mode != "both":
            raise ValueError("PortfolioEngine requires TRADING_MODE=both")
        # The existing daily namespace/journal stays intact; the other bots get their own
        # namespaces in the same database. Never reinterpret another standalone journal as a daily book.
        if store.get("trading_mode", "daily") != "daily":
            raise ValueError("Use your daily DATA_DIR for parallel mode; this directory holds another standalone journal")
        self.config, self.store = config, store
        moved = store.transfer_owners(RETIRED, "scalp")
        if moved:
            store.event("decision", {"symbol": ", ".join(moved), "action": "SELL", "risk_exit": True,
                                     "reason": "Position eines entfernten Tageshandels-Bots; der Scalper schließt sie"})
        kinds = {"scalp": ScalpEngine, "trend": TrendEngine}
        self.engines = [kinds.get(cfg.trading_mode, Engine)(cfg, state) for cfg, state in strategy_contexts(config, store)]
        self.broker = self.engines[0].broker
        self.research_lock = threading.Lock()
        for engine in self.engines:
            engine.research_lock = self.research_lock
        self.stop = threading.Event()
        self.thread = self.monitor = None
        self.turn = self.training_turn = 0
        self.training_peers = []
        store.set("parallel_enabled", True)

    def start(self):
        self.monitor = threading.Thread(target=self.monitor_training, name="portfolio-training", daemon=True)
        self.thread = threading.Thread(target=self.run, name="portfolio-engine", daemon=True)
        self.monitor.start()
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        for engine in self.engines:
            engine.stop.set()
        if self.monitor:
            self.monitor.join(timeout=3)
        if self.thread:
            self.thread.join(timeout=3)
        for engine in self.engines:
            engine.shutdown()

    def training_tick(self):
        # Watchdog every existing worker, then admit at most one training process.
        workers = [*self.engines, *self.training_peers]
        failed = set()
        for engine in workers:
            try:
                engine.training_tick(allow_start=False)
            except Exception as exc:
                failed.add(engine)
                engine.store.set("training", {"status": "failed", "message": str(exc)[:200], "at": utcnow()})
        if any(e.trainer is not None for e in workers):
            return
        sequence = workers[self.training_turn:] + workers[:self.training_turn]
        for engine in sequence:
            if engine in failed:
                continue
            try:
                engine.training_tick()
            except Exception as exc:
                engine.store.set("training", {"status": "failed", "message": str(exc)[:200], "at": utcnow()})
                continue
            if engine.trainer is not None:
                self.training_turn = (workers.index(engine) + 1) % len(workers)
                break

    def monitor_training(self):
        while not self.stop.is_set():
            try:
                self.training_tick()
            except Exception as exc:
                self.store.event("error", {"message": str(exc)[:240], "component": "portfolio training"})
            self.stop.wait(2)

    def cycle(self):
        if not self.config.configured:
            for engine in self.engines:
                engine.store.set("engine", {"status": "setup", "message": "Add Alpaca credentials to .env", "at": utcnow()})
            self.store.set("portfolio_engine", {"status": "setup", "message": "Configure Alpaca", "at": utcnow()})
            return
        orders = self.broker.open_orders()
        reconciled = self.engines[0].executor.reconcile(orders)
        account, clock, positions = self.broker.account(), self.broker.clock(), self.broker.positions()
        snapshot = (account, clock, positions, orders, reconciled)
        sequence = self.engines[self.turn:] + self.engines[:self.turn]
        self.turn = (self.turn + 1) % len(self.engines)
        acted, failed = False, []
        # Check BOTH books' risk before either may enter. Once an order changes,
        # neither strategy may reuse the old account snapshot for another order.
        for phase in ("risk", "decisions"):
            for engine in sequence:
                if self.stop.is_set():
                    return
                try:
                    acted = engine.cycle(snapshot=snapshot, phase=phase, allow_action=not acted) or acted
                except Exception as exc:
                    acted = True  # An interrupted mutation may have reached Alpaca.
                    failed.append((engine.config.trading_mode, str(exc)[:160]))
                    engine.store.set("engine", {"status": "error", "message": str(exc)[:240], "at": utcnow()})
                    engine.store.event("error", {"message": str(exc)[:240]})
        self.store.set("portfolio_engine", {"status": "error" if failed else "running",
            # Name the failing bot and its error; the other bots keep running.
            "message": "Error in " + "; ".join(f"{NAMES.get(mode, mode)}: {message}" for mode, message in dict(failed).items())
                       + " (other bots keep running)" if failed else
                       "All bots running; each trades only with its weight",
            "at": utcnow()})

    def run(self):
        while not self.stop.is_set():
            try:
                self.cycle()
            except Exception as exc:
                self.store.set("portfolio_engine", {"status": "error", "message": str(exc)[:240], "at": utcnow()})
            self.stop.wait(self.config.poll_seconds)
