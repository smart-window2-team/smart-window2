"""스마트 창문 서버 - 메인 진입점"""
from typing import Optional

from fastapi.staticfiles import StaticFiles

import functools
import hashlib
import json
import math
import os
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from typing import Literal

import uvicorn
from datetime import datetime, timezone, timedelta

from config import (
    AUTO_INTERVAL_SECONDS,
    CO2_VALID_MAX,
    CO2_VALID_MIN,
    DEMO_MODE,                  # ★ 시연 모드 사용 허용
    LOG_FILE,
    INDOOR_LOG_FILE,   # ★ 추가
    PORT,
    VENT_CYCLE_TEST,            # ★ 환기 주기 테스트 모드
    VENT_CYCLE_OPEN_SECONDS,
    VENT_CYCLE_CLOSE_SECONDS,
)
from external import get_kma_weather, get_location, get_nearest_station, get_outdoor_air, get_rain_outlook
import db   # ★ 기록·설정 저장 (MySQL)

app = FastAPI(title="스마트 창문 서버", version="2.0.0")
# ★ 추가: static 폴더를 /static 경로로 노출
BASE_DIR = Path(__file__).parent
app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static", html=False, check_dir=False),
    name="static"
)


# ★ 화면 파일(HTML/CSS)은 브라우저가 매번 최신인지 확인하게 함
#   → 수정 후 강력 새로고침(Ctrl+F5) 안 해도 바로 반영 (안 바뀌었으면 저장본 사용이라 느려지지 않음)
@app.middleware("http")
async def no_stale_frontend(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

# ── 시간 (KST, tzdata 없어도 동작) ────────────────────────────────────────
try:
    from zoneinfo import ZoneInfo
    KST = ZoneInfo("Asia/Seoul")
except Exception:
    KST = timezone(timedelta(hours=9))


def now_str() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def now_local() -> datetime:
    """DB 에 넣는 시각: 한국 시간, 시간대 표시 없는 값 (서버가 어느 나라에 있든 같게)"""
    return datetime.now(KST).replace(tzinfo=None)


# ── 전역 상태 (스레드 안전) ────────────────────────────────────────────────
state_lock = threading.Lock()
stop_event = threading.Event()

# 상태 정의
state = {
    "mode": "auto",
    "window_status": "closed",
    "last_reason": "서버 시작",
    "source": "system",
    "weather": None,
    "air": None,
    "indoor": None,
    "co2_high_since": None,      # CO₂ 가 CO2_URGENT 이상으로 계속된 시작 시각 (ISO)
    "co2_high_for": 0,           # 그때부터 '마지막으로 받은 높은 값'까지 이어진 시간(초). 값이 끊기면 늘어나지 않음
    "co2_invalid_at": None,      # 말이 안 되는 CO₂ 값을 마지막으로 받은 시각 (ISO)
    "station": None,
    "lat": None,
    "lon": None,
    "timer_end_at": None,        # ★ 추가: 만료 시각 (ISO string)
    "timer_duration": None,      # ★ 추가: 설정한 시간 (초)
    "decided_at": None,          # ★ 추가: 마지막 자동 판단 시각
    "last_rule": None,           # ★ 추가: 마지막 자동 판단 규칙 (대시보드 '쉬운 말' 이유 표시용)
    # ── 자동 환기 진행 상태 ──
    "vent_end_at": None,         # 지금 환기가 끝날 예정 시각 (ISO). None 이면 환기 중이 아님
    "vent_started_at": None,     # 지금 환기를 시작한 시각 (ISO)
    "vent_trigger": None,        # 지금 환기를 하는 이유: schedule(정기) / co2 / indoor_pm
    "vent_short": False,         # 바깥이 나빠서 짧게(10분) 하는 환기인가
    "vent_held": None,           # 비·강풍 등으로 멈춘 환기 {"elapsed", "left", "trigger", "short", "at"(멈춘 시각), "skip_wait"(5분 건너뛰기)}
    "vent_rest_until": None,     # 환기 후 쉬는 시간이 끝나는 시각 (ISO)
    "vent_end_reason": None,     # 마지막 환기가 끝난 이유: time(시간 다 됨) / early(일찍 닫음) / outdoor(바깥 나빠짐)
    "last_vent_end": None,       # 마지막 환기가 끝난 시각 (ISO)
    "wind_hold": False,          # 강풍으로 닫아 둔 상태 (바람이 충분히 잦아들 때까지 유지)
    "slot_done": None,           # 처리한 정기 환기 회차 ("2026-10-08 15:00")
    "slot_pending": None,        # 정기 시각이 됐지만 아직 못 연 회차
    "vent_schedule": None,       # 사용자가 정한 정기 환기 시각 ["HH:MM" ×3]. None 이면 아직 안 정함 → 기본 시각 사용
    # ── 처음 설정 / 기기 ──
    "onboarded": False,          # 처음 설정(위치·기기·정기 환기)을 마쳤는가. False 면 대시보드가 처음 화면을 보여 줌
    "device": None,              # 사용자가 연결한 기기 이름
    "devices": {},               # 최근에 데이터를 보낸 기기 {이름: {"name", "last_seen"}}
    # ── 빗물 센서 ──
    "rain_value": None,          # 마지막으로 받은 빗물 센서 값 (0.0~1.0)
    "rain_updated_at": None,     # 그 값을 받은 시각 (ISO)
    "rain_raining": False,       # 빗물 센서로 본 '지금 비가 옴'
    "rain_dry_since": None,      # 비로 판단한 뒤 마르기 시작한 시각 (ISO)
    "rain_fault": False,         # 값이 0 에 붙어 있음 → 센서 선이 빠진 것으로 보고 판단에 안 씀
    # ── 시연 모드 ──
    "demo": None,                # 켜져 있으면 {"values", "preset", "until", "saved", "paused"}. 저장하지 않으므로 재시작하면 꺼짐
    # ── 바깥 값 받기 ──
    "refreshing": False,         # 위치를 바꿔서 새 위치의 값을 받는 중
    "rain_outlook": None,        # 앞으로 48시간 비 소식 (단기예보, 화면 표시용)
    "loc_token": 0,              # 위치를 바꿀 때마다 1 증가 (늦게 도착한 예전 위치 값을 버리는 데 사용)
    "data_token": None,          # 지금 가진 날씨·공기 값을 받았을 때의 loc_token
    "updated_at": now_str(),
}

# ── 로그 저장용 타이머 ─────────────────────────────
_last_indoor_log_time = None   # 마지막 저장 시각
LOG_INTERVAL_SECONDS = 60      # 1분에 한 번

# ── 판단 기준값 (decide_window / explain_window 공통) ──────────────────────
# 근거: CO₂ 1,000ppm = 실내공기질 관리법 유지기준 / 미세먼지 등급 = 환경부 예보 등급
#       하루 3번 · 한 번에 30분(바깥이 나쁘면 10분) 환기 = 환경부 권고
WIND_CLOSE = 5.0                  # 이상이면 강풍 → 닫힘
WIND_REOPEN = 4.0                 # 강풍으로 닫은 뒤에는 이 아래로 내려가야 다시 열 수 있음 (열렸다 닫혔다 방지)
CO2_VENT = 1000                   # 이상이면 환기 필요
CO2_URGENT = 2000                 # 이상이면 바깥이 매우나빠도 짧게 환기
CO2_CLEAR = 700                   # 미만이면 충분히 환기됨 → 일찍 닫기
URGENT_CONFIRM_SECONDS = 30       # CO2_URGENT 이상이 이 시간 동안 계속되고 (순간적으로 튄 값 거르기)
URGENT_REST_SECONDS = 5 * 60      #   닫힌 지 이만큼 지났으면, 바깥이 좋음·보통일 때 쉬는 중에도 다시 엶
PM10_BAD, PM25_BAD = 80, 35       # 초과면 바깥 '나쁨' (환경부 예보 등급)
PM10_VBAD, PM25_VBAD = 150, 75    # 초과면 바깥 '매우나쁨'
INDOOR_PM_GAP = 5                 # 실내 미세먼지가 바깥보다 이만큼 이상 높고
INDOOR_PM_MIN = {"pm25": 15, "pm10": 30}   # 이 값 이상일 때만 '실내가 더 탁함' (둘 다 깨끗한데 여는 것 방지)
INDOOR_STALE_SECONDS = 300        # 센서값이 이보다 오래됐으면 판단에 쓰지 않음 (라즈베리파이 꺼짐)
# 비·강풍·바깥 미세먼지 정보 없음으로 멈춘 환기는 괜찮아지면 이어서 함 (아래 시간은 직접 정한 값)
HOLD_RULES = ("rain", "wind", "no_air")
HOLD_WAIT_SECONDS = 5 * 60        # 닫힌 뒤 최소 이만큼 지나야 이어서 함 (비가 오다 그치기를 반복해도 바로바로 여닫지 않게)
HOLD_MAX_SECONDS = 60 * 60        # 이보다 오래 멈췄으면 남은 시간을 버리고 새로 판단
HOLD_MIN_LEFT_SECONDS = 3 * 60    # 남은 시간이 이보다 짧으면 환기가 끝난 것으로 봄
SENSOR_FIELD_STALE_SECONDS = 30   # 항목별(CO₂, 미세먼지 등)로 이보다 오래 새 값이 없으면 그 항목만 쓰지 않음
# 빗물 센서 (SZH-SSBH-022 + MCP3008, 0.0 = 물에 덮임 ~ 1.0 = 완전 건조)
RAIN_WET_BELOW = 0.55             # 이 미만이면 '젖음' (0.55~0.79 보슬비·한두 방울은 무시)
RAIN_DRY_FROM = 0.80              # 이 이상이면 '마름' (이슬·습기 포함)
RAIN_CONFIRM_SECONDS = 30         # 최근 이 시간 동안의 값 중
RAIN_CONFIRM_RATIO = 0.8          #   이 비율 이상이 젖음이면 '비' (한 방울·잠깐 튄 물은 걸러짐)
RAIN_CLEAR_SECONDS = 10 * 60      # 비로 판단한 뒤에는 이 시간 동안 계속 말라 있어야 '그침'
RAIN_BONE_DRY = 0.95              # 이 이상(완전 건조)이 계속되면
RAIN_CLEAR_FAST_SECONDS = 2 * 60  #   이 시간만 지나도 '그침' (판을 닦았거나 잘못 감지한 경우)
RAIN_STALE_SECONDS = 60           # 빗물 센서 값이 이보다 오래됐으면 판단에 쓰지 않음
RAIN_FAULT_BELOW = 0.02           # 이 미만은 비가 아니라 '선 빠짐' (빈 입력은 0V 로 읽혀 폭우처럼 보임)
PM_AVG_SECONDS = 60               # 실내 미세먼지는 최근 이 시간 값의 평균으로 보여 주고 판단 (PMS7003 저농도 오차 ±10㎍/㎥)
RAIN_LEVELS = ((0.95, "완전 건조"), (0.80, "이슬·습기"), (0.55, "보슬비"), (0.25, "일반 비"), (0.0, "폭우·물 고임"))

VENT_SCHEDULE = ("10:00", "15:00", "20:00")   # 정기 환기 기본 시각 (하루 3번) — 사용자가 정하지 않았을 때
SCHEDULE_MIN_GAP_SECONDS = 2 * 60 * 60        # 사용자가 정하는 정기 환기 시각끼리의 최소 간격
SCHEDULE_WINDOW_SECONDS = 30 * 60 # 정기 시각에 비·강풍 등으로 못 열면 이 시간 동안 다시 시도, 지나면 그 회차는 건너뜀
SCHEDULE_SKIP_SECONDS = 60 * 60   # 정기 시각 전 이 시간 안에 환기했으면 그 회차는 생략
VENT_SECONDS = 30 * 60            # 한 번 환기하는 시간 (바깥 좋음·보통)
SHORT_VENT_SECONDS = 10 * 60      # 바깥이 나쁠 때 짧게 여는 시간
EARLY_CLOSE_SECONDS = 10 * 60     # 이만큼은 열어 둔 뒤에야 '일찍 닫기' 가능
VENT_REST_SECONDS = 30 * 60       # 환기 뒤 다시 열지 않고 쉬는 시간            


def judge_wind(weather):
    """창문 판단에 쓰는 풍속: 관측과 1시간 안 예보 중 최대 (없으면 화면용 풍속)"""
    weather = weather or {}
    value = weather.get("wind_judge")
    return value if value is not None else weather.get("wind_speed")


def outdoor_level(air):
    """바깥 대기질 → 'vbad' / 'bad' / 'ok' / None(정보 없음)"""
    pm10, pm25 = air.get("pm10"), air.get("pm25")
    if pm10 is None and pm25 is None:
        return None
    if (pm10 and pm10 > PM10_VBAD) or (pm25 and pm25 > PM25_VBAD):
        return "vbad"
    if (pm10 and pm10 > PM10_BAD) or (pm25 and pm25 > PM25_BAD):
        return "bad"
    return "ok"


def indoor_dirtier(indoor, air):
    """실내 미세먼지가 바깥보다 확실히 높은 항목 (name, 실내, 바깥) 또는 None"""
    for key, name in (("pm10", "PM10"), ("pm25", "PM2.5")):
        i_v, o_v = indoor.get(key), air.get(key)
        if i_v is not None and o_v is not None and i_v >= INDOOR_PM_MIN[key] and i_v - o_v >= INDOOR_PM_GAP:
            return name, i_v, o_v
    return None


rain_samples = deque(maxlen=240)   # 최근 빗물 센서 값 [(시각, 값)] (state_lock 안에서 다룸)
pm_samples = deque(maxlen=240)     # 최근 실내 미세먼지 순간값 [(시각, {"pm25", "pm10"})] (state_lock 안에서 다룸)


def smooth_pm(received, now_dt):
    """실내 미세먼지 순간값 → 최근 1분 이동 평균 (state_lock 을 잡은 채로 호출)
    값이 올 때마다(5초) 다시 계산하므로 화면은 5초마다 바뀌되 크게 튀지 않음.
    돌려주는 값: {"pm25": 평균, "pm10": 평균, "pm25_raw": 순간값, "pm10_raw": 순간값} (받은 항목만)
                 + "pm_at": 미세먼지를 받은 시각 (updated_at 은 CO₂만 와도 바뀌므로 따로 남김)"""
    raw = {k: received[k] for k in ("pm25", "pm10") if k in received}
    if not raw:
        return {}
    if pm_samples and (now_dt - pm_samples[-1][0]).total_seconds() > SENSOR_FIELD_STALE_SECONDS:
        pm_samples.clear()                             # 끊겼다가 다시 옴 → 끊기기 전 값을 평균에 섞지 않음
    pm_samples.append((now_dt, raw))
    while pm_samples and (now_dt - pm_samples[0][0]).total_seconds() > PM_AVG_SECONDS:
        pm_samples.popleft()
    out = {}
    for k, v in raw.items():
        vals = [s[k] for _, s in pm_samples if k in s]
        out[k] = round(sum(vals) / len(vals), 1)
        out[f"{k}_raw"] = v
    out["pm_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    return out


def normalize_rain(value):
    """빗물 센서 값을 0.0~1.0 으로 맞춤. MCP3008 원래 값(0~1023)으로 와도 비율로 바꿈, 음수는 버림"""
    if value is None or value < 0:
        return None
    if value > 1:
        value = value / 1023 if value <= 1023 else 1.0
    return round(value, 3)


def rain_level(value):
    """빗물 센서 값 → 상태 이름 (완전 건조 / 이슬·습기 / 보슬비 / 일반 비 / 폭우·물 고임)"""
    return next(name for edge, name in RAIN_LEVELS if value >= edge) if value is not None else None


def update_rain(value, now_dt):
    """빗물 센서 값 하나 반영 (state_lock 을 잡은 채로 호출). 비/그침이 바뀌면 True
    - 비: 최근 30초 값의 80% 이상이 젖음(0.55 미만)이고, 20초 이상 쌓였을 때 → 한 방울은 걸러짐
    - 그침: 비로 판단한 뒤 10분 동안 계속 마름(0.80 이상)
    - 0.02 미만: 선이 빠진 것(센서 이상)으로 보고 비 판단을 멈춤"""
    state["rain_value"] = value
    state["rain_updated_at"] = now_dt.isoformat()
    if value < RAIN_FAULT_BELOW:
        was = state["rain_raining"]
        state["rain_fault"] = True
        state["rain_raining"] = False
        state["rain_dry_since"] = None
        rain_samples.clear()                           # 다시 연결되면 처음부터 30초 확인
        return was
    state["rain_fault"] = False
    rain_samples.append((now_dt, value))
    recent = [(t, v) for t, v in rain_samples if (now_dt - t).total_seconds() <= RAIN_CONFIRM_SECONDS]
    was = state["rain_raining"]
    if not was:
        span = (now_dt - recent[0][0]).total_seconds()
        wet = sum(1 for _, v in recent if v < RAIN_WET_BELOW)
        if span >= RAIN_CONFIRM_SECONDS * 2 / 3 and wet >= len(recent) * RAIN_CONFIRM_RATIO:
            state["rain_raining"] = True
            state["rain_dry_since"] = None
    elif value >= RAIN_DRY_FROM:
        since = datetime.fromisoformat(state["rain_dry_since"]) if state["rain_dry_since"] else now_dt
        state["rain_dry_since"] = since.isoformat()
        if rain_clear_left(since, now_dt) <= 0:
            state["rain_raining"] = False
            state["rain_dry_since"] = None
    else:
        state["rain_dry_since"] = None                 # 다시 젖음 → 마른 시간 처음부터
    return state["rain_raining"] != was


def rain_clear_left(dry_since, now_dt):
    """비로 판단한 뒤 마르기 시작했을 때, '그침'까지 남은 초 (state_lock 안에서 호출)
    마른 뒤 계속 완전 건조(0.95 이상)였으면 2분, 아니면(축축함 0.80~0.94 포함) 10분"""
    dry = [v for t, v in rain_samples if t >= dry_since]
    need = RAIN_CLEAR_FAST_SECONDS if dry and min(dry) >= RAIN_BONE_DRY else RAIN_CLEAR_SECONDS
    return max(0, need - (now_dt - dry_since).total_seconds())


def rain_sensor_on(snap, now_dt):
    """판단에 쓸 '빗물 센서가 비를 감지함' (값이 1분 넘게 안 오면 쓰지 않음)"""
    at = snap.get("rain_updated_at")
    if not at or (now_dt - datetime.fromisoformat(at)).total_seconds() > RAIN_STALE_SECONDS:
        return False
    return bool(snap.get("rain_raining"))


def clean_sensor_values(received):
    """센서값 중 쓸 수 없는 것을 뺌 → (쓸 값, CO₂ 값이 잘못됐는지)
    CO₂ 가 정상 범위를 벗어나면 같은 센서(SCD30)에서 온 온도·습도도 믿을 수 없으므로 함께 버림"""
    good = {k: v for k, v in received.items() if not isinstance(v, float) or math.isfinite(v)}
    bad_co2 = "co2" in received and not CO2_VALID_MIN <= good.get("co2", -1) <= CO2_VALID_MAX
    if bad_co2:
        good = {k: v for k, v in good.items() if k not in db.SCD30_FIELDS}
    return good, bad_co2


def stale_fields(indoor, now_dt):
    """30초 넘게 새 값이 없는 실내 항목 (항목별 수신 시각 *_at 이 없으면 판단하지 않음)"""
    def old(k):
        try:
            at = datetime.strptime(indoor[f"{k}_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        except (KeyError, TypeError, ValueError):
            return False
        return (now_dt - at).total_seconds() > SENSOR_FIELD_STALE_SECONDS
    return [k for k in db.INDOOR_FIELDS if k in indoor and old(k)]


def drop_stale(indoor, now_dt):
    """오래된 항목을 뺀 실내 값 (원본은 그대로)"""
    drop = set(stale_fields(indoor, now_dt))
    return {k: v for k, v in indoor.items() if k not in drop and k.removesuffix("_raw") not in drop}


def usable_indoor(indoor, now_dt):
    """판단에 쓸 실내 센서값. 마지막 수신이 오래됐으면(라즈베리파이 꺼짐) 빈 값
    일부 센서만 멈췄으면 30초 넘게 새 값이 없는 항목만 뺌"""
    if not indoor:
        return {}
    try:
        seen = datetime.strptime(indoor["updated_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
    except (KeyError, TypeError, ValueError):
        return indoor
    return drop_stale(indoor, now_dt) if (now_dt - seen).total_seconds() <= INDOOR_STALE_SECONDS else {}


def vent_seconds(short):
    """한 번 환기하는 시간(초). 환기 주기 테스트 모드에서는 테스트 값"""
    if VENT_CYCLE_TEST:
        return VENT_CYCLE_OPEN_SECONDS
    return SHORT_VENT_SECONDS if short else VENT_SECONDS


def rest_seconds():
    return VENT_CYCLE_CLOSE_SECONDS if VENT_CYCLE_TEST else VENT_REST_SECONDS


def dur_text(seconds):
    return f"{seconds // 60}분" if seconds >= 120 else f"{seconds}초"


# ── 정기 환기 시각 ─────────────────────────────────────────────────────────
def vent_schedule():
    """지금 쓰는 정기 환기 시각 (사용자가 정한 값, 없으면 기본값)"""
    return tuple(state.get("vent_schedule") or VENT_SCHEDULE)


def check_schedule(times):
    """정기 환기 시각 검사 → 정렬한 ["HH:MM" ×3]. 잘못되면 ValueError(이유)"""
    if len(times) != 3:
        raise ValueError("정기 환기 시각은 3개를 정해야 해요")
    minutes = []
    for t in times:
        try:
            hour, minute = map(int, t.split(":"))
        except (ValueError, AttributeError):
            raise ValueError(f"시각 형식이 올바르지 않아요: {t}")
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError(f"시각 형식이 올바르지 않아요: {t}")
        minutes.append(hour * 60 + minute)
    minutes.sort()
    gap = SCHEDULE_MIN_GAP_SECONDS // 60
    gaps = [minutes[1] - minutes[0], minutes[2] - minutes[1], minutes[0] + 24 * 60 - minutes[2]]   # 마지막 → 다음 날 첫 회차까지 포함
    if min(gaps) < gap:
        raise ValueError(f"정기 환기 시각끼리는 {gap // 60}시간 이상 떨어져야 해요")
    return [f"{m // 60:02d}:{m % 60:02d}" for m in minutes]


def _slot_times(day):
    for hhmm in vent_schedule():
        hour, minute = map(int, hhmm.split(":"))
        yield day.replace(hour=hour, minute=minute, second=0, microsecond=0)


def current_slot(now_dt):
    """지금이 정기 환기 시간대(정기 시각 ~ +30분) 안이면 그 정기 시각, 아니면 None"""
    for slot in _slot_times(now_dt):
        if slot <= now_dt < slot + timedelta(seconds=SCHEDULE_WINDOW_SECONDS):
            return slot
    return None


def next_slot(now_dt):
    """다음 정기 환기 시각 (오늘 남은 게 없으면 내일 첫 회차)"""
    later = [s for s in _slot_times(now_dt) if s > now_dt]
    return later[0] if later else next(_slot_times(now_dt + timedelta(days=1)))


def slot_key(slot):
    return slot.strftime("%Y-%m-%d %H:%M")


# ── 자동 판단 로직 ─────────────────────────────────────────────────────────
# ── 시연 모드 (영상 촬영용) ────────────────────────────────────────────────
# 실제로 받은 바깥 값(state["weather"], state["air"])은 그대로 두고, 판단하기 직전에 바꾼 항목만 시연 값으로 씀
DEMO_SECONDS = 30 * 60             # 마지막으로 값을 바꾼 뒤 이 시간이 지나면 자동으로 꺼짐
DEMO_TAG = "[시연] "               # 시연 중에 창문을 여닫은 기록 앞에 붙임
# 시연이 끝나면 되돌릴 실제 운영 정보 (시연 때문에 진짜 정기 환기·쉬는 시간이 달라지지 않게)
DEMO_KEEP = ("vent_held", "vent_rest_until", "vent_end_reason", "last_vent_end", "wind_hold", "slot_done")
decide_lock = threading.RLock()    # 자동 판단과 시연 켜기/끄기를 한 번에 하나씩 (기록 순서가 섞이지 않게)


def one_at_a_time(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with decide_lock:
            return func(*args, **kwargs)
    return wrapper


def demo_outdoor(weather, air, demo):
    """판단과 화면에 쓸 바깥 값: 시연 중이면 바꾼 항목만 시연 값으로 (원래 값은 건드리지 않음)
    실제 값을 못 받았어도 비와 바람(날씨), 미세먼지 중 하나 이상(대기질)을 정했으면 그 값으로 시연할 수 있음"""
    if not demo:
        return weather, air
    v = demo["values"]
    wind, rain = v.get("wind"), v.get("rain")
    if weather or (wind is not None and rain is not None):
        weather = dict(weather or {})
        if wind is not None:
            weather.update(wind_speed=wind, wind_judge=wind, wind_observed=wind)
        if rain is not None:
            weather.update(precipitation_code=int(rain), precipitation="rain" if rain else "none")
            if not rain:
                weather.update(sky="clear", sky_code=1)
    pm = {k: v[k] for k in ("pm25", "pm10") if v.get(k) is not None}
    if pm:
        air = {k: x for k, x in (air or {}).items() if k not in {f"{p}_{s}" for p in pm for s in ("flag", "from", "at")}}
        air = {"pm25": None, "pm10": None, **air, **pm}
    return weather, air


def judge_context(snap, now_dt, slot_due):
    """상태 → decide_window 가 보는 '지금 상황'
    vent: 진행 중인 환기 / resting: 환기 후 쉬는 중 / slot_due: 정기 환기를 할 차례"""
    parse = lambda v: datetime.fromisoformat(v) if v else None
    end, rest = parse(snap.get("vent_end_at")), parse(snap.get("vent_rest_until"))
    vent = None
    if end:
        vent = {"started": parse(snap.get("vent_started_at")) or now_dt, "end": end,
                "trigger": snap.get("vent_trigger") or "schedule", "short": bool(snap.get("vent_short"))}
    slot = current_slot(now_dt)
    last_end = parse(snap.get("last_vent_end"))
    closed_long = bool(last_end) and (now_dt - last_end).total_seconds() >= URGENT_REST_SECONDS
    return {
        "now": now_dt, "vent": vent,
        # 쉬는 중에도 열 수 있는 상태: CO₂ 매우 높음이 30초 계속 + 닫힌 지 5분 지남 (환기 주기 테스트에서는 쓰지 않음)
        "urgent_ready": not VENT_CYCLE_TEST and closed_long and snap.get("co2_high_for", 0) >= URGENT_CONFIRM_SECONDS,
        "held": snap.get("vent_held"),
        "resting": bool(rest and now_dt < rest),
        "rest_left": max(0, round((rest - now_dt).total_seconds())) if rest else 0,
        "wind_hold": bool(snap.get("wind_hold")),
        "rain_sensor": rain_sensor_on(snap, now_dt),
        "demo": bool(snap.get("demo")),
        "slot_due": slot_due,
        "slot_label": slot.strftime("%H:%M") if slot else None,
        "next_label": next_slot(now_dt).strftime("%H:%M"),
    }


def safety_block(weather, air, ctx):
    """창문을 열면 안 되는 안전 이유 (규칙, 기록할 말). 없으면 None"""
    if not weather or not air:
        return "no_data", "데이터 수신 실패 → 안전모드"
    if weather.get("precipitation_code", 0) != 0:
        return "rain", f"강수({weather.get('precipitation')}) → 닫힘"
    if ctx.get("rain_sensor"):
        return "rain", "빗물 센서 비 감지 → 닫힘"
    wind = judge_wind(weather) or 0
    if wind >= WIND_CLOSE or (ctx.get("wind_hold") and wind >= WIND_REOPEN):
        return "wind", f"강풍({wind}m/s) → 닫힘"
    if outdoor_level(air) is None:                    # 응답은 왔지만 PM10·PM2.5 값이 둘 다 없음 → 바깥이 깨끗한지 모름
        return "no_air", "미세먼지 정보 없음(PM10·PM2.5) → 닫힘"
    return None


def decide_window(weather, air, indoor=None, ctx=None):
    """바깥 날씨·대기질 + 실내 센서 + 지금 상황(ctx)으로 open/closed 판단
    순서: ① 안전(비·강풍·바깥 매우나쁨) → ② 일정(정기 환기) → ③ 센서(환기가 필요할 때)
    rule: 어떤 규칙으로 결정됐는지 (대시보드 '판단 근거'·'쉬운 말' 이유 표시용)
      no_data / no_air / rain / wind / outdoor_vbad / outdoor_bad : 닫힘
      vent(30분) / vent_short(10분) : 시간을 정해 열림.  trigger: schedule / co2 / indoor_pm
      vent_hold : 멈춘 환기를 이어서 하기 전에 기다리는 중이라 닫힘
      vent_rest : 환기 후 쉬는 중이라 닫힘 / idle : 환기할 필요가 없어 닫힘
    start: 새로 환기를 시작함 / ended: 진행 중이던 환기를 끝냄 (time / early / outdoor)"""
    ctx = ctx or {}
    now_dt = ctx.get("now") or datetime.now(KST)
    vent = ctx.get("vent")
    closed = lambda rule, reason, **more: {"window_status": "closed", "rule": rule, "reason": reason, **more}

    # ── ① 안전: 언제든 닫음 (환기 중이어도 중단) ──
    blocked = safety_block(weather, air, ctx)
    if blocked:
        return closed(*blocked)

    pm10, pm25 = air.get("pm10"), air.get("pm25")
    indoor = indoor or {}
    co2 = indoor.get("co2")
    dirty = indoor_dirtier(indoor, air)
    level = outdoor_level(air)

    # ── 환기 중: 계속 열어 둘지, 끝낼지 ──
    if vent:
        elapsed = (now_dt - vent["started"]).total_seconds()
        done = lambda ended, reason: closed("vent_rest", reason, ended=ended, trigger=vent["trigger"])
        if now_dt >= vent["end"]:
            return done("time", "환기 끝 → 닫힘")
        if level == "vbad" and not (vent["short"] and vent["trigger"] == "co2"):
            return done("outdoor", f"바깥 매우나쁨(PM2.5 {pm25}) → 환기 종료")
        if level == "bad" and elapsed >= SHORT_VENT_SECONDS:
            return done("outdoor", f"바깥 나쁨(PM2.5 {pm25}) → 환기 종료")
        if (level not in ("bad", "vbad") and elapsed >= EARLY_CLOSE_SECONDS
                and co2 is not None and co2 < CO2_CLEAR and not dirty):
            return done("early", f"충분히 환기됨(CO₂ {co2:.0f}ppm) → 일찍 닫힘")
        return {"window_status": "open", "rule": "vent_short" if vent["short"] else "vent",
                "trigger": vent["trigger"], "reason": "환기 중"}

    # ── 멈춘 환기가 있음: 이어서 할 때까지 닫아 둠 (이어서 할지는 check_held_vent 가 정함) ──
    if ctx.get("held"):
        return closed("vent_hold", "멈춘 환기를 곧 이어서 함 → 닫힘")

    # ── 환기 후 쉬는 중: 다시 열지 않음 (CO₂ 매우 높음이 계속되고 바깥이 좋음·보통이면 예외) ──
    urgent = ctx.get("urgent_ready") and co2 is not None and co2 >= CO2_URGENT and level == "ok"
    if ctx.get("resting") and not urgent:
        return closed("vent_rest", "환기 후 쉬는 시간 → 닫힘")

    # ── 닫혀 있음: 환기를 시작할지 ──
    need = None                                       # 센서가 본 '환기가 필요한 이유'
    if co2 is not None and co2 >= CO2_VENT:
        need = ("co2", f"CO₂ 높음({co2:.0f}ppm)")
    elif dirty:
        need = ("indoor_pm", f"실내 {dirty[0]}({dirty[1]}) > 바깥({dirty[2]})")
    regular = ("schedule", f"정기 환기({ctx.get('slot_label')})") if ctx.get("slot_due") else None

    if level == "vbad":                               # 미세먼지 위해성이 더 큼 → CO₂가 매우 높을 때만 짧게
        if co2 is None or co2 < CO2_URGENT:
            return closed("outdoor_vbad", f"대기질 매우나쁨(PM10={pm10}, PM2.5={pm25}) → 닫힘")
        want, short, lead = ("co2", f"CO₂ 매우 높음({co2:.0f}ppm)"), True, f"바깥 매우나쁨(PM2.5 {pm25}) + "
    elif level == "bad":                              # 필요하거나 정기 시각일 때만 짧게
        want, short, lead = need or regular, True, f"바깥 나쁨(PM2.5 {pm25}) + "
        if not want:
            return closed("outdoor_bad", f"대기질 나쁨(PM10={pm10}, PM2.5={pm25}) → 닫힘")
    else:                                             # 바깥 좋음·보통: ③ 센서 → ② 일정
        want, short, lead = need or regular, False, ""
        if not want:
            return closed("idle", "환기 필요 없음 → 닫힘")

    trigger, why = want
    return {"window_status": "open", "rule": "vent_short" if short else "vent", "trigger": trigger,
            "short": short, "start": True,
            "reason": f"{lead}{why} → {dur_text(vent_seconds(short))} 환기"}


PRECIP_KO = {"rain": "비", "rain_snow": "비/눈", "snow": "눈", "drizzle": "빗방울",
             "sleet": "진눈깨비", "flurry": "눈날림"}


def explain_window(weather, air, indoor, decision, ctx=None):
    """대시보드 '판단 근거' 체크리스트. decide_window와 같은 기준값 사용
    level: ok(문제 없음) / warn(주의) / close(닫을 이유) / open(열 이유) / none(해당 없음·데이터 없음)
    decisive: 이번 결정을 만든 항목"""
    weather, air, indoor, ctx = weather or {}, air or {}, indoor or {}, ctx or {}
    rule = decision.get("rule")
    trigger = decision.get("trigger")
    venting = rule in ("vent", "vent_short")
    short = rule == "vent_short"                     # 바깥이 나빠서 짧게 환기하는 경우
    num = lambda v: f"{round(v):,}"
    checks = []

    def add(key, level, label, detail, decisive=False):
        checks.append({"key": key, "level": level, "label": label,
                       "detail": detail, "decisive": decisive})

    # 1) 강수
    if ctx.get("rain_sensor"):
        add("rain", "close", "빗물 센서가 비를 감지했어요", "", rule == "rain")
    elif not weather:
        add("rain", "none", "날씨 정보를 못 받았어요", "")
    elif weather.get("precipitation_code", 0) != 0:
        add("rain", "close", "비·눈이 와요",
            PRECIP_KO.get(weather.get("precipitation"), "강수"), rule == "rain")
    else:
        add("rain", "ok", "비·눈이 안 와요", "")

    # 2) 바람
    wind, now_wind = judge_wind(weather), weather.get("wind_speed")
    if wind is None:
        add("wind", "none", "풍속 정보가 없어요", "")
    else:
        # 화면 풍속보다 판단 풍속이 세면 '1시간 안에 세짐' 예보 때문 → 둘 다 보여 줌
        ahead = now_wind is not None and wind > now_wind
        detail = f"지금 {now_wind:.1f}m/s · 1시간 안에 {wind:.1f}m/s" if ahead else f"{wind:.1f}m/s"
        if wind >= WIND_CLOSE:
            add("wind", "close", "바람이 곧 강해져요" if ahead else "바람이 강해요", detail, rule == "wind")
        elif ctx.get("wind_hold") and wind >= WIND_REOPEN:
            add("wind", "close", "바람이 아직 강해요", f"{detail} · {WIND_REOPEN:.0f}m/s 아래가 되면 다시 확인", rule == "wind")
        else:
            add("wind", "ok", "바람이 괜찮아요", detail)

    # 3) 바깥 대기질
    pm10, pm25 = air.get("pm10"), air.get("pm25")
    level = outdoor_level(air)

    def pm_text(key, name):
        value, other = air.get(key), air.get(f"{key}_from")
        if value is None:
            return f"{name} {air.get(f'{key}_flag') or '값 없음'}"
        return f"{name} {num(value)}" + (f"({other} 측정소)" if other else "")

    detail = f"{pm_text('pm25', 'PM2.5')} · {pm_text('pm10', 'PM10')}"
    if not air:
        add("outdoor", "none", "바깥 대기질 정보가 없어요", "")
    elif level is None:
        add("outdoor", "close", "바깥 미세먼지 정보를 받지 못했어요", detail, rule == "no_air")
    else:
        if level == "vbad":
            add("outdoor", "close", "바깥 공기가 매우 나빠요", detail, rule == "outdoor_vbad" or short)
        elif level == "bad":
            add("outdoor", "warn", "바깥 공기가 나빠요", detail, rule == "outdoor_bad" or short)
        else:
            add("outdoor", "ok", "바깥 공기가 괜찮아요", detail)

    # 4) 정기 환기 (하루 3번)
    if ctx.get("demo"):
        add("schedule", "none", "시연 중에는 정기 환기를 하지 않아요", "")
    elif not VENT_CYCLE_TEST:
        if venting and trigger == "schedule":
            add("schedule", "open", "정기 환기 시간이에요", ctx.get("slot_label") or "", True)
        elif ctx.get("slot_due"):
            add("schedule", "warn", "정기 환기 시간이지만 지금은 열 수 없어요", ctx.get("slot_label") or "")
        else:
            add("schedule", "none", "정기 환기 시간이 아니에요", f"다음 {ctx.get('next_label') or '-'}")

    # 5) 실내 CO2
    co2 = indoor.get("co2")
    co2_decisive = venting and trigger == "co2"
    if co2 is None:
        add("co2", "none", "실내 CO₂ 측정값이 없어요", "")
    elif co2 >= CO2_URGENT:
        add("co2", "open", "실내 CO₂가 매우 높아요", f"{num(co2)}ppm", co2_decisive)
    elif co2 >= CO2_VENT:
        add("co2", "open", "실내 CO₂가 높아요", f"{num(co2)}ppm", co2_decisive)
    else:
        add("co2", "ok", "실내 CO₂는 괜찮아요", f"{num(co2)}ppm")

    # 6) 실내 vs 바깥 미세먼지
    pairs = [(indoor.get("pm25"), air.get("pm25"), "PM2.5"),
             (indoor.get("pm10"), air.get("pm10"), "PM10")]
    pairs = [p for p in pairs if p[0] is not None and p[1] is not None]
    dirty = indoor_dirtier(indoor, air)
    if not pairs:
        add("indoor_pm", "none", "실내·바깥 미세먼지를 비교할 수 없어요", "")
    elif dirty:
        add("indoor_pm", "open", "실내가 바깥보다 탁해요", f"{dirty[0]} 실내 {num(dirty[1])} · 바깥 {num(dirty[2])}",
            venting and trigger == "indoor_pm")
    else:
        i_v, o_v, name = pairs[0]
        add("indoor_pm", "ok", "실내 미세먼지는 괜찮아요", f"{name} 실내 {num(i_v)} · 바깥 {num(o_v)}")

    # 7) 비·강풍 등으로 멈춘 환기
    held = ctx.get("held")
    if held:
        add("hold", "warn", "환기를 잠시 멈췄어요", f"괜찮아지면 {dur_text(round(held['left']))} 이어서 해요", rule == "vent_hold")

    # 8) 환기 후 쉬는 시간
    if ctx.get("resting"):
        early = " · CO₂ 매우 높음이 계속되면 일찍 열어요" if not VENT_CYCLE_TEST and level == "ok" and (co2 or 0) >= CO2_URGENT else ""
        add("rest", "warn", "환기 후 쉬는 중이에요", f"{dur_text(ctx.get('rest_left', 0))} 남음{early}", rule == "vent_rest")

    return checks


# ── 기록 저장 (DB) ─────────────────────────────────────────────────────────
# 예전에는 JSON 파일 전체를 읽고 다시 썼음 → 지금은 DB 에 한 줄씩 넣음 (db.py)
EVENT_JSON_FILE = os.path.join(os.path.dirname(LOG_FILE), "window_events.json")   # 예전 활동 기록 (이전용)


def _db_safe(what, func, *args, **kwargs):
    """DB 작업이 실패해도 창문 제어는 계속되게: 에러는 로그만 남기고 넘어감"""
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        print(f"[DB] {what} 실패: {exc}")
        return None


def save_log(weather, air, decision):
    """바깥 날씨·공기와 그때의 자동 판단 기록 (자동 판단할 때마다)"""
    _db_safe("바깥 기록 저장", db.add_air_log, now_local(), weather, air, decision)


def save_indoor_log(indoor):
    """실내 센서 기록. 센서값은 5초마다 오지만 1분에 한 번만 저장"""
    global _last_indoor_log_time

    now_dt = datetime.now(KST)
    if _last_indoor_log_time is not None:
        if (now_dt - _last_indoor_log_time).total_seconds() < LOG_INTERVAL_SECONDS:
            return   # 1분 안 지남 → 스킵
    _last_indoor_log_time = now_dt

    _db_safe("실내 기록 저장", db.add_indoor_log, now_local(), indoor)


def add_event(kind, reason, source, window_status=None):
    """
    활동 기록 (대시보드 '활동 기록'용)
    kind: window(창문 상태 변경) / timer / mode / location
    source: auto / manual / timer / system
    """
    _db_safe("활동 기록 저장", db.add_event, now_local(), kind, reason, source, window_status)


def demo_tag():
    """시연 중이면 기록 앞에 붙일 말"""
    return DEMO_TAG if state.get("demo") else ""


def save_settings():
    """재시작해도 유지할 설정(모드·위치·측정소) 저장"""
    with state_lock:
        values = {k: state.get(k) for k in ("mode", "lat", "lon", "station", "vent_schedule", "onboarded", "device")}
    _db_safe("설정 저장", db.set_settings, **values)


# ── 자동 사이클 (자동 모드일 때 주기적 실행) ───────────────────────────────
LOCATION_RETRY_SECONDS = 30    # 위치를 바꾼 뒤 조회에 실패하면 이만큼 기다렸다가 한 번 더


def refresh_outdoor():
    """바깥 날씨·대기질을 새로 받아 상태에 반영 (자동·수동 모드 공통)
    돌려주는 값: (weather, air). 받는 사이 위치가 또 바뀌었으면 버리고 None"""
    with state_lock:
        token = state["loc_token"]
        lat, lon, station = state.get("lat"), state.get("lon"), state.get("station")
        same_place = state.get("data_token") == token      # 지금 가진 값이 같은 위치의 값인가
        prev_weather, prev_air = state.get("weather"), state.get("air")
        prev_rain = state.get("rain_outlook")

    if lat is None or lon is None:
        lat, lon = get_location()   # config 기본값
    station = station or get_nearest_station(lat, lon)

    # 기상청과 에어코리아를 동시에 조회 (공공 API 가 느릴 때가 있어서)
    with ThreadPoolExecutor(max_workers=3) as pool:
        weather_job = pool.submit(get_kma_weather, lat, lon)
        air_job = pool.submit(get_outdoor_air, station, lat, lon)   # 빠진 미세먼지 값은 가까운 측정소로 채움
        rain_job = pool.submit(get_rain_outlook, lat, lon)      # 비 소식 (발표가 바뀔 때만 실제로 조회)
        weather, air, rain = weather_job.result(), air_job.result(), rain_job.result()

    # ★ API 일시 실패 시 직전 값 유지 (한 번 실패로 '데이터 없음'이 되지 않게). 다른 위치의 값은 쓰지 않음
    if same_place:
        if weather is None and prev_weather:
            print("[AUTO] 날씨 조회 실패 → 직전 값 사용")
            weather = prev_weather
        if air is None and prev_air and prev_air.get("station") == station:
            print("[AUTO] 대기질 조회 실패 → 직전 값 사용")
            air = prev_air
        if rain is None:
            rain = prev_rain

    with state_lock:
        if state["loc_token"] != token:
            return None
        state["weather"] = weather
        state["air"] = air
        state["rain_outlook"] = rain
        state["station"] = station
        state["lat"] = lat
        state["lon"] = lon
        state["data_token"] = token
        state["outdoor_updated_at"] = now_str()    # 바깥 값을 마지막으로 받은 시각 (화면 '업데이트')
        state["refreshing"] = False
    return weather, air


# ── 자동 사이클 (10분마다) ─────────────────────────────────────────────────
def run_auto_cycle():
    """바깥 값을 새로 받고, 자동 모드면 그 값으로 판단 (수동 모드면 값만 갱신하고 창문은 그대로)"""
    result = refresh_outdoor()
    if result is None:
        return None
    weather, air = result

    with state_lock:
        mode, indoor, window = state["mode"], state.get("indoor"), state["window_status"]
    if mode == "auto":
        decision = apply_auto_decision(weather, air, indoor)
    else:
        decision = {"window_status": window, "rule": "manual", "reason": "수동 모드"}
    if decision.get("demo"):       # 바깥 기록에는 실제 값만. 시연 값으로 한 판단 이유는 남기지 않음
        decision = {"window_status": decision["window_status"], "rule": "demo", "reason": "시연 모드"}
    save_log(weather, air, decision)
    return decision


def refresh_after_location(token):
    """위치를 바꾼 뒤 뒤에서 실행: 새 위치의 값을 받고, 실패하면 잠시 뒤 한 번 더"""
    for _ in range(2):
        try:
            run_auto_cycle()
        except Exception as exc:
            print(f"[Location] 새 위치 값 조회 실패: {exc}")
        with state_lock:
            if state["loc_token"] != token:
                return                     # 그사이 위치가 또 바뀜 → 그쪽에서 처리
            state["refreshing"] = False
            if state.get("weather") and state.get("air"):
                return
        if stop_event.wait(LOCATION_RETRY_SECONDS):
            return


SKIP_WHY = {"rain": "비·눈이 와서", "wind": "바람이 강해서",
            "outdoor_vbad": "바깥 공기가 매우 나빠서", "no_data": "날씨 정보를 못 받아서",
             "no_air": "바깥 미세먼지 정보를 못 받아서"}


def update_schedule(now_dt):
    """정기 환기 회차 관리 (state_lock 을 잡은 채로 호출)
    돌려주는 값: (지금 정기 환기를 할 차례인가, 활동 기록에 남길 말들)
    - 정기 시각 전 1시간 안에 환기했으면 그 회차는 생략
    - 비·강풍 등으로 못 열면 30분 동안 다시 시도하고, 그래도 못 열면 건너뜀"""
    if state.get("demo"):
        return False, []                               # 시연 중: 정기 환기를 하지 않고 건너뜀 기록도 남기지 않음
    if VENT_CYCLE_TEST:
        return True, []                                # 테스트 모드: 쉬는 시간만 끝나면 늘 정기 환기 차례
    notes = []
    slot = current_slot(now_dt)
    key = slot_key(slot) if slot else None

    pending = state.get("slot_pending")
    if pending and pending != key:                     # 시간대가 끝날 때까지 못 열었음
        why = SKIP_WHY.get(state.get("last_rule"), "조건이 맞지 않아")
        notes.append(f"{why} {pending[-5:]} 정기 환기를 건너뛰었어요")
        state["slot_pending"] = None

    if not key or state.get("slot_done") == key:
        return False, notes

    if state.get("slot_pending") != key:               # 이 회차를 처음 봄
        last_end = state.get("last_vent_end")
        recent = last_end and (slot - datetime.fromisoformat(last_end)).total_seconds() < SCHEDULE_SKIP_SECONDS
        if state.get("vent_end_at") or recent:
            state["slot_done"] = key
            notes.append(f"방금 환기해서 {key[-5:]} 정기 환기는 건너뛰었어요")
            return False, notes
        state["slot_pending"] = key
    return True, notes


def slot_due_now(snap, now_dt):
    """정기 환기 차례인가 (상태를 바꾸지 않고 보기만 — 대시보드 표시용)"""
    if snap.get("demo"):
        return False
    if VENT_CYCLE_TEST:
        return True
    slot = current_slot(now_dt)
    return bool(slot) and snap.get("slot_done") != slot_key(slot)


def clear_vent():
    """진행 중인 자동 환기 정보 지우기 (state_lock 을 잡은 채로 호출)"""
    state["vent_end_at"] = None
    state["vent_started_at"] = None
    state["vent_trigger"] = None
    state["vent_short"] = False


def check_held_vent(weather, air, indoor, now_dt):
    """비·강풍 등으로 멈춘 환기를 이어서 할지 정함 (state_lock 을 잡은 채로, 판단하기 전에 호출). 이어서 하면 True
    - 1시간 넘게 멈췄으면 버리고 새로 판단 / 아직 위험하거나 닫힌 지 5분이 안 됐으면 기다림
    - 바깥이 나빠졌거나 실내가 이미 좋아졌으면 환기를 끝냄 → 멈춘 시각부터 쉰 것으로 봄"""
    held = state["vent_held"]
    if not held:
        return False
    at = datetime.fromisoformat(held["at"])
    waited = (now_dt - at).total_seconds()
    if waited > HOLD_MAX_SECONDS:
        state["vent_held"] = None
        return False
    if safety_block(weather, air, judge_context(state, now_dt, False)) or (waited < HOLD_WAIT_SECONDS and not held["skip_wait"]):
        return False

    state["vent_held"] = None
    co2 = indoor.get("co2")
    pm_known = any(indoor.get(k) is not None and air.get(k) is not None for k in ("pm25", "pm10"))
    clean = co2 is not None and co2 < CO2_CLEAR and not indoor_dirtier(indoor, air)
    # 10분을 채웠으면 일찍 닫기와 같은 기준. 못 채웠으면 CO₂·미세먼지를 모두 알 때만 끝냄
    # (정기 환기는 센서가 재지 못하는 오염물질 때문에도 하므로 10분을 채우기 전에는 끝내지 않음)
    enough = clean and (held["elapsed"] >= EARLY_CLOSE_SECONDS or (pm_known and held["trigger"] != "schedule"))
    if outdoor_level(air) != "ok" or enough:
        state["last_vent_end"] = held["at"]
        state["vent_end_reason"] = "early" if enough else "outdoor"
        state["vent_rest_until"] = (at + timedelta(seconds=rest_seconds())).isoformat()
        return False
    _resume_vent(held, now_dt)
    state["vent_rest_until"] = None
    slot = current_slot(now_dt)
    if slot:                                           # 정기 시간대와 겹치면 그 회차를 한 것으로 침 (두 번 환기하지 않게)
        state["slot_done"] = slot_key(slot)
        state["slot_pending"] = None
    return True


@one_at_a_time
def apply_auto_decision(weather, air, indoor, quiet=False):
    """판단하고 그 결과를 상태에 반영
    quiet=True: 1초마다 다시 볼 때 사용. 바뀐 게 없으면 아무것도 건드리지 않음"""
    now_dt = datetime.now(KST)
    with state_lock:
        demo = state.get("demo")
        weather, air = demo_outdoor(weather, air, demo)
        # 강풍으로 닫았으면 바람이 충분히 잦아들 때까지 유지
        wind = judge_wind(weather) or 0
        state["wind_hold"] = wind >= WIND_CLOSE or (bool(state.get("wind_hold")) and wind >= WIND_REOPEN)

        usable = usable_indoor(indoor, now_dt)
        continued = check_held_vent(weather, air, usable, now_dt)     # 비·강풍 등으로 멈췄던 환기를 이어서 함
        slot_due, notes = update_schedule(now_dt)
        ctx = judge_context(state, now_dt, slot_due)
        decision = decide_window(weather, air, usable, ctx)
        decision["demo"] = bool(demo)

        prev_status = state["window_status"]
        was_venting = bool(state.get("vent_end_at"))
        starting = bool(decision.get("start"))
        changed = starting or prev_status != decision["window_status"] or state.get("last_rule") != decision["rule"]

        if changed or not quiet:
            if starting:                               # 새 환기 시작: 끝나는 시각을 정함
                seconds = vent_seconds(decision["short"])
                state["vent_started_at"] = now_dt.isoformat()
                state["vent_end_at"] = (now_dt + timedelta(seconds=seconds)).isoformat()
                state["vent_trigger"] = decision["trigger"]
                state["vent_short"] = decision["short"]
                state["vent_rest_until"] = None        # 쉬는 중에 일찍 연 경우: 남은 쉬는 시간을 없앰
                slot = current_slot(now_dt)
                if slot:                               # 정기 시간대에 한 환기는 그 회차를 한 것으로 침
                    state["slot_done"] = slot_key(slot)
                    state["slot_pending"] = None
            elif was_venting and decision["window_status"] == "closed":
                left = _vent_left(now_dt)
                clear_vent()
                if (decision["rule"] in HOLD_RULES and left and left["left"] >= HOLD_MIN_LEFT_SECONDS
                        and not VENT_CYCLE_TEST):      # 비·강풍 등으로 멈춤 → 끝난 게 아니므로 쉬지 않고 남은 시간을 저장
                    state["vent_held"] = {**left, "at": now_dt.isoformat(), "skip_wait": False}
                else:                                  # 환기 끝 → 쉬는 시간 시작
                    state["last_vent_end"] = now_dt.isoformat()
                    state["vent_end_reason"] = decision.get("ended")
                    state["vent_rest_until"] = (now_dt + timedelta(seconds=rest_seconds())).isoformat()
            state["window_status"] = decision["window_status"]
            state["decided_at"] = now_str()
            state["last_rule"] = decision["rule"]
            state["last_reason"] = decision["reason"]
            state["source"] = "auto"
            state["updated_at"] = now_str()

    for note in notes:
        print(f"[AUTO {now_str()}] {note}")
        add_event("schedule", note, "auto")
    if quiet and not changed:
        return decision

    print(f"[AUTO {now_str()}] {decision['reason']}")

    # 자동 판단은 상태가 바뀔 때만 기록 (같은 기록이 계속 쌓이지 않게)
    if prev_status != decision["window_status"]:
        reason = decision["reason"]
        if decision["window_status"] == "open" and not starting:      # 새로 시작한 게 아닌데 열림 = 멈췄던 환기를 이어서 함
            reason = f"{RESUME_WHY.get(decision['trigger'], '환기')} → {'이어서 환기' if continued else '시연 뒤 이어서 환기'}"
        add_event("window", (DEMO_TAG if demo else "") + reason, "auto", decision["window_status"])
    return decision


# ── 백그라운드 워커 ────────────────────────────────────────────────────────
def auto_worker():
    """10분마다 바깥 값을 새로 받음 (자동 모드면 판단까지, 수동 모드면 값만 갱신)"""
    while not stop_event.is_set():
        try:
            run_auto_cycle()
        except Exception as exc:
            print(f"[Worker] 사이클 실패: {exc}")
        if stop_event.wait(AUTO_INTERVAL_SECONDS):
            return


def recheck_auto():
    """자동 모드: 서버가 가진 지금 값으로 다시 판단 (외부 API 호출 없음, 1초마다)
    → 환기 끝·일찍 닫기·정기 시각·실내 공기 악화에 바로 반응. 바깥 정보는 auto_worker 가 10분마다 새로 받음"""
    with state_lock:
        if state["mode"] != "auto" or state.get("refreshing"):   # 새 위치 값을 받는 중이면 기다림
            return
        weather, air, indoor = state.get("weather"), state.get("air"), state.get("indoor")
        ready = all(demo_outdoor(weather, air, state.get("demo")))
    if ready:                  # 첫 자동 판단(날씨·공기 수신) 이후부터
        apply_auto_decision(weather, air, indoor, quiet=True)


RESUME_WHY = {"schedule": "정기 환기", "co2": "CO₂ 높음", "indoor_pm": "실내 미세먼지 높음"}


def _pause_vent(now_dt):
    """시연을 켤 때 하던 실제 환기의 정보 (state_lock 을 잡은 채로 호출). 환기 중이 아니면 None"""
    if state["mode"] != "auto" or state["window_status"] != "open":
        return None
    return _vent_left(now_dt)


def _vent_left(now_dt):
    """진행 중인 환기를 멈출 때 남길 정보 (state_lock 을 잡은 채로 호출). 환기 정보가 없거나 시간이 다 됐으면 None
    elapsed: 지금까지 환기한 시간, left: 남은 시간 (초)"""
    if not state["vent_end_at"]:
        return None
    left = (datetime.fromisoformat(state["vent_end_at"]) - now_dt).total_seconds()
    if left <= 0:
        return None
    started = datetime.fromisoformat(state["vent_started_at"]) if state["vent_started_at"] else now_dt
    return {"elapsed": (now_dt - started).total_seconds(), "left": left,
            "trigger": state["vent_trigger"], "short": state["vent_short"]}


def _resume_vent(paused, now_dt):
    """멈췄던 실제 환기를 남은 시간만큼 이어서 하게 함 (state_lock 을 잡은 채로 호출)
    바로 열지는 않고 환기 정보만 되돌림 → 이어지는 판단에서 비·강풍 등을 확인한 뒤 엶"""
    state["vent_started_at"] = (now_dt - timedelta(seconds=paused["elapsed"])).isoformat()
    state["vent_end_at"] = (now_dt + timedelta(seconds=paused["left"])).isoformat()
    state["vent_trigger"] = paused["trigger"]
    state["vent_short"] = paused["short"]


def _close_for_demo_switch():
    """시연을 켜고 끌 때 자동 모드로 열려 있던 환기를 여기서 끊음 (state_lock 을 잡은 채로 호출). 끊었으면 True
    실제 환기와 시연 환기가 한 구간으로 섞이지 않게 하려는 것. 바로 다시 판단하므로 열려 있어야 하면 곧바로 다시 열림"""
    was_open = state["mode"] == "auto" and state["window_status"] == "open"
    if was_open:
        state["window_status"] = "closed"
    clear_vent()
    state["slot_pending"] = None
    state["last_rule"] = None          # 같은 규칙이어도 이유 문구를 새로 쓰게
    state["updated_at"] = now_str()
    return was_open


@one_at_a_time
def start_demo(values, preset):
    """시연 모드 켜기. 이미 켜져 있으면 값만 바꾸고 자동 꺼짐 시간을 다시 셈"""
    now_dt = datetime.now(KST)
    with state_lock:
        first, was_open = state["demo"] is None, False
        if first:
            paused = _pause_vent(now_dt)               # 하던 실제 환기는 끝난 게 아니라 잠시 멈춘 것 → 끌 때 이어서 함
            was_open = _close_for_demo_switch()
            saved = {k: state[k] for k in DEMO_KEEP}
            state.update(vent_held=None, vent_rest_until=None, vent_end_reason=None, wind_hold=False)
        else:
            saved, paused = state["demo"]["saved"], state["demo"]["paused"]
        state["demo"] = {"values": values, "preset": preset, "saved": saved, "paused": paused,
                         "until": (now_dt + timedelta(seconds=DEMO_SECONDS)).isoformat()}
        state["last_rule"] = None
        state["updated_at"] = now_str()
    if was_open:
        add_event("window", "시연 모드 시작 → 잠시 멈춤" if paused else "시연 모드 시작 → 닫힘", "auto", "closed")
    if first:
        add_event("demo", "시연 모드 켜짐", "manual")
    print(f"[DEMO {now_str()}] {'켜짐' if first else '값 변경'}: {values}")
    recheck_auto()


@one_at_a_time
def end_demo(reason="시연 모드 꺼짐", source="manual"):
    """시연 모드 끄기: 시연 전 운영 정보를 되돌리고, 하던 실제 환기가 있었으면 남은 시간만큼 이어서 함
    그다음 실제 값으로 바로 다시 판단. 켜져 있었으면 True"""
    with state_lock:
        demo = state["demo"]
        if demo is None:
            return False
        was_open = _close_for_demo_switch()
        state.update(demo["saved"])
        if demo["paused"] and state["mode"] == "auto":
            _resume_vent(demo["paused"], datetime.now(KST))
        state["demo"] = None
    if was_open:
        add_event("window", DEMO_TAG + "시연 모드 종료 → 닫힘", "auto", "closed")
    add_event("demo", reason, source)
    print(f"[DEMO {now_str()}] {reason}")
    recheck_auto()
    return True


@one_at_a_time
def expire_demo():
    """마지막으로 값을 바꾼 뒤 30분이 지났으면 시연 모드를 끔 (1초마다 확인)"""
    with state_lock:
        demo = state["demo"]
        expired = demo and datetime.now(KST) >= datetime.fromisoformat(demo["until"])
    if expired:
        end_demo("30분이 지나 시연 모드를 자동으로 껐어요", "system")


_last_cleanup = datetime.now(KST)


def cleanup_daily():
    """하루에 한 번, 보관 기간이 지난 기록을 DB 에서 지움"""
    global _last_cleanup
    if (datetime.now(KST) - _last_cleanup).total_seconds() < 24 * 3600:
        return
    _last_cleanup = datetime.now(KST)
    removed = _db_safe("오래된 기록 정리", db.cleanup_old, now_local())
    if removed:
        print(f"[DB] 보관 기간이 지난 기록 {removed}건 정리")


def timer_worker():
    """수동 모드 타이머 만료 체크 / 자동 모드 다시 판단 (1초마다)"""
    while not stop_event.is_set():
        try:
            cleanup_daily()
            expire_demo()
            recheck_auto()

            with state_lock:
                timer_end = state.get("timer_end_at")
                mode = state["mode"]
                window = state["window_status"]

            # 타이머 활성 + 수동 모드 + 창문 열림 상태일 때만 체크
            if timer_end and mode == "manual" and window == "open":
                end_dt = datetime.fromisoformat(timer_end)
                now_dt = datetime.now(KST)

                if now_dt >= end_dt:
                    # 타이머 만료 → 창문 닫음
                    print(f"[TIMER {now_str()}] 만료 → 창문 자동 닫음")
                    with state_lock:
                        state["window_status"] = "closed"
                        state["last_reason"] = "⏰ 타이머 만료로 자동 닫힘"
                        state["source"] = "timer"
                        state["timer_end_at"] = None
                        state["timer_duration"] = None
                        state["updated_at"] = now_str()
                    add_event("window", demo_tag() + "타이머 만료로 자동 닫힘", "timer", "closed")
        except Exception as exc:
            print(f"[Timer] 체크 실패: {exc}")
            
        stop_event.wait(1)

# ── FastAPI 앱 ─────────────────────────────────────────────────────────────
# app = FastAPI(title="스마트 창문 서버", version="2.0.0")


# ── 요청 모델 ──────────────────────────────────────────────────────────────
class ModeRequest(BaseModel):
    mode: Literal["manual", "auto"]
    
class WindowRequest(BaseModel):
    status: Literal["open", "closed"]
    
class TimerRequest(BaseModel):
    """타이머 시작/연장 요청"""
    duration_seconds: int  # 0이면 무제한, >0이면 N초 후 자동 닫힘

class ScheduleRequest(BaseModel):
    """정기 환기 시각 저장 요청"""
    times: list[str]                                   # ["10:00", "15:00", "20:00"]
    preset: Literal["home", "out", "custom", "later"] = "custom"

class LocationRequest(BaseModel):
    lat: float
    lng: float

class DemoRequest(BaseModel):
    """시연 모드에서 쓸 바깥 값 (비워 둔 항목은 실제 값 사용)"""
    pm25: Optional[float] = Field(None, ge=0, le=999, allow_inf_nan=False)
    pm10: Optional[float] = Field(None, ge=0, le=999, allow_inf_nan=False)
    wind: Optional[float] = Field(None, ge=0, le=60, allow_inf_nan=False)
    rain: Optional[bool] = None
    preset: Literal["clear", "rain", "wind", "bad", "vbad", "custom"] = "custom"

class OnboardingRequest(BaseModel):
    done: bool = True

class DeviceRequest(BaseModel):
    name: Optional[str] = None                         # None 이면 연결 해제

class SensorData(BaseModel):
    """라즈베리파이에서 보내는 실내 센서 데이터"""
    device: Optional[str] = None                       # 기기 이름 (안 보내면 '라즈베리파이')
    rain_sensor: Optional[float] = None                # 빗물 센서 (0.0 = 물에 덮임 ~ 1.0 = 완전 건조)
    rain: Optional[float] = None                       # rain_sensor 와 같은 값 (다른 이름으로 보내도 받음)
    pm25: Optional[float] = None
    pm10: Optional[float] = None
    co2: Optional[float] = None
    temperature: Optional[float] = None
    humidity: Optional[float] = None

# ── 라우트 ─────────────────────────────────────────────────────────────────
# == async def -> 비동기 함수 ==
# ── 화면 버전: 켜 둔 탭이 새 화면이 나온 것을 알고 스스로 새로고침하게 ──
PAGE_FILES = (BASE_DIR / "templates" / "dashboard.html", BASE_DIR / "static" / "style.css")
_page_cache = {"key": None, "html": "", "version": None}


def load_page():
    """(대시보드 HTML, 화면 버전). 버전은 HTML 과 CSS 내용으로 만들고, 파일이 바뀌었을 때만 다시 읽음
    HTML 안의 __PAGE_VERSION__ 을 버전으로 바꿔서, 탭이 자기가 어떤 버전인지 알 수 있게 함"""
    key = tuple((f.stat().st_mtime_ns, f.stat().st_size) for f in PAGE_FILES)
    if _page_cache["key"] != key:
        html, css = (f.read_bytes() for f in PAGE_FILES)
        version = hashlib.sha256(html + css).hexdigest()[:12]
        _page_cache.update(key=key, version=version, html=html.decode("utf-8").replace("__PAGE_VERSION__", version))
    return _page_cache["html"], _page_cache["version"]


def page_version():
    """지금 서버에 있는 화면의 버전. 파일을 저장하는 중이라 읽지 못하면 None (탭은 새로고침하지 않음)"""
    try:
        return load_page()[1]
    except (OSError, UnicodeDecodeError):
        return None


@app.get("/")
async def dashboard():
    if not PAGE_FILES[0].exists():
        raise HTTPException(404, "dashboard.html이 없습니다")
    return HTMLResponse(load_page()[0], headers={"Cache-Control": "no-store"})   # 브라우저가 예전 화면을 다시 쓰지 않게


@app.get("/api/status")
async def get_status():
    """현재 모든 상태 조회 (대시보드가 폴링)
    server_time: 대시보드가 '라즈베리파이 마지막 수신 후 몇 초' 계산에 사용 (서버 시계 기준)
    checks / suggested_status: '지금 값'으로 다시 계산한 판단 근거와 판단 결과
      → 마지막 자동 판단 이후 센서값이 바뀌었거나 수동 모드여도 항상 최신"""
    with state_lock:
        snap = dict(state)
    now_dt = datetime.now(KST)
    demo = snap["demo"]
    snap["weather"], snap["air"] = demo_outdoor(snap["weather"], snap["air"], demo)   # 시연 중이면 화면도 시연 값으로
    indoor_now = usable_indoor(snap["indoor"], now_dt)
    ctx = judge_context(snap, now_dt, slot_due_now(snap, now_dt))
    stopped = set()                                                              # 새 값이 안 오는 실내 항목 (화면 안내용)
    if snap["indoor"]:
        stopped = set(stale_fields(snap["indoor"], now_dt))
        seen = datetime.strptime(snap["indoor"]["updated_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        if (now_dt - seen).total_seconds() > SENSOR_FIELD_STALE_SECONDS:
            stopped = set()                            # 전체가 끊김 → 화면이 '연결 끊김 · 마지막 값'으로 보여 줌
        else:
            snap["indoor"] = drop_stale(snap["indoor"], now_dt)
    invalid_at = snap.pop("co2_invalid_at")
    for k in ("co2_high_since", "co2_high_for"):
        snap.pop(k)
    bad_co2 = invalid_at and (now_dt - datetime.fromisoformat(invalid_at)).total_seconds() <= SENSOR_FIELD_STALE_SECONDS
    snap["sensor_problems"] = {
        "co2": "invalid" if bad_co2 else "missing" if "co2" in stopped else None,
        "pm": "missing" if stopped & {"pm25", "pm10"} else None,
    }
    live = decide_window(snap["weather"], snap["air"], indoor_now, ctx)
    snap["checks"] = explain_window(snap["weather"], snap["air"], indoor_now, live, ctx)
    snap["suggested_status"] = live["window_status"]
    snap["server_time"] = now_str()
    snap["page_version"] = page_version()
    # 환기 남은 시간 / 쉬는 시간 남은 시간 (초). 해당 없으면 None
    remain = lambda iso: max(0, round((datetime.fromisoformat(iso) - now_dt).total_seconds())) if iso else None
    snap["vent_remaining"] = remain(snap.get("vent_end_at"))
    rest = remain(snap.get("vent_rest_until"))
    snap["vent_rest_remaining"] = rest if rest else None
    held = snap["vent_held"]                                                     # 비·강풍 등으로 멈춘 환기 (남은 초, 기다리는 중인지)
    snap["vent_held"] = None if not held else {
        "left": round(held["left"]),
        "waiting": not held["skip_wait"] and (now_dt - datetime.fromisoformat(held["at"])).total_seconds() < HOLD_WAIT_SECONDS,
    }
    snap["demo"] = {                                                             # 시연 모드 (enabled: 메뉴를 보여 줄지)
        "enabled": DEMO_MODE, "active": bool(demo),
        "preset": demo["preset"] if demo else None, "values": demo["values"] if demo else None,
        "remaining": remain(demo["until"]) if demo else None,
    }
    snap["next_vent_at"] = None if VENT_CYCLE_TEST or demo else ctx["next_label"]      # 다음 정기 환기 시각 "HH:MM"
    snap["vent_cycle_test"] = VENT_CYCLE_TEST
    snap["vent_schedule_set"] = bool(snap.get("vent_schedule"))                 # False 면 대시보드가 처음 한 번 시각을 물어봄
    snap["vent_schedule"] = list(snap.get("vent_schedule") or VENT_SCHEDULE)
    snap.pop("devices", None)                                                    # 기기 목록은 /api/devices 에서
    rain_at = snap.pop("rain_updated_at", None)
    snap["rain_sensor"] = None if rain_at is None else {                         # 빗물 센서 (값을 받은 적이 있을 때)
        "value": snap.get("rain_value"),
        "level": "연결 확인 필요" if snap.get("rain_fault") else rain_level(snap.get("rain_value")),
        "fault": bool(snap.get("rain_fault")),
        "clear_left": None,                                                      # 마르는 중이면 '그침'까지 남은 초
        "raining": ctx["rain_sensor"],
        "fresh": (now_dt - datetime.fromisoformat(rain_at)).total_seconds() <= RAIN_STALE_SECONDS,
        "updated_at": datetime.fromisoformat(rain_at).strftime("%Y-%m-%d %H:%M:%S"),
    }
    if snap["rain_sensor"] and snap.get("rain_raining") and snap.get("rain_dry_since"):
        with state_lock:
            snap["rain_sensor"]["clear_left"] = round(rain_clear_left(datetime.fromisoformat(snap["rain_dry_since"]), now_dt))
    for k in ("rain_value", "rain_raining", "rain_dry_since", "rain_fault"):
        snap.pop(k, None)
    return snap

@app.get("/api/command")
async def get_command(device: Optional[str] = None):
    """
    라즈베리파이용 명령 엔드포인트.
    창문 = LED로 시각화 (open → LED ON, closed → LED OFF)
    device: 기기 이름 (?device=거실 창문). 안 보내면 '라즈베리파이'
    """
    seen_device(device)
    with state_lock:
        window = state["window_status"]
        return {
            "led": "on" if window == "open" else "off",   # ★ LED 명령
            "window": window,        # 참고용 (open/closed)
            "mode": state["mode"],
            "reason": state["last_reason"],
        }

@app.post("/api/mode")
async def set_mode(req: ModeRequest):
    """수동/자동 모드 전환"""
    with state_lock:
        changed = state["mode"] != req.mode
        state["mode"] = req.mode
        clear_vent()                     # ★ 자동 환기 진행 중이었다면 취소
        state["vent_held"] = None        # 비·강풍 등으로 멈춘 환기도 취소
        if state["demo"]:                # 시연 때문에 멈춰 두거나 보관해 둔 실제 환기도 취소
            state["demo"] = {**state["demo"], "paused": None, "saved": {**state["demo"]["saved"], "vent_held": None}}
        state["slot_pending"] = None
        state["updated_at"] = now_str()

    if changed:
        add_event("mode", "자동 모드로 전환" if req.mode == "auto" else "수동 모드로 전환", "manual")
        save_settings()

    # 자동 모드로 바꾸면 가진 값으로 바로 판단 (바깥 값은 모드와 상관없이 10분마다 받고 있음)
    if req.mode == "auto":
        recheck_auto()

    return {"ok": True, "mode": req.mode}


@app.post("/api/window")
async def control_window(req: WindowRequest):
    """수동 모드에서 창문 직접 제어"""
    with state_lock:
        if state["mode"] != "manual":
            raise HTTPException(409, "자동 모드에서는 수동 제어 불가")

        state["window_status"] = req.status
        state["last_reason"] = f"수동 제어: {req.status}"
        state["source"] = "manual"
        state["updated_at"] = now_str()

        # ★ 창문 닫으면 타이머도 정리
        if req.status == "closed":
            state["timer_end_at"] = None
            state["timer_duration"] = None

    print(f"[MANUAL {now_str()}] 창문 → {req.status}")
    add_event("window", demo_tag() + ("직접 열기" if req.status == "open" else "직접 닫기"), "manual", req.status)
    return {"ok": True, "status": req.status}

# ── 시연 모드 ─────────────────────────────────────────────────────────────
def _need_demo_mode():
    if not DEMO_MODE:
        raise HTTPException(403, "시연 모드를 쓰려면 .env 에 DEMO_MODE=1 을 넣고 서버를 다시 켜 주세요")


@app.post("/api/demo")
async def set_demo(req: DemoRequest):
    """시연 모드 켜기 / 값 바꾸기 → 그 값으로 바로 다시 판단 (실내 센서와 빗물 센서는 실제 값)"""
    _need_demo_mode()
    values = {k: v for k, v in req.model_dump(exclude={"preset"}).items() if v is not None}
    if not values:
        raise HTTPException(400, "바꿀 값을 하나 이상 정해 주세요")
    start_demo(values, req.preset)
    return {"ok": True, "values": values}


@app.post("/api/demo/off")
async def stop_demo():
    """시연 모드 끄기 → 실제 값으로 바로 다시 판단"""
    _need_demo_mode()
    return {"ok": True, "changed": end_demo()}


@app.post("/api/demo/skip-rest")
async def skip_demo_rest():
    """환기 후 쉬는 시간, 또는 멈춘 환기를 이어서 하기 전의 5분 건너뛰기 (시연 중에만)"""
    _need_demo_mode()
    with decide_lock:
        with state_lock:
            if state["demo"] is None:
                raise HTTPException(409, "시연 모드가 꺼져 있어요")
            state["vent_rest_until"] = None
            if state["vent_held"]:
                state["vent_held"] = {**state["vent_held"], "skip_wait": True}
            state["last_rule"] = None
            state["updated_at"] = now_str()
        recheck_auto()
    return {"ok": True}


# ── 기기 (라즈베리파이) ───────────────────────────────────────────────────
DEVICE_ONLINE_SECONDS = 60     # 이 안에 데이터를 보낸 기기만 '연결할 수 있는 기기'로 보여 줌
DEFAULT_DEVICE_NAME = "라즈베리파이"


def seen_device(name):
    """기기가 데이터를 보내거나 명령을 물어봤음을 기록"""
    name = (name or DEFAULT_DEVICE_NAME).strip()[:30] or DEFAULT_DEVICE_NAME
    with state_lock:
        state["devices"][name] = {"name": name, "last_seen": now_str()}


@app.get("/api/devices")
async def get_devices():
    """최근에 데이터를 보낸 기기 목록 (처음 설정·설정 화면에서 기기 선택용)"""
    now_dt = now_local()
    with state_lock:
        devices = [dict(d) for d in state["devices"].values()]
        selected = state.get("device")
    result = []
    for d in devices:
        age = (now_dt - datetime.strptime(d["last_seen"], "%Y-%m-%d %H:%M:%S")).total_seconds()
        if age <= DEVICE_ONLINE_SECONDS or d["name"] == selected:
            result.append({**d, "seconds_ago": max(0, round(age)), "online": age <= DEVICE_ONLINE_SECONDS,
                           "selected": d["name"] == selected})
    result.sort(key=lambda d: d["seconds_ago"])
    return {"devices": result, "selected": selected}


@app.post("/api/device")
async def set_device(req: DeviceRequest):
    """연결할 기기 선택 (None 이면 연결 해제)"""
    with state_lock:
        state["device"] = req.name
        state["updated_at"] = now_str()
    add_event("device", f"기기 연결 → {req.name}" if req.name else "기기 연결 해제", "manual")
    save_settings()
    return {"ok": True, "device": req.name}


@app.post("/api/onboarding")
async def set_onboarding(req: OnboardingRequest):
    """처음 설정을 마쳤음을 저장 (다음 접속부터는 처음 화면을 건너뜀)"""
    with state_lock:
        state["onboarded"] = req.done
    save_settings()
    return {"ok": True, "onboarded": req.done}


# 라즈베리파이 데이터 받기
@app.post("/api/sensors")
async def receive_sensors(data: SensorData):
    received = {k: v for k, v in data.model_dump().items() if v is not None}
    seen_device(received.pop("device", None))
    sent_something = bool(received)
    raw_co2 = received.get("co2")
    received, bad_co2 = clean_sensor_values(received)
    if bad_co2:
        with state_lock:
            state["co2_invalid_at"] = datetime.now(KST).isoformat()
            state.update(co2_high_since=None, co2_high_for=0)
        print(f"[SENSOR {now_str()}] ⚠ 잘못된 CO₂ 값({raw_co2}) → CO₂·온도·습도를 쓰지 않음")
    rain = received.pop("rain_sensor", None)           # 빗물 센서는 실내 값과 따로 다룸
    alias = received.pop("rain", None)
    rain = normalize_rain(rain if rain is not None else alias)
    if rain is not None:
        with state_lock:
            was_fault = state["rain_fault"]
            changed = update_rain(rain, datetime.now(KST))
            raining, fault = state["rain_raining"], state["rain_fault"]
        if fault != was_fault:
            print(f"[RAIN {now_str()}] 빗물 센서 {'연결 이상 (값 ' + format(rain, '.2f') + ')' if fault else '다시 정상'}")
            add_event("rain", "빗물 센서 연결을 확인해 주세요" if fault else "빗물 센서가 다시 정상이에요", "auto")
        if changed and not fault:
            print(f"[RAIN {now_str()}] 빗물 센서 → {'비 감지' if raining else '그침'} (값 {rain:.2f})")
            add_event("rain", "빗물 센서가 비를 감지했어요" if raining else "빗물 센서: 비가 그쳤어요", "auto")
        if not received:
            return {"ok": True, "received": {"rain_sensor": rain}}

    if not received:
        if sent_something:         # 보낸 값이 모두 잘못됨 → 저장하지 않고 받은 것만 알림
            return {"ok": True, "received": {}}
        raise HTTPException(400, "보낸 데이터가 비어있음")

    with state_lock:
        now_dt = datetime.now(KST)
        stamp = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        current = dict(state.get("indoor") or {})
        if "co2" in received:
            restarted = "co2" not in current or "co2" in stale_fields(current, now_dt)   # 값이 끊겼다 오면 처음부터 셈
            if received["co2"] < CO2_URGENT:
                state.update(co2_high_since=None, co2_high_for=0)
            else:
                if restarted or not state["co2_high_since"]:
                    state["co2_high_since"] = now_dt.isoformat()
                state["co2_high_for"] = (now_dt - datetime.fromisoformat(state["co2_high_since"])).total_seconds()
            state["co2_invalid_at"] = None
        current.update(received)
        current.update(smooth_pm(received, now_dt))   # 미세먼지는 1분 평균 (순간값은 *_raw)
        current.update({f"{k}_at": stamp for k in received})     # 항목별 수신 시각
        current["updated_at"] = stamp
        state["indoor"] = current
        snapshot = drop_stale(current, now_dt)        # 멈춘 센서의 예전 값은 기록하지 않음

    print(f"[SENSOR {now_str()}] {received}")
    save_indoor_log(snapshot)   # ← 매번 호출되지만 내부에서 1분 체크
    return {"ok": True, "received": received}


# 히스토리 조회 (DB 에서 필요한 기간만 꺼냄)
def history_range(hours, day):
    """기록 조회 범위 (시작, 끝). day 가 있으면 그날 0시~다음 날 0시(오늘은 지금까지), 없으면 최근 hours 시간"""
    now = now_local()
    if day is None:
        return now - timedelta(hours=hours), None
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (today, None) if day == "today" else (today - timedelta(days=1), today)


def range_info(start, end):
    return {"start": start.strftime(db.TS_FORMAT), "end": end.strftime(db.TS_FORMAT) if end else None}


@app.get("/api/indoor-history")
async def get_indoor_history(hours: int = 1, day: Optional[Literal["today", "yesterday"]] = None):
    """
    실내 센서 히스토리 조회.
    hours: 최근 몇 시간 (요약 화면은 1) / day: today(오늘 0시~지금), yesterday(어제 하루) — 추이 차트용
    """
    start, end = history_range(hours, day)
    logs = _db_safe("실내 기록 조회", db.get_indoor_logs, start, end) or []
    return {"logs": logs, "hours": hours, **range_info(start, end)}


@app.get("/api/air-history")
async def get_air_history(hours: int = 1, day: Optional[Literal["today", "yesterday"]] = None):
    """바깥 대기질 히스토리 - 실내/바깥 비교 차트용 (hours·day 는 실내 기록과 같음)"""
    start, end = history_range(hours, day)
    logs = _db_safe("바깥 기록 조회", db.get_air_logs, start, end) or []
    return {"logs": logs, "hours": hours, **range_info(start, end)}


def day_vents(start, end):
    """start~end 사이에 창문이 열려 있던 구간 [{"start", "end"(None=지금도 열림), "open_reason", "close_reason", "demo"}]
    그 전에 열려서 start 를 넘긴 구간도 잡으려고 하루 앞부터 읽고 범위에 맞게 자름"""
    vents, cur = [], None
    for ts, kind, status, reason in db.get_day_events(start - timedelta(days=1), end):
        if kind != "window" or status is None:
            continue
        if status != "closed":
            demo = (reason or "").startswith(DEMO_TAG)
            if cur is None or cur["demo"] != demo:     # 닫힘 기록 없이 실제 ↔ 시연이 바뀜 = 재시작 흔적 → 새로 시작한 것으로 봄
                cur = {"start": ts, "open_reason": reason, "demo": demo}
        elif cur is not None:
            vents.append({**cur, "end": ts, "close_reason": reason})
            cur = None
    if cur is not None:
        if end is not None:
            vents.append({**cur, "end": end, "close_reason": None})      # 어제: 자정을 넘겨 열려 있었음
        else:
            with state_lock:
                still_open = state["window_status"] == "open"
            if still_open:
                vents.append({**cur, "end": None, "close_reason": None})  # 오늘: 지금도 열려 있음 (닫힘 기록 없이 닫혀 있으면 재시작 흔적 → 버림)
    result = []
    for v in vents:
        if v["end"] is not None and v["end"] <= start:
            continue
        result.append({**v, "start": max(v["start"], start),
                       "end": v["end"] if v["end"] is None or end is None else min(v["end"], end)})
    return result


def window_spans(start, end):
    """start~end 사이에 창문이 열려 있던 구간 [(열린 시각, 닫힌 시각 또는 None=지금도 열림)]"""
    return [(v["start"], v["end"]) for v in day_vents(start, end)]


@app.get("/api/window-spans")
async def get_window_spans(day: Literal["today", "yesterday"] = "today"):
    """그날 창문이 열려 있던 구간 - 추이 차트에 띠로 표시"""
    start, end = history_range(0, day)
    spans = _db_safe("창문 기록 조회", window_spans, start, end) or []
    return {"spans": [{"start": s.strftime(db.TS_FORMAT), "end": e.strftime(db.TS_FORMAT) if e else None}
                      for s, e in spans], **range_info(start, end)}


VENT_MIN_SECONDS = 180                    # 이보다 짧게 열린 건 환기 효과를 계산하지 않음
VENT_SAMPLE = timedelta(seconds=150)      # 열릴 때·닫힐 때 직전 2~3분의 평균으로 비교


def find_last_vent():
    """가장 최근 환기(창문이 열렸다 닫힌 구간)와 그 전후의 실내 공기. 없으면 None"""
    now = now_local()
    spans, start = [], None
    for ts, status in db.get_window_events(now - timedelta(hours=24)):
        if status != "closed":
            start = ts                    # 닫힘 기록 없이 또 열림 = 서버 재시작 → 새로 시작한 것으로 봄
        elif start is not None:
            spans.append((start, ts))
            start = None
    with state_lock:
        is_open = state["window_status"] == "open"
    if start is not None and is_open:
        spans.append((start, None))       # 지금 환기 중

    # 테스트 모드에서는 여는 시간이 짧으므로 기준도 거기에 맞춤
    min_seconds = min(VENT_MIN_SECONDS, VENT_CYCLE_OPEN_SECONDS) if VENT_CYCLE_TEST else VENT_MIN_SECONDS
    candidates = [(s, e) for s, e in spans if ((e or now) - s).total_seconds() >= min_seconds]
    pad = timedelta(seconds=30)
    for start, end in reversed(candidates[-5:]):
        stop = end or now
        before = db.get_indoor_avg(start - VENT_SAMPLE, start + pad)
        after = db.get_indoor_avg(stop - VENT_SAMPLE, stop + pad)
        if not before or not after:
            continue                      # 그때 센서 기록이 없음
        return {
            "start": start.strftime(db.TS_FORMAT),
            "end": end.strftime(db.TS_FORMAT) if end else None,
            "ongoing": end is None,
            "minutes": int((stop - start).total_seconds() // 60),
            "before": before,
            "after": after,
        }
    return None


# ── 하루 요약 (요약 화면) ──────────────────────────────────────────────────
def open_kind(reason):
    """창문이 열린 이유 → schedule / co2 / indoor_pm / manual / auto"""
    reason = reason or ""
    if "정기 환기" in reason:
        return "schedule"
    if "CO₂" in reason:
        return "co2"
    if "실내 " in reason:
        return "indoor_pm"
    if "직접" in reason:
        return "manual"
    return "auto"


def close_kind(reason):
    """창문이 닫힌 이유 → no_air / rain / wind / outdoor / early / time / manual / timer / None (시연으로 닫힌 것도 None)"""
    reason = reason or ""
    if reason.startswith(DEMO_TAG):
        return None
    for word, kind in (("정보 없음", "no_air"), ("강수", "rain"), ("빗물", "rain"), ("강풍", "wind"), ("대기질", "outdoor"), ("바깥", "outdoor"),
                       ("충분히", "early"), ("환기 끝", "time"), ("직접", "manual"), ("타이머", "timer")):
        if word in reason:
            return kind
    return None


def vent_effect(start, stop):
    """환기 전후 실내 평균 비교 {항목: {"before", "after", "pct"}} (센서 기록이 없으면 빈 dict)"""
    pad = timedelta(seconds=30)
    before = db.get_indoor_avg(start - VENT_SAMPLE, start + pad)
    after = db.get_indoor_avg(stop - VENT_SAMPLE, stop + pad)
    if not before or not after:
        return {}
    return {k: {"before": before[k], "after": after[k],
                "pct": round((after[k] - before[k]) / before[k] * 100) if before[k] else 0}
            for k in ("co2", "pm25", "pm10") if before.get(k) is not None and after.get(k) is not None}


def day_summary(day):
    start, end = history_range(0, day)
    now = now_local()
    vents = []
    for v in day_vents(start, end):
        if v["demo"]:                                  # 시연으로 연 것은 하루 요약에서 뺌 (추이 차트의 띠에는 표시)
            continue
        stop = v["end"] or now
        seconds = (stop - v["start"]).total_seconds()
        vents.append({
            "start": v["start"].strftime(db.TS_FORMAT),
            "end": v["end"].strftime(db.TS_FORMAT) if v["end"] else None,
            "minutes": int(seconds // 60),
            "kind": open_kind(v["open_reason"]),
            "closed_by": close_kind(v["close_reason"]),
            "effect": vent_effect(v["start"], stop) if seconds >= VENT_MIN_SECONDS else {},
        })
    skipped = [{"at": ts.strftime(db.TS_FORMAT), "reason": reason}
               for ts, kind, status, reason in db.get_day_events(start, end)
               if kind == "schedule" and "건너뛰" in (reason or "")]
    upcoming = []
    if day == "today" and not VENT_CYCLE_TEST:
        with state_lock:
            done = state.get("slot_done")
        upcoming = [s.strftime("%H:%M") for s in _slot_times(now) if s > now and slot_key(s) != done]
    return {"vents": vents, "skipped": skipped, "upcoming": upcoming, **range_info(start, end)}


@app.get("/api/day-summary")
async def get_day_summary(day: Literal["today", "yesterday"] = "today"):
    """그날 환기 기록(이유·시간·효과), 건너뛴 정기 환기, 남은 정기 환기 — 요약 화면용"""
    return _db_safe("하루 요약 조회", day_summary, day) or {"vents": [], "skipped": [], "upcoming": []}


@app.get("/api/vent-effect")
async def get_vent_effect():
    """마지막 환기 전후의 실내 공기 비교 (요약 화면용)"""
    return {"vent": _db_safe("환기 효과 조회", find_last_vent)}


@app.get("/api/events")
async def get_events(limit: int = 30):
    """활동 기록 (최신순)"""
    events = _db_safe("활동 기록 조회", db.get_events, limit) or []
    return {"events": events}

@app.post("/api/location")
async def set_location(req: LocationRequest):
    """지도에서 클릭한 위치로 변경"""
    # 한국 영역 검증
    if not (33 <= req.lat <= 39 and 124 <= req.lng <= 132):
        raise HTTPException(400, "한국 영역 좌표만 가능합니다")

    # 측정소 조회
    try:
        new_station = get_nearest_station(req.lat, req.lng)
    except Exception as exc:
        raise HTTPException(500, f"측정소 조회 실패: {exc}")

    if not new_station:
        raise HTTPException(404, "근처 측정소를 찾을 수 없습니다")

    with state_lock:
        state["lat"] = req.lat
        state["lon"] = req.lng
        state["station"] = new_station
        state["loc_token"] += 1     # ★ 이전 위치로 받고 있던 값이 늦게 와도 버려지게
        token = state["loc_token"]
        state["refreshing"] = True
        state["last_reason"] = f"위치 변경 → {new_station}"
        state["updated_at"] = now_str()

    print(f"[LOCATION {now_str()}] ({req.lat:.4f}, {req.lng:.4f}) → {new_station}")
    add_event("location", f"위치 변경 → {new_station}", "manual")
    save_settings()

    # 새 위치의 날씨·공기는 뒤에서 받음 (응답은 바로 돌려줌, 자동·수동 모드 공통)
    threading.Thread(target=refresh_after_location, args=(token,), daemon=True).start()

    return {
        "ok": True,
        "lat": req.lat,
        "lng": req.lng,
        "station": new_station,
        "message": f"측정소가 {new_station}으로 변경되었습니다",
    }

@app.post("/api/schedule")
async def set_schedule(req: ScheduleRequest):
    """정기 환기 시각 저장 (처음 접속했을 때 / 나중에 변경할 때)"""
    try:
        times = check_schedule(req.times)
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    with state_lock:
        state["vent_schedule"] = times
        state["slot_pending"] = None     # 예전 시각으로 기다리던 회차는 '건너뜀'으로 남기지 않음
        state["updated_at"] = now_str()

    label = " · ".join(times)
    reason = f"정기 환기 시각을 기본값({label})으로 정했어요" if req.preset == "later" else f"정기 환기 시각 변경 → {label}"
    print(f"[SCHEDULE {now_str()}] {label} ({req.preset})")
    add_event("schedule", reason, "manual")
    save_settings()
    if state["mode"] == "auto":
        recheck_auto()
    return {"ok": True, "times": times}


# 타이머 관련
@app.post("/api/window/timer")
async def set_timer(req: TimerRequest):
    """
    수동 모드에서 창문 열고 타이머 시작.
    duration_seconds=0이면 무제한 열기.
    """
    with state_lock:
        if state["mode"] != "manual":
            raise HTTPException(409, "타이머는 수동 모드에서만 사용 가능")

        # 창문 열기
        state["window_status"] = "open"
        state["source"] = "manual"
        state["updated_at"] = now_str()

        if req.duration_seconds > 0:
            # 타이머 설정
            end_dt = datetime.now(KST) + timedelta(seconds=req.duration_seconds)
            state["timer_end_at"] = end_dt.isoformat()
            state["timer_duration"] = req.duration_seconds
            minutes = req.duration_seconds // 60
            state["last_reason"] = f"⏰ 수동 열기 ({minutes}분 후 자동 닫힘)"
            print(f"[TIMER {now_str()}] 시작: {minutes}분")
        else:
            # 무제한 열기
            state["timer_end_at"] = None
            state["timer_duration"] = None
            state["last_reason"] = "수동 열기 (계속)"

    reason = (f"직접 열기 · {req.duration_seconds // 60}분 뒤 자동 닫힘"
              if req.duration_seconds > 0 else "직접 열기 · 계속 열어둠")
    add_event("window", demo_tag() + reason, "manual", "open")
    return {"ok": True}


@app.post("/api/window/timer/cancel")
async def cancel_timer():
    """타이머만 취소 (창문은 계속 열림 상태 유지)"""
    with state_lock:
        if state.get("timer_end_at") is None:
            raise HTTPException(409, "활성 타이머가 없습니다")

        state["timer_end_at"] = None
        state["timer_duration"] = None
        state["last_reason"] = "타이머 취소 (계속 열림)"
        state["updated_at"] = now_str()

    add_event("timer", "타이머 끔 · 계속 열어둠", "manual")
    return {"ok": True}


@app.post("/api/window/timer/extend")
async def extend_timer(req: TimerRequest):
    """타이머 연장 (남은 시간에 추가)"""
    with state_lock:
        if state.get("timer_end_at") is None:
            raise HTTPException(409, "활성 타이머가 없습니다")

        # 현재 만료시각에 시간 추가
        end_dt = datetime.fromisoformat(state["timer_end_at"])
        new_end = end_dt + timedelta(seconds=req.duration_seconds)
        state["timer_end_at"] = new_end.isoformat()
        state["timer_duration"] = (state["timer_duration"] or 0) + req.duration_seconds
        minutes = req.duration_seconds // 60
        state["last_reason"] = f"⏰ 타이머 {minutes}분 연장됨"
        state["updated_at"] = now_str()

    add_event("timer", f"타이머 {minutes}분 연장", "manual")
    return {"ok": True}

# ── 시작 시 초기화 + 워커 ──────────────────────────────────────────────────
@app.on_event("startup")
async def startup():
    # ★ DB 준비: 표가 없으면 만들고, 예전 JSON 기록이 있으면 처음 한 번 옮김
    try:
        moved = db.init_db(INDOOR_LOG_FILE, LOG_FILE, EVENT_JSON_FILE)
        if any(moved.values()):
            print(f"[DB] 예전 JSON 기록을 옮겼어요: {moved}")
        print(f"[DB] 연결됨 · 기록 수: {db.count_rows()}")
        removed = db.cleanup_old(now_local())
        if removed:
            print(f"[DB] 보관 기간이 지난 기록 {removed}건 정리")

        # 지난번에 쓰던 모드·위치 복원
        saved = db.get_settings()
        with state_lock:
            for key in ("mode", "lat", "lon", "station", "vent_schedule", "onboarded", "device"):
                if saved.get(key) is not None:
                    state[key] = saved[key]
        if saved:
            print(f"[DB] 저장된 설정 복원: {saved}")
    except Exception as exc:
        print(f"[DB] ⚠ 연결 실패 → 기록 없이 동작합니다. .env 의 DB_* 값을 확인하세요: {exc}")

    # 측정소 미리 조회 (저장된 위치가 없을 때만, 실패해도 무시)
    if not state.get("station"):
        try:
            lat, lon = get_location()
            state["station"] = get_nearest_station(lat, lon)
            print(f"[INIT] 측정소: {state['station']}")
        except Exception as exc:
            print(f"[INIT] 측정소 조회 실패: {exc}")

    # 백그라운드 워커 시작
    threading.Thread(target=auto_worker, daemon=True).start()
    threading.Thread(target=timer_worker, daemon=True).start()
    print("[INIT] 워커 시작")
    if DEMO_MODE:
        print("[INIT] ★ 시연 모드를 쓸 수 있어요 (설정 탭 → 시연 모드). 촬영이 끝나면 .env 에서 DEMO_MODE 를 지워 주세요")
    if VENT_CYCLE_TEST:
        print(f"[INIT] ★ 환기 주기 테스트 모드: {VENT_CYCLE_OPEN_SECONDS}초 열기 → {VENT_CYCLE_CLOSE_SECONDS}초 닫기 반복")


@app.on_event("shutdown")
async def shutdown():
    stop_event.set()


if __name__ == "__main__":
    print("=" * 50)
    print(f"스마트 창문 서버: http://127.0.0.1:{PORT}")
    print(f"API 문서: http://127.0.0.1:{PORT}/docs")
    print("=" * 50)
    uvicorn.run(app, host="0.0.0.0", port=PORT)