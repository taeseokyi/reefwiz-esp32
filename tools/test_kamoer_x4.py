#!/usr/bin/env python3
"""kamoer_x4.py 검증 — 실기 없이 가짜 펌프(같은 프로세스의 TCP 서버)를 상대로 돈다.

가짜 펌프는 앱 코드에서 읽어 낸 절차대로 만든 것이다. 따라서 이 시험이 보증하는 것은
"도구가 그 절차를 틀림없이 따르고, 어긋나면 멈춘다"까지다. 실기 부트로더가 정말 그렇게
답하는지는 실기에서 probe 로 처음 확인된다.

  ① 백업 → 올리기 → 복원 → 비교 왕복
  ② 평소 상태의 펌프에는 한 바이트도 쓰지 않고 멈추는가
  ③ 블록이 한 번 거부돼도 다시 보내 끝내는가
  ④ 되읽은 내용이 다르면 실행 명령을 보내지 않는가
  ⑤ 모르는 펌웨어 파일은 올리지 않는가
  ⑥ 복원 값: 시계는 지금 시각, 펌프를 돌리는 코일은 0, 저장 코일은 1

실행: python3 tools/test_kamoer_x4.py
"""
import json
import os
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kamoer_x4 as x4                            # noqa: E402

x4.GAP = 0
FAILS = []


def check(cond, label):
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


class FakePump:
    """평소 상태(Modbus)와 업그레이드 모드(부트로더)를 흉내 낸다."""

    def __init__(self, boot=False, nak_block=None, corrupt=False):
        self.boot = boot
        self.nak_block = nak_block      # 이 번호의 블록을 처음 한 번 거부
        self.corrupt = corrupt          # 저장할 때 한 바이트를 망가뜨림
        self.coil = [0] * 60
        self.disc = [1] * 25
        self.inp = [0] * 36
        self.hold = [(i * 7 + 3) & 0xFFFF for i in range(400)]
        self.inp[29] = 0x110B
        self.coil[12] = 1               # 백업 때 수동 투입이 켜져 있던 경우
        self.flash = b""
        self.erased = False
        self.ran = False
        self.writes = 0
        self.rx_log = b""
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _get(self, c, n):
        buf = b""
        while len(buf) < n:
            d = c.recv(n - len(buf))
            if not d:
                raise ConnectionError
            buf += d
        self.rx_log += buf
        return buf

    def _serve(self, c):
        try:
            while True:
                (self._boot if self.boot else self._modbus)(c)
        except (ConnectionError, OSError):
            pass
        finally:
            c.close()

    # ── 부트로더 ──
    def _line(self, c, first):
        buf = first
        while not buf.endswith(b"#"):
            buf += self._get(c, 1)
        return buf.decode()

    def _boot(self, c):
        cmd = self._line(c, self._get(c, 1))
        if cmd == "#":
            c.sendall(b"\x80")
        elif cmd.startswith("I"):
            self.erased = True
            self.flash = b""
            c.sendall(b"\x80")
        elif cmd.startswith("S"):
            size = int(cmd[1:-1].split(",")[1], 16)
            c.sendall(b"C")
            data = b""
            naked = False
            while True:
                h = self._get(c, 1)[0]
                if h == x4.EOT:
                    c.sendall(bytes([x4.ACK]))
                    break
                body = self._get(c, 132)
                blk = body[0]
                good = (h == x4.SOH and body[1] == blk ^ 0xFF
                        and x4.crc_xmodem(body[2:130]) == (body[130] << 8 | body[131]))
                if good and blk == self.nak_block and not naked:
                    naked, good = True, False
                if not good:
                    c.sendall(bytes([x4.NAK]))
                    continue
                data += body[2:130]
                self.writes += 1
                c.sendall(bytes([x4.ACK]))
            assert len(data) == size, (len(data), size)
            if self.corrupt:
                data = data[:500] + bytes([data[500] ^ 1]) + data[501:]
            self.flash = data
        elif cmd.startswith("R"):
            size = int(cmd[1:-1].split(",")[1], 16)
            c.sendall(b"\x80")
            assert self._get(c, 1) == b"C"
            for i in range(size // 128):
                chunk = self.flash[i * 128:(i + 1) * 128]
                blk = (i + 1) & 0xFF
                crc = x4.crc_xmodem(chunk)
                c.sendall(bytes([x4.SOH, blk, blk ^ 0xFF]) + chunk + bytes([crc >> 8, crc & 0xFF]))
                assert self._get(c, 1)[0] == x4.ACK
            c.sendall(bytes([x4.EOT]))
            assert self._get(c, 1)[0] == x4.ACK
        elif cmd.startswith("G"):
            self.ran = True
            self._line(c, self._get(c, 1))
            c.sendall(b"\x80")

    # ── Modbus ──
    def _modbus(self, c):
        if self._get(c, 1)[0] != 1:
            return                      # 평소 상태에서는 '#' 같은 낯선 바이트를 무시
        fc = self._get(c, 1)[0]
        rest = self._get(c, 4)
        addr = (rest[0] << 8 | rest[1]) - x4.BASE[fc]
        n = rest[2] << 8 | rest[3]
        if fc in (15, 16):
            payload = self._get(c, self._get(c, 1)[0])
        self._get(c, 2)
        if fc in (1, 2):
            src = self.coil if fc == 1 else self.disc
            packed = bytearray((n + 7) // 8)
            for i in range(n):
                if src[addr + i]:
                    packed[i // 8] |= 1 << (i % 8)
            out = bytes([1, fc, len(packed)]) + bytes(packed)
        elif fc in (3, 4):
            src = self.hold if fc == 3 else self.inp
            out = bytes([1, fc, 2 * n])
            for v in src[addr:addr + n]:
                out += bytes([v >> 8, v & 0xFF])
        elif fc == 16:
            for i in range(n):
                self.hold[addr + i] = payload[2 * i] << 8 | payload[2 * i + 1]
            self.writes += 1
            out = bytes([1, fc]) + rest
        elif fc == 6:
            self.hold[addr] = n
            self.writes += 1
            out = bytes([1, fc]) + rest
        elif fc == 5:
            self.coil[addr] = 1 if n else 0
            self.writes += 1
            out = bytes([1, fc]) + rest
        elif fc == 15:
            for i in range(n):
                self.coil[addr + i] = (payload[i // 8] >> (i % 8)) & 1
            self.writes += 1
            out = bytes([1, fc]) + rest
        c.sendall(out + x4.crc_modbus(out))

    def close(self):
        self.srv.close()


def fails(fn, *args):
    try:
        fn(*args)
    except x4.X4Error as e:
        return str(e)
    return None


def main():
    tmp = tempfile.mkdtemp()
    image = x4.pad_image(bytes((i * 31 + 7) & 0xFF for i in range(68472)))
    check(len(image) % 128 == 0 and len(image) == 68480, "펌웨어를 128 의 배수로 채운다 (0xFF)")
    check(x4.crc_modbus(b"123456789") == bytes([0x37, 0x4B]), "Modbus CRC 표준값")
    check(x4.crc_xmodem(b"123456789") == 0x31C3, "Xmodem CRC 표준값")

    print("① 왕복")
    p = FakePump()
    s = x4.connect("127.0.0.1", p.port)
    before = x4.read_all(s)
    s.close()
    path = os.path.join(tmp, "b.json")
    with open(path, "w") as f:
        json.dump(before, f)
    backup = x4.load_backup(path)
    check(len(backup["hold"]) == 379 and len(backup["coil"]) == 47, "백업: 홀딩 379, 코일 47")

    p.boot = True
    s = x4.connect("127.0.0.1", p.port)
    check(x4.boot_probe(s), "업그레이드 모드를 알아본다")
    x4.flash(s, image, say=lambda m: None)
    s.close()
    time.sleep(0.2)
    check(p.flash == image and p.erased and p.ran, "올린 내용이 그대로 들어가고 실행 명령이 나갔다")

    # 새 펌웨어가 설정을 초기화한 상황
    p.boot = False
    p.hold = [0] * 400
    p.coil = [0] * 60
    s = x4.connect("127.0.0.1", p.port)
    now = time.struct_time((2026, 12, 24, 17, 30, 5, 3, 358, 0))     # 목요일
    x4.restore(s, backup, say=lambda m: None, now=now)
    after = x4.read_all(s)
    s.close()
    d = x4.diff(backup, after)
    want = [("홀딩", i) for i in range(372, 379)] + [("코일", 12)]
    check([x[:2] for x in d] == want,
          "복원 뒤 다른 곳은 앱이 복원하지 않는 홀딩 372~378 과 꺼 둔 수동 투입 코일뿐")
    check(after["hold"][372:379] == [0] * 7, "앱이 복원하지 않는 홀딩 372~378 은 건드리지 않는다")

    print("⑥ 복원 값")
    check(after["hold"][152:159] == [2026, 12, 24, 17, 30, 5, 4], "시계는 지금 시각 (목요일 = 4)")
    check(after["coil"][33] == 1 and after["coil"][34] == 1, "저장 코일 33·34 는 1")
    check(after["coil"][12] == 0, "백업 때 켜져 있던 수동 투입 코일은 0 으로")
    check(after["hold"][161:165] == backup["hold"][161:165], "암호 레지스터는 백업 그대로")

    print("② 평소 상태의 펌프")
    p2 = FakePump()
    s = x4.connect("127.0.0.1", p2.port)
    msg = fails(x4.flash, s, image, lambda m: None)
    s.close()
    check(msg and "아무것도 쓰지 않았다" in msg, "올리기를 거부한다")
    check(p2.writes == 0 and not p2.erased and p2.rx_log == b"#", "펌프가 받은 것은 '#' 한 바이트뿐")
    s = x4.connect("127.0.0.1", p2.port)
    check(not x4.boot_probe(s) and x4.mb_read(s, 4, 29, 1) == [0x110B], "확인 뒤에도 Modbus 가 정상")
    s.close()

    print("③ 블록 거부")
    p3 = FakePump(boot=True, nak_block=7)
    s = x4.connect("127.0.0.1", p3.port)
    x4.flash(s, image, say=lambda m: None)
    s.close()
    time.sleep(0.2)
    check(p3.flash == image and p3.ran, "거부된 블록을 다시 보내 끝낸다")

    print("④ 되읽기 불일치")
    p4 = FakePump(boot=True, corrupt=True)
    s = x4.connect("127.0.0.1", p4.port)
    msg = fails(x4.flash, s, image, lambda m: None)
    s.close()
    time.sleep(0.2)
    check(msg and "다르다" in msg and not p4.ran, "실행 명령을 보내지 않는다")

    print("⑤ 모르는 펌웨어")
    bad = os.path.join(tmp, "x.bin")
    with open(bad, "wb") as f:
        f.write(b"\x00" * 1000)
    p5 = FakePump(boot=True)
    code = None
    try:
        x4.main(["flash", "--host", "127.0.0.1", "--port", str(p5.port), "--firmware", bad,
                 "--backup", path, "--yes"])
    except SystemExit as e:
        code = e.code
    check(code == 2 and p5.rx_log == b"", "접속조차 하지 않고 멈춘다")

    print("깨진 백업")
    with open(bad, "w") as f:
        json.dump({"hold": [1, 2, 3]}, f)
    check(fails(x4.load_backup, bad) is not None, "모자란 백업 파일은 거부한다")

    for q in (p, p2, p3, p4, p5):
        q.close()
    print("\n%s" % ("실패 %d 개" % len(FAILS) if FAILS else "모두 통과"))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
