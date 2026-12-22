# Polymarket BTC 5-minute paper bot

Paper trading only: it places no real orders and holds no keys or money.
Every second it records Polymarket's order book for the current BTC 5-minute Up/Down
market and the Coinbase BTC price, runs paper strategies, settles them from Polymarket's
result, and re-tunes them every 3 hours on the last 48 hours of finished markets.

- `data/summary.json`: results by strategy (all time and last 24 hours), current settings, tuning history
- `data/trades.json`: every paper trade
- `snaps/`: the recorded order book and BTC price, one gzipped file per day (UTC)

Strategies: `fair_taker` (buys when its fair value beats the price after fees), `late_fav`
(buys the favourite late in the window), `maker_quote` (resting bids below fair value) and
`tp5_1usd` (a fixed rule: $1 a trade, sell once 5 cents up, stop for good once losses pass $5).
Each tuned strategy also runs a fixed default version for comparison.

Runs on GitHub Actions in 5h40m sessions every 6 hours (see `.github/workflows/paper.yml`).
