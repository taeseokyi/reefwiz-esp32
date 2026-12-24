#!/usr/bin/env python3
"""카모어 X4 도징 펌프 — 설정 백업·펌웨어 올리기·설정 복원 (PC 에서 돈다, 표준 라이브러리만).

규약과 레지스터는 docs/kamoer-x4.md. 절차는 공식 앱 Dosing pump2 1.2.3 의 UpgradeActivity 를
그대로 따른다. 펌웨어 파일(.bin)은 저장소에 두지 않는다 — 앱 패키지에서 꺼내 따로 둔다.

순서:
  1. backup   설정 전체를 파일로 (펌프는 평소 상태)
  2. (사람)   전원을 끄고 Esc 를 누른 채 전원을 켠다. 화면은 꺼진 채다. 10초 뒤 Esc 를 뗀다.
  3. probe    업그레이드 모드인지 확인 (아무것도 쓰지 않는다)
  4. flash    펌웨어를 올리고, 되읽어 한 바이트도 다르지 않을 때만 실행 명령을 보낸다
  5. (사람)   전원을 끄고 Up 을 누른 채 전원을 켠다. 운전 화면이 뜨고 부저가 울리면 뗀다.
  6. restore  백업한 설정을 다시 쓴다 (시계는 이 PC 의 지금 시각으로)
  7. verify   백업과 지금 값을 비교

예:
  python3 tools/kamoer_x4.py backup  --host 192.168.100.153 --out ~/kamoer-x4/backup.json
  python3 tools/kamoer_x4.py probe   --host 192.168.100.153
  python3 tools/kamoer_x4.py flash   --host 192.168.100.153 --firmware ~/kamoer-x4/firmware/X4_1.1.14_EN.bin --backup ~/kamoer-x4/backup.json
  python3 tools/kamoer_x4.py restore --host 192.168.100.153 --backup ~/kamoer-x4/backup.json
  python3 tools/kamoer_x4.py verify  --host 192.168.100.153 --backup ~/kamoer-x4/backup.json
"""
import argparse
import hashlib
import json
import os
import socket
import sys
import time

PORT = 8899
SLAVE = 1
BASE = {1: 0x1001, 2: 0x2001, 3: 0x3001, 4: 0x4001, 5: 0x1001, 6: 0x3001, 15: 0x1001, 16: 0x3001}
N_COIL, N_DISC, N_INPUT, N_HOLD = 47, 5, 36, 379
RESTORE_HOLD = 372          # 앱이 복원 때 쓰는 범위: 16개씩 22번(0~351) + 352 부터 20개
RESTORE_COIL = 46           # 앱이 복원 때 쓰는 범위: 0 부터 23개, 23 부터 23개
CLOCK = range(152, 159)     # 년, 월, 일, 시, 분, 초, 요일 — 쓰면 시계가 맞춰진다
RUN_COILS = range(10, 16)   # 펌프를 돌리는 코일(수동 투입 등) — 복원 때는 항상 0 으로
SAVE_COILS = (33, 34)       # 저장 요청 — 복원 때는 앱처럼 1 로
GAP = 0.15                  # 요청 사이 간격(앱의 DELAY_TIME_SETUP 150ms)

# 공식 앱 Dosing pump2 1.2.3 에 들어 있는 X4 펌웨어. 다른 파일은 올리지 않는다.
KNOWN_FIRMWARE = {
    "cbfeef62b886219893041419eb892b7edfbebff9b4f6737370176f5be7723974": "X4 1.1.11 EN",
    "9f61ccd286dcf432235d111a32dea6e30a87fb74a26c5f0cf37cc63e5496d967": "X4 1.1.11 CN",
    "5688da4d448913c880be0f4b89906fb2722d6247f8d0a68d4795e4f283c565b4": "X4 1.1.14 EN",
    "13b1eae573bd6b91c26f8cf3b848d197b5a2dad78dc769d28bd23b5b24507135": "X4 1.1.14 CN",
}

SOH, EOT, ACK, NAK, CRC_REQ = 0x01, 0x04, 0x06, 0x15, 0x43
BOOT_OK = 0x80
BLOCK = 128


class X4Error(Exception):
    pass


# ── 체크섬 ──

def crc_modbus(data):
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0xA001 if c & 1 else c >> 1
    return bytes((c & 0xFF, c >> 8))


def crc_xmodem(data):
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


# ── 소켓 ──

def connect(host, port=PORT, timeout=5):
    try:
        s = socket.create_connection((host, port), timeout)
    except OSError as e:
        raise X4Error("%s:%d 에 접속하지 못했다: %s" % (host, port, e))
    s.settimeout(3)
    return s


def recv_exact(s, n, timeout):
    """n 바이트를 다 받는다. 시간 안에 못 받으면 받은 만큼만 돌려준다."""
    s.settimeout(timeout)
    buf = b""
    try:
        while len(buf) < n:
            d = s.recv(n - len(buf))
            if not d:
                break
            buf += d
    except socket.timeout:
        pass
    return buf


def drain(s):
    """밀려 있던 바이트를 버린다."""
    s.settimeout(0.3)
    try:
        while s.recv(1024):
            pass
    except socket.timeout:
        pass
    except OSError:
        pass


# ── Modbus (평소 상태의 펌프) ──

def _transact(s, pdu, want):
    req = bytes([SLAVE]) + pdu
    req += crc_modbus(req)
    s.sendall(req)
    head = recv_exact(s, 3, 3)
    if len(head) < 3:
        raise X4Error("펌프가 응답하지 않는다 (기능 %d)" % pdu[0])
    if head[1] & 0x80:
        recv_exact(s, 2, 1)
        raise X4Error("펌프가 거부했다 (기능 %d, 예외 코드 %d)" % (pdu[0], head[2]))
    rest = recv_exact(s, want(head) - 3, 3)
    frame = head + rest
    if len(frame) < 5 or crc_modbus(frame[:-2]) != frame[-2:]:
        raise X4Error("응답이 깨졌다 (기능 %d): %s" % (pdu[0], frame.hex()))
    if frame[0] != SLAVE or frame[1] != pdu[0]:
        raise X4Error("엉뚱한 응답 (기능 %d): %s" % (pdu[0], frame.hex()))
    return frame


def mb_read(s, fc, addr, n):
    a = addr + BASE[fc]
    frame = _transact(s, bytes([fc, a >> 8, a & 0xFF, n >> 8, n & 0xFF]), lambda h: h[2] + 5)
    data = frame[3:-2]
    if fc in (1, 2):
        if len(data) < (n + 7) // 8:
            raise X4Error("응답이 짧다 (기능 %d 주소 %d)" % (fc, addr))
        return [(data[i // 8] >> (i % 8)) & 1 for i in range(n)]
    if len(data) < 2 * n:
        raise X4Error("응답이 짧다 (기능 %d 주소 %d)" % (fc, addr))
    return [(data[2 * i] << 8) | data[2 * i + 1] for i in range(n)]


def mb_write_holds(s, addr, values):
    a = addr + BASE[16]
    n = len(values)
    pdu = bytes([16, a >> 8, a & 0xFF, n >> 8, n & 0xFF, 2 * n])
    for v in values:
        pdu += bytes([(v >> 8) & 0xFF, v & 0xFF])
    frame = _transact(s, pdu, lambda h: 8)
    if frame[2:6] != pdu[1:5]:
        raise X4Error("홀딩 %d 쓰기 응답이 요청과 다르다: %s" % (addr, frame.hex()))


def mb_write_coils(s, addr, bits):
    a = addr + BASE[15]
    n = len(bits)
    packed = bytearray((n + 7) // 8)
    for i, b in enumerate(bits):
        if b:
            packed[i // 8] |= 1 << (i % 8)
    pdu = bytes([15, a >> 8, a & 0xFF, n >> 8, n & 0xFF, len(packed)]) + bytes(packed)
    frame = _transact(s, pdu, lambda h: 8)
    if frame[2:6] != pdu[1:5]:
        raise X4Error("코일 %d 쓰기 응답이 요청과 다르다: %s" % (addr, frame.hex()))


def read_all(s):
    def span(fc, total):
        out = []
        for a in range(0, total, 22):
            out += mb_read(s, fc, a, min(22, total - a))
            time.sleep(GAP)
        return out
    return {"coil": span(1, N_COIL), "disc": span(2, N_DISC),
            "input": span(4, N_INPUT), "hold": span(3, N_HOLD)}


def version_of(regs):
    v = regs["input"][29]
    return "%d.%d.%d" % (v >> 12, (v >> 8) & 15, v & 255)


def load_backup(path):
    try:
        with open(os.path.expanduser(path)) as f:
            b = json.load(f)
    except (OSError, ValueError) as e:
        raise X4Error("백업 파일을 읽지 못했다: %s" % e)
    for key, n in (("coil", N_COIL), ("disc", N_DISC), ("input", N_INPUT), ("hold", N_HOLD)):
        v = b.get(key)
        if not isinstance(v, list) or len(v) != n or not all(isinstance(x, int) for x in v):
            raise X4Error("백업 파일이 온전하지 않다: '%s' 가 %d 개여야 한다" % (key, n))
    return b


# ── 부트로더 (업그레이드 모드의 펌프) ──

def boot_cmd(s, text, timeout):
    s.sendall(text.encode())
    r = recv_exact(s, 1, timeout)
    return r[0] if r else None


def boot_probe(s):
    """업그레이드 모드면 True. '#' 한 바이트만 보낸다(평소 상태의 펌프는 무시한다)."""
    drain(s)
    return boot_cmd(s, "#", 3) == BOOT_OK


def pad_image(data):
    if len(data) % BLOCK:
        data += b"\xff" * (BLOCK - len(data) % BLOCK)
    return data


def xmodem_send(s, image, progress):
    total = len(image) // BLOCK
    for i in range(total):
        chunk = image[i * BLOCK:(i + 1) * BLOCK]
        blk = (i + 1) & 0xFF
        c = crc_xmodem(chunk)
        frame = bytes([SOH, blk, blk ^ 0xFF]) + chunk + bytes([c >> 8, c & 0xFF])
        for _ in range(10):
            s.sendall(frame)
            r = recv_exact(s, 1, 10)
            if r and r[0] == ACK:
                break
        else:
            raise X4Error("블록 %d/%d 를 10번 보냈지만 받았다는 답이 없다" % (i + 1, total))
        progress(i + 1, total)
    for _ in range(10):
        s.sendall(bytes([EOT]))
        r = recv_exact(s, 1, 10)
        if r and r[0] == ACK:
            return
    raise X4Error("전송 끝 신호에 답이 없다")


def xmodem_receive(s, size, progress):
    total = size // BLOCK
    out = b""
    expect = 1
    errors = 0
    s.sendall(bytes([CRC_REQ]))
    while True:
        h = recv_exact(s, 1, 10)
        if not h:
            raise X4Error("되읽기 중 응답이 끊겼다 (%d/%d 블록)" % (len(out) // BLOCK, total))
        if h[0] == EOT:
            s.sendall(bytes([ACK]))
            return out
        body = recv_exact(s, 2 + BLOCK + 2, 10) if h[0] == SOH else b""
        ok = (len(body) == BLOCK + 4 and body[0] == expect and body[1] == expect ^ 0xFF
              and crc_xmodem(body[2:2 + BLOCK]) == (body[-2] << 8 | body[-1]))
        if not ok:
            errors += 1
            if errors > 10:
                raise X4Error("되읽기 오류가 10번을 넘었다")
            drain(s)
            s.sendall(bytes([NAK]))
            continue
        errors = 0
        out += body[2:2 + BLOCK]
        expect = (expect + 1) & 0xFF
        s.sendall(bytes([ACK]))
        progress(len(out) // BLOCK, total)


def flash(s, image, say=print, progress=lambda a, b: None, confirm=lambda: True):
    """image(128 의 배수)를 올리고 되읽어 같을 때만 실행 명령을 보낸다. 앱과 같은 순서.

    '#' 는 접속마다 한 번만 보낸다. 실기(2026-12-24)에서 첫 '#' 에는 0x80 이 왔지만 몇 분 뒤
    새 접속의 '#' 에는 답이 없었다 — 업그레이드 모드에 들어간 직후에 바로 돌린다.
    """
    size_hex = "%x" % len(image)
    if not boot_probe(s):
        raise X4Error("업그레이드 모드가 아니다 — 아무것도 쓰지 않았다. "
                      "전원을 끄고 Esc 를 누른 채 전원을 켠 뒤 10초 뒤에 떼고, 곧바로 다시 돌린다")
    if not confirm():
        raise X4Error("그만뒀다 — 아무것도 쓰지 않았다")
    say("지우는 중 …")
    if boot_cmd(s, "I1000,3d0#", 60) != BOOT_OK:
        raise X4Error("지우기 명령에 답이 없다. 전원을 끄고 Esc 로 다시 들어가 flash 를 다시 돌린다")
    if boot_cmd(s, "S1000,%s#" % size_hex, 30) != CRC_REQ:
        raise X4Error("전송 준비 명령에 답이 없다. 전원을 끄고 Esc 로 다시 들어가 flash 를 다시 돌린다")
    say("올리는 중 (%d 바이트) …" % len(image))
    xmodem_send(s, image, progress)
    say("되읽어 비교하는 중 …")
    if boot_cmd(s, "R1000,%s#" % size_hex, 30) != BOOT_OK:
        raise X4Error("되읽기 명령에 답이 없다. 실행 명령은 보내지 않았다. Esc 로 다시 들어가 flash 를 다시 돌린다")
    back = xmodem_receive(s, len(image), progress)
    if back[:len(image)] != image:
        raise X4Error("되읽은 내용이 올린 파일과 다르다. 실행 명령은 보내지 않았다. "
                      "Esc 로 다시 들어가 flash 를 다시 돌린다")
    s.sendall(b"G1000#G1000#")
    recv_exact(s, 1, 3)
    say("올리기 끝 — 되읽은 %d 바이트가 파일과 같다. 새 펌웨어를 실행시켰다." % len(image))


# ── 복원·비교 ──

def clock_now(t=None):
    t = t or time.localtime()
    # 앱은 android.text.format.Time 을 쓴다: 요일 0 = 일요일
    return [t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, (t.tm_wday + 1) % 7]


def restore_values(backup, now=None):
    """복원 때 쓸 홀딩·코일 값. 시계는 지금 시각, 펌프를 돌리는 코일은 0, 저장 코일은 1."""
    hold = list(backup["hold"][:RESTORE_HOLD])
    for i, v in zip(CLOCK, clock_now(now)):
        hold[i] = v
    coil = list(backup["coil"][:RESTORE_COIL])
    for i in RUN_COILS:
        coil[i] = 0
    for i in SAVE_COILS:
        coil[i] = 1
    return hold, coil


def restore(s, backup, say=print, now=None):
    hold, coil = restore_values(backup, now)
    for a in list(range(0, 352, 16)) + [352]:
        n = 16 if a < 352 else 20
        mb_write_holds(s, a, hold[a:a + n])
        time.sleep(GAP)
    say("홀딩 %d 개를 썼다" % RESTORE_HOLD)
    # 코일 46(온도 경보 켜짐)은 앱이 복원하지 않아 초기값 1 로 남는다(실기 2026-12-24) — 먼저 쓴다.
    mb_write_coils(s, 46, [backup["coil"][46]])
    time.sleep(GAP)
    for a in (0, 23):
        mb_write_coils(s, a, coil[a:a + 23])
        time.sleep(GAP)
    say("코일 %d 개를 썼다 (저장 요청 포함)" % (RESTORE_COIL + 1))


def diff(backup, now_regs):
    """백업과 지금 값이 다른 곳. 시계·온도처럼 원래 달라지는 곳은 뺀다."""
    out = []
    for i, (a, b) in enumerate(zip(backup["hold"], now_regs["hold"])):
        if a != b and i not in CLOCK:
            out.append(("홀딩", i, a, b))
    for i, (a, b) in enumerate(zip(backup["coil"], now_regs["coil"])):
        if a != b and i not in SAVE_COILS:
            out.append(("코일", i, a, b))
    return out


# ── 명령 ──

def bar(done, total):
    if done == total or done % 16 == 0:
        sys.stdout.write("\r  %3d%% (%d/%d 블록)" % (done * 100 // total, done, total))
        sys.stdout.flush()
        if done == total:
            sys.stdout.write("\n")


def cmd_backup(a):
    out = os.path.expanduser(a.out)
    if os.path.exists(out) and not a.overwrite:
        raise X4Error("%s 가 이미 있다. 덮어쓰려면 --overwrite" % out)
    s = connect(a.host, a.port)
    try:
        regs = read_all(s)
    finally:
        s.close()
    regs["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
    regs["version"] = version_of(regs)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as f:
        json.dump(regs, f)
    load_backup(out)
    print("백업했다: %s (펌웨어 %s, 홀딩 %d 코일 %d)" % (out, regs["version"], N_HOLD, N_COIL))


def cmd_probe(a):
    s = connect(a.host, a.port)
    try:
        if boot_probe(s):
            print("업그레이드 모드다 — flash 를 돌릴 수 있다.")
            return
        try:
            v = mb_read(s, 4, 29, 1)[0]
            print("평소 상태다 (펌웨어 %d.%d.%d). 업그레이드 모드가 아니다." % (v >> 12, (v >> 8) & 15, v & 255))
        except X4Error:
            print("응답이 없다 — 업그레이드 모드도 평소 상태도 아니다. 전원과 WiFi 를 확인한다.")
        sys.exit(1)
    finally:
        s.close()


def cmd_flash(a):
    with open(os.path.expanduser(a.firmware), "rb") as f:
        raw = f.read()
    name = KNOWN_FIRMWARE.get(hashlib.sha256(raw).hexdigest())
    if not name:
        raise X4Error("아는 X4 펌웨어 파일이 아니다 — 올리지 않는다: %s" % a.firmware)
    backup = load_backup(a.backup)
    image = pad_image(raw)
    print("올릴 펌웨어: %s (%d 바이트)" % (name, len(raw)))
    print("설정 백업 : %s (%s, 펌웨어 %s)" % (a.backup, backup.get("time", "?"), backup.get("version", "?")))
    s = connect(a.host, a.port)
    try:
        def confirm():
            if a.yes:
                return True
            print("지금부터 펌프의 펌웨어를 지우고 새로 쓴다. 끝날 때까지 전원과 WiFi 를 건드리지 않는다.")
            return input("계속하려면 yes 를 친다: ").strip() == "yes"
        flash(s, image, progress=bar, confirm=confirm)
    finally:
        s.close()
    print("다음: 전원을 끄고 Up 을 누른 채 전원을 켠다. 운전 화면이 뜨고 부저가 울리면 뗀다. 그다음 restore.")


def cmd_restore(a):
    backup = load_backup(a.backup)
    s = connect(a.host, a.port)
    try:
        v = mb_read(s, 4, 29, 1)[0]
        print("펌프 펌웨어 %d.%d.%d, 백업은 %s 때 것" % (v >> 12, (v >> 8) & 15, v & 255, backup.get("version", "?")))
        if not a.yes and input("백업한 설정을 펌프에 쓴다. 계속하려면 yes 를 친다: ").strip() != "yes":
            raise X4Error("그만뒀다 — 아무것도 쓰지 않았다")
        restore(s, backup)
        time.sleep(3)
        _report(backup, read_all(s))
    finally:
        s.close()


def cmd_verify(a):
    backup = load_backup(a.backup)
    s = connect(a.host, a.port)
    try:
        regs = read_all(s)
    finally:
        s.close()
    print("펌프 펌웨어 %s" % version_of(regs))
    if _report(backup, regs):
        sys.exit(1)


def _report(backup, regs):
    d = diff(backup, regs)
    if not d:
        print("백업과 같다 (시계 152~158 과 저장 코일 33·34 는 비교에서 뺐다).")
    else:
        print("백업과 다른 곳 %d 개:" % len(d))
        for kind, i, a, b in d:
            print("  %s %3d: 백업 %d → 지금 %d" % (kind, i, a, b))
    return d


def main(argv=None):
    p = argparse.ArgumentParser(description="카모어 X4 설정 백업·펌웨어 올리기·설정 복원")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **extra):
        q = sub.add_parser(name)
        q.add_argument("--host", required=True)
        q.add_argument("--port", type=int, default=PORT)
        for k, kw in extra.items():
            q.add_argument("--" + k, **kw)
        q.set_defaults(fn=fn)

    add("backup", cmd_backup, out={"required": True}, overwrite={"action": "store_true"})
    add("probe", cmd_probe)
    add("flash", cmd_flash, firmware={"required": True}, backup={"required": True},
        yes={"action": "store_true"})
    add("restore", cmd_restore, backup={"required": True}, yes={"action": "store_true"})
    add("verify", cmd_verify, backup={"required": True})
    a = p.parse_args(argv)
    try:
        a.fn(a)
    except X4Error as e:
        print("중단: %s" % e, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
