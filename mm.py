"""Paper market maker for Polymarket liquidity rewards. No real orders, no money.

Every minute, for a basket of reward-paying markets, it pretends to rest a bid on YES and a bid on NO (= an ask on YES)
around the midpoint, never better than the current best prices (so it sits behind the queue), and:
  * earns its share of the market's daily reward pool, scored with Polymarket's formula
    score = ((v - s) / v)^2 * size  (s = cents from midpoint, v = max spread), two-sided Q = max(min(Qb, Qa), max(Qb, Qa)/3)
    inside 10-90c, both sides required outside; share = ourQ / (ourQ + everyone else's Q in the book that minute);
  * gets filled (pessimistically, in full) whenever the book trades through its price: best ask <= our bid, or best bid >= our ask;
  * holds what it bought, marks it at the midpoint, merges YES+NO pairs into $1, and settles anything left at resolution.
Market selection (hourly): end date 4+ days away, midpoint 15-85c, spread within the reward band, min size <= 200,
best expected reward per dollar of capital. Inventory is capped at one clip per side; it stops quoting a market
3 days before its end date.
Shadow variant B (added Dec 24 by the strategy lab): on the same books every minute, a second paper quoter rests its quotes
at dfracB of the max spread with its own inventory, fills and reward share. It never affects A. Finished runs are kept in B_runs.
Run 1 (Dec 24-25, dfracB 0.7, wider): same fills as A (they are jump fills), ~3.5x less reward, so wider lost. Answer: no.
Run 2 (from Dec 25, dfracB 0.3, tighter): do tighter quotes earn more reward than the extra fills they take cost?
cls (from Dec 25): A's rewards, fills and 1h markouts split into 'data' markets (outcome set by a public running statistic:
Ornn rental indexes, Netflix/Billboard charts, box office) v 'other', to test the pre-registered idea that 'data' markets lose on fills.
byMarket keeps rewards, fills and closed P/L per market for every market ever quoted (A only), so rotated-out markets stay counted.
From Dec 31 byMarket[cid]['byDay'] also keeps A's reward per UTC day. Pre-registered test (Dec 31 lab): geopolitics markets
(ceasefire/war/capture/strike/country names) had 1h fill markouts of -$216 over 60 fills Dec 26-31 v about $188 of reward ever earned;
exclude them only if, on days from Jan 1 on, their reward minus fill markout is negative and below the other markets' per market-day.
Usage: python3 mm.py MINUTES
"""
import os, sys, json, time, math, subprocess, requests, datetime as dt, concurrent.futures as cf
S = requests.Session(); C = 'https://clob.polymarket.com'; G = 'https://gamma-api.polymarket.com'
DATA = 'data'; STATE = f'{DATA}/mm_state.json'
CFG = dict(markets=15, clip=100, dfrac=0.5, dfracB=0.7, minDays=4, stopDays=3, minRate=20, maxMinSize=200, bankroll=5000.0)
now = time.time
import re
DATA_MKT = re.compile(r'netflix|billboard|box office|domestic gross|top us|#\d|global top|spotify|chart|rental price|gdp|cpi|inflation|rate in|say "|jobs report|unemployment|\bppi\b|\bpce\b|jolts|payrolls|retail sales', re.I)   # ppi..retail sales added Jan 1: economic prints the Dec 26 rule meant to cover

def load():
    if os.path.exists(STATE): return json.load(open(STATE))
    return dict(started=now(), cfg=CFG, markets={}, fills=[], rewards={}, closed=[], equity=[], log=[])
st = load(); st['cfg'] = {**CFG, **st.get('cfg', {})}; cfg = st['cfg']
st.setdefault('B', dict(started=now(), fills=[], rewards={}, closed=[]))
DFRAC_B = 0.3                                # shadow B run 2 (tighter); a change here archives the old run and restarts B
RULES_B = 'r3'                               # B run 3 (Jan research/rewards R*-lite): dfrac 0.3 + pull both sides 1h after any B fill + skip crypto/AI-tech markets
if st['B'].get('dfrac', 0.7) != DFRAC_B or st['B'].get('rules') != RULES_B:
    _B = st['B']; _mt = 0.0
    for _m in st.get('markets', {}).values():
        _P = _m.get('B')
        if _P: _mt += _P['yesPos'] * _m.get('mid', 0) - _P['yesCost'] + _P['noPos'] * (1 - _m.get('mid', 0)) - _P['noCost']
        _m['B'] = dict(yesPos=0, yesCost=0.0, noPos=0, noCost=0.0, quotes=None)
    _rw = sum(_B['rewards'].values()); _re = sum(c['pnl'] for c in _B['closed'])
    st.setdefault('B_runs', []).append(dict(dfrac=_B.get('dfrac', 0.7), started=_B['started'], ended=now(), rewards=round(_rw, 2), realised=round(_re, 2),
        unrealisedAtEnd=round(_mt, 2), total=round(_rw + _re + _mt, 2), fills=_B['fills'], closed=_B['closed'], rewardsByDay=_B['rewards']))
    st['B'] = dict(started=now(), dfrac=DFRAC_B, rules=RULES_B, fills=[], rewards={}, closed=[]); cfg['dfracB'] = DFRAC_B
DATA_WORDS = ('ornn', 'netflix', 'billboard', 'box office', 'domestic gross', 'opening weekend')
# B run 3 skips these: in the Nov-Dec historical simulation they were the only groups that lost money even among the best reward-per-competition
# markets (crypto -$102/-$71, AI/tech +$6/-$15 over Dec / late Dec), and AI/tech was the live bot's worst group Dec 23-Jan 1 (-$389 net).
SKIP_B = re.compile(r'bitcoin|\bbtc\b|ethereum|\beth\b|solana|crypto|\bxrp\b|dogecoin|\bai\b|openai|chatgpt|gpt-|gemini|claude|anthropic|grok|llm|model release|nvidia|deepseek|benchmark|\bapp store\b', re.I)
SKIP_B_TAGS = {'Crypto', 'Bitcoin', 'Ethereum', 'Solana', 'AI', 'Tech', 'OpenAI', 'Open AI', 'Anthropic', 'google', 'Gemini', 'AI Benchmarks', 'AI Rankings', 'Big Tech'}
def skip_B(m): return bool(SKIP_B.search(m.get('q', ''))) or bool(SKIP_B_TAGS & set(m.get('tags') or []))
def mclass(q): return 'data' if any(w in q.lower() for w in DATA_WORDS) else 'other'
st.setdefault('cls', dict(since=now(), data=dict(earned=0.0, fills=0, markout=0.0, nmk=0), other=dict(earned=0.0, fills=0, markout=0.0, nmk=0)))
st.setdefault('byMarket', {})
def bym(m): return st['byMarket'].setdefault(m['cid'], dict(q=m['q'][:90], earned=0.0, fills=0, closed=0.0))
if not st['byMarket'] and st['fills']:      # one-off back-fill from the record
    for f in st['fills']: st['byMarket'].setdefault(f['cid'], dict(q=f['q'], earned=0.0, fills=0, closed=0.0))['fills'] += 1
    for c in st['closed']: st['byMarket'].setdefault(c['cid'], dict(q=c['q'], earned=0.0, fills=0, closed=0.0))['closed'] += c['pnl']
    for cid, m in st['markets'].items(): st['byMarket'].setdefault(cid, dict(q=m['q'][:90], earned=0.0, fills=0, closed=0.0))['earned'] = m.get('earned', 0.0)

def sampling():
    out, cur = [], ''
    while True:
        r = S.get(f'{C}/sampling-markets', params=dict(next_cursor=cur) if cur else {}, timeout=60).json()
        out += r['data']; cur = r.get('next_cursor')
        if not cur or cur == 'LTE=': return out

def book(tok):
    try:
        b = S.get(f'{C}/book', params=dict(token_id=tok), timeout=20).json()
        bids = [(float(x['price']), float(x['size'])) for x in b.get('bids', [])]; asks = [(float(x['price']), float(x['size'])) for x in b.get('asks', [])]
        if not bids or not asks: return None
        return bids, asks, float(b.get('tick_size') or 0.01)
    except Exception: return None

def qscore(orders, mid, v, mn):
    return sum(((v - abs(p - mid) * 100) / v) ** 2 * s for p, s in orders if abs(p - mid) * 100 <= v and s >= mn)

def two_sided(qb, qa, mid):
    return max(min(qb, qa), max(qb, qa) / 3) if 0.10 <= mid <= 0.90 else min(qb, qa)

def end_ts(m):
    try: return dt.datetime.fromisoformat(m['end_date_iso'].replace('Z', '+00:00')).timestamp()
    except Exception: return None

_MONTHS = r'(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)'
def family(q):
    """Event family of a question: drop dates, numbers and the by/through/before/on words around them, so a date or strike ladder shares one key."""
    q = q.lower()
    q = re.sub(_MONTHS + r'\.?\s*\d{0,2}(st|nd|rd|th)?,?\s*(\d{4})?', ' ', q)
    q = re.sub(r'[$€£]?\d[\d,.]*\s*(%|k|m|bn|b|million|billion)?', ' ', q)
    q = re.sub(r'\b(by|through|before|on|in|end of|after|or higher|or more|at least|above|below|under|over)\b', ' ', q)
    return ' '.join(re.sub(r'[^a-z ]', ' ', q).split())[:60]

def select():
    """Pick the basket: best expected reward per dollar among eligible markets (keeps markets we hold inventory in)."""
    M = sampling(); cand = []
    for m in M:
        rw = m.get('rewards') or {}; rate = sum(r.get('rewards_daily_rate', 0) for r in rw.get('rates') or [])
        e = end_ts(m)
        if not m.get('accepting_orders') or rate < cfg['minRate'] or not e or e - now() < cfg['minDays'] * 86400: continue
        if (rw.get('min_size') or 0) > cfg['maxMinSize'] or not m.get('tokens'): continue
        # skip markets settled by a scheduled data release (charts, box office, rankings, economic prints, 'will X say'):
        # informed traders see the number first. Dec 23-26 paper fills: these lost $174 over 29 fills an hour later; all others +$1 over 12.
        if DATA_MKT.search(m.get('question', '')): continue
        cand.append((m, rate, e))
    def ev(x):
        m, rate, e = x; b = book(m['tokens'][0]['token_id'])
        if not b: return None
        bids, asks, tick = b; bb, ba = max(p for p, _ in bids), min(p for p, _ in asks); mid = (bb + ba) / 2; v = m['rewards']['max_spread']
        if not (0.15 <= mid <= 0.85) or (ba - bb) * 100 > v: return None
        their = two_sided(qscore(bids, mid, v, m['rewards']['min_size']), qscore(asks, mid, v, m['rewards']['min_size']), mid)
        n = max(cfg['clip'], m['rewards']['min_size']); d = max(cfg['dfrac'] * v, (ba - bb) * 50)
        ours = ((v - d) / v) ** 2 * n if d < v else 0
        if not ours: return None
        return dict(cid=m['condition_id'], q=m['question'], slug=m['market_slug'], yes=m['tokens'][0]['token_id'], rate=rate, v=v, minsize=m['rewards']['min_size'], tags=m.get('tags') or [],
                    end=e, n=n, est=ours / (ours + their) * rate / (n * 1.0))
    with cf.ThreadPoolExecutor(12) as ex: R = [r for r in ex.map(ev, cand) if r]
    R.sort(key=lambda r: -r['est'])
    keep = {k: v for k, v in st['markets'].items() if v.get('yesPos', 0) or v.get('noPos', 0) or (v.get('B') or {}).get('yesPos', 0) or (v.get('B') or {}).get('noPos', 0)}
    # Jan 2 fix: markets kept only for held inventory used to keep quoting both sides at the reward rate they had when picked.
    # On Jan 2, 78 markets were quoting (61 held) at a stored 11,266/day of pools against 5,231/day live, so rewards were overstated
    # and the basket was far past its 15 slots. Now every kept market takes the live rate (0 if its pool ended), and markets outside
    # the selected basket only quote the side that unwinds what we hold.
    live = {m['condition_id']: m for m in M}
    for k, v in keep.items():
        lm = live.get(k); rw = (lm or {}).get('rewards') or {}
        v['rate'] = sum(r.get('rewards_daily_rate', 0) for r in rw.get('rates') or []) if lm else 0
        if lm and rw.get('max_spread'): v['v'] = rw['max_spread']
        if lm and rw.get('min_size') is not None: v['minsize'] = rw['min_size']
        v['unwind'] = True
    picked = 0; fams = {}
    for r in R:
        if picked >= cfg['markets']: break
        # Jan 2: one market per event family. An Israel-Iran ceasefire ladder (through Jan 3/5/8/15/31) and a Grok-release ladder
        # (Dec 31/Jan 6/Jan 8 + a benchmark market) were all quoted at once; each took a fill before the news and together they
        # marked about -$565 while earning $41. Same-event markets move together, so they count as one risk.
        f = family(r['q'])
        if fams.get(f, 0) >= cfg.get('perFamily', 1): continue
        fams[f] = fams.get(f, 0) + 1
        picked += 1
        if r['cid'] not in keep:
            old = st['markets'].get(r['cid'], {})
            keep[r['cid']] = {**r, 'yesPos': old.get('yesPos', 0), 'yesCost': old.get('yesCost', 0), 'noPos': old.get('noPos', 0), 'noCost': old.get('noCost', 0), 'quotes': None}
            if 'B' in old: keep[r['cid']]['B'] = old['B']
        else: keep[r['cid']].update({k: r[k] for k in ('rate', 'v', 'minsize', 'end', 'n', 'tags')})
        keep[r['cid']]['unwind'] = False
    st['markets'] = keep; st['log'].append(dict(ts=now(), text=f'basket: {len(keep)} markets, {len(R)} eligible'))

def fill(m, side, px, n, why, P=None, book=None):
    P = m if P is None else P; book = st if book is None else book
    if side == 'YES': P['yesPos'] += n; P['yesCost'] += px * n
    else: P['noPos'] += n; P['noCost'] += px * n
    book['fills'].append(dict(ts=now(), cid=m['cid'], q=m['q'][:90], side=side, price=round(px, 4), n=n, why=why, mid=round(m.get('mid', 0), 4)))
    if book is st: bym(m)['fills'] += 1; st['cls'][mclass(m['q'])]['fills'] += 1
    pair = min(P['yesPos'], P['noPos'])        # merge YES+NO pairs into $1
    if pair > 0:
        ay, an = P['yesCost'] / P['yesPos'], P['noCost'] / P['noPos']
        book['closed'].append(dict(ts=now(), cid=m['cid'], q=m['q'][:90], n=pair, pnl=round(pair * (1 - ay - an), 4), how='merged YES+NO'))
        if book is st: bym(m)['closed'] += pair * (1 - ay - an)
        P['yesPos'] -= pair; P['yesCost'] -= ay * pair; P['noPos'] -= pair; P['noCost'] -= an * pair

def quote_and_score(m, P, dfrac, bids, asks, bb, ba, tick, mid):
    v, n = m['v'], m['n']; d = dfrac * v / 100
    bid = math.floor((mid - d) / tick) * tick; ask = math.ceil((mid + d) / tick) * tick
    bid = min(bid, bb); ask = max(ask, ba)                  # never better than the best prices
    if DATA_MKT.search(m.get('q', '')) or m.get('unwind'):  # held from before the data-market exclusion, or outside the basket: only quote to unwind
        bid = bid if P['noPos'] > 0 and bid > 0 else None; ask = ask if P['yesPos'] > 0 and ask < 1 else None
    else:
        bid = bid if P['yesPos'] < n and bid > 0 else None      # inventory cap: one clip each way
        ask = ask if P['noPos'] < n and ask < 1 else None
    P['quotes'] = dict(bid=round(bid, 4) if bid else None, ask=round(ask, 4) if ask else None, n=n)
    qb = ((v - (mid - bid) * 100) / v) ** 2 * n if bid and (mid - bid) * 100 <= v else 0
    qa = ((v - (ask - mid) * 100) / v) ** 2 * n if ask and (ask - mid) * 100 <= v else 0
    ours = two_sided(qb, qa, mid)
    their = two_sided(qscore(bids, mid, v, m['minsize']), qscore(asks, mid, v, m['minsize']), mid)
    return ours / (ours + their) * m['rate'] / 1440 if ours > 0 else 0.0

def step():
    t = now(); day = time.strftime('%Y-%m-%d', time.gmtime(t))
    items = list(st['markets'].values())
    with cf.ThreadPoolExecutor(12) as ex: books = list(ex.map(lambda m: book(m['yes']), items))
    for m, b in zip(items, books):
        if not b: continue
        bids, asks, tick = b; bb, ba = max(p for p, _ in bids), min(p for p, _ in asks); mid = (bb + ba) / 2; m['mid'] = mid
        q = m.get('quotes')
        if q:                                  # fills against last minute's quotes: the book traded through our price
            if q.get('bid') is not None and ba <= q['bid']: fill(m, 'YES', q['bid'], q['n'], f'best ask {ba} <= our bid')
            if q.get('ask') is not None and bb >= q['ask']: fill(m, 'NO', 1 - q['ask'], q['n'], f'best bid {bb} >= our ask')
        PB = m.setdefault('B', dict(yesPos=0, yesCost=0.0, noPos=0, noCost=0.0, quotes=None)); qB = PB.get('quotes')
        if qB:                                 # shadow variant B, same rule, wider quotes
            nB = len(st['B']['fills'])
            if qB.get('bid') is not None and ba <= qB['bid']: fill(m, 'YES', qB['bid'], qB['n'], f'best ask {ba} <= our bid', PB, st['B'])
            if qB.get('ask') is not None and bb >= qB['ask']: fill(m, 'NO', 1 - qB['ask'], qB['n'], f'best bid {bb} >= our ask', PB, st['B'])
            if len(st['B']['fills']) > nB: PB['pullUntil'] = t + 3600       # run 3: after any fill, pull both B quotes in this market for an hour
        # markout: how the midpoint moved against each fill one hour later (adverse selection, per the Glosten-Milgrom idea)
        for f in st['fills']:
            if f['cid'] == m['cid'] and f.get('markout') is None and t - f['ts'] >= 3600:
                f['markout'] = round((mid - f['price']) if f['side'] == 'YES' else ((1 - mid) - f['price']), 4)
                if f['ts'] >= st['cls']['since']: c = st['cls'][mclass(m['q'])]; c['markout'] += f['markout'] * f['n']; c['nmk'] += 1
        hist = m.setdefault('mids', []); hist.append([t, mid]); m['mids'] = hist[-15:]
        old = [x for x in m['mids'] if t - x[0] >= 280]
        moved = abs(mid - old[-1][1]) if old else 0
        # stay out when the market looks informed: the midpoint jumped 2c+ in ~5 minutes or the spread blew past the reward band
        if moved >= 0.02 or (ba - bb) * 100 > m['v']:
            m['pauseUntil'] = t + 900; st['log'].append(dict(ts=t, text=f"paused {m['q'][:50]}: mid moved {moved*100:.1f}c, spread {(ba-bb)*100:.1f}c"))
        if m['end'] - t < cfg['stopDays'] * 86400 or m.get('pauseUntil', 0) > t: m['quotes'] = None; PB['quotes'] = None; continue
        r = quote_and_score(m, m, cfg['dfrac'], bids, asks, bb, ba, tick, mid)   # reward share this minute
        if r:
            st['rewards'][day] = st['rewards'].get(day, 0) + r; m['earned'] = m.get('earned', 0) + r; bym(m)['earned'] += r
            bd = bym(m).setdefault('byDay', {}); bd[day] = round(bd.get(day, 0) + r, 4)   # per-market reward by day (Dec 31): lets the lab test market groups on held-out days
            st['cls'][mclass(m['q'])]['earned'] += r
        try:
            if PB.get('pullUntil', 0) > t or skip_B(m): PB['quotes'] = None; continue
            rB = quote_and_score(m, PB, cfg['dfracB'], bids, asks, bb, ba, tick, mid)
            if rB: st['B']['rewards'][day] = st['B']['rewards'].get(day, 0) + rB
        except Exception as e: st['log'].append(dict(ts=t, text='shadow B error: ' + repr(e)[:150]))

def settle_closed():
    for cid, m in list(st['markets'].items()):
        if m['end'] > now() or not (m['yesPos'] or m['noPos'] or (m.get('B') or {}).get('yesPos') or (m.get('B') or {}).get('noPos')): continue
        try:
            r = S.get(f'{G}/markets', params=dict(condition_ids=cid), timeout=30).json()
            if not r or not r[0].get('closed'): continue
            op = json.loads(r[0]['outcomePrices']); y = float(op[0])
            pnl = m['yesPos'] * y - m['yesCost'] + m['noPos'] * (1 - y) - m['noCost']
            st['closed'].append(dict(ts=now(), cid=cid, q=m['q'][:90], n=m['yesPos'] + m['noPos'], pnl=round(pnl, 4), how='resolved')); bym(m)['closed'] += pnl
            PB = m.get('B')
            if PB and (PB['yesPos'] or PB['noPos']):
                st['B']['closed'].append(dict(ts=now(), cid=cid, q=m['q'][:90], n=PB['yesPos'] + PB['noPos'], pnl=round(PB['yesPos'] * y - PB['yesCost'] + PB['noPos'] * (1 - y) - PB['noCost'], 4), how='resolved'))
            del st['markets'][cid]
        except Exception: pass

def summary():
    rew = sum(st['rewards'].values()); realised = sum(c['pnl'] for c in st['closed'])
    mtm = sum(m['yesPos'] * m.get('mid', 0) - m['yesCost'] + m['noPos'] * (1 - m.get('mid', 0)) - m['noCost'] for m in st['markets'].values())
    cap = sum(m['n'] * 1.0 for m in st['markets'].values())
    days = max((now() - st['started']) / 86400, 1e-9)
    B = st['B']; rB = sum(B['rewards'].values()); reB = sum(c['pnl'] for c in B['closed'])
    mtmB = sum(P['yesPos'] * m.get('mid', 0) - P['yesCost'] + P['noPos'] * (1 - m.get('mid', 0)) - P['noCost'] for m in st['markets'].values() for P in [m.get('B')] if P)
    mtmBy = {cid: m['yesPos'] * m.get('mid', 0) - m['yesCost'] + m['noPos'] * (1 - m.get('mid', 0)) - m['noCost'] for cid, m in st['markets'].items()}
    shadow = dict(note='Shadow variant B run %d: same markets and rule, quotes at dfracB of the max spread. Paper only.' % (len(st.get('B_runs', [])) + 1),
                  previousRuns=[{k: v for k, v in r.items() if k not in ('fills', 'closed')} for r in st.get('B_runs', [])], dfrac=cfg['dfrac'], dfracB=cfg['dfracB'], since=B['started'],
                  rewards=round(rB, 2), realised=round(reB, 2), unrealised=round(mtmB, 2), total=round(rB + reB + mtmB, 2), fills=len(B['fills']),
                  rewardsByDay={k: round(v, 2) for k, v in sorted(B['rewards'].items())},
                  A_since=dict(rewards=round(sum(v for k, v in st['rewards'].items() if k >= time.strftime('%Y-%m-%d', time.gmtime(B['started']))), 2),
                               fills=len([f for f in st['fills'] if f['ts'] >= B['started']])))
    byMarket = sorted([dict(q=v['q'], earned=round(v['earned'], 2), fills=v['fills'], realised=round(v['closed'], 2), unrealised=round(mtmBy.get(cid, 0), 2),
                            net=round(v['earned'] + v['closed'] + mtmBy.get(cid, 0), 2), inBasket=cid in st['markets']) for cid, v in st['byMarket'].items()], key=lambda x: x['net'])
    return dict(generated=now(), started=st['started'], days=round(days, 3), rewards=round(rew, 2), realised=round(realised, 2), unrealised=round(mtm, 2),
                total=round(rew + realised + mtm, 2), capital=round(cap, 2), perDay=round((rew + realised + mtm) / days, 2), fills=len(st['fills']),
                rewardsByDay={k: round(v, 2) for k, v in sorted(st['rewards'].items())},
                markets=[dict(q=m['q'][:90], slug=m['slug'], rate=m['rate'], mid=round(m.get('mid', 0), 3), earned=round(m.get('earned', 0), 2), yesPos=m['yesPos'], noPos=m['noPos'],
                              quotes=m.get('quotes')) for m in st['markets'].values()],
                markout1h=dict(n=len([f for f in st['fills'] if f.get('markout') is not None]),
                               avg=round(sum(f['markout'] for f in st['fills'] if f.get('markout') is not None) / max(1, len([f for f in st['fills'] if f.get('markout') is not None])), 4)),
                recentFills=st['fills'][-30:], closed=st['closed'][-30:], cfg=cfg, shadowB=shadow,
                classSplit={k: (round(v, 2) if isinstance(v, float) and k != 'since' else v) if not isinstance(v, dict) else {a: round(b, 2) for a, b in v.items()} for k, v in st['cls'].items()}, byMarket=byMarket,
                byMarketNote='Per-market rewards counted from Dec 24 (earlier rewards of rotated-out markets were not attributed); fills and closed P/L back-filled from the start.')

def save():
    st['equity'].append([int(now()), summary()['total']]); st['equity'] = st['equity'][-5000:]; st['log'] = st['log'][-200:]
    json.dump(st, open(STATE, 'w'), separators=(',', ':')); json.dump(summary(), open(f'{DATA}/mm_summary.json', 'w'), indent=1)

def git(*a): return subprocess.run(['git', *a], capture_output=True, text=True)
def checkpoint(msg):
    save(); git('add', STATE, f'{DATA}/mm_summary.json')
    if git('diff', '--cached', '--quiet').returncode == 0: return
    git('commit', '-q', '-m', msg)
    for _ in range(3):
        if git('push', '-q').returncode == 0: return
        git('pull', '-q', '--rebase', '-X', 'theirs'); time.sleep(5)

if __name__ == '__main__':
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 340; end = now() + minutes * 60
    commit = '--no-git' not in sys.argv
    last_sel = last_ck = 0
    while now() < end:
        t0 = now()
        try:
            if now() - last_sel > 3600: select(); settle_closed(); last_sel = now()
            step()
        except Exception as e: st['log'].append(dict(ts=now(), text='error: ' + repr(e)[:200]))
        if now() - last_ck > 1800:
            checkpoint('mm checkpoint') if commit else save(); last_ck = now()
        time.sleep(max(5, 60 - (now() - t0)))
    checkpoint('mm run finished') if commit else save()
