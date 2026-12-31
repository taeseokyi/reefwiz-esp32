#!/usr/bin/env python3
"""src/kamoer.py(펌프 조회·설정) 검증 — 가짜 펌프를 상대로 돈다. python3 tools/test_kamoer_web.py

가짜 펌프의 처음 값은 2026-12-31 실물에서 읽은 값과 같다.
"""
import os
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "src")]
import config                                     # noqa: E402
import test_kamoer_x4 as base                     # noqa: E402

check, FAILS = base.check, base.FAILS


class Pump(base.FakePump):
    """trouble: 쓰기를 몇 번 받은 뒤 어떻게 고장 나는가 — (횟수, "drop"|"crc"|"ignore"|"reject"|"mute"|"nostart")"""
    trouble = None
    stuck = False                                  # 정한 양이 지나도 안 멈춘다
    log = ()                                       # 켠 기록 (채널, 수동 투입량, 돌 시간 ms)

    def _motor(self):
        """1.1.14 펌웨어처럼 — 수동 코일이 켜지면 정한 양·시간 뒤 스스로 끄고 투입량을 0 으로 되돌린다."""
        for ch in range(4):
            if not self.coil[11 + ch]:
                self.off.pop(ch, None)
            elif ch not in self.off:
                vol = self.hold[58 + ch]
                ms = vol * self.hold[114 + 3 * ch + self.hold[80 + ch]] // 10 if vol else self.hold[374 + ch] or 10000
                self.log = self.log + ((ch, vol, ms),)
                self.off[ch] = time.monotonic() + (9999 if self.stuck else ms / 1000)
            elif time.monotonic() >= self.off[ch]:
                self.coil[11 + ch] = self.hold[58 + ch] = 0
                del self.off[ch]

    def _modbus(self, c):
        t = self.trouble
        if t and self.writes >= t[0]:
            if t[1] == "drop":
                raise ConnectionError
            if t[1] == "mute":
                self._get(c, 8)
                time.sleep(1)
                raise ConnectionError
            c = Bent(c, t[1])
        self._motor()
        before = list(self.hold)
        super()._modbus(c)
        self._motor()
        if t and t[1] == "ignore":                 # 받았다고 답하고 투입량은 안 바꾼다
            self.hold[19:27] = before[19:27]


class Bent:
    def __init__(self, c, how):
        self.c, self.how, self.recv = c, how, c.recv

    def sendall(self, b):
        if self.how == "nostart" and b[1] == 5 and b[4]:
            raise ConnectionError
        if self.how == "crc":
            b = b[:-1] + bytes([b[-1] ^ 1])
        elif self.how == "reject":
            b = bytes([1, b[1] | 0x80, 2])
            b += base.x4.crc_modbus(b)
        self.c.sendall(b)


def fake_pump():
    p = Pump()
    p.off = {}
    p.coil, p.hold, p.inp = [0] * 60, [0] * 400, [0] * 36
    p.inp[0], p.inp[29] = 763, 0x110E
    p.inp[4:28] = [15664, 0] + [760 + (i * 7) % 6 for i in range(22)]
    p.hold[106:110], p.hold[146:148] = [0, 10, 10, 10], [755, 765]
    p.hold[80:84], p.hold[114:129] = [1] * 4, [10000] * 15
    p.hold[124] = 16666
    p.coil[31] = 1
    for c, (ml, n, a, b) in enumerate(((20.0, 10, 6, 15), (20.0, 10, 6, 15), (12.0, 6, 0, 5), (5.0, 4, 15, 18))):
        p.hold[2 + c], p.hold[10 + c], p.hold[32 + c] = 1, 3, n
        p.hold[19 + 2 * c:21 + 2 * c] = struct.unpack(">HH", struct.pack(">f", ml))
        p.hold[165 + 2 * c], p.hold[166 + 2 * c] = a << 8, b << 8 | 59
        p.hold[64 + c], p.hold[70 + c] = 10000, 10000
        for i in range(48):
            p.hold[175 + 48 * c + i] = 1000 * c + i
    p.hold[67], p.hold[73] = 300, 62980
    return p


def main():
    config.DATA_DIR = tempfile.mkdtemp(prefix="kamoer_test_")
    config.KAMOER_GAP_S, config.KAMOER_SAVE_S, config.KAMOER_TIMEOUT_S = 0, 0, 0.5
    import kamoer as k
    logs = []
    k.log = logs.append

    def use(p):
        config.KAMOER_HOST, config.KAMOER_PORT = "127.0.0.1", p.port
        return p

    def wait():
        for _ in range(800):
            if not k.state["busy"]:
                return
            time.sleep(0.01)
        raise SystemExit("작업이 끝나지 않는다")

    def read():
        k.refresh()
        wait()
        return k.state["data"]

    def save(ch, **new):
        """화면처럼: 지금 보이는 값을 기준으로 일부만 바꿔 보낸다."""
        b = {x: k.state["data"]["ch"][ch][x] for x in k.KEYS}
        r = k.api("POST", "/api/kamoer/set", {"ch": ch, "base": b, "new": dict(b, **new)})
        wait()
        return r

    print("[조회]")
    p = use(fake_pump())
    d = read()
    check(d["version"] == "1.1.14" and d["temp"] == 26.3 and d["auto"], "펌웨어·온도·운전 모드")
    check(d["ch"][3] == {"on": True, "ml": 5.0, "times": 4, "start": 15, "end": 18, "cycle": 1, "days": 3,
                         "cap": 30.0, "left": None, "cal": 16666, "plan": [], "running": False}, "4번 채널 — 0 아래로 내려간 잔량은 값으로 내지 않는다")
    check(d["ch"][0]["on"] is False and d["ch"][0]["left"] == 1000.0, "1번 채널 꺼짐·잔량")
    check(p.writes == 0, "조회는 한 바이트도 쓰지 않는다")

    raw = list(p.inp[4:28])
    want = k._temps(raw, *k.rwtime.now_tuple()[3:5])
    check((d["temps"], d["temp_hour"]) == want and d["temps"].count(None) >= 2 and d["limits"] == [25.5, 26.5] and len(d["temps"]) == 24,
          "온도 24개 — 안 채워진 자리(0·엉뚱한 수)는 비운다")
    slot = [600 + i for i in range(24)]           # i 번 칸 = (i-1)시 55분 기록
    t, h = k._temps(slot, 16, 2)
    check(h == 15 and t[23] == 11.6 and t[0] == 11.7 and t[7] == 10.0, "온도 순서 — 16:02 의 끝은 15:55 기록(16번 칸)")
    t, h = k._temps(slot, 23, 58)
    check(h == 23 and t[23] == 10.0 and t[0] == 10.1, "온도 순서 — 23:55 기록은 0번 칸")
    t, h = k._temps(slot, 0, 10)
    check(h == 23 and t[23] == 10.0, "온도 순서 — 자정 뒤")
    t, h = k._temps(slot, 15, 55)
    check(h == 14 and t[23] == 11.5 and t[0] is None and t.count(None) == 1, "55분 앞뒤에는 썼는지 모르는 칸을 비운다")
    valid, k.rwtime.clock_valid = k.rwtime.clock_valid, lambda: False
    check(read()["temps"] == [], "시계가 안 맞으면 온도 순서를 지어내지 않는다")
    k.rwtime.clock_valid = valid
    read()
    check(d["chem"] == [0, 10, 10, 10], "화학 간섭 방지 시간")

    print("[저장]")
    h0, c0 = list(p.hold), list(p.coil)
    r = save(0, ml=20.5)
    diff = [i for i in range(400) if p.hold[i] != h0[i]]
    check(r["ok"] and k.state["result"]["ok"] and k.state["data"]["ch"][0]["ml"] == 20.5, "투입량 저장·되읽기")
    check(set(diff) <= {19, 20}, "그 채널의 투입량 자리만 바뀐다 %s" % diff)
    check([i for i in range(60) if p.coil[i] != c0[i]] == [33, 34], "코일은 저장 요청만 바뀐다")
    save(0, ml=20.0)
    check(p.hold == h0, "되돌리면 처음과 완전히 같다")
    save(2, on=True, ml=7.7, times=2, start=8, end=11, cycle=4, days=0b1000001)
    c = k.state["data"]["ch"][2]
    check(k.state["result"]["ok"] and (c["on"], c["ml"], c["times"], c["start"], c["end"], c["cycle"], c["days"])
          == (True, 7.7, 2, 8, 11, 4, 65), "모든 항목을 한 번에")
    check(p.hold[169] == 8 << 8 and p.hold[170] == 11 << 8 | 59, "시각은 앱처럼 :00 과 :59 로 쓴다")
    check(k.state["data"]["ch"][3]["ml"] == 5.0 and p.hold[319:367] == h0[319:367], "4번 채널은 그대로")

    print("[막기]")
    n = p.writes
    for why, new in (("0.1 단위 아님", {"ml": 5.55}), ("1회 0.5 mL 미만", {"ml": 1.9}), ("0 mL", {"ml": 0}),
                     ("너무 큼", {"ml": 7000}), ("약수 아닌 횟수", {"times": 3}), ("횟수 0", {"times": 0}),
                     ("시작이 늦음", {"start": 19}), ("24시", {"end": 24}), ("요일 없음", {"cycle": 4, "days": 0}),
                     ("숫자 아님", {"ml": "5"}), ("참거짓을 숫자로", {"ml": True}), ("켜기 값 없음", {"on": 1}),
                     ("바뀐 것 없음", {})):
        r = save(3, **new)
        check(not r["ok"] and r["msg"], "거절 — %s: %s" % (why, r["msg"]))
    check(not k.set_channel({"ch": 4, "base": {}, "new": {}})[0], "없는 채널 거절")
    p.hold[35] = 2                                 # 그 사이 앱에서 4번 횟수를 바꿨다
    save(3, ml=6.0)
    check(not k.state["result"]["ok"] and "바뀌었" in k.state["result"]["msg"], "화면이 본 값과 다르면 중단")
    check(k.state["data"]["ch"][3]["times"] == 2, "새로 읽은 값을 보여 준다")
    check(p.writes == n, "막힌 요청은 한 바이트도 쓰지 않았다")

    p = use(fake_pump())
    read()
    r = save(3, ml=5000.0, times=1)
    check(not k.state["result"]["ok"] and "10분" in k.state["result"]["msg"] and p.writes == 0, "1회 10분을 넘기면 쓰지 않는다")

    print("[화학 간섭 방지·통]")
    h0 = list(p.hold)
    post = lambda path, **b: (k.api("POST", "/api/kamoer/" + path, b), wait())[0]
    check(post("chem", base=[0, 10, 10, 10], new=[0, 15, 15, 20])["ok"] and k.state["result"]["ok"]
          and p.hold[106:110] == [0, 15, 15, 20], "간섭 방지 시간 저장·되읽기")
    check([i for i in range(400) if p.hold[i] != h0[i]] == [107, 108, 109], "그 네 자리 말고는 그대로")
    n = p.writes
    for bad in ([0, 20, 20, 20], [0, 10, 10], [0, 10, 10, -1], [0, 10, 10, 5.5], None, [0, 15, 15, 20]):
        check(not post("chem", base=[0, 15, 15, 20], new=bad)["ok"], "거절 — 간섭 방지 %s" % bad)
    post("chem", base=[0, 10, 10, 10], new=[0, 1, 1, 1])
    check("바뀌었" in k.state["result"]["msg"] and p.writes == n, "화면이 본 값과 다르면 쓰지 않는다")
    check(post("bottle", ch=3, ml=250)["ok"] and k.state["result"]["ok"] and p.hold[67] == p.hold[73] == 2500
          and k.state["data"]["ch"][3]["left"] == 250.0, "통을 채우면 용량과 잔량이 같아진다")
    check(p.hold[64:67] == h0[64:67] and p.hold[70:73] == h0[70:73], "다른 통은 그대로")
    for bad in (0, 6553.6, "5", True, None):
        check(not post("bottle", ch=3, ml=bad)["ok"], "거절 — 통 용량 %r" % (bad,))

    print("[수동 투입]")
    config.KAMOER_POLL_S, config.KAMOER_RUN_GRACE_S = 0.1, 0.5
    p = use(fake_pump())
    read()
    for bad in (0, -1, 101, 1.5, "3", True, None):
        check(not post("dose", ch=0, ml=bad)["ok"], "거절 — 수동 투입 %r" % (bad,))
    check(not post("dose", ch=4, ml=1)["ok"] and p.writes == 0, "없는 채널 거절 — 아무것도 쓰지 않았다")
    r = k.api("POST", "/api/kamoer/dose", {"ch": 0, "ml": 1})
    time.sleep(0.5)
    st = k.api("GET", "/api/kamoer", {})
    check(st["run"] and st["run"]["ch"] == 0 and st["run"]["eta"] == 1000 and 0 < st["run"]["ms"] < 1000, "도는 동안 진행을 알려 준다")
    check(not k.dose({"ch": 0, "ml": 1})[0], "도는 동안 겹쳐 받지 않는다")
    wait()
    check(r["ok"] and k.state["result"]["ok"] and p.log == ((0, 1, 1000),) and not any(p.coil[11:15]), "한 번만 돌고 끝난다")
    check(k.state["run"] is None, "끝나면 진행 표시를 지운다")
    k.dose({"ch": 1, "ml": 50})
    time.sleep(0.5)
    r = k.api("POST", "/api/kamoer/stop", {})
    wait()
    check(r["ok"] and "정지를 확인" in k.state["result"]["msg"] and not any(p.coil[11:15]), "정지: %s" % k.state["result"]["msg"])
    p.coil[12] = 1                                 # 앱이나 기기 재시작 전에 켠 것
    k.dose({"ch": 0, "ml": 1})
    wait()
    check("이미 돌고" in k.state["result"]["msg"] and [x[0] for x in p.log] == [0, 1, 1], "다른 채널이 돌고 있으면 돌리지 않는다")
    check(k.api("POST", "/api/kamoer/stop", {})["ok"] and (wait() or not p.coil[12]) and k.state["result"]["ok"], "작업이 없을 때도 정지는 듣는다")
    p.coil[12] = 1
    config.KAMOER_GAP_S = 0.03
    k.refresh()
    k.stop()
    wait()
    config.KAMOER_GAP_S = 0
    check(not p.coil[12] and k.state["result"]["ok"], "조회 중에 누른 정지도 이어서 듣는다")
    p.stuck = True
    k.dose({"ch": 0, "ml": 1})
    wait()
    check("예정 시간이 지나도" in k.state["result"]["msg"] and not p.coil[11], "안 멈추면 정지를 보낸다")
    p = use(fake_pump())
    read()
    p.trouble = (1, "nostart")                     # 켜졌는데 그 답만 사라진다
    k.dose({"ch": 0, "ml": 30})
    wait()
    res = k.state["result"]
    check("답을 받지 못해" in res["msg"] and "정지를 확인" in res["msg"] and not any(p.coil[11:15]) and len(p.log) <= 1,
          "시작 명령의 답이 사라지면 멈추고 다시 켜지 않는다: %s" % res["msg"])
    p = use(fake_pump())
    read()
    k.dose({"ch": 0, "ml": 2})
    time.sleep(0.4)
    p.trouble = (0, "drop")                        # 도는 동안 연결이 끊겼다 돌아온다
    time.sleep(0.5)
    p.trouble = None
    wait()
    check(k.state["result"]["ok"] and p.log == ((0, 2, 2000),), "도는 중 잠깐 끊겨도 이어서 지켜본다: %s" % k.state["result"]["msg"])
    config.KAMOER_PORT = 1
    k.dose({"ch": 0, "ml": 1})
    wait()
    check("돌리지 않았습니다" in k.state["result"]["msg"], "접속 실패면 돌리지 않았다고 알린다")
    k.stop()
    wait()
    check("★정지를 확인하지 못했습니다" in k.state["result"]["msg"], "정지를 확인 못 하면 직접 보라고 한다")

    print("[보정]")
    p = use(fake_pump())
    read()
    check(not post("calsave", ch=3, ml=6)["ok"], "운전 없이 보정값을 저장하지 않는다")
    for bad in (0, 61, 1.5, None):
        check(not post("calrun", ch=3, secs=bad)["ok"], "거절 — 보정 시간 %r" % (bad,))
    post("calrun", ch=3, secs=1)
    check(k.state["result"]["ok"] and p.log == ((3, 0, 1000),) and k.state["cal"]["ch"] == 3, "정한 시간만 돈다")
    check(not post("calsave", ch=0, ml=0.8)["ok"] and not post("calsave", ch=3, ml=50)["ok"]
          and not post("calsave", ch=3, ml=0)["ok"], "다른 채널·말이 안 되는 양은 거절")
    h0 = list(p.hold)
    check(post("calsave", ch=3, ml=0.8)["ok"] and k.state["result"]["ok"] and p.hold[124] == 12500, "보정값 = 시간×10000/양")
    check([i for i in range(400) if p.hold[i] != h0[i]] == [124], "지금 속도 단계의 자리(124)만 바뀐다 — 앱의 125 가 아니다")
    check(k.state["cal"] is None and k.state["data"]["ch"][3]["cal"] == 12500, "끝나면 운전 기록을 지운다")
    k.cal_run({"ch": 3, "secs": 30})
    time.sleep(0.4)
    k.stop()
    wait()
    check(k.state["cal"] is None and not p.coil[14], "중간에 멈춘 운전으로는 보정하지 않는다")

    print("[고장]")
    for how, why in (("drop", "중간에 끊김"), ("crc", "깨진 응답"), ("reject", "펌프가 거부"), ("mute", "답이 없음")):
        p = use(fake_pump())
        read()
        p.trouble = (3, how)
        save(3, ml=6.0)
        res = k.state["result"]
        check(not res["ok"] and "알 수 없습니다" in res["msg"] and k.state["busy"] is None, "%s → 실패로 알린다: %s" % (why, res["msg"]))
        check(p.writes <= 4, "%s — 스스로 다시 쓰지 않는다(%d번)" % (why, p.writes))
    p = use(fake_pump())
    read()
    p.trouble = (0, "ignore")
    save(3, ml=6.0)
    check(not k.state["result"]["ok"] and "되읽은 값이 다릅니다" in k.state["result"]["msg"], "받았다고 하고 안 바꾸면 되읽기가 잡는다")
    check(k.state["data"]["ch"][3]["ml"] == 5.0, "화면에는 펌프의 실제 값")
    p.trouble = None
    p.close()
    at = k.state["at"]
    config.KAMOER_PORT = 1
    read()
    check("접속하지 못했" in k.state["error"] and k.state["at"] == at and k.state["data"], "접속 실패 — 옛 값과 읽은 시각은 남는다")

    p = use(fake_pump())
    read()
    config.KAMOER_PORT = 1
    save(3, ml=6.0)
    check(k.state["result"]["msg"].endswith("쓰지 않았습니다") and p.writes == 0, "쓰기 전에 실패하면 쓰지 않았다고 알린다")

    print("[사용자 지정 계획]")
    p = use(fake_pump())
    read()

    def plan(ch, entries, **new):
        b = {x: k.state["data"]["ch"][ch][x] for x in k.PLAN_KEYS}
        r = k.api("POST", "/api/kamoer/plan", {"ch": ch, "base": b, "new": dict(b, plan=entries, **new)})
        wait()
        return r

    def mode(auto):
        r = k.api("POST", "/api/kamoer/mode", {"auto": auto, "base": k.state["data"]["ch"]})
        wait()
        return r

    h0, c0 = list(p.hold), list(p.coil)
    plan(0, [[1290, 3], [485, 1]], on=True, cycle=2)
    diff = {i: p.hold[i] for i in range(400) if p.hold[i] != h0[i]}
    check(k.state["result"]["ok"] and diff == {148: 2 << 8, 2: 2, 175: 8 << 8 | 5, 176: 21 << 8 | 30, 199: 1, 200: 3},
          "시간순으로 저장하고 그 채널의 계획·개수·주기만 바뀐다 %s" % diff)
    check([i for i in range(60) if p.coil[i] != c0[i]] == [28, 33, 34], "켜짐과 저장 요청 코일")
    d = k.state["data"]
    check(d["ch"][0]["plan"] == [[485, 1], [1290, 3]] and d["auto"] and d["ch"][0]["ml"] == 20.0, "되읽은 계획 — 방식과 자동 설정은 그대로")
    full = [[i * 60 + 7, i + 1] for i in range(24)]
    plan(3, full)
    check(k.state["result"]["ok"] and k.state["data"]["ch"][3]["plan"] == full and p.hold[151] == 24 << 8, "24개를 채워도 저장하고 읽는다")
    check(k.state["data"]["ch"][0]["plan"] == [[485, 1], [1290, 3]] and p.hold[175 + 48:175 + 144] == h0[175 + 48:175 + 144], "다른 채널의 계획은 그대로")
    plan(3, [[600, 5]])
    check(p.hold[151] == 1 << 8 and k.state["data"]["ch"][3]["plan"] == [[600, 5]], "줄이면 개수로 끊는다")
    n = p.writes
    for why, e, new in (("25개", [[i, 1] for i in range(25)], {}), ("같은 시각", [[60, 1], [60, 2]], {}), ("소수", [[60, 1.5]], {}),
                        ("0 mL", [[60, 0]], {}), ("24시", [[1440, 1]], {}), ("참거짓", [[60, True]], {}), ("형식", [[60]], {}),
                        ("요일 없음", [[60, 1]], {"cycle": 4, "days": 0}), ("바뀐 것 없음", [[600, 5]], {})):
        r = plan(3, e, **new)
        check(not r["ok"] and r["msg"], "거절 — %s: %s" % (why, r["msg"]))
    plan(3, [[600, 500]])
    check("10분" in k.state["result"]["msg"] and p.writes == n, "1회 10분을 넘기면 쓰지 않는다")
    p.hold[199 + 144] = 6                          # 그 사이 앱에서 양을 바꿨다
    plan(3, [[600, 7]])
    check("바뀌었" in k.state["result"]["msg"] and p.writes == n, "화면이 본 계획과 다르면 중단")
    p.hold[199 + 144] = 7
    mode(False)
    check("바뀌었" in k.state["result"]["msg"] and p.writes == n and p.hold[148] == 2 << 8, "전환도 화면이 본 계획과 다르면 중단")
    h0 = list(p.hold)
    mode(False)
    check(k.state["result"]["ok"] and p.hold[148] == 2 << 8 | 1 and [i for i in range(400) if p.hold[i] != h0[i]] == [148],
          "사용자 지정으로 전환 — 1번 채널의 계획 개수를 지킨다")
    check(k.state["data"]["auto"] is False, "바뀐 방식을 보여 준다")
    plan(0, [[485, 2]])
    check(p.hold[148] == 1 << 8 | 1, "1번 채널 계획을 고쳐도 방식은 그대로")
    save(0, ml=21.0)
    check(k.state["result"]["ok"] and p.hold[148] == 1 << 8 | 1 and k.state["data"]["ch"][0]["ml"] == 21.0, "사용자 지정 방식에서도 자동 설정을 미리 고친다")
    n = p.writes
    mode(False)
    check("이미" in k.state["result"]["msg"] and p.writes == n, "같은 방식이면 쓰지 않는다")
    mode(True)
    check(k.state["result"]["ok"] and p.hold[148] == 1 << 8 and k.state["data"]["auto"], "자동으로 되돌린다")
    p.hold[151] = 99 << 8
    n = p.writes
    check(read()["ch"][3]["plan"] is None, "뜻 없는 계획 개수는 읽을 수 없음으로")
    mode(False)
    check("읽을 수 없습니다" in k.state["result"]["msg"] and p.writes == n, "켜진 채널의 계획을 모르면 전환하지 않는다")
    check(not k.set_mode({"auto": 1, "base": [{}] * 4})[0] and not k.set_mode({"auto": True})[0], "형식이 틀린 전환 거절")

    print("[요청 겹침·설정 파일]")
    p = use(fake_pump())
    config.KAMOER_GAP_S = 0.05
    k.refresh()
    t0 = time.time()
    st = k.api("GET", "/api/kamoer", {})
    check(st["busy"] == "read" and time.time() - t0 < 0.05, "통신 중에도 상태 조회는 바로 답한다")
    check(not k.save_settings({"port": 5})[0], "통신 중에는 주소를 바꾸지 않는다")
    b = {x: k.state["data"]["ch"][0][x] for x in k.KEYS}
    check(not k.set_channel({"ch": 0, "base": b, "new": dict(b, ml=30.0)})[0], "통신 중에는 저장을 겹쳐 받지 않는다")
    wait()
    config.KAMOER_GAP_S = 0
    for bad in ({"host": "a b"}, {"host": ""}, {"port": 0}, {"port": "8899"}, {"names": ["a"]}, {"names": ["", "b", "c", "d"]}):
        check(not k.save_settings(bad)[0], "접속 설정 거절 %s" % bad)
    check(k.save_settings({"names": ["가", "나", "다", "라"]})[0] and k.state["data"], "이름만 바꾸면 읽은 값은 남는다")
    check(k.save_settings({"host": "10.0.0.9"})[0] and k.state["data"] is None and k.settings()["names"][0] == "가",
          "주소를 바꾸면 옛 펌프 값은 지운다")
    import archive
    check("kamoer.json" in archive.CONFIG_FILES and not archive._validate("kamoer.json", {"host": "x"})[0]
          and archive._validate("kamoer.json", k.settings())[0], "설정 백업에 들어가고 복원 때 검증한다")
    check(k.api("POST", "/api/kamoer/x", {}) is None and k.api("GET", "/api/kamoer/set", {}) is None, "모르는 경로는 404")
    print("ALL PASS" if not FAILS else "실패 %d건: %s" % (len(FAILS), FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
