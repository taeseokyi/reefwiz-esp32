# 기준(ref) dKH 가 **언제 정해졌고 얼마나 묵었나** — `/data/ref_cal.json` 의 단일 창구.
#
# 기준값 자체는 측정기 EEPROM 에 있다. 여기 있는 것은 그 값의 나이뿐이라, 이 파일이 없거나
# 틀려도 측정에는 영향이 없다(모든 진입점이 예외를 삼킨다).
#   {"at": "YYYY-MM-DD HH:MM:SS" | "YYYY-MM-DD HH"(dkh.dat 에서 채운 것), "ref_kh", "tank_dkh",
#    "flat", "check": {"day": "YYYY-MM-DD", "ref_kh"} | null}
#   check = 재교정 없이 한나로 확인해 '오차 없음'이었던 날. 새로 교정하면 지워진다.
#
# ★설정 백업(archive.CONFIG_FILES)에 넣지 않는다: 실제 값은 측정기 쪽이라 기록만 옛것으로
#   되돌리면 둘이 어긋난다.
# ★경과일·문구를 화면이 아니라 여기서 만든다 — 대시보드와 정비페이지가 다른 말을 하지 않는다.
import json
import os

import config
import dkh_dat
import rwtime

FILE = config.DATA_DIR + "/ref_cal.json"
_EPS = 0.0015            # 기록은 소수 3자리 — 반올림 차이는 같은 값으로 본다


def load():
    try:
        with open(FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(rec):
    try:
        tmp = FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.rename(tmp, FILE)
        return True
    except OSError as e:
        print("[경고] ref_cal.json 저장 실패: %r" % e)
        return False


def record(at, ref_kh, tank_dkh, flat):
    """교정 완료를 기록한다. 이전 한나 확인은 옛 기준값에 대한 것이므로 지운다."""
    return _save({"at": at, "ref_kh": round(ref_kh, 3), "tank_dkh": round(abs(tank_dkh), 3),
                  "flat": bool(flat), "check": None})


def backfill():
    """기록이 없으면 dkh.dat(보관분 → 최근분)에서 ref 가 마지막으로 바뀐 줄을 찾아 채운다.
    채웠으면 그 시각, 아니면 None. 한 줄씩 읽어 힙을 쓰지 않는다."""
    if load():
        return None
    prev = found = None
    for p in (config.ARCHIVE_DIR + "/dkh.dat", config.DATA_DIR + "/dkh.dat"):
        try:
            with open(p) as f:
                for ln in f:
                    row = dkh_dat.parse(ln)
                    if not row or row["is_error"] or not row["date"]:
                        continue
                    if prev is not None and abs(row["ref_kh"] - prev) > _EPS:
                        found = row
                    prev = row["ref_kh"]
        except OSError:
            pass
    if not found:
        return None
    at = "%s %02d" % (found["date"], found["hh"])
    return at if record(at, found["ref_kh"], found["tank_kh"], found["is_flat"]) else None


def _valid_day(day):
    """시계를 맞춘 뒤의 날짜면 서수, 아니면 None(부팅 기본 2000-01-01 등)."""
    o = dkh_dat.day_ordinal(day) if isinstance(day, str) else None
    return o if o is not None and int(day[:4]) >= rwtime.CLOCK_VALID_YEAR else None


def set_check(day, ref_now, today=None):
    """한나 확인(오차 없음) — 경과일을 그 날부터 다시 센다. 장비는 건드리지 않는다."""
    now_o, o = _valid_day(today or rwtime.date_str()), _valid_day(day)
    if now_o is None:
        return False, "기기 시각이 아직 맞지 않습니다(NTP 대기) — 잠시 뒤 다시 하세요"
    if o is None:
        return False, "날짜 형식이 아닙니다(YYYY-MM-DD)"
    if o > now_o:
        return False, "미래 날짜는 넣을 수 없습니다"
    if ref_now is None:
        return False, "기준(ref) 값이 아직 없습니다 — 측정이 한 번 끝난 뒤 하세요"
    rec = load()
    cal_o = _valid_day((rec.get("at") or "")[:10])
    if cal_o is not None and o < cal_o:
        return False, "마지막 교정(%s)보다 앞선 날짜입니다" % rec["at"][:10]
    rec["check"] = {"day": day, "ref_kh": ref_now}
    if not _save(rec):
        return False, "저장 실패"
    return True, "%s 한나 확인으로 기록 — 이 날부터 다시 셉니다(기준값은 그대로)" % day


def clear_check():
    rec = load()
    if not rec.get("check"):
        return False, "취소할 한나 확인 기록이 없습니다"
    rec["check"] = None
    if not _save(rec):
        return False, "저장 실패"
    return True, "한나 확인 취소 — 교정일 기준으로 다시 셉니다"


def _md(day):
    return "%d/%d" % (int(day[5:7]), int(day[8:10]))


def status(ref_now, today=None):
    """화면용 상태. ref_now = 최근 측정이 쓴 기준값(dkh_latest.json 의 ref_kh).
    short = 대시보드 카드, long = 정비페이지, warn = 경고색으로 그릴 것인가."""
    rec = load()
    chk = rec.get("check") or None
    at = rec.get("at") or ""
    base = chk or (rec if at else None)
    out = {"ref_kh": ref_now if ref_now is not None else (base or {}).get("ref_kh"),
           "cal_at": at or None, "check_day": chk["day"] if chk else None,
           "days": None, "due": False, "warn": True, "warn_days": config.REF_CHECK_DAYS}
    now_o = _valid_day(today or rwtime.date_str())
    if base and ref_now is not None and abs(ref_now - base["ref_kh"]) > _EPS:
        # 콘솔로 바꿨거나, setref 뒤 교정이 중간에 끊겨 EEPROM 만 바뀐 경우
        out["short"] = out["long"] = "기록과 다름 · 교정 시각 불명"
        return out
    day = chk["day"] if chk else at[:10]
    o = _valid_day(day)
    if o is None:
        out["short"] = out["long"] = "교정 시각 불명"
        return out
    what = "한나 확인" if chk else "교정"
    if now_o is None:                       # 지금 시각을 모른다 — 날짜는 맞지만 셀 수 없다
        age = "경과일 계산 대기"
        out["warn"] = False
    else:
        out["days"] = n = max(0, now_o - o)
        age = "%d일 전" % n if n else "오늘"
        out["due"] = out["warn"] = n >= config.REF_CHECK_DAYS
    tail = ""
    if not chk and rec.get("flat") is False:
        tail += " · 평탄 미도달"
    if out["due"]:
        tail += " · 한나 확인 권장"
    cal = (at[:16] if len(at) > 13 else at + "시") if _valid_day(at[:10]) is not None else "시각 불명"
    out["short"] = "%s %s · %s%s" % (_md(day), what, age, tail)
    out["long"] = ("%s 한나 확인 · %s (교정 %s)%s" % (day, age, cal, tail) if chk
                   else "%s 교정 · %s%s" % (cal, age, tail))
    return out
