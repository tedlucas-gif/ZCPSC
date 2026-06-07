# Zero-Cost Put-Spread Collar Builder

An automated hedging tool. Specify an underlying stock, a number of shares, a
hedge duration, and a downside-protection threshold; the app pulls the live
option chain, picks the right expiration, and solves for a zero-cost
put-spread collar.

## The strategy

For each 100 shares you hold, the collar uses three option legs:

| Leg | Action | Strike | Purpose |
|-----|--------|--------|---------|
| 1 | **Buy** put | At-the-money (≈ spot) | Buys downside protection |
| 2 | **Sell** put | `spot × (1 − protection%)` | Caps protection depth, cheapens the hedge |
| 3 | **Sell** call | The OTM strike that funds legs 1–2 | Sells upside to pay for the puts → net ≈ $0 |

**Example:** 1,000 shares of PLTR, 1-year duration, 50% downside protection →
buy the ~1yr ATM put, sell the 1yr put struck 50% below spot (protection runs
from spot down to half of spot), and sell the OTM call whose premium covers the
net cost of that put spread.

How the legs are chosen:
- **Expiration:** the earliest listed expiry that is **≥** your duration
  (e.g. "closest to 1 year but not less"). If none is long enough, the
  longest-dated expiry is used.
- **ATM put:** the listed strike nearest to spot.
- **Floor put:** the listed strike nearest to `spot × (1 − protection%)`.
- **Funding call:** among OTM calls whose sale premium ≥ the net put debit,
  the **highest** strike (gives up the least upside while still fully funding).
  If no call fully funds it, the richest call is chosen and the residual net
  debit is reported.

## Pricing

The default **conservative** convention reflects realistically executable
prices: you **pay the ask** when buying and **receive the bid** when selling.
A **mid** convention (bid/ask midpoint) is also available.

## Install & run

```bash
pip install -r requirements.txt
streamlit run app.py
```

A browser tab opens with input fields in the sidebar. Set the ticker, shares,
duration, and protection threshold, then click **Build collar**.

### Command line (optional)

The solver also runs standalone:

```bash
python collar.py PLTR --shares 1000 --days 365 --protection 0.50
```

## Files

- `app.py` — Streamlit UI (inputs, structure table, payoff chart, raw chain).
- `collar.py` — core logic: expiration selection, leg selection, zero-cost
  solve, payoff curve, and the yfinance data provider. Importable and tested.
- `requirements.txt` — dependencies.

## Notes & caveats

- **Data:** yfinance is free and delayed, and bid/ask can be missing or stale,
  especially on far-dated or illiquid strikes. The solver falls back to
  last-traded price when a quote is missing and flags it. **Always confirm
  quotes with your broker before trading.**
- This tool **computes and displays** a recommended structure. It does **not**
  place or route any orders.
- Not investment advice. For research and educational use only.
