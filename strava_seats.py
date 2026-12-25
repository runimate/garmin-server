"""스트라바 연결 인원(최대 9,999명)과 조회 한도를 아끼는 도구.
- release: 연결 끊기. 자리가 바로 비도록 앱 목록에서도 빠지는 /oauth/deauthorize 사용
  (2027-06-01부터는 /oauth/revoke만 지원된다고 하니 그 전에 바꿔야 함. 지금은 실패했을 때만 revoke를 씀)
- later: 메인은 기록을 고를 때 고도를 가져와야 해서 10분 뒤에 끊음. 그동안 토큰은 암호화해서 임시 파일에만 두고, 끊으면 지움
- limited: 한도(429)에 걸리면 풀릴 때까지 스트라바를 부르지 않음 (막힌 뒤의 재시도도 하루 한도를 깎기 때문)"""
import atexit
import hashlib
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from cryptography.fernet import Fernet

HOLD = 600  # 메인에서 연결을 유지하는 시간(초)
DB = os.environ.get('SEATS_DB', '/tmp/runimate_seats.db')
_box = Fernet(os.environ.get('GARMIN_STATE_KEY') or Fernet.generate_key())
_limit = {'until': 0, 'kind': ''}


class StravaLimited(Exception):
    pass


def usage(r):
    """사용량을 로그에 남기고, 429면 언제까지 쉴지 기억."""
    h = r.headers
    used, cap = h.get('X-ReadRateLimit-Usage'), h.get('X-ReadRateLimit-Limit')
    print(f"Strava usage: read {used} / {cap}, all {h.get('X-RateLimit-Usage')} / {h.get('X-RateLimit-Limit')}, status {r.status_code}", flush=True)
    if r.status_code != 429:
        return
    daily = False
    for u, c in ((used, cap), (h.get('X-RateLimit-Usage'), h.get('X-RateLimit-Limit'))):
        try:
            daily = daily or int(u.split(',')[1]) >= int(c.split(',')[1])
        except Exception:
            pass
    now, step = time.time(), 86400 if daily else 900  # 하루 한도는 UTC 자정, 짧은 한도는 매시 0·15·30·45분에 초기화
    _limit.update(until=(now // step + 1) * step + 5, kind='daily' if daily else 'short')


def check():
    if time.time() < _limit['until']:
        raise StravaLimited(f"429 {_limit['kind']}")


def release(token):
    cid, sec = os.environ.get('STRAVA_CLIENT_ID'), os.environ.get('STRAVA_CLIENT_SECRET')
    try:
        r = requests.post('https://www.strava.com/oauth/deauthorize', data={'access_token': token}, timeout=8)
        if r.status_code in (200, 401):  # 401: 이미 끊겼거나 만료된 토큰
            print(f'Strava released ({r.status_code})', flush=True)
            return r.status_code == 200
        print(f'Strava deauthorize failed: {r.status_code}', flush=True)
        r = requests.post('https://www.strava.com/oauth/revoke', auth=(cid, sec), data={'token': token}, timeout=8)
        print(f'Strava revoke: {r.status_code}', flush=True)
        return r.status_code == 200
    except Exception as e:
        print(f'Strava release failed: {type(e).__name__}', flush=True)
        return False


def db():
    c = sqlite3.connect(DB, timeout=5, isolation_level=None)
    c.execute('CREATE TABLE IF NOT EXISTS pending (who TEXT PRIMARY KEY, token BLOB, due REAL, tries INTEGER)')
    return c


def later(athlete, token, wait=HOLD, tries=0):
    """같은 사람이 다시 연결하면 예전 예약을 바꿔서, 방금 만든 연결이 일찍 끊기지 않게 함."""
    try:
        who = hashlib.sha256(f"{os.environ.get('GARMIN_STATE_KEY')}{athlete or token}".encode()).hexdigest()
        c = db()
        try:
            c.execute('INSERT OR REPLACE INTO pending VALUES (?,?,?,?)', (who, _box.encrypt(token.encode()), time.time() + wait, tries))
        finally:
            c.close()
        return True
    except Exception as e:
        print(f'seats later failed: {e}', flush=True)
        return False


def sweep(everything=False):
    try:
        c = db()
        try:
            c.execute('BEGIN IMMEDIATE')  # 일꾼 2명이 같은 연결을 두 번 끊지 않게
            rows = c.execute('SELECT who, token, tries FROM pending WHERE due <= ?', (9e12 if everything else time.time(),)).fetchall()
            c.executemany('DELETE FROM pending WHERE who = ?', [(r[0],) for r in rows])
            c.execute('COMMIT')
        finally:
            c.close()
        if rows:
            with ThreadPoolExecutor(max_workers=12) as ex:
                list(ex.map(lambda r: release(_box.decrypt(r[1]).decode()), rows))
        return len(rows)
    except Exception as e:
        print(f'seats sweep failed: {e}', flush=True)
        return 0


def start():
    def loop():
        while True:
            time.sleep(15)
            sweep()
    threading.Thread(target=loop, daemon=True).start()
    atexit.register(lambda: sweep(True))  # 서버를 새로 배포할 때 남은 연결도 끊고 꺼짐
