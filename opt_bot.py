"""Paper bot: Polymarket daily BTC/ETH "above $K on <date>" markets priced against the Deribit options smile.
PAPER ONLY: no orders, no accounts, no keys. Research: /home/claude/research/crypto/REPORT.md (Jan 1 2027).

Backtest Oct-Dec 2026: an options-implied (skew-aware) fair value beat the Polymarket mid; buying the cheap side when
fair - ask - fee >= 0.10 made +16% once the BTC direction was hedged out (positive every month, t=2.7), but roughly break-even
unhedged at realistic delay, and the sample was one big crash. So this bot reports BOTH unhedged and hedged P/L; the hedge is a
hypothetical perp position (-delta x shares, re-hedged hourly, 5bp cost) marked at the Deribit perpetual.

Each minute:
  1. Deribit public book summary (mark IVs) -> a smile per expiry (same fit as the research), interpolated in total variance to
     the market's noon-ET resolution time; fair = skew-aware digital (call spread).
  2. For every open market with 30 min-48 h left and strike within 3% of spot: Polymarket best ask/size on YES and NO.
  3. Enter when edge >= 0.10 on two consecutive checks, ask 0.05-0.70; one position per market side, $50 cost cap, $500 total open.
Settles from Polymarket's resolution (Binance BTC/USDT, ETH/USDT 1-minute close at noon ET).
Stop rule (research): after 6 weeks or 300 fills keep only if hedged ROI > +5% with t > 2 and the profit is not all in the last 2 hours.
Usage: python3 opt_bot.py MINUTES [--no-git]
"""
import os, sys, json, re, time, math, subprocess, requests
from datetime import datetime, timezone, timedelta
import zoneinfo
import numpy as np
from scipy.stats import norm
S = requests.Session(); G = 'https://gamma-api.polymarket.com'; C = 'https://clob.polymarket.com'; DB = 'https://www.deribit.com/api/v2/public'
DATA = 'data'; STATE = f'{DATA}/opt_state.json'; ET = zoneinfo.ZoneInfo('America/New_York'); YR = 365 * 86400
CFG = dict(edge=0.10, persist=55, askLo=0.05, askHi=0.70, maxDist=0.03, minLeft=1800, maxLeft=48 * 3600, cap=50.0, maxOpen=500.0, hedgeCost=0.0005, fee=0.01)
COINS = {'bitcoin': ('BTC', 'BTC-PERPETUAL'), 'ethereum': ('ETH', 'ETH-PERPETUAL')}
MON = {m: i + 1 for i, m in enumerate(['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'])}
def now(): return time.time()
def get(u, **p):
    for i in range(3):
        try:
            r = S.get(u, params=p, timeout=30)
            if r.status_code == 200: return r.json()
        except Exception: pass
        time.sleep(1 + i)
def load():
    if os.path.exists(STATE): return json.load(open(STATE))
    return dict(started=now(), cfg=CFG, markets={}, pos=[], pending={}, snaps=[], log=[])
st = load(); cfg = {**CFG, **st.get('cfg', {})}; st['cfg'] = cfg

# ---------- smile (same as research src/surface.py fit, on live mark IVs) ----------
def pexp(s):
    d = int(s[:-5]); m = MON[s[-5:-2]]; y = 2000 + int(s[-2:])
    return int(datetime(y, m, d, 8, tzinfo=timezone.utc).timestamp())
def fit(rows, T):
    K, c, iv, Sx = rows.T
    k = np.log(K / Sx); z = k / np.sqrt(T)
    m = (((c == 1) & (k > -0.01)) | ((c == 0) & (k < 0.01))) & (iv > 5) & (iv < 400)
    if m.sum() < 4: return None
    z, iv = z[m], iv[m] / 100
    if np.ptp(z) < 0.2: return (float(iv.mean()), 0.0, 0.0, float(z.min()), float(z.max()))
    deg = 2 if (m.sum() >= 8 and np.ptp(z) > 0.6) else 1
    cf = list(np.polyfit(z, iv, deg)[::-1]) + [0] * (2 - deg)
    return (float(cf[0]), float(cf[1]), float(cf[2]), float(z.min()), float(z.max()))
def smile(cur):
    r = get(f'{DB}/get_book_summary_by_currency', currency=cur, kind='option')
    if not r: return None
    t = now(); by = {}
    for x in r['result']:
        p = x['instrument_name'].split('-')
        if x.get('mark_iv') is None or not x.get('underlying_price'): continue
        E = pexp(p[1]); by.setdefault(E, []).append((float(p[2].replace('d', '.')), 1 if p[3] == 'C' else 0, x['mark_iv'], x['underlying_price']))
    out = []
    for E, rows in sorted(by.items()):
        T = (E - t) / YR
        if T <= 20 * 60 / YR or T > 0.35: continue
        f = fit(np.array(rows, float), T)
        if f: out.append((E,) + f)
    return out or None
def iv_at(e, k, t):
    E, a, b, c, zmin, zmax = e; T = max((E - t) / YR, 1e-6); z = min(max(k / math.sqrt(T), zmin), zmax)
    return max(a + b * z + c * z * z, 0.05)
def totvar(snap, k, t, ts):
    es = [e for e in snap if e[0] > t + 600]
    if not es: return None
    T = (ts - t) / YR; Ts = [(e[0] - t) / YR for e in es]
    if ts <= es[0][0]: return iv_at(es[0], k, t) ** 2 * T
    for e1, e2, T1, T2 in zip(es, es[1:], Ts, Ts[1:]):
        if ts <= e2[0]:
            w1 = iv_at(e1, k, t) ** 2 * T1; w2 = iv_at(e2, k, t) ** 2 * T2
            return w1 + (w2 - w1) * (T - T1) / (T2 - T1)
    return iv_at(es[-1], k, t) ** 2 * T
def call(F, K, w):
    sw = math.sqrt(max(w, 1e-12)); d1 = (math.log(F / K) + w / 2) / sw; return F * norm.cdf(d1) - K * norm.cdf(d1 - sw)
def digital(snap, Sx, K, t, ts):
    h = 0.004 * K; ws = [totvar(snap, math.log(x / Sx), t, ts) for x in (K - h, K + h)]
    if None in ws: return None
    return float(min(max((call(Sx, K - h, ws[0]) - call(Sx, K + h, ws[1])) / (2 * h), 0), 1))
def spot(inst):
    r = get(f'{DB}/ticker', instrument_name=inst); return r['result']['mark_price'] if r else None

# ---------- Polymarket markets ----------
def refresh():
    t = datetime.now(ET)
    for dd in range(0, 3):
        d = (t + timedelta(days=dd)).date()
        for coin in COINS:
            slug = f"{coin}-above-on-{d.strftime('%B').lower()}-{d.day}-{d.year}"
            ev = get(f'{G}/events', slug=slug)
            if not ev: continue
            for m in ev[0].get('markets', []):
                k = re.search(r'\$([\d,]+(?:\.\d+)?)', m.get('question', ''))
                if not k or m['conditionId'] in st['markets']: continue
                tok = json.loads(m['clobTokenIds'])
                ts = datetime(d.year, d.month, d.day, 12, tzinfo=ET).timestamp()
                st['markets'][m['conditionId']] = dict(coin=coin, q=m['question'], K=float(k.group(1).replace(',', '')), yes=tok[0], no=tok[1], ts=ts, slug=slug, mid=m['id'])
def best_ask(tok):
    b = get(f'{C}/book', token_id=tok)
    if not b or not b.get('asks'): return None
    a = min(b['asks'], key=lambda x: float(x['price'])); return float(a['price']), float(a['size'])
def open_cost(): return sum(p['cost'] for p in st['pos'] if p['status'] == 'open')
def delta(snap, Sx, K, t, ts, side):
    up, dn = digital(snap, Sx * 1.005, K, t, ts), digital(snap, Sx * 0.995, K, t, ts)
    if up is None or dn is None: return 0.0
    d = (up - dn) / (Sx * 0.01); return d if side == 'YES' else -d
def scan():
    t = now(); snaps = {}; spots = {}
    for coin, (cur, perp) in COINS.items():
        snaps[coin] = smile(cur); spots[coin] = spot(perp)
    seen = set()
    for cid, m in list(st['markets'].items()):
        left = m['ts'] - t; Sx = spots.get(m['coin']); sm = snaps.get(m['coin'])
        if left < -86400 * 3 and not any(p['cid'] == cid and p['status'] == 'open' for p in st['pos']): st['markets'].pop(cid); continue
        if not (cfg['minLeft'] <= left <= cfg['maxLeft']) or not Sx or not sm or abs(m['K'] / Sx - 1) > cfg['maxDist']: continue
        fair = digital(sm, Sx, m['K'], t, m['ts'])
        if fair is None: continue
        for side, tok, fv in (('YES', m['yes'], fair), ('NO', m['no'], 1 - fair)):
            a = best_ask(tok)
            if not a: continue
            ask, size = a; edge = fv - ask - cfg['fee'] * ask * (1 - ask); key = f'{cid}|{side}'
            if int(t // 600) != m.get('_lastSnap', {}).get(side):       # one logged snapshot per market side per 10 minutes
                st['snaps'].append([round(t), m['coin'], m['K'], side, round(left / 3600, 2), round(Sx, 2), round(fv, 4), ask, round(size, 1)])
                m.setdefault('_lastSnap', {})[side] = int(t // 600)
            held = any(p['cid'] == cid and p['side'] == side for p in st['pos'])
            if held or not (cfg['askLo'] <= ask <= cfg['askHi']) or edge < cfg['edge']:
                st['pending'].pop(key, None); continue
            seen.add(key)
            if key not in st['pending']: st['pending'][key] = t; continue
            if t - st['pending'][key] < cfg['persist']: continue
            room = cfg['maxOpen'] - open_cost()
            if room < 5: continue
            sh = min(size, min(cfg['cap'], room) / ask)
            if sh * ask < 2: continue
            d = delta(sm, Sx, m['K'], t, m['ts'], side); hq = -d * sh
            st['pos'].append(dict(ts=t, cid=cid, coin=m['coin'], q=m['q'], K=m['K'], side=side, resTs=m['ts'], hoursLeft=round(left / 3600, 2), fair=round(fv, 4),
                                  ask=ask, edge=round(edge, 4), shares=round(sh, 3), cost=round(sh * ask, 4), fee=round(sh * cfg['fee'] * ask * (1 - ask), 4),
                                  spot=Sx, hedgeQty=hq, hedgeLast=Sx, hedgePnl=-abs(hq) * Sx * cfg['hedgeCost'], hedgeAt=t, status='open'))
            st['pending'].pop(key, None)
            st['log'].append(dict(ts=t, text=f"BUY {side} {m['q'][:60]} {sh:.1f} @ {ask} fair {fv:.3f} edge {edge:.3f} hedge {hq:+.5f}"))
    for k in [k for k in st['pending'] if k not in seen]: st['pending'].pop(k, None)
    # hourly re-hedge and mark
    for p in st['pos']:
        if p['status'] != 'open': continue
        Sx = spots.get(p['coin']); sm = snaps.get(p['coin'])
        if not Sx: continue
        p['hedgePnl'] += p['hedgeQty'] * (Sx - p['hedgeLast']); p['hedgeLast'] = Sx
        if t - p['hedgeAt'] >= 3600 and sm and p['resTs'] - t > 600:
            nq = -delta(sm, Sx, p['K'], t, p['resTs'], p['side']) * p['shares']
            p['hedgePnl'] -= abs(nq - p['hedgeQty']) * Sx * cfg['hedgeCost']; p['hedgeQty'] = nq; p['hedgeAt'] = t
        if t >= p['resTs'] and p['hedgeQty']:
            p['hedgePnl'] -= abs(p['hedgeQty']) * Sx * cfg['hedgeCost']; p['hedgeQty'] = 0.0     # hedge closed at resolution
    st['snaps'] = st['snaps'][-6000:]
def settle():
    for p in st['pos']:
        if p['status'] != 'open' or now() < p['resTs'] + 300: continue
        m = st['markets'].get(p['cid']); mk = get(f'{G}/markets/{m["mid"]}') if m else None
        if not mk or not mk.get('closed'): continue
        pr = json.loads(mk['outcomePrices']); win = float(pr[0 if p['side'] == 'YES' else 1]) > 0.5
        p['status'] = 'won' if win else 'lost'; p['pnl'] = round((p['shares'] if win else 0) - p['cost'] - p['fee'], 4)
        p['hedgePnl'] = round(p['hedgePnl'], 4); p['hedgedPnl'] = round(p['pnl'] + p['hedgePnl'], 4); p['settledAt'] = now()
def summary():
    d = [p for p in st['pos'] if p['status'] in ('won', 'lost')]
    def agg(R):
        c = sum(p['cost'] for p in R)
        return dict(n=len(R), won=sum(p['status'] == 'won' for p in R), cost=round(c, 2), pnl=round(sum(p['pnl'] for p in R), 2),
                    hedge=round(sum(p['hedgePnl'] for p in R), 2), hedged=round(sum(p['hedgedPnl'] for p in R), 2),
                    roiUnhedged=round(sum(p['pnl'] for p in R) / c, 4) if c else None, roiHedged=round(sum(p['hedgedPnl'] for p in R) / c, 4) if c else None)
    days = {}
    for p in d:
        k = datetime.fromtimestamp(p['resTs'], ET).strftime('%Y-%m-%d'); days.setdefault(k, []).append(p['hedgedPnl'])
    dv = [sum(v) for v in days.values()]
    tstat = (np.mean(dv) / (np.std(dv, ddof=1) / math.sqrt(len(dv)))) if len(dv) > 2 and np.std(dv, ddof=1) > 0 else None
    return dict(generated=now(), started=st['started'], cfg=cfg, total=agg(d), last2h=agg([p for p in d if p['hoursLeft'] <= 2]), earlier=agg([p for p in d if p['hoursLeft'] > 2]),
                byCoin={c: agg([p for p in d if p['coin'] == c]) for c in COINS}, hedgedByDay={k: round(sum(v), 2) for k, v in sorted(days.items())},
                tHedgedByDay=None if tstat is None else round(float(tstat), 2), open=[p for p in st['pos'] if p['status'] == 'open'], openCost=round(open_cost(), 2),
                stopRule='after 6 weeks or 300 fills: keep only if hedged ROI > +5% with t > 2 and not concentrated in the last 2 hours', recent=st['pos'][-30:], log=st['log'][-30:])
def save():
    st['log'] = st['log'][-300:]; json.dump(st, open(STATE, 'w'), separators=(',', ':')); json.dump(summary(), open(f'{DATA}/opt_summary.json', 'w'), indent=1)
def git(*a): return subprocess.run(['git', *a], capture_output=True, text=True)
def checkpoint(msg):
    save(); git('add', STATE, f'{DATA}/opt_summary.json')
    if git('diff', '--cached', '--quiet').returncode == 0: return
    git('commit', '-q', '-m', msg)
    for _ in range(3):
        if git('push', '-q').returncode == 0: return
        git('pull', '-q', '--rebase', '-X', 'theirs'); time.sleep(5)
if __name__ == '__main__':
    mins = float(sys.argv[1]) if len(sys.argv) > 1 else 340; end = now() + mins * 60; commit = '--no-git' not in sys.argv
    last_ref = last_set = last_ck = 0
    while now() < end:
        t0 = now()
        try:
            if now() - last_ref > 900: refresh(); last_ref = now()
            if now() - last_set > 900: settle(); last_set = now()
            scan()
        except Exception as ex: st['log'].append(dict(ts=now(), text='error: ' + repr(ex)[:200]))
        if now() - last_ck > 1800: (checkpoint('opt checkpoint') if commit else save()); last_ck = now()
        time.sleep(max(5, 60 - (now() - t0)))
    settle(); checkpoint('opt run finished') if commit else save()
