"""One position built from several entry fills, driven minute by minute (opt-in, tradesim 1.5.0).

The caller (an order layer) decides which resting orders exist, are cancelled and are touched.
This module only owns what happens to the *position*: it books each passive fill, recomputes the
common bracket on the average entry price, and resolves exits through the same ledger and the same
``resolve_bar`` function as the bar engine. It is not a second exit simulator.

Contract (one symbol, one-way, isolated margin, Mark-triggered stop):

* ``step(ts_ms, fills)`` processes one 1-minute bar. While a position is open every minute must be
  stepped, in order.
* Order inside a minute: pending break-even update (previous decision bar) -> maximum-hold exit at
  the open -> exits already crossed at the open -> entry fills in nearness to the open -> the rest
  of the minute against the final bracket.
* A rung priced at or beyond the live stop is booked only if that stop did not trigger in the same
  minute (a continuous path reaches the nearer level first).
* In a minute that books any fill, the favourable side is clipped as in EXEC-022 (a take-profit
  counts only if the minute closed beyond it); the stop stays live (MULTI-003).
* After the first exit event, partial or full, no entry is accepted for that position and the
  report asks the caller to cancel the resting entries (MULTI-004).
* Break-even moves take effect from the next *decision* bar, exactly as in the bar engine.
* Minutes without a Mark bar trigger on Last with an adverse buffer (``mark_proxy`` on the trade).

A Mark-triggered stop fills by ``stop_fill`` (MULTI-007, 1.5.1): ``extreme`` (default, EXEC-023), ``level`` or
``level_or_close``; see ``exits.ExitPolicy.mark_stop_fill``. Liquidation is unaffected.

Not modelled, and to be labelled by the caller: queue position, partial entry fills, Post-Only
rejection and limit trade-through (decided upstream), trailing stops.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import isfinite
from typing import Sequence

import numpy as np

from .contracts import (
    REASON_END_OF_DATA,
    REASON_MAX_HOLD,
    REASON_STOP,
    REASON_TARGET,
    Bar,
    BarSeries,
    BreakEvenConfig,
    CostConfig,
    FeeRole,
    InstrumentSpec,
    MarginConfig,
    MarginMode,
    PositionMode,
    Side,
    Signal,
    SimConfig,
    SimResult,
    SizingConfig,
    SkipReason,
    TakeProfitLeg,
    round_to_step,
    round_to_tick,
)
from .engine import DataValidationError, SymbolStream, _Engine, _Position, _ROLE_FOR_REASON
from .exits import ProtectiveLevels, resolve_bar
from .fees import price_fill
from .funding import holding_window_end
from .margin import MarginError, build_margin_state, stop_is_inside_liquidation
from .sizing import split_legs

MINUTE_MS = 60_000
EXIT_PLAN_SINGLE = "single"
EXIT_PLAN_LEGS = "legs"
EXIT_PLAN_FALLBACK = "single_fallback"

REJECT_AFTER_EXIT = "SKIP_AFTER_FIRST_EXIT"
REJECT_STOPPED_FIRST = "SKIP_STOP_REACHED_FIRST"
STOP_FILL_RULES = ("extreme", "level", "level_or_close")


@dataclass(frozen=True)
class EpisodeBracket:
    """Protection that applies to the whole position from the fill that carries it.

    Offsets are fractions of the *average* entry; absolute prices stay fixed. Exactly one of
    ``stop_price`` / ``stop_offset`` and one of ``target_price`` / ``target_offset`` are needed.
    ``tp_legs`` splits the exit (offsets also relative to the average); when a leg is not an
    executable quantity the whole position keeps the single target and no break-even.
    """

    stop_offset: float | None = None
    stop_price: float | None = None
    target_offset: float | None = None
    target_price: float | None = None
    tp_legs: tuple[TakeProfitLeg, ...] = ()
    break_even: BreakEvenConfig | None = None

    def __post_init__(self) -> None:
        for name, pair in (("stop", (self.stop_offset, self.stop_price)),
                           ("target", (self.target_offset, self.target_price))):
            given = [v for v in pair if v is not None]
            if len(given) != 1 or not isfinite(given[0]) or given[0] <= 0:
                raise ValueError(f"bracket needs exactly one positive {name} offset or price")
        if self.tp_legs and abs(sum(leg.qty_fraction for leg in self.tp_legs) - 1.0) > 1e-9:
            raise ValueError("take-profit leg fractions must sum to 1")
        be = self.break_even
        if be is not None and (be.trigger_on_leg is None or be.trigger_offset is not None
                               or be.trigger_price is not None or not self.tp_legs):
            raise ValueError("episode break-even is armed by a take-profit leg only")

    def stop_for(self, side: Side, average: float, tick: float) -> float:
        raw = self.stop_price if self.stop_price is not None else average * (1.0 - int(side) * self.stop_offset)
        return round_to_tick(raw, tick, "nearest")

    def target_for(self, side: Side, average: float, tick: float) -> float:
        raw = self.target_price if self.target_price is not None else average * (1.0 + int(side) * self.target_offset)
        return round_to_tick(raw, tick, "nearest")


@dataclass(frozen=True)
class EntryFill:
    """One passive entry the caller has decided is filled (or is still resting, for risk)."""

    fill_id: str
    price: float
    qty: float
    bracket: EpisodeBracket


@dataclass(frozen=True)
class ExitRecord:
    ts_ms: int
    reason: str
    price: float
    terminal: bool


@dataclass(frozen=True)
class StepReport:
    ts_ms: int
    filled: tuple[str, ...]
    rejected: tuple[tuple[str, str], ...]  # (fill_id, reason)
    exits: tuple[ExitRecord, ...]
    cancel_entries: bool  # MULTI-004: an exit happened; cancel every resting entry of the episode
    position_qty: float
    average_price: float | None
    stop_price: float | None
    equity: float  # marked at this minute's Last close
    equity_adverse: float  # open quantity marked at this minute's adverse Last extreme


def risk_if_all_filled(
    side: Side | int,
    open_qty: float,
    open_average: float | None,
    open_stop: float | None,
    pending: Sequence[EntryFill],
    tick: float,
) -> float:
    """MULTI-002: worst loss to the stop over the open position and every prefix of resting orders.

    Resting orders fill in nearness order (highest buy first, lowest sell first) and each fill
    recomputes the common stop on the new average. Fees, gaps and slippage are not included.
    """
    side = Side.coerce(side)
    qty, average = float(open_qty), open_average
    worst = qty * abs(average - open_stop) if qty > 0 else 0.0
    for fill in sorted(pending, key=lambda f: -int(side) * f.price):
        average = fill.price if qty <= 0 else (average * qty + fill.price * fill.qty) / (qty + fill.qty)
        qty += fill.qty
        stop = fill.bracket.stop_for(side, average, tick)
        worst = max(worst, qty * max(0.0, int(side) * (average - stop)))
    return worst


class EpisodeSimulator:
    """Minute-driven multi-entry position on the canonical tradesim ledger."""

    def __init__(
        self,
        *,
        bars: BarSeries,
        mark_bars: BarSeries,
        instrument: InstrumentSpec,
        costs: CostConfig,
        margin: MarginConfig,
        sim: SimConfig,
        decision_bar_ms: int,
        mark_available: np.ndarray | None = None,
        mark_fallback_buffer: float | None = None,
        funding_ts_ms: np.ndarray | None = None,
        funding_rate: np.ndarray | None = None,
        run_id: str = "",
        stop_fill: str = "extreme",
    ) -> None:
        if stop_fill not in STOP_FILL_RULES:
            raise ValueError(f"unknown stop fill rule {stop_fill!r}; choose one of {STOP_FILL_RULES}")
        self.stop_fill = stop_fill
        if bars.timeframe_ms != MINUTE_MS or mark_bars.timeframe_ms != MINUTE_MS:
            raise DataValidationError("episode replay runs on 1-minute Last and Mark bars")
        if len(bars) == 0 or np.any(np.diff(bars.ts_ms) != MINUTE_MS) or np.any(bars.ts_ms % MINUTE_MS):
            raise DataValidationError("1-minute Last series must be complete and on the minute grid")
        if not np.array_equal(bars.ts_ms, mark_bars.ts_ms):
            raise DataValidationError("Mark series must cover exactly the Last minutes")
        if decision_bar_ms < MINUTE_MS or decision_bar_ms % MINUTE_MS:
            raise ValueError("decision bar must be a whole number of minutes")
        if not (sim.stop_trigger == margin.liquidation_trigger == "mark" and sim.stop_is_stop_market
                and sim.take_profit_is_limit and sim.fill_subbar_conservative
                and margin.mode == MarginMode.ISOLATED and not sim.allow_concurrent_positions
                and PositionMode.coerce(sim.position_mode) == PositionMode.ONE_WAY):
            raise ValueError("episode replay needs one-way isolated margin, Mark stop-market, limit take-profit")

        available = np.ones(len(bars), bool) if mark_available is None else np.asarray(mark_available, bool)
        if len(available) != len(bars):
            raise DataValidationError("mark_available length differs from the bars")
        if not available.all() and (mark_fallback_buffer is None or not 0 <= mark_fallback_buffer < 0.1):
            raise DataValidationError("minutes without Mark need an explicit fallback buffer")
        self._has_mark = available
        self._buffer = float(mark_fallback_buffer or 0.0)
        if not available.all():
            columns = {
                name: np.where(available, getattr(mark_bars, name), getattr(bars, name))
                for name in ("open", "high", "low", "close")
            }
            mark_bars = replace(mark_bars, **columns)

        stream = SymbolStream(symbol=instrument.symbol, instrument=instrument, bars=bars, signals=(),
                              mark_bars=mark_bars, funding_ts_ms=funding_ts_ms, funding_rate=funding_rate)
        self._engine = _Engine(streams=[stream], costs=costs, margin=margin, sizing=SizingConfig(), sim=sim,
                               run_id=run_id, attach_stamp=True)
        self._rt = self._engine.runtimes[instrument.symbol]
        self.spec = instrument
        self.decision_bar_ms = int(decision_bar_ms)
        self._rules_1_6 = sim.engine_rules != "1.5"
        self._policy = replace(self._engine.policy, tick_size=instrument.tick_size, mark_stop_fill=stop_fill)
        self._last_ts: int | None = None
        self._open_exit_ts: int | None = None
        self._fill_ids: set[str] = set()

    # -- state -----------------------------------------------------------------------

    @property
    def position(self) -> _Position | None:
        return self._rt.positions[0] if self._rt.positions else None

    @property
    def accepting_entries(self) -> bool:
        pos = self.position
        return pos is None or pos.legs_filled == 0

    @property
    def deadline_ms(self) -> int | None:
        """Open time of the minute at which the maximum hold closes the position."""
        pos = self.position
        if pos is None or pos.max_hold_bars is None:
            return None
        return (pos.entry_bar_index + int(pos.max_hold_bars)) * self.decision_bar_ms

    def equity(self, price: float) -> float:
        return self._engine.cash + self._engine._unrealized({self.spec.symbol: float(price)})

    def worst_case_risk(self, pending: Sequence[EntryFill], *, side: Side | int | None = None) -> float:
        """MULTI-002 risk of the open position plus ``pending`` resting orders (``side`` needed when flat)."""
        pos = self.position
        if pos is None:
            if side is None:
                raise ValueError("a flat book needs the side of the resting orders")
            return risk_if_all_filled(side, 0.0, None, None, pending, self.spec.tick_size)
        resting = pending if pos.legs_filled == 0 else ()
        return risk_if_all_filled(pos.side, pos.qty, pos.entry_price, pos.levels.stop, resting, self.spec.tick_size)

    def result(self) -> SimResult:
        return self._engine._build_result()

    # -- driving ---------------------------------------------------------------------

    def step(
        self,
        ts_ms: int,
        fills: Sequence[EntryFill] = (),
        *,
        side: Side | int | None = None,
        max_hold_bars: int | None = None,
    ) -> StepReport:
        """Process the minute opening at ``ts_ms``.

        ``side`` and ``max_hold_bars`` are required when the minute can open a position; the
        maximum hold counts decision bars from the one containing the first fill and is not
        changed by later fills.
        """
        i = self._minute_index(ts_ms)
        self._check_clock(ts_ms)
        fills = tuple(fills)
        pos = self.position
        if pos is not None:
            side = pos.side if side is None else Side.coerce(side)
            if side != pos.side and fills:
                raise ValueError("an entry on the opposite side of the open position is not an episode fill")
        elif fills:
            if side is None or type(max_hold_bars) is not int or max_hold_bars <= 0:
                raise ValueError("an opening fill needs a side and a positive maximum hold")
            side = Side.coerce(side)
        last = self._rt.stream.bars.bar(i)
        self._check_fills(fills, side, last)

        self._rt.bar_cursor = i
        index = int(ts_ms) // self.decision_bar_ms
        # Break-even armed by a leg moves the stop from the next decision bar, as in the bar engine.
        if pos is not None and ts_ms % self.decision_bar_ms == 0:
            self._engine._update_levels(pos, last, self.spec)
        mark = self._mark_for(i, side) if side is not None else None
        n_fills_before = len(self._engine.fills)
        filled: list[str] = []
        rejected: list[tuple[str, str]] = []
        closed_in_call = False

        # 1. maximum hold, at the open, before any new entry
        if pos is not None and pos.max_hold_bars is not None and index - pos.entry_bar_index >= pos.max_hold_bars:
            self._flag_proxy(pos, i)
            price = self._engine._market_exit_price(pos, last.open, self.spec)
            self._engine._close(self._rt, pos, price, REASON_MAX_HOLD, last, index, FeeRole.TIMEOUT,
                                event_ts_ms=int(ts_ms))
            pos, closed_in_call, self._open_exit_ts = None, True, int(ts_ms)

        # 2. anything the open has already crossed precedes the entries of this minute
        if pos is not None and (fills or self._rules_1_6):
            if fills:
                self._flag_proxy(pos, i)
            point, mark_point = last.as_point(last.open), mark.as_point(mark.open)
            resolution = resolve_bar(pos.levels, point, policy=self._policy, mark_bar=mark_point)
            if (self._rules_1_6 and resolution.terminal and resolution.events[-1].reason != REASON_TARGET
                    and self.stop_fill != "extreme"):
                # The stop's price needs the whole minute, touched rung or not.
                resolution = resolve_bar(replace(pos.levels, targets=()), last, policy=self._policy, mark_bar=mark)
            self._apply(pos, resolution.events, last, index, charge=False)
            if self.position is None:
                pos, closed_in_call, self._open_exit_ts = None, True, int(ts_ms)

        # 3. entries, nearest to the open first
        booked_now = False
        for fill in fills:
            if closed_in_call or (pos is not None and pos.legs_filled > 0):
                rejected.append((fill.fill_id, REJECT_AFTER_EXIT))
                continue
            if pos is not None and int(pos.side) * (fill.price - self._stop_on_last(pos, i)) <= 0:
                guard = replace(pos.levels, targets=())
                resolution = resolve_bar(guard, last, policy=self._policy, mark_bar=mark,
                                         first_open_is_observed=not booked_now)
                if resolution.terminal:
                    self._flag_proxy(pos, i)
                    pos.ambiguous = True
                    self._apply(pos, resolution.events, last, index, charge=True)
                    pos, closed_in_call = None, True
                    rejected.append((fill.fill_id, REJECT_STOPPED_FIRST))
                    continue
            reason = self._book(fill, Side.coerce(side), int(ts_ms), index, max_hold_bars)
            if reason is None:
                pos, booked_now = self.position, True
                filled.append(fill.fill_id)
            else:
                rejected.append((fill.fill_id, reason))

        # 4. the rest of the minute against the final bracket
        if pos is not None:
            self._flag_proxy(pos, i)
            self._engine._track_excursion(pos, last)
            path = self._clip_fill_minute(pos, last) if booked_now else last
            self._engine._resolve_mark_position(
                self._rt, pos, last, index, self._policy, path, [], [mark], int(ts_ms),
                open_is_observed=not booked_now,
            )
            if self.position is None:
                closed_in_call = True

        exits = tuple(
            ExitRecord(f.ts_ms, f.reason or f.role, f.price, False)
            for f in self._engine.fills[n_fills_before:] if f.role != FeeRole.ENTRY.value
        )
        pos = self.position
        if exits and pos is None:
            exits = (*exits[:-1], replace(exits[-1], terminal=True))
        self._last_ts = int(ts_ms)
        adverse_equity = self._engine.cash
        if pos is not None:
            adverse_equity = self.equity(last.low if int(pos.side) > 0 else last.high)
        equity = self.equity(last.close)
        self._engine._record_equity(int(ts_ms))
        return StepReport(
            ts_ms=int(ts_ms), filled=tuple(filled), rejected=tuple(rejected), exits=exits,
            cancel_entries=bool(exits),
            position_qty=pos.qty if pos else 0.0,
            average_price=pos.entry_price if pos else None,
            stop_price=pos.levels.stop if pos else None,
            equity=equity, equity_adverse=adverse_equity,
        )

    def close_at_open(self, ts_ms: int, *, label: str = "") -> None:
        """Market-close at a minute's open (end of data or fold boundary), taker plus slippage."""
        i = self._minute_index(ts_ms)
        self._check_clock(ts_ms)
        pos = self.position
        if pos is None:
            return
        bar = self._rt.stream.bars.bar(i)
        self._flag_proxy(pos, i)
        price = self._engine._market_exit_price(pos, bar.open, self.spec)
        self._engine._close(self._rt, pos, price, REASON_END_OF_DATA, bar, int(ts_ms) // self.decision_bar_ms,
                            FeeRole.END_OF_DATA, label=label, event_ts_ms=int(ts_ms))
        self._last_ts = self._open_exit_ts = int(ts_ms)
        self._engine._record_equity(int(ts_ms))

    # -- internals -------------------------------------------------------------------

    def _minute_index(self, ts_ms: int) -> int:
        stamps = self._rt.stream.bars.ts_ms
        i = int(np.searchsorted(stamps, ts_ms))
        if i >= len(stamps) or int(stamps[i]) != int(ts_ms):
            raise DataValidationError(f"{self.spec.symbol}: no 1-minute bar at {ts_ms}")
        return i

    def _check_clock(self, ts_ms: int) -> None:
        if self._last_ts is None:
            return
        if self.position is not None:
            if ts_ms != self._last_ts + MINUTE_MS:
                raise ValueError("every minute must be stepped, in order, while a position is open")
        elif ts_ms <= self._last_ts and not (ts_ms == self._last_ts == self._open_exit_ts):
            raise ValueError("minutes must move forward; only an exit at the open frees that same minute")

    def _check_fills(self, fills: Sequence[EntryFill], side: Side | None, bar: Bar) -> None:
        previous = None
        ids: set[str] = set()
        for fill in fills:
            sign = int(side)
            if fill.fill_id in self._fill_ids or fill.fill_id in ids:
                raise ValueError(f"duplicate fill identity {fill.fill_id!r}")
            ids.add(fill.fill_id)
            if not (isfinite(fill.price) and fill.price > 0 and isfinite(fill.qty) and fill.qty > 0):
                raise ValueError("fill price and quantity must be positive")
            if abs(round_to_tick(fill.price, self.spec.tick_size) - fill.price) > 1e-9 * fill.price:
                raise ValueError(f"fill price {fill.price} is off the tick grid")
            touched = bar.low <= fill.price if sign > 0 else bar.high >= fill.price
            if not touched:
                raise ValueError(f"fill {fill.fill_id!r} at {fill.price} was not touched by the minute")
            if previous is not None and sign * (fill.price - previous) > 0:
                raise ValueError("fills of one minute must be ordered by nearness to the open")
            previous = fill.price

    def _mark_for(self, i: int, side: Side) -> Bar:
        if self._has_mark[i]:
            return self._rt.stream.mark_bars.bar(i)
        # Long triggers when Last low <= stop * (1 + b); short when Last high >= stop * (1 - b).
        scale = 1.0 / (1.0 + self._buffer) if int(side) > 0 else 1.0 / (1.0 - self._buffer)
        last = self._rt.stream.bars.bar(i)
        return Bar(last.ts_ms, last.open * scale, last.high * scale, last.low * scale, last.close * scale,
                   last.timeframe_ms)

    def _stop_on_last(self, pos: _Position, i: int) -> float:
        """The Last price at which this minute's stop triggers: buffered when the minute has no Mark."""
        if self._has_mark[i] or not self._rules_1_6:
            return pos.levels.stop
        return pos.levels.stop * (1.0 + int(pos.side) * self._buffer)

    def _flag_proxy(self, pos: _Position, i: int) -> None:
        if not self._has_mark[i]:
            pos.meta["mark_proxy"] = True
            if pos.meta.get("mark_proxy_last_ms") != int(self._rt.stream.bars.ts_ms[i]):
                pos.meta["mark_proxy_minutes"] = pos.meta.get("mark_proxy_minutes", 0) + 1
                pos.meta["mark_proxy_last_ms"] = int(self._rt.stream.bars.ts_ms[i])

    def _apply(self, pos: _Position, events, bar: Bar, index: int, *, charge: bool) -> None:
        for event in events:
            if charge and event.terminal:
                boundary = "bar_end"
                if self._rules_1_6:
                    boundary = "bar_start" if event.gapped else self._engine.sim.funding_exit_boundary
                self._engine._charge_funding(self._rt, pos, bar.ts_ms,
                                             holding_window_end(bar.ts_ms, bar.timeframe_ms, boundary))
            if not event.terminal:
                self._engine._partial_exit(self._rt, pos, event, bar, event_ts_ms=event.ts_ms)
                continue
            self._engine._close(self._rt, pos, event.price, event.reason, bar, index,
                                _ROLE_FOR_REASON[event.reason], label=event.label, event_ts_ms=event.ts_ms)
            return

    def _clip_fill_minute(self, pos: _Position, bar: Bar) -> Bar:
        if int(pos.side) > 0:
            high = min(bar.high, max(pos.entry_price, bar.close))
            high = max(high, bar.low)
            return Bar(bar.ts_ms, min(bar.open, high), high, bar.low, bar.close, bar.timeframe_ms)
        low = max(bar.low, min(pos.entry_price, bar.close))
        low = min(low, bar.high)
        return Bar(bar.ts_ms, max(bar.open, low), bar.high, low, bar.close, bar.timeframe_ms)

    def _book(self, fill: EntryFill, side: Side, ts_ms: int, index: int,
              max_hold_bars: int | None) -> str | None:
        """Add one passive fill to the position; returns a skip reason instead of resizing."""
        engine, spec, pos = self._engine, self.spec, self.position

        def skip(reason: SkipReason, detail: str) -> str:
            engine._skip(Signal(ts_ms, side, symbol=spec.symbol, tag=fill.fill_id), reason, detail, fill.qty)
            return reason.value

        if engine._ruined and not engine.sim.allow_trading_after_ruin:
            return skip(SkipReason.WALLET_RUINED, "wallet is ruined")
        if abs(round_to_step(fill.qty, spec.qty_step, "floor") - fill.qty) > 1e-9 * max(1.0, fill.qty):
            return skip(SkipReason.BELOW_MIN_QTY, "quantity is off the quantity step")
        if fill.qty < spec.min_qty - 1e-12:
            return skip(SkipReason.BELOW_MIN_QTY, "below the minimum quantity")
        if fill.qty * fill.price < spec.min_notional - 1e-9:
            return skip(SkipReason.BELOW_MIN_NOTIONAL, "below the minimum notional")

        old_qty = pos.qty if pos else 0.0
        old_margin = pos.initial_margin if pos else 0.0
        qty = float(f"{old_qty + fill.qty:.12g}")
        average = fill.price if pos is None else (pos.entry_price * old_qty + fill.price * fill.qty) / qty
        if qty > spec.max_qty:
            return skip(SkipReason.ABOVE_MAX_QTY, "above the maximum quantity")
        bracket = fill.bracket
        stop = bracket.stop_for(side, average, spec.tick_size)
        target = bracket.target_for(side, average, spec.tick_size)
        if int(side) * (average - stop) <= 0 or int(side) * (target - average) <= 0:
            return skip(SkipReason.INVALID_STOP_GEOMETRY, f"stop {stop} / target {target} around {average}")

        signal = Signal(ts_ms, side, symbol=spec.symbol, tp_legs=bracket.tp_legs)
        legs = engine._resolve_legs(signal, average, target, spec)
        plan = EXIT_PLAN_LEGS if bracket.tp_legs else EXIT_PLAN_SINGLE
        break_even = bracket.break_even
        if len(legs) > 1 and split_legs(qty, [leg.qty_fraction for leg in legs], spec)[1]:
            legs = engine._resolve_legs(Signal(ts_ms, side, symbol=spec.symbol), average, target, spec)
            plan, break_even = EXIT_PLAN_FALLBACK, None

        try:
            state = build_margin_state(
                side=side, entry_price=average, qty=qty, stop_price=stop, spec=spec, cfg=engine.margin,
                close_fee_rate=engine.costs.rate_for(FeeRole.LIQUIDATION),
                wallet_available=engine._available_margin() + old_margin,
                has_mark_series=True,
            )
        except MarginError as exc:
            return skip(SkipReason.LEVERAGE_INFEASIBLE, str(exc))
        equity = engine._equity() if pos is None else self.equity(fill.price)
        used_elsewhere = engine._used_margin() - old_margin
        if state.initial_margin > equity - used_elsewhere + 1e-12:
            return skip(SkipReason.INSUFFICIENT_MARGIN, f"initial margin {state.initial_margin:.6g}")
        if used_elsewhere + state.initial_margin > equity * engine.margin.max_margin_utilisation + 1e-12:
            return skip(SkipReason.MARGIN_UTILISATION_CAP, "margin utilisation cap")
        if engine.margin.require_stop_inside_liquidation and not stop_is_inside_liquidation(
                side, stop, state.liquidation_price):
            return skip(SkipReason.STOP_INSIDE_LIQUIDATION, f"stop {stop} beyond {state.liquidation_price}")

        priced = price_fill(role=FeeRole.ENTRY, qty=fill.qty, price=fill.price, ref_price=fill.price,
                            costs=engine.costs)
        levels = ProtectiveLevels(side=side, entry_price=average, stop=stop, stop_reason=REASON_STOP,
                                  liquidation=state.liquidation_price, targets=tuple(legs))
        planned = tuple((str(t.label), float(t.price), float(t.qty_fraction)) for t in legs)
        record = (fill.fill_id, ts_ms, fill.price, fill.qty, stop)
        if pos is None:
            pos = _Position(
                trade_id=engine._next_trade_id, symbol=spec.symbol, side=side, qty=qty, original_qty=qty,
                entry_price=average, entry_ref_price=fill.price, entry_ts_ms=ts_ms, entry_bar_index=index,
                funding_from_ms=ts_ms, levels=levels, stop_price=stop, target_price=target,
                liquidation_price=state.liquidation_price, leverage=state.leverage,
                initial_margin=state.initial_margin, maintenance_rate=state.maintenance_rate,
                maintenance_deduction=state.maintenance_deduction, liq_status=state.status,
                max_hold_bars=max_hold_bars, break_even=break_even, limit_fill=True, planned_tp=planned,
                meta={"fills": (record,), "position_risk": 0.0, "mark_proxy": False},
            )
            engine._next_trade_id += 1
            self._rt.positions.append(pos)
        else:
            pos.qty = pos.original_qty = qty
            pos.entry_price, pos.levels, pos.planned_tp = average, levels, planned
            pos.stop_price, pos.target_price = stop, target
            pos.liquidation_price, pos.leverage = state.liquidation_price, state.leverage
            pos.initial_margin, pos.liq_status = state.initial_margin, state.status
            pos.maintenance_rate = state.maintenance_rate
            pos.maintenance_deduction = state.maintenance_deduction
            pos.break_even = break_even
            pos.meta["fills"] = (*pos.meta["fills"], record)
        pos.meta["exit_plan"] = plan
        pos.meta["position_risk"] = max(pos.meta["position_risk"], qty * abs(average - stop))
        pos.fees += priced.fee
        engine._book_entry_fill(pos.trade_id, pos.symbol, side, ts_ms, priced)
        engine.liq_statuses.append(state.status)
        self._fill_ids.add(fill.fill_id)
        return None
