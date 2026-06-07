"""
Zero-Cost Put-Spread Collar — Streamlit app.

Run with:
    streamlit run app.py

Specify an underlying, the number of shares, a hedge duration, and a downside
protection threshold. The app pulls the live option chain (yfinance), selects
the expiration closest to (but not less than) your duration, and solves for the
collar: buy an ATM put, sell an OTM put at the protection floor, and sell an
OTM call sized to fund the net put cost (zero-cost).
"""

import datetime as dt

import pandas as pd
import streamlit as st

import collar  # local module

st.set_page_config(page_title="Zero-Cost Collar Builder", layout="wide")

# --------------------------------------------------------------------------- #
# Cached data fetchers (so re-renders don't refetch)
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=300, show_spinner=False)
def fetch_spot(ticker):
    return collar.get_spot(ticker)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_expirations(ticker):
    return collar.get_expirations(ticker)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_chain(ticker, expiration):
    return collar.get_chain(ticker, expiration)


# --------------------------------------------------------------------------- #
# Sidebar inputs
# --------------------------------------------------------------------------- #
st.sidebar.header("Hedge specification")

ticker = st.sidebar.text_input("Underlying ticker", value="PLTR").strip().upper()
shares = st.sidebar.number_input("Shares to hedge", min_value=1,
                                 value=1000, step=100)

dur_col1, dur_col2 = st.sidebar.columns([1, 1])
dur_value = dur_col1.number_input("Duration", min_value=1, value=1, step=1)
dur_unit = dur_col2.selectbox("Unit", ["years", "months", "days"], index=0)
unit_days = {"years": 365, "months": 30, "days": 1}
target_days = int(dur_value * unit_days[dur_unit])

protection_pct = st.sidebar.slider(
    "Downside protection threshold", min_value=0.05, max_value=0.95,
    value=0.50, step=0.05,
    help="Protect the first X% of decline. The floor put is struck this far "
         "below spot. e.g. 50% -> protected from spot down to half of spot."
)

pricing = st.sidebar.radio(
    "Pricing convention",
    ["conservative", "mid"],
    index=0,
    help="Conservative = buy at the ask, sell at the bid (what you could "
         "realistically transact at). Mid = bid/ask midpoint."
)

run = st.sidebar.button("Build collar", type="primary", width="stretch")

st.sidebar.caption(
    "Data via yfinance (delayed/free). For research only — not investment "
    "advice. Verify all quotes with your broker before trading."
)

# --------------------------------------------------------------------------- #
# Main panel
# --------------------------------------------------------------------------- #
st.title("Zero-Cost Put-Spread Collar Builder")
st.markdown(
    "**Buy** an ATM put · **sell** an OTM put at your protection floor · "
    "**sell** an OTM call sized to fund the net put cost."
)

if not run:
    st.info("Set your specification in the sidebar and click **Build collar**.")
    st.stop()

try:
    with st.spinner(f"Fetching {ticker} spot & option chain…"):
        spot = fetch_spot(ticker)
        exps = fetch_expirations(ticker)
        if not exps:
            st.error(f"No listed options found for {ticker}.")
            st.stop()
        expiration, dte = collar.select_expiration(exps, target_days)
        puts, calls = fetch_chain(ticker, expiration)

    res = collar.solve_collar(
        ticker, spot, puts, calls, expiration, dte,
        protection_pct, int(shares), pricing
    )
except Exception as e:
    st.error(f"Could not build the collar: {e}")
    st.stop()

# ---- headline metrics ----------------------------------------------------- #
c1, c2, c3, c4 = st.columns(4)
c1.metric("Spot", f"${res.spot:,.2f}")
c2.metric("Expiration", res.expiration, f"{res.days_to_exp} days")
c3.metric("Contracts", f"{res.contracts}",
          f"+{res.leftover_shares} unhedged" if res.leftover_shares else "exact")
net_kind = "credit" if res.net_premium_per_share <= 0 else "debit"
c4.metric("Net premium",
          f"${abs(res.net_premium_total):,.0f} {net_kind}",
          "zero-cost ✓" if res.fully_funded else "not fully funded")

# ---- the structure -------------------------------------------------------- #
st.subheader("Recommended structure")

def fmt_money(x):
    return f"${x:,.2f}" if x is not None else "—"

legs = [
    {"Action": "BUY", "Leg": "ATM put", "Strike": res.atm_put_strike,
     "% of spot": res.atm_put_strike / res.spot,
     "Price/sh": res.atm_put_price,
     "Cash/sh": -res.atm_put_price},
    {"Action": "SELL", "Leg": f"OTM put ({res.protection_pct:.0%} floor)",
     "Strike": res.floor_put_strike,
     "% of spot": res.floor_put_strike / res.spot,
     "Price/sh": res.floor_put_strike_price,
     "Cash/sh": res.floor_put_strike_price},
]
if res.call_strike is not None:
    legs.append(
        {"Action": "SELL", "Leg": "OTM call (funding)",
         "Strike": res.call_strike,
         "% of spot": res.call_strike / res.spot,
         "Price/sh": res.call_price,
         "Cash/sh": res.call_price}
    )

legs_df = pd.DataFrame(legs)
legs_display = pd.DataFrame({
    "Action": legs_df["Action"],
    "Leg": legs_df["Leg"],
    "Strike": legs_df["Strike"].map(lambda v: f"${v:,.2f}"),
    "% of spot": legs_df["% of spot"].map(lambda v: f"{v:.0%}"),
    "Price/sh": legs_df["Price/sh"].map(lambda v: f"${v:,.2f}"),
    "Cash/sh": legs_df["Cash/sh"].map(
        lambda v: f"+${v:,.2f}" if v >= 0 else f"-${abs(v):,.2f}"),
})
st.dataframe(legs_display, width="stretch", hide_index=True)

q1, q2, q3 = st.columns(3)
q1.markdown(f"**Protected from** ${res.spot:,.2f} → ${res.floor_put_strike:,.2f}  \n"
            f"({res.floor_pct_of_spot:.0%} of spot)")
if res.call_strike is not None:
    q2.markdown(f"**Upside capped at** ${res.call_strike:,.2f}  \n"
                f"({res.upside_cap_pct:+.1%})")
q3.markdown(f"**Net put debit** ${res.net_put_debit_per_share:,.2f}/sh  \n"
            f"funded by call → **${abs(res.net_premium_per_share):,.2f}/sh {net_kind}**")

if res.notes:
    for n in res.notes:
        st.warning(n)

# ---- payoff diagram ------------------------------------------------------- #
st.subheader("Payoff at expiration")
pc = collar.payoff_curve(res)
chart_df = pc.rename(columns={
    "stock_only_pl": "Stock only",
    "hedged_pl": "Hedged (collar)",
}).set_index("price")[["Stock only", "Hedged (collar)"]]

try:
    import plotly.graph_objects as go
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=pc.price, y=pc.stock_only_pl,
                             name="Stock only", line=dict(dash="dot")))
    fig.add_trace(go.Scatter(x=pc.price, y=pc.hedged_pl,
                             name="Hedged (collar)", line=dict(width=3)))
    fig.add_hline(y=0, line_color="gray", line_width=1)
    fig.add_vline(x=res.spot, line_color="gray", line_dash="dash",
                  annotation_text="spot")
    fig.add_vline(x=res.floor_put_strike, line_color="green", line_dash="dot",
                  annotation_text="floor")
    if res.call_strike is not None:
        fig.add_vline(x=res.call_strike, line_color="red", line_dash="dot",
                      annotation_text="cap")
    fig.update_layout(xaxis_title="Underlying price at expiration",
                      yaxis_title="Position P&L ($)",
                      legend=dict(orientation="h"), height=460,
                      margin=dict(t=20))
    st.plotly_chart(fig, width="stretch")
except Exception:
    st.line_chart(chart_df)

# ---- text summary + candidates ------------------------------------------- #
with st.expander("Plain-text summary (copy/paste)"):
    st.code(res.summary())

if res.call_candidates is not None and not res.call_candidates.empty:
    with st.expander("Nearby call strikes considered for funding"):
        cc = res.call_candidates.copy()
        for col in ["strike", "bid", "ask", "sell_price"]:
            if col in cc.columns:
                cc[col] = cc[col].map(lambda v: f"${v:,.2f}")
        st.dataframe(cc, width="stretch", hide_index=True)

with st.expander("Raw option chain for selected expiration"):
    tcol1, tcol2 = st.columns(2)
    tcol1.caption("Puts")
    tcol1.dataframe(puts, width="stretch", hide_index=True, height=300)
    tcol2.caption("Calls")
    tcol2.dataframe(calls, width="stretch", hide_index=True, height=300)

st.caption(
    f"Pricing convention: {pricing} · generated "
    f"{dt.datetime.now():%Y-%m-%d %H:%M}. Free delayed data — confirm with "
    "your broker. This tool does not place trades."
)
