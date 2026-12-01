"""Local Flask UI. Importing this module never starts Mininet."""
import json
import secrets
from pathlib import Path
from flask import Flask, abort, jsonify, render_template, request, send_file
from config import ENDPOINTS, WAN, LANS
from service_probes import SERVICES


def create_app(lab, engine, results_root, port=5000):
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 16384
    root = Path(results_root).resolve()
    token = secrets.token_urlsafe(32)

    @app.before_request
    def local_request():
        if request.host not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            abort(403)
        if request.method == 'POST':
            if not secrets.compare_digest(request.headers.get('X-NPS-Token', ''), token):
                abort(403)
            if not request.is_json:
                abort(415)

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'"
        return response

    @app.errorhandler(ValueError)
    def bad_input(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(RuntimeError)
    def runtime_error(error):
        return jsonify(error=str(error)), 409

    def payload():
        data = request.get_json()
        if not isinstance(data, dict):
            raise ValueError('Expected a JSON object.')
        return data

    def directory(name):
        if Path(name).name != name or name in ('.', '..'):
            abort(404)
        path = root / name
        if path.is_symlink() or not path.is_dir() or path.resolve().parent != root:
            abort(404)
        return path

    def result_file(session, filename):
        folder = directory(session)
        if Path(filename).name != filename:
            abort(404)
        path = folder / filename
        if path.is_symlink() or not path.is_file() or path.resolve().parent != folder.resolve():
            abort(404)
        if path.suffix not in ('.json', '.csv', '.pcap', '.log'):
            abort(404)
        return path

    @app.get('/')
    def home():
        return render_template('dashboard.html', token=token, endpoints=ENDPOINTS, lans=LANS,
                               services=SERVICES)

    @app.get('/api/state')
    def state():
        return jsonify(wan=lab.shapes, down_links=sorted(lab.down),
                       session=engine.store.directory.name,
                       shaping_policy=getattr(lab, 'shaping_policy', None))

    @app.post('/api/measure')
    def measure():
        data = payload()
        allowed = {'test', 'source', 'destination', 'count', 'seconds', 'rate_mbps', 'capture'}
        if set(data) - allowed:
            raise ValueError('Unknown measurement parameter.')
        if not all(k in data for k in ('test', 'source', 'destination')):
            raise ValueError('Choose test, source and destination.')
        if not all(isinstance(data[k], str) for k in ('test', 'source', 'destination')):
            raise ValueError('Test and endpoints must be names.')
        return jsonify(engine.measure(**data))

    @app.post('/api/services')
    def services():
        data = payload()
        if set(data) != {'source'}:
            raise ValueError('Select one source PC.')
        return jsonify(engine.measure_services(data['source']))

    @app.post('/api/wan')
    def wan():
        data = payload()
        action, link = data.get('action'), data.get('link')
        with engine.lock:
            if action == 'reset':
                lab.reset()
            else:
                if not isinstance(link, str) or link not in WAN:
                    raise ValueError('Choose a valid WAN link.')
                if action == 'set':
                    if any(k not in data for k in ('bw', 'delay_ms', 'loss')):
                        raise ValueError('Provide bandwidth, delay and loss.')
                    if any(isinstance(data[k], (bool, list, dict)) or data[k] is None
                           for k in ('bw', 'delay_ms', 'loss')):
                        raise ValueError('WAN settings must be numbers.')
                    lab.set_shape(link, data['bw'], data['delay_ms'], data['loss'])
                elif action in ('up', 'down'):
                    lab.set_status(link, action == 'up')
                else:
                    raise ValueError('Unknown WAN action.')
        return state()

    @app.get('/api/sessions')
    def sessions():
        return jsonify(sorted([p.name for p in root.iterdir()
                               if p.is_dir() and not p.is_symlink()], reverse=True))

    @app.get('/api/results/<session>')
    def results(session):
        records, warnings = [], []
        for path in sorted(directory(session).glob('*.json')):
            if path.name == 'session.json' or path.is_symlink():
                continue
            try:
                value = json.loads(path.read_text())
                if not isinstance(value, dict) or 'test' not in value:
                    continue
                records.append({k: value.get(k) for k in
                    ('id', 'started_at_utc', 'test', 'source', 'destination', 'status', 'metrics')} | {'filename': path.name})
            except (OSError, ValueError):
                warnings.append(path.name)
        csvs = [p.name for p in directory(session).glob('*.csv') if not p.is_symlink()]
        return jsonify(records=sorted(records, key=lambda r: r['started_at_utc'] or '', reverse=True),
                       csv_files=sorted(csvs), captures=sorted(p.name for p in directory(session).glob('*.pcap') if not p.is_symlink()), unreadable=warnings)

    @app.get('/api/result/<session>/<filename>')
    def detail(session, filename):
        path = result_file(session, filename)
        if path.suffix != '.json':
            abort(404)
        return jsonify(json.loads(path.read_text()))

    @app.get('/download/<session>/<filename>')
    def download(session, filename):
        return send_file(result_file(session, filename), as_attachment=True)

    return app
