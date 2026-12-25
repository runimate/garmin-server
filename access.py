"""비밀 키 — 연말 결산(/api/year)만 잠금. 메인(데일리·먼쓸리)은 열려 있음.
설정은 Railway Variables의 ACCESS_KEYS:
  없음       → 아래 FIRST에 암호값으로 넣어 둔 첫 키로 잠김
  RUN2027,CREW01 → 이 키들로만 열림 (쉼표로 여러 개, 대소문자 구분 없음. 첫 키는 더 이상 안 됨)
  OFF        → 잠금 해제, 누구나 사용"""
import hashlib
import hmac
import os
import threading
import time
from functools import lru_cache
from urllib.parse import unquote

from flask import jsonify, request

LOCKED = {'/api/year'}
FIRST = ('3935de2bc6c086dafcd5b67143331aa3', '120e05de5ea2dd18c70f5339a2d20c8535a1fce5ff793e5850a63e1563f6ceb6')  # 첫 키의 암호값 (salt, scrypt). 공개 저장소라 키 자체는 적지 않음
TRIES, WINDOW = 15, 600  # 같은 곳에서 10분에 15번 틀리면 잠시 막음 (키 찍기 방지)
_bad, _lock = {}, threading.Lock()


def setting():
    return (os.environ.get('ACCESS_KEYS') or '').strip()


def locked():
    return setting().upper() != 'OFF'


@lru_cache(maxsize=2048)
def is_first(got):
    d = hashlib.scrypt(got, salt=bytes.fromhex(FIRST[0]), n=2 ** 14, r=8, p=1, dklen=32).hex()
    return hmac.compare_digest(d, FIRST[1])


def keys():
    return [k.strip().upper().encode() for k in setting().split(',') if k.strip()]


def valid(key):
    got = str(key or '').strip().upper()[:80].encode()
    if not got:
        return False
    if not setting():
        return is_first(got)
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
        if request.method != 'POST' or request.path not in LOCKED or not locked():
            return None
        if valid(unquote(request.headers.get('X-Access-Key') or '')):
            return None
        return jsonify({'success': False, 'code': 'access_required', 'message': 'access_required'}), 403

    @app.route('/api/access', methods=['GET', 'POST'])
    def access():
        """GET: 지금 잠겨 있는지. POST {key}: 키가 맞는지."""
        if request.method == 'GET':
            return jsonify({'locked': locked()})
        if not locked():
            return jsonify({'success': True})
        ip = who()
        if blocked(ip):
            return jsonify({'success': False, 'code': 'too_many'}), 429
        if valid((request.get_json(silent=True) or {}).get('key')):
            return jsonify({'success': True})
        missed(ip)
        return jsonify({'success': False, 'code': 'wrong_key'}), 401
