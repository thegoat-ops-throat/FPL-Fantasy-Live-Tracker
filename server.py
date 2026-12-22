"""Touchline 2.0 — FPL Draft public tracker (standard library only).

Run: python server.py. On Render: Start Command = python server.py.
No FPL account password or API key is needed for public Draft endpoints.
"""
import json
from urllib.parse import urlsplit, parse_qs, urlparse
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from projection_model import prediction

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'scores.json'
CONFIG = ROOT / 'config.json'
EXTERNAL_INPUTS = ROOT / 'external_projection_inputs.json'
BASE = 'https://draft.premierleague.com/api'
FPL_BASE = 'https://fantasy.premierleague.com/api'
HISTORICAL_FETCH_BATCH = 12
MANAGERS = [
    {'name': 'Saul', 'team': 'Saulitos', 'id': 393832},
    {'name': 'Albert', 'team': 'gospurs', 'id': 365375},
    {'name': 'Eddy', 'team': "It's called soccer", 'id': 372793},
    {'name': 'Daviel', 'team': 'LIVERPOOL', 'id': 372999},
    {'name': 'Jaden', 'team': 'gooner', 'id': 365166},
    {'name': 'Andrew', 'team': 'Bleed Blue', 'id': 372608},
]
# Only used if the old GW7 public API is inaccessible; clearly identified as a snapshot.
GW7_SCREENSHOT = {'Saul': 61, 'Albert': 54, 'Eddy': 43, 'Daviel': 34, 'Jaden': 46, 'Andrew': 37}
SCORING_VERSION = 4
REFRESH_SECONDS = 300
HISTORY_REFRESH_SECONDS = 6 * 3600
FETCH_TIMEOUT = 16
state_lock = threading.RLock()
# Cached from the ordinary five-minute data worker. The leaderboard HTTP request
# must never start multiple upstream calls: Render can terminate such requests
# before a complete JSON response reaches the browser.
player_data_lock = threading.RLock()
player_bootstrap_cache = None
player_live_cache = {}



def default_state():
    return {
        'scoring_version': SCORING_VERSION,
        'updated_at': None, 'status': 'Connecting to Fantasy Premier League Draft…',
        'source': 'Fantasy Premier League Draft', 'gameweek': 8,
        'managers': MANAGERS, 'scores': {}, 'players': {},
        'score_sources': {}, 'week_status': {}, 'rounds': {}, 'history': [],
        'provisional': True, 'waivers': {'source': 'unavailable', 'order': []},
        'history_updated_at': None, 'history_errors': [], 'club_results': {}, 'projection_method': 'recent-and-past-seasons-weighted-v4',
        'historical_seasons': {}, 'historical_checked': {}, 'historical_fetch_status': 'Not checked',
        'projection_sources': ['FPL Draft'],
        'free_agents': {'complete': False, 'players': [], 'note': 'Waiting for current league squads.'},
    }


def load():
    if STATE.exists():
        try:
            result = json.loads(STATE.read_text(encoding='utf-8'))
            if isinstance(result, dict):
                # Previous builds could double-apply official auto-subs. Clear
                # all derived scores rather than continue showing bad history.
                if result.get('scoring_version') != SCORING_VERSION:
                    return default_state()
                merged = default_state()
                merged.update(result)
                return merged
        except (OSError, ValueError):
            pass
    return default_state()


def save(data):
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    tmp.replace(STATE)


def fetch(path):
    req = urllib.request.Request(
        BASE + path, headers={
            'User-Agent': 'Mozilla/5.0 (compatible; Touchline/2.0; personal-league)',
            'Accept': 'application/json',
        }
    )
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as response:
        return json.load(response)


def rows(value):
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        return [x for x in value.values() if isinstance(x, dict)]
    return []


def safe_int(value, fallback=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def event_info(bootstrap):
    raw = bootstrap.get('events', {})
    data = rows(raw.get('data', [])) if isinstance(raw, dict) else rows(raw)
    current = safe_int(raw.get('current')) if isinstance(raw, dict) else 0
    if not current:
        now = datetime.now(timezone.utc)
        passed = []
        for e in data:
            deadline = e.get('deadline_time')
            if not deadline:
                continue
            try:
                if datetime.fromisoformat(deadline.replace('Z', '+00:00')) <= now:
                    passed.append(safe_int(e.get('id')))
            except ValueError:
                continue
        current = max(passed or [1])
    current = max(1, min(current, 38))
    return current, {safe_int(e.get('id')): e for e in data}


def player_index(bootstrap):
    result = {}
    for p in rows(bootstrap.get('elements', [])):
        pid = safe_int(p.get('id'))
        if not pid:
            continue
        name = p.get('web_name') or p.get('name') or ' '.join(
            str(p.get(k, '')).strip() for k in ('first_name', 'second_name')
        ).strip() or f'Player {pid}'
        result[pid] = {
            'name': name,
            'code': safe_int(p.get('code')),
            'club_id': safe_int(p.get('team')),
            'position_type': safe_int(p.get('element_type')),
            'shirt_number': safe_int(p.get('shirt_number')),
            'availability': str(p.get('status') or 'a'),
            'injury_news': str(p.get('news') or ''),
            'chance_next': p.get('chance_of_playing_next_round'),
            'auto_form': p.get('form'), 'auto_xg': p.get('expected_goals'),
            'auto_xa': p.get('expected_assists'),
            'auto_minutes': p.get('minutes'), 'auto_points_per_game': p.get('points_per_game'),
        }
    return result


def club_index(bootstrap):
    return {safe_int(t.get('id')): {
        'short': t.get('short_name') or t.get('name') or '—',
        'name': t.get('name') or '',
    } for t in rows(bootstrap.get('teams', []))}


def fixtures_index(live, gw):
    fixtures = rows(live.get('fixtures', [])) if isinstance(live, dict) else []
    if not any('team_h' in f and 'team_a' in f for f in fixtures):
        try:
            response = fetch(f'/fixtures/?event={gw}')
            fixtures = rows(response.get('fixtures', [])) if isinstance(response, dict) else rows(response)
        except (urllib.error.URLError, ValueError, TypeError):
            pass
    result = {}
    for f in fixtures:
        home, away = safe_int(f.get('team_h')), safe_int(f.get('team_a'))
        if not home or not away:
            continue
        info = {
            'home': home, 'away': away,
            'started': bool(f.get('started')),
            'finished': bool(f.get('finished') or f.get('finished_provisional')),
            'kickoff': f.get('kickoff_time'),
            'home_score': f.get('team_h_score'), 'away_score': f.get('team_a_score'),
        }
        result.setdefault(home, []).append(info)
        result.setdefault(away, []).append(info)
    return result


def fixture_display(club_id, by_club, clubs):
    items = by_club.get(club_id, [])
    if not items:
        return {'opponent': 'Fixture TBD', 'match_status': 'unknown'}
    texts = []
    for f in items:
        opponent = f['away'] if f['home'] == club_id else f['home']
        venue = 'H' if f['home'] == club_id else 'A'
        texts.append(f"{clubs.get(opponent, {}).get('short', '—')} ({venue})")
    if any(f['started'] and not f['finished'] for f in items):
        status = 'live'
    elif all(f['finished'] for f in items):
        status = 'finished'
    elif not any(f['started'] for f in items):
        status = 'upcoming'
    else:
        status = 'upcoming'  # One match finished, another still upcoming (double GW)
    return {'opponent': ' · '.join(texts), 'match_status': status}


def extract_confirmed_subs(payload):
    raw = payload.get('subs', [])
    if not isinstance(raw, list):
        return []
    result = []
    for sub in raw:
        if not isinstance(sub, dict):
            continue
        incoming = safe_int(sub.get('element_in') or sub.get('in'))
        outgoing = safe_int(sub.get('element_out') or sub.get('out'))
        if incoming and outgoing:
            result.append({'in_id': incoming, 'out_id': outgoing, 'type': 'confirmed'})
    return result


def projected_subs(roster):
    """Formation-aware possibilities only when both involved fixtures have ended.

    Follow bench order. 1 GK, 3-5 DEF, 2-5 MID, 1-3 FWD.
    Do not treat this estimate as the Draft engine's final decision.
    """
    starters = [p for p in roster if p['position'] <= 11]
    bench = sorted((p for p in roster if p['position'] > 11), key=lambda x: x['position'])
    counts = {k: sum(p['position_type'] == k for p in starters) for k in range(1, 5)}
    taken = set()
    output = []
    for original in starters:
        if original['minutes'] != 0 or original['match_status'] != 'finished':
            continue
        typ = original['position_type']
        if typ not in (1, 2, 3, 4):
            continue
        for candidate in bench:
            new_type = candidate['position_type']
            if candidate['id'] in taken or candidate['minutes'] <= 0 or candidate['match_status'] != 'finished':
                continue
            if typ == 1 and new_type != 1:
                continue
            if typ != 1 and new_type == 1:
                continue
            test = dict(counts)
            test[typ] -= 1
            test[new_type] += 1
            if not (test[1] == 1 and 3 <= test[2] <= 5 and 2 <= test[3] <= 5 and 1 <= test[4] <= 3):
                continue
            taken.add(candidate['id'])
            counts = test
            output.append({'in_id': candidate['id'], 'out_id': original['id'], 'type': 'projected'})
            break
    return output


def week_data(gw, bootstrap, events, players_db, clubs_db):
    live = fetch(f'/event/{gw}/live')
    if isinstance(live, dict) and live.get('elements'):
        with player_data_lock:
            player_live_cache[gw] = live
    elements = live.get('elements', {}) if isinstance(live, dict) else {}
    if not isinstance(elements, (list, dict)):
        raise ValueError(f'GW{gw}: no Draft live player points')
    if isinstance(elements, list):
        elements = {str(item.get('id')): item for item in elements if isinstance(item, dict)}
    by_club = fixtures_index(live, gw)
    scores = {}
    player_lists = {}
    sources = {}
    for m in MANAGERS:
        name = m['name']
        payload = fetch(f"/entry/{m['id']}/event/{gw}")
        picks = payload.get('picks') if isinstance(payload, dict) else None
        if not isinstance(picks, list) or len(picks) != 15:
            raise ValueError(f'GW{gw}: {name} lineup not yet available')
        roster = []
        for pick in sorted(picks, key=lambda p: safe_int(p.get('position'))):
            pid = safe_int(pick.get('element'))
            pos = safe_int(pick.get('position'))
            details = players_db.get(pid, {})
            live_stats = elements.get(str(pid), {}).get('stats', {})
            pts = live_stats.get('total_points')
            if not isinstance(pts, int):
                raise ValueError(f'GW{gw}: no Draft points for player {pid}')
            fixture = fixture_display(details.get('club_id'), by_club, clubs_db)
            roster.append({
                'id': pid, 'position': pos, 'club_id': details.get('club_id', 0),
                'name': details.get('name', f'Player {pid}'),
                'club': clubs_db.get(details.get('club_id'), {}).get('short', '—'),
                'position_type': details.get('position_type', 0),
                'shirt_number': details.get('shirt_number', 0),
                'points': pts,
                'minutes': safe_int(live_stats.get('minutes')),
                'multiplier': safe_int(pick.get('multiplier', 1)),
                'injury_status': details.get('availability','a') if gw == event_info(bootstrap)[0] else 'historical',
                'injury_news': details.get('injury_news','') if gw == event_info(bootstrap)[0] else '',
                'chance_next': details.get('chance_next') if gw == event_info(bootstrap)[0] else None,
                'auto_form': details.get('auto_form'), 'auto_xg': details.get('auto_xg'),
                'auto_xa': details.get('auto_xa'),
                'auto_minutes': details.get('auto_minutes'),
                'auto_points_per_game': details.get('auto_points_per_game'),
                'yellow_cards': safe_int(live_stats.get('yellow_cards')),
                'red_cards': safe_int(live_stats.get('red_cards')),
                'goals': safe_int(live_stats.get('goals_scored')),
                'assists': safe_int(live_stats.get('assists')),
                'clean_sheets': safe_int(live_stats.get('clean_sheets')),
                'bonus': safe_int(live_stats.get('bonus')),
                'starts': safe_int(live_stats.get('starts')),
                'expected_goals': live_stats.get('expected_goals'),
                'expected_assists': live_stats.get('expected_assists'),
                **fixture,
            })
        # TOUCHLINE RULE: only the eleven players in positions 1–11 score.
        # Bench points never enter the team total, even if the API reports
        # confirmed auto-substitutions or an entry_history official total.
        # Subs remain informational in the lineup panel.
        substitutions = extract_confirmed_subs(payload)
        total = sum(p['points'] for p in roster if 1 <= p['position'] <= 11)
        source = 'starting_xi_only'
        if not substitutions:
            substitutions = projected_subs(roster)
        scores[name] = total
        sources[name] = source
        player_lists[name] = {'roster': roster, 'subs': substitutions}
    meta = events.get(gw, {})
    return scores, player_lists, sources, {
        'finished': bool(meta.get('finished')),
        'deadline': meta.get('deadline_time'),
        'fixtures_known': bool(by_club),
        'fixture_results': [f for club, ff in by_club.items() for f in ff if f['home'] == club],
    }


def update_summaries(state):
    # GW1-2, GW3-4, ... independent of the GW7-8 starting point for the original scoreboard.
    max_week = max(1, safe_int(state.get('gameweek'), 1))
    rounds = []
    for first in range(1, max_week + 1, 2):
        second = first + 1
        week1 = state['scores'].get(str(first), {})
        week2 = state['scores'].get(str(second), {})
        completed = bool(state['week_status'].get(str(second), {}).get('finished'))
        verified = all(
            state['score_sources'].get(str(w), {}).get(m['name']) in
            ('starting_xi_only',)
            for w in (first, second) for m in MANAGERS
        )
        standings = []
        for manager in MANAGERS:
            name = manager['name']
            a = week1.get(name)
            b = week2.get(name)
            available = int(isinstance(a, int)) + int(isinstance(b, int))
            standings.append({
                'name': name, 'team': manager['team'], 'gw1': a, 'gw2': b,
                'total': (a or 0) + (b or 0) if available else None,
                'complete': available == 2,
            })
        standings.sort(key=lambda x: (not x['complete'], -(x['total'] or 0), x['name']))
        rounds.append({
            'label': f'GW{first}–GW{second}', 'first': first, 'second': second,
            'finished': completed, 'verified': verified,
            'has_both': all(x['complete'] for x in standings),
            'standings': standings,
        })
    state['rounds'] = {r['label']: r for r in rounds}
    state['history'] = [r['label'] for r in rounds if r['finished'] and r['has_both']]
    overall = []
    for manager in MANAGERS:
        name = manager['name']
        vals = [state['scores'].get(str(g), {}).get(name) for g in range(1, max_week + 1)]
        count = sum(isinstance(value, int) for value in vals)
        overall.append({
            'name': name, 'team': manager['team'], 'total': sum(v for v in vals if isinstance(v, int)),
            'weeks_found': count, 'weeks_expected': max_week, 'complete': count == max_week,
        })
    overall.sort(key=lambda x: (-x['total'], x['name']))
    # Movement inside the biweekly round: rank after week 1 vs rank after week 2.
    for r in rounds:
        previous = sorted([x for x in r['standings'] if isinstance(x['gw1'],int)], key=lambda x:(-x['gw1'], x['name']))
        old_ranks = {x['name']: i+1 for i,x in enumerate(previous)}
        for i,x in enumerate(r['standings']):
            x['previous_rank'] = old_ranks.get(x['name'])
            x['rank_change'] = x['previous_rank']-(i+1) if x['previous_rank'] is not None and x['complete'] else None
            x['week_change'] = (x['gw2']-x['gw1']) if isinstance(x['gw1'],int) and isinstance(x['gw2'],int) else None
    state['rounds'] = {r['label']: r for r in rounds}
    previous_overall = []
    for m in MANAGERS:
        vals = [state['scores'].get(str(g),{}).get(m['name']) for g in range(1,max_week)]
        if all(isinstance(v,int) for v in vals) and len(vals)==max_week-1:
            previous_overall.append({'name':m['name'],'total':sum(vals)})
    old_positions = {x['name']:i+1 for i,x in enumerate(sorted(previous_overall,key=lambda x:(-x['total'],x['name'])))} if len(previous_overall)==len(MANAGERS) else {}
    for i,x in enumerate(overall):
        x['previous_rank'] = old_positions.get(x['name']) if x['complete'] else None
        x['rank_change'] = x['previous_rank']-(i+1) if x['previous_rank'] is not None else None
        x['current_week_points']=state['scores'].get(str(max_week),{}).get(x['name'])
    state['overall'] = overall


def load_config():
    try:
        return json.loads(CONFIG.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def waiver_data(config, state=None):
    # Do not invent an official waiver order from league rank: priority shifts on successful claims.
    # Standings-relative priority is NOT guaranteed to equal the official rotating waiver queue.
    # Only use fully loaded season data; otherwise display the supplied historical snapshot.
    if config.get('waiver_mode') == 'standings_reverse':
        overall=(state or {}).get('overall',[])
        if len(overall)==len(MANAGERS) and all(x.get('complete') for x in overall):
            ordered=sorted(overall,key=lambda x:(x['total'],x['name']))
            return {'source':'standings_computed','order':[x['name'] for x in ordered],
                'note':'Automatic inverse ranking from Touchline XI-only season totals; not confirmed official waiver processing priority.'}
        snapshot=config.get('standings_snapshot',{})
        if len(snapshot)==len(MANAGERS) and all(m['name'] in snapshot for m in MANAGERS):
            ordered=sorted(MANAGERS,key=lambda m:(safe_int(snapshot[m['name']]),m['name']))
            return {'source':'standings_snapshot','order':[m['name'] for m in ordered],
                'note':'Based on supplied historical league standings. Updates when complete season data becomes available; not the confirmed live waiver queue.'}
    manual = config.get('waiver_order', [])
    names = {m['name'] for m in MANAGERS}
    if (isinstance(manual, list) and len(manual) == len(names)
            and set(manual) == names):
        return {'source': 'manual', 'order': manual, 'note': str(config.get('waiver_order_note', 'Commissioner-configured waiver order.'))}
    league_id = safe_int(config.get('league_id'))
    if league_id:
        try:
            data = fetch(f'/league/{league_id}/details')
            candidate = data.get('waiver_order') or data.get('waiver_priority')
            if isinstance(candidate, list):
                by_entry = {m['id']: m['name'] for m in MANAGERS}
                mapped = []
                for value in candidate:
                    entry = safe_int(value.get('entry_id', value.get('entry')) if isinstance(value, dict) else value)
                    if entry in by_entry:
                        mapped.append(by_entry[entry])
                if len(mapped) == len(names) and set(mapped) == names:
                    return {'source': 'league_api', 'order': mapped}
        except (urllib.error.URLError, ValueError, TypeError):
            pass
    return {'source': 'unavailable', 'order': []}







def fetch_public_fpl(path, timeout=9):
    req = urllib.request.Request(FPL_BASE + path, headers={
        'User-Agent': 'Mozilla/5.0 (compatible; TouchlineHistory/3.0)',
        'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def fetch_past_seasons(player_db, current):
    """Best-effort prior-season player summary refresh.

    Uses player CODE to match Draft and main FPL IDs. IDs can differ, so
    we never equate them without this match. Missing history stays missing.
    Limits per cycle and caches checked results to avoid hammering the API.
    """
    with state_lock:
        state = load()
        checked = state.get('historical_checked', {})
        active = state.get('players', {}).get(str(current), {})
        ids = {p.get('id') for team in active.values() for p in team.get('roster', [])}
        now = time.time()
        pending = [pid for pid in ids if safe_int(pid) in player_db
                   and (now - float(checked.get(str(pid), 0))) > 3 * 24 * 3600]
    if not pending:return
    try:
        main = fetch_public_fpl('/bootstrap-static/', timeout=14)
        code_map = {safe_int(x.get('code')): safe_int(x.get('id'))
                    for x in rows(main.get('elements', []))
                    if safe_int(x.get('code')) and safe_int(x.get('id'))}
    except (ValueError, TypeError, urllib.error.URLError, OSError) as exc:
        with state_lock:
            state=load();state['historical_fetch_status']='Past seasons unavailable: '+str(exc)[:90];save(state)
        return
    todo=[]
    unmatched=[]
    for pid in sorted(pending)[:HISTORICAL_FETCH_BATCH]:
        code=safe_int(player_db[pid].get('code'))
        main_id=code_map.get(code)
        if main_id:todo.append((pid,main_id))
        else:unmatched.append(pid)
    def get(entry):
        pid,main_id=entry
        payload=fetch_public_fpl(f'/element-summary/{main_id}/', timeout=9)
        history=payload.get('history_past', [])
        return pid,history if isinstance(history,list) else []
    successes={};failures=[]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures=[pool.submit(get,x) for x in todo]
        for f in as_completed(futures):
            try:
                pid, history=f.result();successes[str(pid)]=history
            except Exception:
                failures.append(True)
    with state_lock:
        state=load();existing=state.setdefault('historical_seasons',{})
        last=state.setdefault('historical_checked',{})
        for pid,hist in successes.items():existing[pid]=hist;last[pid]=now
        for pid in unmatched:last[str(pid)]=now
        state['historical_fetch_status']=f'Past seasons matched for {len(successes)} players this pass; {len(failures)} fetch failures.'
        # Recalculate current players using newly retrieved historic seasons.
        for team in state.get('players',{}).get(str(current),{}).values():
            team['projections']=prediction(state,current,team.get('roster',[]),external_projection_inputs())
        save(state)


def external_projection_inputs():
    """Merge optional manual inputs with a permissioned HTTPS JSON feed.

    Feed schema: {"players":[{"player_id":123,...}]}.
    Never query FotMob/Transfermarkt pages directly. Feed URL is operator-supplied
    and should point to a provider/API you are authorized to use.
    """
    result = {}
    if EXTERNAL_INPUTS.exists():
        try:
            raw = json.loads(EXTERNAL_INPUTS.read_text(encoding='utf-8'))
            items = raw.get('players', []) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and safe_int(item.get('player_id')) > 0:
                        result[safe_int(item['player_id'])] = dict(item)
        except (OSError, ValueError, TypeError):
            pass
    # Optional feed: only read once per process refresh call. Fail closed to manual.
    url = os.environ.get('TOUCHLINE_EXTERNAL_FEED_URL','').strip()
    if url:
        parts = urlsplit(url)
        if parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password:
            try:
                req = urllib.request.Request(url, headers={
                    'User-Agent':'Touchline/2.7 (league projections)', 'Accept':'application/json'})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if 'json' not in resp.headers.get('Content-Type',''):
                        raise ValueError('Feed did not serve JSON')
                    data = resp.read(512_001)
                    if len(data)>512_000:
                        raise ValueError('Feed too large')
                payload = json.loads(data)
                entries = payload.get('players', []) if isinstance(payload,dict) else []
                if isinstance(entries,list):
                    for item in entries[:1000]:
                        if isinstance(item,dict) and safe_int(item.get('player_id'))>0:
                            pid=safe_int(item['player_id'])
                            result[pid]={**result.get(pid,{}),**item}
            except (ValueError,TypeError,urllib.error.URLError,OSError):
                pass
    return {'players':list(result.values())}


def verified_briefings():
    """Optional commissioner-curated briefings; never scraped or AI-invented."""
    path = ROOT / 'press_conferences.json'
    if not path.exists():
        return {}
    try:
        records = json.loads(path.read_text(encoding='utf8'))
        if not isinstance(records, list):
            return {}
        result = {}
        for record in records:
            if not isinstance(record, dict):
                continue
            pid = safe_int(record.get('player_id'))
            url = str(record.get('source_url',''))
            date = str(record.get('date',''))
            if not pid or not url.startswith('https://') or not date or not record.get('headline'):
                continue
            result[pid] = {'headline':str(record['headline'])[:240],
                           'date':date[:20], 'source_url':url[:600]}
        return result
    except (OSError, ValueError, TypeError):
        return {}

def refresh_one(gw, bootstrap, events, player_db, clubs):
    scores, players, sources, info = week_data(gw, bootstrap, events, player_db, clubs)
    briefings = verified_briefings()
    external_inputs = external_projection_inputs()
    for manager,team in players.items():
        for player in team['roster']:
            if player['id'] in briefings and gw == event_info(bootstrap)[0]:
                player['press_briefing'] = briefings[player['id']]
    with state_lock:
        state = load()
        state['scores'][str(gw)] = scores
        state['players'][str(gw)] = players
        state['score_sources'][str(gw)] = sources
        state['week_status'][str(gw)] = info
        state['club_results'][str(gw)] = info.get('fixture_results', [])
        for manager, team in players.items():
            team['projections'] = prediction(state, gw, team['roster'], external_inputs)
        update_summaries(state)
        state['waivers'] = waiver_data(load_config(), state)
        save(state)




def refresh_free_agents(current, player_db, clubs):
    """All players absent from the six tracked current Draft squads.

    No official league-wide free-agent status is asserted: a claim or transfer
    made since the Gameweek snapshot may change real availability.
    """
    with state_lock:
        state = load()
        def complete_squads(teams):
            return all(isinstance(teams.get(m['name'], {}).get('roster'), list)
                       and len(teams[m['name']]['roster']) == 15 for m in MANAGERS)
        snapshot_gw = current
        teams = state.get('players', {}).get(str(current), {})
        if not complete_squads(teams):
            # Use the newest *complete* snapshot as a clearly dated fallback;
            # never infer availability from partial squads.
            for old_gw in sorted((safe_int(k) for k in state.get('players', {})
                                  if safe_int(k) <= current), reverse=True):
                old_teams = state['players'].get(str(old_gw), {})
                if complete_squads(old_teams):
                    teams, snapshot_gw = old_teams, old_gw
                    break
        if not complete_squads(teams):
            state['free_agents'] = {'gameweek': current, 'players': [], 'complete': False,
                                    'note': 'No full six-manager squad snapshot yet. Check /api/diagnostics for details.'}
            save(state)
            return
        owned = {safe_int(p.get('id')) for m in MANAGERS
                 for p in teams[m['name']]['roster']}
        fixture_rows = state.get('club_results', {}).get(str(current), [])
        by_club = {}
        for match in fixture_rows:
            if not isinstance(match, dict):
                continue
            for club in (match.get('home'), match.get('away')):
                if club:
                    by_club.setdefault(club, []).append(match)
        candidates = []
        for pid, item in player_db.items():
            if pid in owned or item['position_type'] not in (1, 2, 3, 4):
                continue
            fixture = fixture_display(item.get('club_id'), by_club, clubs)
            candidates.append({
                'id': pid, 'name': item['name'], 'club_id': item['club_id'],
                'club': clubs.get(item['club_id'], {}).get('short', '—'),
                'position_type': item['position_type'],
                'injury_status': item['availability'], 'injury_news': item['injury_news'],
                'chance_next': item['chance_next'],
                'auto_form': item['auto_form'], 'auto_points_per_game': item['auto_points_per_game'],
                'auto_minutes': item['auto_minutes'], **fixture,
            })
        estimates = {x['id']: x for x in prediction(state, current, candidates, external_projection_inputs())}
        for player in candidates:
            projected = estimates.get(player['id'], {})
            player['projected_points'] = projected.get('projected_points')
            player['confidence_percent'] = projected.get('confidence_percent')
            player['sample_games'] = projected.get('sample_games')
            player['matchup_adjustment_percent'] = projected.get('matchup_adjustment_percent')
            player['avg_recent'] = projected.get('avg_recent')
        candidates.sort(key=lambda x: (x['projected_points'] is None,
                                        -(x['projected_points'] or 0), x['name'].casefold()))
        state['free_agents'] = {
            'gameweek': snapshot_gw, 'complete': True,
            'updated_at': datetime.now(timezone.utc).isoformat(),
            'tracked_squads': len(MANAGERS), 'owned_count': len(owned),
            'players': candidates,
            'note': (f'Based on GW{snapshot_gw} complete squad snapshot (current is GW{current}); potentially outdated. ' if snapshot_gw != current else 'Based on the current Gameweek squad snapshot. ') + 'Not official live availability; verify before claiming.',
        }
        save(state)


def worker():
    last_history = 0
    while True:
        try:
            bootstrap = fetch('/bootstrap-static')
            with player_data_lock:
                global player_bootstrap_cache
                player_bootstrap_cache = bootstrap
            current, events = event_info(bootstrap)
            player_db, clubs = player_index(bootstrap), club_index(bootstrap)
            with state_lock:
                state = load()
                state['gameweek'] = current
                state['managers'] = MANAGERS
                update_summaries(state)
                state['waivers'] = waiver_data(load_config(), state)
                state['projection_sources'] = ['FPL Draft', 'Optional external inputs']
                save(state)
            # Current first: all six managers appear quickly after a Render cold start.
            refresh_one(current, bootstrap, events, player_db, clubs)
            refresh_free_agents(current, player_db, clubs)
            with state_lock:
                state = load()
                state['updated_at'] = datetime.now(timezone.utc).isoformat()
                state['status'] = 'Live Draft XI-only points loaded (bench excluded)'
                state['provisional'] = not bool(state['week_status'].get(str(current), {}).get('finished'))
                save(state)
            if time.time() - last_history >= HISTORY_REFRESH_SECONDS:
                errors = []
                # Rebuild archives from the public API on cold start, no permanent disk required.
                # Recheck only missing/unfinished weeks on later passes.
                for gw in range(1, current):
                    with state_lock:
                        state = load()
                        already_final = bool(state['week_status'].get(str(gw), {}).get('finished'))
                        populated = bool(state['scores'].get(str(gw)))
                    if already_final and populated:
                        continue
                    try:
                        refresh_one(gw, bootstrap, events, player_db, clubs)
                    except Exception as exc:
                        errors.append(f'GW{gw}: {str(exc)[:90]}')
                with state_lock:
                    state = load()
                    state['history_updated_at'] = datetime.now(timezone.utc).isoformat()
                    state['history_errors'] = errors
                    update_summaries(state)
                    for manager, team in state.get('players',{}).get(str(current),{}).items():
                        team['projections'] = prediction(state, current, team.get('roster',[]), external_projection_inputs())
                    save(state)
                last_history = time.time()
                refresh_free_agents(current, player_db, clubs)
            # Best-effort history: current scores remain available even if FPL history fails.
            fetch_past_seasons(player_db, current)
        except Exception as exc:
            with state_lock:
                state = load()
                state['status'] = f'Update failed; showing last available data: {str(exc)[:140]}'
                save(state)
        time.sleep(REFRESH_SECONDS)



# Leaderboard cache is only a performance optimization; historical weeks are fetched from
# official Draft event endpoints, not invented from latest-week projections.
_leaderboard_cache = {}
_leaderboard_lock = threading.Lock()

def player_leaderboard_payload(gw):
    with state_lock:
        state = load()
        current = safe_int(state.get('gameweek'), 1)
        if not (1 <= gw <= current <= 38):
            raise ValueError('Choose a Gameweek from 1 through the current Gameweek')
        known = state.get('players', {})
        league_rosters = known.get(str(gw), {})
        if len(league_rosters) < len(MANAGERS):
            available = sorted((safe_int(k) for k in known if safe_int(k) <= current), reverse=True)
            league_rosters = next((known[str(k)] for k in available if all(
                len(known[str(k)].get(m['name'], {}).get('roster', [])) == 15 for m in MANAGERS)), {})
        owners = {safe_int(pl.get('id')): m['name'] for m in MANAGERS
                  for pl in league_rosters.get(m['name'], {}).get('roster', [])}
        current_pool = state.get('free_agents', {}).get('players', [])
        pool_lookup = {safe_int(pl.get('id')): pl for pl in current_pool}
        current_teams = known.get(str(current), {})
        roster_lookup = {}
        for name, team in current_teams.items():
            predictions = {safe_int(pr.get('id')): pr for pr in team.get('projections', [])}
            for pl in team.get('roster', []):
                roster_lookup[safe_int(pl.get('id'))] = (pl, predictions.get(safe_int(pl.get('id')), {}))
    import time
    now = time.monotonic()
    with _leaderboard_lock:
        cached = _leaderboard_cache.get(gw)
        if cached and now-cached[0] < (120 if gw == current else 3600):
            return cached[1]
    # Fail fast with a complete JSON error while the background worker loads.
    # In particular, do not hold an HTTP request open on two remote Draft calls.
    with player_data_lock:
        bootstrap = player_bootstrap_cache
        live = player_live_cache.get(gw)
    if not isinstance(bootstrap, dict):
        raise RuntimeError('Player database is still loading. Try again shortly.')
    if not isinstance(live, dict):
        raise RuntimeError(f'GW{gw} player data is still loading. Try again shortly.')
    players_db, clubs = player_index(bootstrap), club_index(bootstrap)
    elements = live.get('elements', {}) if isinstance(live, dict) else {}
    if isinstance(elements, list):
        elements = {str(x.get('id')): x for x in elements if isinstance(x, dict)}
    if not isinstance(elements, dict) or not elements:
        raise ValueError(f'Official GW{gw} player data is not yet available')
    # Cached fixture results are stored with each completed/current GW refresh.
    # Avoid fixtures_index() here because it can make another slow API request.
    with state_lock:
        saved_fixtures = load().get('club_results', {}).get(str(gw), [])
    fixture_rows = rows(live.get('fixtures', []))
    if not fixture_rows:
        fixture_rows = rows(saved_fixtures)
    fixture_by_club = {}
    for fixture in fixture_rows:
        home, away = safe_int(fixture.get('team_h') or fixture.get('home')), safe_int(fixture.get('team_a') or fixture.get('away'))
        if not home or not away:
            continue
        item = {'home':home, 'away':away, 'started':bool(fixture.get('started')),
                'finished':bool(fixture.get('finished') or fixture.get('finished_provisional'))}
        fixture_by_club.setdefault(home, []).append(item)
        fixture_by_club.setdefault(away, []).append(item)
    matches = []
    seen = set()
    for fixture_list in fixture_by_club.values():
        for fixture in fixture_list:
            key = (fixture['home'], fixture['away'])
            if key not in seen:
                seen.add(key)
                matches.append({'home': fixture['home'], 'away': fixture['away'],
                                'home_short': clubs.get(fixture['home'], {}).get('short', '—'),
                                'away_short': clubs.get(fixture['away'], {}).get('short', '—')})
    entries = []
    for pid, info in players_db.items():
        if info['position_type'] not in (1,2,3,4):
            continue
        live_info = elements.get(str(pid), {})
        stats = live_info.get('stats', {}) if isinstance(live_info, dict) else {}
        extra = pool_lookup.get(pid, {})
        roster, prediction = roster_lookup.get(pid, ({}, {}))
        fixture = fixture_display(info['club_id'], fixture_by_club, clubs)
        entries.append({
            'id':pid,'name':info['name'],'position_type':info['position_type'],
            'club':clubs.get(info['club_id'],{}).get('short','—'), 'club_id':info['club_id'],
            'owner':owners.get(pid, 'Free agent*'),
            'gw_points':stats.get('total_points') if isinstance(stats.get('total_points'),int) else None,
            'gw_minutes':safe_int(stats.get('minutes')),
            'auto_form': info.get('auto_form'), 'auto_points_per_game': info.get('auto_points_per_game'),
            'auto_minutes':info.get('auto_minutes'),'auto_xg':info.get('auto_xg'),'auto_xa':info.get('auto_xa'),
            'injury_status':info.get('availability'),'injury_news':info.get('injury_news'),
            'chance_next':info.get('chance_next'),
            'projected_points':prediction.get('projected_points', extra.get('projected_points')),
            'avg_recent':prediction.get('avg_recent',extra.get('avg_recent')),
            'minutes_projection':prediction.get('minutes_projection'),
            'matchup_multiplier':prediction.get('matchup_multiplier'),
            'availability_factor':prediction.get('availability_factor'),
            **fixture,
        })
    payload = {
        'gameweek':gw,'current_gameweek':current,
        'ratings_are_current':True,'owner_snapshot_note':f'Ownership inferred from tracked roster snapshots; verify official Draft transactions.',
        'clubs':[{'id':k,'name':v['name'],'short':v['short']} for k,v in sorted(clubs.items())],
        'matches':matches,'players':entries,
        'notice':('Overall values reflect current-season data, not historical ratings. '
                  'Only GW points and fixtures change with the Gameweek selector. '
                  'Free-agent status may have changed since the roster snapshot.')
    }
    with _leaderboard_lock:
        _leaderboard_cache[gw] = (now, payload)
    return payload


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        # Prevent HTML/JS from remaining stale after Render redeploys.
        self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        super().end_headers()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def _json_reply(self,status,body):
        payload=json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(payload)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/api/version':
            self._json_reply(200, {'version':'4.4', 'trade_analyzer':'six-factor composite', 'player_leaderboard':'gameweek+opponent', 'build':'2026-12-21'})
        elif path == '/api/player-leaderboard':
            requested = parse_qs(urlparse(self.path).query).get('gw', [''])[0]
            with state_lock:
                latest = safe_int(load().get('gameweek'), 1)
            try:
                week = int(requested) if requested else latest
                if week < 1 or week > latest: raise ValueError('Invalid Gameweek')
                self._json_reply(200, player_leaderboard_payload(week))
            except (ValueError, TypeError) as ex:
                self._json_reply(400, {'error':str(ex)})
            except Exception as ex:
                self._json_reply(503, {'error':'Official Draft data unavailable: '+str(ex)})
        elif path == '/api/diagnostics':
            with state_lock:
                status = load()
            gw = status.get('gameweek')
            current_teams = status.get('players', {}).get(str(gw), {})
            self._json_reply(200, {
                'version': '4.4', 'gameweek': gw, 'status': status.get('status'),
                'free_agents_complete': status.get('free_agents', {}).get('complete', False),
                'free_agents_count': len(status.get('free_agents', {}).get('players', [])),
                'free_agents_note': status.get('free_agents', {}).get('note'),
                'tracked_manager_roster_sizes': {
                    m['name']: len(current_teams.get(m['name'], {}).get('roster', []))
                    for m in MANAGERS
                }
            })
        elif path == '/api/free-agents':
            with state_lock:
                scout = load().get('free_agents', {})
            self._json_reply(200, scout)
        elif path == '/api/status':
            with state_lock:
                public = load()
                public.pop('transfer_watch', None)  # Legacy cached scouting data is not public.
                payload = json.dumps(public, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(payload)
        elif path in ('/feature_flags.json', '/scores.json', '/external_projection_inputs.json', '/manager_lineup_watch.json', '/manager_lineup_watch_EXAMPLE.json'):
            self.send_error(404)
        elif path == '/':
            self.path = '/index.html'
            super().do_GET()
        else:
            super().do_GET()


if __name__ == '__main__':
    threading.Thread(target=worker, daemon=True).start()
    port = int(os.environ.get('PORT', '8000'))
    print(f'Touchline 4.4 listening on 0.0.0.0:{port}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
