"""Paper weather bot for Polymarket 'Highest temperature in <city> on <date>' markets. No real orders, no money.

These markets settle on the airport's METAR readings, which anyone can read live. The bot reads them every 10 minutes and
buys NO, at the real best ask with enough size resting there, on temperature buckets the day can no longer (or very likely
won't) reach:
  dead:  the bucket's top is already below today's high so far (it cannot win)            NO ask <= 0.985
  late2: after 14:00 local, the bucket starts 1+ degree above today's high so far and Open-Meteo's hourly forecast for the
         rest of today stays 0.5C (0.9F)+ under the bucket                                                              NO ask 0.70-0.95
         (Dec 29-31 also required the reading to have fallen 0.5C below the high; that blocked every bet, so it is now only recorded)
  (the old 'late' rule, without the last two checks, went 70-10 and -$24 by Dec 29; it is kept as unstaked 'late-shadow' bets)
The Dec 1-25 backtest on price-history midpoints: 'late' NO won 88.5% at an average 85c (+3.6% a bet, both halves positive);
'dead' buckets were rare but sometimes still priced well below $1. Midpoints may not be buyable; this tests the real asks.
Usage: python3 wx_bot.py MINUTES [--no-git]
"""
import os, sys, json, re, time, math, subprocess, requests, zoneinfo
from datetime import datetime, timezone
S = requests.Session(); G = 'https://gamma-api.polymarket.com'; C = 'https://clob.polymarket.com'
DATA = 'data'; STATE = f'{DATA}/wx_state.json'
CFG = dict(stake=20.0, lateHour=14, lateGap=1, lateLo=0.70, lateHi=0.95, deadHi=0.985, coolC=0.5, fcMarginC=0.5)
now = time.time
st = json.load(open(STATE)) if os.path.exists(STATE) else dict(started=now(), cfg=CFG, bets=[], log=[], stations={})
cfg = {**CFG, **st.get('cfg', {})}; st['cfg'] = cfg
try:
    from timezonefinder import TimezoneFinder; TF = TimezoneFinder()
except Exception: TF = None
def bucket(t):
    t = (t or '').replace('–', '-'); u = 'F' if '°F' in t else 'C'; n = [int(x) for x in re.findall(r'(?<!\d)-?\d+', t)]  # '40-41°F' is 40..41, not 40 and -41
    if not n: return None
    if 'below' in t or 'lower' in t: return u, -999, n[0]
    if 'higher' in t or 'above' in t: return u, n[0], 999
    return (u, n[0], n[1]) if len(n) >= 2 else (u, n[0], n[0])
EV = []
def refresh():
    EV.clear(); off = 0
    while off < 3000:
        try: r = S.get(f'{G}/events', params=dict(tag_slug='highest-temperature', active='true', closed='false', limit=100, offset=off), timeout=60).json()
        except Exception: break
        if not isinstance(r, list) or not r: break
        for e in r:
            m0 = re.search(r'\(([A-Z0-9]{4})\)', e.get('description') or (e['markets'][0].get('description') if e.get('markets') else '') or '')
            md = re.search(r'on (\w+ \d+)', e.get('title', ''))
            if not m0 or not md: continue
            mk = []
            for m in e.get('markets', []):
                if m.get('closed'): continue
                b = bucket(m.get('groupItemTitle') or m.get('question'))
                try: tk = json.loads(m['clobTokenIds'])
                except Exception: continue
                if b and len(tk) == 2:
                    mk.append(dict(cid=m['conditionId'], title=m.get('groupItemTitle'), unit=b[0], lo=b[1], hi=b[2], no=tk[1],
                                   fee=(m.get('feeSchedule') or {}).get('rate', 0) if m.get('feesEnabled') else 0))
            if mk: EV.append(dict(slug=e['slug'], icao=m0.group(1), day=md.group(1), mk=mk))
        off += 100
        if len(r) < 100: break
def metar(icao):
    try: return S.get('https://aviationweather.gov/api/data/metar', params=dict(ids=icao, format='json', hours=30), timeout=30).json()
    except Exception: return []
def tempc(o):
    m = re.search(r'\bT([01])(\d{3})([01])(\d{3})\b', o.get('rawOb', ''))
    if m: return (-1 if m.group(1) == '1' else 1) * int(m.group(2)) / 10
    return o.get('temp')
def ask(tok):
    try:
        a = sorted((float(x['price']), float(x['size'])) for x in S.get(f'{C}/book', params=dict(token_id=tok), timeout=20).json().get('asks', []))
        return a[0] if a else None
    except Exception: return None
def scan():
    held = {b['cid'] for b in st['bets'] if not b.get('shadow')}          # a shadow bet no longer blocks a later real bet
    shadowed = {b['cid'] for b in st['bets'] if b.get('shadow')}
    for e in EV:
        obs = metar(e['icao'])
        if not obs: continue
        sid = e['icao']
        if sid not in st['stations'] and TF:
            st['stations'][sid] = TF.timezone_at(lat=obs[0]['lat'], lng=obs[0]['lon'])
        tzname = st['stations'].get(sid)
        if not tzname: continue
        z = zoneinfo.ZoneInfo(tzname); lnow = datetime.now(z)
        try: day = datetime.strptime(f"{e['day']} {lnow.year}", '%B %d %Y').date()
        except Exception: continue
        if day != lnow.date(): continue                       # only the market for today, local time
        unit = e['mk'][0]['unit']; k = 1.8 if unit == 'F' else 1.0; pts = []
        for o in obs:
            t = datetime.fromtimestamp(o['obsTime'], timezone.utc).astimezone(z)
            c = tempc(o)
            if c is None or t.date() != day: continue
            pts.append((t, c if unit == 'C' else c * 9 / 5 + 32))
        if not pts: continue
        pts.sort(); Mraw = max(v for _, v in pts); cur = pts[-1][1]
        M = math.floor(Mraw + 0.5)                       # markets round half up, not Python's banker's rounding
        hr = lnow.hour + lnow.minute / 60
        # Dec 29 lesson (80 'late' bets, 70-10, -$24): all 10 losses were bought while the temperature was still AT the day's high;
        # the 5 bought after it had started falling went 5-0. Seoul's loss was a front that warmed the evening from -3 to 2C.
        # So the late rule now needs (a) the reading to have dropped coolC+ below the high and (b) the hourly forecast for the rest
        # of today to stay below the bucket by a margin. Bets the old rule would have made are logged as shadow bets (no stake).
        cooled = cur <= Mraw - cfg['coolC'] * k
        fmax = fc_rest(sid, obs[0]['lat'], obs[0]['lon'], unit, z, lnow) if hr >= cfg['lateHour'] else None
        for m in e['mk']:
            if m['cid'] in held: continue
            rule = None
            if m['hi'] < M: rule, lo, hi = 'dead', 0.0, cfg['deadHi']
            elif hr >= cfg['lateHour'] and m['lo'] - M >= cfg['lateGap']:
                # Dec 31: requiring 'cooled' as well blocked every bet (0 in 2 days). On the 31 settled shadow bets, the forecast check
                # alone (set on Dec 29, before these outcomes) split them 14-1 +$12.73 when it passed v 11-5 -$65.62 when it failed.
                # So the forecast check decides; 'cooled' is recorded on each bet to keep testing it.
                ok = fmax is not None and fmax < (m['lo'] - 0.5) - cfg['fcMarginC'] * k
                rule, lo, hi = ('late2' if ok else 'late-shadow'), cfg['lateLo'], cfg['lateHi']
                if rule == 'late-shadow' and m['cid'] in shadowed: continue
            if not rule: continue
            a = ask(m['no'])
            if not a: continue
            p, size = a
            if lo <= p <= hi and size * p >= cfg['stake']:
                sh = cfg['stake'] / p; shadow = rule == 'late-shadow'
                st['bets'].append(dict(ts=now(), cid=m['cid'], slug=e['slug'], icao=sid, bucket=m['title'], rule=rule, maxSoFar=M, maxRaw=round(Mraw, 1), cur=round(cur, 1),
                                       fcRest=None if fmax is None else round(fmax, 1), localHour=round(hr, 2), price=p, shares=round(sh, 3), shadow=shadow, cooled=cooled,
                                       stake=cfg['stake'], fee=round(sh * m['fee'] * p * (1 - p), 4), askSize=size, status='open'))
                (shadowed if shadow else held).add(m['cid'])
FC = {}
def fc_rest(sid, lat, lon, unit, z, lnow):
    """Highest hourly forecast temperature for the rest of today (local), from Open-Meteo. None if unavailable (then no late bet)."""
    key = (sid, lnow.strftime('%Y-%m-%d %H'))
    if key not in FC:
        try:
            r = S.get('https://api.open-meteo.com/v1/forecast', params=dict(latitude=lat, longitude=lon, hourly='temperature_2m', timezone=str(z), forecast_days=2,
                      temperature_unit='fahrenheit' if unit == 'F' else 'celsius'), timeout=30).json()['hourly']
            FC[key] = list(zip(r['time'], r['temperature_2m']))
        except Exception: FC[key] = None
    if not FC[key]: return None
    day, h = lnow.strftime('%Y-%m-%d'), lnow.strftime('%Y-%m-%dT%H')
    v = [t for ts, t in FC[key] if ts.startswith(day) and ts[:13] >= h and t is not None]
    return max(v) if v else None
def settle():
    op_ = [b for b in st['bets'] if b['status'] == 'open']
    for i in range(0, len(op_), 40):
        ch = op_[i:i + 40]
        try: L = S.get(f'{G}/markets', params=[('condition_ids', b['cid']) for b in ch] + [('closed', 'true'), ('limit', 100)], timeout=60).json()
        except Exception: continue
        R = {m['conditionId']: m for m in L}
        for b in ch:
            m = R.get(b['cid'])
            if not m: continue
            try: op = json.loads(m['outcomePrices'])
            except Exception: continue
            if op[1] not in ('0', '1'): continue
            won = op[1] == '1'
            b.update(status='won' if won else 'lost', settledAt=now(), pnl=round((b['shares'] if won else 0) - b['stake'] - b['fee'], 4))
def summary():
    d = [b for b in st['bets'] if b['status'] in ('won', 'lost')]; by = {}
    for b in d:
        x = by.setdefault(b['rule'], dict(n=0, won=0, staked=0.0, pnl=0.0)); x['n'] += 1; x['won'] += b['status'] == 'won'; x['staked'] += b['stake']; x['pnl'] = round(x['pnl'] + b['pnl'], 2)
    real = [b for b in d if not b.get('shadow')]
    return dict(generated=now(), started=st['started'], cfg=cfg, settled=len(real), won=sum(b['status'] == 'won' for b in real), staked=round(sum(b['stake'] for b in real), 2),
                pnl=round(sum(b['pnl'] for b in real), 2), open=sum(b['status'] == 'open' and not b.get('shadow') for b in st['bets']), byRule=by,
                shadowNote='late-shadow = bets the old late rule would have made; not counted in pnl', recent=st['bets'][-40:], events=len(EV))
def save():
    st['log'] = st['log'][-200:]; json.dump(st, open(STATE, 'w'), separators=(',', ':')); json.dump(summary(), open(f'{DATA}/wx_summary.json', 'w'), indent=1)
def git(*a): return subprocess.run(['git', *a], capture_output=True, text=True)
def checkpoint(msg):
    save(); git('add', STATE, f'{DATA}/wx_summary.json')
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
            if now() - last_set > 1800: settle(); last_set = now()
            scan()
        except Exception as ex: st['log'].append(dict(ts=now(), text='error: ' + repr(ex)[:200]))
        if now() - last_ck > 1800: (checkpoint('wx checkpoint') if commit else save()); last_ck = now()
        time.sleep(max(30, 600 - (now() - t0)))
    settle(); checkpoint('wx run finished') if commit else save()
