#!/usr/bin/env python3
"""Turns free XMLTV guides into one small SQLite file that a TV can use as it is.

  build.py out.db.gz [last.db.gz]

  chan(id, src, xml, land, names)              names: one per line
  show(chan, start, len, title, about, new)    minutes since 1970 (UTC), minutes, text numbers, 1 = not a repeat, 2 = live
  text(id, text)
  game(id, start, league, home, away, homeLogo, awayLogo)
  airs(game, chan, start)                      which programme shows it live
  shown(game, name, sure)                      a channel that shows it. sure = 0: one of these does, nobody says yet which
  info(made, note)

A source that fails, or suddenly has far less than last time, is taken from the last file.
"""
import collections, datetime, gzip, html, json, random, re, sqlite3, sys, time, unicodedata, urllib.parse, urllib.request, zoneinfo
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

BASE = 'https://epgshare01.online/epgshare01/epg_ripper_%s.xml.gz'
# file, country, may its programmes have a description?
SOURCES = '''US2 us 1;US_LOCALS1 us 0;PEACOCK1 us 0;PLEX1 us 0;BEIN1 bein 1;AE1 ar 1;SA2 ar 1;ALJAZEERA1 ar 0;UK1 uk 1;IE1 ie 0;CA2 ca 0;AU1 au 0
FR1 fr 0;DE1 de 0;AT1 at 0;CH1 ch 0;IT1 it 0;ES1 es 0;PT1 pt 0;NL1 nl 0;BE2 be 0;GR1 gr 0;CY1 gr 0;TR1 tr 0;TR3 tr 0;PL1 pl 0;SE1 se 0;DK1 dk 0;NO1 no 0;FI1 fi 0
RO1 ro 0;BG1 bg 0;HU1 hu 0;CZ1 cz 0;HR1 hr 0;RS1 rs 0;BA1 ba 0;AL1 al 0;ZA1 za 0;IN1 in 0;BR1 br 0;MX1 mx 0;AR1 latin 0;CO1 co 0;PE1 pe 0;CL1 cl 0;EC1 ec 0;UY1 uy 0;ID1 id 0;MY1 my 0;PH2 ph 0;JP1 jp 0;HK1 hk 0;UA1 ua 0;LV1 lv 0;LT1 lt 0'''
SOURCES = [s.split() for s in SOURCES.replace('\n', ';').split(';')]
WANTED = {'US_LOCALS1': re.compile(r'[KW][A-Z]{2,3}-(DT|LD|CD)\.')}   # the main programme of each station
PAST, AHEAD, ABOUT = 6 * 60, 4 * 24 * 60, 220                 # minutes, minutes, letters

ATTR = re.compile(r'(\w+)="([^"]*)"')
TIME = re.compile(r'(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)\d*\s*([+-])?(\d\d)?(\d\d)?')

def minutes(t):
    m = TIME.match(t)
    if not m: return None
    y, mo, d, h, mi = map(int, m.groups()[:5])
    off = (int(m[7]) * 60 + int(m[8])) * (1 if m[6] == '+' else -1) if m[6] else 0
    return int(datetime.datetime(y, mo, d, h, mi, tzinfo=datetime.timezone.utc).timestamp()) // 60 - off

def inner(tag, s):
    """The text of a tag, the English one if there are several."""
    all = re.findall(rf'<{tag}(?: lang="(\w+)")?[^>]*>([^<]*)</{tag}>', s)
    t = next((t for l, t in all if l == 'en'), all[0][1] if all else '')
    return ' '.join(html.unescape(t).split())

def blocks(raw, tag):
    """Every <tag …>…</tag> without holding a parsed tree of a 500 MB file."""
    a, b, i = f'<{tag} '.encode(), f'</{tag}>'.encode(), 0
    while (i := raw.find(a, i)) >= 0 and (j := raw.find(b, i)) >= 0:
        yield raw[i:j].decode('utf-8', 'replace') + f'</{tag}>'
        i = j

def short(s):
    if len(s) <= ABOUT: return s
    cut = s[:ABOUT]; stop = max(cut.rfind('. '), cut.rfind('! '), cut.rfind('? '))
    return cut[:stop + 1] if stop > 80 else cut[:cut.rfind(' ')] + '…'

# ---- the names: every source has its own way to shorten them

def swap(*pairs): return [(re.compile(a, re.I), b) for a, b in pairs]
SPELL = {
    'UK1': swap(('^SkySp ?', 'Sky Sports '), ('Fball', 'Football'), (r'\bPL\b', 'Premier League'), ('MainEv', 'Main Event'), ('^U and ', ''), (r'^Disc\.', 'Discovery '), (r'\bSci\b', 'Science'), ('Plnt', 'Planet'),
                ('Netwrk', 'Network'), ('Cartoon Net(?!w)', 'Cartoon Network'), (r'ComedyCent\b|ComedyCentral|ComedyCent(?=HD)', 'Comedy Central '), (r'Crime\+Inv', 'Crime and Investigation'), ('NatGeoWild', 'Nat Geo Wild'),
                ('^ITV1', 'ITV'), ('BBC One Lon', 'BBC One'), ('^LFCTV', 'LFC TV'), ('BoxOff', 'Box Office'), ('^Nick Jr\\.', 'Nick Jr'), (r'(?<=[a-z\d])HD$', ' HD')),
    'SE1': swap((r'^\[[^]]*\]\s*', '')),
    'NO1': swap((r'\s*\([A-Z]{2},[^)]*\)$', ''), (r' (Norway|Denmark|Sweden|Finland|Iceland|Nordics?|Europe|UK|US|France|Germany)$', '')),
    'UA1': swap((r'\s*\[[^]]*\]$', '')),
    'AE1': swap(('^(en|ar): *', ''), (' - Live$| Live$| - مباشر$', ''), ('^Al Hayat$', 'Al Hayat Ministries'), ('^Al Hayah( HD)?$', 'Al Hayat')),
    'SA2': swap(('^(en|ar): *', '')),
    'IT1': swap((r'( HD)? \d{3,4}$', '')),
}

# what else they are called
ALSO = {'AE1': {'El Mehwar HD': 'Mehwar', 'Al Nahar TV': 'Al Nahar One', 'Al Hayah Mosalsalat': 'Al Hayat Drama', 'Al Kahera Wal Nas 2': 'Al Kahera Wa Alnas Plus 2', 'Al Kahera 3': 'Al Kahera', 'Al Kanal 4': 'Al Kanal Masr 4', 'Al Delta 6': 'Al Delta Masr 6',
                'Al Oula': 'Al Oula Masria', 'Al Thanya': 'Al Thanya 2', 'Al Masriyah': 'Al Masryia Air TV', 'Al Iman TV': 'Al Basira', 'Rotana Cinema Egypt': 'Rotana Cinema EGY', 'Rotana Khalijia': 'Rotana Khalijeah',
                'Sky News Arabia HD': 'Sky News Arabic', 'BBC Arabic': 'BBC World News Arabic', 'DW Arabia HD': 'DW Arabic', 'Al Ghad': 'Al Ghad Al Araby', 'Al Araby 2 HD': 'Araby 2', 'TRT Arabiya': 'TRT News Arabic', 'Nabaa TV': 'Nabaa News',
                "Al Haqeqa Al Dawliah (Fact Int'l)": 'Al Haqeqa Dawalah', 'Saudia Alaan TV': 'Al Aan', 'Almustakillah TV': 'Al Mustakila', 'Al Mayadeen HD': 'Al Mayadeen TV Plus', 'Yas TV HD': 'Yas Sport', 'Zamalek TV': 'Zamalek Sports',
                'KSA sports 1': 'Saudia Sport 1', 'KSA sports 2 HD': 'Saudia Sport 2', 'KSA Sports 3 HD': 'Saudia Sport 3', 'Kuwait Sport HD': 'Kuwait Sport 1', 'Kuwait TV Sport Plus HD': 'Kuwait Sport 2', 'Al Iraqiya Sport HD': 'Iraqia Sport',
                'Libya Sport': 'Libya Sport 1', 'On Time Sports HD': 'ON Time Sport 1', 'Tunisia Nat 1': 'Tunisia National 1', 'Tunisia Nat 2': 'Tunisia National 2', 'Al Aoula': 'Al Aoula Inter', '2M Monde': '2M Nat', 'LBC': 'LBC International',
                'Al Jadeed': 'Jadeed', 'KSA sports 1 ': 'KSA Sport 1', 'Saudi HD': 'Saudia', 'SBC HD': 'Saudia SBC', 'Saudi Thikrayat': 'Thikrayat', 'Nat Geo Abu Dhabi HD': 'AD Nat Geo', 'Dubai': 'Dubai TV'}}

def bein(id):
    """The names of beIN's channels are only in the names of its pictures: logos-_beINSPORTS8_AR"""
    if m := re.match(r'Alkass_(\d)', id): return [f'Al Kass {m[1]}']
    if id.startswith('NEWS'): return ['beIN Sports News']
    if id.startswith('4k'): return ['beIN Sports 4K']
    m = re.search(r'bein.?sports[_-]*(MAX|XTRA|FTA)?[_-]*(\d+)?_?(ENGLISH|FRENCH)?', id, re.I)
    if not m or (m[1] or '').upper() == 'XTRA': return []   # XTRA only ever says "for live and exclusive coverage"
    n = m[2] and str(int(m[2]) % 11 or int(m[2]) // 11 if int(m[2]) > 10 else int(m[2]))   # 66 is their second try for 6
    if (m[1] or '').upper() == 'FTA': return ['beIN Sports', 'beIN Sports Global']
    if m[1]: return [f'beIN Sports Max {n}', f'beIN Max {n}']
    if m[3]: return [f'beIN Sports {n} {m[3]}', f'beIN Sports {m[3]} {n}', f'beIN Sports {m[3][:2]} {n}']
    return [f'beIN Sports {n}', f'beIN {n}'] if n else []

# ---- the real matches: who plays when, and so whether a guide's clock is right

LEAGUES = [l.split(' ', 1) for l in '''football/nfl NFL;football/college-football College Football;basketball/nba NBA;basketball/mens-college-basketball College Basketball;hockey/nhl NHL;baseball/mlb MLB;basketball/wnba WNBA
soccer/eng.1 Premier League;soccer/uefa.champions Champions League;soccer/esp.1 LaLiga;soccer/ita.1 Serie A;soccer/ger.1 Bundesliga;soccer/fra.1 Ligue 1;soccer/uefa.europa Europa League;soccer/uefa.europa.conf Conference League
soccer/eng.fa FA Cup;soccer/eng.league_cup League Cup;soccer/eng.2 Championship;soccer/esp.copa_del_rey Copa del Rey;soccer/esp.super_cup Supercopa;soccer/ita.coppa_italia Coppa Italia;soccer/ksa.1 Saudi Pro League;soccer/usa.1 MLS
soccer/caf.champions CAF Champions League;soccer/caf.confed CAF Confederation Cup;soccer/caf.nations Africa Cup;soccer/caf.nations_qual Africa Cup Qualifying;soccer/caf.championship African Nations Championship;soccer/caf.championship_qual African Nations Championship
soccer/afc.asian.cup Asian Cup;soccer/ksa.kings.cup King's Cup;soccer/afc.champions AFC Champions League;soccer/fifa.world World Cup;soccer/fifa.worldq.caf World Cup Qualifying;soccer/uefa.nations Nations League;soccer/fifa.friendly Friendly
soccer/por.1 Primeira Liga;soccer/ned.1 Eredivisie;soccer/tur.1 Süper Lig;soccer/mex.1 Liga MX'''.replace('\n', ';').split(';')]
# Not in ESPN's lists. FilGoal has all of Egypt's football, in Cairo's time, and from the day before the channel as well.
EGYPT = {'الدوري المصري': 'Egyptian League', 'كأس مصر': 'Egypt Cup', 'كأس عاصمة مصر': 'Egyptian League Cup', 'كأس السوبر المصري': 'Egyptian Super Cup', 'السوبر المصري': 'Egyptian Super Cup', 'دوري المحترفين المصري': 'Egyptian Second Division'}
CLUBS = [c.split('=') for c in '''البنك الأهلي=National Bank;الأهلي=Al Ahly;الزمالك=Zamalek;بيراميدز=Pyramids;الاتحاد السكندري=Al Ittihad;المصري=Al Masry;الإسماعيلي=Ismaily;إنبي=ENPPI;بتروجت=Petrojet;سموحة=Smouha;مودرن=Modern Sport;وادي دجلة=Wadi Degla
المقاولون=Al Mokawloon;غزل المحلة=Ghazl El Mahalla;زد=ZED;الجونة=El Gouna;سيراميكا=Ceramica Cleopatra;أسيوط=Asyut Petroleum;طلائع الجيش=Tala'ea El Gaish;أبو قير=Abou Qir;القناة=El Qanah;فاركو=Pharco;حرس الحدود=Haras El Hodood;كهرباء=Kahraba Ismailia'''.replace('\n', ';').split(';')]
# who shows a league, the likely one first. These leagues are also looked up two weeks ahead
RIGHTS = {l: ['ON Sport', 'ON Sport MAX', 'ON Sport PLUS'] for a, l in EGYPT.items() if 'المحترفين' not in a} | {n: [f'beIN Sports {i}' for i in range(1, 10)] for p, n in LEAGUES if '/caf.' in p}
CAIRO, DB = zoneinfo.ZoneInfo('Africa/Cairo'), 'https://www.thesportsdb.com/api/v1/json/123/'

def fold(s): return ' '.join(unicodedata.normalize('NFD', s).encode('ascii', 'ignore').decode().lower().replace('&', ' and ').split())
def any_of(names):
    """Finds these names in a text. Without one that is long enough, or in our letters, it finds nothing."""
    return re.compile(r'\b(?:' + ('|'.join(sorted({re.escape(f) for f in map(fold, names) if len(f) > 3}, key=len, reverse=True)) or '(?!)') + r')\b')

class Game:
    def __init__(self, league, us, e):
        c = e['competitions'][0]; self.start = minutes(re.sub(r'\D', '', e['date']).ljust(14, '0')); self.league = league
        home, away = sorted((x['team'] for x in c['competitors']), key=lambda t: t is not next(x['team'] for x in c['competitors'] if x['homeAway'] == 'home'))
        self.home, self.away = ((t.get('displayName') if us and league[:7] != 'College' else t.get('shortDisplayName')) or t['displayName'] for t in (home, away))
        self.logos = [t.get('logo') or '' for t in (home, away)]
        self.either = [any_of([t.get(k) or '' for k in ('displayName', 'shortDisplayName', 'location', 'name')] + [t['displayName']]) for t in (home, away)]
        self.venue = fold((c.get('venue') or {}).get('fullName') or '-' * 9)
        self.name = f'{self.away} at {self.home}' if us else f'{self.home} vs {self.away}'
        self.teams = [[f'{league} {t.get(k)}' for k in ('displayName', 'name')] for t in (home, away)] if us else []
        self.where = ''
    def on(self, text): return all(x.search(text) for x in self.either)

def ask(url, read=json.loads):
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'tv-guide'}), timeout=30) as r: return read(r.read())

def matches(now):
    """Yesterday's to the ones in four days, or in two weeks. A league that does not answer is left out."""
    days = [(datetime.datetime.fromtimestamp(now * 60, datetime.timezone.utc) + datetime.timedelta(days=d)).strftime('%Y%m%d') for d in range(-2, 15)]
    def day(job):
        (path, name), d = job
        url = f'https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard?dates={d}&limit=400' + ('&groups=50' if 'mens-college-basketball' in path else '&groups=80' if 'college-football' in path else '')
        for wait in (0, 3, 10):
            time.sleep(wait)
            try: return [Game(name, not path.startswith('soccer'), e) for e in ask(url).get('events', []) if len(e['competitions'][0].get('competitors', [])) == 2]
            except Exception as e: err = e
        print(f'matches {name} {d}: {type(err).__name__} {err}'); return []
    with ThreadPoolExecutor(8) as ex: all = [g for l in ex.map(day, [(l, d) for l in LEAGUES for d in days[:None if l[1] in RIGHTS else 7]]) for g in l]
    return sorted({(g.start, g.name): g for g in all + egypt(now)}.values(), key=lambda g: (g.start, g.league))

def filgoal(page):
    """The Egyptian matches on a day's page."""
    out = []
    for block in page.split('<div class="mc-block">')[1:]:
        league = EGYPT.get(html.unescape(re.search(r'<h6[^>]*>\s*<span>(.*?)</span>', block, re.S)[1]).strip())
        for m in block.split('<div class="cin_cntnr">')[1:] if league else ():
            teams = [html.unescape(t).replace('\u0640', '').strip() for t in re.findall(r'<strong>(.*?)</strong>', m)]; logos = re.findall(r'src="//([^"]+/Team/[^"]+)"', m)
            when, where = re.search(r'(\d\d-\d\d-\d{4} - \d\d:\d\d)', m), re.search(r'#fb_screen"></use></svg>(.*?)</span>', m, re.S)
            if len(teams) != 2 or not when or 'أجل' in m: continue   # put off
            start = datetime.datetime.strptime(when[1], '%d-%m-%Y - %H:%M').replace(tzinfo=CAIRO).astimezone(datetime.timezone.utc)
            side = lambda i: {'homeAway': ('home', 'away')[i], 'team': {'displayName': next((e for a, e in CLUBS if f' {a} ' in f' {teams[i]} '), teams[i]), 'logo': 'https://' + logos[i] if len(logos) == 2 else ''}}
            out.append(Game(league, False, {'date': start.strftime('%Y%m%d%H%M'), 'competitions': [{'competitors': [side(0), side(1)]}]})); out[-1].where = html.unescape(where[1]).strip() if where else ''
    return out

def egypt(now):
    out, today = [], datetime.datetime.fromtimestamp(now * 60, CAIRO).date()
    for d in range(-1, 15):
        try: out += filgoal(ask(f'https://www.filgoal.com/matches/?date={today + datetime.timedelta(days=d)}', bytes.decode)); time.sleep(1)
        except Exception as e: print(f'matches Egypt {d}: {type(e).__name__} {e}')
    return out

def badges(games, known, most=20):
    """Logos of African clubs that ESPN does not have. What the last file knew stays, and every day some more are asked for."""
    lack = [(g, i, n) for g in games if g.league in RIGHTS for i, n in enumerate((g.home, g.away)) if not g.logos[i]]
    ask_for = sorted({n for _, _, n in lack} - known.keys()); random.shuffle(ask_for)
    for n in ask_for[:most]:
        time.sleep(2.1)
        try: known[n] = next((t['strBadge'] + '/tiny' for t in ask(f'{DB}searchteams.php?t={urllib.parse.quote(n)}')['teams'] or [] if t.get('strSport') == 'Soccer' and t.get('strBadge')), '')
        except Exception as e: print(f'logo {n}: {type(e).__name__} {e}')
    for g, i, n in lack: g.logos[i] = known.get(n, '')
    print(f'{len(lack)} logos missing, {sum(not g.logos[i] for g, i, _ in lack)} still')

def clock(shows, games):
    """By how many minutes a source is wrong: where most long programmes named after a match lie, seen from its kick-off."""
    off = [s[1] - g.start for s in shows if s[2] >= 90 for t in [fold(s[3])] for g in games if abs(s[1] - g.start) < 30 * 60 and g.on(t)]
    score = collections.Counter({h: sum(-45 <= o - h <= 10 for o in off) for h in range(-1800, 1801, 60)}).most_common(2)
    return score[0][0] if score[0][1] >= 8 and score[0][1] >= 1.5 * score[1][1] else None

SPORT = re.compile(r"^(Live:? )?((women's |men's )?college (basketball|football|hockey)|nba basketball|nfl football|nhl hockey|mlb baseball|wnba basketball|[\w ]*soccer|(sunday|monday|thursday) night football|nba|nfl|nhl|cfp .*|.* bowl)$", re.I)

def live(shows, games):
    """Marks what is live, and says who plays where the guide only knows \"NBA Basketball\". ([programme], [(match, xml id, start)])"""
    slots = collections.defaultdict(list); out, airs = [], []
    for g in games:
        for k in range((g.start - 90) // 30, (g.start + 20) // 30 + 1): slots[k].append(g)
    for id, s, l, t, a, new in shows:
        # "Live: SportsCenter" is live, "Live with Kelly and Mark" is called that
        said = bool(re.match('live:', t, re.I) or t[:5].lower() == 'live ' and SPORT.match(t)); near = slots.get(s // 30, ()) if l >= 60 else ()
        if near:
            first, all = fold(t + ' ' + a.split(' · ')[0]), fold(t + ' ' + a); loose = said and SPORT.match(t)
            g = next((g for g in near if g.start - 90 <= s <= g.start + 20 and s + l > g.start + 45 and (g.on(first) or loose and (g.on(all) or g.venue in all))), None)
            if g:
                airs.append((g, id, s)); said = True
                if not g.on(fold(t)): t, a = g.name, f'{g.league} · {a}' if a else g.league
        t = re.sub(r'^live:? +', '', t, flags=re.I) if said else t
        out.append((id, s, l, t, a, 2 if said else new))
    return out, airs

def read(raw, name, about, now):
    """({xml id: names}, [(xml id, start, length, title, about, new)])"""
    want = WANTED.get(name); chans, shows = {}, []
    marks = b'<previously-shown' in raw
    for c in blocks(raw, 'channel'):
        id = html.unescape(ATTR.search(c)[2])
        if want and not want.match(id): continue
        names = [' '.join(html.unescape(n).split()) for n in re.findall(r'<display-name[^>]*>([^<]*)<', c)]
        more = [ALSO[name][n] for n in names if n in ALSO[name]] if name in ALSO else []
        for a, b in SPELL.get(name, ()): names = [a.sub(b, n) for n in names]
        names += more
        if names := bein(id) if name == 'BEIN1' else names: chans[id] = list(dict.fromkeys(' '.join(n.split()) for n in names))
    for p in blocks(raw, 'programme'):
        head = p[:p.index('>')]; a = dict(ATTR.findall(head)); id = html.unescape(a.get('channel', ''))
        if id not in chans: continue
        s, e = minutes(a.get('start', '')), minutes(a.get('stop', ''))
        if s is None or e is None or not 0 < e - s <= 24 * 60 or e < now - PAST or s > now + AHEAD: continue
        t = inner('title', p)
        if not t: continue
        sub = inner('sub-title', p); d = inner('desc', p) if about or SPORT.match(t) else ''
        sub = '' if sub.lower() in t.lower() else sub
        shows.append((id, s, e - s, t, short(' · '.join(x for x in (sub, d) if x)), int(marks and '<previously-shown' not in p)))
    return chans, shows

def mend(chans, shows, games):
    """beIN's own page: the Arabic half says when (in Mecca's time, whatever its time zone claims), the English half says which league."""
    sides = {}
    for lang, usual in ('AR', 120), ('EN', None):
        l = [s for s in shows if s[0].endswith(f'_{lang}.bein')]
        off = clock(l, games)
        print(f'beIN {lang}: {off} minutes late by the matches' + ('' if off is not None else f', taking {usual}'))
        if (off := usual if off is None else off) is not None: sides[lang] = {(chans[s[0]][0], s[1] - off): s for s in l}
    first = {}   # one id for each name
    for id, names in chans.items():
        if id.endswith('_AR.bein'): first.setdefault(names[0], id)
    better = sides.get('EN', {}); out = []
    for (name, start), s in sides['AR'].items():
        e = better.get((name, start)); about = e[4] if e and e[3] == s[3] and len(e[4]) > len(s[4]) else s[4]
        if s[0] == first.get(name): out.append((s[0], start, s[2], s[3], about, 0))
    return {id: chans[id] for id in first.values()}, out

def fetch(name):
    for wait in (0, 20, 60):
        time.sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(BASE % name, headers={'User-Agent': 'tv-guide'}), timeout=120) as r: return gzip.decompress(r.read())
        except Exception as e: err = e
    raise err

def source(job):
    name, land, about, cache, now, games = job
    try:
        raw = gzip.decompress((Path(cache) / f'{name}.xml.gz').read_bytes()) if cache else fetch(name)
        chans, shows = read(raw, name, about == '1', now)
        if name == 'BEIN1': chans, shows = mend(chans, shows, games)
        shows, airs = live(shows, games)
        return name, land, chans, shows, [((g.start, g.name), id, s) for g, id, s in airs], ''
    except Exception as e: return name, land, {}, [], [], f'{type(e).__name__}: {e}'

def last(path, now):
    """What the last file had, per source, as far as it is still to come."""
    out = {}
    if not path or not Path(path).exists(): return out
    db = Path(path + '.tmp'); db.write_bytes(gzip.decompress(Path(path).read_bytes())); d = sqlite3.connect(db)
    for id, src, xml, names in d.execute('SELECT id, src, xml, names FROM chan'): out.setdefault(src, ({}, []))[0][xml] = names.split('\n')
    for src, *row in d.execute('SELECT c.src, c.xml, s.start, s.len, t.text, coalesce(a.text, ""), s.new FROM show s JOIN chan c ON c.id = s.chan JOIN text t ON t.id = s.title LEFT JOIN text a ON a.id = s.about WHERE s.start + s.len > ?', (now - PAST,)): out[src][1].append(tuple(row))
    d.close(); db.unlink()
    return out

def logos(path):
    if not path or not Path(path).exists(): return {}
    db = Path(path + '.tmp'); db.write_bytes(gzip.decompress(Path(path).read_bytes())); d = sqlite3.connect(db)
    out = {n: l for home, away, a, b in d.execute('SELECT home, away, homeLogo, awayLogo FROM game') for n, l in ((home, a), (away, b)) if l}
    d.close(); db.unlink(); return out

def write(path, parts, games, now):
    db = Path(path + '.tmp'); db.unlink(missing_ok=True); d = sqlite3.connect(db)
    d.executescript('''PRAGMA page_size = 4096; PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF;
        CREATE TABLE info(made INTEGER, note TEXT);
        CREATE TABLE chan(id INTEGER PRIMARY KEY, src TEXT, xml TEXT, land TEXT, names TEXT);
        CREATE TABLE text(id INTEGER PRIMARY KEY, text TEXT);
        CREATE TABLE show(chan INTEGER, start INTEGER, len INTEGER, title INTEGER, about INTEGER, new INTEGER, PRIMARY KEY(chan, start)) WITHOUT ROWID;
        CREATE TABLE game(id INTEGER PRIMARY KEY, start INTEGER, league TEXT, home TEXT, away TEXT, homeLogo TEXT, awayLogo TEXT);
        CREATE TABLE airs(game INTEGER, chan INTEGER, start INTEGER, PRIMARY KEY(game, chan)) WITHOUT ROWID;
        CREATE TABLE shown(game INTEGER, name TEXT, sure INTEGER);''')
    number = {(g.start, g.name): i for i, g in enumerate(games, 1)}
    d.executemany('INSERT INTO game VALUES(?, ?, ?, ?, ?, ?, ?)', ((number[g.start, g.name], g.start, g.league, g.home, g.away, *g.logos) for g in games))
    d.executemany('INSERT INTO shown VALUES(?, ?, ?)', ((number[g.start, g.name], n, bool(g.where)) for g in games for n in ([g.where] if g.where else RIGHTS.get(g.league, ()))))
    texts, n = {}, 0
    def text(s): return texts.setdefault(s, len(texts) + 1) if s else None
    for name, land, chans, shows, airs, _ in parts:
        ids = {}
        used = {s[0] for s in shows}
        for xml, names in chans.items():
            if xml in used: n += 1; ids[xml] = n; d.execute('INSERT INTO chan VALUES(?, ?, ?, ?, ?)', (n, name, xml, land, '\n'.join(names)))
        d.executemany('INSERT OR REPLACE INTO show VALUES(?, ?, ?, ?, ?, ?)', ((ids[x], s, l, text(t), text(a), new) for x, s, l, t, a, new in shows))
        d.executemany('INSERT OR IGNORE INTO airs VALUES(?, ?, ?)', ((number[g], ids[x], s) for g, x, s in airs))
    d.executemany('INSERT INTO text VALUES(?, ?)', ((i, s) for s, i in texts.items()))
    d.execute('INSERT INTO info VALUES(?, ?)', (now, ' '.join(p[0] for p in parts if p[-1])))
    d.commit(); d.execute('VACUUM'); d.close()
    Path(path).write_bytes(gzip.compress(db.read_bytes(), 9)); size = db.stat().st_size; db.unlink()
    return n, size

def teams(games):
    """Channels of a team ("NBA Philadelphia 76ers") show its games, "NBA Game 3" the third one of an American day, and the ON channels, whose guides only say "Football Match", what is really on."""
    chans, shows, day = {}, [], collections.Counter()
    long = {'NFL': 210, 'College Football': 210, 'MLB': 190}
    for g in games:
        ids = [t[0] for t in g.teams]
        for t in g.teams: chans[t[0]] = list(dict.fromkeys(t))
        if g.league == 'NBA': d = (g.start - 10 * 60) // 1440; day[d] += 1; id = f'NBA Game {day[d]}'; chans[id] = [id]; ids.append(id)
        shows += [(id, g.start - 10, long.get(g.league, 160), g.name, g.league, 2) for id in ids]
        if g.where.upper().startswith('ON SPORT'): id = g.where.upper(); chans[id] = [g.where]; shows.append((id, g.start - 10, 135, g.name, g.league, 2))
    return chans, shows

def main(out, old='', cache=''):
    now = int(time.time()) // 60; before = last(old, now); parts = []; games = matches(now); badges(games, logos(old))
    print(f'{len(games)} matches')
    with ProcessPoolExecutor(3) as ex:
        for name, land, chans, shows, airs, err in ex.map(source, [(*s, cache, now, games) for s in SOURCES]):
            had = before.get(name, ({}, []))
            if len(shows) < len(had[1]) / 2:   # better yesterday's guide for the days it still covers than none
                err = err or f'only {len(shows)} programmes'; chans, shows, airs = *had, []
            parts.append((name, land, chans, shows, airs, err))
            print(f'{name:12} {len(chans):5} channels {len(shows):7} programmes {len(airs):4} live matches', err, flush=True)
    parts.append(('MATCHES', 'games', *teams(games), [], ''))
    n, size = write(out, parts, games, now); total = sum(len(p[3]) for p in parts)
    print(f'{n} channels, {total} programmes, {size / 1e6:.1f} MB, packed {Path(out).stat().st_size / 1e6:.1f} MB, failed: {[p[0] for p in parts if p[-1]] or "none"}')
    if total < 100_000: sys.exit('too little to be right: the last file stays')

def check():
    assert minutes('20261230121500 +0100') == minutes('20261230111500 +0000') == minutes('20261230061500 -0500') == minutes('20261230111500')
    x = b'''<tv><channel id="A&amp;E.us"><display-name lang="en">A&amp;E  HD</display-name><display-name>A&amp;E HD</display-name></channel>
    <programme start="20261230120000 +0000" stop="20261230130000 +0000" channel="A&amp;E.us"><title lang="ar">x</title><title lang="en">Storage &amp; Wars</title><sub-title>Pilot</sub-title><desc>One. Two.</desc></programme>
    <programme start="20261230130000 +0000" stop="20261230130000 +0000" channel="A&amp;E.us"><title>no length</title></programme>
    <programme start="20261230130000 +0000" stop="20261230140000 +0000" channel="B.us"><title>unknown channel</title></programme></tv>'''
    now = minutes('20261230100000')
    c, s = read(x, 'X', True, now)
    assert c == {'A&E.us': ['A&E HD']} and s == [('A&E.us', now + 120, 60, 'Storage & Wars', 'Pilot · One. Two.', 0)], (c, s)
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        write(t + '/a.gz', [('X', 'us', c, s, [], '')], [], now); assert last(t + '/a.gz', now) == {'X': (c, s)}

    assert [bein(x)[:1] for x in ('beIN_SPORTS66_DIGITAL_Mono-01_EN.bein', 'NEW_beIN-SPORTS-MAX-05_AR.bein', 'beIN_SPORTS2_FRENCH_Digital_Mono_AR.bein', 'logos-_beINSPORTS8_AR.bein', 'beIN_SPORTS_XTRA_Digital_09_Bein.com_AR.bein', 'bein_SPORTS_FTA_DIGITAL_Mono_AR.bein')] == \
        [['beIN Sports 6'], ['beIN Sports Max 5'], ['beIN Sports 2 FRENCH'], ['beIN Sports 8'], [], ['beIN Sports']]
    def game(h, a, start, us=True, venue='Delta Center'):
        t = lambda n, side: {'homeAway': side, 'team': {'displayName': n, 'shortDisplayName': n.split()[-1], 'location': n.rsplit(' ', 1)[0], 'name': n.split()[-1]}}
        return Game('NBA', us, {'date': datetime.datetime.fromtimestamp(start * 60, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'), 'competitions': [{'competitors': [t(a, 'away'), t(h, 'home')], 'venue': {'fullName': venue}}]})
    games = [game('Utah Jazz', 'New York Knicks', now + 600), game('Dallas Mavericks', 'Miami Heat', now + 600, venue='Hall')]
    out, airs = live([('E', now + 600, 150, 'Live: NBA Basketball', 'From Delta Center in Salt Lake City.', 1), ('E', now + 600, 150, 'NBA Basketball', 'From Delta Center in Salt Lake City.', 1),
                      ('B', now + 570, 180, 'Miami vs Dallas', '2026', 0), ('B', now + 400, 150, 'Miami vs Dallas', '2026', 0)], games)
    assert [(o[3], o[4], o[5]) for o in out] == [('New York Knicks at Utah Jazz', 'NBA · From Delta Center in Salt Lake City.', 2), ('NBA Basketball', 'From Delta Center in Salt Lake City.', 1), ('Miami vs Dallas', '2026', 2), ('Miami vs Dallas', '2026', 0)], out
    assert [(g.home, i) for g, i, _ in airs] == [('Utah Jazz', 'E'), ('Dallas Mavericks', 'B')]
    assert [(o[3], o[5]) for o in live([('K', now, 60, t, '', 1) for t in ('Live with Kelly and Mark', 'LIVE: SportsCenter', 'Live NHL Hockey')], [])[0]] == [('Live with Kelly and Mark', 1), ('SportsCenter', 2), ('NHL Hockey', 2)]
    many = [game(f'City{i} Home{i}', f'Town{i} Away{i}', now + 100 * i) for i in range(12)]
    late = [(f'c{i}', g.start + 120 - 30 * (i % 2), 120, f'Town{i} vs City{i}', '', 0) for i, g in enumerate(many)]
    assert clock(late, many) == 120 and clock(late[:5], many) is None
    r = filgoal('''<div class="mc-block"> <h6 style="margin-bottom:0"><span>كأس مصر</span></h6> <div class="cin_cntnr"> <img src="//x.com/Photos/Team/Medium/2.png"> <strong>الزمالك</strong> <img src="//x.com/Photos/Team/Medium/150.png"> <strong>الشرقية إنبي</strong>
        <span><svg><use xlink:href="#fb_screen"></use></svg>On Sport</span> <span> 31-07-2026 - 15:00 </span></div> <div class="cin_cntnr"><strong>البنك الأهلي</strong><strong>نادي جديد</strong> 31-12-2026 - 17:00</div></div>
        <div class="mc-block"><h6><span>الدوري الإيطالي</span></h6><div class="cin_cntnr"><strong>a</strong><strong>b</strong> 31-12-2026 - 17:00</div></div>''')
    assert [(g.start, g.name, g.where, g.logos) for g in r] == [(minutes('20260731120000'), 'Zamalek vs ENPPI', 'On Sport', ['https://x.com/Photos/Team/Medium/2.png', 'https://x.com/Photos/Team/Medium/150.png']), (minutes('20261231150000'), 'National Bank vs نادي جديد', '', ['', ''])]
    assert not r[0].on('zamalek vs pyramids') and r[0].on('zamalek vs enppi') and not r[1].on('national bank'), 'a name in other letters fits everywhere'
    assert teams(r)[1][-1] == ('ON SPORT', minutes('20260731120000') - 10, 135, 'Zamalek vs ENPPI', 'Egypt Cup', 2)
    badges(r, {'National Bank': 'known'}, 0); assert r[1].logos == ['known', '']

if __name__ == '__main__':
    check()
    if len(sys.argv) > 1: main(*sys.argv[1:])
