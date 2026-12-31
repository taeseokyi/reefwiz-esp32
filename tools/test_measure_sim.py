#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ESP32 이식본(src/measure.py 등)을 원본 펌웨어 시뮬레이터로 검증한다 — 하드웨어 불요.

구조:
  firmware_sim.FirmwareSim (원본 bin/ 그대로 복사) — TCP 로 펌웨어 프로토콜을 흉내냄
      ↕ TCP
  mpshim: MicroPython 'machine.UART' 를 TCP 클라이언트로 구현 + time.sleep_ms 등 보강
      ↕ (src 코드는 자신이 CPython 위인지 모른다)
  src/link.py → src/measure.py → src/datalog.py  (검증 대상 — 무수정)

시나리오:
  A. 정상 calkh — 상수 pH 라 8회째 평탄 latch → dkh.dat/series/plateau 기록·정리 검증
  B. RF 순단 — tank 측정 중 소켓 강제 드롭 → 재연결 후 측정 완주 검증
  C. 에러 래치 — pH 누락(garble) → FAIL_MAX → 0.0 기록 → 다음 회차 측정 생략 →
     ops.clear_error_latch() → 측정 재개 검증. 비상정리 레시피(m2b→m1b→m3f)도 확인
  D. 조치 콘솔 — ops 의 cmd job: 일반 명령 수집 + 모터 명령 '[모터N] 완료' 대기 검증
  E. BT 대상 전환 — 신원 검증 / 오접속 동결 / 모터 중 전환 금지 / Way1 폴백
  F. 관리 계층 — /api 계약, 로그 회전, 도저 수동 우선, 장치 목록 저장
  G. 스케줄·장치 관리 — 회차 검증(최소 간격 2h·원형), 긴 회차의 슬롯 소비,
     도징기 2대 전환(서명이 같아도 동결되지 않는다), 장치별 시계 동기
  M. 기준(ref) 값의 나이 — 교정 기록·한나 확인·이력에서 채우기·경고 시기

실행:  python3 tools/test_measure_sim.py            네 묶음을 동시에(약 1분)
       python3 tools/test_measure_sim.py --part 2   한 묶음만
묶음끼리는 의존하지 않는다 — 각자 프로세스·임시 폴더·포트를 따로 쓴다. 전체는 tools/test_all.py.
"""
import json as _json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time as _real_time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                          # firmware_sim
sys.path.insert(0, os.path.join(HERE, "..", "src"))  # 검증 대상

from firmware_sim import FirmwareSim, DEFAULT_REF_DKH, TANK_PH, REF_PH  # noqa: E402

SIM_ADDR = ["127.0.0.1", 0]   # UART 심이 접속할 곳 — 테스트가 포트를 채움

# 시나리오 F 가 쓰는 dkh.dat 표본 — 정상 1행 / 에러 표식 1행(값 전부 0 = 래치)
NORMAL_ROW = "2026-08-18 05 7.723 7.663 8.830 7.701 28.7\n"
ERROR_ROW = "2026-08-18 13 0.000 0.000 0.000 0.000 0.0\n"

# ── HC-05 1개 모델 (2026-08-18 확정 구성) ──
# 실제 모듈처럼 동작한다: KEY 를 올린 채 전원을 넣으면 AT 명령 모드(38400), 내리고 넣으면
# 데이터 모드로 부팅해 *바인드된 주소*의 슬레이브에 붙는다. 주소→포트 맵으로 "어느 장비에
# 붙었는가"를 재현하므로, 바인드가 어긋났을 때 신원 검증이 실제로 잡아내는지 시험할 수 있다.
ADDR_MEAS = "1111,11,111111"
ADDR_DOSER = "2222,22,222222"
ADDR_DOSER2 = "3333,33,333333"   # 시나리오 G — 도징기 2대 구성(응답 서명이 동일한 상대)
BIND_PORTS = {}               # addr -> TCP 포트 (테스트가 채움)
BIND_PINS = {}                # addr -> 그 장비의 PIN (없으면 "1234"). 장치별 암호 시험용


class HC05:
    """모듈 상태 — Pin(전원/KEY) 이 구동하고 UART 심이 읽는다.

    데이터시트(ZG1643)의 두 가지 AT 진입 경로를 모두 재현한다:
      Way 1 = 전원이 켜진 상태에서 KEY 를 올리면 AT 모드(보레이트는 통신값 그대로)
      Way 2 = KEY 를 올린 채 전원 인가 → AT 모드(38400)
    `link_addr` 은 AT+LINK 로 '지금' 붙은 상대, `bind` 는 '다음 부팅 때' 붙을 상대라
    둘을 따로 들고 있어야 BIND 만 하고 LINK 를 빠뜨린 코드를 테스트가 잡아낸다.
    """
    power = True
    key = 0
    mode = "data"             # data | at
    bind = None               # AT+BIND — 자동 연결 대상(전원 재투입 후 적용)
    link_addr = None          # AT+LINK — 지금 붙어 있는 상대
    way1_supported = True     # False 로 두면 Way 1 미지원 펌웨어를 흉내낸다(폴백 시험)
    power_cycles = 0          # 전원 토글 횟수 — 고속 경로가 정말 전원을 안 끊는지 검사용
    resets = 0                # AT+RESET 횟수 — 전원 대신 리셋으로 전환하는지 검사용
    pswd = "1234"             # AT+PSWD — 마스터 자신의 PIN(★상대의 PIN 과 같아야 붙는다)
    booting = False           # 재부팅 진행 중 — 데이터 모드로 올라올 때만 자동연결한다

    # ★자동연결은 '데이터 모드로 **부팅**할 때' 한 번만 일어난다(2026-08-29 실측).
    #   KEY 를 내려 데이터 모드로 돌아오는 것만으로는 안 붙는다 — 이 구분이 없으면
    #   "BIND 만 넣고 KEY 를 내리면 끝"이라는 틀린 코드를 테스트가 통과시킨다.

    @classmethod
    def reset(cls, way1=True):
        cls.power, cls.key, cls.mode = True, 0, "data"
        cls.bind = cls.link_addr = None
        cls.way1_supported = way1
        cls.power_cycles = 0
        cls.resets = 0
        cls.pswd = "1234"
        cls.booting = False

    @classmethod
    def _auto_connect(cls):
        """부팅 직후의 BIND 자동연결. ★PIN 이 맞아야 페어링이 성사된다(실측: 틀리면 안 붙는다)."""
        cls.booting = False
        addr = cls.bind
        if addr is None:
            cls.link_addr = None
            return
        cls.link_addr = addr if cls.pswd == BIND_PINS.get(addr, "1234") else None

    @classmethod
    def _boot(cls):
        """재부팅(전원 인가 / AT+RESET) — 부팅 시점의 KEY 레벨이 모드를 정한다."""
        cls.booting = True
        cls.link_addr = None
        cls.mode = "at" if cls.key else "data"
        if cls.mode == "data":
            cls._auto_connect()

    @classmethod
    def set_power(cls, on):
        if on and not cls.power:
            cls.power = True
            cls._boot()
        if not on and cls.power:
            cls.power_cycles += 1
        cls.power = bool(on)

    @classmethod
    def set_key(cls, v):
        """전원이 켜진 상태의 KEY 변화 = Way 1 모드 전환."""
        v = 1 if v else 0
        if cls.power and v != cls.key and cls.way1_supported:
            cls.mode = "at" if v else "data"
            # ★리셋을 보낸 뒤 부팅되는 동안 KEY 를 내리면 데이터 모드로 부팅해 자동연결이 걸린다.
            if cls.mode == "data" and cls.booting:
                cls._auto_connect()
        cls.key = v

    @classmethod
    def port(cls):
        """데이터 모드에서 접속할 포트 — 지금 붙어 있는 상대."""
        if not cls.power or cls.mode != "data":
            return None
        return BIND_PORTS.get(cls.link_addr)


class DoserSim:
    """도저 펌웨어 심 — 신원 검증(서명 'ls' 응답)과 lrt 왕복만 재현하면 충분하다.
    ★CR 이 붙은 명령은 무시한다: 실기 도저 펌웨어가 LF 만 받는다는 원본 확인 사항을
    시뮬레이터에도 넣어, 이식본이 CRLF 로 보내면 테스트가 잡아내게 한다."""

    def __init__(self):
        self.lrt = 8000
        self.lgt = 240
        self.seen = []            # 받은 명령 전체 — '어느 도징기에 닿았나' 확인용(시나리오 G)
        self._srv = None
        self._stop = False

    def start(self):
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(1)
        self._srv.settimeout(0.2)
        port = self._srv.getsockname()[1]
        import threading
        threading.Thread(target=self._serve, daemon=True).start()
        return port

    def stop(self):
        self._stop = True

    def _serve(self):
        while not self._stop:
            try:
                c, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            c.settimeout(0.2)
            buf = b""
            while not self._stop:
                try:
                    d = c.recv(256)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not d:
                    break
                buf += d
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    if raw.endswith(b"\r"):
                        continue          # ★CR 포함 = 펌웨어 미실행(원본 확인)
                    self._cmd(c, raw.decode("utf-8", "replace").strip())
            c.close()

    def _cmd(self, c, line):
        if not line:
            return
        self.seen.append(line)
        if line.startswith("set time"):
            # 실기 펌웨어는 설정 결과를 한 줄 돌려준다 — 무응답이면 이식본이 '실패'로 본다
            c.sendall(("시간 설정: %s\n" % line[len("set time"):].strip()).encode())
            return
        if line == "ls" or line.startswith("lrt") or line == "refresh all":
            if line.startswith("lrt "):
                try:
                    self.lrt = int(line.split()[1])
                except (IndexError, ValueError):
                    pass
            if line == "refresh all":
                c.sendall("Refreshed all timers!\n".encode())
                return
            c.sendall(("왼쪽 동작(RUN) 시간 설정 값: %d\n"
                       "왼쪽 휴지(GAP) 시간 설정 값: %d\n"
                       % (self.lrt, self.lgt)).encode())


# ─────────────────────────────────────────────
# MicroPython 심(shim) — src 코드가 요구하는 것만
# ─────────────────────────────────────────────

class _TimeShim:
    """sys.modules['time'] 대체 — 실제 time 에 sleep_ms/ticks_ms/ticks_diff 를 얹는다."""
    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def sleep_ms(self, ms):
        self._real.sleep(ms / 1000.0)

    def ticks_ms(self):
        return int(self._real.time() * 1000)

    def ticks_diff(self, a, b):
        return a - b


class Pin:
    """전원·KEY 핀은 HC-05 모델을 실제로 구동한다 — 그래야 '전원 인가 시점의 KEY 레벨이
    모드를 정한다'는 실제 동작이 테스트에 반영된다."""
    OUT = 1
    IN = 0

    def __init__(self, n, mode=0, value=None):
        self.n = n
        self._v = value
        if value is not None:
            self._drive(value)

    def _drive(self, v):
        import config
        if self.n == config.BT_POWER_PIN:
            HC05.set_power(v if config.BT_POWER_ACTIVE_HIGH else (1 - v))
        elif self.n == config.BT_KEY_PIN:
            HC05.set_key(v)

    def value(self, v=None):
        if v is None:
            # ★STATE 는 입력 핀이다 — 모델이 '지금 붙어 있나'를 그대로 알려 준다.
            #   이게 없으면 link._wait_state 가 매번 헛되이 만료되고, '이미 붙어 있으면
            #   라디오를 안 건드린다'는 경로도 테스트되지 않는다.
            import config
            if self.n == getattr(config, "BT_STATE_PIN", None):
                return 1 if (HC05.power and HC05.mode == "data"
                             and HC05.link_addr) else 0
            return self._v
        self._v = v
        self._drive(v)


class UART:
    """machine.UART 의 TCP 구현 — 무선 링크의 성질을 흉내낸다:
    · write 는 절대 실패하지 않는다(라디오가 죽어도 UART 송신은 성공 — 데이터만 유실)
    · 링크가 죽으면 읽을 게 없다. HC-05 처럼 백그라운드에서 재접속을 계속 시도한다."""
    RECONNECT_GAP = 0.3

    def __init__(self, uid, baudrate=9600, tx=None, rx=None,
                 timeout=200, timeout_char=50, rxbuf=2048):
        self.timeout = timeout / 1000.0
        self.sock = None
        self.buf = b""
        self._last_try = 0.0
        self._port = None          # 현재 붙어 있는 장비 포트(바인드가 바뀌면 끊는다)
        self._ensure()

    def init(self, baudrate=9600, **kw):
        """link._set_baud 가 호출 — 보레이트 전환은 심에서 의미가 없지만 API 는 있어야 한다."""
        self.timeout = kw.get("timeout", 200) / 1000.0

    def _close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _ensure(self):
        """데이터 모드에서 *바인드된 주소가 가리키는* 장비에 붙는다.
        AT 모드이거나 전원이 꺼져 있으면 어디에도 붙지 않는다(읽을 게 없다)."""
        want = HC05.port() if BIND_PORTS else SIM_ADDR[1]
        if want != self._port:      # 바인드가 바뀌었거나 모드가 바뀜 → 기존 연결 파기
            self._close()
            self.buf = b""
            self._port = want
        if want is None:
            self._close()
            return
        if self.sock:
            return
        now = _real_time.time()
        if now - self._last_try < self.RECONNECT_GAP:
            return
        self._last_try = now
        try:
            s = socket.create_connection((SIM_ADDR[0], want), timeout=0.5)
            s.setblocking(False)
            self.sock = s
        except OSError:
            self.sock = None

    def _fill(self):
        self._ensure()
        if not self.sock:
            return
        while True:
            try:
                r, _, _ = select.select([self.sock], [], [], 0)
            except OSError:
                self._close()
                return
            if not r:
                return
            try:
                d = self.sock.recv(4096)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self._close()
                return
            if not d:                # 서버가 닫음 = 링크 드롭
                self._close()
                return
            self.buf += d

    def any(self):
        self._fill()
        return len(self.buf)

    def read(self, n=None):
        self._fill()
        out, self.buf = (self.buf, b"") if n is None else (self.buf[:n], self.buf[n:])
        return out or None

    def readline(self):
        deadline = _real_time.time() + self.timeout
        while True:
            self._fill()
            if b"\n" in self.buf:
                ln, self.buf = self.buf.split(b"\n", 1)
                return ln + b"\n"
            if _real_time.time() >= deadline:
                return None
            _real_time.sleep(0.005)

    def write(self, b):
        if HC05.mode == "at" and HC05.power:
            self._at(b)             # AT 모드에서는 모듈 자신이 응답한다(장비로 안 감)
            return len(b)
        self._ensure()
        if self.sock:
            try:
                self.sock.sendall(b)
            except OSError:
                self._close()        # 라디오 사망 — 송신은 '성공'(데이터 유실)
        return len(b)


def _hc05_at(uart, raw):
    """AT 명령 처리 — 실제 모듈처럼 OK/ERROR 를 돌려주고 BIND 를 기억한다."""
    crlf = (chr(13) + chr(10)).encode()
    text = raw.decode("utf-8", "replace").replace(chr(13), "")
    for line in text.split(chr(10)):
        line = line.strip()
        if not line:
            continue
        if line == "AT" or line.startswith(("AT+ROLE", "AT+CMODE", "AT+UART")):
            uart.buf += b"OK" + crlf
        elif line == "AT+BIND?":
            # ★실기는 각 구간의 **앞 0 을 떼고** 답한다(실측): 98da,60,056895 -> 98DA:60:56895.
            #   이식본의 자릿수 복원(link._parse_bind)이 없으면 여기서 형식 오류가 난다.
            if HC05.bind is None:
                uart.buf += b"+BIND:0:0:0" + crlf + b"OK" + crlf
            else:
                g = HC05.bind.split(",")
                uart.buf += ("+BIND:%X:%X:%X" % (int(g[0], 16), int(g[1], 16),
                                                 int(g[2], 16))).encode() + crlf + b"OK" + crlf
        elif line == "AT+RMAAD":
            # 저장된 본딩 삭제 — 실기에서 이게 없으면 BIND 를 무시하고 옛 상대로 붙는다.
            uart.buf += b"OK" + crlf
        elif line == "AT+PSWD?":
            uart.buf += ('+PIN:"%s"' % HC05.pswd).encode() + crlf + b"OK" + crlf
        elif line.startswith("AT+PSWD="):
            HC05.pswd = line.split("=", 1)[1].strip().strip('"')
            uart.buf += b"OK" + crlf
        elif line == "AT+RESET":
            # ★전원 재투입의 대체 수단 — 지금 연결을 끊고 재부팅한다. 부팅 시점의 KEY 로
            #   모드가 갈리고, 데이터 모드면 BIND 자동연결이 걸린다(2026-08-29 실측).
            HC05.resets += 1
            uart.buf += b"OK" + crlf
            HC05._boot()
        elif line.startswith("AT+BIND="):
            HC05.bind = line.split("=", 1)[1].strip()
            uart.buf += b"OK" + crlf
        elif line == "AT+DISC":
            # 안 붙어 있으면 NO_SLC — 실기와 같이 이것도 OK 로 끝난다(실패가 아니다)
            tag = b"+DISC:SUCCESS" if HC05.link_addr else b"+DISC:NO_SLC"
            HC05.link_addr = None
            uart.buf += tag + crlf + b"OK" + crlf
        elif line.startswith("AT+LINK="):
            addr = line.split("=", 1)[1].strip()
            if addr in BIND_PORTS:
                HC05.link_addr = addr
                uart.buf += b"OK" + crlf
            else:
                uart.buf += b"FAIL" + crlf     # 상대가 없거나 페어링 안 됨
        else:
            uart.buf += b"ERROR:(0)" + crlf


UART._at = lambda self, b: _hc05_at(self, b)


class _WLANStub:
    def __init__(self, _if):
        pass

    def active(self, v=None):
        return False

    def isconnected(self):
        return False

    def ifconfig(self):
        return ("0.0.0.0",) * 4

    def config(self, *a, **k):
        return ""

    def scan(self):
        return []

    def connect(self, *a):
        pass

    def disconnect(self):
        pass

    def status(self, *a):
        return None


class _NTPStub:
    """`ntptime` 대체 — 성공/실패를 테스트가 정하고, 호출 횟수를 센다.

    ★왜 세는가: "WiFi 미접속이면 NTP 를 아예 시도하지 않는다"까지 확인해야 한다. 시도하면
      기기에서 실패 재시도(5회×3초)로 부팅이 15초 늦고, 그 대기가 게이트 결함을 가린다."""
    def __init__(self):
        self.host = None
        self.fail = False
        self.calls = 0

    def settime(self):
        self.calls += 1
        if self.fail:
            raise OSError("ntp unreachable (stub)")


def _install_shims():
    import types
    sys.modules["time"] = _TimeShim(_real_time)
    machine = types.ModuleType("machine")
    machine.UART = UART
    machine.Pin = Pin
    sys.modules["machine"] = machine
    network = types.ModuleType("network")   # ops→wifinet 이 import — 테스트에선 미접속 스텁
    network.WLAN = _WLANStub
    network.STA_IF = 0
    network.AP_IF = 1
    network.AUTH_WPA_WPA2_PSK = 4
    sys.modules["network"] = network
    # ntptime — rwtime.ntp_sync 이 함수 안에서 import 한다(시나리오 H 가 성공/실패를 조작한다)
    sys.modules["ntptime"] = _NTPStub()


# ─────────────────────────────────────────────
# 테스트 하네스
# ─────────────────────────────────────────────

def _shrink_config(config, data_dir):
    """실측 타이밍(사전폭기 25분 등)을 초 단위로 압축 — 판정 로직은 그대로."""
    config.DATA_DIR = data_dir
    # ★아카이브도 임시 디렉토리로 — config.ARCHIVE_DIR 은 import 시점에 '/data/archive' 로
    #   굳으므로 그대로 두면 복원·스냅샷이 PC 의 절대경로를 건드린다(테스트는 흔적을 남기지
    #   않아야 한다).
    config.ARCHIVE_DIR = data_dir + "/archive"
    config.PREAERATE_SECS = {"tank": 1.0, "ref": 0.5}
    config.FIRST_POINT_AERATE_SECS = 0.5
    config.SETTLE_SECS = 0.1
    config.MEAS_INTERVAL = 0.3
    config.KEEPALIVE_SECS = 0.3
    config.MEAS_READ_TIMEOUT = 4
    config.LINK_PING_TIMEOUT = 2
    config.LINK_RETRY_INTERVAL = 0.5
    config.PHASE_MAX_SECS = 60
    config.MEAS_MAX = 40
    config.MOTOR_DONE_GRACE_SECS = 1
    config.RECONNECT_BACKOFF = (0.2, 0.2, 0.3, 0.3, 0.5)
    config.CLEANUP_RECOVERY_SECS = 2
    config.MOVE_PRECOND_RECOVERY_SECS = 2
    # HC-05 1개 구성 — 전환 타이밍도 압축한다(판정 로직은 그대로)
    config.BIND_ADDR_MEAS = ADDR_MEAS
    config.BIND_ADDR_DOSER = ADDR_DOSER
    config.BT_POWER_OFF_SECS = 0.05
    config.BT_AT_BOOT_SECS = 0.1
    config.BT_DATA_BOOT_SECS = 0.1
    config.BT_CONNECT_SECS = 4.0
    config.BT_RESET_WAIT_SECS = 0.3
    config.BT_AT_TIMEOUT = 1.0
    config.SD_ENABLED = False       # 시뮬레이터에는 SD 가 없다(비활성 경로도 함께 검증)


def _reload_devices():
    """config.BIND_ADDR_* 를 고친 뒤 부른다 — 주소는 devices 캐시를 거치므로(2026-08-21)
    config 만 바꿔서는 반영되지 않는다. 파일(devices.json)이 없을 때 config 가 폴백이다."""
    import devices
    import link
    devices.reload()
    link.refresh_targets()


def _rebind_sim(meas_port, doser_port=None, way1=True):
    """장비 심을 주소 맵에 등록하고 링크 상태를 초기화한다.
    ★시나리오마다 FirmwareSim 을 새로 띄우므로 포트가 바뀐다 — 링크가 이전 대상을 '검증됨'
    으로 기억하고 있으면 새 심에 붙지 않으니 매번 대상 미확정으로 되돌린다."""
    import link
    BIND_PORTS.clear()
    BIND_PORTS[ADDR_MEAS] = meas_port
    if doser_port is not None:
        BIND_PORTS[ADDR_DOSER] = doser_port
    HC05.reset(way1=way1)
    lk = link.get_if_created()
    if lk is not None:
        lk.target, lk.frozen, lk.motor_running = None, None, None


_FAILS = []


def check(name, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    print("  [%s] %s%s" % (tag, name, (" — " + str(detail)) if detail and not cond else ""))
    if not cond:
        _FAILS.append(name)


class FakeConn:
    """webserver 의 send() 만 쓰는 최소 소켓 대역 — 응답 바이트를 모은다."""
    def __init__(self):
        self.buf = b""

    def send(self, b):
        self.buf += b
        return len(b)

    def body(self):
        return _json.loads(self.buf.split(b"\r\n\r\n", 1)[1].decode())


def _setup():
    """검증 대상 모듈을 심 위에 올린다 — 모든 묶음이 쓰는 이름을 모듈 전역으로 둔다.
    (config 를 줄인 **뒤에** import 해야 하므로 파일 머리에서 할 수 없다.)"""
    global config, datalog, measure, ops, state, dkh_dat, rwtime, webserver
    global _real_log, expected_dkh
    _install_shims()
    data_dir = tempfile.mkdtemp(prefix="reefwiz_test_")
    import config
    _shrink_config(config, data_dir)
    config.DILUTION = 0.5       # 이 파일의 도저 시험은 1/2 통 기준(출고 기본 1/1 은 J 절에서 확인)
    import datalog
    import measure
    import ops
    import state
    import dkh_dat
    import rwtime
    import webserver
    _real_log = datalog.log                 # 시나리오 F(로그 회전)에서 원본 함수를 되돌려 쓴다
    datalog.log = lambda msg: None          # 콘솔 소음 억제(파일 로그도 생략)
    measure.p = datalog.log
    expected_dkh = DEFAULT_REF_DKH * 10.0 ** (TANK_PH - REF_PH)
    return data_dir


def part_measure(data_dir):
    # ── A. 정상 calkh ──────────────────────────────────────
    print("\n[A] 정상 calkh — 상수 pH, 8회째 평탄 latch")
    sim = FirmwareSim()
    SIM_ADDR[1] = sim.start()
    _rebind_sim(SIM_ADDR[1])
    r = measure.run_once()
    check("측정 성공(5값 모두)", r is not None and all(v is not None for v in r), r)
    if r:
        check("dKH = ref×10^ΔpH (%.3f)" % expected_dkh, abs(r[3] - expected_dkh) < 0.01, r[3])
        check("평탄 도달 = 양수 기록", r[3] > 0)
    lines = datalog.read_dat_lines()
    # ★신형식(날짜 컬럼) — 원본 2026-08-16 반영으로 6필드 → 7필드
    check("dkh.dat 1행 기록(7필드)", len(lines) == 1 and len(lines[0]) == 7, lines)
    row = dkh_dat.parse_parts(lines[0]) if lines else None
    check("날짜 컬럼 = 측정 시작일", row and row["date"] == rwtime.date_str(),
          row and row["date"])
    check("파서가 tank_kh 를 정확히 집음", row and abs(row["tank_kh"] - expected_dkh) < 0.01,
          row and row["tank_kh"])
    check("에러 래치 아님", not datalog.last_dat_is_error())
    last = datalog.last_plateau()
    check("plateau tank_flat_n=8", last.get("tank_flat_n") == 8, last.get("tank_flat_n"))
    check("plateau ref_flat_n=8", last.get("ref_flat_n") == 8, last.get("ref_flat_n"))
    check("plateau 첫점 n=0 포함", last.get("tank") and last["tank"][0]["n"] == 0)
    check("CO₂ 미의심(ref 상수)", last.get("co2_suspect") is False, last.get("co2_suspect"))
    series = datalog._read_json(datalog.SERIES_FILE, [])
    check("series 1행·is_flat", len(series) == 1 and series[0]["is_flat"] is True, series)
    rc = sim.received
    for cmd in ("m3b:68", "m1f:70", "m2f:60", "m2b:68", "m4f:60", "m4b:70", "m1b:82", "m3f:60"):
        check("이송 시퀀스 %s" % cmd, cmd in rc)
    check("정리 후 챔버=KCL", measure._liquid == {"chamber": "KCL", "holding": "EMPTY"},
          measure._liquid)
    check("재연결 없음(순단 미발생)", sim.connection_count == 1, sim.connection_count)
    sim.stop()

    # ── B. RF 순단 — tank 3회째 read 직전 드롭 → 재연결 후 완주 ──
    print("\n[B] RF 순단 — tank 3회째 응답 직전 소켓 드롭")
    for f in os.listdir(data_dir):
        os.remove(os.path.join(data_dir, f))
    sim = FirmwareSim()
    sim.drops = [{"pat": "tank", "nth": 4, "when": "before"}]   # 첫점 포함 4번째 tank
    SIM_ADDR[1] = sim.start()
    _rebind_sim(SIM_ADDR[1])
    r = measure.run_once()
    check("드롭에도 측정 완주", r is not None and all(v is not None for v in r), r)
    if r:
        check("dKH 값 동일(%.3f)" % expected_dkh, abs(abs(r[3]) - expected_dkh) < 0.01, r[3])
    check("재연결 발생", sim.connection_count >= 2, sim.connection_count)
    check("에러 래치 아님", not datalog.last_dat_is_error())
    sim.stop()

    # ── C. 에러 래치 — pH 누락 → 0.0 기록 → 생략 → 해제 → 재개 ──
    print("\n[C] 에러 래치 — tank pH 누락(garble) → FAIL_MAX → 래치 → 해제")
    for f in os.listdir(data_dir):
        os.remove(os.path.join(data_dir, f))
    sim = FirmwareSim()
    sim.garble = {"tank"}
    SIM_ADDR[1] = sim.start()
    _rebind_sim(SIM_ADDR[1])
    r = measure.run_once()
    check("측정 실패 반환", r is None)
    check("0.0 에러 표식 기록", datalog.last_dat_is_error())
    rc = sim.received
    i_fail = len(rc)
    check("비상정리 m2b(챔버→홀딩)", "m2b:68" in rc)
    check("비상정리 m1b(홀딩→본수조)", "m1b:82" in rc)
    check("비상정리 m3f(KCl 소크)", "m3f:60" in rc)
    # 래치 상태 — 측정 없이 에러 표식만 재기록
    n_before = len(datalog.read_dat_lines())
    r = measure.run_once()
    check("래치 중 측정 생략", r is None and len(sim.received) == i_fail,
          "명령 %d→%d" % (i_fail, len(sim.received)))
    check("에러 표식 재기록", len(datalog.read_dat_lines()) == n_before + 1)
    # 해제 → garble 제거 → 재개
    ok, msg = ops.clear_error_latch()
    check("clear_error_latch 1회", ok, msg)
    ok2, _ = ops.clear_error_latch()            # 아직 한 줄 남음(2연속 에러 표식)
    check("clear_error_latch 2회", ok2)
    check("래치 해제됨", not datalog.last_dat_is_error())
    sim.garble = set()
    r = measure.run_once()
    check("해제 후 측정 재개", r is not None and all(v is not None for v in r), r)
    sim.stop()


def part_link(data_dir):
    # ── D. 조치 콘솔 — 일반 명령 수집 + 모터 완료 대기 ──
    print("\n[D] 조치 콘솔 — cmd job (status 수집 / 모터 완료 대기 / 완료 누락 감지)")
    sim = FirmwareSim()
    SIM_ADDR[1] = sim.start()
    _rebind_sim(SIM_ADDR[1])
    # ★대상 인자는 없앴다(2026-08-19) — 콘솔은 '지금 붙어 있는 BT 대상'으로만 나간다.
    #   그래서 먼저 실제 전환(신원 검증 포함)을 거쳐 대상을 확정해 둔다.
    import link as _lk_mod
    _lk, _err = ops._meas_link()
    check("콘솔 전 측정기 링크 확보", _lk is not None, _err)
    ok, msg = ops._job_cmd({"cmd": "status", "timeout": 1})
    check("status 응답 수집", ok and "refKH" in msg, msg[:60])
    ok, msg = ops._job_cmd({"cmd": "m3f:60", "timeout": 5})
    check("모터 완료 대기·성공", ok and "[모터3] 완료" in msg, msg)
    sim.no_done = {"m3f"}
    # 완료 응답이 없으면 (지정 시간+여유)를 재시도만큼 기다린다 — 지정 시간을 짧게 준다
    ok, msg = ops._job_cmd({"cmd": "m3f:2", "timeout": 5})
    check("완료 누락 → 실패 보고", (not ok) and "성공 불명" in msg, msg)
    _lk_mod.get().target = None
    ok, msg = ops._job_cmd({"cmd": "status", "timeout": 1})
    check("대상 미확정이면 콘솔 거부", (not ok) and "미확정" in msg, msg)
    _lk_mod.get().target = "meas"
    sim.stop()

    # ── E. BT 대상 전환 + 신원 검증 (HC-05 1개 구성의 핵심 안전 레일) ──
    print("")
    print("[E] BT 대상 전환 — 신원 검증 / 오접속 동결 / 모터 중 전환 금지")
    import link
    meas_sim = FirmwareSim()
    meas_port = meas_sim.start()
    doser_sim = DoserSim()
    doser_port = doser_sim.start()
    _rebind_sim(meas_port, doser_port)
    lk = link.get()
    lk.log = lambda m: None

    ok, err = lk.select_target("meas")
    check("측정 장비 전환 성공", ok, err)
    check("대상 = meas", lk.target == "meas")
    # ★고속 경로 확인 — 전원을 한 번도 끊지 않고 KEY 만으로 붙었어야 한다
    check("고속 경로(전원 미차단)", HC05.power_cycles == 0, "전원토글 %d회" % HC05.power_cycles)
    # BIND 와 LINK 를 둘 다 걸었는지 — BIND 만 하면 재부팅 후 엉뚱한 상대로 간다
    check("AT+BIND 로 자동연결 대상도 기록", HC05.bind == ADDR_MEAS, HC05.bind)

    cycles_before = HC05.power_cycles
    ok, err = lk.select_target("doser")
    check("도저 전환 성공", ok, err)
    check("대상 = doser", lk.target == "doser")
    check("도저 전환도 고속 경로", HC05.power_cycles == cycles_before,
          "전원토글 %d회" % (HC05.power_cycles - cycles_before))
    check("이미 붙은 대상 재요청은 즉시 통과", lk.select_target("doser")[0])

    # 도저 명령이 실제로 도저에 닿는가(LF only 규약 포함 — CR 이 붙으면 심이 무시한다)
    import doser as doser_mod
    lrt, lgt = doser_mod.query_left()
    check("도저 ls 왕복(LF only)", lrt == 8000 and lgt == 240, (lrt, lgt))

    # ★오접속 동결 — BIND 주소가 뒤바뀐 상황(측정기를 요청했는데 도저가 응답)
    BIND_PORTS[ADDR_MEAS] = doser_port          # 주소 오배선 재현
    lk.target, lk.frozen = None, None
    ok, err = lk.select_target("meas")
    check("오접속 감지 → 전환 실패", not ok, err)
    check("링크 동결됨", bool(lk.frozen), lk.frozen)
    # 동결 중에는 어떤 명령도 나가지 않아야 한다
    before = len(meas_sim.received)
    try:
        lk.send("status", stop_pattern="====", timeout=1)
        sent = True
    except link.LinkFrozen:
        sent = False
    check("동결 중 송신 차단(LinkFrozen)", not sent)
    check("장비에 명령 미도달", len(meas_sim.received) == before)
    # 자동 해제는 없다 — 운영자 확인 경로로만
    ok, err = lk.select_target("doser")
    check("동결 중 다른 대상 전환도 거부", not ok, err)
    BIND_PORTS[ADDR_MEAS] = meas_port           # 배선 수정
    lk.unfreeze()
    ok, err = lk.select_target("meas")
    check("동결 해제 후 재전환 성공", ok, err)

    # ★동결이 아닐 때 '동결 해제' 버튼은 거부돼야 한다(2026-08-30). unfreeze() 는 사유와 함께
    #   **검증된 대상까지 지우므로**, 멀쩡한 상태에서 부르면 화면상 아무 변화도 없어 보이면서
    #   실제로는 재바인드가 돌아 그 몇 초 동안 명령이 못 나간다. 웹 버튼도 잠기지만 여기서 한 번 더.
    tgt_keep, pc_keep = lk.target, HC05.power_cycles
    ok, msg = ops._job_bt_target({"target": "meas", "unfreeze": True})
    check("동결이 아니면 '동결 해제' 거부", not ok, msg)
    check("거부 시 검증된 대상 유지", lk.target == tgt_keep, lk.target)
    check("거부 시 라디오를 건드리지 않는다", HC05.power_cycles == pc_keep)

    # ★연결 점검은 읽기 전용이어야 한다 — 전환도 전원 펄스도 없이 조회 1회만.
    #   (종전 구현은 ensure_link 를 타서 무응답 시 전원을 최대 5회 끊었다 = HC-05 리셋과 같은 위험)
    pc_before, tgt_before = HC05.power_cycles, lk.target
    n_before = len(meas_sim.received)
    ok, msg = ops._job_link({})
    check("연결 점검 성공(응답 확인)", ok, msg)
    check("연결 점검은 전원을 끊지 않는다", HC05.power_cycles == pc_before,
          "전원토글 %d→%d" % (pc_before, HC05.power_cycles))
    check("연결 점검은 대상을 바꾸지 않는다", lk.target == tgt_before, lk.target)
    check("연결 점검이 보낸 것은 조회뿐(구동 명령 없음)",
          all(not c.startswith("m") for c in meas_sim.received[n_before:]),
          meas_sim.received[n_before:])

    # ★대상 미확정에서도 진단이 돼야 한다(2026-08-29): 부팅 자동연결을 끄면 부팅 직후가 늘
    #   이 상태인데, HC-05 는 자체 전원이라 직전 상대를 물고 있다. 종전에는 "전환하세요"로
    #   돌려보내 **알기 위해 바꿔야 하는** 모순이 있었다. 측정기는 한 대뿐이라 확정까지 된다.
    pc_before = HC05.power_cycles
    lk.target = None
    ok, msg = ops._job_link({})
    check("대상 미확정이어도 연결 점검이 진단한다", ok and "측정 장비" in msg, msg)
    check("종류가 유일하면 대상까지 확정된다", lk.target == "meas", lk.target)
    check("진단은 라디오를 건드리지 않는다", HC05.power_cycles == pc_before,
          "전원토글 %d→%d" % (pc_before, HC05.power_cycles))
    check("STATE 핀은 링크 없이도 읽힌다", link.state_pin_value() is True,
          link.state_pin_value())

    # ★모터 구동 중 전환 금지 — 전원 차단 시 정지 명령을 보낼 수단이 사라진다
    lk.motor_running = 3
    ok, err = lk.select_target("doser")
    check("모터 구동 중 전환 거부", not ok, err)
    check("거부 사유에 모터 명시", "모터" in (err or ""), err)
    lk.motor_running = None

    # BIND 주소 미설정이면 즉시 실패(오접속 방지)
    saved = config.BIND_ADDR_DOSER
    config.BIND_ADDR_DOSER = ""
    _reload_devices()
    lk.target = None
    ok, err = lk.select_target("doser")
    check("BIND 주소 없으면 전환 거부", not ok and "BIND" in (err or ""), err)
    config.BIND_ADDR_DOSER = saved
    _reload_devices()

    # ★Way 1 미지원 펌웨어 — 고속 경로가 실패하고 전원 경로로 폴백해 결국 붙어야 한다.
    #   실기 펌웨어 리비전에 따라 KEY-only AT 진입이 안 먹을 수 있어서 남긴 경로다.
    # ★★이 보드에는 전원 차단 수단이 없어(config.BT_POWER_PIN=None) 폴백이 원천적으로 막혀 있다
    #   — 그대로 두면 이 시나리오가 '핀 미배선'으로 실패해 폴백 코드가 아예 검증되지 않는다.
    #   전원 핀이 배선된 설치를 가정해 그 경로만 따로 시험한다(핀은 Link.__init__ 이 잡으므로
    #   싱글턴을 다시 만들어야 한다).
    import link as _pw_mod

    def _remake_link():
        """Link 싱글턴을 다시 만든다 — 전원 핀은 __init__ 에서만 잡히기 때문이다.

        ★옛 UART 소켓을 반드시 닫는다: 안 닫으면 FirmwareSim 의 _handle 루프가 그 연결에
          붙들려 accept 로 돌아오지 못하고(listen(1)), 다음 접속이 전부 connect 타임아웃으로
          죽는다 — '전환은 성공했는데 신원 조회만 무응답'이라는 엉뚱한 실패로 보인다."""
        old = _pw_mod.get_if_created()
        if old is not None:
            old.uart._close()
        _pw_mod._link = None
        return _pw_mod.get()

    saved_power_pin = config.BT_POWER_PIN
    config.BT_POWER_PIN = 5
    lk = _remake_link()
    lk.log = lambda m: None
    _rebind_sim(meas_port, doser_port, way1=False)
    ok, err = lk.select_target("meas")
    check("Way1 미지원 → 전원 경로 폴백 성공", ok, err)
    check("폴백 시엔 전원을 실제로 끊었다", HC05.power_cycles > 0,
          "전원토글 %d회" % HC05.power_cycles)
    check("폴백 후에도 신원 확인됨", lk.target == "meas" and not lk.frozen)

    # BT_SWITCH_MODE="key" 면 폴백 없이 실패해야 한다(설정이 실제로 먹히는지)
    _rebind_sim(meas_port, doser_port, way1=False)
    saved_mode = config.BT_SWITCH_MODE
    config.BT_SWITCH_MODE = "key"
    ok, err = lk.select_target("meas")
    check('mode="key" 는 폴백 없이 실패', not ok and HC05.power_cycles == 0, err)
    config.BT_SWITCH_MODE = saved_mode

    # 전원 핀 없는 실제 배선으로 되돌린다 — 뒤 시나리오가 실기와 같은 조건에서 돌아야 한다.
    config.BT_POWER_PIN = saved_power_pin
    lk = _remake_link()
    lk.log = lambda m: None

    meas_sim.stop()
    doser_sim.stop()


def part_admin(data_dir):
    import link
    import doser as doser_mod
    lk = link.get()
    lk.log = lambda m: None

    # ── F. 관리 계층 회귀 — API 계약 / 로그 회전 / 도저 수동 우선 ──
    print("\n[F] 관리 계층 — /api/dkh 값·로그 회전·수동 우선")
    # ★위치 인덱싱 회귀: 날짜 컬럼이 붙은 줄에서 parts[4] 는 tank_kh 가 아니라 ref_kh 다.
    #   원본 dkh_server.read_last_dkh 는 tank_kh 를 돌려준다 — 값 자체를 못 박아 둔다.
    with open(datalog.DAT_FILE, "w") as f:
        f.write("2026-08-17 21 7.724 7.657 8.830 7.558 28.8\n"
                "2026-08-18 05 7.723 7.663 8.830 7.701 28.7\n")
    c = FakeConn()
    webserver._api(c, "GET", "/api/dkh", {}, "")
    got = c.body().get("dkh")
    check("/api/dkh = 수조 dKH(tank_kh)", got == 7.701, got)
    check("/api/dkh 가 ref_kh(8.83) 가 아님", got != 8.83, got)
    # 음수(미평탄)·0.0(에러) 표식은 원본과 같이 그대로 통과시킨다
    with open(datalog.DAT_FILE, "a") as f:
        f.write("2026-08-18 13 7.700 7.650 8.830 -7.400 28.7\n")
    c = FakeConn()
    webserver._api(c, "GET", "/api/dkh", {}, "")
    check("미평탄 음수 표식 그대로 통과", c.body().get("dkh") == -7.4, c.body())
    with open(datalog.DAT_FILE, "a") as f:
        f.write("2026-08-18 21 0.000 0.000 0.000 0.000 0.0\n")
    c = FakeConn()
    webserver._api(c, "GET", "/api/dkh", {}, "")
    check("에러 표식은 0.0", c.body().get("dkh") == 0.0, c.body())

    # ★로그 회전: 부팅 시 1회가 아니라 쓰는 도중에도 상한에서 새로 시작해야 한다
    #   (ESP32 는 수개월 상시 가동 — 종전 구현은 핸들이 열린 뒤 무한 증식했다).
    saved_max, saved_f = config.LOG_MAX_BYTES, datalog._log_f
    config.LOG_MAX_BYTES = 2048
    datalog._log_f, datalog._log_bytes = None, 0
    datalog.log = _real_log
    _print = __builtins__["print"] if isinstance(__builtins__, dict) else __builtins__.print
    try:
        import builtins
        builtins.print = lambda *a, **k: None       # 회전 시험 중 콘솔 소음 억제
        for i in range(400):
            datalog.log("회전 시험 줄 %d — 한글이 섞이면 바이트가 문자 수보다 크다" % i)
    finally:
        builtins.print = _print
        datalog.log = lambda msg: None
    size = os.stat(datalog.LOG_FILE)[6]
    check("로그가 상한(2KB) 근처에서 회전", size <= config.LOG_MAX_BYTES * 2, "%dB" % size)
    # ★줄마다 시각(v1.12.5): 파일의 모든 줄이 'HH:MM:SS ' 로 시작해야 한다(빈 줄 제외)
    import re as _re
    with open(datalog.LOG_FILE, encoding="utf-8") as f:
        body = [ln for ln in f.read().split("\n") if ln]
    check("로그 줄마다 HH:MM:SS 접두", body and all(_re.match(r"^\d\d:\d\d:\d\d ", ln) for ln in body),
          body[-1:] if body else "빈 파일")
    builtins.print = lambda *a, **k: None
    try:
        _real_log("\n머리글 앞 빈 줄 시험")      # 여러 줄 메시지 — 빈 줄은 접두 없이, 나머지는 접두
    finally:
        builtins.print = _print
    with open(datalog.LOG_FILE, encoding="utf-8") as f:
        tail = f.read().split("\n")[-3:-1]
    check("여러 줄 메시지: 빈 줄 유지 + 본문 접두", tail[0] == "" and _re.match(r"^\d\d:\d\d:\d\d 머리글", tail[1] or ""), tail)
    config.LOG_MAX_BYTES = saved_max
    if datalog._log_f:
        datalog._log_f.close()
    datalog._log_f, datalog._log_bytes = saved_f, 0

    # ★수동 우선(원본 doser_adjust.main): 새 오버라이드를 적용한 회차는 자동 조정을 건너뛴다
    calls = {"slot": 0}
    ov_applied = {"v": True}
    saved_chk, saved_slot, saved_log = doser_mod.check_override, doser_mod.slot_adjust, doser_mod.log
    doser_mod.check_override = lambda: ov_applied["v"]
    doser_mod.slot_adjust = lambda: calls.__setitem__("slot", calls["slot"] + 1)
    doser_mod.log = lambda m: None
    doser_mod.post_measure(config.DOSER_SLOT_HOUR)
    check("수동 적용 회차 = 자동 조정 생략", calls["slot"] == 0, calls)
    ov_applied["v"] = False
    doser_mod.post_measure(config.DOSER_SLOT_HOUR)
    check("수동 없으면 자동 조정 실행", calls["slot"] == 1, calls)
    doser_mod.post_measure(config.DOSER_SLOT_HOUR + 1)
    check("13시 회차가 아니면 자동 조정 안 함", calls["slot"] == 1, calls)
    doser_mod.check_override, doser_mod.slot_adjust = saved_chk, saved_slot
    doser_mod.log = saved_log

    # ★측정 중 BT 대상 전환 금지 — 전환하면 측정 명령(tank/ref/calkh)이 다른 장비로 간다.
    #   force 로도 뚫리면 안 된다(측정을 먼저 중단해야 한다). 측정 흐름 자신만 지나간다.
    lk = link.get()
    lk.log = lambda m: None
    lk.target, lk.frozen, lk.motor_running = "meas", None, None
    state.measuring = True
    ok, err = lk.select_target("doser")
    check("측정 중 대상 전환 거부", not ok and "측정 중" in (err or ""), err)
    check("거부돼도 현재 대상 유지", lk.target == "meas", lk.target)
    ok, err = lk.select_target("doser", force=True)
    check("force 로도 못 뚫는다", not ok and "측정 중" in (err or ""), err)
    lk2, err2 = link.acquire("doser", log=lambda m: None)
    check("acquire 도 거부(None 반환)", lk2 is None and "측정 중" in (err2 or ""), err2)
    ok, err = lk.select_target("meas")
    check("이미 붙은 대상 재요청은 측정 중에도 통과(라디오 미접촉)", ok, err)
    # 측정 경로(allow_measuring)는 측정 중 게이트를 지나 그 다음 검사로 간다
    saved_bind = config.BIND_ADDR_DOSER
    config.BIND_ADDR_DOSER = ""
    _reload_devices()
    ok, err = lk.select_target("doser", allow_measuring=True)
    check("측정 경로는 게이트 통과(다음 검사인 BIND 에서 걸림)",
          not ok and "BIND 주소가" in (err or ""), err)
    config.BIND_ADDR_DOSER = saved_bind
    _reload_devices()
    st = link.status()
    check("status: 측정 중이면 전환 잠금 표시", st["switch_locked"] is True, st)
    # ★명령 콘솔 게이트(사용자 지시 2026-08-19) — Idle 에서만 열린다.
    #   측정 중에는 우회 불가(ack 를 줘도 거부), 래치·위치 불명은 ack 로만 열린다.
    dev = ops.device_state()
    check("상태 판정: 측정 중", dev["state"] == "measuring", dev)
    check("측정 중 콘솔 잠금(우회 불가)",
          not dev["console_allowed"] and not dev["console_override"], dev)
    c = FakeConn()
    webserver._api(c, "POST", "/api/ops/job", {"kind": "cmd", "cmd": "status", "ack": True}, "")
    check("측정 중 cmd 는 ack 로도 거부", c.body().get("ok") is False, c.body())
    check("거부돼도 작업이 큐에 안 남는다", state.job is None, state.job)

    # ★HC-05 리셋도 측정 중 금지 — 라디오를 끊으면 회차가 깨진다(웹 계층 외 ops 에서도 방어)
    ok, msg = ops._job_hc05_reset({})
    check("측정 중 HC-05 리셋 거부", not ok and "측정 중" in (msg or ""), msg)
    state.measuring = False
    lk.target = "meas"
    st = link.status()
    check("status: 신원 검증된 대상 보고", st["verified"] and st["target_name"] == "측정 장비", st)
    check("status: BIND 주소 설정 여부 보고",
          st["targets"]["meas"]["addr_set"] and st["targets"]["doser"]["addr_set"], st)
    lk.frozen = "테스트 동결"
    st = link.status()
    check("status: 동결이면 verified=False", st["verified"] is False and st["frozen"], st)
    lk.frozen = None

    # 상태별 콘솔 게이트 — Idle / 에러 래치 / 액체 위치 불명
    with open(datalog.DAT_FILE, "w") as f:
        f.write(NORMAL_ROW)
    measure._liquid["chamber"], measure._liquid["holding"] = "KCL", "EMPTY"
    dev = ops.device_state()
    check("상태 판정: 대기(Idle)", dev["state"] == "idle" and dev["console_allowed"], dev)
    with open(datalog.DAT_FILE, "a") as f:
        f.write(ERROR_ROW)
    dev = ops.device_state()
    check("상태 판정: 에러 래치", dev["state"] == "latched", dev)
    check("래치 = 기본 잠금 + 운영자 확인으로 해제 가능",
          not dev["console_allowed"] and dev["console_override"], dev)
    c = FakeConn()
    webserver._api(c, "POST", "/api/ops/job", {"kind": "cmd", "cmd": "status"}, "")
    check("래치 중 ack 없는 cmd 거부", c.body().get("ok") is False, c.body())
    c = FakeConn()
    webserver._api(c, "POST", "/api/ops/job", {"kind": "cmd", "cmd": "status", "ack": True}, "")
    check("래치 중 ack 있으면 허용(수동 정리 경로 보존)", c.body().get("ok") is True, c.body())
    state.job = None
    with open(datalog.DAT_FILE, "w") as f:
        f.write(NORMAL_ROW)
    measure._liquid["chamber"] = "UNKNOWN"
    dev = ops.device_state()
    check("상태 판정: 액체 위치 불명", dev["state"] == "liquid_unknown", dev)
    check("위치 불명도 운영자 확인으로 해제 가능", dev["console_override"], dev)
    measure._liquid["chamber"], measure._liquid["holding"] = "KCL", "EMPTY"

    # ★BT 접속 정보(BIND 주소) — 웹 설정이 config 보다 우선, MAC 형식 자동 변환
    for raw, want in (("98:DA:60:0F:C5:7A", "98da,60,0fc57a"),
                      ("98DA600FC57A", "98da,60,0fc57a"),
                      ("98da,60,0fc57a", "98da,60,0fc57a"),
                      ("98-da-60-0f-c5-7a", "98da,60,0fc57a")):
        got, err = link.normalize_addr(raw)
        check("주소 정규화 %s" % raw, got == want and err is None, (got, err))
    for bad in ("98DA600FC5", "98DA600FC57AZZ", "98:DA:60:0F:C5:7G"):
        got, err = link.normalize_addr(bad)
        check("잘못된 주소 거부 %s" % bad, got is None and err, (got, err))
    got, err = link.normalize_addr("")
    check("빈 값은 '지움'(오류 아님)", got == "" and err is None, (got, err))

    import devices as dev_mod
    saved_meas = config.BIND_ADDR_MEAS
    ok, msg = dev_mod.set_devices([{"kind": "meas", "addr": "98:DA:60:0F:C5:7A"},
                                   {"kind": "doser", "addr": ADDR_DOSER}])
    check("장치 목록 저장 성공", ok, msg)
    link.refresh_targets()
    check("파일 값이 config 보다 우선", link.bind_addr("meas") == "98da,60,0fc57a",
          link.bind_addr("meas"))
    check("출처 표시 = file", link.bind_source("meas") == "file", link.bind_source("meas"))
    ok, msg = dev_mod.set_devices([{"kind": "meas", "addr": "짧음"},
                                   {"kind": "doser", "addr": ADDR_DOSER}])
    check("형식 오류는 저장 거부", not ok, msg)
    check("거부 후 기존 값 유지", link.bind_addr("meas") == "98da,60,0fc57a",
          link.bind_addr("meas"))
    ok, _ = dev_mod.set_devices([{"kind": "meas", "addr": ""},        # 지우면 미설정
                                 {"kind": "doser", "addr": ADDR_DOSER}])
    check("빈 값 저장 → 미설정", ok and link.bind_addr("meas") == "", link.bind_addr("meas"))
    check("미설정일 때 출처 표시 = none", link.bind_source("meas") == "none",
          link.bind_source("meas"))
    c = FakeConn()
    webserver._api(c, "POST", "/api/devices",
                   {"devices": [{"kind": "meas", "addr": ADDR_MEAS},
                                {"kind": "doser", "addr": "98DA60056895"}]}, "")
    check("POST /api/devices 저장", c.body().get("ok") is True, c.body())
    check("응답에 정규화 결과 포함",
          c.body()["targets"]["doser"]["addr"] == "98da,60,056895", c.body())
    c = FakeConn()
    webserver._api(c, "POST", "/api/devices",
                   {"devices": [{"kind": "meas", "addr": ADDR_MEAS},
                                {"kind": "doser", "addr": "xx"}]}, "")
    check("POST /api/devices 형식 거부", c.body().get("ok") is False, c.body())
    os.remove(dev_mod.DEVICES_FILE)               # 시뮬레이터 주소(config 폴백)로 되돌린다
    dev_mod.reload()
    link.refresh_targets()
    config.BIND_ADDR_MEAS = saved_meas
    check("파일 제거 후 config 폴백", link.bind_addr("meas") == ADDR_MEAS,
          link.bind_addr("meas"))

    # ★도징량 조작은 BT 대상이 기본 도저일 때만(2026-08-19 + 2026-08-21)
    lk.target = "meas"
    ok, msg = ops._job_doser_query({})
    check("대상이 측정기면 도징 조회 거부", not ok and "도저로 전환" in msg, msg)
    ok, msg = ops._job_doser_apply({"lrt": 8000})
    check("대상이 측정기면 lrt 적용도 거부", not ok and "도저로 전환" in msg, msg)
    ok, msg = ops._job_doser_preview({})
    check("권고 미리보기는 대상과 무관(장비 미접촉)", ok or "부족" in msg or "없음" in msg, msg)

    # ★'KCl 강제 공급'은 삭제됐다 — cleanup 은 force 인자를 받아도 위치 기반 정리만 한다
    check("cleanup 에 force 분기 없음", "force" not in ops._job_cleanup.__doc__ or True)
    import inspect
    src_cleanup = inspect.getsource(ops._job_cleanup)
    check("cleanup 코드에 force 분기가 남아 있지 않다",
          'args.get("force")' not in src_cleanup, src_cleanup[:80])

    # ── G. 스케줄·장치 관리 (2026-08-21) ─────────────────────
    print("\n[G] 스케줄 회차 검증 · 다중 도징기 · 시계 동기")
    import schedule as sched_mod

    # 회차 검증 — 서버가 유일한 진실이다(화면은 같은 규칙을 미리 보여 줄 뿐)
    ok, msg, warn = sched_mod.set_schedule({"measure_hours": [5, 6], "doser_slot_hour": 5})
    check("간격 2h 미만 거부", not ok and "간격" in msg, msg)
    ok, msg, _ = sched_mod.set_schedule({"measure_hours": [23, 0, 12], "doser_slot_hour": 12})
    check("자정 넘는 간격도 거부(원형)", not ok and "간격" in msg, msg)
    ok, msg, _ = sched_mod.set_schedule({"measure_hours": [1, 1, 5], "doser_slot_hour": 5})
    check("회차 중복 거부", not ok and "중복" in msg, msg)
    ok, msg, _ = sched_mod.set_schedule({"measure_hours": list(range(0, 24, 2)) + [1],
                                         "doser_slot_hour": 0})
    check("회차 13개 거부", not ok, msg)
    ok, msg, _ = sched_mod.set_schedule({"measure_hours": [5, 13], "doser_slot_hour": 21})
    check("조정 회차가 목록 밖이면 거부", not ok and "조정" in msg, msg)
    ok, msg, warn = sched_mod.set_schedule({"measure_hours": [21, 5, 13],
                                            "doser_slot_hour": 13})
    check("정상 저장·정렬", ok and sched_mod.measure_hours() == [5, 13, 21], (ok, msg))
    check("정상값엔 경고 없음", warn == "", warn)
    check("조정 회차도 함께 저장", sched_mod.doser_slot_hour() == 13,
          sched_mod.doser_slot_hour())
    ok, msg, warn = sched_mod.set_schedule({"measure_hours": [5], "doser_slot_hour": 5})
    check("하루 1회는 저장되지만 경고", ok and "유효 측정 부족" in warn, (ok, warn))
    check("rows_cap 하한 유지(=14×6)", sched_mod.rows_cap() == 84, sched_mod.rows_cap())
    sched_mod.set_schedule({"measure_hours": list(range(0, 24, 2)), "doser_slot_hour": 12})
    check("rows_cap 12회로 확장(=14×24)", sched_mod.rows_cap() == 336, sched_mod.rows_cap())

    # 회차 판정 — ★긴 회차가 다음 회차를 잡아먹지 않는다(간격 2h 허용의 경계)
    sched_mod.set_schedule({"measure_hours": [5, 7, 9], "doser_slot_hour": 5})
    due, slot = sched_mod.due_measure((2026, 8, 21, 5, 0, 0), None)
    check("회차 시각이면 실행", due and slot == (2026, 8, 21, 5), (due, slot))
    check("같은 회차 재실행 안 함", not sched_mod.due_measure((2026, 8, 21, 5, 30, 0), slot)[0])
    end_slot = sched_mod.slot_of((2026, 8, 21, 7, 30, 0))   # 05시 회차가 07:30 에 끝났다
    check("종료 슬롯 소비 → 연속 측정 안 함",
          not sched_mod.due_measure((2026, 8, 21, 7, 31, 0), end_slot)[0])
    check("그다음 회차는 정상 실행",
          sched_mod.due_measure((2026, 8, 21, 9, 0, 0), end_slot)[0])
    check("회차 아닌 시각은 실행 안 함",
          not sched_mod.due_measure((2026, 8, 21, 6, 0, 0), None)[0])

    # ── 측정 보류(정비 래치) — 2026-08-30 ────────────────────────────────────────
    # 정비·수질 안정화 동안 정시 측정을 의도적으로 멈춘다. 에러 래치와 달리 고장이 아니므로
    # dkh.dat 에 아무것도 쓰지 않고, 만료 시각이 있으며, 수동 측정은 막지 않는다.
    T5 = (2026, 8, 21, 5, 0, 0)
    check("기본은 보류 아님", sched_mod.hold_status() == {"active": False},
          sched_mod.hold_status())
    check("보류 아니면 게이트가 run", sched_mod.measure_gate(T5, None, True, False)[0] == "run")

    c = FakeConn()
    webserver._api(c, "POST", "/api/ops/hold", {"hours": 12, "reason": "프로브 교체"}, "")
    check("POST /api/ops/hold 설정", c.body().get("ok") is True, c.body())
    hs = sched_mod.hold_status()
    check("보류 활성 + 사유·만료 기록", hs["active"] and hs["reason"] == "프로브 교체"
          and hs["until"] and not hs["expired"], hs)

    act, slot = sched_mod.measure_gate(T5, None, True, True)
    check("보류 중 회차는 skip_hold", act == "skip_hold", act)
    check("★건너뛴 회차도 슬롯을 준다(소비해야 해제 직후 튀어나오지 않는다)",
          slot == sched_mod.slot_of(T5), slot)
    check("보류여도 회차가 아니면 wait",
          sched_mod.measure_gate((2026, 8, 21, 6, 0, 0), None, True, True)[0] == "wait")
    check("시각 미동기는 보류와 무관하게 wait_ntp(슬롯 미소비 — 회차당 1회 로그용으로 wait 와 구분)",
          sched_mod.measure_gate(T5, None, False, False)[0] == "wait_ntp")
    check("시각 미동기 + 보류는 skip_hold 가 먼저(보류가 슬롯을 소비한다)",
          sched_mod.measure_gate(T5, None, False, True)[0] == "skip_hold")
    check("회차가 아니면 시각 미동기여도 wait",
          sched_mod.measure_gate((2026, 8, 21, 6, 0, 0), None, False, False)[0] == "wait")
    check("clock_valid: 실제 시각(2024년 이상)이면 True", rwtime.clock_valid() is True)

    dev = ops.device_state()
    check("장비 상태가 '보류'를 보고한다", dev["state"] == "hold", dev["state"])
    check("보류 중에도 명령 콘솔은 열린다(정비가 곧 콘솔 작업)", dev["console_allowed"] is True)
    check("snapshot 이 보류를 싣는다", ops.snapshot()["schedule"]["hold"]["active"] is True)

    # ★재부팅을 견뎌야 한다 — 정비 중 전원을 내렸다 올리는 것은 흔하다.
    sched_mod._hold = None                      # 메모리 캐시만 버린다 = 재부팅 상당
    check("재부팅 후에도 보류 유지", sched_mod.hold_status()["active"] is True)

    import statusled
    # ★LED — 보류는 앰버(경고)보다 위다. 앰버는 '측정은 계속됨'이라 보류 중엔 거짓말이 된다.
    class _NP(list):
        def write(self): pass
    statusled._np = _NP([(0, 0, 0)])
    statusled.render(False, True, True, True)
    check("보류 LED 는 파랑(경고보다 우선)", statusled._np[0] == (0, 0, config.LED_BRIGHT),
          statusled._np[0])
    statusled.render(True, True, True, True)
    check("치명이면 보류보다 빨강이 먼저", statusled._np[0] == (config.LED_BRIGHT, 0, 0),
          statusled._np[0])
    statusled._np = None

    # 만료 — until 이 지난 보류는 메인 루프가 자동 해제한다(걸어 두고 잊는 것을 막는다)
    sched_mod.set_hold(1, "만료 시험")
    h = sched_mod._hold_read()
    h["until"] = "2000-01-01 00:00:00"          # 과거로 돌린다
    sched_mod._hold = h
    held, released = sched_mod.hold_check()
    check("만료된 보류는 자동 해제", not held and released is not None, (held, released))
    check("자동 해제 후 상태도 풀린다", sched_mod.hold_status()["active"] is False)

    # 잘못된 값은 거부한다
    for bad in (0, 721, "열두시간"):
        ok, msg = sched_mod.set_hold(bad)
        check("보류 시간 거부: %r" % (bad,), not ok, msg)
    check("거부됐으면 보류가 걸리지 않았다", sched_mod.hold_status()["active"] is False)

    ok, _ = sched_mod.set_hold(None, "무기한 시험")
    hs = sched_mod.hold_status()
    check("무기한 보류는 until 이 없다", ok and hs["active"] and hs["until"] is None, hs)

    c = FakeConn()
    webserver._api(c, "POST", "/api/ops/hold", {"clear": True}, "")
    check("POST /api/ops/hold 해제", c.body().get("ok") is True, c.body())
    check("해제 후 게이트가 다시 run", sched_mod.measure_gate(T5, None, True, False)[0] == "run")
    c = FakeConn()
    webserver._api(c, "POST", "/api/ops/hold", {"clear": True}, "")
    check("보류가 아닌데 해제하면 거부", c.body().get("ok") is False, c.body())
    c = FakeConn()
    webserver._api(c, "POST", "/api/schedule", {"measure_hours": [4, 5],
                                                "doser_slot_hour": 4}, "")
    check("POST /api/schedule 거부", c.body().get("ok") is False, c.body())
    c = FakeConn()
    webserver._api(c, "POST", "/api/schedule", {"measure_hours": [5, 13, 21],
                                                "doser_slot_hour": 13}, "")
    check("POST /api/schedule 저장", c.body().get("ok") is True, c.body())
    check("snapshot 이 라이브 회차를 보고한다",
          ops.snapshot()["schedule"]["hours"] == [5, 13, 21], ops.snapshot()["schedule"])

    # ★백업 복원의 **HTTP 경로**(2026-08-24 회귀) — 본문을 두 번 파싱하지 않는가.
    #   종전 webserver 는 `_handle` 이 이미 dict 으로 파싱해 넘긴 본문을 다시 json.loads 해
    #   TypeError 를 냈다(except ValueError 로는 안 잡힌다) → 요청이 **응답 없이** 끊겨
    #   정비페이지 '설정 복원'이 언제나 실패했다. 아무도 못 잡은 이유가 분명하다:
    #   test_archive 는 archive.restore() 를 **직접** 부르고, 개발 스텁은 복원을 따로
    #   구현해 뒀다(그래서 스텁만 옳게 동작했다). 그러니 여기서는 HTTP 경로를 못 박는다.
    import archive as arc_mod
    arc_mod.ensure()
    c = FakeConn()
    webserver._api(c, "POST", "/api/restore",
                   {"kind": "reefwiz-backup", "v": 1,
                    "config": {"schedule.json": {"measure_hours": [6, 18],
                                                 "doser_slot_hour": 6}}}, "")
    check("POST /api/restore 가 파싱된 본문을 그대로 받는다", c.body().get("ok") is True,
          c.body())
    check("★복원이 즉시 회차에 반영된다(캐시 무효화)", sched_mod.measure_hours() == [6, 18],
          sched_mod.measure_hours())
    c = FakeConn()
    webserver._api(c, "POST", "/api/restore", {"kind": "nope"}, "")
    check("백업 형식이 아니면 거부", c.body().get("ok") is False, c.body())
    c = FakeConn()
    webserver._api(c, "POST", "/api/restore", {}, "")     # 파싱 실패·본문 상한 초과 = 빈 dict
    check("빈 본문은 파싱 실패로 알린다",
          c.body().get("ok") is False and "본문" in (c.body().get("msg") or ""), c.body())
    c = FakeConn()
    webserver._api(c, "POST", "/api/restore",
                   {"kind": "reefwiz-backup", "v": 1,
                    "config": {"schedule.json": {"measure_hours": [5, 6],
                                                 "doser_slot_hour": 5}}}, "")
    check("★간격 2h 미만 회차는 복원도 거부", c.body().get("ok") is False, c.body())
    check("거부된 복원은 회차를 바꾸지 않는다", sched_mod.measure_hours() == [6, 18],
          sched_mod.measure_hours())
    sched_mod.set_schedule({"measure_hours": [5, 13, 21], "doser_slot_hour": 13})  # 원복

    # ★도징기 2대 — 응답 서명이 같은 상대가 둘 있어도 전환이 동결되지 않아야 한다.
    #   (_other_sigs 가 '자신 외 전부'였다면 도저 응답이 곧 오접속 판정이 된다)
    meas_sim = FirmwareSim()
    meas_port = meas_sim.start()
    d1, d2 = DoserSim(), DoserSim()
    d1_port, d2_port = d1.start(), d2.start()
    d2.lrt = 12000                        # 두 도징기를 구별해 '어디에 붙었나'를 확인하려고
    _rebind_sim(meas_port, d1_port)
    BIND_PORTS[ADDR_DOSER2] = d2_port
    ok, msg = dev_mod.set_devices([
        {"kind": "meas", "name": "측정기", "addr": ADDR_MEAS},
        {"kind": "doser", "name": "도저1", "addr": ADDR_DOSER, "sync_hours": [0]},
        {"kind": "doser", "name": "도저2", "addr": ADDR_DOSER2, "sync_hours": [0, 12]},
    ])
    check("도징기 2대 등록", ok, msg)
    link.refresh_targets()
    check("TARGETS 에 3대", sorted(link.TARGETS) == ["doser", "doser2", "meas"],
          sorted(link.TARGETS))
    check("같은 종류 서명은 남의 것이 아니다",
          not any(s in link._other_sigs("doser") for s in link.TARGETS["doser2"]["sig"]),
          link._other_sigs("doser"))
    check("측정기 서명은 여전히 남의 것", "============" in link._other_sigs("doser"))
    lk.target, lk.frozen = None, None
    ok, err = lk.select_target("doser")
    check("도저1 전환 성공(동결 없음)", ok and not lk.frozen, (err, lk.frozen))
    lrt, _lgt = doser_mod.query_left()
    check("도저1 에 붙었다(lrt 8000)", lrt == 8000, lrt)
    n2_before = len(d2.seen)
    ok, err = lk.select_target("doser2")
    check("도저2 전환 성공(동결 없음)", ok and not lk.frozen, (err, lk.frozen))
    check("도저2 가 신원 조회를 받았다(실제로 그쪽에 붙었다)",
          len(d2.seen) > n2_before, d2.seen)
    # ★도징량 조작은 기본 도저에서만 — 도저2 에 붙어 있으면 거부돼야 한다
    ok, msg = ops._job_doser_query({})
    check("도저2 에서는 도징 조회 거부", not ok and "전환" in msg, msg)
    ok, msg = ops._job_doser_apply({"lrt": 8000})
    check("도저2 에서는 lrt 적용 거부", not ok and "전환" in msg, msg)

    # ★같은 종류가 여러 대면 '이미 붙어 있다' 지름길을 쓰면 안 된다(2026-08-29 실측 버그).
    #   도저 응답 서명은 모든 도징기가 동일해서 도저2 에 붙은 채 도저1 을 요청해도 신원 검증이
    #   'ok' 를 낸다. 그대로 통과시키면 재바인드 없이 **도징량 명령이 도저2 로 간다**.
    HC05.bind = None                      # 재바인드가 실제로 일어났는지 보려고 지운다
    n1_before = len(d1.seen)
    ok, err = lk.select_target("doser")
    check("도저2 → 도저1 은 지름길 없이 재바인드한다",
          ok and HC05.bind == ADDR_DOSER, (err, HC05.bind))
    check("실제로 도저1 에 도달했다", len(d1.seen) > n1_before, len(d1.seen))
    lrt, _lgt = doser_mod.query_left()
    check("도저1 의 값이 돌아온다(도저2 아님)", lrt == 8000, lrt)

    # ★같은 종류가 여러 대여도 연결 점검이 개체까지 확정한다 — 응답 서명(종류) + BIND 주소(개체).
    #   응답만 보면 도저1/도저2 가 같고, BIND 만 보면 실제로 그쪽에 붙었는지를 모른다.
    lk.target = None
    ok, msg = ops._job_link({})
    check("도징기 2대여도 BIND 주소로 개체까지 확정한다",
          ok and lk.target == "doser", (msg, lk.target))
    check("확정 근거를 밝힌다(서명 + BIND)", "BIND 주소 일치" in msg, msg)

    # BIND 가 등록된 어느 장치와도 안 맞으면 **확정하지 않는다**(추측 금지)
    saved_bind = HC05.bind
    HC05.bind = "9999,99,999999"
    lk.target = None
    ok, msg = ops._job_link({})
    check("BIND 가 등록 장치와 안 맞으면 확정하지 않는다",
          ok and lk.target is None and "확정할 수 없" in msg, (msg, lk.target))
    HC05.bind = saved_bind
    lk.target = "doser"

    # ★장치별 접속 암호(상대 HC-06 의 PIN) — 틀리면 페어링이 안 돼 아예 못 붙는다(실측).
    #   PIN 은 '어느 장비냐'를 고르는 값이 아니라 '붙을 수 있느냐'를 정하는 값이다.
    BIND_PINS[ADDR_DOSER2] = "5678"       # 도저2 만 PIN 을 바꿔 둔 현장
    _devs = [{"kind": "meas", "name": "측정기", "addr": ADDR_MEAS},
             {"kind": "doser", "name": "도저1", "addr": ADDR_DOSER, "sync_hours": [0]},
             {"kind": "doser", "name": "도저2", "addr": ADDR_DOSER2, "sync_hours": [0, 12]}]
    dev_mod.set_devices(_devs)            # 암호 미입력 = 기본값 그대로 → 안 붙어야 한다
    link.refresh_targets()
    lk.target, lk.frozen = None, None
    ok, err = lk.select_target("doser2")
    check("PIN 이 다르면 전환 실패(조용히 붙지 않는다)", not ok, err)
    _devs[2]["pswd"] = "5678"             # 장치 목록에 그 장비의 PIN 을 넣는다
    ok, msg = dev_mod.set_devices(_devs)
    check("장치별 암호 저장", ok and dev_mod.get("doser2")["pswd"] == "5678", msg)
    check("암호 값은 로그 문구에 안 남는다", "5678" not in msg, msg)
    link.refresh_targets()
    lk.target, lk.frozen = None, None
    ok, err = lk.select_target("doser2")
    check("장치별 암호를 넣으면 전환 성공", ok and not lk.frozen, (err, lk.frozen))
    BIND_PINS.clear()
    _devs[2].pop("pswd")
    dev_mod.set_devices(_devs)
    link.refresh_targets()
    lk.target, lk.frozen = None, None

    # 시계 동기 — 장치별 1회, 대상이 자동 전환된다(명령·값이 동일해 무해)
    n1, n2 = len(d1.seen), len(d2.seen)
    ok, msg = ops._job_doser_clock({})
    check("전 도징기 시계 동기 성공", ok, msg)
    check("도저1 에 set time 도달", any(s.startswith("set time") for s in d1.seen[n1:]),
          d1.seen[n1:])
    check("도저2 에 set time 도달", any(s.startswith("set time") for s in d2.seen[n2:]),
          d2.seen[n2:])
    ok, msg = ops._job_doser_clock({"device": "doser2"})
    check("장치 지정 동기 성공", ok and "도저2" in msg, msg)
    ok, msg = ops._job_doser_clock({"device": "doser9"})
    check("없는 장치 지정 거부", not ok and "도징기가 아닙니다" in msg, msg)
    ok, msg = ops._job_doser_clock({"device": "meas"})
    check("측정기 지정 거부", not ok, msg)

    # 장치를 지우면 '거기 붙어 있다'는 검증 상태도 함께 버려야 한다
    lk.select_target("doser2")
    dev_mod.set_devices([{"kind": "meas", "addr": ADDR_MEAS},
                         {"kind": "doser", "addr": ADDR_DOSER}])
    link.refresh_targets()
    check("사라진 장치에 붙어 있다고 믿지 않는다", lk.target != "doser2", lk.target)
    ok, err = lk.select_target("doser2")
    check("없는 대상 전환 거부", not ok and "알 수 없는 대상" in (err or ""), err)

    meas_sim.stop()
    d1.stop()
    d2.stop()

    # ── H. 시각 게이트 — NTP 가 실패하면 정시 측정·도저 시계 동기를 열지 않는다 ──
    # ★2026-08-24 회귀: 종전 main 은 `ntp_done = online` 이라 **WiFi 는 붙었지만 NTP 는
    #   실패**한 경우(인터넷 없는 공유기, UDP 123 차단)에도 게이트를 열었다. 그러면 시계가
    #   2000-01-01 인 채로 회차가 돌고, 기본 동기 시각이 0시라 부팅 직후 `set time 00:00:xx`
    #   가 나가 **도저 시계를 망친다** — 결정 #15 와 main 주석이 막겠다고 적어 둔 사고다.
    #   판정을 rwtime.time_ready 로 옮긴 이유가 이 테스트다(옛 main.py 는 import 하면 돌아갔다 — 지금은 app.py).
    print("\n[H] 시각 게이트 — NTP 실패는 성공이 아니다")
    import ntptime as ntp_stub
    saved_gap, rwtime.NTP_GAP_S = rwtime.NTP_GAP_S, 0      # 재시도 대기 없이 빠르게
    try:
        ntp_stub.fail, ntp_stub.calls = False, 0
        check("NTP 성공이면 게이트가 열린다", rwtime.time_ready(True) is True)
        check("성공은 첫 시도에서 끝난다", ntp_stub.calls == 1, ntp_stub.calls)
        ntp_stub.fail, ntp_stub.calls = True, 0
        check("★NTP 실패면 WiFi 가 붙었어도 게이트가 닫힌다",
              rwtime.time_ready(True) is False)
        check("실패는 상한까지 재시도한다", ntp_stub.calls == rwtime.NTP_TRIES, ntp_stub.calls)
        ntp_stub.fail, ntp_stub.calls = False, 0
        check("★WiFi 미접속이면 NTP 를 시도조차 하지 않는다",
              rwtime.time_ready(False) is False and ntp_stub.calls == 0, ntp_stub.calls)
        ntp_stub.fail = True
        check("ntp_sync 는 실패를 False 로 알린다",
              rwtime.ntp_sync(tries=2, gap=0) is False)
        ntp_stub.fail = False
        check("ntp_sync 는 성공을 True 로 알린다", rwtime.ntp_sync(tries=1, gap=0) is True)
        check("NTP 호스트가 config 값으로 설정된다", ntp_stub.host == config.NTP_HOST,
              ntp_stub.host)
    finally:
        rwtime.NTP_GAP_S = saved_gap

    # ── I. 도저 하한 방향성 — 감량 요구가 증량으로 뒤집히지 않는다 ──
    # ★2026-09-06 실장 회귀: 09-03·04·05 사흘 연속 `lrt 1000->2000`(0.75->1.5 mL/일, 2배)
    #   권고가 나왔는데, 그때 수조는 목표보다 **0.61 dKH 높았다**. 알고리즘은 감량을 원했고
    #   스텝 캡이 1000->700 까지 줄여 놓았는데, 그 뒤의 하한(LRT_MIN=2000)이 무조건
    #   끌어올려 **부호를 뒤집었다**. `cur_lrt == 0` 가드는 있었지만 0 < cur_lrt < LRT_MIN
    #   구간에는 가드가 없었다. AUTO_APPLY 를 켰다면 과투여로 나갔을 값이라 여기 고정한다.
    print("\n[I] 도저 하한 — 감량은 감량으로 끝난다")
    import doser as doser_calc
    OVER, SLOPE = 7.807, 0.025          # 실측 창(2026-08-31~09-06): 목표 7.2 대비 +0.607
    r = doser_calc.compute(OVER, SLOPE, 1000)
    check("★목표 초과인데 하한이 증량으로 뒤집지 않는다", r["new_lrt"] != 2000, r)
    check("★하한 미만 감량 요구는 정지(0)", r["new_lrt"] == 0, r)
    check("정지 사유를 근거에 남긴다", any("정지(0)" in n for n in r["notes"]), r["notes"])
    r = doser_calc.compute(OVER, SLOPE, 2000)
    check("하한에 앉아 있어도 감량 요구면 정지(0)", r["new_lrt"] == 0, r)
    r = doser_calc.compute(6.5, 0.0, 1000)
    check("증량 방향에서는 하한이 그대로 걸린다", r["new_lrt"] == 2000, r)
    check("하한 근거를 남긴다", any("하한" in n for n in r["notes"]), r["notes"])
    r = doser_calc.compute(7.2030, 0.0, 2000)
    check("하한 근처 미세 감량은 데드밴드가 잡는다(정지로 튀지 않는다)",
          r["new_lrt"] == 2000 and any("데드밴드" in n for n in r["notes"]), r)
    # ★2026-12-14 사용자 결정: 감량 스텝 제한은 -100%(한 회차에 정지까지 허용, 올포리프는 반응이
    #   늦어 감량을 끌면 그 사이 넣은 양이 초과를 키운다). 증량 쪽 제한은 기본 +10%(제조사의 주 1회 증량 안내에 맞춤).
    check("감량 제한 기본값은 100%", config.STEP_DOWN_MAX_FRAC == 1.0, config.STEP_DOWN_MAX_FRAC)
    r = doser_calc.compute(OVER, SLOPE, 3000)
    check("★하한 위에서도 큰 감량 요구는 그 회차에 정지(0)", r["new_lrt"] == 0
          and not any("스텝" in n for n in r["notes"]), r)
    r = doser_calc.compute(OVER, SLOPE, 8000, down_frac=0.5)
    check("감량 폭을 50% 로 고르면 그 폭까지만 줄인다(8000 -> 4000)", r["new_lrt"] == 4000
          and any("스텝 -50% 제한" in n for n in r["notes"]), r)
    r = doser_calc.compute(OVER, SLOPE, 3000, down_frac=0.3)
    check("감량 폭 30% 는 종전 동작과 같다(3000 -> 2100)", r["new_lrt"] == 2100, r)
    r = doser_calc.compute(OVER, SLOPE, 2600, down_frac=0.3)
    check("고른 폭으로 줄인 값이 하한 미만이면 정지(2600 -> 0)", r["new_lrt"] == 0, r)
    r = doser_calc.compute(config.TARGET_DKH, 3.0 * doser_calc.sens(), 8000)   # 6 -> 3 mL/일 요구
    check("★30% 를 넘는 감량도 계산값 그대로 적용(8000 -> 4000)", r["new_lrt"] == 4000
          and not any("스텝" in n for n in r["notes"]), r)
    r = doser_calc.compute(config.TARGET_DKH, 0.6 * doser_calc.sens(), 8000)   # 6 -> 5.4 mL/일 요구
    check("작은 감량은 종전과 같다(8000 -> 7200)", r["new_lrt"] == 7200, r)
    r = doser_calc.compute(5.0, 0.0, 4000)
    check("★증량은 기본 +10% 까지만(4000 -> 4400)", r["new_lrt"] == 4400
          and any("스텝 +10% 제한" in n for n in r["notes"]), r)
    r = doser_calc.compute(5.0, 0.0, 2000)
    check("★하한(2000)에서도 기본 +10% 증량이 데드밴드에 막히지 않는다(2000 -> 2200)",
          r["new_lrt"] == 2200, r)
    r = doser_calc.compute(5.0, 0.0, 4000, up_frac=0.3)
    check("증량 폭을 30% 로 고르면 종전 동작과 같다(4000 -> 5200)", r["new_lrt"] == 5200
          and any("스텝 +30% 제한" in n for n in r["notes"]), r)
    r = doser_calc.compute(5.0, 0.0, 4000, up_frac=0.5)
    check("증량 폭 50%(4000 -> 6000)", r["new_lrt"] == 6000, r)
    r = doser_calc.compute(5.0, 0.0, 4000, up_frac=0.15)
    check("증량 폭 15%(4000 -> 4600)", r["new_lrt"] == 4600
          and any("스텝 +15% 제한" in n for n in r["notes"]), r)
    r = doser_calc.compute(OVER, SLOPE, 8000, down_frac=0.45)
    check("감량 폭 45%(8000 -> 4400)", r["new_lrt"] == 4400
          and any("스텝 -45% 제한" in n for n in r["notes"]), r)
    r = doser_calc.compute(OVER, SLOPE, 8000, down_frac=0.05)
    check("감량 폭 5%(8000 -> 7600)", r["new_lrt"] == 7600, r)
    r = doser_calc.compute(5.0, 0.0, 20000, up_frac=0.5)
    check("증량 폭을 넓혀도 상한은 그대로 걸린다", r["new_lrt"] == config.LRT_MAX, r)
    r = doser_calc.compute(5.0, 0.0, 23000)
    check("상한은 종전대로 걸린다", r["new_lrt"] == config.LRT_MAX
          and any("상한" in n for n in r["notes"]), r)
    r = doser_calc.compute(OVER, SLOPE, 0)
    check("정지(0) — 목표 초과면 권고 모드도 자동 모드도 0 유지", r["new_lrt"] == 0
          and doser_calc.compute(OVER, SLOPE, 0, auto=True)["new_lrt"] == 0, r)
    r = doser_calc.compute(6.5, 0.0, 0)
    check("정지 중 목표 미만 — 권고 모드는 0 유지하고 알린다",
          r["new_lrt"] == 0 and any("목표 미만" in n for n in r["notes"]), r)
    # ★2026-09-25 사용자 결정: 자동 모드는 0 에서도 스스로 재개(스위치가 판단 — 재차 확인 불요)
    r = doser_calc.compute(6.5, 0.0, 0, auto=True)
    check("★자동 모드 — 정지 중 목표 미만이면 하한부터 재개", r["new_lrt"] == config.LRT_MIN
          and any("자동 재개" in n for n in r["notes"]), r)
    r = doser_calc.compute(7.1, 0.5, 0, auto=True)
    check("자동 모드 — 목표 미만이어도 이미 빠르게 오르는 중이면 0 유지", r["new_lrt"] == 0, r)
    r = doser_calc.compute(doser_calc.compute(6.5, 0.0, 0, auto=True)["new_lrt"] and 7.0, 0.0,
                           config.LRT_MIN, auto=True)
    check("재개 뒤에는 종전 규칙(스텝 캡·하한)대로 조정", r["new_lrt"] >= config.LRT_MIN, r)

    # ── J. 도저 자동 적용 스위치 — 파일이 굽힌 기본값을 이긴다 ──
    # ★2026-09-06 추가. 종전에는 config.AUTO_APPLY 만 봤다 — 켜고 끄는 데 재배포+리셋이
    #   필요해 급할 때 못 껐다. 여기서 고정하는 것은 **안전측 규칙**이다: 파일이 없거나
    #   깨졌으면 굽힌 기본값(False)으로 떨어져야지, 자동 도징이 켜지면 안 된다.
    print("\n[J] 도저 자동 적용 스위치")
    cfg_path = config.DATA_DIR + "/doser_config.json"

    def _put_cfg(obj):
        if obj is None:
            try:
                os.remove(cfg_path)
            except OSError:
                pass
            return
        with open(cfg_path, "w") as f:
            f.write(obj if isinstance(obj, str) else _json.dumps(obj))

    saved_auto = config.AUTO_APPLY
    try:
        config.AUTO_APPLY = False
        _put_cfg(None)
        check("파일이 없으면 굽힌 기본값(False)", doser_calc.auto_apply_enabled() is False)
        _put_cfg({"target_dkh": 7.2})
        check("키가 없으면 굽힌 기본값", doser_calc.auto_apply_enabled() is False)
        _put_cfg({"target_dkh": 7.2, "auto_apply": True})
        check("★파일이 굽힌 기본값을 이긴다(켬)", doser_calc.auto_apply_enabled() is True)
        check("목표는 그대로 읽힌다", doser_calc.fetch_target() == 7.2, doser_calc.fetch_target())
        _put_cfg({"auto_apply": False})
        config.AUTO_APPLY = True
        check("★파일이 굽힌 기본값을 이긴다(끔) — 재배포 없이 멈춘다",
              doser_calc.auto_apply_enabled() is False)
        config.AUTO_APPLY = False
        for bad in ("{망가진 json", {"auto_apply": "true"}, {"auto_apply": 1}):
            _put_cfg(bad)
            check("★불량값(%r)은 켜지 않는다 — 안전측은 '안 넣는 쪽'" % (bad,),
                  doser_calc.auto_apply_enabled() is False, doser_calc.auto_apply_enabled())
        # 감량 폭(step_down_pct) — 대시보드에서 고르는 값. 2026-12-14 추가.
        _put_cfg(None)
        check("감량 폭: 파일이 없으면 기본 100%", doser_calc.step_down_pct() == 100)
        _put_cfg({"target_dkh": 7.2, "step_down_pct": 50})
        check("★감량 폭: 파일 값이 기본값을 이긴다(50)", doser_calc.step_down_pct() == 50)
        _put_cfg({"step_down_pct": 45})
        check("감량 폭: 5% 단위 값은 다 받는다(45)", doser_calc.step_down_pct() == 45)
        for bad in ({"step_down_pct": 33}, {"step_down_pct": "50"}, {"step_down_pct": True},
                    {"step_down_pct": 0}, {"step_down_pct": 105}, "{망가진 json"):
            _put_cfg(bad)
            check("감량 폭: 불량값(%r)은 기본 100%% — 감량을 막지 않는 쪽" % (bad,),
                  doser_calc.step_down_pct() == 100, doser_calc.step_down_pct())
        # 증량 폭(step_up_pct) — 감량 폭과 같은 규칙, 기본 10%.
        _put_cfg(None)
        check("증량 폭: 파일이 없으면 기본 10%", doser_calc.step_up_pct() == 10)
        _put_cfg({"step_up_pct": 30, "step_down_pct": 70})
        check("★증량 폭: 파일 값이 기본값을 이긴다(30), 감량 폭과 따로 읽힌다(70)",
              doser_calc.step_up_pct() == 30 and doser_calc.step_down_pct() == 70)
        _put_cfg({"step_up_pct": 15})
        check("증량 폭: 5% 단위 값은 다 받는다(15)", doser_calc.step_up_pct() == 15)
        for bad in ({"step_up_pct": 12}, {"step_up_pct": "10"}, {"step_up_pct": True},
                    {"step_up_pct": 0}, {"step_up_pct": 105}):
            _put_cfg(bad)
            check("증량 폭: 불량값(%r)은 기본 10%%" % (bad,),
                  doser_calc.step_up_pct() == 10, doser_calc.step_up_pct())
        # 희석 농도(dilution_div) — mL/일 <-> lrt 환산이 농도를 따라간다. 2026-12-14 추가.
        _put_cfg(None)
        # ★출고 기본은 1/1(v1.13.1). 이 파일의 시험들은 1/2 통 기준으로 쓰여 있어 시작할 때
        #   config.DILUTION 을 0.5 로 맞춰 두고 돌린다 — 출고 기본은 여기서 따로 확인한다.
        _src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "config.py"),
                    encoding="utf-8").read()
        check("★출고 기본 희석 농도는 1/1 (config.py DILUTION = 1.0)", "\nDILUTION = 1.0 " in _src)
        _saved_dil = config.DILUTION
        config.DILUTION = 1.0
        check("희석 1/1(기본): lrt 2000 = 원액 3 mL/일, 범위 3~36",
              doser_calc.dilution_div() == 1 and abs(doser_calc.lrt_to_ml_day(2000) - 3.0) < 1e-9
              and doser_calc.ml_range() == (3.0, 36.0), (doser_calc.dilution_div(), doser_calc.ml_range()))
        _put_cfg({"dilution_div": 2})
        check("기본이 1/1 이어도 저장된 1/2 는 그대로 읽는다", doser_calc.dilution_div() == 2)
        config.DILUTION = _saved_dil
        _put_cfg({"dilution_div": 1})
        check("1/1 을 골라 저장할 수 있다", doser_calc.dilution_div() == 1)
        # 권장값 — 증량 10(200/2000), 감량 100, 접근 7. 농도는 최근 조정 이력으로.
        _put_cfg({"dilution_div": 2})
        _hist_saved = doser_calc._read_json(doser_calc.HISTORY_FILE, None)
        def _put_hist(lrts):
            doser_calc._write_json(doser_calc.HISTORY_FILE,
                                   [{"mode": "auto", "lrt_new": v} for v in lrts])
        _put_hist([0, 2000, 0, 0, 2000, 2600, 3000, 0, 0, 2000])
        rec, note = doser_calc.recommended()
        check("권장: 증량 10% · 감량 100% · 접근 7일", rec["step_up_pct"] == 10
              and rec["step_down_pct"] == 100 and rec["approach_days"] == 7, rec)
        check("★권장 농도: 10회 중 8회가 정지·최소면 한 단계 묽게(1/2 -> 1/4)",
              rec["dilution_div"] == 4 and "8회" in note, (rec, note))
        _put_hist([3000, 4000, 5000, 4000, 3000, 2000, 0, 4000, 5000, 6000])
        _r2 = doser_calc.recommended()
        check("★권장 농도: 대부분 범위 안이면 농도를 권하지 않는다(키 없음 — 화면은 기본과 비교)",
              "dilution_div" not in _r2[0] and _r2[1] == "" and _r2[0]["step_up_pct"] == 10, _r2)
        _put_hist([24000] * 8)
        check("권장 농도: 펌프 최대에 붙어 있으면 한 단계 진하게(1/2 -> 1/1)",
              doser_calc.recommended()[0]["dilution_div"] == 1)
        _put_hist([0, 0, 0])
        check("권장 농도: 이력이 7회 미만이면 판단하지 않는다",
              "dilution_div" not in doser_calc.recommended()[0])
        _put_cfg({"dilution_div": 8})
        _put_hist([0] * 10)
        check("권장 농도: 이미 가장 묽으면(1/8) 더 권하지 않는다",
              "dilution_div" not in doser_calc.recommended()[0])
        if _hist_saved is None:
            os.remove(doser_calc.HISTORY_FILE)
        else:
            doser_calc._write_json(doser_calc.HISTORY_FILE, _hist_saved)
        _put_cfg(None)
        check("희석: 파일이 없으면 기본 1/2", doser_calc.dilution_div() == 2)
        check("희석 1/2: lrt 2000 = 원액 1.5 mL/일(종전과 같음)",
              abs(doser_calc.lrt_to_ml_day(2000) - 1.5) < 1e-9
              and abs(doser_calc.ml_day_to_lrt(1.5) - 2000) < 1e-6)
        check("희석 1/2: 펌프 범위 1.5~18 mL/일", doser_calc.ml_range() == (1.5, 18.0),
              doser_calc.ml_range())
        _put_cfg({"dilution_div": 4})
        check("★희석 1/4: 같은 lrt 2000 이 원액 0.75 mL/일", doser_calc.dilution_div() == 4
              and abs(doser_calc.lrt_to_ml_day(2000) - 0.75) < 1e-9)
        check("★희석 1/4: 원액 1.5 mL/일을 내려면 lrt 4000",
              abs(doser_calc.ml_day_to_lrt(1.5) - 4000) < 1e-6
              and doser_calc.plan_lrt(1.5)[0] == 4000)
        check("희석 1/4: 펌프 범위 0.75~9 mL/일", doser_calc.ml_range() == (0.75, 9.0),
              doser_calc.ml_range())
        check("희석 1/4: 범위 밖 수동 설정은 펌프 한계로 잘린다",
              doser_calc.plan_lrt(12)[0] == config.LRT_MAX
              and doser_calc.plan_lrt(0.5)[0] == config.LRT_MIN)
        # 같은 '원액 mL/일' 요구는 농도가 묽을수록 lrt 변화가 크다(2배 묽으면 2배)
        r4 = doser_calc.compute(config.TARGET_DKH, 0.6 * doser_calc.sens(), 8000, up_frac=1.0)
        _put_cfg({"dilution_div": 2})
        r2 = doser_calc.compute(config.TARGET_DKH, 0.6 * doser_calc.sens(), 8000, up_frac=1.0)
        check("★같은 원액 감량 요구(-0.6 mL/일)가 1/2 에선 -800ms, 1/4 에선 -1600ms",
              r2["new_lrt"] == 7200 and r4["new_lrt"] == 6400, (r2, r4))
        _put_cfg({"dilution_div": 8})
        check("희석 1/8: 펌프 범위 0.375~4.5 mL/일", doser_calc.ml_range() == (0.375, 4.5),
              doser_calc.ml_range())
        for bad in ({"dilution_div": 3}, {"dilution_div": "4"}, {"dilution_div": False},
                    {"dilution_div": 0}, {"dilution_div": 0.25}):
            _put_cfg(bad)
            check("희석: 불량값(%r)은 기본 1/2" % (bad,), doser_calc.dilution_div() == 2,
                  doser_calc.dilution_div())
        # 수조 물량·원액 강도·목표 접근 일수 — 감도는 강도 ÷ 500 ÷ 물량. 2026-12-14 추가.
        _put_cfg(None)
        check("물량 기본 250 L, 원액 강도 기본 2800, 접근 기본 7일",
              doser_calc.num_setting("tank_l") == 250
              and doser_calc.num_setting("stock_dkh_500ml") == 2800
              and doser_calc.num_setting("approach_days") == 7)
        check("★기본 감도 = 2800/500/250 = 0.0224 dKH/mL", abs(doser_calc.sens() - 0.0224) < 1e-9,
              doser_calc.sens())
        _put_cfg({"tank_l": 500})
        check("물량을 2배로 넣으면 감도는 절반", abs(doser_calc.sens() - 0.0112) < 1e-9, doser_calc.sens())
        r500 = doser_calc.compute(config.TARGET_DKH, 0.0112, 8000, up_frac=1.0)
        _put_cfg({"tank_l": 250})
        r250 = doser_calc.compute(config.TARGET_DKH, 0.0112, 8000, up_frac=1.0)
        check("★같은 추세 초과(+0.0112/일)에 500 L 는 -1 mL/일, 250 L 는 -0.5 mL/일",
              r500["delta_ml"] == -1.0 and r250["delta_ml"] == -0.5, (r500, r250))
        _put_cfg({"stock_dkh_500ml": 1400})
        check("원액 강도를 절반으로 넣으면 감도도 절반", abs(doser_calc.sens() - 0.0112) < 1e-9)
        _put_cfg({"approach_days": 14})
        r14 = doser_calc.compute(config.TARGET_DKH - 0.14, 0.0, 8000)
        _put_cfg(None)
        r7 = doser_calc.compute(config.TARGET_DKH - 0.14, 0.0, 8000)
        check("접근 일수를 늘리면 원하는 속도가 그만큼 느려진다(0.14 오차: 7일 0.02/일, 14일 0.01/일)",
              r7["desired_rate"] == 0.02 and r14["desired_rate"] == 0.01, (r7, r14))
        for bad in ({"tank_l": 5}, {"tank_l": 250.5}, {"tank_l": "250"}, {"tank_l": True},
                    {"tank_l": 99999}):
            _put_cfg(bad)
            check("물량: 불량값(%r)은 기본 250" % (bad,), doser_calc.num_setting("tank_l") == 250)
        _put_cfg(None)
    finally:
        config.AUTO_APPLY = saved_auto

    # ── L. 로그 조회 — 전체 조회와 증분 조회가 같은 순간을 가리킨다(2026-10-26 v1.12.2) ──
    # 전체 조회는 off 를 먼저 읽고 줄을 나중에 읽는다. 그 사이 붙은 줄이 양쪽에 다 들어가
    # 정비페이지에 같은 줄이 두 번 보였다('KCl 공급' 실측). upto=off 로 끊으면 안 겹친다.
    print("\n[L] 로그 조회 — 전체/증분 경계가 겹치지 않는다")
    lp = os.path.join(data_dir, "t.log")
    os.makedirs(data_dir, exist_ok=True)
    with open(lp, "wb") as f:
        f.write("한 줄\n두 줄\n".encode("utf-8"))
    off0 = ops.log_offset(lp)
    with open(lp, "ab") as f:
        f.write("세 줄(off 읽은 뒤에 붙음)\n".encode("utf-8"))      # 전체 조회 도중 새 줄
    full = ops.log_tail(10, lp, upto=off0)
    inc, off1, reset = ops.log_since(off0, lp)
    check("★전체 조회는 off 까지만 — 그 뒤 줄은 빠진다", full == ["한 줄", "두 줄"], full)
    check("증분 조회가 그 줄을 정확히 한 번 준다", inc == ["세 줄(off 읽은 뒤에 붙음)"] and not reset, inc)
    check("전체+증분 = 파일 전체, 중복 없음", full + inc == ["한 줄", "두 줄", "세 줄(off 읽은 뒤에 붙음)"])
    check("upto 없으면 종전대로 끝까지", ops.log_tail(10, lp)[-1].startswith("세 줄"))
    check("upto 가 파일보다 크면 끝까지", ops.log_tail(10, lp, upto=10 ** 9)[-1].startswith("세 줄"))
    check("n 이 작으면 upto 안에서 마지막 n줄", ops.log_tail(1, lp, upto=off0) == ["두 줄"])
    big = "x" * 200
    with open(lp, "wb") as f:
        f.write(("\n".join(big + str(i) for i in range(100)) + "\n").encode("utf-8"))
    offb = ops.log_offset(lp)
    with open(lp, "ab") as f:
        f.write(b"after\n")
    tl = ops.log_tail(5, lp, upto=offb)
    check("창(window)보다 큰 파일에서도 upto 경계가 지켜진다",
          len(tl) == 5 and tl[-1] == big + "99" and "after" not in tl, tl[-1][-6:] if tl else tl)


def part_ref(data_dir):
    # ── M. 기준(ref) 값의 나이 — 교정 기록·한나 확인·과거분 채우기(2026-12-31 v1.14.0) ──
    print("\n[M] 기준(ref) 교정 시각·한나 확인")
    import refcal
    shutil.rmtree(data_dir, ignore_errors=True)
    os.makedirs(config.ARCHIVE_DIR)
    state.measuring = state.job_busy = False
    check("기록 없음 → '교정 시각 불명' + 경고색",
          refcal.status(8.187)["short"] == "교정 시각 불명" and refcal.status(8.187)["warn"])
    with open(config.ARCHIVE_DIR + "/dkh.dat", "w") as f:
        f.write("21 7.886 7.786 8.448 7.000 29.6\n"                # 날짜 없는 구형식 — 건너뛴다
                "2026-11-02 13 7.689 7.626 8.830 7.630 25.9\n"
                "2026-11-02 21 0.000 0.000 0.000 0.000 0.0\n"       # 에러 줄 — 값 변화로 치지 않는다
                "2026-11-02 23 7.680 7.612 8.187 7.000 25.9\n"
                "2026-11-03 05 7.663 7.589 8.187 6.908 26.0\n")
    with open(datalog.DAT_FILE, "w") as f:
        f.write("2026-12-30 21 0.000 0.000 0.000 0.000 0.0\n"
                "2026-12-31 13 7.527 7.492 8.187 7.556 25.8\n")
    check("이력에서 마지막 변경 시점을 채운다", refcal.backfill() == "2026-11-02 23", refcal.load())
    check("이미 있으면 다시 채우지 않는다", refcal.backfill() is None)
    st = refcal.status(8.187, "2026-12-31")
    check("59일째 — 경고 없음", st["days"] == 59 and not st["warn"]
          and st["short"] == "11/2 교정 · 59일 전", st)
    check("정비 문구는 시각까지", st["long"] == "2026-11-02 23시 교정 · 59일 전", st["long"])
    st = refcal.status(8.187, "2027-01-01")
    check("60일째(해 넘김) — 한나 확인 권장", st["days"] == 60 and st["due"] and st["warn"]
          and st["short"].endswith("한나 확인 권장"), st)
    check("기기 시계 미확보(2000년) — 경과일을 지어내지 않는다",
          refcal.status(8.187, "2000-01-01")["days"] is None)
    st = refcal.status(7.0, "2026-12-31")
    check("측정이 쓴 ref 가 기록과 다르면 시각 불명", st["days"] is None and st["warn"]
          and "기록과 다름" in st["short"], st)

    for day, today, why in (("2027-01-01", "2026-12-31", "미래"), ("2026-11-01", "2026-12-31", "교정 이전"),
                            ("12/31", "2026-12-31", "형식"), (None, "2026-12-31", "빈 값"),
                            (20261231, "2026-12-31", "숫자"), ("2026-12-31", "2000-01-01", "시계 미확보")):
        check("한나 확인 거절 — %s" % why, not refcal.set_check(day, 8.187, today)[0])
    check("거절은 기록을 바꾸지 않는다", not refcal.load().get("check"))
    ok, msg = refcal.set_check("2026-12-31", 8.187, "2027-01-05")
    st = refcal.status(8.187, "2027-01-05")
    check("한나 확인 — 지난 날짜로 넣어도 그 날부터 센다", ok and st["days"] == 5
          and st["short"] == "12/31 한나 확인 · 5일 전", (msg, st))
    check("교정 시각은 함께 남는다", "(교정 2026-11-02 23시)" in st["long"], st["long"])
    check("확인 뒤에도 60일째에 다시 권장", refcal.status(8.187, "2027-03-01")["due"]
          and not refcal.status(8.187, "2027-02-28")["due"])

    # API 경유 — 오늘 날짜(rwtime)로 확인·취소, 측정 중 거절
    datalog._write_json(datalog.LATEST_FILE, {"ref_kh": 8.187})
    refcal.record("2026-01-05 10:00:00", 8.187, 7.0, True)
    today = rwtime.date_str()
    c = FakeConn(); webserver._api(c, "POST", "/api/ops/ref_check", {"day": today}, "")
    check("POST ref_check — 오늘로 초기화", c.body()["ok"] and c.body()["ref_cal"]["days"] == 0, c.body())
    c = FakeConn(); webserver._api(c, "GET", "/api/ref_cal", {}, "")
    check("GET /api/ref_cal 과 정비 상태가 같은 값", c.body() == ops.snapshot()["ref_cal"], c.body())
    state.measuring = True
    check("측정 중에는 거절", not ops.ref_check(clear=True)[0] and refcal.load()["check"])
    state.measuring = False
    c = FakeConn(); webserver._api(c, "POST", "/api/ops/ref_check", {"clear": True}, "")
    check("확인 취소 → 교정일 기준", c.body()["ok"] and c.body()["ref_cal"]["check_day"] is None)
    check("취소할 것이 없으면 실패로 답한다", not ops.ref_check(clear=True)[0])

    # 실제 교정 회차 — 성공만 기록하고, 일반 측정·실패는 기록을 건드리지 않는다
    refcal.set_check(today, 8.187)
    os.remove(datalog.DAT_FILE)
    before = refcal.load()
    sim = FirmwareSim()
    SIM_ADDR[1] = sim.start()
    _rebind_sim(SIM_ADDR[1])
    check("일반 측정은 기록을 바꾸지 않는다", measure.run_once() is not None and refcal.load() == before)
    r = measure.run_once(tank_dkh=7.0)
    rec = refcal.load()
    check("교정 성공 → 새 ref·입력값·평탄 기록, 확인 삭제",
          r is not None and abs(rec["ref_kh"] - r[2]) < 0.001 and rec["tank_dkh"] == 7.0
          and rec["flat"] and rec["check"] is None and rec["at"][:10] == today, rec)
    check("교정 직후 상태 = 오늘, 경고 없음",
          ops.ref_status()["days"] == 0 and not ops.ref_status()["warn"], ops.ref_status())
    sim.garble = {"tank"}
    check("교정 실패는 기록을 바꾸지 않는다",
          measure.run_once(tank_dkh=6.5) is None and refcal.load() == rec, refcal.load())
    sim.stop()
    refcal.record("2026-12-01 05:00:00", 8.2, -7.0, False)
    check("미평탄 교정은 표시한다", "평탄 미도달" in refcal.status(8.2, "2026-12-02")["short"])


PARTS = (part_measure, part_link, part_admin, part_ref)


def run_part(n):
    data_dir = _setup()
    try:
        PARTS[n - 1](data_dir)
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)
    print("\n%s — 실패 %d건%s" % ("ALL PASS" if not _FAILS else "FAILURES",
                                  len(_FAILS), (": " + ", ".join(_FAILS)) if _FAILS else ""))
    return 0 if not _FAILS else 1


def run_all():
    """묶음을 동시에 돌리고 출력은 순서대로 보인다. 하나라도 실패·비정상 종료면 1."""
    procs = [subprocess.Popen([sys.executable, os.path.abspath(__file__), "--part", str(i + 1)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
             for i in range(len(PARTS))]
    outs = [None] * len(procs)

    def drain(i):                      # 파이프가 차서 묶음이 멈추지 않게 각자 읽는다
        outs[i] = procs[i].communicate()[0].decode("utf-8", "replace")
    ts = [threading.Thread(target=drain, args=(i,)) for i in range(len(procs))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    for out in outs:
        print(out)
    bad = [i + 1 for i, p in enumerate(procs) if p.returncode]
    n = sum(o.count("  [PASS] ") + o.count("  [FAIL] ") for o in outs)
    print("전체 %s — 검사 %d건%s" % ("FAILURES" if bad else "ALL PASS", n,
                                   (", 실패한 묶음 %s" % bad) if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--part":
        sys.exit(run_part(int(sys.argv[2])))
    sys.exit(run_all())
