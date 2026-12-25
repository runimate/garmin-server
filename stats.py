"""사용량 집계 — 횟수만 셈. 이름·이메일·IP·기록 내용은 저장하지 않음.
세는 것: visitor(하루 한 번, 브라우저 기준) · visit(방문) · save(저장 버튼) · load(기록 불러오기 성공/실패, 서버가 직접 셈)
보기: /stats/ 화면에서 STATS_KEY 입력 (Railway Variables에 STATS_KEY가 없으면 볼 수 없음)
보관: STATS_DB 위치의 파일. 기본값 /tmp는 서버를 새로 배포하면 지워지므로, 오래 남기려면 Railway Volume을 붙이고
      STATS_DB=/data/stats.db 로 설정. 같은 내용이 Railway 로그에도 'STAT ...'로 남음."""
import hmac
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from flask import jsonify, request

DB = os.environ.get('STATS_DB', '/tmp/runimate_stats.db')
KST = timezone(timedelta(hours=9))
EVENTS = {'visitor', 'visit', 'save'}
KEY_OK = re.compile(r'^[A-Za-z0-9 .+_-]{1,40}$')
LOADS = {'/api/year': 'WRAPPED', '/api/garmin': 'MAIN garmin', '/api/strava': 'MAIN strava', '/api/coros': 'MAIN coros'}


def db():
    c = sqlite3.connect(DB, timeout=2)
    c.execute('CREATE TABLE IF NOT EXISTS hits (day TEXT, hour INTEGER, event TEXT, key TEXT, n INTEGER, PRIMARY KEY (day, hour, event, key))')
    return c


def hit(event, key):
    """집계가 실패해도 본 기능에는 영향이 없어야 함."""
    try:
        now = datetime.now(KST)
        print(f'STAT {event} {key}', flush=True)
        c = db()
        try:
            with c:
                c.execute('INSERT INTO hits VALUES (?,?,?,?,1) ON CONFLICT(day, hour, event, key) DO UPDATE SET n = n + 1',
                          (now.strftime('%Y-%m-%d'), now.hour, event, key))
        finally:
            c.close()
    except Exception as e:
        print(f'stats failed: {e}', flush=True)


def outcome(res):
    """응답 → ok / mfa / limit / login / fail. 큰 응답(기록 목록)은 다시 읽지 않음."""
    small = {}
    if (res.content_length or 0) < 2000:
        small = res.get_json(silent=True) or {}
    msg, code = str(small.get('message') or ''), small.get('code')
    if small.get('needsMfa'):
        return 'mfa'
    if res.status_code < 400:
        return 'ok'
    if res.status_code == 429 or '429' in msg:
        return 'limit'
    if res.status_code == 401 or code in ('login_failed', 'session_expired', 'mfa_invalid', 'mfa_expired'):
        return 'login'
    return 'fail'


def init(app):
    @app.after_request
    def count_load(res):
        try:
            name = LOADS.get(request.path)
            if name and request.method == 'POST' and res.status_code != 403:  # 비밀 키가 없어 막힌 요청은 세지 않음
                if name == 'WRAPPED':
                    src = (request.get_json(silent=True) or {}).get('source')
                    name = f'WRAPPED {src}' if src in ('garmin', 'strava', 'coros') else None
                if name:
                    hit('load', f'{name} {outcome(res)}')
        except Exception as e:
            print(f'stats failed: {e}', flush=True)
        return res

    @app.route('/api/hit', methods=['POST'])
    def api_hit():
        try:
            d = json.loads(request.get_data(cache=False, as_text=True)[:300])
            e, k = str(d.get('e')), str(d.get('k'))
        except Exception:
            return '', 204
        if e in EVENTS and KEY_OK.match(k):
            hit(e, k)
        return '', 204

    @app.route('/api/stats', methods=['POST'])
    def api_stats():
        want = os.environ.get('STATS_KEY') or ''
        got = str((request.get_json(silent=True) or {}).get('key') or '')
        if not want:
            return jsonify({'success': False, 'message': 'STATS_KEY not set'}), 503
        if not hmac.compare_digest(want.encode(), got.encode()):
            return jsonify({'success': False, 'message': 'wrong key'}), 401
        c = db()
        try:
            since = (datetime.now(KST) - timedelta(days=60)).strftime('%Y-%m-%d')
            rows = c.execute('SELECT day, hour, event, key, n FROM hits WHERE day >= ? ORDER BY day, hour', (since,)).fetchall()
        finally:
            c.close()
        return jsonify({'success': True, 'rows': rows, 'temporary': DB.startswith('/tmp')})
