
from flask import Flask, render_template, render_template_string, request, redirect, url_for, flash, send_from_directory, jsonify
import sqlite3, os, requests, re, datetime, threading

BASE_DIR = os.path.dirname(__file__)
DB_PATH = os.path.join(BASE_DIR, 'hotshots.db')
TEMPLATES_DIR = os.path.join(BASE_DIR, 'templates')
STATIC_DIR = os.path.join(BASE_DIR, 'static')

PAYMENT_LINK = 'https://monzo.me/alfieholt?h=0kbY3m'
FPL_BASE = 'https://fantasy.premierleague.com/api'
EPL_ICS = 'webcal://ics.ecal.com/ecal-sub/689ee91f5df1ec0008ce257c/English%20Premier%20League.ics'

app = Flask(__name__, template_folder=TEMPLATES_DIR, static_folder=STATIC_DIR)
app.secret_key = os.environ.get('FLASK_SECRET', 'supersecretkey2025')

TEAM_SPLIT_PATTERNS = [r'\s+vs\s+', r'\s+v\s+', r'\s+-\s+', r'\s+v\.\s+']
GW_REGEXES = [
    re.compile(r'(?i)\bmatchweek\s*(\d+)\b'),
    re.compile(r'(?i)\bgameweek\s*(\d+)\b'),
    re.compile(r'(?i)\bgw\s*(\d+)\b'),
    re.compile(r'(?i)\bMW\s*(\d+)\b'),
]

def now_utc():
    return datetime.datetime.utcnow()

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute('CREATE TABLE IF NOT EXISTS managers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE)')
    c.execute('CREATE TABLE IF NOT EXISTS picks (id INTEGER PRIMARY KEY AUTOINCREMENT, manager_id INTEGER NOT NULL REFERENCES managers(id) ON DELETE CASCADE, gameweek INTEGER NOT NULL, player TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(manager_id, gameweek, player))')
    c.execute('CREATE TABLE IF NOT EXISTS results (id INTEGER PRIMARY KEY AUTOINCREMENT, gameweek INTEGER NOT NULL, player TEXT NOT NULL, goals INTEGER NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS payments (id INTEGER PRIMARY KEY AUTOINCREMENT, manager_id INTEGER NOT NULL REFERENCES managers(id) ON DELETE CASCADE, gameweek INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0, UNIQUE(manager_id, gameweek))')
    c.execute('CREATE TABLE IF NOT EXISTS fixtures (id INTEGER PRIMARY KEY AUTOINCREMENT, gameweek INTEGER NOT NULL, date TEXT, home_team TEXT NOT NULL, away_team TEXT NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS players (id INTEGER PRIMARY KEY, name TEXT NOT NULL, team TEXT)')
    conn.commit()
    conn.close()

def ensure_qr():
    qr_file = os.path.join(STATIC_DIR, 'payment_qr.png')
    os.makedirs(STATIC_DIR, exist_ok=True)
    if not os.path.exists(qr_file):
        try:
            qr_url = f'https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={PAYMENT_LINK}'
            r = requests.get(qr_url, timeout=10, headers={'User-Agent':'Hotshots/1.0'})
            r.raise_for_status()
            with open(qr_file, 'wb') as f:
                f.write(r.content)
        except Exception as e:
            print('QR download failed:', e)

def fpl_get(path):
    url = f'{FPL_BASE}{path}'
    r = requests.get(url, timeout=30, headers={'User-Agent':'Hotshots/1.0'})
    r.raise_for_status()
    return r.json()

def extract_teams(summary: str):
    if not summary:
        return None, None
    name = summary.strip()
    if ':' in name:
        name = name.split(':', 1)[1].strip()
    for pattern in TEAM_SPLIT_PATTERNS:
        parts = re.split(pattern, name)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
    return None, None

def extract_gw(text: str):
    if not text:
        return None
    for rx in GW_REGEXES:
        m = rx.search(text)
        if m:
            try:
                return int(m.group(1))
            except:
                return None
    return None

def earliest_kickoff_for_gw(gw: int):
    conn = get_db()
    rows = conn.execute("SELECT date FROM fixtures WHERE gameweek=? AND date IS NOT NULL AND date!=''", (gw,)).fetchall()
    conn.close()
    times = []
    for r in rows:
        try:
            times.append(datetime.datetime.strptime(r['date'], '%Y-%m-%d %H:%M'))
        except:
            pass
    if not times:
        return None
    return min(times)

def gw_locked(gw: int):
    first = earliest_kickoff_for_gw(gw)
    if not first:
        return False
    return now_utc() >= first

def _download_ics_bytes(feed_url: str) -> bytes:
    url = feed_url.replace('webcal://', 'https://')
    headers = {'User-Agent': 'Hotshots/1.0'}
    r = requests.get(url, timeout=40, headers=headers)
    r.raise_for_status()
    return r.content

def _parse_events_with_icalendar(ics_bytes: bytes):
    from icalendar import Calendar as ICalCalendar
    import datetime as dt
    cal = ICalCalendar.from_ical(ics_bytes)
    events = []
    for component in cal.walk('VEVENT'):
        summary = str(component.get('SUMMARY', '') or '')
        description = str(component.get('DESCRIPTION', '') or '')
        dtstart = component.get('DTSTART')
        start_dt = None
        if hasattr(dtstart, 'dt'):
            _dt = dtstart.dt
            if isinstance(_dt, dt.datetime):
                start_dt = _dt
            elif isinstance(_dt, dt.date):
                start_dt = dt.datetime(_dt.year, _dt.month, _dt.day, 0, 0)
        events.append({'summary': summary, 'description': description, 'start': start_dt})
    events.sort(key=lambda e: e['start'] or datetime.datetime.max)
    return events

def _events_to_fixture_rows(events):
    rows = []
    fallback_gw = 1
    fallback_count = 0
    for ev in events:
        text_for_gw = f"{ev['summary']} {ev['description']}"
        gw = extract_gw(text_for_gw)
        home, away = extract_teams(ev['summary'] or ev['description'] or '')
        if not home or not away:
            continue
        if gw is None:
            gw = fallback_gw
            fallback_count += 1
            if fallback_count == 10:
                fallback_gw += 1
                fallback_count = 0
        if gw > 38:
            continue
        date_str = ''
        try:
            if ev['start']:
                date_str = ev['start'].strftime('%Y-%m-%d %H:%M')
        except Exception:
            date_str = ''
        rows.append({'gameweek': gw, 'date': date_str, 'home': home, 'away': away})
    return rows

def auto_sync_startup():
    try:
        conn = get_db()
        fixtures_count = conn.execute('SELECT COUNT(*) AS c FROM fixtures').fetchone()['c']
        players_count  = conn.execute('SELECT COUNT(*) AS c FROM players').fetchone()['c']
        conn.close()

        if fixtures_count == 0:
            try:
                ics_bytes = _download_ics_bytes(EPL_ICS)
                events = _parse_events_with_icalendar(ics_bytes)
                rows = _events_to_fixture_rows(events)
                if rows:
                    conn = get_db()
                    conn.execute('DELETE FROM fixtures')
                    for r in rows:
                        conn.execute('INSERT INTO fixtures(gameweek,date,home_team,away_team) VALUES (?,?,?,?)', (r['gameweek'], r['date'], r['home'], r['away']))
                    conn.commit()
                    conn.close()
                    print(f'[startup] Imported {len(rows)} fixtures from ICS.')
            except Exception as e:
                print('[startup] Fixture import failed:', e)

        if players_count == 0:
            try:
                data = fpl_get('/bootstrap-static/')
                elements = data.get('elements', [])
                teams = {t['id']: t['name'] for t in data.get('teams', [])}
                conn = get_db()
                conn.execute('DELETE FROM players')
                for e in elements:
                    pid = e['id']
                    first = (e.get('first_name') or '').strip()
                    second = (e.get('second_name') or '').strip()
                    name = (first + ' ' + second).strip() or (e.get('web_name') or '').strip()
                    team = teams.get(e.get('team'), '')
                    conn.execute('INSERT INTO players(id, name, team) VALUES (?,?,?)', (pid, name, team))
                conn.commit()
                conn.close()
                print(f'[startup] Synced {len(elements)} players from FPL.')
            except Exception as e:
                print('[startup] Player sync failed:', e)
    except Exception as e:
        print('[startup] Error:', e)

# Flask 3: run startup once on first request
startup_done = False
startup_lock = threading.Lock()

@app.before_request
def _startup_once():
    global startup_done
    if not startup_done:
        with startup_lock:
            if not startup_done:
                try:
                    init_db()
                except Exception as e:
                    print('[startup] init_db failed:', e)
                try:
                    ensure_qr()
                except Exception as e:
                    print('[startup] ensure_qr failed:', e)
                threading.Thread(target=auto_sync_startup, daemon=True).start()
                startup_done = True

@app.route('/')
def index():
    conn = get_db()
    c = conn.cursor()
    c.execute('''
        WITH pick_points AS (
            SELECT p.manager_id, p.gameweek, p.player, COALESCE(r.goals,0) AS pts
            FROM picks p
            LEFT JOIN results r ON r.gameweek=p.gameweek AND LOWER(r.player)=LOWER(p.player)
        )
        SELECT m.name,
               COALESCE(SUM(pp.pts),0) AS total_goals,
               COALESCE(SUM(pay.paid),0) AS weeks_paid
        FROM managers m
        LEFT JOIN pick_points pp ON pp.manager_id=m.id
        LEFT JOIN payments pay ON pay.manager_id=m.id
        GROUP BY m.id
        ORDER BY total_goals DESC, m.name ASC
    ''')
    leaderboard = c.fetchall()
    conn.close()
    return render_template('index.html', leaderboard=leaderboard)

@app.route('/public/leaderboard')
def public_leaderboard():
    conn = get_db()
    rows = conn.execute('''
      WITH pick_points AS (
        SELECT p.manager_id, COALESCE(r.goals,0) AS pts
        FROM picks p LEFT JOIN results r
        ON r.gameweek=p.gameweek AND LOWER(r.player)=LOWER(p.player)
      )
      SELECT m.name, COALESCE(SUM(pts),0) AS total_goals
      FROM managers m LEFT JOIN pick_points pp ON m.id=pp.manager_id
      GROUP BY m.id ORDER BY total_goals DESC, m.name ASC
    ''').fetchall()
    conn.close()
    return render_template_string(
      '<link rel="stylesheet" href="https://unpkg.com/missing.css@1.1.2">'
      '<main class="container"><h2>Hotshots Leaderboard</h2>'
      '<table><thead><tr><th>Manager</th><th>Total</th></tr></thead><tbody>' +
      ''.join(f"<tr><td>{r['name']}</td><td>{r['total_goals']}</td></tr>" for r in rows) +
      '</tbody></table></main>'
    )

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        name = request.form.get('name','').strip()
        if not name:
            flash('Name required', 'error')
        else:
            conn = get_db()
            try:
                conn.execute('INSERT INTO managers(name) VALUES(?)', (name,))
                conn.commit()
                flash('Manager registered!', 'success')
                return redirect(url_for('picks', m=name))
            except sqlite3.IntegrityError:
                flash('Manager already exists', 'error')
            finally:
                conn.close()
        return redirect(url_for('register'))
    return render_template('register.html')

@app.route('/picks', methods=['GET','POST'])
def picks():
    conn = get_db()
    managers = conn.execute('SELECT id, name FROM managers ORDER BY name').fetchall()
    gameweeks = list(range(1,39))
    pre = request.args.get('m')
    selected_id = None
    if pre:
        r = conn.execute('SELECT id FROM managers WHERE name=?', (pre,)).fetchone()
        selected_id = r['id'] if r else None

    if request.method == 'POST':
        manager = int(request.form.get('manager'))
        gameweek = int(request.form.get('gameweek', 1))
        if gw_locked(gameweek):
            conn.close()
            flash(f'Gameweek {gameweek} is locked — picks closed after kickoff.', 'error')
            return redirect(url_for('picks', m=request.args.get('m','')))
        players = [request.form.get(f'player{i}','').strip() for i in range(1,4)]
        players = [p for p in players if p]
        known = {r['name'].lower() for r in conn.execute('SELECT name FROM players').fetchall()}
        bad = [p for p in players if p.lower() not in known]
        if bad:
            conn.close()
            flash('Unknown player(s): ' + ', '.join(bad) + '. Please pick from the list.', 'error')
            return redirect(url_for('picks', m=request.args.get('m','')))
        existing = conn.execute('SELECT COUNT(*) AS c FROM picks WHERE manager_id=? AND gameweek=?',
                                (manager, gameweek)).fetchone()['c']
        if existing + len(players) > 3:
            conn.close()
            flash(f'Max 3 picks per Gameweek. You already have {existing}.', 'error')
            return redirect(url_for('picks', m=request.args.get('m','')))
        added = 0
        for p in players:
            try:
                conn.execute('INSERT INTO picks(manager_id, gameweek, player) VALUES (?,?,?)',
                             (manager, gameweek, p))
                conn.commit()
                added += 1
            except sqlite3.IntegrityError:
                pass
        flash(f'Saved {added} pick(s) for GW{gameweek}.', 'success')
        conn.close()
        return redirect(url_for('picks', m=request.args.get('m','')))

    try:
        current_gw = int(request.args.get('gw', 1))
    except:
        current_gw = 1
    is_locked = gw_locked(current_gw)
    existing_picks = []
    sel_manager = selected_id or (managers[0]['id'] if managers else None)
    if sel_manager:
        existing_picks = conn.execute('SELECT player FROM picks WHERE manager_id=? AND gameweek=? ORDER BY player',
                                      (sel_manager, current_gw)).fetchall()
    conn.close()
    return render_template('picks.html', managers=managers, gameweeks=gameweeks,
                           selected_id=selected_id, current_gw=current_gw, is_locked=is_locked,
                           existing_picks=[r['player'] for r in existing_picks])

@app.route('/players.json')
def players_json():
    q = (request.args.get('q', '') or '').strip().lower()
    conn = get_db()
    if q:
        rows = conn.execute(
            'SELECT id, name, team FROM players WHERE LOWER(name) LIKE ? OR LOWER(team) LIKE ? ORDER BY name LIMIT 25',
            (f'%{q}%', f'%{q}%')
        ).fetchall()
    else:
        rows = conn.execute('SELECT id, name, team FROM players ORDER BY name LIMIT 25').fetchall()
    conn.close()
    return jsonify([{'id': r['id'], 'name': r['name'], 'team': r['team']} for r in rows])

@app.route('/results', methods=['GET','POST'])
def results():
    if request.method == 'POST':
        gw = int(request.form.get('gameweek', 1))
        blob = request.form.get('results','').strip()
        conn = get_db()
        for line in blob.splitlines():
            if ',' not in line:
                continue
            player, goals = line.split(',',1)
            player = player.strip()
            try:
                goals = int(goals.strip())
            except:
                goals = 0
            conn.execute('INSERT INTO results(gameweek, player, goals) VALUES (?,?,?)', (gw, player, goals))
        conn.commit()
        conn.close()
        flash('Results saved!', 'success')
        return redirect(url_for('results'))
    return render_template('results.html', gameweeks=list(range(1,39)))

@app.route('/payments', methods=['GET','POST'])
def payments():
    conn = get_db()
    managers = conn.execute('SELECT id, name FROM managers ORDER BY name').fetchall()
    if request.method == 'POST':
        gw = int(request.form.get('gameweek', 1))
        paid_ids = set(request.form.getlist('paid'))
        for m in managers:
            paid = 1 if str(m['id']) in paid_ids else 0
            try:
                conn.execute('INSERT INTO payments(manager_id, gameweek, paid) VALUES (?,?,?)',
                             (m['id'], gw, paid))
            except sqlite3.IntegrityError:
                conn.execute('UPDATE payments SET paid=? WHERE manager_id=? AND gameweek=?',
                             (paid, m['id'], gw))
        conn.commit()
        flash('Payments updated!', 'success')
        return redirect(url_for('payments'))
    conn.close()
    return render_template('payments.html', managers=managers, gameweeks=list(range(1,39)), payment_link=PAYMENT_LINK)

@app.route('/fixtures')
def fixtures():
    gw = int(request.args.get('gw', 1))
    conn = get_db()
    rows = conn.execute('SELECT date, home_team, away_team FROM fixtures WHERE gameweek=? ORDER BY date', (gw,)).fetchall()
    conn.close()
    return render_template('fixtures.html', fixtures=rows, gameweeks=list(range(1,39)), current_gw=gw)

def fpl_player_map():
    data = fpl_get('/bootstrap-static/')
    elements = data.get('elements', [])
    id_to_name = {}
    for e in elements:
        first = (e.get('first_name') or '').strip()
        second = (e.get('second_name') or '').strip()
        name = (first + ' ' + second).strip() or (e.get('web_name') or '').strip()
        id_to_name[e['id']] = name
    return id_to_name

def import_results_for_gw(gw_num: int) -> int:
    live = fpl_get(f'/event/{gw_num}/live/')
    id_to_name = fpl_player_map()
    rows = []
    for el in live.get('elements', []):
        pid = el.get('id')
        stats = el.get('stats', {})
        goals = int(stats.get('goals_scored', 0) or 0)
        if goals > 0 and pid in id_to_name:
            rows.append((id_to_name[pid], goals))
    conn = get_db()
    conn.execute('DELETE FROM results WHERE gameweek=?', (gw_num,))
    for name, goals in rows:
        conn.execute('INSERT INTO results(gameweek, player, goals) VALUES (?,?,?)', (gw_num, name, goals))
    conn.commit()
    conn.close()
    return len(rows)

@app.route('/admin/fetch-results-fpl')
def fetch_results_fpl():
    gw_param = request.args.get('gw', 'current')
    if gw_param == 'current':
        data = fpl_get('/bootstrap-static/')
        current = next((e for e in data.get('events', []) if e.get('is_current')), None)
        if not current:
            flash("Couldn't detect current gameweek from FPL.", 'error')
            return redirect(url_for('results'))
        gw_num = current['id']
    else:
        try:
            gw_num = int(gw_param)
        except:
            flash('Invalid gw parameter.', 'error')
            return redirect(url_for('results'))
    try:
        n = import_results_for_gw(gw_num)
        flash(f'Imported {n} goal rows for GW{gw_num} from FPL.', 'success')
    except Exception as e:
        flash(f'Failed to fetch FPL for GW{gw_num}: {e}', 'error')
    return redirect(url_for('results'))

@app.route('/admin/sync-played-fpls')
def sync_played_fpls():
    try:
        data = fpl_get('/bootstrap-static/')
        finished = [e for e in data.get('events', []) if e.get('finished')]
        if not finished:
            flash('No finished Gameweeks reported by FPL yet.', 'error')
            return redirect(url_for('results'))
        total_rows = 0
        for ev in finished:
            gw_num = ev['id']
            try:
                total_rows += import_results_for_gw(gw_num)
            except Exception as e:
                print(f'GW{gw_num} import error: {e}')
        flash(f'Synced all finished GWs. Inserted {total_rows} total goal rows.', 'success')
    except Exception as e:
        flash(f'Bulk sync failed: {e}', 'error')
    return redirect(url_for('results'))

@app.route('/static/<path:filename>')
def static_files(filename):
    return send_from_directory(STATIC_DIR, filename)

if __name__ == '__main__':
    os.makedirs(STATIC_DIR, exist_ok=True)
    init_db()
    ensure_qr()
    app.run(debug=True)
