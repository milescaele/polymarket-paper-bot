"""Paper 'near-decided' harvester. No real orders, no money.

Idea (from wallets that buy at 90c+ when a result is nearly known): after a match has been going ~2.5 hours it is
often finished or decided, but the market can still trade at 90-97c until it resolves. The Dec 8-25 study of every closed
sports moneyline (not hand-picked wallets) found tennis markets still priced 90-95c 2.5h+ after the start won 98.3% of
the time (181 markets, about +7% per bet, both halves of the period positive) -- but that used price-history midpoints,
which may not be buyable. This bot tests it on the REAL order book: it buys only at the best ask, only the size resting
there, and holds to resolution. It also records esports and other sports for comparison.

Every 2 minutes: for open moneyline markets whose game started 2.5+ hours ago, if one side's best ask is 90-97c with
at least $20 of size at that price, paper-buy $20 of it (once per market). Settles from Gamma when the market resolves.
Usage: python3 harvest.py MINUTES [--no-git]
"""
import os, sys, json, time, re, subprocess, requests, concurrent.futures as cf
from datetime import datetime, timezone
S = requests.Session(); G = 'https://gamma-api.polymarket.com'; C = 'https://clob.polymarket.com'
DATA = 'data'; STATE = f'{DATA}/harvest_state.json'
TAGS = [  # tennis removed Dec 28: live record 6-5 at 90-94c (-$93 on $220), mostly UTR/ITF matches; the midpoint backtest did not hold at real asks
        'esports', 'nba', 'nfl', 'nhl', 'soccer', 'ncaab', 'cfb']
CFG = dict(stake=20.0, lo=0.90, hi=0.97, afterHours=2.5, maxHours=12, maxSum=1.06)
# Dec 28 lab: the backtest used midpoints, so a 90c+ ask only counts when the other side's ask agrees (ask + other ask
# <= maxSum, i.e. the bid is within ~6c). Live Dec 26-28: all 4 losses (UTR tennis) had no other ask or a sum of 1.10-1.69;
# the 30 settled bets with a coherent book went 30-0. Incoherent signals are still recorded as shadow bets (shadow=True)
# so the filter keeps being tested out of sample; shadows stay out of the main totals.
now = time.time
FILTER_TS = 1798432200  # 2026-12-28 04:30 UTC, when maxSum went live
def ts(x):
    m = re.match(r'(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)', x or '')
    return datetime.strptime(m.group(1) + ' ' + m.group(2), '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp() if m else None
st = json.load(open(STATE)) if os.path.exists(STATE) else dict(started=now(), cfg=CFG, bets=[], log=[])
cfg = {**CFG, **st.get('cfg', {})}; st['cfg'] = cfg
WATCH = {}
def refresh():
    WATCH.clear()
    for tag in TAGS:
        off = 0
        while off < 2000:
            try: r = S.get(f'{G}/events', params=dict(tag_slug=tag, active='true', closed='false', limit=100, offset=off), timeout=60).json()
            except Exception: break
            if not isinstance(r, list) or not r: break
            for e in r:
                for m in e.get('markets', []):
                    st_ = ts(m.get('gameStartTime') or '')
                    if m.get('sportsMarketType') != 'moneyline' or not st_ or m.get('closed') or not m.get('acceptingOrders', True): continue
                    try: tk = json.loads(m['clobTokenIds']); outs = json.loads(m['outcomes'])
                    except Exception: continue
                    if len(tk) != 2: continue
                    fee = (m.get('feeSchedule') or {}).get('rate', 0) if m.get('feesEnabled') else 0
                    WATCH[m['conditionId']] = dict(tag=tag, q=m['question'], slug=e['slug'], start=st_, tokens=tk, outs=outs, fee=fee)
            off += 100
            if len(r) < 100: break
    st['log'].append(dict(ts=now(), text=f'watching {len(WATCH)} moneyline markets'))
def best_ask(tok):
    try:
        b = S.get(f'{C}/book', params=dict(token_id=tok), timeout=20).json()
        a = sorted((float(x['price']), float(x['size'])) for x in b.get('asks', []))
        return a[0] if a else None
    except Exception: return None
def scan():
    held = {b['cid'] for b in st['bets']}; t = now()
    due = [(cid, m) for cid, m in WATCH.items() if cid not in held and cfg['afterHours'] * 3600 <= t - m['start'] <= cfg['maxHours'] * 3600]
    def chk(x):
        cid, m = x
        return cid, m, [best_ask(tk) for tk in m['tokens']]
    with cf.ThreadPoolExecutor(10) as ex:
        for cid, m, asks in ex.map(chk, due):
            for i, a in enumerate(asks):
                if not a: continue
                p, size = a
                if cfg['lo'] <= p <= cfg['hi'] and size * p >= cfg['stake']:
                    sh = cfg['stake'] / p; fee = round(sh * m['fee'] * p * (1 - p), 4)
                    other = asks[1 - i][0] if asks[1 - i] else None
                    b = dict(ts=t, cid=cid, tag=m['tag'], q=m['q'][:100], slug=m['slug'], side=m['outs'][i], idx=i, price=p, shares=round(sh, 3), stake=cfg['stake'],
                             fee=fee, hoursIn=round((t - m['start']) / 3600, 2), askSize=size, other=other, status='open')
                    if other is None or p + other > cfg.get('maxSum', 9): b['shadow'] = True
                    st['bets'].append(b)
                    break
def settle():
    open_ = [b for b in st['bets'] if b['status'] == 'open']
    for i in range(0, len(open_), 40):
        ch = open_[i:i + 40]
        try:
            L = S.get(f'{G}/markets', params=[('condition_ids', b['cid']) for b in ch] + [('closed', 'true'), ('limit', 100)], timeout=60).json()
        except Exception: continue
        res = {m['conditionId']: m for m in L}
        for b in ch:
            m = res.get(b['cid'])
            if not m: continue
            try: op = json.loads(m['outcomePrices'])
            except Exception: continue
            if op[b['idx']] not in ('0', '1'): continue
            won = op[b['idx']] == '1'
            b.update(status='won' if won else 'lost', settledAt=now(), pnl=round((b['shares'] if won else 0) - b['stake'] - b['fee'], 4))
def tally(bs):
    d = [b for b in bs if b['status'] in ('won', 'lost')]
    return dict(n=len(d), won=sum(b['status'] == 'won' for b in d), staked=round(sum(b['stake'] for b in d), 2), pnl=round(sum(b['pnl'] for b in d), 2),
                open=sum(b['status'] == 'open' for b in bs))
def summary():
    done = [b for b in st['bets'] if b['status'] in ('won', 'lost') and not b.get('shadow')]
    by = {}
    for b in done:
        x = by.setdefault(b['tag'], dict(n=0, won=0, staked=0.0, pnl=0.0)); x['n'] += 1; x['won'] += b['status'] == 'won'; x['staked'] += b['stake']; x['pnl'] = round(x['pnl'] + b['pnl'], 2)
    return dict(generated=now(), started=st['started'], cfg=cfg, settled=len(done), won=sum(b['status'] == 'won' for b in done),
                staked=round(sum(b['stake'] for b in done), 2), pnl=round(sum(b['pnl'] for b in done), 2), open=sum(b['status'] == 'open' and not b.get('shadow') for b in st['bets']),
                byTag=by, shadow=tally([b for b in st['bets'] if b.get('shadow')]),
                sinceFilter=tally([b for b in st['bets'] if not b.get('shadow') and b['ts'] >= FILTER_TS]), recent=st['bets'][-40:], watching=len(WATCH))
def save():
    st['log'] = st['log'][-200:]; json.dump(st, open(STATE, 'w'), separators=(',', ':')); json.dump(summary(), open(f'{DATA}/harvest_summary.json', 'w'), indent=1)
def git(*a): return subprocess.run(['git', *a], capture_output=True, text=True)
def checkpoint(msg):
    save(); git('add', STATE, f'{DATA}/harvest_summary.json')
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
            if now() - last_set > 600: settle(); last_set = now()
            scan()
        except Exception as e: st['log'].append(dict(ts=now(), text='error: ' + repr(e)[:200]))
        if now() - last_ck > 1800: (checkpoint('harvest checkpoint') if commit else save()); last_ck = now()
        time.sleep(max(10, 120 - (now() - t0)))
    settle(); checkpoint('harvest run finished') if commit else save()
