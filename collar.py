"""
Zero-cost put-spread collar solver.

A put-spread collar hedges a long stock position with three option legs:

  1. LONG  an at-the-money (ATM) put            -> buys downside protection
  2. SHORT a further out-of-the-money (OTM) put -> caps how far down you're
                                                   protected, cheapens the hedge
  3. SHORT an OTM call                          -> sells away upside to fund
                                                   the net cost of the put spread

When the call premium received exactly offsets the net debit of the put
spread, the structure costs (approximately) zero -> a "zero-cost collar".

This module is data-source agnostic. It operates on simple option-chain
DataFrames (columns: strike, bid, ask, lastPrice). A yfinance-backed provider
is included, but any provider that returns the same shape will work.

Pricing convention "conservative" reflects what you could realistically
transact at:
    - buying  a leg  -> pay the ASK
    - selling a leg  -> receive the BID
Convention "mid" uses the bid/ask midpoint for every leg.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

import numpy as np
import pandas as pd

CONTRACT_MULTIPLIER = 100  # shares per option contract


# --------------------------------------------------------------------------- #
# Pricing helpers
# --------------------------------------------------------------------------- #
def _safe_price(row: pd.Series, side: str, convention: str) -> float:
    """
    Return the per-share price for a single option leg.

    side       : "buy"  -> we pay,    "sell" -> we receive
    convention : "conservative" or "mid"

    Falls back to lastPrice when bid/ask are missing/zero (common with
    delayed free data), and finally to whichever of bid/ask is available.
    """
    bid = row.get("bid", np.nan)
    ask = row.get("ask", np.nan)
    last = row.get("lastPrice", np.nan)

    bid = float(bid) if pd.notna(bid) else 0.0
    ask = float(ask) if pd.notna(ask) else 0.0
    last = float(last) if pd.notna(last) else 0.0

    have_quote = bid > 0 and ask > 0

    if convention == "mid":
        if have_quote:
            return (bid + ask) / 2.0
        return last if last > 0 else max(bid, ask)

    # conservative
    if side == "buy":
        if ask > 0:
            return ask
        return last if last > 0 else bid
    else:  # sell
        if bid > 0:
            return bid
        return last if last > 0 else ask


def _nearest_strike_row(df: pd.DataFrame, target: float) -> pd.Series:
    """Return the chain row whose strike is closest to `target`."""
    idx = (df["strike"] - target).abs().idxmin()
    return df.loc[idx]


# --------------------------------------------------------------------------- #
# Result container
# --------------------------------------------------------------------------- #
@dataclass
class CollarResult:
    ticker: str
    spot: float
    expiration: str
    days_to_exp: int
    shares: int
    contracts: int
    leftover_shares: int

    protection_pct: float          # e.g. 0.50 == protect first 50% of decline

    # chosen strikes
    atm_put_strike: float
    floor_put_strike: float
    call_strike: Optional[float]

    # per-share prices actually used
    atm_put_price: float
    floor_put_strike_price: float
    call_price: Optional[float]

    # economics (per share, and total for the position)
    net_put_debit_per_share: float
    net_premium_per_share: float   # negative => credit received, positive => debit paid
    net_premium_total: float

    pricing: str
    fully_funded: bool

    notes: list = field(default_factory=list)
    call_candidates: pd.DataFrame = None  # nearby call strikes for context

    # ----- derived analytics ----------------------------------------------- #
    @property
    def floor_pct_of_spot(self) -> float:
        return self.floor_put_strike / self.spot

    @property
    def upside_cap_pct(self) -> float:
        if self.call_strike is None:
            return float("nan")
        return self.call_strike / self.spot - 1.0

    @property
    def max_protected_decline_per_share(self) -> float:
        """Dollars of per-share loss absorbed by the put spread at its max."""
        return max(self.atm_put_strike - self.floor_put_strike, 0.0)

    def summary(self) -> str:
        lines = []
        lines.append(f"{self.ticker}  spot ${self.spot:,.2f}   "
                     f"exp {self.expiration} ({self.days_to_exp}d)")
        lines.append(f"Position: {self.shares} shares "
                     f"-> {self.contracts} contracts"
                     + (f" (+{self.leftover_shares} unhedged shares)"
                        if self.leftover_shares else ""))
        lines.append("")
        lines.append(f"  BUY  {self.contracts} put  @ K={self.atm_put_strike:,.2f} "
                     f"(ATM)        cost  ${self.atm_put_price:,.2f}/sh")
        lines.append(f"  SELL {self.contracts} put  @ K={self.floor_put_strike:,.2f} "
                     f"({self.protection_pct:.0%} OTM)  credit ${self.floor_put_strike_price:,.2f}/sh")
        if self.call_strike is not None:
            lines.append(f"  SELL {self.contracts} call @ K={self.call_strike:,.2f} "
                         f"({self.upside_cap_pct:+.1%})    credit ${self.call_price:,.2f}/sh")
        else:
            lines.append("  SELL call: no strike could fund the put spread")
        lines.append("")
        lines.append(f"  Net put debit:   ${self.net_put_debit_per_share:,.2f}/sh")
        kind = "CREDIT" if self.net_premium_per_share <= 0 else "DEBIT"
        lines.append(f"  Net premium:     ${abs(self.net_premium_per_share):,.2f}/sh "
                     f"{kind}  ->  ${abs(self.net_premium_total):,.0f} total {kind}")
        lines.append(f"  Zero-cost:       {'YES' if self.fully_funded else 'NO (see notes)'}")
        lines.append("")
        lines.append(f"  Protected from ${self.spot:,.2f} down to "
                     f"${self.floor_put_strike:,.2f} "
                     f"({self.floor_pct_of_spot:.0%} of spot)")
        if self.call_strike is not None:
            lines.append(f"  Upside capped at ${self.call_strike:,.2f} "
                         f"({self.upside_cap_pct:+.1%})")
        for n in self.notes:
            lines.append(f"  ! {n}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Expiration selection
# --------------------------------------------------------------------------- #
def select_expiration(expirations: list[str], target_days: int,
                      asof: Optional[date] = None) -> tuple[str, int]:
    """
    Pick the earliest expiration that is >= target_days away.
    'closest to N but not less'. Falls back to the latest available if none
    reach target_days.

    Returns (expiration_str, days_to_expiration).
    """
    asof = asof or date.today()
    parsed = []
    for e in expirations:
        try:
            d = datetime.strptime(e, "%Y-%m-%d").date()
        except ValueError:
            continue
        parsed.append((e, (d - asof).days))
    parsed = [p for p in parsed if p[1] > 0]
    if not parsed:
        raise ValueError("No valid future expirations available.")
    parsed.sort(key=lambda x: x[1])

    eligible = [p for p in parsed if p[1] >= target_days]
    if eligible:
        return eligible[0]
    # none long enough -> take the longest-dated available
    return parsed[-1]


# --------------------------------------------------------------------------- #
# The solver
# --------------------------------------------------------------------------- #
def solve_collar(
    ticker: str,
    spot: float,
    puts: pd.DataFrame,
    calls: pd.DataFrame,
    expiration: str,
    days_to_exp: int,
    protection_pct: float,
    shares: int,
    pricing: str = "conservative",
) -> CollarResult:
    """
    Solve a zero-cost put-spread collar.

    protection_pct : fraction of decline to protect, e.g. 0.50 -> floor put
                     struck at spot * (1 - 0.50). ATM put protects from spot
                     down to that floor.
    """
    notes: list[str] = []
    puts = puts.dropna(subset=["strike"]).sort_values("strike").reset_index(drop=True)
    calls = calls.dropna(subset=["strike"]).sort_values("strike").reset_index(drop=True)

    if puts.empty or calls.empty:
        raise ValueError("Option chain is missing puts or calls for this expiration.")

    contracts = shares // CONTRACT_MULTIPLIER
    leftover = shares % CONTRACT_MULTIPLIER
    if contracts == 0:
        notes.append(f"{shares} shares < {CONTRACT_MULTIPLIER}; showing per-100-share "
                     "structure (1 contract) for reference.")
        contracts = 1

    # ---- Leg 1: ATM put (nearest strike to spot) -------------------------- #
    atm_row = _nearest_strike_row(puts, spot)
    atm_strike = float(atm_row["strike"])
    atm_price = _safe_price(atm_row, "buy", pricing)

    # ---- Leg 2: floor put (nearest strike to spot*(1-protection)) --------- #
    floor_target = spot * (1.0 - protection_pct)
    floor_row = _nearest_strike_row(puts, floor_target)
    floor_strike = float(floor_row["strike"])
    floor_price = _safe_price(floor_row, "sell", pricing)

    if floor_strike >= atm_strike:
        notes.append("Floor put strike is not below the ATM strike; protection "
                     "threshold may be too small for the available strikes.")

    actual_floor_pct = 1.0 - floor_strike / spot
    if abs(actual_floor_pct - protection_pct) > 0.03:
        notes.append(f"Nearest floor strike is {actual_floor_pct:.0%} OTM "
                     f"(requested {protection_pct:.0%}); strike grid is discrete.")

    net_put_debit = atm_price - floor_price
    if net_put_debit < 0:
        notes.append("Put spread is a net credit on its own (unusual); call leg "
                     "may be unnecessary.")

    # ---- Leg 3: OTM call that funds the net put debit --------------------- #
    otm_calls = calls[calls["strike"] > spot].copy()
    call_strike = None
    call_price = None
    fully_funded = False
    call_candidates = pd.DataFrame()

    if not otm_calls.empty:
        otm_calls["sell_price"] = otm_calls.apply(
            lambda r: _safe_price(r, "sell", pricing), axis=1
        )
        # Funding calls: premium >= net put debit. Among them pick the HIGHEST
        # strike (gives up the least upside while still fully funding).
        funders = otm_calls[otm_calls["sell_price"] >= net_put_debit]
        if not funders.empty:
            chosen = funders.sort_values("strike").iloc[-1]
            fully_funded = True
        else:
            # Can't fully fund: take the richest premium (lowest OTM strike).
            chosen = otm_calls.sort_values("sell_price").iloc[-1]
            notes.append("No OTM call premium fully funds the put spread; "
                         "selected the richest call -> residual net debit remains.")
        call_strike = float(chosen["strike"])
        call_price = float(chosen["sell_price"])

        # nearby candidates for transparency (3 around the chosen strike)
        otm_sorted = otm_calls.sort_values("strike").reset_index(drop=True)
        ci = otm_sorted.index[otm_sorted["strike"] == call_strike][0]
        lo, hi = max(0, ci - 2), min(len(otm_sorted), ci + 3)
        call_candidates = otm_sorted.iloc[lo:hi][
            ["strike", "bid", "ask", "sell_price"]
        ].copy()
        call_candidates["funds?"] = call_candidates["sell_price"] >= net_put_debit
    else:
        notes.append("No OTM calls available to fund the structure.")

    net_premium_per_share = net_put_debit - (call_price or 0.0)
    net_premium_total = net_premium_per_share * contracts * CONTRACT_MULTIPLIER

    return CollarResult(
        ticker=ticker,
        spot=spot,
        expiration=expiration,
        days_to_exp=days_to_exp,
        shares=shares,
        contracts=contracts,
        leftover_shares=leftover,
        protection_pct=protection_pct,
        atm_put_strike=atm_strike,
        floor_put_strike=floor_strike,
        call_strike=call_strike,
        atm_put_price=atm_price,
        floor_put_strike_price=floor_price,
        call_price=call_price,
        net_put_debit_per_share=net_put_debit,
        net_premium_per_share=net_premium_per_share,
        net_premium_total=net_premium_total,
        pricing=pricing,
        fully_funded=fully_funded,
        notes=notes,
        call_candidates=call_candidates,
    )


# --------------------------------------------------------------------------- #
# Payoff diagram
# --------------------------------------------------------------------------- #
def payoff_curve(res: CollarResult, n: int = 161) -> pd.DataFrame:
    """
    Build P&L (vs. today's value) for the unhedged stock and the hedged
    collar across a range of terminal prices.
    """
    n_sh = res.contracts * CONTRACT_MULTIPLIER  # shares actually hedged
    s_grid = np.linspace(0.0, res.spot * 2.0, n)

    # premium cash flow at inception (credit positive)
    premium_cash = -res.net_premium_per_share * n_sh  # credit -> +cash

    stock_pl = n_sh * (s_grid - res.spot)

    long_put = n_sh * np.maximum(res.atm_put_strike - s_grid, 0.0)
    short_put = -n_sh * np.maximum(res.floor_put_strike - s_grid, 0.0)
    short_call = (
        -n_sh * np.maximum(s_grid - res.call_strike, 0.0)
        if res.call_strike is not None else np.zeros_like(s_grid)
    )

    hedged_pl = stock_pl + long_put + short_put + short_call + premium_cash

    return pd.DataFrame({
        "price": s_grid,
        "stock_only_pl": stock_pl,
        "hedged_pl": hedged_pl,
    })


# --------------------------------------------------------------------------- #
# yfinance data provider
# --------------------------------------------------------------------------- #
def get_spot(ticker: str) -> float:
    import yfinance as yf
    tkr = yf.Ticker(ticker)
    # fast_info is the most reliable lightweight source
    try:
        px = float(tkr.fast_info["last_price"])
        if px > 0:
            return px
    except Exception:
        pass
    hist = tkr.history(period="1d")
    if hist.empty:
        raise ValueError(f"Could not fetch a price for {ticker}.")
    return float(hist["Close"].iloc[-1])


def get_expirations(ticker: str) -> list[str]:
    import yfinance as yf
    return list(yf.Ticker(ticker).options)


def get_chain(ticker: str, expiration: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    import yfinance as yf
    ch = yf.Ticker(ticker).option_chain(expiration)
    cols = ["strike", "bid", "ask", "lastPrice", "impliedVolatility",
            "volume", "openInterest"]
    puts = ch.puts[[c for c in cols if c in ch.puts.columns]].copy()
    calls = ch.calls[[c for c in cols if c in ch.calls.columns]].copy()
    return puts, calls


def run_from_yfinance(
    ticker: str,
    target_days: int,
    protection_pct: float,
    shares: int,
    pricing: str = "conservative",
) -> CollarResult:
    """End-to-end convenience wrapper used by the CLI / app."""
    spot = get_spot(ticker)
    exps = get_expirations(ticker)
    if not exps:
        raise ValueError(f"No listed options found for {ticker}.")
    expiration, dte = select_expiration(exps, target_days)
    puts, calls = get_chain(ticker, expiration)
    return solve_collar(ticker, spot, puts, calls, expiration, dte,
                        protection_pct, shares, pricing)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Zero-cost put-spread collar solver")
    p.add_argument("ticker")
    p.add_argument("--shares", type=int, default=100)
    p.add_argument("--days", type=int, default=365,
                   help="target days to expiration (picks closest >= this)")
    p.add_argument("--protection", type=float, default=0.50,
                   help="downside protection fraction, e.g. 0.50")
    p.add_argument("--pricing", choices=["conservative", "mid"],
                   default="conservative")
    a = p.parse_args()
    r = run_from_yfinance(a.ticker.upper(), a.days, a.protection,
                          a.shares, a.pricing)
    print(r.summary())
