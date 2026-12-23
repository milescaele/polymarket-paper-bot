"""Paper-trading bot for Polymarket BTC 5-minute Up/Down markets. No real orders, no keys.
Every second it records the order book and the BTC price, runs several paper strategies,
settles them from Polymarket's resolution, and every few hours re-tunes each strategy on
the recent recorded data (walk-forward: tuned only on markets that have already ended)."""
import os, time, json, math, threading, gzip, csv, random, traceback
from collections import deque, defaultdict
import requests, numpy as np
import subprocess, sys

DATA = 'data'
os.makedirs(DATA, exist_ok=True)
G, C = 'https://gamma-api.polymarket.com', 'https://clob.polymarket.com'
S = requests.Session(); S.headers['User-Agent'] = 'paper-research-bot'
FEE = 0.07          # Polymarket crypto taker fee rate: fee = shares * 0.07 * p * (1 - p); makers pay none
STAKE = 10.0        # paper dollars per trade
ACTIVE = {'late_fav'}   # only the strategy that made money in the first run (Dec 22-23); the others are switched off
RESET_AT = 1798020600   # 2026-12-23 10:10 UTC: profit/loss restarted from here; earlier trades are kept in data/archive_trades.json
START = time.time()
lock = threading.RLock()
state = dict(errors=0, last_error='', loops=0, last_snap=None)

def fee(p, r=None): return (FEE if r is None else r) * p * (1 - p)
def Phi(x): return 0.5 * (1 + math.erf(x / math.sqrt(2)))
def logit(p): p = min(max(p, 1e-4), 1 - 1e-4); return math.log(p / (1 - p))
def sig(x): return 1 / (1 + math.exp(-x))

# ---------------- market data ----------------
markets = {}   # t0 -> dict(tokens, outcome)
def market(t0):
    m = markets.get(t0)
    if m and m.get('tokens'): return m
    try:
        e = S.get(G + '/events', params={'slug': f'btc-updown-5m-{t0}'}, timeout=10).json()
        if e:
            mk = e[0]['markets'][0]; fs = mk.get('feeSchedule') or {}
            m = dict(tokens=json.loads(mk['clobTokenIds']), outcome=None, cid=mk['conditionId'], fr=float(fs.get('rate', FEE)) if fs.get('exponent', 1) == 1 else FEE)
            markets[t0] = m; return m
    except Exception as ex: note(ex)
    return None
def outcome(t0):
    m = markets.get(t0)
    if m is None or m.get('outcome') is not None: return m and m.get('outcome')
    try:
        e = S.get(G + '/events', params={'slug': f'btc-updown-5m-{t0}'}, timeout=10).json()
        mk = e[0]['markets'][0]
        if mk.get('closed'):
            op = json.loads(mk['outcomePrices'])
            if op[0] in ('1', '0'): m['outcome'] = int(op[0] == '1'); save_outcomes()
    except Exception as ex: note(ex)
    return m.get('outcome')
def save_outcomes():
    json.dump({str(k): v['outcome'] for k, v in markets.items() if v.get('outcome') is not None}, open(f'{DATA}/outcomes.json', 'w'))
def load_outcomes():
    try:
        for k, v in json.load(open(f'{DATA}/outcomes.json')).items(): markets.setdefault(int(k), dict(tokens=None, outcome=v))['outcome'] = v
    except Exception: pass
def note(ex):
    state['errors'] += 1; state['last_error'] = f'{time.strftime("%H:%M:%S")} {type(ex).__name__}: {str(ex)[:200]}'

def books(tokens):
    r = S.post(C + '/books', json=[{'token_id': t} for t in tokens], timeout=5).json()
    by = {b['asset_id']: b for b in r}; out = []
    for t in tokens:
        b = by.get(t, {}); bids = sorted(((float(x['price']), float(x['size'])) for x in b.get('bids', [])), reverse=True)
        asks = sorted((float(x['price']), float(x['size'])) for x in b.get('asks', []))
        out.append((bids[0] if bids else (0.0, 0.0), asks[0] if asks else (1.0, 0.0)))
    return out
def btc():
    j = S.get('https://api.exchange.coinbase.com/products/BTC-USD/ticker', timeout=5).json()
    return (float(j['bid']) + float(j['ask'])) / 2

# ---------------- rolling BTC samples & fair value ----------------
px = deque(maxlen=4000)    # (ts, price)
def twap(a, b):
    v = [p for t, p in px if a <= t < b]; return (sum(v) / len(v), len(v)) if v else (None, 0)
def vol():
    v = list(px)[-1800:]
    if len(v) < 300: return None
    p = np.array([x[1] for x in v[::5]]); r = np.diff(np.log(p))
    return float(r.std() / math.sqrt(5)) if len(r) > 10 else None
def fair(t0, tau, s, s0, sg, P):
    """P(final 60s TWAP >= opening 60s TWAP), from Coinbase as a stand-in for Chainlink."""
    k = P['volk']
    if tau < 240: mean, sd = s, s * sg * k * math.sqrt(240 - tau + 20)
    else:
        kn, n = twap(t0 + 240, t0 + tau + 1); nf = max(60 - n, 0)
        if kn is None: return None
        mean = (kn * n + s * nf) / 60; sd = s * sg * k * math.sqrt(max(nf, 1) ** 3 / 3) / 60
    return Phi((mean - s0) / max(sd, 1e-9))

# ---------------- strategies ----------------
DEFAULTS = {
    'fair_taker':  dict(thr=0.04, tmin=20, tmax=285, w_model=0.5, w_mkt=0.5, volk=1.0),
    'late_fav':    dict(lo=0.95, hi=0.98, tmin=180, tmax=270),
    'maker_quote': dict(edge=0.02, tmin=10, tmax=240, volk=1.0, w_model=0.5, w_mkt=0.5),
    # the user's rule: $1 a trade, sell once 5 cents up, stop for good once losses pass $5 (entry signal = fair_taker's)
    'maker_fav':   dict(lo=0.9, hi=0.98, tmin=240, tmax=290, off=0.0),
    'tp5_1usd':    dict(thr=0.04, tmin=20, tmax=240, w_model=0.5, w_mkt=0.5, volk=1.0, stake=1.0, tp=0.05, stop=-5.0),
}
GRID = {
    'fair_taker':  dict(thr=[0.02, 0.04, 0.06, 0.1], tmin=[20, 120, 200], tmax=[240, 285], w_model=[0.3, 0.6, 1.0], w_mkt=[0.4, 0.7, 1.0], volk=[0.8, 1.0, 1.3]),
    'late_fav':    dict(lo=[0.85, 0.9, 0.95], hi=[0.95, 0.98, 0.99], tmin=[120, 180, 240], tmax=[240, 270, 290]),
    'maker_fav':   dict(lo=[0.8, 0.9, 0.95], hi=[0.95, 0.98, 0.99], tmin=[120, 180, 240], tmax=[240, 270, 290], off=[0.0, 0.01, 0.02]),
    'maker_quote': dict(edge=[0.01, 0.02, 0.03, 0.05], tmin=[10, 60], tmax=[180, 240, 270], volk=[0.8, 1.0, 1.3], w_model=[0.3, 0.6, 1.0], w_mkt=[0.4, 0.7, 1.0]),
}
def qhat(q0, mid, P):
    return sig(P['w_model'] * logit(q0) + P['w_mkt'] * logit(mid))

class Book:
    """Paper positions for one strategy variant ('tuned' or 'default')."""
    def __init__(self, name, variant, P):
        self.name, self.variant, self.P = name, variant, dict(P)
        self.done = set(); self.quotes = {}   # (t0, side) -> price
        self.pos = {}; self.realised = 0.0; self.halted = False
    def step(self, snap, outbox):
        t0, tau = snap['t0'], snap['tau']; P = self.P
        if P.get('paused'): return
        ub, ua, db, da = snap['ub'], snap['ua'], snap['db'], snap['da']; fr = snap.get('fr', FEE); self.fr = fr
        if self.name == 'tp5_1usd':
            for t0p, t in list(self.pos.items()):      # take profit: sell at the bid once it is 5c above the entry price
                bid = ub if t['side'] == 'Up' else db
                if t0p == t0 and bid >= t['price'] + P['tp'] - 1e-9:
                    sf = t['shares'] * fee(bid, fr); t.update(exit=bid, exit_tau=tau, pnl=round(t['shares'] * bid - P['stake'] - t['fee'] - sf, 4), outcome='sold')
                    t['fee'] = round(t['fee'] + sf, 4); self.realised += t['pnl']; del self.pos[t0p]
            if self.halted or self.realised <= P['stop']: self.halted = True; return
        if self.name == 'maker_fav':
            k = (t0, 'f'); qp = self.quotes.get(k)
            if qp is not None:
                side, price = qp; ask = ua if side == 1 else da
                if ask <= price - 1e-9:
                    del self.quotes[k]; self.done.add((t0, 'x')); outbox.append(self.trade(snap, side, price, taker=False)); return
            if (t0, 'x') in self.done: return
            if P['tmin'] <= tau <= P['tmax']:
                side, bid = (1, ub) if ub >= db else (0, db); price = round(bid - P['off'], 2)
                if P['lo'] <= price < P['hi']: self.quotes[k] = (side, price)
                else: self.quotes.pop(k, None)
            else: self.quotes.pop(k, None)
            return
        if self.name == 'late_fav':
            if not (P['tmin'] <= tau <= P['tmax']): return
            for side, ask in ((1, ua), (0, da)):
                if P['lo'] <= ask < P['hi'] and (t0, 'x') not in self.done:
                    self.done.add((t0, 'x')); outbox.append(self.trade(snap, side, ask, taker=True))
            return
        if snap.get('q0') is None: return
        mid = (ub + ua) / 2
        if not (0.02 < mid < 0.98): return
        q0 = snap['q0'] if P.get('volk', 1.0) == 1.0 else snap['qk'].get(P['volk'], snap['q0'])
        q = qhat(q0, mid, P)
        if self.name in ('fair_taker', 'tp5_1usd'):
            if not (P['tmin'] <= tau <= P['tmax']) or (t0, 'x') in self.done: return
            eu = q - ua - fee(ua, fr); ed = (1 - q) - da - fee(da, fr)
            if max(eu, ed) > P['thr']:
                side, ask = (1, ua) if eu >= ed else (0, da)
                self.done.add((t0, 'x')); t = self.trade(snap, side, ask, taker=True); outbox.append(t)
                if self.name == 'tp5_1usd': self.pos[t0] = t
        elif self.name == 'maker_quote':
            # fills: a resting paper bid is filled only once the best ask drops to or below it (price traded through)
            for side, ask in ((1, ua), (0, da)):
                k = (t0, side); qp = self.quotes.get(k)
                if qp is not None and ask <= qp - 1e-9:
                    del self.quotes[k]; self.done.add(k); outbox.append(self.trade(snap, side, qp, taker=False))
            if P['tmin'] <= tau <= P['tmax']:
                for side, fv, bid in ((1, q, ub), (0, 1 - q, db)):
                    k = (t0, side)
                    if k in self.done: continue
                    price = math.floor((fv - P['edge']) * 100) / 100
                    self.quotes[k] = min(price, bid) if price > 0.01 else None
                    if self.quotes[k] is None: del self.quotes[k]
            else:
                for k in [k for k in self.quotes if k[0] == t0]: del self.quotes[k]
    def trade(self, snap, side, price, taker):
        price = min(max(price, 0.01), 0.99); stake = self.P.get('stake', STAKE); sh = stake / price
        return dict(id=f"{self.name}-{self.variant}-{snap['t0']}-{side}-{snap['tau']}", strat=self.name, variant=self.variant, t0=snap['t0'], tau=snap['tau'],
                    side='Up' if side == 1 else 'Down', price=round(price, 4), shares=round(sh, 4), fee=round(sh * fee(price, getattr(self, 'fr', FEE)) if taker else 0.0, 4),
                    taker=taker, params=dict(self.P), ts=snap['ts'], outcome=None, pnl=None, stake=stake)

books_live = {}
def make_books(tuned):
    for n, d in DEFAULTS.items():
        if n not in ACTIVE: continue
        if n == 'tp5_1usd': books_live[(n, 'rule')] = Book(n, 'rule', d); continue
        books_live[(n, 'default')] = Book(n, 'default', d)
        books_live[(n, 'tuned')] = Book(n, 'tuned', tuned.get(n, d))
trades, tune_log = [], []
def load_state():
    global trades, tune_log
    try: trades = json.load(open(f'{DATA}/trades.json'))
    except Exception: trades = []
    try: tune_log = json.load(open(f'{DATA}/tune_log.json'))
    except Exception: tune_log = []
    old = [t for t in trades if t['ts'] < RESET_AT]
    if old:                                   # one-off reset: move the earlier record to the archive
        try: arch = json.load(open(f'{DATA}/archive_trades.json'))
        except Exception: arch = []
        json.dump(arch + old, open(f'{DATA}/archive_trades.json', 'w')); trades = [t for t in trades if t['ts'] >= RESET_AT]; save_trades()
    tuned = tune_log[-1]['params'] if tune_log else {}
    make_books(tuned)
def save_trades():
    json.dump(trades, open(f'{DATA}/trades.json.tmp', 'w')); os.replace(f'{DATA}/trades.json.tmp', f'{DATA}/trades.json')

# ---------------- snapshots log ----------------
COLS = ['ts', 't0', 'tau', 'btc', 's0', 'sig', 'ub', 'ubs', 'ua', 'uas', 'db', 'dbs', 'da', 'das']
def snap_file(ts): return f'{DATA}/snaps-{time.strftime("%Y%m%d", time.gmtime(ts))}.csv'
def write_snap(row):
    fn = snap_file(row['ts']); new = not os.path.exists(fn)
    with open(fn, 'a', newline='') as f:
        w = csv.writer(f)
        if new: w.writerow(COLS)
        w.writerow([row.get(c) if not isinstance(row.get(c), float) else round(row[c], 6) for c in COLS])

# ---------------- main loop ----------------
def loop():
    nxt = time.time()
    while True:
        nxt += 1.0; time.sleep(max(0, nxt - time.time())); nxt = max(nxt, time.time())
        try: tick()
        except Exception as ex: note(ex); traceback.print_exc()
def tick():
    ts = time.time(); t0 = int(ts) // 300 * 300; tau = int(ts) - t0
    s = btc(); px.append((ts, s))
    m = market(t0)
    if not m or not m.get('tokens'): return
    (ubid, uask), (dbid, dask) = books(m['tokens'])
    s0, n0 = twap(t0 - 60, t0); sg = vol()
    snap = dict(fr=m.get('fr', FEE), ts=round(ts, 2), t0=t0, tau=tau, btc=s, s0=s0, sig=sg, ub=ubid[0], ubs=ubid[1], ua=uask[0], uas=uask[1], db=dbid[0], dbs=dbid[1], da=dask[0], das=dask[1])
    write_snap(snap)
    if s0 is not None and n0 >= 40 and sg:
        snap['q0'] = fair(t0, tau, s, s0, sg, dict(volk=1.0))
        snap['qk'] = {k: fair(t0, tau, s, s0, sg, dict(volk=k)) for k in (0.8, 1.3)}
    out = []
    with lock:
        for b in books_live.values(): b.step(snap, out)
        if out: trades.extend(out); save_trades()
        state['loops'] += 1; state['last_snap'] = {k: v for k, v in snap.items() if k != 'qk'}
    if tau == 30: settle()

def settle():
    with lock: open_t0 = sorted({t['t0'] for t in trades if t['outcome'] is None and t['t0'] + 300 < time.time() - 20})
    for t0 in open_t0[-30:]:
        if t0 not in markets: market(t0)
        o = outcome(t0)
        if o is None: continue
        with lock:
            for t in trades:
                if t['t0'] == t0 and t['outcome'] is None:
                    win = (t['side'] == 'Up') == (o == 1); t['outcome'] = 'Up' if o == 1 else 'Down'
                    t['pnl'] = round(t['shares'] * (1 if win else 0) - t.get('stake', STAKE) - t['fee'], 4)
                    b = books_live.get((t['strat'], t['variant']))
                    if b and b.name == 'tp5_1usd': b.pos.pop(t0, None); b.realised += t['pnl']   # (rule switched off)
            save_trades()

# ---------------- auto-tuning (walk-forward on recorded snapshots) ----------------
def load_snaps(hours):
    import pandas as pd
    fs = sorted(f for f in os.listdir(DATA) if f.startswith('snaps-'))[-4:]
    if not fs: return None
    D = pd.concat([pd.read_csv(f'{DATA}/{f}') for f in fs], ignore_index=True)
    return D[D.ts >= time.time() - hours * 3600]
def replay(D, name, P):
    """Replay a strategy over recorded snapshots of finished markets; returns (n, pnl, stake)."""
    b = Book(name, 'replay', P); out = []
    for t0, g in D.groupby('t0'):
        o = markets.get(int(t0), {}).get('outcome')
        if o is None: continue
        hist = g.sort_values('ts')
        for r in hist.itertuples(index=False):
            snap = dict(ts=r.ts, t0=int(t0), tau=int(r.tau), ub=r.ub, ua=r.ua, db=r.db, da=r.da, fr=markets.get(int(t0), {}).get('fr', FEE))
            if r.q0 == r.q0:
                snap['q0'] = r.q0; snap['qk'] = {0.8: r.q08, 1.3: r.q13}
            before = len(out); b.step(snap, out)
            for t in out[before:]: t['outcome'] = o
    pnl = sum(t['shares'] * (1 if ((t['side'] == 'Up') == (t['outcome'] == 1)) else 0) - STAKE - t['fee'] for t in out)
    return len(out), pnl, STAKE * len(out)
def add_fair_cols(D):
    """Recompute model fair values for recorded snapshots (same formula as live)."""
    import pandas as pd
    q0, q08, q13 = [], [], []
    for t0, g in D.groupby('t0', sort=False):
        pxs = g[['ts', 'btc']].values
        for r in g.itertuples(index=False):
            if not (r.s0 == r.s0 and r.sig == r.sig and r.sig > 0): q0.append(np.nan); q08.append(np.nan); q13.append(np.nan); continue
            vals = []
            for k in (1.0, 0.8, 1.3):
                if r.tau < 240: mean, sd = r.btc, r.btc * r.sig * k * math.sqrt(240 - r.tau + 20)
                else:
                    seg = pxs[(pxs[:, 0] >= t0 + 240) & (pxs[:, 0] <= r.ts)][:, 1]; n = len(seg); nf = max(60 - n, 0)
                    mean = ((seg.sum() if n else 0) + r.btc * nf) / 60 if n else r.btc
                    sd = r.btc * r.sig * k * math.sqrt(max(nf, 1) ** 3 / 3) / 60
                vals.append(Phi((mean - r.s0) / max(sd, 1e-9)))
            q0.append(vals[0]); q08.append(vals[1]); q13.append(vals[2])
    D = D.copy(); D['q0'], D['q08'], D['q13'] = q0, q08, q13
    return D
def combos(grid, n=40, seed=0):
    import itertools
    keys = list(grid); allc = list(itertools.product(*grid.values())); random.Random(seed).shuffle(allc)
    return [dict(zip(keys, c)) for c in allc[:n]]
def tune():
    D = load_snaps(48)
    if D is None or D.t0.nunique() < 60: return None
    for t0 in D.t0.unique():
        if markets.get(int(t0), {}).get('outcome') is None and t0 + 300 < time.time() - 60: market(int(t0)); outcome(int(t0))
    D = add_fair_cols(D.reindex(columns=COLS).dropna(subset=['ub', 'ua']))
    best = {}; report = {}
    T0 = np.sort(D.t0.unique()); cut = T0[int(len(T0) * 2 / 3)]
    fit, val = D[D.t0 < cut], D[D.t0 >= cut]
    score = lambda n, pnl, st: pnl / (st + 20 * STAKE)          # shrinks small samples toward zero
    for name, grid in GRID.items():
        if name not in ACTIVE: continue
        scored = []
        for P in [DEFAULTS[name]] + combos(grid, 40):
            P = {**DEFAULTS[name], **P}; n, pnl, st = replay(fit, name, P)
            if n: scored.append((score(n, pnl, st), P))
        if not scored: continue
        scored.sort(key=lambda x: -x[0]); top = [P for _, P in scored[:3]]
        dv = replay(val, name, DEFAULTS[name]); dscore = score(*dv) if dv[0] else 0.0
        vals = [(score(*replay(val, name, P)), P) for P in top]
        vals.sort(key=lambda x: -x[0]); vs, P = vals[0]
        if vs <= max(dscore, 0.0):                                 # no setting beat the default (and zero) on unseen markets
            P = {**DEFAULTS[name], 'paused': dscore <= 0}
        best[name] = P
        report[name] = dict(fit_best=round(scored[0][0], 4), val_best=round(vs, 4), val_default=round(dscore, 4), adopted=P)
    entry = dict(ts=time.time(), markets=int(D.t0.nunique()), params=best, report=report, outcomes={str(k): v['outcome'] for k, v in markets.items() if v.get('outcome') is not None})
    return entry
def apply_tune(entry):
    if not entry: return None
    for k, v in entry.pop('outcomes', {}).items(): markets.setdefault(int(k), dict(tokens=None, outcome=v))['outcome'] = v
    best = entry['params']
    with lock:
        tune_log.append(entry); json.dump(tune_log, open(f'{DATA}/tune_log.json', 'w'))
        for name, P in best.items(): books_live[(name, 'tuned')].P = dict(P)
    return entry
def tuner():
    time.sleep(600)
    while True:
        try:
            # tune in a separate process so the 1-second recording loop isn't slowed down
            import multiprocessing as mp
            with mp.get_context('fork').Pool(1) as pool: apply_tune(pool.apply(tune))
        except Exception as ex: note(ex); traceback.print_exc()
        time.sleep(3 * 3600)
def keepalive():
    host = os.environ.get('SPACE_HOST')
    while host:
        time.sleep(4 * 3600)
        try: S.get(f'https://{host}/api/health', timeout=20)
        except Exception: pass

def summarise(ts_from=0):
    out = defaultdict(lambda: dict(trades=0, settled=0, wins=0, pnl=0.0, staked=0.0, fees=0.0))
    with lock: T = [t for t in trades if t['ts'] >= ts_from]
    for t in T:
        o = out[f"{t['strat']}|{t['variant']}"]; o['trades'] += 1
        if t['pnl'] is not None:
            o['settled'] += 1; o['wins'] += int(t['pnl'] > 0); o['pnl'] += t['pnl']; o['staked'] += t.get('stake', STAKE); o['fees'] += t['fee']
    for o in out.values():
        o['roi'] = round(o['pnl'] / o['staked'], 4) if o['staked'] else None; o['hit'] = round(o['wins'] / o['settled'], 4) if o['settled'] else None
        o['pnl'] = round(o['pnl'], 2); o['fees'] = round(o['fees'], 2)
    return dict(out)

def summary():
    with lock:
        params = {f'{k[0]}|{k[1]}': b.P for k, b in books_live.items()}
        rule = None
    return dict(generated=time.time(), stake=STAKE, resetAt=RESET_AT, active=sorted(ACTIVE), all=summarise(0), last24h=summarise(time.time() - 86400), params=params, rule=rule,
                tunes=[dict(ts=e['ts'], markets=e['markets'], report=e['report']) for e in tune_log[-20:]],
                health=dict(run_started=START, loops=state['loops'], errors=state['errors'], last_error=state['last_error']))

# ---------------- GitHub Actions runner ----------------
def git(*a): return subprocess.run(['git', *a], capture_output=True, text=True)
def checkpoint(msg):
    """Save state into the repo: trades, tuning log, outcomes, summary, and gzipped snapshot files."""
    with lock:
        save_trades(); save_outcomes()
        json.dump(summary(), open(f'{DATA}/summary.json', 'w'), indent=1)
    os.makedirs('snaps', exist_ok=True)
    for f in os.listdir(DATA):
        if f.startswith('snaps-') and f.endswith('.csv'):
            with open(f'{DATA}/{f}', 'rb') as a, gzip.open(f'snaps/{f}.gz', 'wb') as b: b.write(a.read())
    git('add', '-A', DATA, 'snaps')
    if git('diff', '--cached', '--quiet').returncode == 0: return
    git('commit', '-q', '-m', msg)
    for i in range(3):
        if git('push', '-q').returncode == 0: return
        git('pull', '-q', '--rebase', '-X', 'ours'); time.sleep(5)
def restore():
    """Unpack the last two days of snapshots so tuning has data after a restart."""
    if not os.path.isdir('snaps'): return
    for f in sorted(os.listdir('snaps'))[-2:]:
        out = f'{DATA}/{f[:-3]}'
        if not os.path.exists(out):
            with gzip.open(f'snaps/{f}', 'rb') as a, open(out, 'wb') as b: b.write(a.read())
if __name__ == '__main__':
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 340
    restore(); load_outcomes(); load_state()
    threading.Thread(target=loop, daemon=True).start(); threading.Thread(target=tuner, daemon=True).start()
    end = time.time() + minutes * 60; last = time.time()
    while time.time() < end:
        time.sleep(30)
        if time.time() - last > 1800: checkpoint('paper bot checkpoint'); last = time.time()
    settle(); checkpoint('paper bot run finished')
