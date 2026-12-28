import hmac
import pandas as pd
from pathlib import Path
import psutil
from flask import Flask, jsonify, request, send_from_directory
from . import loop, readonly
from .candles import day_chart, scalp_trades
from . import sizing, streak
from .allocation import BOTS, NAMES, TRADING212_BOTS, allocation, bot_capital, bot_share, validate
from .broker import Alpaca, BrokerError
from .store import utcnow
from .feedback import summary_key
from .prediction_quality import forecast_quality
from .prediction_chart import payload as prediction_payload
from .universe import active_symbols
from .portfolio import strategy_contexts
from .decisions import position_context
from .accounts import overview_state
from .trading212_engine import context as trading212_context
from .trading212 import mappings as trading212_mappings
from .trend import ALPACA, INVEST

MAX_LOOP_STRATEGIES = 10
LOOP_BOTS = ("loop",)
# About 90 sessions of daily candles for the forecast chart.
DAILY_LOOKBACK_DAYS = 140


def create_app(config, store, broker_factory=Alpaca):
    contexts = {cfg.trading_mode: (cfg, state) for cfg, state in strategy_contexts(config, store)}
    parallel = config.trading_mode == "both"
    secondary_cfg, secondary = trading212_context(config) if config.trading212_enabled else (None, None)
    secondary_daily_cfg, secondary_daily = trading212_context(config, "daily") if config.trading212_enabled else (None, None)
    secondary_trend = trading212_context(config, "trend")[1] if config.trading212_enabled else None
    secondary_books = {"trend": secondary_trend, "loop": secondary, "daily": secondary_daily} if secondary else {}

    def secondary_share(strategy):
        return bot_share(config, store, strategy, among=TRADING212_BOTS)

    def trend_view(state, share, equity):
        """One broker's Trend-Bot for the dashboard; the candles are served by /api/trend/chart."""
        peak = state.get("equity_peak")
        return {"rows": state.get("trend_rows", []), "entries_enabled": state.get("entries_enabled", False),
                "halt": state.get("halt"), "share": share, "drawdown": 1 - equity / peak if peak and equity else None}

    def secondary_loop_tests(include_rows=False):
        available = {v["version"]: v for v in loop.catalogue(secondary_cfg)}
        out = []
        for version, record in loop.active_versions(secondary).items():
            result = secondary.get(f"loop_results:{version}") or {}
            problem = (secondary.get(f"loop_error:{version}") or {}).get("message")
            info = available.get(version)
            if not info:
                problem = "Strategy file is unavailable"
            elif info["sha256"] != record["sha256"]:
                problem = "Strategy changed since activation; retest and reactivate this version"
            elif not info["tradable"]:
                problem = info["note"]
            items = result.get("symbols", {}) if result.get("sha256") == record["sha256"] else {}
            rows = [{"symbol": symbol, "signal": item.get("signal"), "test": item.get("test"), "error": item.get("error")}
                    for symbol, item in items.items()]
            tested = [r for r in rows if r["test"]]
            errors = [r for r in rows if r["error"]]
            rejected = list(dict.fromkeys(r["test"].get("urteil", "Not qualified") for r in tested if not r["test"].get("gruen")))
            entry = {"version": version, "tested": len(tested), "green": sum(bool(r["test"].get("gruen")) for r in tested),
                "errors": len(errors), "error": problem or (errors[0]["error"] if errors else None), "rejections": rejected,
                "status": "error" if problem or errors else "complete" if tested else "waiting"}
            if include_rows:
                entry["rows"] = rows
            out.append(entry)
        return out

    def secondary_state():
        if secondary is None:
            return {"enabled": False, "configured": False}
        return {"enabled": True, "configured": config.trading212_configured,
                "mode": "paper" if config.trading212_paper else "live",
                "live_execution_allowed": config.trading212_allow_live,
                "entries_enabled": any(book.get("entries_enabled", False) for book in secondary_books.values()),
                "regime": secondary.root.get("market_regime:trading212"),
                "sizing": sizing.settings(config, store),
                "cooldown": {mode: streak.status(config, book) for mode, book in secondary_books.items() if mode != "trend"},
                "trend": trend_view(secondary_trend, secondary_share("trend"), (secondary.get("account") or {}).get("equity")),
                "loop": {"entries_enabled": secondary.get("entries_enabled", False), "share": secondary_share("loop"),
                         "ready_problem": secondary_resume_error("loop"), "tests": secondary_loop_tests()},
                "prediction": {"entries_enabled": secondary_daily.get("entries_enabled", False),
                    "share": secondary_share("daily"), "min_votes": config.trading212_min_votes,
                    "training": secondary_daily.get("training", {"status": "waiting for daily data"}),
                    "training_history": secondary_daily.history("training", 12),
                    "stocks": secondary_daily.get("stocks", []), "halt": secondary_daily.get("halt"),
                    "ready_problem": secondary_resume_error("daily")},
                "execution_policy": "parallel; each listing's own exchange hours; exits remain active when entries are paused",
                "engine": secondary.get("engine", {"status": "starting"}),
                "account": secondary.get("account"), "stocks": secondary.get("stocks", []),
                "halt": secondary.get("halt"), "rules": loop.risk_rules(config),
                "capital_fraction": config.trading212_capital_fraction, "capital_cap": config.trading212_capital_cap,
                "allow_fx": config.trading212_allow_fx, "data_source": config.trading212_data_source,
                "data_configured": config.trading212_data_source == "yahoo" or bool(config.twelvedata_key),
                "mappings": mapping_state(),
                "mapping_resolution": secondary.get("mapping_resolution", {}),
                "data_status": secondary.get("data_status", {"status": "waiting"}),
                "loop_evaluation": secondary.get("loop_evaluation", {"status": "waiting"}),
                "errors": secondary.get("data_errors", {}), "orders": secondary.orders(30),
                "ready_problem": secondary_resume_error(secondary_lead()),
                "diagnosis": secondary_diagnosis()}

    def secondary_diagnosis():
        """Step by step: where the Trading 212 chain currently stops, so "no trades" is never a mystery."""
        steps = []
        def step(name, ok, detail):
            steps.append({"step": name, "ok": ok, "detail": detail})
        engine = secondary.get("engine") or {}
        account = secondary.get("account") or {}
        fresh = bool(account.get("at")) and (pd.Timestamp.now(tz="UTC") - pd.Timestamp(account["at"])).total_seconds() <= 90
        step("Verbindung zum Konto", fresh,
             f"{account.get('mode', '')} · Kontowert {account.get('equity')} {account.get('currency', '')}" if fresh
             else (engine.get("message") if engine.get("status") in {"error", "setup", "blocked"} else None)
             or "noch keine aktuellen Kontodaten (Schlüssel, Berechtigungen und Demo/Live-Einstellung prüfen)")
        weighted = {mode for mode in secondary_books if secondary_share(mode) > 0}
        if "trend" in weighted:
            rows = secondary_trend.get("trend_rows") or []
            step("Trend-Bot", all(r.get("up") is not None for r in rows) if rows else None,
                 " · ".join(f"{r['index']}: {r['reason']}" for r in rows) or "wartet auf die ersten Tageskerzen")
        if weighted & {"loop", "daily"}:
            mapped = mapping_state()
            step("Werte aus der JSON-Datei", mapped["count"] > 0 and not mapped["error"],
                 mapped["error"] or f"{mapped['count']} Werte aus {mapped['file']}")
            errors = secondary.get("data_errors") or {}
            resolution = secondary.get("mapping_resolution", {})
            missing = resolution.get("errors", {s: e for s, e in errors.items() if "metadata" in e or "exchange" in e.lower()})
            unknown = secondary.get("unknown_exchanges") or []
            step("Bei Trading 212 gefunden", not missing,
                 (f"{len(missing)} nicht gefunden, z. B. {next(iter(missing))}: {next(iter(missing.values()))}" if missing
                  else f"alle {mapped['count']} Werte gefunden") +
                 (f" · {len(resolution['aliases'])} veraltete Ticker eindeutig zugeordnet" if resolution.get("aliases") else "") +
                 (f" · unbekannte Nicht-US-Börsennamen: {', '.join(unknown[:6])}" if unknown else ""))
            data = secondary.get("data_status") or {}
            step("Tageskerzen geladen", data.get("status") == "ready",
                 f"{data.get('loaded', 0)}/{data.get('total', mapped['count'])} Werte, Status {data.get('status', 'wartet')}"
                 + (f" · {len(errors)} mit Fehler, z. B. {next(iter(errors))}: {next(iter(errors.values()))}" if errors else ""))
        loop_rows, daily_rows = secondary.get("stocks") or [], secondary_daily.get("stocks") or []
        if "loop" in weighted:
            versions = loop.active_versions(secondary)
            green = sum(1 for r in loop_rows if (r.get("test") or {}).get("gruen"))
            buys = [r["symbol"] for r in loop_rows if r.get("signal") == "BUY"]
            tests = secondary_loop_tests()
            failures = [t for t in tests if t["status"] == "error"]
            completed = sum(t["tested"] for t in tests)
            detail = f" · Fehler: {failures[0]['version']}: {failures[0]['error']}" if failures else ""
            if not detail and completed:
                detail = f" · {completed} Einzeltests berechnet; " + ("kein Einzeltest qualifiziert" if not green else "Einzeltests verfügbar")
            elif not detail and versions:
                detail = " · Einzeltests laufen oder warten noch auf Tageskerzen"
            step("Trading-Loop", False if failures or not versions else True if green else None,
                 f"{len(versions)} aktive Version(en)" + (f", {green} Werte grün, Kaufsignal heute: {', '.join(buys) or 'keins'}" if versions
                 else " – im Bereich Trading-Loop eine Tageskerzen-Version mit SYMBOL = \"LISTE\" einschalten (z. B. grid_v1)") + detail)
        if "daily" in weighted:
            symbols = [r["symbol"] for r in daily_rows]
            models = [secondary_daily.get(f"model:{s}") for s in symbols]
            trained, eligible = sum(1 for m in models if m), sum(1 for m in models if (m or {}).get("eligible"))
            pbuys = [r["symbol"] for r in daily_rows if r.get("signal") == "BUY"]
            rejections = [reason for m in models for reason in ((m or {}).get("validation") or {}).get("reasons", [])]
            training = secondary_daily.get("training") or {}
            failed_training = training.get("status") in {"failed", "worker failed", "resource limit reached", "partial failure"}
            research = config.trading212_research_trades and config.trading212_paper
            rule = ("auf dem Demokonto dürfen auch ungeprüfte Modelle bei Mehrheit kaufen (Forschungs-Trades)" if research
                    else "nur diese dürfen kaufen")
            step("Prognose-Modelle", False if failed_training else True if eligible or (research and trained) else None,
                 f"{trained}/{len(symbols)} trainiert, {eligible} bestehen die Prüfung ({rule}), Kaufsignal heute: {', '.join(pbuys) or 'keins'}"
                 + (f" · Training: {training['status']}: {training.get('message') or next(iter(training.get('errors', {}).values()), '')}" if failed_training else "")
                 + (" · " + "; ".join(list(dict.fromkeys(rejections))[:3]) if rejections else
                    " · Prüfdetails erscheinen nach dem nächsten Training" if trained and not eligible else ""))
        active = {mode: secondary_books[mode].get("entries_enabled", False) for mode in secondary_books if mode in weighted}
        step("Einstiege eingeschaltet", any(active.values()),
             ", ".join(f"{NAMES[mode]} {'an' if on else 'aus'}" for mode, on in active.items()) or "alle Bots haben Gewichtung 0")
        if weighted & {"loop", "daily"}:
            reasons = [r.get("reason") or "" for r in [*loop_rows, *daily_rows]
                       if r.get("signal") == "BUY" and r.get("strategy", "loop") in weighted]
            closed = any("closed" in r for r in reasons)
            step("Börse geöffnet (Mo–Fr ca. 09:05–17:00 Uhr deutscher Zeit)", None if not reasons else not closed,
                 "kein Kaufsignal, das gerade warten müsste" if not reasons else ("Kaufsignal wartet auf die Börsenöffnung" if closed
                 else "; ".join(dict.fromkeys(r[:120] for r in reasons))[:300]))
        orders = secondary.orders(5)
        last = orders[0] if orders else None
        step("Orders", last.get("status") not in {"rejected", "unknown"} if last else None,
             f"letzte: {'Stop-Loss für' if last.get('type') == 'stop' else last.get('side')} {last.get('qty')} {last.get('symbol')}"
             f" · {last.get('status')}" + (f" · {last.get('error')}" if last.get("error") else "") if last else "noch keine Order gesendet")
        return steps

    def loop_bots():
        """The trading-loop bot (a list, so its state is handled like the other bots')."""
        return [(mode, *contexts[mode]) for mode in LOOP_BOTS if mode in contexts]

    def loop_state(equity):
        if "loop" not in contexts:
            return None
        cfg, state = contexts["loop"]
        versions = loop.catalogue(cfg)
        running, halts, peaks = [], [], []
        for version in versions:
            version["active"] = False
            version["bot_available"] = "loop" in contexts
        for mode, mode_cfg, mode_state in loop_bots():
            active = loop.active_versions(mode_state)
            for version in versions:
                version["active"] = version["active"] or version["version"] in active
            for name, record in sorted(active.items()):
                results = mode_state.get(f"loop_results:{name}") or {}
                fresh = results.get("sha256") == record["sha256"]
                rows = []
                for symbol in loop.version_symbols(mode_cfg, mode_state, record):
                    item = (results.get("symbols") or {}).get(symbol) if fresh else None
                    if item:
                        item = {k: v for k, v in item.items() if k != "chart"}  # Served by /api/loop/chart.
                    decision = mode_state.get(f"forecast:{symbol}") or {}
                    rows.append({"symbol": symbol, "result": item, "action": decision.get("action"),
                                 "reason": decision.get("reason"), "position": decision.get("position"),
                                 "own": store.owner(symbol) not in BOTS and bool((decision.get("position") or {}).get("qty"))})
                running.append({"version": name, "bot": mode, "symbol": record["symbol"], "activated_at": record.get("activated_at"),
                                "computed_at": results.get("at") if fresh else None, "error": mode_state.get(f"loop_error:{name}"),
                                "green": sum(1 for r in rows if ((r["result"] or {}).get("test") or {}).get("gruen")), "rows": rows})
            halts.append(mode_state.get("halt"))
            peaks.append(mode_state.get("equity_peak"))
        peak = max((p for p in peaks if p), default=None)
        bots = {mode: {"name": NAMES[mode], "entries_enabled": mode_state.get("entries_enabled", False), "halt": mode_state.get("halt"),
                       "retest": mode_state.get("loop_retest"), "retest_requested": bool(mode_state.get("loop_retest_requested"))}
                for mode, _, mode_state in loop_bots()}
        return {"available": loop.available(cfg), "folder": str(cfg.loop_dir or ""), "rules": loop.risk_rules(cfg),
                "versions": versions, "running": running,
                "stocks": [{**row, "broker": "alpaca"} for mode, mode_cfg, mode_state in loop_bots()
                           for row in loop_stock_rows(mode, mode_cfg, mode_state, [v for v in running if v["bot"] == mode])]
                          + [{**row, "bot": "trading212", "timeframe": "1Day"} for row in (secondary.get("stocks", []) if secondary else [])],
                "errors": loop.errors(cfg), "halt": next((h for h in halts if h), None),
                "peak": peak, "drawdown": (peak - equity) / peak * 100 if peak and equity else None,
                "entries_enabled": state.get("entries_enabled", False), "bots": bots,
                "retest": state.get("loop_retest"),
                "retest_requested": any(b["retest_requested"] for b in bots.values()),
                "retest_running": any((b["retest"] or {}).get("status") == "running" for b in bots.values()),
                "retest_hour": loop.RETEST_HOUR}


    def loop_stock_rows(mode, cfg, state, running):
        symbols = sorted({r["symbol"] for v in running for r in v["rows"]})
        rows = []
        for symbol in symbols:
            choice = loop.combine(state, symbol, cfg)
            decision = state.get(f"forecast:{symbol}") or {}
            rows.append({"symbol": symbol, "bot": mode, "version": choice.get("version"), "test": choice.get("test"),
                         "timeframe": choice.get("timeframe"),
                         "signal": choice.get("strategy_signal", choice.get("signal")), "reason": choice.get("reason"),
                         "action": decision.get("action", "WAIT"), "views": choice.get("views", {}),
                         "owner": loop.owner_version(state, symbol) if state.get(f"owned:{symbol}", False) else None})
        return rows

    app = Flask(__name__, static_folder=None)
    root = Path(__file__).resolve().parent.parent / "dashboard"
    app.config["MAX_CONTENT_LENGTH"] = 4096
    if not config.password:
        app.config["TRUSTED_HOSTS"] = ["localhost", "127.0.0.1", "[::1]"]

    def readonly_access():
        """Bearer-token access for an external assistant: GET only, /api/readonly/ only, counted per day."""
        if request.path == "/api/readonly/openapi.json" and config.readonly_token:
            return None  # The schema holds no data or secrets; GPT builders import it without a token.
        if not config.readonly_token:
            return jsonify(error="Read-only API is disabled; set READONLY_API_TOKEN"), 404
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        if not hmac.compare_digest(token.encode(), config.readonly_token.encode()):
            store.event("readonly", {"path": request.path[:80], "status": 401})
            return jsonify(error="Missing or wrong read-only token"), 401, {"WWW-Authenticate": "Bearer"}
        if request.method != "GET":
            return jsonify(error="The read-only API only answers GET requests"), 405
        day = readonly.day_key()
        usage = store.get("readonly_usage") or {}
        count = usage.get("count", 0) if usage.get("day") == day else 0
        if count >= config.readonly_daily_limit:
            return jsonify(error=f"Daily limit of {config.readonly_daily_limit} requests reached; try again tomorrow"), 429
        store.set("readonly_usage", {"day": day, "count": count + 1})
        store.event("readonly", {"path": request.full_path.rstrip("?")[:120], "status": 200,
                                 "agent": (request.headers.get("User-Agent") or "")[:60]})
        return None

    @app.before_request
    def secure():
        if request.path == "/healthz":
            return None
        if request.path.startswith("/api/readonly/"):
            # Never falls through to the dashboard login: this token cannot reach any other route.
            return readonly_access()
        if config.password:
            auth = request.authorization
            if not auth or auth.username != "admin" or not hmac.compare_digest((auth.password or "").encode(), config.password.encode()):
                return ("Authentication required", 401, {"WWW-Authenticate": 'Basic realm="Trading dashboard"'})
        if request.method != "GET":
            if request.headers.get("X-Bot-Control") != "dashboard" or not request.is_json:
                return jsonify(error="Use authenticated same-origin dashboard controls"), 403
            origin = request.headers.get("Origin")
            # Behind an HTTPS reverse proxy host_url is the internal address, so also accept the configured public origins.
            if origin and origin.lower() not in {request.host_url.rstrip("/").lower(), *config.origins}:
                return jsonify(error="Cross-origin controls are blocked"), 403

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.get("/healthz")
    def health():
        return jsonify(status="ok")

    @app.get("/")
    def index():
        return send_from_directory(root, "index.html")

    @app.get("/assets/<path:name>")
    def assets(name):
        return send_from_directory(root, name)

    @app.get("/api/scalper/chart/<symbol>")
    def scalper_chart(symbol):
        """Today's one-minute candles of a scalper stock with its current levels and fills."""
        if not loop.STOCK.fullmatch(symbol):
            return jsonify(error="Invalid stock symbol"), 400
        if "scalp" not in contexts:
            return jsonify(error="Der Scalper läuft nur mit TRADING_MODE=both"), 409
        cfg, state = contexts["scalp"]
        if symbol not in {*cfg.scalp_symbols, *state.owned_symbols()}:
            return jsonify(error="Diese Aktie handelt der Scalper nicht"), 404
        now = pd.Timestamp.now(tz="UTC")
        cached = state.get(f"scalp_chart:{symbol}")
        if cached and 0 <= (now - pd.Timestamp(cached["at"])).total_seconds() <= 30:
            return jsonify(cached)
        if not cfg.configured:
            return jsonify(error="Configure Alpaca first"), 409
        opening = pd.Timestamp(f"{now.tz_convert('America/New_York').date()} 09:30", tz="America/New_York").tz_convert("UTC")
        try:
            broker = broker_factory(cfg)
            frame = broker.multi_bars([symbol], "1Min", opening, end=now).get(symbol) if now > opening else None
            trades = scalp_trades(broker.closed_orders(symbol, opening)) if now > opening else []
        except (BrokerError, ValueError, KeyError):
            return jsonify(error="Kursdaten gerade nicht verfügbar; neuer Versuch gleich"), 502
        row = next((r for r in state.get("scalp_rows", []) if r["symbol"] == symbol), None)
        data = day_chart(symbol, frame, now, row, trades)
        state.set(f"scalp_chart:{symbol}", data)
        return jsonify(data)

    @app.get("/api/trend/chart/<broker>/<index>")
    def trend_chart(broker, index):
        """Daily candles and 200-day average behind one Trend-Bot signal."""
        state = secondary_trend if broker == "trading212" else contexts["trend"][1] if broker == "alpaca" and "trend" in contexts else None
        if state is None or index not in ALPACA:
            return jsonify(error="Unknown Trend-Bot chart"), 404
        data = (state.get("signals") or {}).get(index) or {}
        return jsonify({**data, "index": index, "broker": broker, "currency": "EUR" if broker == "trading212" else "USD"})

    @app.get("/api/readonly/openapi.json")
    def readonly_schema():
        return jsonify(readonly.openapi(config))

    @app.get("/api/readonly/summary")
    def readonly_summary():
        return jsonify(readonly.summary(config, store, contexts, secondary=secondary, money=overview_state(config, store)))

    @app.get("/api/readonly/stocks/<symbol>")
    def readonly_stock(symbol):
        if not loop.INSTRUMENT.fullmatch(symbol):
            return jsonify(error="Invalid stock symbol"), 400
        return jsonify(readonly.stock(config, store, contexts, symbol, secondary=secondary))

    @app.get("/api/readonly/trades")
    def readonly_trades():
        days = request.args.get("days", "7")
        if not days.isdigit() or not 1 <= int(days) <= 30:
            return jsonify(error="days must be 1 to 30"), 400
        return jsonify(readonly.trades(store, int(days), secondary=secondary))

    @app.get("/api/predictions/<symbol>")
    def predictions(symbol):
        """Candles plus every model's recorded forecast and the observed outcome."""
        selected = request.args.get("strategy", "daily")
        if not loop.STOCK.fullmatch(symbol):
            return jsonify(error="Invalid stock symbol"), 400
        if selected != "daily" or selected not in contexts:
            return jsonify(error="Forecast charts exist for the Prediction-Bot only"), 400
        cfg, state = contexts[selected]
        if symbol not in {*active_symbols(cfg, state), *state.get("monitor_symbols", [])}:
            return jsonify(error="Stock is not monitored by this bot"), 404
        now = pd.Timestamp.now(tz="UTC")
        cached = state.get(f"prediction_bars:{symbol}")
        if cached and (now - pd.Timestamp(cached["at"])).total_seconds() <= 1800:
            frame = pd.DataFrame(cached["bars"]).set_index("at") if cached["bars"] else None
            if frame is not None:
                frame.index = pd.to_datetime(frame.index, utc=True)
        else:
            if not cfg.configured:
                return jsonify(error="Configure Alpaca first"), 409
            try:
                frame = broker_factory(cfg).multi_bars([symbol], "1Day", now - pd.Timedelta(days=DAILY_LOOKBACK_DAYS), end=now).get(symbol)
            except (BrokerError, ValueError, KeyError):
                return jsonify(error="Price data unavailable; will retry"), 502
            rows = [] if frame is None else [{"at": at.isoformat(), **{k: float(row[k]) for k in ("open", "high", "low", "close")}}
                                             for at, row in frame.iterrows()]
            state.set(f"prediction_bars:{symbol}", {"at": now.isoformat(), "bars": rows})
        return jsonify(prediction_payload(cfg, state, symbol, frame, selected, now))

    @app.get("/api/loop/chart/<symbol>")
    def loop_chart(symbol):
        bot = request.args.get("bot", "loop")
        if bot not in (*LOOP_BOTS, "trading212"):
            return jsonify(error="Unknown trading-loop bot"), 400
        # Alpaca books take US symbols; Trading 212 takes its own broker tickers (e.g. SIEd_EQ).
        if not (loop.INSTRUMENT if bot == "trading212" else loop.STOCK).fullmatch(symbol):
            return jsonify(error="Invalid stock symbol"), 400
        if bot == "trading212":
            if secondary is None:
                return jsonify(error="Trading 212 is not enabled"), 409
            cfg, state = secondary_cfg, secondary
        elif bot not in contexts:
            return jsonify(error="Der Trading-Loop läuft nur mit TRADING_MODE=both"), 409
        else:
            cfg, state = contexts[bot]
        choice = loop.combine(state, symbol, cfg)
        active = loop.active_versions(state)
        # The deciding version, else any active version that evaluated this stock.
        versions = [v for v in [choice.get("version"), *sorted(active)] if v in active]
        for version in dict.fromkeys(versions):
            results = state.get(f"loop_results:{version}") or {}
            item = (results.get("symbols") or {}).get(symbol)
            if results.get("sha256") == active[version]["sha256"] and item and item.get("chart"):
                decision = state.get(f"forecast:{symbol}") or {}
                currency = "USD"
                if bot == "trading212":
                    try:
                        code = (secondary.get("mapping_resolution", {}).get("specs", {}).get(symbol)
                                or trading212_mappings(config).get(symbol) or {}).get("currency", "")
                    except BrokerError:
                        code = ""
                    # GBX (pence) prices are shown as pence, never as dollars.
                    currency = code.upper() if len(code) == 3 and code.upper() != "GBX" else None
                return jsonify(symbol=symbol, bot=bot, version=version, deciding=version == choice.get("version"), currency=currency,
                               chart=item["chart"], test=item.get("test"), signal=item.get("signal"),
                               strategy_reason=item.get("reason"), reason=choice.get("reason"),
                               action=decision.get("action", "WAIT"), computed_at=results.get("at"))
        # Not an error: the active versions simply have not evaluated this stock yet (no 404 noise).
        return jsonify(symbol=symbol, bot=bot, pending=True,
                       message="Noch keine Chartdaten: die aktiven Versionen haben diese Aktie noch nicht berechnet")

    @app.get("/api/state")
    def state():
        selected = request.args.get("strategy", next(iter(contexts)))
        if selected not in contexts:
            return jsonify(error="Unknown strategy"), 400
        cfg, state_store = contexts[selected]
        account = state_store.get("account")
        equity = float((account or {}).get("equity") or 0)
        if account and parallel:
            account = {**account, "positions": [{**p, "strategy": store.owner(p["symbol"]) or "external"} for p in account.get("positions", [])]}
        budget = bot_capital(config, store, equity) if parallel else None
        symbols = []
        for symbol in dict.fromkeys([*active_symbols(cfg, state_store), *state_store.get("monitor_symbols", [])]):
            position = position_context(cfg, state_store, symbol, account.get("positions", [])) if account else None
            forecast = state_store.get(f"forecast:{symbol}")
            if forecast and "decision_at" not in forecast:
                # Old cached HOLDs did not distinguish a neutral outlook from ownership.
                forecast = {**forecast, "action": "WAIT", "reason": "Waiting for a fresh decision with current position data"}
            symbols.append({"symbol": symbol, "position": position, "forecast": forecast,
                            "quality": (forecast_quality(cfg, state_store.get(f"model:{symbol}"), forecast, pd.Timestamp.now(tz="UTC"))
                                        if forecast and not cfg.loop else None),
                            "model": state_store.get(f"model:{symbol}"), "candidate": state_store.get(f"candidate:{symbol}"),
                            "research": state_store.get(f"research:{symbol}"),
                            "feedback": state_store.get(summary_key(cfg, symbol), {"captured": 0, "pending": 0, "resolved": 0, "excluded": 0, "scores": {}, "latest": []})})
        rss, cpu, resources_available = 0, None, False
        try:
            process = psutil.Process()
            rss = process.memory_info().rss
            for child in process.children(recursive=True):
                try:
                    rss += child.memory_info().rss
                except psutil.Error:
                    pass
            cpu, resources_available = psutil.cpu_percent(), True
        except (psutil.Error, OSError):
            pass  # Resource telemetry may be unavailable in a restricted host.
        money_overview = overview_state(config, store)
        secondary_info = secondary_state()
        ledger = [{**r, "broker": "alpaca", "currency": "USD"} for r in store.orders(50)]
        if secondary:
            ledger.extend(secondary.orders(50))
        ledger.sort(key=lambda r: r.get("at", ""), reverse=True)
        return jsonify(
            money=money_overview, trading212=secondary_info,
            portfolio_mode=config.trading_mode,
            portfolio_engine=store.get("portfolio_engine"),
            strategies=[{"id": c.trading_mode, "name": NAMES.get(c.trading_mode, c.trading_mode),
                         "entries_enabled": st.get("entries_enabled", False),
                         "capital_fraction": bot_share(c, store), "weight": allocation(config, store)["weights"].get(c.trading_mode) if parallel else None,
                         "capital_ceiling": (budget if parallel else c.sizing_capital(equity)) * bot_share(c, store),
                         "gross_ceiling": (budget if parallel else c.sizing_capital(equity)) * bot_share(c, store)
                         * (INVEST if c.trend else sizing.settings(c, store)["gross_fraction"]),
                         "cooldown": streak.status(c, st),
                         "halt": st.get("halt") if c.loop or c.trend else None,
                         "engine": st.get("engine", {"status": "starting"}),
                         "training": st.get("training", {"status": "waiting"})}
                        for c, st in sorted(contexts.values(), key=lambda pair: BOTS.index(pair[0].trading_mode))],
            trend=({"alpaca": trend_view(contexts["trend"][1], bot_share(contexts["trend"][0], store), equity),
                    "stop_loss": config.trend_stop_loss, "max_drawdown": config.trend_max_drawdown} if "trend" in contexts else None),
            any_entries_enabled=any(st.get("entries_enabled", False) for _, st in contexts.values()) or any(book.get("entries_enabled", False) for book in secondary_books.values()),
            allocation={**allocation(config, store), "budget": budget, "gross_fraction": sizing.settings(config, store)["gross_fraction"],
                        "position_fraction": sizing.settings(config, store)["position_fraction"]} if parallel else None,
            market_regime=store.get("market_regime:alpaca"),
            scalper=({"rows": contexts["scalp"][1].get("scalp_rows", []), "models": contexts["scalp"][1].get("scalp_models"),
                      "training": contexts["scalp"][1].get("training"),
                      "entries_enabled": contexts["scalp"][1].get("entries_enabled", False),
                      "settings": {k: getattr(config, "scalp_" + k) for k in ("horizon", "min_profit", "atr_mult", "stop_ratio",
                                   "min_probability", "cost", "max_positions", "max_entries", "trade_unvalidated")}}
                     if "scalp" in contexts else None),
            loop=loop_state(equity), news_report=store.get("news_report"),
            readonly={"enabled": bool(config.readonly_token), "problem": config.readonly_problem, "limit": config.readonly_daily_limit,
                      "used_today": (store.get("readonly_usage") or {}).get("count", 0)
                      if (store.get("readonly_usage") or {}).get("day") == readonly.day_key() else 0,
                      "schema_url": (config.origins[0] if config.origins else "") + "/api/readonly/openapi.json",
                      "recent": store.history("readonly", 8)},
            at=utcnow(), mode="paper" if cfg.paper else "live", trading_mode=cfg.trading_mode, configured=cfg.configured,
            universe=state_store.get("universe", {"symbols": active_symbols(cfg, state_store), "candidates": []}),
            scan_status=state_store.get("scan_status", {"status": "waiting" if cfg.universe_mode == "market" else "watchlist"}),
            entries_enabled=state_store.get("entries_enabled", False), engine=state_store.get("engine", {"status": "starting"}),
            account=account, training=state_store.get("training", {"status": "waiting for data"}),
            research_status=state_store.get("research_status", {"status": "waiting"}),
            symbols=symbols,
            orders=ledger[:50], events=state_store.history("decision", 30), errors=state_store.history("error", 10),
            training_history=state_store.history("training", 25), equity=store.history("equity", 100),
            resources={"process_memory_mb": round(rss / 1024**2, 1), "host_cpu_percent": cpu, "available": resources_available,
                       "training_memory_mb": cfg.training_memory_mb, "cpu_threads": 2, "gpu_memory_mb": 0},
            settings={"capital": cfg.sizing_capital(equity), "capital_fraction": cfg.capital_fraction, "capital_cap": cfg.capital,
                "strategy_capital": cfg.sizing_capital(equity) * cfg.strategy_fraction, "position_fraction": cfg.position_fraction, "gross_fraction": cfg.gross_fraction,
                "daily_loss": cfg.daily_loss, "stop_loss": cfg.stop_loss, "feed": cfg.feed,
                "queue_daily_orders": cfg.queue_daily_orders,
                "retrain_hours": cfg.retrain_hours, "model_max_age_hours": cfg.model_max_age_hours, "validation_bars": cfg.validation_bars,
                "universe_mode": cfg.universe_mode, "scan_candidates": cfg.scan_candidates,
                "poll_seconds": config.poll_seconds,
                "cost_bps": cfg.cost_bps, "llm_url": cfg.llm_url, "min_votes": cfg.min_votes,
                "llm_models": cfg.llm_models, "llm_configured": bool(cfg.llm_key)})

    @app.post("/api/control")
    def control():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Expected a JSON object"), 400
        action = body.get("action")
        selected = body.get("strategy", "all")
        if not isinstance(selected, str) or selected not in {"all", *contexts}:
            return jsonify(error="Unknown strategy"), 400
        targets = list(contexts.values()) if selected == "all" else [contexts[selected]]
        warning = None
        if action == "pause":
            for _, state in targets:
                state.set("entries_enabled", False)
            if selected == "all" and secondary:
                for book in secondary_books.values():
                    book.set("entries_enabled", False)
        elif action == "resume":
            primary_error = ("Configure Alpaca keys first" if not config.configured else
                             "Wait for a successful Alpaca account connection" if not store.get("account") else
                             "Alpaca daily-loss halt is active" if store.get("account", {}).get("loss_halt") else None)
            if primary_error and (selected != "all" or secondary is None or secondary_blocker()):
                return jsonify(error=primary_error), 409
            if primary_error:
                targets = []
                warning = primary_error + "; Alpaca remains paused. Trading 212 runs independently."
            if selected in {"loop", "trend"} and contexts[selected][1].get("halt"):
                return jsonify(error=f"Drawdown-Stopp aktiv. Erst beim {NAMES[selected]} den Höchststand zurücksetzen."), 409
            for cfg, state in targets:
                # A drawdown-halted bot stays paused when enabling all bots.
                if not ((cfg.loop or cfg.trend) and state.get("halt")):
                    state.set("entries_enabled", True)
            if selected == "all" and secondary:
                # Trading 212 is a separate book: if it is not ready it stays paused, but it never
                # keeps the Alpaca bots from starting.
                blocker, missing = secondary_blocker(), secondary_resume_error(secondary_lead())
                if blocker:
                    warning = f"Alpaca bots enabled. Trading 212 stays paused: {blocker}"
                else:
                    # Switched on together with the others; anything still missing blocks single buys.
                    for book in secondary_books.values():
                        if not book.get("halt"):
                            book.set("entries_enabled", True)
                    if missing:
                        warning = (warning + " " if warning else "") + f"Trading 212 entries enabled, but cannot buy yet: {missing}"
        elif action == "reset_peak" and selected == "trend":
            for key, value in (("entries_enabled", False), ("halt", None), ("equity_peak", None)):
                contexts["trend"][1].set(key, value)
        elif action == "train":
            if not config.configured and not (selected == "all" and config.trading212_configured):
                return jsonify(error="Configure a broker/data connection for training"), 409
            for _, state in targets:
                state.set("train_requested", True)
            if selected == "all" and secondary_daily:
                secondary_daily.set("train_requested", True)
                secondary.set("retest_requested", True)
        else:
            return jsonify(error="Unknown action"), 400
        store.event("control", {"action": action, "strategy": selected})
        return jsonify(ok=True, warning=warning)

    def secondary_blocker(strategy="all"):
        """Reasons Trading 212 entries may not be switched on at all."""
        if not config.trading212_configured:
            return "set TRADING212_API_KEY and TRADING212_API_SECRET in .env and restart"
        if not config.trading212_paper and not config.trading212_allow_live:
            return "Trading 212 live execution requires TRADING212_ALLOW_LIVE_TRADING=true"
        if secondary and secondary.root.get("broker_daily_loss_day") == str(pd.Timestamp.now(tz="UTC").date()):
            return "Trading 212 account daily-loss halt is active"
        targets = list(secondary_books.values()) if strategy == "all" else [secondary_books[strategy]]
        if targets and all(book.get("halt") for book in targets):
            return "Trading 212 drawdown stop is active; reset its peak first"
        return None

    def secondary_lead():
        """The Trading 212 strategy with the largest weight: what it still needs is what matters first."""
        return max(TRADING212_BOTS, key=secondary_share)

    def secondary_resume_error(strategy="loop"):
        """First thing still missing before Trading 212 can buy; switching on is still allowed unless it is a blocker.
        The engine checks data, mappings and connection again before every single order."""
        blocker = secondary_blocker(strategy)
        if blocker:
            return blocker
        if config.trading212_data_source == "twelvedata" and not config.twelvedata_key:
            return "set TWELVEDATA_API_KEY in .env, or TRADING212_DATA_SOURCE=yahoo for free European data, and restart"
        mapped = mapping_state() if strategy != "trend" else {"error": None, "count": 0}  # its funds are built in
        if mapped["error"]:
            return f"fix {mapped['file']}: {mapped['error']}"
        if strategy != "trend" and not mapped["count"]:
            return f"map at least one listing in {mapped['file']} (see docs/trading212.md)"
        if strategy == "loop" and not loop.risk_rules(config)["ok"]:
            return "trading-loop risk rules in risiko.py are incomplete"
        daily_versions = loop.active_versions(contexts["loop"][1]) if "loop" in contexts else {}
        if strategy == "loop" and not any(record.get("symbol") == loop.LIST or record.get("symbol") in trading212_mappings(config)
                                          for record in daily_versions.values()):
            return "switch on a daily Trading-Loop version (SYMBOL = \"LISTE\"); Trading 212 runs those on its listings"
        engine = secondary.get("engine") or {}
        account = secondary.get("account") or {}
        if not account.get("at") or (pd.Timestamp.now(tz="UTC") - pd.Timestamp(account["at"])).total_seconds() > 90:
            # Wrong keys or missing API permissions show up here as the engine's last message.
            detail = engine.get("message") if engine.get("status") in {"error", "setup"} else None
            return "no fresh Trading 212 account connection yet" + (f" ({detail})" if detail else "; wait a minute")
        if engine.get("status") != "running":
            return "resolve the Trading 212 engine or order reconciliation error first"
        errors = secondary.get("data_errors", {}) if strategy != "trend" else {}
        if errors and len(errors) >= mapped["count"]:
            symbol = next(iter(errors))
            return f"daily data is blocked: {symbol}: {errors[symbol]}"
        return None

    def mapping_state():
        """Whether the instrument file was found and loaded, for the dashboard."""
        path = config.trading212_instruments
        shown = str(path.relative_to(Path(__file__).resolve().parent.parent)) if path and path.is_relative_to(Path(__file__).resolve().parent.parent) else str(path)
        if not path or not path.is_file():
            return {"file": shown, "count": 0, "error": "file not found"}
        try:
            return {"file": shown, "count": len(trading212_mappings(config)), "error": None}
        except BrokerError as exc:
            return {"file": shown, "count": 0, "error": str(exc)}

    @app.post("/api/trading212/control")
    def secondary_control():
        if secondary is None:
            return jsonify(error="Set TRADING212_ENABLED=true first"), 409
        body = request.get_json(silent=True)
        action = body.get("action") if isinstance(body, dict) else None
        strategy = body.get("strategy", "all") if isinstance(body, dict) else None
        if strategy not in {"all", *secondary_books}:
            return jsonify(error="Unknown Trading 212 strategy"), 400
        targets = list(secondary_books.values()) if strategy == "all" else [secondary_books[strategy]]
        if action == "pause":
            for book in targets:
                book.set("entries_enabled", False)
        elif action == "resume":
            error = secondary_blocker(strategy)
            if error:
                return jsonify(error=error), 409
            for book in targets:
                if not book.get("halt"):
                    book.set("entries_enabled", True)
            missing = secondary_resume_error(secondary_lead() if strategy == "all" else strategy)
            if missing:
                store.event("control", {"broker": "trading212", "action": action})
                return jsonify(ok=True, warning=f"Trading 212 enabled, but it cannot buy yet: {missing}")
        elif action == "retest":
            secondary.set("retest_requested", True)
        elif action == "train":
            secondary_daily.set("train_requested", True)
            secondary.set("retest_requested", True)
        elif action == "reset_peak":
            for book in targets:
                book.set("entries_enabled", False)
                book.set("halt", None)
                book.set("equity_peak", None)
        else:
            return jsonify(error="Unknown Trading 212 action"), 400
        store.event("control", {"broker": "trading212", "action": action})
        return jsonify(ok=True)

    @app.get("/api/trading212/instruments")
    def secondary_instruments():
        query = request.args.get("q", "").casefold()
        items = secondary.get("instruments", []) if secondary else []
        return jsonify(items=[i for i in items if query in (i["ticker"] + " " + i["name"]).casefold()][:100],
                       total=len(items), message="Verified non-US exchange listings; map exact ticker, MIC, currency and ISIN for market data")

    @app.get("/api/trading212/diagnostics")
    def secondary_diagnostics():
        if secondary is None:
            return jsonify(error="Trading 212 is disabled"), 409
        state = secondary_state()
        report = {key: state[key] for key in ("configured", "mode", "engine", "mappings", "data_source",
            "data_status", "loop_evaluation", "errors", "ready_problem", "entries_enabled", "live_execution_allowed", "mapping_resolution")}
        report.update(at=utcnow(), account_checked_at=(state["account"] or {}).get("at"),
            verified_instruments=len(secondary.get("instruments", [])),
            prediction={**{k: v for k, v in state["prediction"].items() if k != "halt"},
                        "halt": bool(state["prediction"].get("halt"))},
            loop={**state["loop"], "tests": secondary_loop_tests(include_rows=True)},
            trend={"entries_enabled": state["trend"]["entries_enabled"], "halt": bool(state["trend"]["halt"]),
                   "rows": [{k: v for k, v in row.items() if k not in {"slot", "value"}} for row in state["trend"]["rows"]]},
            active_versions=list(loop.active_versions(secondary)),
            loop_errors={v: secondary.get(f"loop_error:{v}") for v in loop.active_versions(secondary)
                         if secondary.get(f"loop_error:{v}")},
            unresolved_orders=[{k: order.get(k) for k in ("symbol", "strategy", "status", "error")}
                               for order in secondary.unresolved_orders()])
        # Deliberate allowlist: no keys, auth headers, account IDs, balances or position quantities.
        response = jsonify(report)
        response.headers["Content-Disposition"] = 'attachment; filename="trading212-diagnostics.json"'
        return response

    def body_or_error():
        body = request.get_json(silent=True)
        return body if isinstance(body, dict) else None

    @app.post("/api/allocation")
    def set_allocation():
        body = body_or_error()
        if not parallel:
            return jsonify(error="Budget und Gewichtung gibt es nur mit TRADING_MODE=both"), 409
        if body is None:
            return jsonify(error="Expected a JSON object"), 400
        try:
            cleaned = validate(body)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        previous = store.get("allocation") or {}
        for key in ("sizing", "trend_filter"):
            if key in previous and key not in body:
                cleaned[key] = previous[key]  # An older dashboard without these fields keeps the saved values.
        store.set("allocation", {**cleaned, "at": utcnow()})
        store.event("control", {"action": "allocation", **cleaned})
        return jsonify(ok=True, allocation=allocation(config, store))

    @app.post("/api/loop")
    def loop_control():
        body = body_or_error()
        if "loop" not in contexts:
            return jsonify(error="Der Trading-Loop läuft nur mit TRADING_MODE=both"), 409
        if body is None:
            return jsonify(error="Expected a JSON object"), 400
        cfg, state = contexts["loop"]
        action, version = body.get("action"), body.get("version")
        active = loop.active_versions(state)
        if action == "activate":
            path = loop.strategy_path(cfg, version)
            if not path:
                return jsonify(error="Diese Strategie-Version gibt es nicht"), 404
            info = loop.version_info(cfg, path)
            if not info["tradable"]:
                return jsonify(error=f"{version} kann nicht aktiviert werden: {info['note'] if info['status'] != 'bereit' else loop.risk_rules(cfg)['message']}"), 409
            if version not in active and len(active) >= MAX_LOOP_STRATEGIES:
                return jsonify(error=f"Höchstens {MAX_LOOP_STRATEGIES} Strategien gleichzeitig"), 409
            active[version] = {"version": version, "symbol": info["symbol"], "sha256": info["sha256"],
                               "timeframe": info["timeframe"], "activated_at": utcnow()}
            target = "die Aktienliste der Bots plus externe Aktien" if info["symbol"] == loop.LIST else info["symbol"]
            message = f"{version} prüft {target} im Paper-Modus. Pro Aktie entscheidet die beste grüne aktive Version."
        elif action == "deactivate":
            if version not in active:
                return jsonify(error="Diese Version ist nicht aktiv"), 404
            del active[version]
            message = f"{version} abgeschaltet; ihre offenen Positionen werden geschlossen"
        elif action == "reset_peak":
            state.set("halt", None)
            state.set("equity_peak", None)
            if secondary:
                secondary.set("entries_enabled", False)
                secondary.set("halt", None)
                secondary.set("equity_peak", None)
            store.event("control", {"action": "loop_reset_peak", "strategy": "loop"})
            return jsonify(ok=True, message="Höchststand zurückgesetzt. Einstiege bleiben pausiert, bis du sie einschaltest.")
        elif action == "retest":
            if version is not None and not loop.strategy_path(cfg, version):
                return jsonify(error="Diese Strategie-Version gibt es nicht"), 404
            if state.get("loop_retest_requested") or (state.get("loop_retest") or {}).get("status") == "running":
                return jsonify(error="Es läuft schon ein Stresstest. Warte, bis er fertig ist."), 409
            if not loop.retest_targets(cfg, version, include_changed=True):
                return jsonify(error="Keine getestete Version zum Neutesten"), 409
            state.set("loop_retest_requested", {"version": version, "at": utcnow()})
            if secondary:
                # Trading 212 runs the daily versions on its own listings; refresh its signals too.
                secondary.set("retest_requested", True)
            store.event("control", {"action": "loop_retest", "strategy": "loop", "version": version})
            return jsonify(ok=True, message=f"{version or 'Alle getesteten Versionen'}: Stresstest startet. Das dauert ein paar Minuten.")
        else:
            return jsonify(error="Unknown action"), 400
        state.set("loop_strategies", active)
        store.event("control", {"action": f"loop_{action}", "strategy": "loop", "version": version})
        return jsonify(ok=True, message=message)


    return app
