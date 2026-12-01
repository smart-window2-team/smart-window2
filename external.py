"""기상청 + 에어코리아 API 호출"""
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import requests

from config import AIR_KOREA_KEY, KMA_KEY, FIXED_LAT, FIXED_LON


KST = timezone(timedelta(hours=9))   # 서버가 어느 나라 시간으로 설정돼 있든 한국 시간 기준으로 조회


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _get_json(url, params, retries=3, timeout=4):
    """공공데이터포털 GET + JSON 파싱.
    포털이 가끔 504(SERVICETIMEOUT_ERROR)나 타임아웃을 내서 몇 번 재시도함"""
    last_exc = None
    for attempt in range(retries):
        try:
            r = requests.get(url, params=params, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(0.5)
    raise last_exc


def get_location():
    """일단 고정 좌표 반환 (나중에 IP 기반 추가 가능)"""
    return FIXED_LAT, FIXED_LON


def _latlon_to_tm(lat, lon):
    """위경도 → TM좌표 (에어코리아 측정소 조회용, 간이 변환)"""
    # 정확도 떨어지지만 측정소 조회용으론 충분
    # 더 정확히 하려면 pyproj 사용
    K = 6371.00877
    LAT_TO_KM = 111.32
    LON_TO_KM = 88.74  # 한국 기준 평균
    tm_x = (lon - 127.0) * LON_TO_KM * 1000 + 200000
    tm_y = (lat - 38.0) * LAT_TO_KM * 1000 + 500000
    return int(tm_x), int(tm_y)


_nearby_cache = {}                 # (lat, lon) → 가까운 측정소 목록 (값이 빠질 때마다 다시 묻지 않게)
AIR_FALLBACK_KM = 15               # 빠진 값을 대신 가져올 측정소의 최대 거리
AIR_FALLBACK_HOURS = 3             # 대신 쓸 값은 이 시간 안에 측정한 것만


def get_nearby_stations(lat, lon):
    """가까운 대기질 측정소 목록 [(이름, 거리 km)], 가까운 순. 실패하면 빈 목록"""
    key = (lat, lon)
    if key in _nearby_cache:
        return _nearby_cache[key]
    try:
        tm_x, tm_y = _latlon_to_tm(lat, lon)
        url = "http://apis.data.go.kr/B552584/MsrstnInfoInqireSvc/getNearbyMsrstnList"
        params = {
            "serviceKey": AIR_KOREA_KEY,
            "returnType": "json",
            "tmX": tm_x,
            "tmY": tm_y,
            "ver": "1.1",
        }
        items = _get_json(url, params)["response"]["body"]["items"]
        stations = [(i["stationName"], _safe_float(i.get("tm"))) for i in items]
        if stations:
            _nearby_cache.clear()                         # 지난 위치 것은 버림
            _nearby_cache[key] = stations
        return stations
    except Exception as exc:
        print(f"[AirKorea] 측정소 조회 실패: {exc}")
        return []


def get_nearest_station(lat, lon):
    """가장 가까운 대기질 측정소"""
    stations = get_nearby_stations(lat, lon)
    return stations[0][0] if stations else None


def _measured_recently(text):
    """측정 시각("2026-12-01 15:00", 자정은 "24:00")이 최근 AIR_FALLBACK_HOURS 안인지"""
    try:
        day, hhmm = text.split(" ")
        at = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=KST) + timedelta(hours=int(hhmm.split(":")[0]))
    except (AttributeError, ValueError):
        return False
    return datetime.now(KST) - at <= timedelta(hours=AIR_FALLBACK_HOURS)


def get_outdoor_air(station_name, lat, lon):
    """측정소의 대기질. 미세먼지 값이 빠졌으면(통신장애·점검 등) 빠진 값만 가까운 다른 측정소에서 채움
    채운 값에는 어느 측정소 값인지(pm10_from / pm25_from)와 측정 시각(pm10_at / pm25_at)을 함께 남김"""
    air = get_air_quality(station_name)
    missing = [k for k in ("pm10", "pm25") if air and air[k] is None]
    if not missing:
        return air
    for name, km in get_nearby_stations(lat, lon):
        if name == station_name or km is None or km > AIR_FALLBACK_KM:
            continue
        other = get_air_quality(name, retries=1)          # 보조 조회라 오래 기다리지 않음
        if not other or not _measured_recently(other["measured_at"]):
            continue
        for k in [k for k in missing if other[k] is not None]:
            air[k], air[f"{k}_from"], air[f"{k}_at"] = other[k], name, other["measured_at"]
            missing.remove(k)
            print(f"[AirKorea] {station_name} {k} 없음({air[f'{k}_flag'] or '이유 모름'}) → {name} 값 사용")
        if not missing:
            break
    return air


def get_air_quality(station_name, retries=3):
    """측정소의 대기질 데이터 (값이 없으면 None, 그 이유는 pm10_flag / pm25_flag: 통신장애, 점검및교정 등)"""
    if not station_name:
        return None
    try:
        url = "http://apis.data.go.kr/B552584/ArpltnInforInqireSvc/getMsrstnAcctoRltmMesureDnsty"
        params = {
            "serviceKey": AIR_KOREA_KEY,
            "returnType": "JSON",
            "numOfRows": 1,
            "pageNo": 1,
            "stationName": station_name,
            "dataTerm": "DAILY",
            "ver": "1.5",
        }
        item = _get_json(url, params, retries=retries)["response"]["body"]["items"][0]
        return {
            "station": station_name,
            "measured_at": item.get("dataTime"),
            "pm10": _safe_float(item.get("pm10Value")),
            "pm25": _safe_float(item.get("pm25Value")),
            "pm10_flag": item.get("pm10Flag"),
            "pm25_flag": item.get("pm25Flag"),
            "o3": _safe_float(item.get("o3Value")),
            "no2": _safe_float(item.get("no2Value")),
        }
    except Exception as exc:
        print(f"[AirKorea] 조회 실패: {exc}")
        return None


def _latlon_to_grid(lat, lon):
    """위경도 → 기상청 격자좌표 (Lambert Conformal Conic)"""
    RE, GRID = 6371.00877, 5.0
    SLAT1, SLAT2, OLON, OLAT, XO, YO = 30.0, 60.0, 126.0, 38.0, 43, 136
    DEGRAD = math.pi / 180.0
    re = RE / GRID
    slat1, slat2 = SLAT1 * DEGRAD, SLAT2 * DEGRAD
    olon, olat = OLON * DEGRAD, OLAT * DEGRAD
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(
        math.tan(math.pi * 0.25 + slat2 * 0.5)
        / math.tan(math.pi * 0.25 + slat1 * 0.5)
    )
    sf = (math.tan(math.pi * 0.25 + slat1 * 0.5) ** sn) * math.cos(slat1) / sn
    ro = re * sf / (math.tan(math.pi * 0.25 + olat * 0.5) ** sn)
    ra = re * sf / (math.tan(math.pi * 0.25 + lat * DEGRAD * 0.5) ** sn)
    theta = lon * DEGRAD - olon
    if theta > math.pi:
        theta -= 2.0 * math.pi
    if theta < -math.pi:
        theta += 2.0 * math.pi
    theta *= sn
    return (
        int(ra * math.sin(theta) + XO + 0.5),
        int(ro - ra * math.cos(theta) + YO + 0.5),
    )


KMA_URL = "http://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
PTY_MAP = {0: "none", 1: "rain", 2: "rain_snow", 3: "snow",
           5: "drizzle", 6: "sleet", 7: "flurry"}
SKY_MAP = {1: "clear", 3: "cloudy", 4: "overcast"}
WIND_LOOKAHEAD = timedelta(hours=1)   # 바람은 지금부터 이 시간 안의 예보까지 같이 봄 (세지기 전에 미리 닫기)


def _kma_items(service, base_dt, base_time, nx, ny, rows):
    params = {
        "serviceKey": KMA_KEY,
        "pageNo": 1,
        "numOfRows": rows,
        "dataType": "JSON",
        "base_date": base_dt.strftime("%Y%m%d"),
        "base_time": base_time,
        "nx": nx,
        "ny": ny,
    }
    return _get_json(f"{KMA_URL}/{service}", params)["response"]["body"]["items"]["item"]


def _kma_observed(nx, ny, now):
    """초단기실황 = 매시 정각에 실제로 잰 값 (40분쯤 뒤에 나옴)
    돌려주는 값: {"T1H": "19.8", "WSD": "3.2", ...}, 관측 시각"""
    base = now - timedelta(minutes=40)
    items = _kma_items("getUltraSrtNcst", base, base.strftime("%H00"), nx, ny, rows=20)
    return {item["category"]: item["obsrValue"] for item in items}, base.strftime("%H:00")


def _kma_forecast(nx, ny, now):
    """초단기예보 = 앞으로 6시간 예상값 (매시 45분에 새로 나옴)
    돌려주는 값: [(예보 시각, {"T1H": "20", "WSD": "5", ...}), ...] 시간순"""
    base = now if now.minute >= 45 else now - timedelta(hours=1)
    items = _kma_items("getUltraSrtFcst", base, base.strftime("%H30"), nx, ny, rows=60)
    slots = {}
    for item in items:
        # 날짜까지 같이 봐야 함 (시각만 보면 밤에는 자정 예보를 '가장 가까운 시각'으로 잘못 고름)
        at = datetime.strptime(item["fcstDate"] + item["fcstTime"], "%Y%m%d%H%M").replace(tzinfo=KST)
        slots.setdefault(at, {})[item["category"]] = item["fcstValue"]
    return sorted(slots.items())


def _code(value):
    number = _safe_float(value)
    return int(number) if number is not None else 0


def get_kma_weather(lat, lon):
    """기상청 날씨. 실제 관측(초단기실황)과 예보(초단기예보)를 함께 씀
    화면에 보이는 값 (지금 시간대에 맞춰진 값이라 날씨 앱과 비슷하게 보임)
    - 기온·습도·풍속·풍향: 가장 가까운 예보 (예보가 없으면 관측)
    - 하늘: 예보 (관측에는 하늘 항목이 없음)
    창문 판단에 쓰는 값 (안전한 쪽으로)
    - wind_judge: 관측과 앞으로 1시간 안의 예보 중 가장 센 풍속 (세지기 전에 미리 닫기)
    - 비: 관측이나 가장 가까운 예보 중 하나라도 비면 비 (화면에도 같은 값)
    둘 중 하나가 실패해도 나머지로 동작, 둘 다 실패하면 None"""
    nx, ny = _latlon_to_grid(lat, lon)
    now = datetime.now(KST)

    # 실황과 예보를 동시에 조회
    with ThreadPoolExecutor(max_workers=2) as pool:
        obs_job = pool.submit(_kma_observed, nx, ny, now)
        fcst_job = pool.submit(_kma_forecast, nx, ny, now)
        try:
            obs, observed_at = obs_job.result()
        except Exception as exc:
            print(f"[KMA] 실황 조회 실패 → 예보만 사용: {exc}")
            obs, observed_at = {}, None
        try:
            slots = fcst_job.result()
        except Exception as exc:
            print(f"[KMA] 예보 조회 실패 → 실황만 사용: {exc}")
            slots = []

    if not obs and not slots:
        print("[KMA] 조회 실패: 실황·예보 모두 없음")
        return None

    nearest = slots[0][1] if slots else {}                          # 가장 가까운 예보
    soon = [v for at, v in slots if at <= now + WIND_LOOKAHEAD] or ([nearest] if nearest else [])

    def pick(key):        # 가장 가까운 예보, 없으면 관측
        value = _safe_float(nearest.get(key))
        return value if value is not None else _safe_float(obs.get(key))
    winds = [w for w in [_safe_float(obs.get("WSD"))] + [_safe_float(v.get("WSD")) for v in soon] if w is not None]
    pty_code = _code(obs.get("PTY")) or _code(nearest.get("PTY"))
    sky_code = _code(nearest.get("SKY"))

    return {
        "temperature": pick("T1H"),
        "humidity": pick("REH"),
        "wind_speed": pick("WSD"),                      # 화면용
        "wind_dir": pick("VEC"),                        # 풍향 (도, 바람이 불어오는 쪽)
        "wind_judge": max(winds) if winds else None,    # 판단용
        "precipitation_code": pty_code,
        "precipitation": PTY_MAP.get(pty_code, "unknown"),
        "sky_code": sky_code,
        "sky": SKY_MAP.get(sky_code, "unknown"),
        # 참고용 (판단 근거·기록에서 어디서 온 값인지 볼 수 있게)
        "wind_observed": _safe_float(obs.get("WSD")),
        "observed_at": observed_at,
        "forecast_at": slots[0][0].strftime("%H:%M") if slots else None,   # 화면 값의 예보 시각
    }


# ── 단기예보: 비 올 가능성 (강수확률) ─────────────────────────────────────
# 하루 8번(02·05·08·11·14·17·20·23시) 발표, 발표 10분쯤 뒤부터 받을 수 있음 → 발표가 바뀔 때만 새로 조회
VILAGE_BASE_HOURS = (2, 5, 8, 11, 14, 17, 20, 23)
RAIN_HOURS = 48                    # 앞으로 이 시간 안의 비 소식을 봄
_rain_cache = {}                   # (nx, ny, 발표 시각) → 결과


def _vilage_base(now):
    """지금 받을 수 있는 가장 최근 단기예보 발표 시각"""
    ready = now - timedelta(minutes=15)
    for back in range(0, 25):
        t = ready - timedelta(hours=back)
        if t.hour in VILAGE_BASE_HOURS:
            return t.replace(minute=0, second=0, microsecond=0)
    return ready.replace(minute=0, second=0, microsecond=0)


def get_rain_outlook(lat, lon):
    """앞으로 48시간의 비 소식. 실패하면 None
    돌려주는 값:
      next_rain: 처음 비(눈)가 예보된 시각과 그때 강수확률 {"at": "2026-11-03 15:00", "pop": 70, "type": "rain"} 또는 None
      max_pop:   앞으로 24시간 중 가장 높은 강수확률과 그 시각
      base_at:   발표 시각 (예: 14:00)"""
    nx, ny = _latlon_to_grid(lat, lon)
    now = datetime.now(KST)
    base = _vilage_base(now)
    key = (nx, ny, base)
    if key not in _rain_cache:
        try:
            items = _kma_items("getVilageFcst", base, base.strftime("%H00"), nx, ny, rows=1000)
        except Exception as exc:
            print(f"[KMA] 단기예보 조회 실패: {exc}")
            return None
        slots = {}
        for item in items:
            if item["category"] in ("POP", "PTY"):
                at = datetime.strptime(item["fcstDate"] + item["fcstTime"], "%Y%m%d%H%M").replace(tzinfo=KST)
                slots.setdefault(at, {})[item["category"]] = item["fcstValue"]
        _rain_cache.clear()                               # 지난 발표·다른 위치 것은 버림
        _rain_cache[key] = sorted(slots.items())

    upcoming = [(at, v) for at, v in _rain_cache[key] if now - timedelta(hours=1) < at <= now + timedelta(hours=RAIN_HOURS)]
    if not upcoming:
        return None
    fmt = lambda at: at.strftime("%Y-%m-%d %H:%M")
    pop = lambda v: int(_safe_float(v.get("POP")) or 0)

    next_rain = None
    for at, v in upcoming:
        code = _code(v.get("PTY"))
        if code:
            next_rain = {"at": fmt(at), "pop": pop(v), "type": PTY_MAP.get(code, "rain")}
            break
    day = [(at, v) for at, v in upcoming if at <= now + timedelta(hours=24)] or upcoming
    top_at, top = max(day, key=lambda item: pop(item[1]))
    return {
        "next_rain": next_rain,
        "max_pop": {"at": fmt(top_at), "pop": pop(top)},
        "base_at": base.strftime("%H:%M"),
    }
