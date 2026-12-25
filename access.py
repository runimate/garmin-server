"""비밀 키 — Railway Variables의 ACCESS_KEYS에 키가 있을 때만 잠김. 비우거나 지우면 누구나 사용 (잠금 해제 스위치).
ACCESS_KEYS 예: RUN2027,CREW0101  (쉼표로 여러 개. 하나를 지우면 그 키로 들어온 사람만 다시 막힘. 대소문자 구분 없음)
기록을 불러오는 주소에만 적용. 스트라바 웹훅·사용량 집계는 그대로 열려 있음."""
import hmac
import os
import threading
import time
from urllib.parse import unquote

from flask import jsonify, request

LOCKED = {'/api/garmin', '/api/strava', '/api/strava/elevation', '/api/coros', '/api/year'}
TRIES, WINDOW = 15, 600  # 같은 곳에서 10분에 15번 틀리면 잠시 막음 (키 찍기 방지)
_bad, _lock = {}, threading.Lock()


def keys():
    return [k.strip().upper().encode() for k in (os.environ.get('ACCESS_KEYS') or '').split(',') if k.strip()]


def valid(key):
    got = str(key or '').strip().upper().encode()
    return any([hmac.compare_digest(k, got) for k in keys()])


def who():
    return (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()


def blocked(ip):
    with _lock:
        now = time.time()
        for k in [k for k, v in _bad.items() if now - v[1] > WINDOW]:
            del _bad[k]
        return _bad.get(ip, (0, 0))[0] >= TRIES


def missed(ip):
    with _lock:
        n, t = _bad.get(ip, (0, time.time()))
        _bad[ip] = (n + 1, t)


def init(app):
    @app.before_request
    def gate():
        if request.method != 'POST' or request.path not in LOCKED or not keys():
            return None
        if valid(unquote(request.headers.get('X-Access-Key') or '')):
            return None
        return jsonify({'success': False, 'code': 'access_required', 'message': 'access_required'}), 403

    @app.route('/api/access', methods=['GET', 'POST'])
    def access():
        """GET: 지금 잠겨 있는지. POST {key}: 키가 맞는지."""
        if request.method == 'GET':
            return jsonify({'locked': bool(keys())})
        if not keys():
            return jsonify({'success': True})
        ip = who()
        if blocked(ip):
            return jsonify({'success': False, 'code': 'too_many'}), 429
        if valid((request.get_json(silent=True) or {}).get('key')):
            return jsonify({'success': True})
        missed(ip)
        return jsonify({'success': False, 'code': 'wrong_key'}), 401
