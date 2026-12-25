"""Stock Scanner Bot — Outside Candle Breakout with S/R filter, DB, and Telegram."""

import logging
import math
import signal
import sys
import time
from logging.handlers import RotatingFileHandler
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from config import (
    BATCH_DELAY,
    BATCH_SIZE,
    EMA_FAST,
    EMA_GATE_ENABLED,
    EMA_SLOW,
    HEARTBEAT_MAX_GAP_MIN,
    LOG_FILE,
    OUTCOME_HORIZON_BARS,
    PCT_THRESHOLD,
    SR_PERIOD,
    SR_TOLERANCE,
    STOCKS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    TIMEFRAMES,
)
from db import (
    close_incomplete_scans,
    close_connection,
    complete_scan,
    create_scan,
    get_forward_candles,
    get_new_filtered_signals,
    get_signals_pending_outcome,
    init_db,
    insert_signal,
    mark_signals_notified,
    save_candles,
    save_sr_levels,
    upsert_signal_outcome,
)
from migrate import run_migrations
from sr_filter import calc_atr, find_swing_levels, nearest_sr, passes_ema_gate
from telegram_notifier import send_telegram, send_telegram_alert
from yf_cache import cleanup_stale_locks

# ── Logger ──────────────────────────────────────────────────────────────

logger = logging.getLogger("BotAlarm")
logger.setLevel(logging.INFO)
logger.propagate = False

file_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
)
logger.addHandler(file_handler)

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
)
logger.addHandler(console_handler)


# ── Candele ─────────────────────────────────────────────────────────────

# Quante candele salviamo per timeframe ad ogni scansione: le ultime N.
# Le candele più vecchie sono immutabili, già persistite nei run precedenti.
# 5 dà margine per recuperare candele eventualmente saltate per scan falliti.
CANDLES_TO_PERSIST = 5

# Batch più piccolo per la passata di retry: riduce il drop-rate per chiamata
# rispetto al BATCH_SIZE principale.
RETRY_BATCH_SIZE = 20

# ── Blacklist ticker morti ──────────────────────────────────────────────
# Ticker che falliscono il download (prima passata + retry) per N scansioni
# consecutive vengono esclusi dalle scansioni successive: l'universo contiene
# simboli delistati/inesistenti su Yahoo che altrimenti costano una passata
# retry completa ogni 30 minuti, per sempre. Re-probe periodico per
# riammettere ticker tornati disponibili. Stato in-memory: dopo un riavvio
# si ricostruisce in DEAD_TICKER_THRESHOLD scansioni.
DEAD_TICKER_THRESHOLD = 5
DEAD_TICKER_REPROBE_HOURS = 24
# Oltre questa quota di download falliti il guasto è della fonte (Yahoo o la
# rete), non dei singoli ticker: la scansione è degenerata e non conta per
# l'esclusione, altrimenti due ore di guasto escluderebbero tutto l'universo.
DEGENERATE_FAILURE_RATIO = 0.5

_fail_streak: dict[str, int] = {}
_dead_tickers: set[str] = set()
_last_reprobe_at: datetime | None = None


def _tickers_to_scan() -> list[str]:
    """Universo effettivo: STOCKS meno i ticker morti (salvo re-probe)."""
    global _last_reprobe_at
    if not _dead_tickers:
        return list(STOCKS)
    now = datetime.now()
    if _last_reprobe_at is None:
        # Prima esclusione: apri la finestra ora, il re-probe avverrà a scadenza.
        _last_reprobe_at = now
    elif now - _last_reprobe_at >= timedelta(hours=DEAD_TICKER_REPROBE_HOURS):
        _last_reprobe_at = now
        logger.info(
            f"Re-probe di {len(_dead_tickers)} ticker esclusi: reinclusi in questa scansione"
        )
        return list(STOCKS)
    alive = [t for t in STOCKS if t not in _dead_tickers]
    if not alive:
        logger.warning("Tutti i ticker risultano esclusi: scansione dell'universo completo")
        return list(STOCKS)
    return alive


def _is_degenerate(failures: int, scanned: int) -> bool:
    return scanned > 0 and failures / scanned > DEGENERATE_FAILURE_RATIO


def _update_fail_streaks(still_failing: list[str], scanned: list[str]) -> None:
    """Aggiorna i contatori di fallimento consecutivo e la blacklist."""
    failing_set = set(still_failing)
    count_failures = not _is_degenerate(len(failing_set), len(scanned))
    for ticker in scanned:
        if ticker in failing_set:
            if not count_failures:
                continue
            _fail_streak[ticker] = _fail_streak.get(ticker, 0) + 1
            if (
                _fail_streak[ticker] >= DEAD_TICKER_THRESHOLD
                and ticker not in _dead_tickers
            ):
                _dead_tickers.add(ticker)
        else:
            if _fail_streak.pop(ticker, 0) and ticker in _dead_tickers:
                _dead_tickers.discard(ticker)
                logger.info(f"Ticker {ticker} di nuovo disponibile: riammesso")
    if _dead_tickers:
        logger.info(
            f"Ticker esclusi (>= {DEAD_TICKER_THRESHOLD} scansioni fallite): "
            f"{len(_dead_tickers)} — {sorted(_dead_tickers)[:20]}"
            f"{' ...' if len(_dead_tickers) > 20 else ''}"
        )


def resample_to_4h(df: pd.DataFrame) -> pd.DataFrame:
    return (
        df.resample("4h")
        .agg(
            {
                "Open": "first",
                "High": "max",
                "Low": "min",
                "Close": "last",
                **({"Volume": "sum"} if "Volume" in df.columns else {}),
            }
        )
        .dropna()
    )


# Colonne OHLC richieste da tutto il resto della pipeline. Se anche una
# sola manca, il DataFrame è inutilizzabile e va scartato (non deve far
# crashare l'intera scansione con KeyError su "High"/"Open"/...).
_REQUIRED_COLS = ("Open", "High", "Low", "Close")


def _normalize_ohlc(df: pd.DataFrame) -> pd.DataFrame | None:
    """Riduce le colonne a un singolo livello OHLC pulito e valida la presenza
    delle colonne richieste. Ritorna None se il DataFrame non è utilizzabile.

    yfinance a volte restituisce colonne MultiIndex non appiattite o colonne
    duplicate: in quei casi ``df["High"]`` lancia KeyError. Qui appiattiamo,
    deduplichiamo e verifichiamo, restituendo una copia pulita.
    """
    if df is None or df.empty:
        return None

    # Appiattisci eventuali colonne MultiIndex tenendo il livello che contiene
    # i nomi OHLC (di norma il livello 0; fallback sul primo non vuoto).
    if isinstance(df.columns, pd.MultiIndex):
        flattened = None
        for lvl in range(df.columns.nlevels):
            names = df.columns.get_level_values(lvl)
            if any(n in _REQUIRED_COLS for n in names):
                flattened = names
                break
        df = df.copy()
        df.columns = flattened if flattened is not None else df.columns.get_level_values(0)

    # Rimuovi colonne duplicate tenendo la prima occorrenza.
    if df.columns.duplicated().any():
        df = df.loc[:, ~df.columns.duplicated()]

    if not all(col in df.columns for col in _REQUIRED_COLS):
        return None

    return df


def download_batch(tickers: list[str]) -> dict[str, pd.DataFrame]:
    """Download 1h data for a batch of tickers in one yfinance call."""
    data = yf.download(
        tickers,
        period="30d",
        interval="1h",
        progress=False,
        auto_adjust=True,
        group_by="ticker",
        threads=True,
    )

    result: dict[str, pd.DataFrame] = {}
    if data.empty:
        return result

    if len(tickers) == 1:
        # Single ticker — no MultiIndex on columns
        df = _normalize_ohlc(data)
        if df is not None:
            df = df.dropna(how="all")
            if not df.empty:
                result[tickers[0]] = df
    else:
        # Multiple tickers — MultiIndex columns grouped by ticker
        for ticker in tickers:
            try:
                df = _normalize_ohlc(data[ticker])
            except (KeyError, TypeError):
                continue
            if df is None:
                continue
            df = df.dropna(how="all")
            if not df.empty:
                result[ticker] = df

    return result


def _check_breakout(df: pd.DataFrame) -> tuple[str | None, float]:
    """Check last candle for breakout. Returns (signal_type, breakout_pct)."""
    if df is None or len(df) < 2:
        return None, 0.0

    if not all(col in df.columns for col in ("High", "Low", "Close")):
        return None, 0.0

    prev_high = float(df.iloc[-2]["High"])
    prev_low = float(df.iloc[-2]["Low"])
    last_close = float(df.iloc[-1]["Close"])

    if last_close > prev_high:
        pct = (last_close - prev_high) / prev_high
        if pct >= PCT_THRESHOLD:
            return "RIALZISTA", pct
    elif last_close < prev_low:
        pct = (prev_low - last_close) / prev_low
        if pct >= PCT_THRESHOLD:
            return "RIBASSISTA", pct

    return None, 0.0


def process_ticker(
    ticker: str,
    df_raw: pd.DataFrame,
    scan_id: int,
    sr_levels_cache: dict[str, list[float]],
    atr_cache: dict[str, float],
) -> tuple[int, int, int]:
    """Process a single ticker. Only saves signal if 4h+1h confirm same direction."""
    alerts = 0
    filtered = 0
    errors = 0

    # Derive both timeframes from single download
    try:
        df_4h = resample_to_4h(df_raw)
    except Exception as e:
        logger.error(f"Errore aggregazione 4h {ticker}: {e}")
        errors += 1
        df_4h = pd.DataFrame()

    cutoff_1h = datetime.now() - timedelta(days=5)
    if df_raw.index.tz:
        cutoff_1h = cutoff_1h.replace(tzinfo=df_raw.index.tz)
    df_1h = df_raw[df_raw.index >= cutoff_1h]

    candles_map: dict[str, pd.DataFrame | None] = {
        "1h": df_1h if not df_1h.empty else None,
        "4h": df_4h if not df_4h.empty else None,
    }

    # Save candles to DB for both timeframes
    # Salva solo le ultime CANDLES_TO_PERSIST candele per timeframe: la
    # cronologia precedente è già nel DB e non cambia. yfinance restituisce
    # ~150 candele 1h per scan, ma solo le ultime 1-2 sono nuove o modificate.
    for tf, df in candles_map.items():
        if df is None or len(df) < 2:
            continue
        try:
            recent = df.tail(CANDLES_TO_PERSIST)
            candle_rows = [
                {
                    "candle_time": str(ts),
                    "open": float(row["Open"]),
                    "high": float(row["High"]),
                    "low": float(row["Low"]),
                    "close": float(row["Close"]),
                    "volume": float(row["Volume"]) if "Volume" in row else None,
                }
                for ts, row in recent.iterrows()
            ]
            save_candles(ticker, tf, candle_rows)
        except Exception as e:
            logger.error(f"Errore salvataggio candele {ticker} ({tf}): {e}")
            errors += 1

    # Compute S/R levels on 4h
    try:
        cache_key = f"{ticker}_4h"
        if df_4h is not None and len(df_4h) >= 2 and cache_key not in sr_levels_cache:
            levels = find_swing_levels(df_4h, period=SR_PERIOD)
            atr = calc_atr(df_4h, period=14)
            sr_levels_cache[cache_key] = levels
            atr_cache[cache_key] = atr

            highs_vals = df_4h["High"].values
            is_high_flags = [lvl in highs_vals for lvl in levels]
            save_sr_levels(scan_id, ticker, levels, is_high_flags)
    except Exception as e:
        logger.error(f"Errore S/R {ticker}: {e}")
        errors += 1

    # Check breakout on BOTH timeframes
    type_4h, pct_4h = _check_breakout(candles_map.get("4h"))
    type_1h, pct_1h = _check_breakout(candles_map.get("1h"))

    # Only save if BOTH confirm same direction
    if type_4h is None or type_1h is None or type_4h != type_1h:
        return alerts, filtered, errors

    # Trend gate EMA (opt-in): scarta i segnali contro-trend sul 4h.
    if EMA_GATE_ENABLED and not passes_ema_gate(
        candles_map.get("4h"), type_4h, EMA_FAST, EMA_SLOW
    ):
        return alerts, filtered, errors

    # Multi-timeframe confirmed signal — use 4h data as primary
    df_4h_valid = candles_map["4h"]
    assert df_4h_valid is not None
    prev_high = float(df_4h_valid.iloc[-2]["High"])
    prev_low = float(df_4h_valid.iloc[-2]["Low"])
    last_close = float(df_4h_valid.iloc[-1]["Close"])
    candle_ts = str(df_4h_valid.index[-1])

    # S/R proximity check
    sr_key = f"{ticker}_4h"
    levels = sr_levels_cache.get(sr_key, [])
    atr = atr_cache.get(sr_key, 0.0)
    near_sr = False
    sr_level = None
    sr_distance = None

    if levels and atr > 0:
        ref_price = prev_high if type_4h == "RIALZISTA" else prev_low
        sr_level, sr_distance = nearest_sr(ref_price, levels)
        near_sr = sr_distance <= SR_TOLERANCE * atr

    try:
        signal_data = {
            "ticker": ticker,
            "timeframe": "4h+1h",
            "signal_type": type_4h,
            "close_price": last_close,
            "prev_high": prev_high,
            "prev_low": prev_low,
            "breakout_pct": pct_4h,
            "candle_time": candle_ts,
            "near_sr": near_sr,
            "sr_level": sr_level,
            "sr_distance": sr_distance,
            "atr_value": atr if atr > 0 else None,
        }

        signal_id = insert_signal(scan_id, signal_data)
        if signal_id is not None:
            logger.info(
                f"CONFIRMED {type_4h} | {ticker} | 4h ({pct_4h*100:.2f}%) + 1h ({pct_1h*100:.2f}%) | "
                f"{'Near S/R' if near_sr else 'No S/R'} | Candela: {candle_ts}"
            )
            alerts += 1
            if near_sr:
                filtered += 1

    except Exception as e:
        logger.error(f"Errore segnale {ticker}: {e}")
        errors += 1

    return alerts, filtered, errors


# ── Heartbeat e outcome grading ─────────────────────────────────────────

_last_scan_completed_at: datetime | None = None


def _check_heartbeat() -> None:
    """Allerta se è passato troppo tempo dall'ultima scansione completata
    (slot saltato mentre il mercato era aperto)."""
    if _last_scan_completed_at is None:
        return
    gap_min = (datetime.now() - _last_scan_completed_at).total_seconds() / 60
    if gap_min > HEARTBEAT_MAX_GAP_MIN:
        send_telegram_alert(
            f"⚠️ Stock Scanner: scansione in ritardo, "
            f"{gap_min:.0f} min dall'ultima (atteso ~30).",
            TELEGRAM_BOT_TOKEN,
            TELEGRAM_CHAT_ID,
        )


def _grade_outcomes() -> None:
    """Valuta l'esito forward dei segnali recenti usando solo le candele 4h
    già persistite (zero chiamate yfinance aggiuntive)."""
    pending = get_signals_pending_outcome(limit=500)
    if not pending:
        return
    graded = 0
    for sig in pending:
        fwd = get_forward_candles(
            sig["ticker"], sig["candle_time"], OUTCOME_HORIZON_BARS
        )
        if not fwd:
            continue
        entry = float(sig["close_price"])
        if entry <= 0:
            continue
        direction = 1.0 if sig["signal_type"] == "RIALZISTA" else -1.0
        closes = [float(c["close"]) for c in fwd]
        highs = [float(c["high"]) for c in fwd]
        lows = [float(c["low"]) for c in fwd]
        fwd_return = direction * (closes[-1] - entry) / entry
        if direction > 0:
            mfe = (max(highs) - entry) / entry
            mae = (min(lows) - entry) / entry
        else:
            mfe = (entry - min(lows)) / entry
            mae = (entry - max(highs)) / entry
        if len(fwd) >= OUTCOME_HORIZON_BARS:
            outcome = "WIN" if fwd_return > 0 else "LOSS"
        else:
            outcome = "OPEN"
        upsert_signal_outcome(
            {
                "signal_id": sig["id"],
                "ticker": sig["ticker"],
                "signal_type": sig["signal_type"],
                "entry_price": entry,
                "bars_forward": len(fwd),
                "forward_return": fwd_return,
                "mfe": mfe,
                "mae": mae,
                "outcome": outcome,
            }
        )
        graded += 1
    if graded:
        logger.info(f"Outcome grading: {graded} segnali valutati")


# ── Scansione ───────────────────────────────────────────────────────────


def scan_all() -> None:
    """Esegue una scansione completa con download batch."""
    global _last_scan_completed_at
    market_now = _market_now()
    if market_now.weekday() >= 5:
        logger.info("=" * 60)
        logger.info(
            f"Weekend ({market_now.strftime('%A %Y-%m-%d %H:%M:%S %Z')}) - scansione saltata"
        )
        logger.info("=" * 60)
        # Reset: evita un falso allarme heartbeat alla riapertura del mercato.
        _last_scan_completed_at = None
        return

    us_holiday = _market_is_closed_day(market_now)

    # Heartbeat sul gap tra scansioni completate consecutive.
    _check_heartbeat()

    tickers = _tickers_to_scan()
    if us_holiday:
        # Festività solo USA: le borse europee (ticker con suffisso di
        # listino, es. .MI/.PA/.DE) sono aperte — scansioniamo solo quelle.
        # I ticker USA sono normalizzati senza punto (BRK.B → BRK-B).
        tickers = [t for t in tickers if "." in t]
        logger.info(
            f"Festività USA ({market_now.strftime('%A %Y-%m-%d')}): "
            f"scansione limitata a {len(tickers)} titoli EU/IT"
        )
        if not tickers:
            _last_scan_completed_at = None
            return
    logger.info("=" * 60)
    logger.info(f"Avvio scansione - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info(
        f"Totale stock: {len(tickers)}"
        + (f" ({len(STOCKS) - len(tickers)} esclusi)" if len(tickers) < len(STOCKS) else "")
        + f" | Timeframe: {', '.join(TIMEFRAMES)}"
    )
    logger.info("=" * 60)

    scan_id = create_scan(len(tickers))
    alerts_count = 0
    filtered_count = 0
    errors_count = 0
    download_failures = 0
    recovered = 0

    sr_levels_cache: dict[str, list[float]] = {}
    atr_cache: dict[str, float] = {}

    # I ticker senza dati alla prima passata vengono raccolti qui e ritentati
    # una sola volta in batch piccoli (yfinance batch+threads perde ~10% dei
    # simboli per chiamata in modo transitorio).
    failed: list[str] = []

    def _process_one(ticker: str, df_raw: pd.DataFrame) -> None:
        nonlocal alerts_count, filtered_count, errors_count
        a, f, e = process_ticker(
            ticker, df_raw, scan_id, sr_levels_cache, atr_cache
        )
        alerts_count += a
        filtered_count += f
        errors_count += e

    # Download in batches
    for batch_start in range(0, len(tickers), BATCH_SIZE):
        batch = tickers[batch_start : batch_start + BATCH_SIZE]
        batch_num = batch_start // BATCH_SIZE + 1

        try:
            raw_data = download_batch(batch)
        except Exception as e:
            logger.error(f"Errore download batch {batch_num}: {e}")
            failed.extend(batch)
            continue

        for ticker in batch:
            df_raw = raw_data.get(ticker)
            if df_raw is None or df_raw.empty:
                failed.append(ticker)
                continue
            _process_one(ticker, df_raw)

        done = min(batch_start + BATCH_SIZE, len(tickers))
        logger.info(f"  Progresso: {done}/{len(tickers)} ...")
        time.sleep(BATCH_DELAY)

    # Retry pass: ritenta i ticker falliti in batch piccoli. Solo chi fallisce
    # anche qui conta come download fallito reale.
    still_failing: list[str] = []
    if failed:
        for retry_start in range(0, len(failed), RETRY_BATCH_SIZE):
            retry_batch = failed[retry_start : retry_start + RETRY_BATCH_SIZE]
            try:
                retry_data = download_batch(retry_batch)
            except Exception as e:
                logger.error(f"Errore retry download: {e}")
                still_failing.extend(retry_batch)
                continue

            for ticker in retry_batch:
                df_raw = retry_data.get(ticker)
                if df_raw is None or df_raw.empty:
                    still_failing.append(ticker)
                    continue
                _process_one(ticker, df_raw)
                recovered += 1

            time.sleep(BATCH_DELAY)

        download_failures = len(still_failing)
        logger.info(
            f"Retry download: {len(failed)} ticker, recuperati {recovered}, "
            f"ancora falliti {download_failures}"
        )
        if still_failing:
            logger.warning(
                "Download senza dati utilizzabili dopo retry (%d): %s",
                download_failures, ", ".join(still_failing),
            )

    _update_fail_streaks(still_failing, tickers)

    complete_scan(
        scan_id, alerts_count, filtered_count, errors_count,
        download_failures=download_failures, recovered=recovered,
    )

    # Send Telegram for filtered signals (near S/R). notified viene marcato
    # solo dopo invio riuscito: se Telegram fallisce, i segnali restano
    # notified=FALSE e vengono ritentati alla scansione successiva (entro 24h).
    filtered_signals = get_new_filtered_signals(scan_id)
    if filtered_signals:
        if send_telegram(filtered_signals, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID):
            mark_signals_notified([s["id"] for s in filtered_signals])
        else:
            logger.error(
                f"Invio Telegram fallito per {len(filtered_signals)} segnali: "
                f"restano in coda per il prossimo slot"
            )

    logger.info("-" * 60)
    logger.info(
        f"Scansione completata | {len(tickers)} stock | "
        f"{alerts_count} segnali totali | {filtered_count} near S/R | "
        f"{errors_count} errori | {download_failures} download falliti"
    )
    logger.info("=" * 60)

    # Self-heal: se più della metà dei download è fallita, la causa più
    # probabile è la cache yfinance corrotta. Pulisco i lock e notifico.
    if _is_degenerate(download_failures, len(tickers)):
        logger.warning(
            f"Scansione degenerata: {download_failures}/{len(tickers)} download falliti "
            f"— pulisco cache yfinance, prossimo slot ripartirà pulito"
        )
        cleanup_stale_locks()
        send_telegram_alert(
            f"\u26a0\ufe0f Stock Scanner: {download_failures}/{len(tickers)} download falliti, "
            f"cache yfinance pulita. Prossima scansione allo slot successivo.",
            TELEGRAM_BOT_TOKEN,
            TELEGRAM_CHAT_ID,
        )

    # Post-scan: esiti forward (isolato: non deve mai far fallire la scansione).
    try:
        _grade_outcomes()
    except Exception as e:
        logger.error(f"Errore grading outcome: {e}")

    _last_scan_completed_at = datetime.now()


# ── Loop principale h24 ────────────────────────────────────────────────

_running = True


def _handle_shutdown(signum: int, frame: object) -> None:
    global _running
    logger.info("Segnale di shutdown ricevuto. Arresto in corso...")
    _running = False


signal.signal(signal.SIGINT, _handle_shutdown)
signal.signal(signal.SIGTERM, _handle_shutdown)


SCAN_MINUTES = [20, 50]  # Scan at :20 and :50 of every hour
MARKET_TZ = ZoneInfo("America/New_York")


def _market_now() -> datetime:
    return datetime.now(MARKET_TZ)


def _nth_weekday_of_month(year: int, month: int, weekday: int, occurrence: int) -> datetime:
    day = datetime(year, month, 1, tzinfo=MARKET_TZ)
    while day.weekday() != weekday:
        day += timedelta(days=1)
    day += timedelta(weeks=occurrence - 1)
    return day


def _last_weekday_of_month(year: int, month: int, weekday: int) -> datetime:
    if month == 12:
        day = datetime(year + 1, 1, 1, tzinfo=MARKET_TZ) - timedelta(days=1)
    else:
        day = datetime(year, month + 1, 1, tzinfo=MARKET_TZ) - timedelta(days=1)
    while day.weekday() != weekday:
        day -= timedelta(days=1)
    return day


def _observed_fixed_holiday(year: int, month: int, day: int) -> datetime:
    holiday = datetime(year, month, day, tzinfo=MARKET_TZ)
    if holiday.weekday() == 5:
        return holiday - timedelta(days=1)
    if holiday.weekday() == 6:
        return holiday + timedelta(days=1)
    return holiday


def _easter_sunday(year: int) -> datetime:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime(year, month, day, tzinfo=MARKET_TZ)


def _us_market_holidays(year: int) -> set[date]:
    holidays = {
        _observed_fixed_holiday(year, 1, 1).date(),
        _nth_weekday_of_month(year, 1, 0, 3).date(),   # MLK Day
        _nth_weekday_of_month(year, 2, 0, 3).date(),   # Presidents' Day
        (_easter_sunday(year) - timedelta(days=2)).date(),  # Good Friday
        _last_weekday_of_month(year, 5, 0).date(),     # Memorial Day
        _observed_fixed_holiday(year, 7, 4).date(),
        _nth_weekday_of_month(year, 9, 0, 1).date(),   # Labor Day
        _nth_weekday_of_month(year, 11, 3, 4).date(),  # Thanksgiving
        _observed_fixed_holiday(year, 12, 25).date(),
    }

    if year >= 2022:
        holidays.add(_observed_fixed_holiday(year, 6, 19).date())

    # If next New Year's Day falls on Saturday, NYSE observes it on Dec 31.
    next_new_year_observed = _observed_fixed_holiday(year + 1, 1, 1).date()
    if next_new_year_observed.year == year:
        holidays.add(next_new_year_observed)

    return holidays


def _market_is_closed_day(now: datetime | None = None) -> bool:
    current = now if now is not None else _market_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=MARKET_TZ)
    else:
        current = current.astimezone(MARKET_TZ)
    return (
        current.weekday() >= 5
        or current.date() in _us_market_holidays(current.year)
    )


def _seconds_until_next_scan() -> tuple[int, str]:
    """Calculate seconds until next scan slot (:20 or :50)."""
    now = datetime.now()
    for minute in SCAN_MINUTES:
        target = now.replace(minute=minute, second=0, microsecond=0)
        if target > now:
            return math.ceil((target - now).total_seconds()), target.strftime('%H:%M:%S')
    # Next hour :20
    target = (now + timedelta(hours=1)).replace(minute=SCAN_MINUTES[0], second=0, microsecond=0)
    return math.ceil((target - now).total_seconds()), target.strftime('%H:%M:%S')


def main() -> None:
    logger.info("*" * 60)
    logger.info("Stock Scanner avviato in modalita CONTINUA (h24)")
    logger.info(f"Scan sincronizzati a :{SCAN_MINUTES[0]:02d} e :{SCAN_MINUTES[1]:02d} di ogni ora")
    logger.info(f"Stock monitorati: {len(STOCKS)}")
    logger.info(f"Calendario mercato: weekdays America/New_York ({MARKET_TZ.key})")
    logger.info(f"Filtro S/R: period={SR_PERIOD}, tolerance={SR_TOLERANCE}xATR, soglia={PCT_THRESHOLD*100:.1f}%")
    logger.info("*" * 60)

    # Pulisco eventuali lock SQLite orfani lasciati da un crash precedente
    # PRIMA di toccare yfinance (vedi yf_cache.py per il razionale).
    cleanup_stale_locks()

    # init_db() crea lo schema target (idempotente); run_migrations() registra
    # le baseline storiche e applica le migrazioni nuove (004+).
    init_db()
    run_migrations()

    def _safe_scan() -> None:
        try:
            abandoned = close_incomplete_scans()
            if abandoned:
                logger.warning(
                    f"Scansioni incomplete chiuse come fallite: {abandoned}"
                )
            scan_all()
        except Exception as e:
            logger.error(f"Errore critico nella scansione: {e}", exc_info=True)
            try:
                abandoned = close_incomplete_scans()
                if abandoned:
                    logger.warning(
                        f"Scansioni incomplete chiuse come fallite: {abandoned}"
                    )
            except Exception as cleanup_error:
                logger.error(
                    f"Impossibile chiudere la scansione incompleta: {cleanup_error}"
                )
            send_telegram_alert(
                f"\U0001f6a8 Stock Scanner: errore critico nella scansione: {e}",
                TELEGRAM_BOT_TOKEN,
                TELEGRAM_CHAT_ID,
            )

    # First scan immediately
    _safe_scan()

    while _running:
        wait_seconds, next_time = _seconds_until_next_scan()
        logger.info(f"Prossima scansione: {next_time} (tra {wait_seconds}s)")

        # max(1, ...) come cintura di sicurezza contro il busy-loop se il
        # calcolo dovesse mai restituire 0 di nuovo.
        wait_seconds = max(1, wait_seconds)
        while wait_seconds > 0 and _running:
            time.sleep(min(wait_seconds, 5))
            wait_seconds -= 5

        if not _running:
            break

        _safe_scan()

    close_connection()
    logger.info("Stock Scanner arrestato.")


if __name__ == "__main__":
    main()
