"""Paper market maker for the daily 'Bitcoin / Ethereum above ___ on <date>?' strike ladders. No real orders, no money.

Why (Dec 29 lab): on every closed daily BTC and ETH ladder Sep 29 - Dec 28 (182 event-days, 2,002 strikes, 711K real
trades from data-api v2/trades), the makers on the other side of taker trades placed 24h+ before expiry made money in
both halves (to Nov 13: +$138K, 76% of days positive; from Nov 14: +$183K, 71%), held to resolution. Within 24h of
expiry makers lost (6-24h: -$110K / +$55K; under 6h: -$67K / -$21K). That is all makers together, not one bot, so this
tests whether a small quote that joins the touch actually gets filled, and what those fills earn.

Rule: every ~90s, for each strike in a ladder whose expiry is 24h+ away, with a YES mid of 3-15c or 85-97c (mid-priced strikes dropped Jan 1: adverse selection) and a spread of 10c or
less, rest a pretend bid at the best bid and a pretend ask at the best ask (YES terms), CLIP shares each, inventory capped
at +/-MAXINV shares per strike. Under 24h to expiry it stops quoting and holds what it has to resolution.
Fills come from REAL trades only: a taker trade through our price fills us; a trade at our price fills us only after the
size that was already queued at that price when we joined has traded. Taker trades on the NO token are mapped to YES
(buying NO at q = selling YES at 1 - q). Maker rebate (20% of the 1% taker fee) is counted separately.
Usage: python3 ladder_mm.py MINUTES [--no-git]
"""
import os, sys, json, time, subprocess, requests, concurrent.futures as cf
from datetime import datetime, timezone, timedelta
S = requests.Session(); G = 'https://gamma-api.polymarket.com'; C = 'https://clob.polymarket.com'; D = 'https://data-api.polymarket.com'
DATA = 'data'; STATE = f'{DATA}/ladder_state.json'
CFG = dict(clip=50, maxInv=150, minHours=24, midLo=0.03, midHi=0.97, coreLo=0.15, coreHi=0.85, maxSpread=0.10, feeRate=0.01, rebate=0.2)
now = time.time
st = json.load(open(STATE)) if os.path.exists(STATE) else dict(started=now(), cfg=CFG, mk={}, fills=[], closed=[], log=[])
cfg = {**CFG, **st.get('cfg', {})}; st['cfg'] = cfg
MK = st['mk']   # cid -> market record (quotes, inventory, cash)

def ts(s): return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
def refresh():
    """Open ladder events for today and the next 7 days."""
    d0 = datetime.now(timezone.utc).date()
    for coin in ('bitcoin', 'ethereum'):
        for i in range(0, 8):
            d = d0 + timedelta(i); slug = f"{coin}-above-on-{d.strftime('%B').lower()}-{d.day}-{d.year}"
            try: r = S.get(f'{G}/events', params=dict(slug=slug), timeout=30).json()
            except Exception: continue
            if not r: continue
            e = r[0]
            for m in e.get('markets', []):
                if m.get('closed') or m['conditionId'] in MK: continue
                try: tk = json.loads(m['clobTokenIds'])
                except Exception: continue
                MK[m['conditionId']] = dict(ev=e['slug'], coin=coin[:3], q=m['question'], yes=tk[0], no=tk[1], end=ts(e['endDate']),
                                            yesSh=0.0, noSh=0.0, cash=0.0, rebate=0.0, quote=None, lastTrade=0, status='open')
def book(tok):
    try:
        b = S.get(f'{C}/book', params=dict(token_id=tok), timeout=20).json()
        bids = sorted(((float(x['price']), float(x['size'])) for x in b.get('bids', [])), reverse=True)
        asks = sorted((float(x['price']), float(x['size'])) for x in b.get('asks', []))
        return bids, asks
    except Exception: return None
def trades(cid, since):
    out, cur = [], None
    for _ in range(10):
        p = dict(condition=cid, limit=500)
        if cur: p['cursor'] = cur
        try: r = S.get(f'{D}/v2/trades', params=p, timeout=30).json()
        except Exception: return None
        rows = r.get('data', []) if isinstance(r, dict) else []
        out += [x for x in rows if x['timestamp'] > since]
        pg = r.get('pagination') or {}
        if not pg.get('has_more') or not rows or min(x['timestamp'] for x in rows) <= since: break
        cur = pg.get('next_cursor')
    return out
def inv(m): return m['yesSh'] - m['noSh']
def fee(p, n): return cfg['feeRate'] * p * (1 - p) * n
def do_fill(m, side, px, n, t, mid):
    if side == 'bid': m['yesSh'] += n; m['cash'] -= px * n
    else: m['noSh'] += n; m['cash'] -= (1 - px) * n          # selling YES we don't hold = buying NO at 1 - px
    k = min(m['yesSh'], m['noSh'])
    if k > 0: m['yesSh'] -= k; m['noSh'] -= k; m['cash'] += k   # a YES + NO pair is worth $1
    rb = cfg['rebate'] * fee(px, n); m['rebate'] += rb
    st['fills'].append(dict(ts=t, cid=m['cid'], coin=m['coin'], q=m['q'][:70], side=side, price=px, n=round(n, 2), mid=mid,
                            hrsLeft=round((m['end'] - t) / 3600, 1), rebate=round(rb, 4)))
def match(m, tr):
    """Fill our resting quote from real trades that happened while it rested."""
    q = m.get('quote')
    for x in sorted(tr, key=lambda x: x['timestamp']):
        m['lastTrade'] = max(m['lastTrade'], x['timestamp'])
        if not q or x['timestamp'] < q['ts']: continue
        p, n = float(x['price']), float(x['size'])
        yes = x['token_id'] == m['yes']
        # in YES terms: did a taker sell YES (hits bids) or buy YES (lifts asks), and at what YES price?
        if yes: hit_bid, yp = x['side'] == 'SELL', p
        else: hit_bid, yp = x['side'] == 'BUY', 1 - p
        sd = 'bid' if hit_bid else 'ask'
        o = q.get(sd)
        if not o or o['left'] <= 0: continue
        px = o['px']
        through = yp < px - 1e-9 if sd == 'bid' else yp > px + 1e-9
        at = abs(yp - px) < 1e-9
        if not (through or at): continue
        if at and not through:
            use = min(n, o['queue']); o['queue'] -= use; n -= use
            if n <= 0: continue
        f = min(n, o['left']); o['left'] -= f
        do_fill(m, sd, px, f, x['timestamp'], q['mid'])
def requote(m, t):
    m['quote'] = None
    if m['end'] - t < cfg['minHours'] * 3600: return
    b = book(m['yes'])
    if not b or not b[0] or not b[1]: return
    (bb, bq), (ba, aq) = b[0][0], b[1][0]; mid = (bb + ba) / 2
    if not (cfg['midLo'] <= mid <= cfg['midHi']) or ba - bb > cfg['maxSpread']: return
    # Jan 1 lab: skip mid-priced strikes (15-85c). Our own fills Dec 29-Jan 1: 1h markout -2.95c/share (Dec 29-30, 148 fills)
    # and -4.18c (Dec 31, 162 fills), resolved fills -$54.57; tail strikes -0.07c and -0.63c, resolved +$46.78. Held inventory
    # in mid strikes is kept to resolution.
    if cfg['coreLo'] < mid < cfg['coreHi']: return
    q = dict(ts=int(t), mid=round(mid, 4))
    if inv(m) + cfg['clip'] <= cfg['maxInv']: q['bid'] = dict(px=bb, left=cfg['clip'], queue=bq)
    if -inv(m) + cfg['clip'] <= cfg['maxInv']: q['ask'] = dict(px=ba, left=cfg['clip'], queue=aq)
    m['quote'] = q; m['mid'] = round(mid, 4)
def step_one(cid):
    m = MK[cid]; m['cid'] = cid; t = now()
    if m['status'] != 'open': return
    if m.get('quote'):
        tr = trades(cid, max(m['lastTrade'], int(m['quote']['ts']) - 1))
        if tr is None: return
        match(m, tr)
    if m['end'] - t >= cfg['minHours'] * 3600: requote(m, t)
    else:
        m['quote'] = None
        if abs(inv(m)) > 0 and t < m['end']:
            b = book(m['yes'])
            if b and b[0] and b[1]: m['mid'] = round((b[0][0][0] + b[1][0][0]) / 2, 4)
def step():
    ids = [c for c, m in MK.items() if m['status'] == 'open' and (m['end'] - now() >= cfg['minHours'] * 3600 or abs(inv(m)) > 0 or m.get('quote'))]
    with cf.ThreadPoolExecutor(8) as ex: list(ex.map(step_one, ids))
def settle():
    op = [c for c, m in MK.items() if m['status'] == 'open' and now() > m['end']]
    for i in range(0, len(op), 40):
        ch = op[i:i + 40]
        try: L = S.get(f'{G}/markets', params=[('condition_ids', c) for c in ch] + [('closed', 'true'), ('limit', 100)], timeout=60).json()
        except Exception: continue
        for x in L:
            m = MK.get(x['conditionId'])
            if not m: continue
            try: opx = json.loads(x['outcomePrices'])
            except Exception: continue
            if opx[0] not in ('0', '1'): continue
            r = int(opx[0] == '1'); pnl = m['cash'] + m['yesSh'] * r + m['noSh'] * (1 - r)
            nf = sum(1 for f in st['fills'] if f['cid'] == x['conditionId'])
            m.update(status='closed', res=r, pnl=round(pnl, 2), quote=None)
            if nf: st['closed'].append(dict(ts=now(), cid=x['conditionId'], coin=m['coin'], ev=m['ev'], q=m['q'][:70], res=r, fills=nf, pnl=round(pnl, 2), rebate=round(m['rebate'], 3)))
    # drop closed markets with no fills from the state to keep it small
    for c in [c for c, m in MK.items() if m['status'] == 'closed' and not any(z['cid'] == c for z in st['closed'])]: MK.pop(c)
def markouts():
    """1-hour markout per fill: mid an hour later minus fill price (bids) or fill price minus mid (asks)."""
    for f in st['fills']:
        if 'mo1h' in f or now() - f['ts'] < 3600: continue
        m = MK.get(f['cid'])
        if not m or 'mid' not in m: continue
        if now() - f['ts'] > 3 * 3600: f['mo1h'] = None; continue   # missed the window
        f['mo1h'] = round((m['mid'] - f['price']) if f['side'] == 'bid' else (f['price'] - m['mid']), 4)
def summary():
    real = sum(c['pnl'] for c in st['closed']); rb = sum(m['rebate'] for m in MK.values())
    mtm = sum(m['cash'] + m['yesSh'] * m.get('mid', 0.5) + m['noSh'] * (1 - m.get('mid', 0.5)) for m in MK.values() if m['status'] == 'open')
    mo = [f['mo1h'] for f in st['fills'] if f.get('mo1h') is not None]
    by = {}
    for c in st['closed']:
        x = by.setdefault(c['coin'], dict(markets=0, fills=0, pnl=0.0)); x['markets'] += 1; x['fills'] += c['fills']; x['pnl'] = round(x['pnl'] + c['pnl'], 2)
    days = (now() - st['started']) / 86400
    return dict(generated=now(), started=st['started'], days=round(days, 3), cfg=cfg, quoting=sum(1 for m in MK.values() if m.get('quote')),
                fills=len(st['fills']), sharesFilled=round(sum(f['n'] for f in st['fills']), 1), realised=round(real, 2), unrealised=round(mtm, 2),
                rebates=round(rb, 2), total=round(real + mtm + rb, 2), markout1h=dict(n=len(mo), avg=round(sum(mo) / len(mo), 4) if mo else None),
                byCoin=by, openInventory=round(sum(abs(inv(m)) for m in MK.values() if m['status'] == 'open'), 1),
                recentFills=st['fills'][-30:], closed=st['closed'][-30:],
                note='Paper only. Fills from real trades through our price, or at our price after the queue ahead of us traded.')
def save():
    st['log'] = st['log'][-200:]; st['fills'] = st['fills'][-20000:]
    json.dump(st, open(STATE, 'w'), separators=(',', ':')); json.dump(summary(), open(f'{DATA}/ladder_summary.json', 'w'), indent=1)
def git(*a): return subprocess.run(['git', *a], capture_output=True, text=True)
def checkpoint(msg):
    save(); git('add', STATE, f'{DATA}/ladder_summary.json')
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
            if now() - last_ref > 1800: refresh(); last_ref = now()
            if now() - last_set > 600: settle(); last_set = now()
            step(); markouts()
        except Exception as e: st['log'].append(dict(ts=now(), text='error: ' + repr(e)[:200]))
        if now() - last_ck > 1800: (checkpoint('ladder checkpoint') if commit else save()); last_ck = now()
        time.sleep(max(10, 90 - (now() - t0)))
    settle(); checkpoint('ladder run finished') if commit else save()
