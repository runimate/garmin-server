import threading
import time
from flask import Flask, request, jsonify, redirect
from flask_cors import CORS
from garminconnect import (Garmin, GarminConnectAuthenticationError,
                           GarminConnectTooManyRequestsError)
from cryptography.fernet import Fernet, InvalidToken
import json
import requests
import os
from datetime import datetime

app = Flask(__name__)
CORS(app)

import stats  # 사용량 집계 (횟수만, 개인 정보 없음)
stats.init(app)
import access  # 비밀 키 (연말 결산만)
access.init(app)
import strava_seats as seats  # 스트라바 연결 인원·조회 한도 아끼기
seats.start()


# ==========================================
# 공통 헬퍼
# ==========================================
def want_sport(sport_type, include_hike):
    """러닝/트레일러닝은 항상 포함. include_hike=True(V3.0)일 때만 하이킹도 포함.
    V2.5는 이 플래그를 보내지 않으므로 기존과 똑같이 러닝 계열만 받음."""
    s = (sport_type or '').lower()
    if 'run' in s:
        return True
    return include_hike and 'hik' in s


def downsample_profile(dist_m, elev_m, n=120):
    """거리(m)·고도(m) 배열을 [[km, m], ...] 형태로 최대 n개 지점까지 줄임 (고도표용)."""
    pts = [(d, e) for d, e in zip(dist_m, elev_m) if d is not None and e is not None]
    if len(pts) < 2:
        return None
    if len(pts) > n:
        step = (len(pts) - 1) / (n - 1)
        pts = [pts[round(i * step)] for i in range(n)]
    return [[round(d / 1000, 3), round(e, 1)] for d, e in pts]


def garmin_elev_profile(details):
    """get_activity_details 응답의 차트 데이터에서 거리·고도만 뽑아냄."""
    try:
        idx = {m.get('key'): m.get('metricsIndex') for m in (details.get('metricDescriptors') or [])}
        ei = idx.get('directElevation')
        di = idx.get('sumDistance')
        if ei is None or di is None:
            return None
        dist, elev = [], []
        for row in details.get('activityDetailMetrics') or []:
            m = row.get('metrics') or []
            if max(ei, di) < len(m):
                dist.append(m[di])
                elev.append(m[ei])
        return downsample_profile(dist, elev)
    except Exception as e:
        print(f"Garmin elevation parse failed: {e}")
        return None

def pace_from_speed(speeds):
    """속도(m/s) 배열 → 1km당 초 (멈춤·튀는 값은 None)."""
    out = []
    for v in speeds:
        out.append(round(1000.0 / v, 1) if v and v > 0.5 else None)
    return out


def garmin_metric_profiles(details):
    """가민 상세 응답에서 심박·페이스 그래프용 [[km, 값], ...] (없으면 None)."""
    hr_p, pace_p = None, None
    try:
        idx = {m.get('key'): m.get('metricsIndex') for m in (details.get('metricDescriptors') or [])}
        di, hi, si = idx.get('sumDistance'), idx.get('directHeartRate'), idx.get('directSpeed')
        if di is None:
            return None, None
        dist, hr, sp = [], [], []
        for row in details.get('activityDetailMetrics') or []:
            m = row.get('metrics') or []
            dist.append(m[di] if di < len(m) else None)
            hr.append(m[hi] if hi is not None and hi < len(m) else None)
            sp.append(m[si] if si is not None and si < len(m) else None)
        if hi is not None:
            hr_p = downsample_profile(dist, hr)
        if si is not None:
            pace_p = downsample_profile(dist, pace_from_speed(sp))
    except Exception as e:
        print(f"Garmin hr/pace parse failed: {e}")
    return hr_p, pace_p


def summit_point(lats, lngs, elevs):
    """좌표·고도 배열에서 가장 높은 지점의 [위도, 경도, 고도]를 돌려줌 (없으면 None)."""
    best = None
    for la, lo, e in zip(lats, lngs, elevs):
        if la is None or lo is None or e is None:
            continue
        if best is None or e > best[2]:
            best = [round(la, 6), round(lo, 6), round(e, 1)]
    return best


def garmin_summit(details):
    """상세 차트(directLatitude/Longitude/Elevation)에서 최고 고도 지점. 없으면 폴리라인의 altitude로 시도."""
    try:
        idx = {m.get('key'): m.get('metricsIndex') for m in (details.get('metricDescriptors') or [])}
        la, lo, ei = idx.get('directLatitude'), idx.get('directLongitude'), idx.get('directElevation')
        if None not in (la, lo, ei):
            rows = [r.get('metrics') or [] for r in details.get('activityDetailMetrics') or []]
            rows = [m for m in rows if max(la, lo, ei) < len(m)]
            sp = summit_point([m[la] for m in rows], [m[lo] for m in rows], [m[ei] for m in rows])
            if sp:
                return sp
        pts = (details.get('geoPolylineDTO') or {}).get('polyline') or []
        return summit_point([p.get('lat') for p in pts], [p.get('lon') for p in pts], [p.get('altitude') for p in pts])
    except Exception as e:
        print(f"Garmin summit parse failed: {e}")
        return None


# ==========================================
# [1] GARMIN
# ==========================================
# --- 2단계 인증(2FA) ---
# 서버에는 아무것도 저장하지 않습니다. 인증번호를 기다리는 로그인(ticket)과 로그인 유지(session)는
# 서버만 풀 수 있게 암호화해서 브라우저에 맡기고, 정해진 시간이 지나면 못 쓰게 합니다.
# 키는 gunicorn.conf.py에서 서버가 켜질 때마다 새로 만듭니다 (일꾼 프로세스끼리 공유).
GARMIN_BOX = Fernet(os.environ.get('GARMIN_STATE_KEY') or Fernet.generate_key())
GARMIN_TICKET_TTL = 10 * 60        # 인증번호 입력 제한 시간 10분
GARMIN_SESSION_TTL = 6 * 60 * 60   # 로그인 유지 최대 6시간 (브라우저 탭을 닫으면 그 전에 사라짐)


class GarminStep(Exception):
    """가민·코로스 로그인이 바로 끝나지 않았을 때 화면에 알려줄 응답."""
    def __init__(self, code, status, **extra):
        super().__init__(code)
        self.status = status
        self.payload = dict(extra, success=False, code=code, message=code)


def garmin_seal(kind, value):
    return GARMIN_BOX.encrypt(json.dumps({'k': kind, 'v': value}).encode()).decode()


def garmin_open(kind, sealed, ttl):
    try:
        d = json.loads(GARMIN_BOX.decrypt(str(sealed).encode(), ttl=ttl))
    except InvalidToken:
        return None
    return d['v'] if d.get('k') == kind else None


def garmin_session(client):
    """로그인을 같은 탭에서 비밀번호 없이 다시 쓰기 위한 암호화된 값."""
    if not client.client.di_token:
        return None
    return garmin_seal('session', client.client.dumps())


def garmin_client(data):
    """로그인된 (client, session)을 돌려줌. session은 mfa: true로 부른 화면에만 있음.
    mfa: true를 보내지 않는 기존 화면은 예전과 똑같이 동작."""
    email, password = data.get('email'), data.get('password')
    if not data.get('mfa'):
        if not email or not password:
            raise ValueError('Email and password required')
        client = Garmin(email, password)
        client.login()
        return client, None
    try:
        if data.get('session'):
            tokens = garmin_open('session', data['session'], GARMIN_SESSION_TTL)
            if not tokens:
                raise GarminStep('session_expired', 401)
            client = Garmin()
            try:
                client.login(tokens)
            except GarminConnectAuthenticationError:
                raise GarminStep('session_expired', 401)
            return client, garmin_session(client)
        if data.get('ticket'):
            state = garmin_open('ticket', data['ticket'], GARMIN_TICKET_TTL)
            if not state:
                raise GarminStep('mfa_expired', 401)
            code = ''.join(c for c in str(data.get('code') or '') if c.isalnum())
            if not code:
                raise GarminStep('mfa_invalid', 401)
            client = Garmin()
            try:
                client.resume_login(state, code)
            except GarminConnectAuthenticationError as e:
                print(f"Garmin MFA failed: {e}")
                raise GarminStep('mfa_invalid', 401)
            return client, garmin_session(client)
        if not email or not password:
            raise ValueError('Email and password required')
        client = Garmin(email, password, return_on_mfa=True)
        try:
            status, state = client.login()
        except GarminConnectAuthenticationError as e:
            print(f"Garmin login failed: {e}")
            raise GarminStep('login_failed', 401)
        if status == 'needs_mfa':
            raise GarminStep('needs_mfa', 200, needsMfa=True, ticket=garmin_seal('ticket', state))
        return client, garmin_session(client)
    except GarminConnectTooManyRequestsError:
        raise GarminStep('rate_limited', 429)


@app.route('/api/garmin', methods=['POST'])
def garmin_login():
    data = request.json
    include_hike = bool(data.get('includeHike'))

    try:
        client, session = garmin_client(data)
        activities = client.get_activities(0, 40)

        formatted_data = []
        for act in activities:
            sport_type = act.get('activityType', {}).get('typeKey', 'unknown')
            if not want_sport(sport_type, include_hike):  # 러닝/트레일러닝(+V3.0은 하이킹)만 포함
                continue

            start_time = act.get('startTimeLocal', '')
            date_str = start_time[:10].replace('-', '.')
            distance_meters = act.get('distance', 0)
            km = round(distance_meters / 1000, 2)
            duration = act.get('duration', 0)
            pace_sec = 0
            if km > 0:
                pace_sec = duration / km

            elev_gain = act.get('elevationGain', 0) or 0

            formatted_data.append({
                'date': date_str,
                'startTime': start_time[11:16],  # 현지 시작 시각 HH:MM (날씨 조회용)
                'km': "{:.2f}".format(km),
                'paceSec': pace_sec,
                'timeSec': duration,
                'type': 'garmin',
                'sportType': sport_type, # <--- 프론트엔드로 전달!
                'elevGain': round(elev_gain),
                'activityId': act.get('activityId'),
                # 시작 지점 좌표 [위도, 경도] (목록 응답에 있으면)
                'start': [act.get('startLatitude'), act.get('startLongitude')] if act.get('startLatitude') is not None and act.get('startLongitude') is not None else None,
                'summit': None, # 최고 고도 지점 [위도, 경도, 고도] — 아래 상세 조회에서 채움
                'polyline': None, # 아래에서 제한된 개수만 채움 (Railway 부담 방지)
                'elevProfile': None # 고도표용 [[km, m], ...] — 폴리라인과 같은 상세 응답에서 함께 채움
            })

        # 지도 경로용 GPS 폴리라인 추가 조회.
        # Garmin은 목록 API에 좌표가 없어 활동별로 상세 조회(get_activity_details)를 한 번 더 호출해야 함.
        # 활동마다 추가 요청이 발생하므로, Railway/Garmin 비공식 API 부담을 막기 위해
        # "가장 최근 N개" 활동에 대해서만 폴리라인을 채워 넣음 (그 외 활동은 Map 탭이 자동으로 숨겨짐).
        GARMIN_POLYLINE_LIMIT = 8
        for item in formatted_data[:GARMIN_POLYLINE_LIMIT]:
            activity_id = item.get('activityId')
            if not activity_id:
                continue
            try:
                details = client.get_activity_details(activity_id, maxchart=400, maxpoly=300)
                raw_points = (details.get('geoPolylineDTO') or {}).get('polyline') or []
                coords = [
                    {'lat': p.get('lat'), 'lon': p.get('lon')}
                    for p in raw_points
                    if p.get('lat') is not None and p.get('lon') is not None
                ]
                item['polyline'] = coords if len(coords) >= 2 else None
                item['elevProfile'] = garmin_elev_profile(details)
                item['hrProfile'], item['paceProfile'] = garmin_metric_profiles(details)
                item['summit'] = garmin_summit(details)
            except Exception as poly_err:
                print(f"Garmin polyline fetch failed for activity {activity_id}: {poly_err}")
                item['polyline'] = None

        # 사용자 단위 설정: 'statute_us'/'statute_uk' → 마일
        units = 'km'
        try:
            us = (client.get_unit_system() or '').lower()
            if us.startswith('statute'): units = 'mi'
        except Exception as ue:
            print(f"Garmin unit system failed: {ue}")
        res = {'success': True, 'data': formatted_data, 'units': units}
        if session:
            res['session'] = session
        return jsonify(res)

    except GarminStep as s:
        return jsonify(s.payload), s.status
    except ValueError as e:
        if str(e) == 'Email and password required':
            return jsonify({'success': False, 'message': str(e)}), 400
        print(f"Garmin Error: {e}")
        return jsonify({'success': False, 'message': 'Login Failed', 'error': str(e)}), 500
    except Exception as e:
        print(f"Garmin Error: {e}")
        return jsonify({'success': False, 'message': 'Login Failed', 'error': str(e)}), 500


# ==========================================
# [2] STRAVA
# ==========================================
STRAVA_CLIENT_ID = os.environ.get('STRAVA_CLIENT_ID')
STRAVA_CLIENT_SECRET = os.environ.get('STRAVA_CLIENT_SECRET')
# 웹훅 구독 검증에 사용할 임의의 토큰. Railway 환경변수에 원하는 문자열로 설정하세요.
STRAVA_VERIFY_TOKEN = os.environ.get('STRAVA_VERIFY_TOKEN', 'RUNIMATE_STRAVA_VERIFY')
# /api/strava/webhook/setup, /status 를 아무나 호출하지 못하도록 막는 관리자 키.
STRAVA_WEBHOOK_ADMIN_KEY = os.environ.get('STRAVA_WEBHOOK_ADMIN_KEY')

@app.route('/api/strava', methods=['POST'])
def get_strava_data():
    try:
        data = request.get_json()
        code = data.get('code')
        include_hike = bool(data.get('includeHike'))
        # V3.0은 기록을 고를 때 고도 데이터를 따로 받아오기 위해 토큰을 돌려받음 (서버에는 저장하지 않음)
        return_token = bool(data.get('returnToken'))

        new_token = None
        access_token, token_data = data.get('token'), {}  # 이미 연결된 탭에서 다시 불러올 때는 토큰을 그대로 씀
        reuse = bool(access_token)
        if not code and not reuse:
            return jsonify({"success": False, "message": "Authorization code is missing"}), 400

        # 1. 토큰 교환
        if not reuse:
            token_url = "https://www.strava.com/oauth/token"
            payload = {
                "client_id": STRAVA_CLIENT_ID,
                "client_secret": STRAVA_CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code"
            }

            response = requests.post(token_url, data=payload, timeout=20)
            response.raise_for_status()
            token_data = response.json()
            access_token = new_token = token_data.get("access_token")

        if not access_token:
             return jsonify({"success": False, "message": "Failed to get access token"}), 400

        # 2. 활동 기록 조회
        activities_url = "https://www.strava.com/api/v3/athlete/activities"
        headers = {"Authorization": f"Bearer {access_token}"}
        params = {"per_page": 30}

        seats.check()
        act_response = requests.get(activities_url, headers=headers, params=params, timeout=30)
        seats.usage(act_response)
        seats.check()
        if reuse and act_response.status_code == 401:
            return jsonify({"success": False, "code": "session_expired", "message": "token expired"}), 401
        act_response.raise_for_status()
        activities = act_response.json()

        # 3. 데이터 가공
        formatted_data = []
        for activity in activities:
            # [핵심 수정] 스트라바 원본에서 진짜 운동 종류(Run, Walk 등)를 빼냅니다!
            sport_type = activity.get("sport_type") or activity.get("type", "unknown")
            if not want_sport(sport_type, include_hike):  # 러닝/트레일러닝(+V3.0은 하이킹)만 포함
                continue

            start_date = activity.get("start_date_local", "")
            local_date = start_date[:10].replace("-", ".")
            raw_km = activity.get("distance", 0) / 1000
            km = f"{raw_km:.2f}"
            moving_time = activity.get("moving_time", 0)
            pace_sec = 0
            if raw_km > 0:
                pace_sec = int(moving_time / raw_km)

            elev_gain = activity.get("total_elevation_gain", 0) or 0

            # 지도 경로용 GPS 폴리라인. summary_polyline은 활동 목록 조회(/athlete/activities) 응답에
            # 이미 포함되어 있어 추가 API 호출이 전혀 필요 없음 (Railway/Strava 쿼터 부담 없음).
            polyline = (activity.get("map") or {}).get("summary_polyline", "") or ""

            formatted_data.append({
                "date": local_date,
                "startTime": start_date[11:16],  # 현지 시작 시각 HH:MM (날씨 조회용)
                "km": km,
                "paceSec": pace_sec,
                "timeSec": moving_time,
                "type": "strava",
                "sportType": sport_type, # <--- 프론트엔드로 전달!
                "elevGain": round(elev_gain),
                "polyline": polyline, # <--- 인코딩된 문자열. 디코딩은 프론트에서 처리.
                "activityId": activity.get("id"),
                # 시작 지점 좌표 [위도, 경도]
                "start": activity.get("start_latlng") if len(activity.get("start_latlng") or []) == 2 else None
            })

        # 사용자 단위 설정 (profile:read_all 권한이 있을 때 measurement_preference = 'feet' → 마일)
        units, name = 'km', ''
        try:
            units, name = strava_me(headers, data, token_data)
        except Exception as ue:
            print(f"Strava athlete fetch failed: {ue}")
        result = {"success": True, "data": formatted_data, "units": units, "name": name}
        if return_token and not reuse:
            # 고도를 가져올 수 있게 10분만 연결을 유지한 뒤 자동으로 끊음. 화면은 만료 시각을 보고 다시 연결하라고 안내
            result["token"] = access_token
            result["tokenExpiresAt"] = int(time.time()) + seats.HOLD
            if not seats.later((token_data.get('athlete') or {}).get('id'), access_token):
                seats.release(access_token)
        elif new_token:
            seats.release(new_token)  # 토큰을 쓰지 않는 예전 화면은 바로 끊음
        return jsonify(result)

    except Exception as e:
        print(f"Strava Error: {str(e)}")
        if new_token:
            seats.release(new_token)  # 불러오기에 실패한 연결이 자리만 차지하지 않게
        return jsonify({"success": False, "message": str(e)}), 429 if isinstance(e, seats.StravaLimited) else 500


def strava_me(headers, data, token_data):
    """단위(km/마일)와 이름. 화면이 이 브라우저의 단위를 기억하고 있으면 스트라바를 한 번 덜 부름."""
    first = ((token_data.get('athlete') or {}).get('firstname') or '').strip()
    if data.get('units') in ('km', 'mi'):
        return data['units'], first
    me = requests.get('https://www.strava.com/api/v3/athlete', headers=headers, timeout=10)
    seats.usage(me)
    me = me.json()
    return 'mi' if me.get('measurement_preference') == 'feet' else 'km', (me.get('firstname') or '').strip() or first


@app.route('/api/strava/release', methods=['POST'])
def strava_release_seat():
    """/disconnect/ 화면: 예전에 연결한 사람이 스스로 자리를 비움. 기록은 불러오지 않음."""
    code = (request.get_json(silent=True) or {}).get('code')
    if not code:
        return jsonify({'success': False, 'message': 'code required'}), 400
    try:
        r = requests.post('https://www.strava.com/oauth/token', data={
            'client_id': STRAVA_CLIENT_ID, 'client_secret': STRAVA_CLIENT_SECRET,
            'code': code, 'grant_type': 'authorization_code'}, timeout=20)
        r.raise_for_status()
        ok = seats.release(r.json().get('access_token'))
        return jsonify({'success': ok}), 200 if ok else 502
    except Exception as e:
        print(f'Strava release seat failed: {type(e).__name__}')
        return jsonify({'success': False, 'message': 'failed'}), 502


@app.route('/api/strava/elevation', methods=['POST'])
def get_strava_elevation():
    """V3.0: 사용자가 기록 하나를 고르면 그 기록의 고도 스트림만 받아옴 (기록 1개당 API 1회)."""
    try:
        data = request.get_json(silent=True) or {}
        token = data.get('token')
        activity_id = data.get('activityId')
        if not token or not activity_id:
            return jsonify({"success": False, "message": "token and activityId required"}), 400

        seats.check()
        resp = requests.get(
            f"https://www.strava.com/api/v3/activities/{int(activity_id)}/streams",
            headers={"Authorization": f"Bearer {token}"},
            params={"keys": "altitude,distance,latlng,heartrate,velocity_smooth", "key_by_type": "true"},
            timeout=15
        )
        seats.usage(resp)
        seats.check()
        if resp.status_code == 401:
            return jsonify({"success": False, "message": "token expired"}), 401
        resp.raise_for_status()
        streams = resp.json() or {}
        dist = (streams.get('distance') or {}).get('data') or []
        elev = (streams.get('altitude') or {}).get('data') or []
        ll = (streams.get('latlng') or {}).get('data') or []
        summit = summit_point([p[0] for p in ll], [p[1] for p in ll], elev[:len(ll)]) if ll else None
        hr = (streams.get('heartrate') or {}).get('data') or []
        vel = (streams.get('velocity_smooth') or {}).get('data') or []
        return jsonify({"success": True, "elevProfile": downsample_profile(dist, elev), "summit": summit,
                        "hrProfile": downsample_profile(dist, hr) if hr else None,
                        "paceProfile": downsample_profile(dist, pace_from_speed(vel)) if vel else None})

    except Exception as e:
        print(f"Strava elevation Error: {str(e)}")
        return jsonify({"success": False, "message": str(e)}), 500


# ==========================================
# [3] STRAVA WEBHOOK
# ==========================================
# RUNIMATE는 저장된 Strava 토큰이 없는 구조(요청 시점에만 code -> token 교환 후 즉시 폐기)라서,
# 웹훅으로 들어오는 이벤트는 "수신 -> 로그 -> 200 응답"으로 처리합니다.
# 이것만으로도 Strava가 요구하는 "폴링 대신 웹훅 사용" 요건과
# "deauthorize된 athlete를 인지하고 처리" 요건을 모두 충족합니다.
# (RUNIMATE는애초에 백그라운드 폴링을 하지 않으므로, 실질적으로는
#  "이벤트를 받아 올바르게 ack하고 재시도하지 않는다"가 핵심입니다.)

@app.route('/api/strava/webhook', methods=['GET'])
def strava_webhook_verify():
    """
    Strava가 구독 생성 시 최초 1회 호출하는 검증(handshake) 엔드포인트.
    hub.challenge 값을 그대로 되돌려줘야 구독이 활성화됩니다.
    """
    mode = request.args.get('hub.mode')
    token = request.args.get('hub.verify_token')
    challenge = request.args.get('hub.challenge')

    if mode == 'subscribe' and token == STRAVA_VERIFY_TOKEN:
        return jsonify({'hub.challenge': challenge}), 200
    return jsonify({'error': 'Webhook verification failed'}), 403


@app.route('/api/strava/webhook', methods=['POST'])
def strava_webhook_receive():
    """
    액티비티 생성/수정/삭제 및 athlete 인증 해제(deauthorize) 이벤트를 실시간 수신.
    Strava는 2초 이내 200 응답을 요구하므로, 무거운 처리 없이 즉시 로그만 남기고 응답합니다.
    """
    event = request.get_json(silent=True) or {}

    object_type = event.get('object_type')
    aspect_type = event.get('aspect_type')
    owner_id = event.get('owner_id')
    updates = event.get('updates', {}) or {}

    if object_type == 'athlete' and updates.get('authorized') == 'false':
        # 사용자가 앱 연동을 해제(deauthorize)한 경우.
        # RUNIMATE는 해당 athlete의 토큰을 애초에 저장하지 않으므로 추가로 정리할 데이터가 없습니다.
        print(f"[Strava Webhook] Athlete {owner_id} deauthorized RUNIMATE. Acknowledged, no stored token to clean up.")
    elif object_type == 'activity':
        print(f"[Strava Webhook] Activity event - athlete={owner_id}, aspect={aspect_type}, activity_id={event.get('object_id')}, time={event.get('event_time')}")
    else:
        print(f"[Strava Webhook] Unhandled event: {event}")

    return jsonify({'status': 'EVENT_RECEIVED'}), 200


@app.route('/api/strava/webhook/debug', methods=['GET'])
def strava_webhook_debug():
    """
    임시 디버그용: 시크릿 값 자체는 절대 노출하지 않고,
    Railway 환경변수가 이 배포(worker)에 실제로 전달됐는지만 확인합니다.
    확인 끝나면 이 라우트는 삭제하는 걸 권장합니다.
    """
    def info(v):
        return {'set': bool(v), 'length': len(v) if v else 0}

    return jsonify({
        'STRAVA_CLIENT_ID': info(STRAVA_CLIENT_ID),
        'STRAVA_CLIENT_SECRET': info(STRAVA_CLIENT_SECRET),
        'STRAVA_VERIFY_TOKEN': info(STRAVA_VERIFY_TOKEN),
        'STRAVA_WEBHOOK_ADMIN_KEY': info(STRAVA_WEBHOOK_ADMIN_KEY),
    }), 200


@app.route('/api/strava/webhook/setup', methods=['GET'])
def strava_webhook_setup():
    """
    최초 1회, 배포 후 브라우저에서 직접 방문해 Strava에 웹훅 구독을 등록하는 헬퍼.
    사용법: https://<railway-domain>/api/strava/webhook/setup?key=<STRAVA_WEBHOOK_ADMIN_KEY>
    """
    key = request.args.get('key')
    if not STRAVA_WEBHOOK_ADMIN_KEY or key != STRAVA_WEBHOOK_ADMIN_KEY:
        return jsonify({'error': 'unauthorized'}), 403

    callback_url = request.args.get('callback_url') or (request.host_url.rstrip('/') + '/api/strava/webhook')

    try:
        resp = requests.post(
            'https://www.strava.com/api/v3/push_subscriptions',
            data={
                'client_id': STRAVA_CLIENT_ID,
                'client_secret': STRAVA_CLIENT_SECRET,
                'callback_url': callback_url,
                'verify_token': STRAVA_VERIFY_TOKEN
            }
        )
        return jsonify({'status_code': resp.status_code, 'response': resp.json()}), resp.status_code
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/strava/webhook/status', methods=['GET'])
def strava_webhook_status():
    """
    현재 등록된 웹훅 구독을 확인. 재신청 전 정상 등록 확인용.
    사용법: https://<railway-domain>/api/strava/webhook/status?key=<STRAVA_WEBHOOK_ADMIN_KEY>
    """
    key = request.args.get('key')
    if not STRAVA_WEBHOOK_ADMIN_KEY or key != STRAVA_WEBHOOK_ADMIN_KEY:
        return jsonify({'error': 'unauthorized'}), 403
    try:
        resp = requests.get(
            'https://www.strava.com/api/v3/push_subscriptions',
            params={'client_id': STRAVA_CLIENT_ID, 'client_secret': STRAVA_CLIENT_SECRET}
        )
        return jsonify(resp.json()), resp.status_code
    except Exception as e:
        return jsonify({'error': str(e)}), 500



# ==========================================
# [4] COROS (비공식 — 코로스 Training Hub 웹이 쓰는 API. 가민처럼 아이디/비밀번호 로그인)
# 언제든 바뀌거나 막힐 수 있음. 비밀번호는 저장하지 않고 이 요청 안에서만 사용.
# ==========================================
import hashlib, math
import xml.etree.ElementTree as ET

COROS_BASES = ['https://teamapi.coros.com', 'https://teameuapi.coros.com']
COROS_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
    'Accept': 'application/json, text/plain, */*',
    'Origin': 'https://training.coros.com',
    'Referer': 'https://training.coros.com/',
}
# 코로스 종목 코드 → 앱에서 쓰는 종목 이름 (classify가 run/trail/hike를 구분)
COROS_SPORTS = {100: 'running', 101: 'treadmill_running', 103: 'track_running', 102: 'trail_running', 104: 'hiking', 105: 'mountain_climb_hiking'}
COROS_RIDES = {200: 'cycling', 201: 'indoor_cycling', 202: 'e_bike_ride', 203: 'gravel_cycling', 204: 'mountain_biking',
               205: 'e_bike_mountain', 299: 'cycling'}  # 연말 결산에서만 사용


class CorosError(Exception):
    """코로스가 응답은 했지만 거절한 경우 (비밀번호 틀림, 로그인 만료 등). 연결 오류와 구분용."""


def coros_login(email, password):
    """지역 서버(미주 → 유럽) 순서로 로그인을 시도. 성공하면 (base, token, userId)."""
    body = {'account': email, 'accountType': 2, 'pwd': hashlib.md5(password.encode('utf-8')).hexdigest()}
    last, rejected = 'login failed', False
    for base in COROS_BASES:
        try:
            r = requests.post(f'{base}/account/login', json=body, headers=COROS_HEADERS, timeout=20)
            d = r.json()
            if d.get('result') == '0000' and (d.get('data') or {}).get('accessToken'):
                return base, d['data']['accessToken'], str(d['data'].get('userId', ''))
            last, rejected = d.get('message') or last, True
        except Exception as e:
            last = str(e)
    raise CorosError(last) if rejected else Exception(last)


def coros_get(base, token, uid, path, params=None, method='GET'):
    h = dict(COROS_HEADERS, accessToken=token, accesstoken=token, yfheader='{"userId":"%s"}' % uid)
    if method == 'POST':
        r = requests.post(f'{base}/{path}', params=params, json={}, headers=h, timeout=20)
    else:
        r = requests.get(f'{base}/{path}', params=params, headers=h, timeout=20)
    d = r.json()
    if d.get('result') != '0000':
        raise CorosError(d.get('message') or d.get('result'))
    return d.get('data') or {}


def coros_open(data, params):
    """로그인하고 첫 기록 목록까지 받아서 (base, token, uid, 목록, session)을 돌려줌.
    keep: true를 보내는 화면에만 session(암호화된 로그인 유지 값)을 줌 — 서버에는 저장하지 않음."""
    if data.get('keep') and data.get('session'):
        saved = garmin_open('coros', data['session'], GARMIN_SESSION_TTL)
        if not saved:
            raise GarminStep('session_expired', 401)
        base, token, uid = saved
        try:
            return base, token, uid, coros_get(base, token, uid, 'activity/query', params), data['session']
        except CorosError as e:  # 코로스 웹에서 다시 로그인하면 이전 로그인이 풀림
            print(f"COROS session rejected: {e}")
            raise GarminStep('session_expired', 401)
    email, password = data.get('email'), data.get('password')
    if not email or not password:
        raise ValueError('email and password required')
    try:
        base, token, uid = coros_login(email, password)
    except CorosError as e:
        if not data.get('keep'):
            raise
        print(f"COROS login failed: {e}")
        raise GarminStep('login_failed', 401)
    lst = coros_get(base, token, uid, 'activity/query', params)
    return base, token, uid, lst, garmin_seal('coros', [base, token, uid]) if data.get('keep') else None


def gpx_track(xml_bytes):
    """GPX에서 [위도, 경도, 고도] 목록."""
    root = ET.fromstring(xml_bytes)
    pts = []
    for el in root.iter():
        if el.tag.endswith('trkpt') or el.tag.endswith('rtept'):
            ele = None
            for ch in el:
                if ch.tag.endswith('ele'):
                    try:
                        ele = float(ch.text)
                    except Exception:
                        ele = None
            try:
                pts.append((float(el.get('lat')), float(el.get('lon')), ele))
            except Exception:
                pass
    return pts


def gpx_hr_pace(xml_bytes):
    """GPX의 시간·심박(확장 태그)으로 심박·페이스 그래프용 [[km, 값], ...]. 없으면 None."""
    try:
        root = ET.fromstring(xml_bytes)
        rows = []
        for el in root.iter():
            if not (el.tag.endswith('trkpt') or el.tag.endswith('rtept')):
                continue
            t, hr = None, None
            for ch in el.iter():
                tag = ch.tag.split('}')[-1]
                if tag == 'time' and ch.text:
                    try:
                        t = datetime.fromisoformat(ch.text.strip().replace('Z', '+00:00')).timestamp()
                    except Exception:
                        t = None
                elif tag == 'hr' and ch.text:
                    try:
                        hr = float(ch.text)
                    except Exception:
                        hr = None
            try:
                rows.append((float(el.get('lat')), float(el.get('lon')), t, hr))
            except Exception:
                pass
        if len(rows) < 10:
            return None, None
        dist, d = [0.0], 0.0
        for i in range(1, len(rows)):
            la1, lo1, la2, lo2 = map(math.radians, (rows[i - 1][0], rows[i - 1][1], rows[i][0], rows[i][1]))
            a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
            d += 6371000 * 2 * math.asin(min(1, math.sqrt(a)))
            dist.append(d)
        hrs = [r[3] for r in rows]
        hr_p = downsample_profile(dist, hrs) if any(h for h in hrs) else None
        pace_p = None
        if all(r[2] is not None for r in rows):
            sp, w = [], 5
            for i in range(len(rows)):
                i0, i1 = max(0, i - w), min(len(rows) - 1, i + w)
                dt = rows[i1][2] - rows[i0][2]
                sp.append((dist[i1] - dist[i0]) / dt if dt > 0 else None)
            pace_p = downsample_profile(dist, pace_from_speed(sp))
        return hr_p, pace_p
    except Exception as e:
        print(f"GPX hr/pace parse failed: {e}")
        return None, None


def track_to_extras(pts):
    """GPX 지점들 → 지도용 polyline, 고도표, 정상/시작 좌표."""
    if len(pts) < 2:
        return None, None, None, None
    dist, d = [0.0], 0.0
    for i in range(1, len(pts)):
        la1, lo1, la2, lo2 = map(math.radians, (pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]))
        a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
        d += 6371000 * 2 * math.asin(min(1, math.sqrt(a)))
        dist.append(d)
    step = max(1, len(pts) // 300)
    poly = [{'lat': p[0], 'lon': p[1]} for p in pts[::step]]
    elev = [p[2] for p in pts]
    prof = downsample_profile(dist, elev) if any(e is not None for e in elev) else None
    summit = summit_point([p[0] for p in pts], [p[1] for p in pts], elev)
    return poly, prof, summit, [round(pts[0][0], 6), round(pts[0][1], 6)]


@app.route('/api/coros', methods=['POST'])
def coros_import():
    try:
        data = request.get_json(silent=True) or {}
        include_hike = bool(data.get('includeHike'))
        if not data.get('session') and not (data.get('email') and data.get('password')):
            return jsonify({'success': False, 'message': 'email and password required'}), 400
        base, token, uid, lst, session = coros_open(data, {'pageNumber': 1, 'size': 40})
        out = []
        for a in lst.get('dataList') or []:
            st = int(a.get('sportType') or 0)
            name = COROS_SPORTS.get(st)
            if not name or (name.endswith('hiking') and not include_hike):
                continue
            km = float(a.get('distance') or 0) / 1000
            sec = int(a.get('workoutTime') or a.get('totalTime') or 0)
            tz = int(a.get('startTimezone') or 0) * 15 * 60  # 15분 단위 → 초
            t0 = int(a.get('startTime') or 0)
            date_str = datetime.utcfromtimestamp(t0 + tz).strftime('%Y.%m.%d') if t0 else ''
            time_str = datetime.utcfromtimestamp(t0 + tz).strftime('%H:%M') if t0 else ''
            out.append({
                'date': date_str, 'startTime': time_str, 'km': '{:.2f}'.format(km), 'paceSec': int(sec / km) if km > 0 else 0,
                'timeSec': sec, 'type': 'coros', 'sportType': name, 'elevGain': round(float(a.get('ascent') or 0)),
                'activityId': str(a.get('labelId') or ''), 'corosSport': st, 'name': a.get('name') or '',
                'polyline': None, 'elevProfile': None, 'summit': None, 'start': None,
                'hrProfile': None, 'paceProfile': None,
            })
        # 지도·고도표용 GPX는 최근 8개만 (가민과 같은 기준)
        for item in out[:8]:
            try:
                info = coros_get(base, token, uid, 'activity/detail/download',
                                 {'labelId': item['activityId'], 'sportType': item['corosSport'], 'fileType': 1}, method='POST')
                url = info.get('fileUrl')
                if not url:
                    continue
                raw = requests.get(url, timeout=20).content
                pts = gpx_track(raw)
                item['polyline'], item['elevProfile'], item['summit'], item['start'] = track_to_extras(pts)
                item['hrProfile'], item['paceProfile'] = gpx_hr_pace(raw)  # 심박 사운드(PULSE TO BEAT)용
            except Exception as e:
                print(f"COROS gpx failed {item['activityId']}: {e}")
        res = {'success': True, 'data': out}
        if session:
            res['session'] = session
        return jsonify(res)
    except GarminStep as s:
        return jsonify(s.payload), s.status
    except Exception as e:
        print(f"COROS Error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# [5] 연말 결산 (RUNIMATE WRAPPED) — 1년 치 기록 목록
# 결산에는 경로·고도표가 거의 필요 없어서 기록마다 날짜·종목·거리·시간·고도·시작 위치만 보냄.
# 비밀번호·토큰은 저장하지 않고 이 요청 안에서만 사용.
# ==========================================
from concurrent.futures import ThreadPoolExecutor


def year_item(date_s, time_s, km, sec, elev, sport, start=None, max_el=None, race=False, poly=None, track=None):
    return {
        'd': date_s, 't': time_s, 'km': round(km, 3), 'sec': int(sec or 0), 'elev': round(elev or 0),
        'sport': sport, 'start': start, 'maxEl': round(max_el) if max_el is not None else None,
        'race': bool(race), 'poly': poly or None, 'track': track or None,
    }


def is_ride(sport):
    s = (sport or '').lower()
    return 'motor' not in s and any(k in s for k in ('ride', 'cycl', 'bik', 'bmx', 'velomobile'))


def wanted_year_sport(sport, rides=False):
    """rides: 화면이 자전거를 다룰 줄 알 때만 True. 산악자전거가 'mountain' 때문에 하이킹으로 섞이지 않게 먼저 거름."""
    s = (sport or '').lower()
    if is_ride(s):
        return rides
    if 'motor' in s:
        return False
    return 'run' in s or 'hik' in s or 'trail' in s or 'mountain' in s


def ll_ok(la, lo):
    return la is not None and lo is not None and not (la == 0 and lo == 0)


GARMIN_REST = '/tmp/runimate_garmin_rest'  # 가민이 거부한 시각. 일꾼 2명이 같이 보도록 파일로 둠
garmin_track_slots = threading.BoundedSemaphore(6)  # 동시에 코스를 받는 사람 수 (일꾼마다)


def garmin_resting():
    try:
        return time.time() - os.path.getmtime(GARMIN_REST) < 1800
    except OSError:
        return False


def garmin_tracks_safely(client, rows):
    """가민이 최근 30분 안에 거부했거나 지금 받는 사람이 많으면 코스 없이 기록만 보여줌. 가민을 계속 두드려 데일리까지 막히는 일을 피함."""
    if garmin_resting() or not garmin_track_slots.acquire(blocking=False):
        print('Garmin year tracks: skipped (resting or busy)', flush=True)
        return
    try:
        garmin_year_tracks(client, rows)
    finally:
        garmin_track_slots.release()


def garmin_year_tracks(client, rows, budget=40, per_month=3):
    """가민은 목록에 코스가 없어 기록마다 한 번씩 더 요청해야 함 → 달마다 긴 기록 3개씩(최대 36개)만.
    한 번에 하나씩 받고, 시간이 다 되거나 가민이 거부하면 멈춰서 받은 만큼만 씀. (화면이 garminRoutes를 보낼 때만)"""
    months = {}
    for item, aid in rows:
        months.setdefault(item['d'][5:7], []).append((item, aid))
    picks = []
    for lst in months.values():
        lst.sort(key=lambda x: -x[0]['km'])
        picks += [(rank, -it['km'], it, aid) for rank, (it, aid) in enumerate(lst[:per_month])]
    picks.sort(key=lambda x: x[:2])  # 달마다 1등부터, 그 안에서는 긴 순서 → 중간에 멈춰도 가장 긴 기록과 열두 달이 먼저 채워짐
    t0, got, tried, failed, why = time.time(), 0, 0, 0, 'done'
    for _, _, item, aid in picks:
        if time.time() - t0 > budget or garmin_resting():
            why = 'time or rest'
            break
        tried += 1
        try:
            d = client.get_activity_details(aid, maxchart=100, maxpoly=300)
            pts = [(p.get('lat'), p.get('lon')) for p in (d.get('geoPolylineDTO') or {}).get('polyline') or []]
            pts = [p for p in pts if ll_ok(*p)]
            failed = 0
            if len(pts) >= 2:
                step = max(1, len(pts) // 150)
                item['track'] = [[round(a, 5), round(b, 5)] for a, b in pts[::step]]
                got += 1
        except Exception as e:
            failed += 1
            limited = 'TooManyRequests' in type(e).__name__ or '429' in str(e)
            if limited:
                open(GARMIN_REST, 'w').close()
            if limited or failed >= 3:
                why = type(e).__name__
                break
        time.sleep(0.1)
    print(f"Garmin year tracks: {got}/{tried} of {len(picks)}, {time.time() - t0:.1f}s, {why}", flush=True)


def year_garmin(data, year):
    client, session = garmin_client(data)
    acts = client.get_activities_by_date(f'{year}-01-01', f'{year}-12-31')
    out, gps = [], []
    for a in acts or []:
        sport = (a.get('activityType') or {}).get('typeKey', '')
        if not wanted_year_sport(sport, bool(data.get('rides'))):
            continue
        st = a.get('startTimeLocal') or ''
        if not st.startswith(str(year)):
            continue
        la, lo = a.get('startLatitude'), a.get('startLongitude')
        out.append(year_item(st[:10], st[11:16], (a.get('distance') or 0) / 1000,
                             a.get('movingDuration') or a.get('duration') or 0, a.get('elevationGain') or 0, sport,
                             [round(la, 5), round(lo, 5)] if ll_ok(la, lo) else None, a.get('maxElevation')))
        if ll_ok(la, lo) and a.get('activityId'):
            gps.append((out[-1], a['activityId']))
    if data.get('garminRoutes') and gps:
        garmin_tracks_safely(client, gps)
    units = 'km'
    try:
        if (client.get_unit_system() or '').lower().startswith('statute'):
            units = 'mi'
    except Exception as e:
        print(f"Garmin unit system failed: {e}")
    name = ''
    try:
        name = client.get_full_name() or ''
    except Exception:
        pass
    res = {'data': out, 'units': units, 'name': name}
    if session:
        res['session'] = session
    return res


def year_strava(data, year):
    """release: true를 보내는 화면이면 기록을 다 받은 뒤 스트라바 연결을 끊음."""
    opened = {}
    try:
        res = year_strava_load(data, year, opened)
    except Exception:
        # 방금 새로 연결했는데 불러오기에 실패하면 화면은 토큰을 받지 못하므로, 자리만 차지하지 않게 끊음
        if data.get('release') and opened.get('token'):
            seats.release(opened['token'])
        raise
    if data.get('release') and seats.release(opened.get('token') or data.get('token')):
        res.pop('token', None)
        res.pop('tokenExpiresAt', None)
        res['released'] = True
    return res


def year_strava_load(data, year, opened):
    all_routes = bool(data.get('routes'))  # 코스 장용: 모든 기록의 경로선을 보냄
    token, expires = data.get('token'), None
    if not token:
        code = data.get('code')
        if not code:
            raise ValueError('code or token required')
        r = requests.post('https://www.strava.com/oauth/token', data={
            'client_id': STRAVA_CLIENT_ID, 'client_secret': STRAVA_CLIENT_SECRET,
            'code': code, 'grant_type': 'authorization_code'}, timeout=20)
        r.raise_for_status()
        tj = r.json()
        token, expires = tj.get('access_token'), tj.get('expires_at')
        opened['token'] = token
        opened['me'] = tj
    headers = {'Authorization': f'Bearer {token}'}
    after = int(datetime(year, 1, 1).timestamp()) - 14 * 3600   # 시간대 여유 (현지 날짜로 다시 거름)
    before = int(datetime(year + 1, 1, 1).timestamp()) + 14 * 3600
    out = []
    for page in range(1, 9):  # 200개 × 최대 8번 = 1,600개
        seats.check()
        r = requests.get('https://www.strava.com/api/v3/athlete/activities', headers=headers,
                         params={'after': after, 'before': before, 'per_page': 200, 'page': page}, timeout=30)
        seats.usage(r)
        seats.check()
        if r.status_code == 401:
            raise PermissionError('token expired')
        r.raise_for_status()
        batch = r.json() or []
        for a in batch:
            sport = a.get('sport_type') or a.get('type') or ''
            if not wanted_year_sport(sport, bool(data.get('rides'))):
                continue
            st = a.get('start_date_local') or ''
            if not st.startswith(str(year)):
                continue
            ll = a.get('start_latlng') or []
            elev = a.get('total_elevation_gain') or 0
            poly = (a.get('map') or {}).get('summary_polyline') or None
            out.append(year_item(st[:10], st[11:16], (a.get('distance') or 0) / 1000, a.get('moving_time') or 0,
                                 elev, sport, [round(ll[0], 5), round(ll[1], 5)] if len(ll) == 2 else None,
                                 a.get('elev_high'), a.get('workout_type') == 1,
                                 poly if all_routes or elev >= 150 else None))  # routes가 없으면 산을 찾을 때 필요한, 오르막 있는 기록만
        if len(batch) < 200:
            break
    units, name = 'km', ''
    try:
        units, name = strava_me(headers, data, opened.get('me') or {})
    except Exception as e:
        print(f"Strava athlete fetch failed: {e}")
    res = {'data': out, 'units': units, 'name': name}
    if expires:
        res['token'], res['tokenExpiresAt'] = token, expires
    return res


def coros_track(base, token, uid, item, all_routes=False):
    """코로스 기록 1개의 GPX → 시작 위치, 최고 고도, 산 찾기용 간단 경로 [[위도, 경도], ...]."""
    try:
        info = coros_get(base, token, uid, 'activity/detail/download',
                         {'labelId': item['_id'], 'sportType': item['_st'], 'fileType': 1}, method='POST')
        url = info.get('fileUrl')
        if not url:
            return
        pts = gpx_track(requests.get(url, timeout=20).content)
        if len(pts) < 2:
            return
        item['start'] = [round(pts[0][0], 5), round(pts[0][1], 5)]
        els = [p[2] for p in pts if p[2] is not None]
        if els:
            item['maxEl'] = round(max(els))
        if all_routes or item['elev'] >= 150:
            step = max(1, len(pts) // 150)
            item['track'] = [[round(p[0], 5), round(p[1], 5)] for p in pts[::step]]
    except Exception as e:
        print(f"COROS year gpx failed {item.get('_id')}: {e}")


def year_coros(data, year):
    base, token, uid, first, session = coros_open(data, {'pageNumber': 1, 'size': 100})
    out, done = [], False
    for page in range(1, 16):  # 100개 × 최대 15쪽
        lst = first if page == 1 else coros_get(base, token, uid, 'activity/query', {'pageNumber': page, 'size': 100})
        rows = lst.get('dataList') or []
        for a in rows:
            t0 = int(a.get('startTime') or 0)
            if not t0:
                continue
            local = datetime.utcfromtimestamp(t0 + int(a.get('startTimezone') or 0) * 15 * 60)
            if local.year > year:
                continue
            if local.year < year:
                done = True  # 최신순이라 이전 해가 나오면 끝
                break
            st = int(a.get('sportType') or 0)
            name = COROS_SPORTS.get(st) or (COROS_RIDES.get(st) if data.get('rides') else None)
            if not name:
                continue
            it = year_item(local.strftime('%Y-%m-%d'), local.strftime('%H:%M'), float(a.get('distance') or 0) / 1000,
                           int(a.get('workoutTime') or a.get('totalTime') or 0), float(a.get('ascent') or 0), name)
            it['_id'], it['_st'] = str(a.get('labelId') or ''), st
            out.append(it)
        if done or len(rows) < 100:
            break
    # 코로스 목록에는 위치가 없어서 GPX를 받아야 함 → 트레일·하이킹 최대 60개 + 자전거 최근 40개 + 나머지는 최근 40개만
    ride = [i for i in out if is_ride(i['sport'])]
    mtn = [i for i in out if i not in ride and ('trail' in i['sport'] or 'hik' in i['sport'] or 'mountain' in i['sport'])][:60]
    rest = [i for i in out if i not in mtn and i not in ride][:40] + ride[:40]
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(lambda i: coros_track(base, token, uid, i, bool(data.get('routes'))), mtn + rest))
    for i in out:
        i.pop('_id', None)
        i.pop('_st', None)
    res = {'data': out, 'units': 'km', 'name': '', 'partialMap': len(out) > len(mtn) + len(rest)}
    if session:
        res['session'] = session
    return res


@app.route('/api/year', methods=['POST'])
def year_records():
    data = request.get_json(silent=True) or {}
    source = data.get('source')
    try:
        year = int(data.get('year') or datetime.now().year)
    except Exception:
        year = datetime.now().year
    try:
        if source == 'garmin':
            res = year_garmin(data, year)
        elif source == 'strava':
            res = year_strava(data, year)
        elif source == 'coros':
            res = year_coros(data, year)
        else:
            return jsonify({'success': False, 'message': 'unknown source'}), 400
        res['success'], res['year'] = True, year
        return jsonify(res)
    except GarminStep as s:
        return jsonify(s.payload), s.status
    except PermissionError as e:
        return jsonify({'success': False, 'message': str(e)}), 401
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        print(f"Year {source} Error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)
