# AFR 도저 자동 조정 이식 — 원본 reefwiz/bin/doser_adjust.py (597줄).
# 계산(compute/theil_sen/plan_lrt)과 적용 시퀀스(lrt 에코 검증 → refresh all → 재확인 →
# 실패 시 롤백)는 원본 그대로. 달라진 점:
#   - 오버라이드/목표/보정 파일이 GitHub API 커밋이 아니라 로컬(/data) — 웹서버가 쓴다.
#   - CO2 의심 플래그도 로컬 dkh_series.json 에서 직접 읽음 → 원본의 접미(suffix) 정렬
#     핵이 필요 없어짐(원격 series 로 날짜를 복원하려고 존재하던 코드). 키 매칭만 남긴다.
#   - 도저 링크는 측정기와 공유하는 HC-05 1개. link.acquire(<장치 id>) 로 전환·신원검증 후
#     송신한다. LF 만 송신(CR 붙으면 펌웨어 미실행 — 원본 확인).
#   - ★도징량 계산·적용은 **기본 도저 1대**(devices.PRIMARY_DOSER_ID)에만 나간다. 추가
#     도징기는 시계 동기 전용이다(devices.py 헤더의 이유 — 서명으로 도저끼리 구분 불가).
# 창·추세 산정은 원본 2026-08-16 변경(dkh.dat 날짜 컬럼)을 반영해 날짜 기준으로 바뀌었다.
import json
import re
import time

import config
import datalog
import devices
import dkh_dat
import link
import rwtime
import schedule
import watchdog
from link import _decode

HISTORY_FILE = config.DATA_DIR + "/doser_history.json"
OVERRIDE_FILE = config.DATA_DIR + "/doser_override.json"
OVERRIDE_STATE_FILE = config.DATA_DIR + "/doser_override_state.json"
CONFIG_FILE = config.DATA_DIR + "/doser_config.json"
SERIES_FILE = config.DATA_DIR + "/dkh_series.json"

LRT_RE = re.compile(r"왼쪽 동작\(RUN\) 시간 설정 값:\s*(\d+)")
LGT_RE = re.compile(r"왼쪽 휴지\(GAP\) 시간 설정 값:\s*(\d+)")

log = datalog.log


def _median(seq):
    s = sorted(seq)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f)


# ── 변환/계획 (원본 동일) ──

def dilution_div():
    """통의 희석 농도 분모(2 = 원액의 1/2) — `/data/doser_config.json` 의 `dilution_div` 가 고를 수
    있는 값(`config.DILUTION_CHOICES`)이면 그것, 아니면 `config.DILUTION` 기본값.
    mL/일 <-> lrt 환산의 **단일 경로**다(자동 조정·수동 설정·정비 페이지가 전부 여기를 지난다)."""
    data = _read_json(CONFIG_FILE)
    d = data.get("dilution_div") if isinstance(data, dict) else None
    if isinstance(d, int) and not isinstance(d, bool) and d in config.DILUTION_CHOICES:
        return d
    return int(round(1.0 / config.DILUTION))


def num_setting(key):
    """숫자 설정(수조 물량·원액 강도·목표 접근 일수) — `/data/doser_config.json` 의 값이 정수이고
    `config.DOSER_NUM_SETTINGS` 의 범위 안이면 그것, 아니면 기본값."""
    for k, lo, hi, dflt in config.DOSER_NUM_SETTINGS:
        if k == key:
            data = _read_json(CONFIG_FILE)
            v = data.get(key) if isinstance(data, dict) else None
            if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
                return v
            return dflt
    raise KeyError(key)


def sens():
    """감도 — 원액 1 mL/일이 수조 dKH 를 하루에 올리는 양. 원액 강도(500 mL 당 dKH) ÷ 500 ÷ 물량."""
    return num_setting("stock_dkh_500ml") / 500.0 / num_setting("tank_l")


def recommended():
    """권장 설정 — (값 dict, 농도 권장 사유). 사용자가 넣는 것은 수조 물량·원액 강도·통의 농도이고,
    나머지는 여기서 정한다.
    - 증량 폭: 펌프 최소 동작 시간에서도 데드밴드를 넘는 가장 작은 5% 단위(200/2000 -> 10%).
      제조사 안내(주 1회 증량)에 가장 가깝게, 그러나 증량이 막히지 않게.
    - 감량 폭 100%, 접근 일수 7 — 굽혀 있는 기본값.
    - 희석 농도: 최근 조정의 절반 이상이 정지·펌프 최소면 필요량이 펌프 최소보다 작다는 뜻이라
      한 단계 묽게, 절반 이상이 펌프 최대면 한 단계 진하게. 둘 다 아니면 농도는 권하지 않는다(키 없음)."""
    up = -(-config.DEADBAND_MS * 100 // config.LRT_MIN)
    up = min(100, max(5, (up + 4) // 5 * 5))
    div = dilution_div()
    rec_div, note = div, ""
    runs = [e.get("lrt_new") for e in load_history() if e.get("mode") in ("advisory", "auto")]
    runs = [v for v in runs if isinstance(v, int)][-config.RECOMMEND_RUNS:]
    if len(runs) * 2 >= config.RECOMMEND_RUNS:
        ch = sorted(config.DILUTION_CHOICES)
        i = ch.index(div)
        low = sum(1 for v in runs if v <= config.LRT_MIN)
        high = sum(1 for v in runs if v >= config.LRT_MAX)
        if low * 2 >= len(runs) and i + 1 < len(ch):
            rec_div = ch[i + 1]
            note = "최근 조정 %d회 중 %d회가 정지·펌프 최소 — 필요량이 펌프 최소보다 작아 보입니다" % (len(runs), low)
        elif high * 2 >= len(runs) and i > 0:
            rec_div = ch[i - 1]
            note = "최근 조정 %d회 중 %d회가 펌프 최대 — 필요량이 펌프 최대보다 커 보입니다" % (len(runs), high)
    rec = {"step_up_pct": up, "step_down_pct": int(round(config.STEP_DOWN_MAX_FRAC * 100)),
             "approach_days": int(config.APPROACH_DAYS)}
    # ★농도는 이력에서 권할 이유가 나왔을 때만 넣는다 — 이유 없이 '지금 농도'를 권장이라 돌려주면
    #   화면이 무엇을 골라도 '권장'이라고 적는다(v1.13.1 의 버그). 없으면 화면은 기본값과 비교한다.
    if note:
        rec["dilution_div"] = rec_div
    return rec, note


def lrt_to_ml_day(lrt_ms):
    return lrt_ms / config.MS_PER_ML * config.DOSES_PER_DAY / dilution_div()


def ml_day_to_lrt(ml_day):
    return ml_day * dilution_div() / config.DOSES_PER_DAY * config.MS_PER_ML


def ml_range():
    """지금 농도에서 펌프가 낼 수 있는 원액 mL/일 범위 (최소, 최대) — LRT_MIN/MAX 환산."""
    return lrt_to_ml_day(config.LRT_MIN), lrt_to_ml_day(config.LRT_MAX)


def plan_lrt(ml_day):
    """수동 설정(원액 mL/일) → lrt(ms). 0 이하=정지(lrt 0), 양수는 범위 클램프."""
    if ml_day <= 0:
        return 0, "정지"
    raw = int(round(ml_day_to_lrt(ml_day) / 100.0) * 100)
    lrt = max(config.LRT_MIN, min(config.LRT_MAX, raw))
    return lrt, ("" if lrt == raw else "범위 클램프 %d->%dms" % (raw, lrt))


# ── 측정 데이터 ──

def _series_key(hh, tank_kh, temp):
    return (int(hh), round(abs(float(tank_kh)), 3), round(float(temp), 1))


def co2_excluded_keys():
    """로컬 dkh_series.json 에서 co2_suspect 행의 키 집합. 실패 = 빈 집합(제외 없이 계산)."""
    series = _read_json(SERIES_FILE, [])
    keys = set()
    if not isinstance(series, list):
        return keys
    for r in series:
        try:
            if r.get("co2_suspect"):
                keys.add(_series_key(r["hh"], r["tank_kh"], r["temp"]))
        except (KeyError, TypeError, ValueError):
            pass
    return keys


def build_row_days(lines):
    """{줄 인덱스: 측정일 서수} — 창을 날짜로 자르기 위한 시간축(원본 2026-08-16 반영).

    dkh.dat 의 날짜 컬럼(dkh_dat)을 그대로 읽는다. 에러 행(전부 0)은 측정이 아니라
    시간축에 넣지 않는다. 날짜 없는 구형식 행은 맵에 안 들어간다(창 밖 취급).
    날짜를 가진 행이 하나도 없으면 None — ★호출부는 근사하지 말고 중단할 것."""
    days = {}
    for i, parts in enumerate(lines):
        row = dkh_dat.parse_parts(parts)
        if row and row["date"] and not row["is_error"]:
            o = dkh_dat.day_ordinal(row["date"])
            if o is not None:
                days[i] = o
    return days or None


def build_times(lines, row_days):
    """{줄 인덱스: 일 단위 시각} — 날짜(build_row_days) + 측정 시각(HH).
    row_days 의 행은 전부 파싱되는 측정 행이므로 키 집합이 같다(창 안 모든 점의 시각을
    theil_sen_per_day 가 찾을 수 있어야 한다)."""
    times = {}
    for i, o in row_days.items():
        row = dkh_dat.parse_parts(lines[i])
        if row:
            times[i] = o + row["hh"] / 24.0
    return times


def read_recent_kh(row_days, days=None):
    """최근 창의 (줄 인덱스, tank_kh) 유효값만. 0.0=에러·음수=미평탄 제외.

    ★창 산정(원본 2026-08-16): row_days 로 **날짜**를 보고 자른다 — 마지막 측정일 포함
    `days`일. 측정이 빠진 날이 있어도 창이 과거로 늘어나지 않고, 추가 측정을 돌린 날이
    있어도 창 안쪽이 밀려나지 않는다. 종전의 "최근 21행 ≈ 7일" 회차 근사는 폐기했다.
    날짜를 모르는 행(구형식 백업본)은 창 밖으로 본다.

    CO2 의심 행은 키 매칭으로 추가 제외한다 — 제외돼도 건너뛰기만 하므로 시간축은 그대로
    유지된다(기존 유효성 탈락과 같은 방식). 반환: (pts, 창 안에서 CO2 로 제외된 행 수)."""
    if days is None:
        days = config.WINDOW_DAYS
    lines = datalog.read_dat_lines()
    excl = co2_excluded_keys()
    cut = max(row_days.values()) - (days - 1)
    pts, n_co2 = [], 0
    for i in sorted(row_days):
        if row_days[i] < cut:
            continue
        row = dkh_dat.parse_parts(lines[i])
        if row is None:
            continue
        kh = row["tank_kh"]
        if not (config.VALID_LO < kh < config.VALID_HI):
            continue
        if excl and _series_key(row["hh"], row["tank_kh"], row["temp"]) in excl:
            n_co2 += 1
            continue
        pts.append((i, kh))
    return pts, n_co2


def theil_sen_per_day(pts, times):
    """쌍별 기울기 중앙값(dKH/일).

    times({줄 인덱스: 일 단위 시각}, build_times) = **실제 측정 시각 간격**(원본 2026-08-16).
    종전의 "행 간격 8h 균일 가정"(ROW_DAYS) 근사는 폐기했다 — 05/13/21시가 실제로 8h
    간격이라 결측 없는 창에서는 같은 답이지만, 결측·추가 측정이 있으면 시간축이 어긋난다."""
    slopes = []
    for a in range(len(pts)):
        i, ki = pts[a]
        for b in range(a + 1, len(pts)):
            j, kj = pts[b]
            d = times[j] - times[i]
            if d:
                slopes.append((kj - ki) / d)
    return _median(slopes)


def compute(level, slope, cur_lrt, target=None, auto=False, down_frac=None, up_frac=None,
            sens_val=None, approach_days=None):
    """새 lrt 와 근거 — 순수 계산(방향별 스텝 캡, 절대범위, 데드밴드, 정지 유지 가드).

    auto: 자동 적용 모드인가. ★자동 모드에서는 정지(0)에서도 **스스로 재개**한다 — 목표 미만이고
      계산이 증량을 원하면 하한(LRT_MIN)부터(사용자 결정 2026-09-25: 수동/자동 스위치가 그 판단이다,
      재차 확인은 필요 없다). 권고 모드(auto=False)는 종전대로 0 을 유지하고 알리기만 한다.

    ★하한(LRT_MIN)은 **증량 방향에서만** 건다 — 감량 방향에서 하한을 걸면 '덜 넣어라'가
      '더 넣어라'로 뒤집힌다(아래 주석의 2026-09-06 실장 회귀). 원본과 갈리는 유일한 지점이다."""
    if target is None:
        target = config.TARGET_DKH
    if down_frac is None:
        down_frac = config.STEP_DOWN_MAX_FRAC
    if up_frac is None:
        up_frac = config.STEP_MAX_FRAC
    if sens_val is None:
        sens_val = sens()
    if approach_days is None:
        approach_days = num_setting("approach_days")
    error = target - level
    desired_rate = max(-config.DAILY_RATE_CAP,
                       min(config.DAILY_RATE_CAP, error / float(approach_days)))
    delta_rate = desired_rate - slope
    delta_ml = delta_rate / sens_val
    cur_ml = lrt_to_ml_day(cur_lrt)
    raw_lrt = ml_day_to_lrt(cur_ml + delta_ml)

    if cur_lrt == 0:
        # 정지(0) — 권고 모드는 0 을 유지한다(하한이 0 을 2000ms 로 끌어올려 '멈춘 도저 재가동'
        # 권고가 나오던 원본 7/25~27 사고 방지). ★자동 모드는 목표 미만이고 계산이 증량을
        # 원하면 하한부터 재개한다 — 자동 감량이 하한 아래에서 멈춘 뒤 KH 가 내려와도 영영
        # 0 에 머물던 문제(9/11~ 정지, 2026-09-25 사용자 지적). 끄려면 대시보드 스위치를 수동으로.
        new_lrt, notes = 0, []
        if error > 0 and raw_lrt > 0 and auto:
            new_lrt = config.LRT_MIN
            notes.append("정지(0)에서 자동 재개 — 목표 미만, 하한 %dms 부터" % config.LRT_MIN)
        elif error > 0 and raw_lrt > 0:
            notes.append("정지(0) 유지 — 목표 미만, 자동 모드면 하한부터 재개(권고 모드는 수동 설정으로)")
        else:
            notes.append("정지(0) 유지 — 목표 이상이거나 이미 오르는 중")
        return {"error": round(error, 3), "desired_rate": round(desired_rate, 4),
                "delta_rate": round(delta_rate, 4), "delta_ml": round(delta_ml, 1),
                "new_lrt": new_lrt, "notes": notes}

    notes = []
    # ★스텝 제한은 방향별로 따로 두고 둘 다 대시보드에서 고른다(사용자 결정 2026-12-14) —
    #   증량 up_frac(기본 +30%), 감량 down_frac(기본 100% = 한 회차에 정지까지 허용). 도징 농도나
    #   도징 방법이 바뀌면 맞는 폭도 달라지므로 굽지 않고 설정으로 뒀다. 올포리프는 투입 뒤 반응이
    #   늦어 이미 넣은 양이 며칠 더 KH 를 올리는데, 종전의 -30%/일 제한은 목표를 넘긴 뒤에도
    #   정지까지 사나흘을 끌었다(실측 11-26~28: 4.27->3.0->2.1->0,
    #   12-12~14: 4.2->3.52->2.47->1.72 mL/일).
    up_cap = cur_lrt * up_frac
    down_cap = cur_lrt * down_frac
    if raw_lrt - cur_lrt > up_cap:
        raw_lrt = cur_lrt + up_cap
        notes.append("스텝 +%d%% 제한" % round(up_frac * 100))
    elif cur_lrt - raw_lrt > down_cap:
        raw_lrt = cur_lrt - down_cap
        if down_frac < 1.0:                     # 100% 는 '정지까지 허용'이라 따로 적을 게 없다
            notes.append("스텝 -%d%% 제한" % round(down_frac * 100))
    stop = False
    if raw_lrt > config.LRT_MAX:
        raw_lrt = config.LRT_MAX
        notes.append("상한 %dms" % config.LRT_MAX)
    elif raw_lrt < config.LRT_MIN:
        # ★하한은 **증량 방향에서만** 건다(2026-09-06 실장 회귀 — 사흘 연속 오권고).
        #   종전에는 무조건 LRT_MIN 으로 끌어올려, 감량을 요구한 회차가 **증량 권고로 뒤집혔다**:
        #   실측 09-03~09-05, 수조가 목표보다 0.61 dKH **높은데도** `lrt 1000->2000`
        #   (0.75 -> 1.5 mL/일, 2배)가 사흘 연속 나왔다. 스텝 캡이 1000->700 으로 줄여 놓은
        #   값을 하한이 2000 으로 올려 버린 것이다. `cur_lrt == 0` 가드는 있었지만
        #   **0 < cur_lrt < LRT_MIN** 구간에 가드가 없었다(도저를 밖에서 1000ms 로 맞춰 둔
        #   상태가 정확히 그 구간이다). AUTO_APPLY 를 켰다면 그대로 적용됐을 값이다.
        if raw_lrt >= cur_lrt:
            # 증량 방향 — 현재가 하한보다 아래다. 펌프가 낼 수 있는 최소까지 올린다(종전과 동일).
            raw_lrt = config.LRT_MIN
            notes.append("하한 %dms" % config.LRT_MIN)
        elif cur_lrt - raw_lrt >= config.DEADBAND_MS:
            # 감량 방향 — 펌프가 하한 미만을 못 낸다. 실현 가능한 값은 0(정지)뿐이므로
            # **올리지 않고 멈춘다**. 안전한 방향이고, 재개는 위 `cur_lrt == 0` 절대로
            # (자동 모드는 목표 미만이 되면 스스로, 권고 모드는 사람이).
            stop = True
        # 차이가 데드밴드 미만이면 아래 데드밴드가 '변경 없음'으로 처리한다(하한에서의 잔떨림 방지).
    if stop:
        new_lrt = 0
        notes.append("하한 %dms 미만 감량 요구 — 펌프 최소 이하라 정지(0)" % config.LRT_MIN)
    else:
        new_lrt = int(round(raw_lrt / 100.0) * 100)
        if abs(new_lrt - cur_lrt) < config.DEADBAND_MS:
            new_lrt = cur_lrt
            notes.append("데드밴드(<200ms) — 변경 없음")
    return {"error": round(error, 3), "desired_rate": round(desired_rate, 4),
            "delta_rate": round(delta_rate, 4), "delta_ml": round(delta_ml, 1),
            "new_lrt": new_lrt, "notes": notes}


# ── 도저 링크 (공유 HC-05, LF only) ──
# ★HC-05 1개 체제(2026-08-18): 종전에는 도저 전용 UART2 를 따로 잡았지만, 이제 측정기와
#   같은 모듈을 번갈아 쓴다. 명령 전에 link.acquire("doser") 로 전환·신원검증을 거치므로
#   도저 명령이 측정기로 가는 사고가 구조적으로 막힌다. LF only 규약은 TARGETS 의 eol 이
#   들고 있다(CR 이 붙으면 도저 펌웨어가 명령을 실행하지 않는다 — 원본 확인).


def send_cmd(cmd, wait=3.0, target=None):
    """명령 한 줄(LF only) 전송 후 wait초 응답 수집. 링크 확보 실패 시 빈 목록.
    ★빈 목록은 호출부에서 '파싱 실패'로 이어져 도징이 바뀌지 않는다 — 안전한 방향이다.
    target 을 주면 그 도징기로 전환한다(시계 동기용). 기본은 기본 도저 — 도징량을 만지는
    명령은 여기로만 나가야 한다(devices.py 헤더의 '추가 도징기는 시계 동기 전용')."""
    if target is None:
        target = devices.PRIMARY_DOSER_ID
    lk, err = link.acquire(target, log=log)
    if lk is None:
        log("[도저] 링크 확보 실패 — %s" % err)
        return []
    try:
        lk.flush_input()
        lk.write_line(cmd)
    except link.LinkFrozen as e:
        log("[도저] 링크 동결 — 명령 미송신: %s" % e)
        return []
    lines, deadline = [], rwtime.deadline_ms(wait)
    while rwtime.before(deadline):
        watchdog.feed()
        if lk.uart.any():
            ln = _decode(lk.uart.readline()).strip()
            if ln:
                lines.append(ln)
        else:
            time.sleep_ms(50)
    return lines


def sync_clock(dev_id=None):
    """도저 펌웨어 시계 동기화 — 원본 `set_time.py doser`(매일 스케줄러 작업) 이식.

    도저는 자체 타이머로 도징하므로 시계가 밀리면 도징 시각·이력 표기가 어긋난다. 원본은
    Windows 작업 스케줄러가 매일 `set time HH:MM:SS` 를 보냈다(LF only — CR 이 붙으면 펌웨어가
    실행하지 않고 echo 만 한다. 규약은 send_cmd 의 TARGETS eol 이 들고 있다).
    ★전송 직전에 시각을 캡처한다(원본 주석: 정확도). 실패는 로그만 — 도징 자체는 계속 돈다.

    ★2026-08-21: 도징기가 여러 대일 수 있어 대상을 받는다(기본 = 기본 도저). 명령·값은 전
    도징기가 동일하므로 주소가 뒤바뀌어도 결과가 같다 — 그래서 이 명령만은 자동 전환을
    허용한다(devices.py 헤더 참조)."""
    if dev_id is None:
        dev_id = devices.PRIMARY_DOSER_ID
    dev = devices.get(dev_id)
    name = dev["name"] if dev else dev_id
    t = rwtime.now_tuple()
    cmd = "set time %02d:%02d:%02d" % (t[3], t[4], t[5])
    lines = send_cmd(cmd, wait=3, target=dev_id)
    log("[도저시계] %s: %s -> %s" % (name, cmd, " | ".join(lines) if lines else "(무응답)"))
    return bool(lines)


def sync_clock_all():
    """등록된 전 도징기의 시계를 순회 동기화 — (성공 수, 전체 수, 요약).
    ★한 대가 실패해도 나머지를 계속 돈다: 시계는 장치별로 독립이고, 한 대의 전원이 꺼져
    있다고 다른 대의 도징 시각을 밀린 채 두는 건 손해다."""
    devs = devices.dosers()
    ok_n, notes = 0, []
    for d in devs:
        if sync_clock(d["id"]):
            ok_n += 1
            notes.append("%s 성공" % d["name"])
        else:
            notes.append("%s 실패" % d["name"])
    return ok_n, len(devs), ", ".join(notes)


def query_left():
    """`ls`로 (lrt_ms, lgt_min) 조회. 파싱 실패 (None, None)."""
    text = "\n".join(send_cmd("ls"))
    m_rt, m_gt = LRT_RE.search(text), LGT_RE.search(text)
    return (int(m_rt.group(1)) if m_rt else None,
            int(m_gt.group(1)) if m_gt else None)


def apply_lrt(new_lrt, old_lrt, retries=3):
    """lrt 에코 검증 → refresh all(타이머 반영 필수) → 재확인. 실패 시 이전값 롤백."""
    for attempt in range(1, retries + 1):
        echo = "\n".join(send_cmd("lrt %d" % new_lrt))
        m = LRT_RE.search(echo)
        if m and int(m.group(1)) == new_lrt:
            ack = "\n".join(send_cmd("refresh all"))
            if "Refreshed all timers!" in ack:
                confirmed, _ = query_left()
                if confirmed == new_lrt:
                    return True
            log("[재시도 %d/%d] refresh all 확인 실패" % (attempt, retries))
        else:
            log("[재시도 %d/%d] lrt %d 에코 검증 실패" % (attempt, retries, new_lrt))
        time.sleep(1)
    rb = "\n".join(send_cmd("lrt %d" % old_lrt))
    m = LRT_RE.search(rb)
    log("[롤백] lrt %d 복원 %s" % (old_lrt,
        "성공" if m and int(m.group(1)) == old_lrt else "실패(링크 사망?)"))
    return False


# ── 이력/상태 ──

def load_history():
    h = _read_json(HISTORY_FILE, [])
    return h if isinstance(h, list) else []


def append_history(entry):
    h = load_history()
    h.append(entry)
    _write_json(HISTORY_FILE, h[-config.HISTORY_MAX:])


def computed_run_count(history):
    return sum(1 for e in history if e.get("mode") in ("advisory", "auto"))


def record_abort(note):
    log("[중단] %s — 도저 변경 없음" % note)
    append_history({"ts": rwtime.stamp(), "mode": "abort", "applied": False, "note": note})


def fetch_target():
    data = _read_json(CONFIG_FILE)
    try:
        t = float(data["target_dkh"])
    except (KeyError, TypeError, ValueError):
        return config.TARGET_DKH
    return t if config.TARGET_LO <= t <= config.TARGET_HI else config.TARGET_DKH


def _step_pct(key, choices, default_frac):
    data = _read_json(CONFIG_FILE)
    p = data.get(key) if isinstance(data, dict) else None
    if isinstance(p, int) and not isinstance(p, bool) and p in choices:
        return p
    return int(round(default_frac * 100))


def step_up_pct():
    """증량 1회 최대 폭(%) — `/data/doser_config.json` 의 `step_up_pct` 가 고를 수 있는 값
    (`config.STEP_UP_CHOICES`)이면 그것, 아니면 `config.STEP_MAX_FRAC` 기본값(30%).
    읽기 실패·불량값은 기본값으로 떨어진다."""
    return _step_pct("step_up_pct", config.STEP_UP_CHOICES, config.STEP_MAX_FRAC)


def step_down_pct():
    """감량 1회 최대 폭(%) — `/data/doser_config.json` 의 `step_down_pct` 가 고를 수 있는 값
    (`config.STEP_DOWN_CHOICES`)이면 그것, 아니면 `config.STEP_DOWN_MAX_FRAC` 기본값.
    ★읽기 실패·불량값은 기본값(100%)으로 떨어진다 — 감량을 덜 막는 쪽이 '안 넣는 쪽'이다."""
    return _step_pct("step_down_pct", config.STEP_DOWN_CHOICES, config.STEP_DOWN_MAX_FRAC)


def auto_apply_enabled():
    """자동 적용 여부 — `/data/doser_config.json` 의 `auto_apply` 가 있으면 그것,
    없으면 굽어 있는 `config.AUTO_APPLY` 가 기본값이다. **실효값의 단일 경로**다.

    ★파일이 config 를 이기게 한 이유: 이건 수조에 실제로 약품을 넣기 시작하는 스위치인데,
      끄는 데 재배포(펌웨어 굽기 + 리셋)가 필요하면 급할 때 못 끈다. 대시보드에서 즉시 꺼진다.
    ★읽기 실패·형식 오류는 `config.AUTO_APPLY`(False)로 떨어진다 — 파일이 깨졌다고 자동
      도징이 **켜지는** 일은 없어야 한다. 안전측은 언제나 '안 넣는 쪽'이다."""
    data = _read_json(CONFIG_FILE)
    if isinstance(data, dict) and isinstance(data.get("auto_apply"), bool):
        return data["auto_apply"]
    return config.AUTO_APPLY


# ── 진입점 (원본 CLI 분기 대체) ──

def check_override():
    """대시보드 수동 설정 확인·적용 — 매 측정 후 + 웹서버 POST 직후 호출.
    적용 성공 id 만 상태 저장(실패 시 다음 회차 자동 재시도). 새 오버라이드 적용 시 True."""
    ov = _read_json(OVERRIDE_FILE)
    if not ov:
        return False
    try:
        ml = float(ov["ml_day"])
        oid = str(ov["id"])
    except (KeyError, TypeError, ValueError):
        log("[오버라이드] 형식 오류 무시: %r" % ov)
        return False
    state = _read_json(OVERRIDE_STATE_FILE, {})
    if oid == state.get("applied_id"):
        return False

    new_lrt, plan_note = plan_lrt(ml)
    note = "대시보드 " + ("정지(lrt 0)" if new_lrt == 0 else "수동 설정")
    if plan_note and new_lrt != 0:
        note += " | " + plan_note
    cur_lrt, cur_lgt = query_left()
    if cur_lrt is None:
        log("[수동] ls 파싱 실패 — 다음 회차 재시도")
        return False
    applied = True if new_lrt == cur_lrt else apply_lrt(new_lrt, cur_lrt)
    append_history({
        "ts": rwtime.stamp(), "mode": "manual", "override_id": oid,
        "requested_ml": ml, "lrt_old": cur_lrt, "lrt_new": new_lrt, "lgt_min": cur_lgt,
        "ml_day_old": round(lrt_to_ml_day(cur_lrt), 2),
        "ml_day_new": round(lrt_to_ml_day(new_lrt), 2),
        "applied": applied,
        "note": note if applied else note + " | 적용 실패 — 다음 회차 재시도",
    })
    if applied:
        _write_json(OVERRIDE_STATE_FILE, {"applied_id": oid, "applied_at": rwtime.stamp()})
    log("[수동] %smL/일 요청(id=%s) -> lrt %s->%d 적용=%s" % (ml, oid, cur_lrt, new_lrt, applied))
    return applied


def _window():
    """창(7일) 산정 — (level, slope, n_co2, co2_note, err). err 가 있으면 계산 불가 사유.
    slot_adjust 와 preview 가 같은 수를 보도록 한 곳에 모았다(원본 main 의 공통 구간)."""
    lines = datalog.read_dat_lines()
    row_days = build_row_days(lines)
    if row_days is None:
        # ★날짜를 모르면 근사하지 않고 멈춘다(원본 1dd5020 규칙). 종전에는 "최근 21행 ≈ 7일"
        #   로 회차 근사를 했는데, 결측·추가 측정이 있으면 창이 조용히 어긋난 채 도징량이
        #   바뀌었다. 날짜 없는 dkh.dat 은 구형식 백업본뿐이므로 정상 운용에서는 안 걸린다.
        return None, None, 0, "", "dkh.dat 에 날짜 있는 측정 행이 없음 — 창 산정 불가(구형식 파일?)"
    times = build_times(lines, row_days)
    pts, n_co2 = read_recent_kh(row_days)
    co2_note = "CO2 의심 %d점 제외" % n_co2 if n_co2 else ""
    if n_co2 > config.CO2_EXCLUDE_MAX:
        return None, None, n_co2, co2_note, ("CO2 제외 과다(%d>%d) — 판정기 점검 필요"
                                             % (n_co2, config.CO2_EXCLUDE_MAX))
    if len(pts) < config.MIN_VALID:
        return None, None, n_co2, co2_note, ("유효 측정 부족(%d/%d)%s"
                                             % (len(pts), config.MIN_VALID,
                                                " | " + co2_note if co2_note else ""))
    return (_median([kh for _, kh in pts[-3:]]), theil_sen_per_day(pts, times),
            n_co2, co2_note, None)


def preview(cur_lrt=None):
    """무접속 계산 미리보기 — 원본 `doser_adjust.py --dry-run` 상당(정비페이지 버튼).
    장비를 만지지 않고 지금 데이터로 어떤 권고가 나올지만 본다. cur_lrt 를 안 주면 마지막
    이력의 lrt_new, 그것도 없으면 원본 기본값 8000ms 를 가정한다. 반환: (ok, 요약 문자열)."""
    level, slope, _n_co2, co2_note, err = _window()
    if err:
        return False, err + (" | 창 %d일" % config.WINDOW_DAYS)
    if cur_lrt is None:
        hist = load_history()
        cur_lrt = next((e["lrt_new"] for e in reversed(hist)
                        if isinstance(e.get("lrt_new"), int)), 8000)
    target = fetch_target()
    r = compute(level, slope, cur_lrt, target, auto=auto_apply_enabled(),
                down_frac=step_down_pct() / 100.0, up_frac=step_up_pct() / 100.0)
    note = ", ".join(r["notes"])
    if co2_note:
        note = (note + " | " if note else "") + co2_note
    return True, ("창 %d일(날짜 기준) | 수준 %.3f | 목표 %s | 추세 %+.3f/일 | 오차 %+.3f\n"
                  "lrt %d -> %dms (원액 %.1f -> %.1fmL/일)%s\n"
                  "※ 미리보기 — 장비 미접촉, 적용 안 함"
                  % (config.WINDOW_DAYS, level, target, slope, r["error"],
                     cur_lrt, r["new_lrt"], lrt_to_ml_day(cur_lrt),
                     lrt_to_ml_day(r["new_lrt"]), (" | " + note) if note else ""))


def post_measure(hour):
    """매 측정 종료 후 도저 처리 — 원본 doser_adjust.main() 의 순서를 그대로 옮긴 것.

    ★수동 우선(원본 규칙): 새 오버라이드를 적용한 회차는 **정기 자동 조정을 건너뛴다**
    (원본은 apply_manual_override 후 return 해서 --slot-adjust 구간에 도달하지 않는다).
    종전 이식본은 main 루프가 두 개를 무조건 이어서 불러, AUTO_APPLY 를 켜면 운영자가 방금
    넣은 수동 도징량을 같은 회차의 자동 조정이 덮어쓸 수 있었다."""
    applied = check_override()
    if hour != schedule.doser_slot_hour():     # 조정 회차는 정비페이지에서 바꾼다
        return applied
    if applied:
        log("[도저] 수동 설정 적용 회차 — 정기 자동 조정 생략(수동 우선)")
        return applied
    slot_adjust()
    return applied


def slot_adjust():
    """정기 자동 조정 — 매일 도저 조정 회차(schedule) 측정 종료 후 1회(--slot-adjust 상당).
    자동 적용이 꺼져 있는 동안은 권고만 기록(실효값은 auto_apply_enabled — 대시보드 스위치)."""
    level, slope, n_co2, co2_note, err = _window()
    if err:
        record_abort(err)
        return
    target = fetch_target()

    cur_lrt, cur_lgt = query_left()
    if cur_lrt is None:
        record_abort("ls 응답 파싱 실패(링크 순단?)")
        return

    mode = ("advisory" if not auto_apply_enabled()
            or computed_run_count(load_history()) < config.ADVISORY_RUNS else "auto")
    r = compute(level, slope, cur_lrt, target, auto=(mode == "auto"),
                down_frac=step_down_pct() / 100.0, up_frac=step_up_pct() / 100.0)
    applied = False
    note = ", ".join(r["notes"])
    if co2_note:
        note = (note + " | " if note else "") + co2_note
    if mode == "auto":
        # ★같은 값이면 쓸 게 없다 — 도저가 이미 계산값이므로 '적용됨'이다(check_override 와
        #   같은 규약). 종전에는 False 로 남아 대시보드가 명령도 안 나간 회차를 "(실패)"로
        #   그렸다(2026-09-22~24, 정지 0→0 이 사흘 연속 실패로 보였다).
        applied = True if r["new_lrt"] == cur_lrt else apply_lrt(r["new_lrt"], cur_lrt)
        if not applied:
            note = (note + " | " if note else "") + "적용 실패(에코 검증 불통) — 기존값 유지"
    elif mode == "advisory":
        note = (note + " | " if note else "") + "권고 모드(적용 안 함)"

    entry = {
        "ts": rwtime.stamp(), "mode": mode, "level": round(level, 3),
        "slope_per_day": round(slope, 3), "target": target, "sens": round(sens(), 4), "error": r["error"],
        "lrt_old": cur_lrt, "lrt_new": r["new_lrt"], "lgt_min": cur_lgt,
        "ml_day_old": round(lrt_to_ml_day(cur_lrt), 2),
        "ml_day_new": round(lrt_to_ml_day(r["new_lrt"]), 2),
        "applied": applied, "excluded_co2": n_co2, "note": note,
    }
    append_history(entry)
    log("[%s] 수준 %.3f 목표 %s 추세 %+.3f/일 | lrt %d->%d 적용=%s%s"
        % (mode, level, target, slope, cur_lrt, r["new_lrt"], applied,
           " | " + note if note else ""))
