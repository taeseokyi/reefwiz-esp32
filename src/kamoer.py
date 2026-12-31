# 카모어 X4 도징 펌프 — 설정 조회·변경(WiFi, Modbus RTU over TCP). 규약은 docs/kamoer-x4.md.
#
# ★측정·대시보드와 완전히 떼어 놓는다: 펌프 통신은 요청이 있을 때만 뜨는 1회용 스레드가 하고,
#   웹 스레드는 마지막 결과(state)만 돌려준다. 펌프가 답하지 않아도 아무것도 기다리지 않는다.
#   HC-05·UART 와는 무관하다.
# ★펌프를 돌리는 것은 수동 투입과 보정 운전뿐이고, 둘 다 양·시간을 먼저 써 두고 켠다 — 펌웨어가 그 양에서
#   스스로 멈추므로 WiFi 가 끊겨도 계속 돌지 않는다. 켜는 명령의 성패를 모르면 정지를 보낸다.
#   시계·펌웨어와 측정값에 따른 자동 조정은 여기 없다.
# ★쓰기 규칙: ①쓰기 직전에 다시 읽는다 ②화면이 본 값과 다르면(앱에서 바꾼 경우) 한 바이트도
#   쓰지 않는다 ③공식 앱과 같은 순서·같은 묶음으로 쓴다 — 묶음에 든 다른 채널은 방금 읽은 값
#   그대로 ④되읽어 전부 대조한다 ⑤실패해도 스스로 다시 쓰지 않는다(사람이 보고 정한다).
import json
import os
import socket
import struct
import time
import _thread

import config
import rwtime

log = print                  # webserver 가 datalog.log 로 바꾼다
FILE = config.DATA_DIR + "/kamoer.json"
CHANNELS = 4
NAMES = ("KH", "칼슘", "마그네슘", "산호 영양제")

_BASE = {1: 0x1001, 3: 0x3001, 4: 0x4001, 5: 0x1001, 6: 0x3001, 15: 0x1001, 16: 0x3001}
# 화면·쓰기에 필요한 범위만 읽는다(기능, 시작, 개수 — 한 번에 22개까지)
_SPANS = ((1, 10, 22), (1, 46, 1), (3, 2, 17), (3, 19, 17), (3, 64, 20), (3, 106, 20), (3, 126, 3),
          (3, 146, 6), (3, 165, 10), (4, 0, 22), (4, 22, 8))
# 저장 뒤 대조할 자리 — 잔량(홀딩 70~73)은 그 사이 투입으로 달라질 수 있어 뺀다
_VERIFY = [(3, a) for r in ((2, 36), (64, 68), (80, 84), (106, 110), (114, 129), (146, 152), (165, 175))
           for a in range(*r)] + [(1, a) for a in (28, 29, 30, 31, 46)]
KEYS = ("on", "ml", "times", "start", "end", "cycle", "days")
PLAN_KEYS = ("on", "cycle", "days", "plan")
PLAN_MAX = 24                # 채널마다 하루 24개 — 시각 175+48c, 투입량 199+48c 부터

state = {"busy": None, "at": None, "data": None, "error": None, "result": None,
         "run": None, "cal": None}
_lock = _thread.allocate_lock()


class PumpError(Exception):
    pass


# 두 곳이 함께 접속하면 펌프 쪽 어댑터가 서로의 응답을 섞어 보낸다(실기 2026-12-31: 20번 중 14번)
BROKEN = "펌프 응답이 섞였습니다(카모어 앱 등 다른 기기가 함께 접속했을 수 있습니다)"


# ── 접속 설정(/data/kamoer.json) ──

def validate(val):
    """설정 파일 검증 — 저장과 백업 복원(archive)이 같이 쓴다."""
    if not isinstance(val, dict):
        return False, "형식 오류"
    host, port, names = val.get("host"), val.get("port"), val.get("names")
    if not isinstance(host, str) or not (1 <= len(host) <= 60) or any(
            not (c.isalpha() or c.isdigit() or c in ".-") or ord(c) > 126 for c in host):
        return False, "펌프 주소는 IP 나 호스트 이름이어야 합니다"
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return False, "포트는 1~65535"
    if not isinstance(names, list) or len(names) != CHANNELS or any(
            not isinstance(n, str) or not (1 <= len(n.strip()) <= 12) for n in names):
        return False, "채널 이름은 1~12자"
    return True, ""


def settings():
    try:
        with open(FILE) as f:
            d = json.load(f)
        if validate(d)[0]:
            return {"host": d["host"], "port": d["port"], "names": d["names"]}
    except (OSError, ValueError):
        pass
    return {"host": config.KAMOER_HOST, "port": config.KAMOER_PORT, "names": list(NAMES)}


def save_settings(body):
    cur = settings()
    new = {k: body.get(k, cur[k]) for k in cur}
    ok, msg = validate(new)
    if not ok:
        return False, msg
    new["names"] = [n.strip() for n in new["names"]]
    with _lock:
        if state["busy"]:
            return False, "펌프와 통신 중입니다 — 끝난 뒤 다시 하세요"
        try:
            with open(FILE + ".tmp", "w") as f:
                json.dump(new, f)
            os.rename(FILE + ".tmp", FILE)
        except OSError as e:
            return False, "저장 실패: %r" % e
        if (new["host"], new["port"]) != (cur["host"], cur["port"]):
            state.update({"at": None, "data": None, "error": None, "result": None, "cal": None})   # 다른 펌프의 값이다
    log("[카모어] 접속 설정 저장 — %s:%d" % (new["host"], new["port"]))
    return True, "저장했습니다"


# ── Modbus RTU over TCP ──

def _crc(data):
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return bytes((c & 0xFF, c >> 8))


def _recv(s, n):
    buf = b""
    while len(buf) < n:
        try:
            d = s.recv(n - len(buf))
        except OSError:
            raise PumpError("펌프가 답하지 않습니다")
        if not d:
            raise PumpError("펌프가 접속을 끊었습니다")
        buf += d
    return buf


def _ask(s, pdu, size=None):
    """요청 하나. size=None 이면 읽기(길이는 응답 3번째 바이트), 아니면 고정 길이 응답."""
    req = b"\x01" + pdu
    try:
        s.sendall(req + _crc(req))
    except OSError:
        raise PumpError("펌프로 보내지 못했습니다")
    head = _recv(s, 3)
    if head[1] == pdu[0] | 0x80:
        raise PumpError("펌프가 거부했습니다(기능 %d, 코드 %d)" % (pdu[0], head[2]))
    if head[0] != 1 or head[1] != pdu[0]:
        raise PumpError(BROKEN)
    frame = head + _recv(s, (size or head[2] + 5) - 3)
    if _crc(frame[:-2]) != frame[-2:]:
        raise PumpError(BROKEN)
    time.sleep(config.KAMOER_GAP_S)
    return frame


def _read(s, fc, addr, n):
    f = _ask(s, struct.pack(">BHH", fc, _BASE[fc] + addr, n))
    if f[2] != ((n + 7) // 8 if fc == 1 else 2 * n):
        raise PumpError(BROKEN)
    if fc == 1:
        return [(f[3 + i // 8] >> (i % 8)) & 1 for i in range(n)]
    return [f[3 + 2 * i] << 8 | f[4 + 2 * i] for i in range(n)]


def _write(s, fc, addr, vals):
    a = _BASE[fc] + addr
    if fc == 6:
        pdu = struct.pack(">BHH", 6, a, vals[0])
    elif fc == 5:
        pdu = struct.pack(">BHH", 5, a, 0xFF00 if vals[0] else 0)
    elif fc == 16:
        pdu = struct.pack(">BHHB", 16, a, len(vals), 2 * len(vals))
        for v in vals:
            pdu += struct.pack(">H", v)
    else:                                       # 15 — 여기서는 늘 8개 이하
        bits = 0
        for i, v in enumerate(vals):
            bits |= (1 if v else 0) << i
        pdu = struct.pack(">BHHBB", 15, a, len(vals), 1, bits)
    if _ask(s, pdu, 8)[2:6] != pdu[1:5]:
        raise PumpError("펌프가 다른 자리를 썼다고 답했습니다")


_sock = None


def _close():
    global _sock
    try:
        if _sock:
            _sock.close()
    except OSError:
        pass
    _sock = None


def _connect():
    global _sock
    _close()
    c = settings()
    s = None
    try:
        addr = socket.getaddrinfo(c["host"], c["port"], 0, socket.SOCK_STREAM)[0][-1]
        s = socket.socket()
        s.settimeout(config.KAMOER_TIMEOUT_S)
        s.connect(addr)
        _sock = s
        return s
    except OSError:
        if s:
            s.close()
        raise PumpError("펌프(%s:%d)에 접속하지 못했습니다" % (c["host"], c["port"]))


# ── 레지스터 ↔ 화면 값 ──

def _read_regs(s):
    r = {}
    for fc, a, n in _SPANS:
        for i, v in enumerate(_read(s, fc, a, n)):
            r[(fc, a + i)] = v
    for c in range(CHANNELS):                   # 사용자 지정 계획은 있는 만큼만 읽는다
        n = r[(3, 148 + c)] >> 8
        for a in (175 + 48 * c, 199 + 48 * c):
            for k in range(0, n if n <= PLAN_MAX else 0, 22):
                for i, v in enumerate(_read(s, 3, a + k, min(22, n - k))):
                    r[(3, a + k + i)] = v
    return r


def _plan(r, c):
    """사용자 지정 계획 [[분(0~1439), mL], …]. 뜻 없는 값이 섞여 있으면 None."""
    n, out = r[(3, 148 + c)] >> 8, []
    if n > PLAN_MAX:
        return None
    for i in range(n):
        t, ml = r[(3, 175 + 48 * c + i)], r[(3, 199 + 48 * c + i)]
        if t >> 8 > 23 or t & 0xFF > 59:
            return None
        out.append([(t >> 8) * 60 + (t & 0xFF), ml])
    return sorted(out)


def _slot(r, c):
    """펌웨어가 투입 시간을 셈할 때 읽는 보정값 자리 — 채널마다 속도 단계(홀딩 80+c)별로 셋이다.
    ★공식 앱의 새 보정 화면은 단계와 상관없이 늘 셋째 자리에 써서, 단계가 '보통'이면 반영되지 않는다."""
    gear = r[(3, 80 + c)] & 0xFF
    return 114 + 3 * c + gear if gear <= 2 else None


def _channel(r, c):
    ml = struct.unpack(">f", struct.pack(">HH", r[(3, 19 + 2 * c)], r[(3, 20 + 2 * c)]))[0]
    cap, rem, slot = r[(3, 64 + c)], r[(3, 70 + c)], _slot(r, c)
    return {"on": bool(r[(1, 28 + c)]), "ml": round(ml, 2) if 0 <= ml < 100000 else None,
            "times": r[(3, 32 + c)], "start": r[(3, 165 + 2 * c)] >> 8,
            "end": r[(3, 166 + 2 * c)] >> 8, "cycle": r[(3, 2 + c)],
            "days": r[(3, 10 + c)] & 0x7F, "cap": cap / 10,
            # 통을 채운 기록 없이 투입하면 0 아래로 내려가 큰 수로 읽힌다 — 값으로 보이지 않는다
            "left": rem / 10 if rem <= cap else None,
            "cal": r[(3, slot)] if slot else None,          # 10 mL 를 보내는 데 걸리는 시간(ms)
            "plan": _plan(r, c), "running": bool(r[(1, 11 + c)])}


def _temp(v):
    # 전원을 켠 뒤 아직 안 채워진 자리는 0 이나 뜻 없는 큰 수다
    return (v - 500) / 10 if 500 < v <= 1100 else None


def _temps(raw, hh, mm):
    """시각별 온도 칸 24개를 오래된 것부터 늘어놓는다. (온도 24개, 마지막 기록의 시).
    ★펌웨어는 매시 55분에 (시+1)번 칸에 쓴다 — 23시는 0번. 칸 순서는 시간 순서가 아니다.
    55분 앞뒤 2분은 펌프 시계와의 차이 때문에 썼는지 알 수 없어, 그 칸 하나를 비운다."""
    vals = [_temp(v) for v in raw]
    if 53 <= mm <= 57:
        vals[(hh + 1) % 24] = None
    last = hh if mm > 57 else (hh - 1) % 24
    return [vals[(last + 2 + i) % 24] for i in range(24)], last


def _publish(r):
    v = r[(4, 29)]
    temps, last = [], None
    if rwtime.clock_valid():                    # 시각을 모르면 순서를 정할 수 없다
        t = rwtime.now_tuple()
        temps, last = _temps([r[(4, 4 + i)] for i in range(24)], t[3], t[4])
    state["data"] = {"version": "%d.%d.%d" % (v >> 12, (v >> 8) & 15, v & 255),
                     "temp": _temp(r[(4, 0)]),
                     "temps": temps, "temp_hour": last,     # 한 시간 간격, 끝이 temp_hour 시 55분
                     "limits": [_temp(r[(3, 146)]), _temp(r[(3, 147)])], "alarm": bool(r[(1, 46)]),
                     "chem": [r[(3, 106 + c)] & 0xFF for c in range(CHANNELS)],
                     "auto": r[(3, 148)] & 0xFF == 0,
                     "ch": [_channel(r, c) for c in range(CHANNELS)]}
    state["at"] = rwtime.stamp()
    state["error"] = None


def _int(v, lo, hi):
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def check(new):
    """채널 설정 검증 — 공식 앱의 입력 규칙과 같다. (통과한 값 dict, 사유)."""
    if not isinstance(new, dict):
        return None, "형식 오류"
    on, ml = new.get("on"), new.get("ml")
    if not isinstance(on, bool):
        return None, "켜기/끄기 값이 없습니다"
    if isinstance(ml, bool) or not isinstance(ml, (int, float)) or not (0 < ml <= 6553.5):
        return None, "하루 투입량은 0보다 크고 6553.5 mL 이하"
    if abs(ml * 10 - round(ml * 10)) > 0.01:
        return None, "하루 투입량은 0.1 mL 단위"
    if not _int(new.get("start"), 0, 23) or not _int(new.get("end"), 0, 23):
        return None, "시각은 0~23시"
    hours = new["end"] - new["start"] + 1
    if hours < 1:
        return None, "시작 시각이 종료 시각보다 늦습니다"
    if not _int(new.get("times"), 1, 24) or hours % new["times"]:
        return None, "횟수는 시간대 길이(%d시간)의 약수여야 합니다" % hours
    if ml / new["times"] < 0.4999:
        return None, "1회 투입량이 0.5 mL 보다 적습니다 — 횟수를 줄이세요"
    if not _int(new.get("cycle"), 1, 4) or not _int(new.get("days"), 0, 127):
        return None, "주기 값이 잘못됐습니다"
    if new["cycle"] == 4 and not new["days"]:
        return None, "요일을 하나 이상 고르세요"
    out = {k: new[k] for k in KEYS}
    out["ml"] = round(ml * 10) / 10
    return out, ""


def check_plan(new):
    """사용자 지정 계획 검증 — 공식 앱의 입력 규칙과 같다. (통과한 값 dict, 사유)."""
    if not isinstance(new, dict) or not isinstance(new.get("on"), bool):
        return None, "켜기/끄기 값이 없습니다"
    if not _int(new.get("cycle"), 1, 4) or not _int(new.get("days"), 0, 127):
        return None, "주기 값이 잘못됐습니다"
    if new["cycle"] == 4 and not new["days"]:
        return None, "요일을 하나 이상 고르세요"
    plan = new.get("plan")
    if not isinstance(plan, list) or len(plan) > PLAN_MAX:
        return None, "계획은 하루 %d개까지" % PLAN_MAX
    for e in plan:
        if not isinstance(e, list) or len(e) != 2 or not _int(e[0], 0, 1439):
            return None, "계획 시각이 잘못됐습니다"
        if not _int(e[1], 1, 6553):
            return None, "계획 투입량은 1 mL 단위로 1~6553 mL"
    if len(set(e[0] for e in plan)) != len(plan):
        return None, "같은 시각의 계획이 둘 있습니다"
    out = {k: new[k] for k in PLAN_KEYS}
    out["plan"] = sorted(plan)
    return out, ""


def _same(a, b):
    return all(abs(a[k] - b[k]) < 0.006 if k == "ml" and a[k] is not None and b.get(k) is not None
               else a[k] == b.get(k) for k in KEYS)


_wrote = False               # 이번 작업이 펌프에 쓰기를 시작했는가


def _commit(s, want, steps, plan=(), also=()):
    """steps=(기능, 시작, 개수) 를 차례로 쓰고 저장한 뒤, 되읽어 want 와 대조한다. 다른 자리를 돌려준다."""
    global _wrote
    _wrote = True
    for fc, a, n in steps:
        t = 1 if fc in (5, 15) else 3
        _write(s, fc, a, [want[(t, a + i)] for i in range(n)])
    time.sleep(config.KAMOER_SAVE_S)
    got = _read_regs(s)
    _publish(got)
    for a, n in plan:
        for i, v in enumerate(_read(s, 3, a, n)):
            got[(3, a + i)] = v
    keys = _VERIFY + list(also) + [(3, a + i) for a, n in plan for i in range(n)]
    return ["%s %d" % ("코일" if t == 1 else "홀딩", a) for t, a in keys if got[(t, a)] != want[(t, a)]]


def _verdict(bad):
    if bad:
        return False, "저장 뒤 되읽은 값이 다릅니다(%s) — 펌프 화면을 확인하세요" % ", ".join(bad[:5])
    return True, "저장하고 되읽어 확인했습니다 — 다른 설정은 그대로입니다"


CHANGED = "그 사이 펌프 설정이 바뀌었습니다 — 새로 읽은 값을 보고 다시 하세요(쓰지 않았습니다)"


def _apply(s, c, base, new):
    """채널 c 의 자동 투입을 new 로 바꾼다. 반환 (ok, 문구). 앱(ModeSetActivity)의 저장 순서 그대로."""
    r = _read_regs(s)
    _publish(r)
    if not _same(state["data"]["ch"][c], base):
        return False, CHANGED
    cal = state["data"]["ch"][c]["cal"]
    if cal and new["ml"] / new["times"] * cal / 10 >= 600000:
        return False, "1회 투입이 10분을 넘으면 펌프가 중간에 멈춥니다 — 횟수를 늘리세요(쓰지 않았습니다)"
    p = 175 + 48 * c
    plan = ((p, 22), (p + 22, 22), (p + 44, 6))
    want = dict(r)
    for a, n in plan:
        for i, v in enumerate(_read(s, 3, a, n)):
            want[(3, a + i)] = v
    hi, lo = struct.unpack(">HH", struct.pack(">f", new["ml"]))
    for a, v in ((2 + c, new["cycle"]), (10 + c, new["days"]), (19 + 2 * c, hi), (20 + 2 * c, lo),
                 (32 + c, new["times"]), (165 + 2 * c, new["start"] << 8),
                 (166 + 2 * c, new["end"] << 8 | 59)):
        want[(3, a)] = v
    want[(1, 28 + c)] = 1 if new["on"] else 0
    want[(1, 33)] = want[(1, 34)] = 1           # 저장 요청
    return _verdict(_commit(s, want, ((16, 2 + c, 9), (16, 19, 17), (6, 148 + c, 1), (16, 165 + 2 * c, 2))
                            + tuple((16, a, n) for a, n in plan) + ((15, 28 + c, 1), (15, 33, 2)), plan))


def _apply_plan(s, c, base, new):
    """채널 c 의 사용자 지정 계획을 바꾼다. 방식(자동/사용자 지정)은 그대로 둔다 — 전환은 _apply_mode."""
    r = _read_regs(s)
    _publish(r)
    now = state["data"]["ch"][c]
    if any(now[k] != base.get(k) for k in PLAN_KEYS):
        return False, CHANGED
    if now["cal"] and any(ml * now["cal"] / 10 >= 600000 for _, ml in new["plan"]):
        return False, "1회 투입이 10분을 넘으면 펌프가 중간에 멈춥니다 — 나눠서 넣으세요(쓰지 않았습니다)"
    p = 175 + 48 * c
    plan = ((p, 22), (p + 22, 22), (p + 44, 6))
    want = dict(r)
    for a, n in plan:
        for i, v in enumerate(_read(s, 3, a, n)):
            want[(3, a + i)] = v
    for i, (t, ml) in enumerate(new["plan"]):
        want[(3, p + i)], want[(3, p + 24 + i)] = t // 60 << 8 | t % 60, ml
    want[(3, 148 + c)] = len(new["plan"]) << 8 | r[(3, 148 + c)] & 0xFF
    want[(3, 2 + c)], want[(3, 10 + c)] = new["cycle"], new["days"]
    want[(1, 28 + c)] = 1 if new["on"] else 0
    want[(1, 33)] = want[(1, 34)] = 1
    return _verdict(_commit(s, want, ((16, 2 + c, 9), (16, 19, 17), (6, 148 + c, 1))
                            + tuple((16, a, n) for a, n in plan) + ((15, 28 + c, 1), (15, 33, 2)), plan))


def _apply_mode(s, base, auto):
    """운전 방식 — ★펌프 전체에 하나다(홀딩 148 하위 바이트). 상위 바이트는 1번 채널의 계획 개수라 지킨다."""
    r = _read_regs(s)
    _publish(r)
    for now, seen in zip(state["data"]["ch"], base):
        if not _same(now, seen) or now["plan"] != seen.get("plan"):
            return False, CHANGED                 # 사람이 본 '바뀐 뒤의 투입'과 달라진다
    if state["data"]["auto"] == auto:
        return False, "이미 그 방식입니다(쓰지 않았습니다)"
    if not auto and any(ch["on"] and ch["plan"] is None for ch in state["data"]["ch"]):
        return False, "켜진 채널의 계획을 읽을 수 없습니다 — 계획을 먼저 저장하세요(쓰지 않았습니다)"
    r[(3, 148)] = r[(3, 148)] & 0xFF00 | (0 if auto else 1)
    r[(1, 33)] = r[(1, 34)] = 1
    return _verdict(_commit(s, r, ((6, 148, 1), (15, 33, 2))))


def _apply_chem(s, base, new):
    r = _read_regs(s)
    _publish(r)
    if state["data"]["chem"] != base:
        return False, CHANGED
    for i, v in enumerate(new):
        r[(3, 106 + i)] = v
    r[(1, 33)] = r[(1, 34)] = 1
    return _verdict(_commit(s, r, ((16, 106, 4), (15, 33, 2))))


def _apply_bottle(s, c, ml):
    r = _read_regs(s)
    r[(3, 64 + c)] = r[(3, 70 + c)] = round(ml * 10)
    r[(1, 34)] = 1
    return _verdict(_commit(s, r, ((6, 64 + c, 1), (6, 70 + c, 1), (5, 34, 1)), also=((3, 70 + c),)))


def _apply_cal(s, c, cal, ml):
    r = _read_regs(s)
    _publish(r)
    slot = _slot(r, c)
    if slot != cal["slot"]:
        return False, "보정 운전 뒤에 펌프 속도 단계가 바뀌었습니다 — 다시 보정하세요(쓰지 않았습니다)"
    old, r[(3, slot)], r[(1, 34)] = r[(3, slot)], int(cal["secs"] * 10000 / ml), 1
    ok, msg = _verdict(_commit(s, r, ((6, slot, 1), (5, 34, 1))))
    if ok:
        state["cal"] = None
        msg = "보정값 %d → %d. " % (old, r[(3, slot)]) + msg
    return ok, msg


# ── 펌프 돌리기(수동 투입·보정 운전) ──

_stop = False                # 정지 요청 — 웹 스레드가 세우고 작업 스레드가 처리한다


def _ms():
    return time.ticks_ms() if hasattr(time, "ticks_ms") else int(time.monotonic() * 1000)


def _since(t0):
    return time.ticks_diff(time.ticks_ms(), t0) if hasattr(time, "ticks_diff") else _ms() - t0


def _halt():
    """네 채널을 모두 멈추고 멈춘 것을 되읽어 확인한다. 세 번까지 다시 접속한다."""
    for _ in range(3):
        try:
            s = _connect()
            _write(s, 15, 11, [0] * CHANNELS)
            _write(s, 16, 58, [0] * CHANNELS)
            if not any(_read(s, 1, 11, CHANNELS)):
                return True
        except PumpError:
            time.sleep(config.KAMOER_GAP_S)
    return False


def _halted(why):
    if _halt():
        return False, why + " — 정지를 확인했습니다"
    return False, why + " — ★정지를 확인하지 못했습니다. 펌프를 직접 보세요"


def _pump(s, c, ml, secs):
    """수동 투입(ml) 또는 보정 운전(secs). 끝날 때까지 지켜본다. 반환 (ok, 문구)."""
    r = _read_regs(s)
    _publish(r)
    slot = _slot(r, c)
    if slot is None or not r[(3, slot)]:
        return False, "펌프 속도 단계나 보정값을 알 수 없습니다 — 돌리지 않았습니다"
    if any(r[(1, a)] for a in range(10, 16)):
        return False, "펌프가 이미 돌고 있습니다 — 돌리지 않았습니다"
    eta = ml * r[(3, slot)] // 10 if ml else secs * 1000
    _write(s, 6, 58 + c, [ml or 0])
    if not ml:
        _write(s, 6, 374 + c, [eta])
    if _read(s, 3, 58 + c, 1)[0] != (ml or 0) or not ml and _read(s, 3, 374 + c, 1)[0] != eta:
        return False, "펌프가 투입량을 받지 않았습니다 — 돌리지 않았습니다"
    if _stop:
        return False, "시작하기 전에 취소했습니다 — 돌리지 않았습니다"
    try:
        _write(s, 5, 11 + c, [1])
    except PumpError as e:
        return _halted("시작 명령의 답을 받지 못해 정지를 보냈습니다(%s)" % e)
    t0 = _ms()
    state["run"] = {"ch": c, "ml": ml, "secs": secs, "eta": eta, "t0": t0}
    try:
        failed = _watch(s, c, eta, t0)
    except Exception as e:                      # 돌기 시작한 뒤에는 무슨 오류든 멈추고 끝낸다
        return _halted("지켜보다 오류가 나서 정지를 보냈습니다(%r)" % e)
    if failed:
        return failed
    if ml:
        return True, "%d mL 투입을 마쳤습니다" % ml
    state["cal"] = {"ch": c, "secs": secs, "slot": slot, "at": rwtime.stamp()}
    return True, "보정 운전 %d초를 마쳤습니다 — 받은 양을 재서 입력하세요" % secs


def _watch(s, c, eta, t0):
    """끝까지 돌았으면 None, 아니면 (False, 사유)."""
    while True:
        for _ in range(4):
            if _stop:
                return _halted("%d초 만에 멈췄습니다" % (_since(t0) // 1000))
            time.sleep(config.KAMOER_POLL_S / 4)
        try:
            if s is None:
                s = _connect()
            on = _read(s, 1, 11 + c, 1)[0]
        except PumpError:
            s = None
            if _since(t0) > eta + 1000 * config.KAMOER_RUN_GRACE_S:
                return False, "시작한 뒤 연결이 끊겨 끝을 확인하지 못했습니다 — 펌프는 정한 양에서 스스로 멈춥니다"
            continue
        if not on:
            break
        if _since(t0) > eta + 1000 * config.KAMOER_RUN_GRACE_S:
            return _halted("예정 시간이 지나도 돌고 있어 정지를 보냈습니다")
    if _since(t0) < eta - 500:
        return False, "예정보다 일찍 멈췄습니다(%d초) — 펌프나 앱에서 멈춘 것으로 보입니다" % (_since(t0) // 1000)
    return None


# ── 작업 스레드 ──

def _run(kind, c, fn, args):
    global _wrote
    _wrote = False
    try:
        if kind == "stop":
            _done(None, *_stopped())
            _publish(_read_regs(_connect()))
            return
        s = _connect()
        if fn is None:
            _publish(_read_regs(s))
        else:
            _done(c, *fn(s, *args))
            if kind == "run":                   # 끝난 뒤의 상태를 보인다
                _publish(_read_regs(_connect()))
    except Exception as e:
        msg = str(e) if isinstance(e, PumpError) else "통신 오류 %r" % e
        state["error"] = msg
        if fn is None:
            log("[카모어] 조회 실패 — " + msg)
        elif state["result"]:
            pass                               # 일은 끝났고 마지막 조회만 실패했다
        elif not _wrote:
            _done(c, False, msg + (" — 돌리지 않았습니다" if kind == "run" else " — 펌프에 쓰지 않았습니다"))
        else:
            # 어디까지 썼는지 모른다. 다시 쓰지 않고, 보이는 값도 낡은 것이므로 새로 읽는다.
            reread = False
            try:
                _publish(_read_regs(_connect()))
                reread = True
            except Exception:
                state["error"] = msg
            _done(c, False, msg + " — 저장이 끝났는지 알 수 없습니다. "
                  + ("아래는 방금 다시 읽은 값입니다" if reread else "다시 읽지도 못했습니다. 펌프 화면을 확인하세요"))
    finally:
        if _stop and kind not in ("run", "stop"):       # 조회·저장 중에 누른 정지
            _done(None, *_stopped())
        _close()
        state["run"] = None
        state["busy"] = None


def _stopped():
    ok = _halt()
    return ok, "네 채널이 모두 멈춘 것을 확인했습니다" if ok else "★정지를 확인하지 못했습니다. 펌프를 직접 보세요"


def _done(c, ok, msg):
    state["result"] = {"ch": c, "ok": ok, "msg": msg, "at": rwtime.stamp()}
    log("[카모어] %s %s — %s" % ("채널 %d" % (c + 1) if c is not None else "공통", "성공" if ok else "실패", msg))


def _begin(kind, c=None, fn=None, *args):
    global _stop
    with _lock:
        if state["busy"]:
            return False
        state["busy"], _stop = kind, False
        if fn is not None:
            state["result"] = None              # 앞선 저장의 결과가 이번 것으로 보이지 않게
    prev = None
    try:
        try:
            prev = _thread.stack_size(12 * 1024)    # 호출이 깊다 — 기기의 기본 스택은 빠듯하다
        except (ValueError, AttributeError):        # PC 의 최소값(32K)보다 작다
            pass
        try:
            _thread.start_new_thread(_run, (kind, c, fn, args))
        finally:
            if prev is not None:
                _thread.stack_size(prev)            # 다른 스레드에는 영향을 주지 않는다
    except Exception as e:                      # 스레드를 못 만들면 '통신 중'에 갇히지 않게 푼다
        state["busy"] = None
        state["error"] = "작업을 시작하지 못했습니다 %r" % e
        return False
    return True


def refresh():
    if _begin("read"):
        return True, "읽는 중"
    return bool(state["busy"]), "이미 통신 중입니다" if state["busy"] else state["error"]


def set_channel(body):
    """{"ch":0~3, "base":화면이 본 값, "new":바꿀 값} — 검증하고 작업을 띄운다."""
    c, base = body.get("ch"), body.get("base")
    if not _int(c, 0, CHANNELS - 1) or not isinstance(base, dict):
        return False, "채널 또는 기준 값이 없습니다"
    new, msg = check(body.get("new"))
    if new is None:
        return False, msg
    if _same(new, base):
        return False, "바뀐 값이 없습니다"
    log("[카모어] 채널 %d 설정 요청 — %s" % (
        c + 1, ", ".join("%s %s→%s" % (k, base.get(k), new[k]) for k in KEYS if base.get(k) != new[k])))
    return _go("set", c, _apply, c, base, new)


def set_plan(body):
    """{"ch", "base", "new"} — new = {on, cycle, days, plan:[[분, mL], …]}."""
    c, base = body.get("ch"), body.get("base")
    if not _int(c, 0, CHANNELS - 1) or not isinstance(base, dict):
        return False, "채널 또는 기준 값이 없습니다"
    new, msg = check_plan(body.get("new"))
    if new is None:
        return False, msg
    if all(new[k] == base.get(k) for k in PLAN_KEYS):
        return False, "바뀐 값이 없습니다"
    log("[카모어] 채널 %d 사용자 지정 계획 요청 — %s, 주기 %d, %s" % (
        c + 1, "켜짐" if new["on"] else "꺼짐", new["cycle"],
        " ".join("%02d:%02d=%dmL" % (t // 60, t % 60, ml) for t, ml in new["plan"]) or "계획 없음"))
    return _go("set", c, _apply_plan, c, base, new)


def set_mode(body):
    """{"auto": 참/거짓, "base": 화면이 본 채널 넷} — 네 채널의 방식이 한꺼번에 바뀐다."""
    auto, base = body.get("auto"), body.get("base")
    if not isinstance(auto, bool) or not isinstance(base, list) or len(base) != CHANNELS or any(
            not isinstance(b, dict) for b in base):
        return False, "방식 또는 기준 값이 없습니다"
    log("[카모어] 도징 방식 요청 — " + ("자동" if auto else "사용자 지정"))
    return _go("set", None, _apply_mode, base, auto)


def _go(kind, c, fn, *args):
    if _begin(kind, c, fn, *args):
        return True, "시작했습니다"
    return False, "펌프와 통신 중입니다 — 끝난 뒤 다시 하세요"


def _num(v, lo, hi):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def set_chem(body):
    """화학 간섭 방지 시간(분) 넷 — 채널 n 은 매시 (1~n 번의 합)분에 투입한다."""
    base, new = body.get("base"), body.get("new")
    if not isinstance(new, list) or len(new) != CHANNELS or any(not _int(v, 0, 55) for v in new):
        return False, "간섭 방지 시간은 0~55분"
    if sum(new) > 55:
        return False, "네 채널의 합이 55분을 넘을 수 없습니다"
    if new == base:
        return False, "바뀐 값이 없습니다"
    log("[카모어] 화학 간섭 방지 시간 요청 — %s → %s" % (base, new))
    return _go("set", None, _apply_chem, base, new)


def set_bottle(body):
    c, ml = body.get("ch"), body.get("ml")
    if not _int(c, 0, CHANNELS - 1) or not _num(ml, 1, 6553.5):
        return False, "통 용량은 1~6553.5 mL"
    log("[카모어] 채널 %d 통 채움 — %s mL" % (c + 1, ml))
    return _go("set", c, _apply_bottle, c, ml)


def dose(body):
    c, ml = body.get("ch"), body.get("ml")
    if not _int(c, 0, CHANNELS - 1) or not _int(ml, 1, config.KAMOER_DOSE_MAX_ML):
        return False, "수동 투입은 1~%d mL, 1 mL 단위" % config.KAMOER_DOSE_MAX_ML
    log("[카모어] 채널 %d 수동 투입 요청 — %d mL" % (c + 1, ml))
    return _go("run", c, _pump, c, ml, None)


def cal_run(body):
    c, secs = body.get("ch"), body.get("secs")
    if not _int(c, 0, CHANNELS - 1) or not _int(secs, 1, 60):
        return False, "보정 시간은 1~60초"
    log("[카모어] 채널 %d 보정 운전 요청 — %d초" % (c + 1, secs))
    ok, msg = _go("run", c, _pump, c, None, secs)
    if ok:
        state["cal"] = None
    return ok, msg


def cal_save(body):
    c, ml, cal = body.get("ch"), body.get("ml"), state["cal"]
    if cal is None or c != cal["ch"]:
        return False, "먼저 보정 운전을 끝까지 하세요"
    if not _num(ml, 0.1, 1000) or not (1000 <= cal["secs"] * 10000 / ml <= 65535):
        return False, "%d초 동안 나올 수 있는 양이 아닙니다 — 다시 재세요" % cal["secs"]
    log("[카모어] 채널 %d 보정 요청 — %d초에 %s mL" % (c + 1, cal["secs"], ml))
    return _go("set", c, _apply_cal, c, cal, ml)


def stop(body=None):
    """언제든 받는다. 다른 통신 중이면 그 작업 스레드가 이어서 멈춘다."""
    global _stop
    log("[카모어] 정지 요청")
    while not _begin("stop", None, _stopped):
        if not state["busy"]:
            return False, "정지 작업을 시작하지 못했습니다 — 펌프를 직접 멈추세요"
        _stop = True
        if state["busy"]:                       # 아직 도는 작업이 이 표시를 본다
            break
    return True, "멈추는 중"


def status():
    out, run = dict(state), state["run"]
    if run:
        out["run"] = {k: run[k] for k in ("ch", "ml", "secs", "eta")}
        out["run"]["ms"] = _since(run["t0"])
    out["settings"] = settings()
    out["now"] = rwtime.stamp()
    return out


def api(method, path, body):
    """/api/kamoer* — 기기(webserver)와 개발 서버(devserver)가 같이 쓴다. 모르는 경로면 None."""
    if path == "/api/kamoer" and method == "GET":
        return status()
    if method != "POST" or not isinstance(body, dict):
        return None
    fn = {"/api/kamoer/refresh": lambda b: refresh(), "/api/kamoer/set": set_channel,
          "/api/kamoer/plan": set_plan, "/api/kamoer/mode": set_mode,
          "/api/kamoer/config": save_settings,
          "/api/kamoer/chem": set_chem, "/api/kamoer/bottle": set_bottle, "/api/kamoer/dose": dose,
          "/api/kamoer/calrun": cal_run, "/api/kamoer/calsave": cal_save, "/api/kamoer/stop": stop}.get(path)
    if fn is None:
        return None
    ok, msg = fn(body)
    return {"ok": ok, "msg": msg}
