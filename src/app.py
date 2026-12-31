# reefwiz-esp32 앱 — WiFi/NTP → 웹서버(스레드) → 스케줄 루프(메인 스레드).
# ★2026-09-24: 부팅 진입점 main.py 는 이제 webota 범용 런처다(WiFi 최소 접속 → 원격 배포 서버
#   :8266 → `import app; app.main()`). 이 파일은 import 해도 돌지 않는다 — 런처가 main() 을
#   부른다. 앱이 죽어도 원격 배포 서버는 살아 있다(상세: README '원격 배포').
# Windows 작업 스케줄러 + dkh_server 폴러의 역할을 이 루프 하나가 맡는다:
#   - 측정 회차(schedule.measure_hours — 기본 5·13·21시)마다 측정 1회 → 오버라이드 확인
#   - 도저 조정 회차(기본 13시)는 도저 자동 조정(--slot-adjust 상당)까지
#   - 도징기 시계 동기는 장치별 시각(devices sync_hours — 기본 0시)에 순회 실행
#   - 웹 POST 오버라이드는 이벤트로 즉시 적용(종전 5분 폴링보다 빠름)
#   - 조치 작업(ops.run_pending_job)은 측정과 겹치지 않게 이 루프에서만 실행
# ★회차·동기 시각은 정비페이지에서 바꾼다(파일 우선, config 폴백) — 루프가 매 틱 읽으므로
#   저장하면 다음 틱부터 적용된다.
# ★스레드 배치(3개):
#   - 메인(이 루프): 측정·스케줄·조치 잡. UART/HC-05 를 만지는 것은 여기뿐. WDT 는 이 루프의
#     진행만 감시한다(다른 스레드는 feed 하지 않는다).
#   - webserver: LAN 웹/API(자가 치유 리스너).
#   - netmaint: WiFi 접속/재접속·AP 폴백·NTP 동기. ★WiFi 를 측정 스레드에서 **완전히 분리**해
#     WiFi 에 어떤 오류가 나도 측정이 멈추지 않게 한다(2026-08-26 사용자 요구). 메인은 WiFi 를
#     직접 만지지 않고 state.ntp_done/wifi_connected 플래그만 읽는다.
# ★온보드 RGB LED(GPIO48)로 상태를 표시한다 — 평상시 소등, 경고 시 앰버/치명 시 빨강 깜빡.
import gc
import os
import time

import archive
import config
import datalog
import devices
import doser
import link
import measure
import netmaint
import ops
import refcal
import rwtime
import schedule
import state
import statusled
import version
import watchdog
import webserver


def _ensure_dirs():
    for d in (config.DATA_DIR,):
        try:
            os.mkdir(d)
        except OSError:
            pass


def _update_led(blink_on):
    """상태 → RGB LED. 우선순위: 치명(RED 깜빡) > 보류(BLUE 상시) > 경고(AMBER) > 정상(OFF).
    치명 = 측정이 안 됨/위협받음: 에러 래치 · 링크 동결 · 시각 미동기(자동측정 게이트 닫힘) ·
           ★BT 대상 미검증(측정 장비에 못 붙음 = 측정 불가).
    보류 = **의도적으로** 정시 측정을 멈춰 둔 상태(정비·수질 안정화). 고장이 아니므로 빨강이
           아니지만, 현장에서 '왜 측정을 안 하지'를 바로 알 수 있어야 해 소등도 아니다.
    경고 = 측정은 계속되지만 저하: WiFi 끊김/AP(대시보드 접근만 불가, 측정과 무관).
    ★보류가 경고보다 위다: 앰버는 '측정은 계속됨'이라는 뜻이라 보류 중에 켜면 거짓말이 된다."""
    critical = False
    warning = False
    hold = False
    try:
        if datalog.last_dat_is_error():          # 에러 래치(프로브 보호로 측정 정지)
            critical = True
        if not state.ntp_done:                   # 시각 미확보 → 정시 측정 게이트 닫힘
            critical = True
        lk = link.get_if_created()
        if lk is not None and lk.frozen:         # BT 신원 불일치 — 명령 차단
            critical = True
        if lk is not None and lk.target is None:
            critical = True                      # ★BT 대상 미검증 = 측정 불가 → 치명(원격 꺼짐/전환 실패)
        if not state.wifi_connected or state.ap_active:
            warning = True                       # WiFi/대시보드 접근 불가(측정과는 무관) → 경고
        if schedule.hold_status().get("active"):
            hold = True                          # 의도된 측정 보류(정비·안정화)
    except Exception:
        pass
    statusled.render(critical, warning, blink_on, hold)


def main():
    _ensure_dirs()
    # ★부팅 첫 줄은 '무엇이 올라와 있는가' — 로그를 뒤에서 읽을 때 그 아래 기록이 어느
    #   판의 것인지 이 한 줄로 확정된다(재배포가 잦아 판이 자주 바뀐다).
    datalog.log("[boot] %s" % version.line())
    # ★재부팅 원인 로깅(2026-08-26) — 정전/수동인지 **WDT 리셋(=행 발생)**인지 사후 구분.
    #   종전엔 아무 원인 기록이 없어 재부팅 사유를 알 수 없었다.
    try:
        import machine
        rc = machine.reset_cause()
        wdt_rc = getattr(machine, "WDT_RESET", None)
        datalog.log("[boot] reset_cause=%s%s" % (rc, " ★WDT 리셋(행 발생)" if rc == wdt_rc else ""))
    except Exception:
        pass
    # 장기 저장소 — 디렉토리 확보 후 용량 백스톱을 한 번 돌린다(부팅 시 정리).
    # 실패해도 그냥 진행한다: 아카이브는 '있으면 좋은' 것이고 측정을 막지 않는다.
    if archive.ensure():
        archive.guard()
        archive.snapshot("boot")        # 부팅 시점 설정을 이력에 남긴다(값이 튀면 되돌릴 근거)
        st = archive.status()
        print("[archive] %s — %dKB 보관, 플래시 여유 %s KB"
              % (st["dir"], st["bytes"] // 1024, st["free_kb"]))
    # 기준(ref) 교정 시각 기록이 없으면 dkh.dat 이력에서 한 번 채운다(표시용 — 실패해도 진행).
    try:
        at = refcal.backfill()
        if at:
            datalog.log("[boot] 기준(ref) 교정 시각을 이력에서 채움 — %s시" % at)
    except Exception as e:
        datalog.log("[경고] 기준(ref) 교정 시각 채우기 실패: %r" % e)
    # 상태 LED 준비(평상시 소등) + 부팅 확인 점멸.
    statusled.init()
    statusled.boot_blip()
    # ★웹서버를 먼저 올린다: WiFi 가 안 붙어도 AP 모드(reefwiz-setup, webota 가 올린다)에서 대시보드가 떠야
    #   현장에서 공유기를 바꿀 수 있다(LAN 전용 기기의 유일한 백도어).
    webserver.start()
    # ★원격 배포(webota) 가드 — 측정 중·모터 구동 중·회차 임박이면 배포 확정과 리셋을 막는다.
    #   리셋은 회차를 깨고, 다음 회차 직전 리셋은 그 회차를 통째로 건너뛰게 한다. 파일 API
    #   (조회·수정·삭제)는 가드를 거치지 않는다. 급하면 클라이언트 --force.
    try:
        import webota
        webota.set_guard(lambda: ops.guard_measure(120, "배포·리셋")[:2])
    except ImportError:
        pass                                   # 런처 없이 돌 때(옛 배치·PC) — 가드만 없다
    # ★WiFi 접속·NTP 동기는 netmaint 스레드가 비동기로 맡는다 — 메인(측정) 루프는 WiFi 를
    #   직접 만지지 않아, WiFi 에 어떤 오류가 나도 측정이 멈추지 않는다(사용자 요구 2026-08-26).
    #   시각 게이트(state.ntp_done)는 netmaint 가 최초 NTP 동기에 성공하면 열린다.
    netmaint.start()

    # ★부팅 시 자동 연결 — 운영자가 아무것도 누르지 않아도 붙는다.
    #   측정기를 기본 대상으로 잡아 두면 정시 회차가 전환 없이 바로 시작하고, 정비
    #   페이지도 부팅 직후부터 "BT: 측정 장비"로 보인다. 실패해도 그냥 진행한다 —
    #   측정·도저가 각자 필요할 때 다시 붙으므로(link.acquire) 여기서 막을 이유가 없다.
    # ★정비 스위치(2026-08-28): `/data/no_boot_bt` 파일이 있으면 부팅 자동 연결을 건너뛴다.
    #   부팅 전환은 HC-05 의 BIND 주소를 측정기로 **덮어쓰므로**, 시리얼로 다른 대상을 붙여
    #   시험하는 중이면 그 설정이 매 재부팅마다 지워진다. 현장 진단·수동 실험용 탈출구다.
    #   (파일을 지우면 다음 부팅부터 원래대로 자동 연결한다.)
    try:
        os.stat(config.DATA_DIR + "/no_boot_bt")
        print("[bt] 부팅 자동 연결 건너뜀 — /data/no_boot_bt 존재(정비 모드)")
    except OSError:
        try:
            lk, err = link.acquire("meas", log=datalog.log)
            print("[bt] 부팅 자동 연결: %s" % ("측정 장비 확인됨" if lk else err))
        except Exception as e:
            print("[bt] 부팅 자동 연결 예외(무시하고 진행): %r" % e)

    last_meas_slot = None      # (y, m, d, hour) — 회차당 1회 보장
    last_sync_slot = {}        # 도징기 id → 마지막 시계 동기 슬롯(장치별 회차당 1회)
    last_guard_day = rwtime.date_str()   # 아카이브 용량 백스톱 하루 1회 실행 추적
    blink = False              # LED 깜빡임 위상(치명 경고용) — 매 틱 토글
    last_ntp_wait_slot = None  # 시각 미동기로 대기 중이라고 알린 회차(회차당 1회 로그)
    last_err = None            # 루프 예외 — 같은 예외는 묶어서(매 틱 2초마다 쌓이지 않게)
    err_n = 0
    print("[main] scheduler start — measure hours %s, doser slot %02dh"
          % (schedule.measure_hours(), schedule.doser_slot_hour()))

    # ★워치독은 부팅이 끝난 여기서 켠다(부팅 중 WiFi/NTP 지연 오작동 방지). 이후 이 루프와
    #   측정·링크의 장기 블로킹 루프가 feed 한다(webserver 스레드는 feed 하지 않는다).
    watchdog.enable()

    while True:
        watchdog.feed()                        # 루프가 도는 한 살아 있다는 신호
        try:
            # 조치 작업(측정·정리·명령·링크 점검 등) — UART 는 이 스레드에서만 만진다.
            # ★WiFi/NTP 는 netmaint 스레드가 맡는다 — 이 루프는 WiFi 를 만지지 않는다(측정 격리).
            ops.run_pending_job()

            # 웹 오버라이드 즉시 적용 — 도저도 같은 HC-05 를 쓰므로
            # (전환은 doser.send_cmd 안에서) 측정 중에는 건드리지 않는다.
            if state.override_pending and not state.measuring:
                state.override_pending = False
                try:
                    doser.check_override()
                except Exception as e:
                    datalog.log("[오버라이드] 적용 예외: %r — 다음 회차 재시도" % e)

            t = rwtime.now_tuple()
            # ★ntp_done 조건: NTP 미동기화면 정시 측정을 하지 않는다 — ESP32 는 2000-01-01 로
            #   부팅하므로 시각이 무의미하고, 엉뚱한 시간에 측정이 돌면 시료·시약을 낭비한다.
            #   (수동 측정은 조치 도구로 언제든 가능 — 그건 운영자 의도가 명확하다.)
            # ★측정 보류(정비 래치) — 만료 검사가 먼저다(만료면 여기서 자동 해제된다).
            held, released = schedule.hold_check()
            if released:
                datalog.log("[보류] 만료 — 측정 보류 자동 해제(시작 %s / 사유: %s)"
                            % (released.get("since"), released.get("reason") or "없음"))

            # 판정은 schedule.measure_gate 한 곳에 있다(슬롯 소비 규칙이 경우마다 다르다).
            action, slot = schedule.measure_gate(t, last_meas_slot, state.ntp_done, held)
            if action == "skip_hold":
                # 슬롯을 **소비한다** — 보류를 푸는 순간 지나간 회차가 튀어나오면 안 된다.
                # dkh.dat 에는 아무것도 쓰지 않는다(에러 래치와 달리 고장이 아니다).
                last_meas_slot = slot
                hs = schedule.hold_status()
                datalog.log("[보류] %d시 회차 건너뜀 — 측정 보류 중(%s / 해제 %s)"
                            % (t[3], hs.get("reason") or "사유 없음", hs.get("until") or "수동"))
            elif action == "wait_ntp":
                # ★흔적을 남긴다(2026-10-26 v1.12.1) — 종전엔 이 경로가 로그 한 줄 없이 회차를
                #   기다려, 10-25 21시 회차가 '사라진' 이유를 사후에 가릴 수 없었다. 슬롯은 소비하지
                #   않는다(시각이 맞으면 같은 회차 안에서 바로 시작). 회차당 한 번만 적는다.
                if last_ntp_wait_slot != slot:
                    last_ntp_wait_slot = slot
                    datalog.log("[시각] %d시 회차 대기 — NTP 미동기(게이트 닫힘, 상태등 빨강)."
                                " WiFi=%s · 시각이 맞으면 이 회차 안에서 시작한다"
                                % (t[3], "접속" if state.wifi_connected else "끊김"))
            elif action == "run":
                last_meas_slot = slot
                state.measuring = True
                try:
                    measure.run_once()         # 에러 래치·기록·JSON 갱신 포함
                except Exception as e:
                    datalog.log("[main] 측정 예외: %r" % e)
                finally:
                    state.measuring = False
                    # ★긴 회차가 다음 회차를 잡아먹지 않게 종료 시각의 슬롯도 소비한다.
                    #   회차 간격을 2시간까지 좁힐 수 있으므로(2026-08-21) 05시 회차가
                    #   07:30 에 끝나면 07시 회차가 곧바로 이어 시작되는 경우가 생긴다.
                    #   지나간 회차는 건너뛰는 것이 맞다 — 연속 측정은 시약 낭비다.
                    last_meas_slot = schedule.slot_of(rwtime.now_tuple())
                try:
                    # 매 측정 후 오버라이드 확인 + 13시 회차만 자동 조정. ★수동 우선 규칙
                    #   (새 오버라이드를 적용한 회차는 자동 조정 생략)은 doser 쪽에 있다 —
                    #   원본 doser_adjust.main() 의 순서를 그대로 옮긴 것.
                    doser.post_measure(t[3])
                except Exception as e:
                    datalog.log("[main] 도저 예외: %r" % e)

            # 도징기 시계 동기 — 장치별 시각(devices sync_hours)에 회차당 1회.
            # ★도저는 자체 타이머로 도징한다: 시계가 밀리면 도징 시각이 어긋난다(원본
            #   스케줄러 작업 set_time.py doser 가 하던 일). 도징기가 여러 대일 수 있어
            #   장치별로 돌린다(2026-08-21) — 명령·값이 전 도징기 동일하므로 자동 전환 허용.
            # ★측정 중에는 미룬다: 전환이 측정 명령을 다른 장비로 보낼 수 있고, 애초에
            #   select_target 이 거부한다. 측정이 끝난 뒤 같은 슬롯 안이면 그때 실행된다.
            # ★ntp_done 게이트: 시각이 안 맞는 상태로 보내면 도저 시계를 2000-01-01 로
            #   **망친다** — 동기를 건너뛰는 것보다 나쁘다.
            # ★시각을 다시 읽는다 — 위 t 는 측정 전에 잡은 값이라 회차가 몇 시간 걸린 뒤엔
            #   낡았다(05시 회차가 07:30 에 끝나면 t[3]=5 다).
            if state.ntp_done and not state.measuring:
                tn = rwtime.now_tuple()
                slot_now = schedule.slot_of(tn)
                for dev in devices.dosers():
                    if tn[3] not in dev["sync_hours"]:
                        continue
                    if last_sync_slot.get(dev["id"]) == slot_now:
                        continue
                    last_sync_slot[dev["id"]] = slot_now
                    try:
                        doser.sync_clock(dev["id"])
                    except Exception as e:
                        datalog.log("[main] %s 시계 동기화 예외: %r" % (dev["name"], e))

            # 하루 1회 용량 백스톱(자정 이후 첫 틱). ★NTP 재동기는 netmaint 스레드가 맡는다.
            # ★측정 중에는 미룬다: 21시 회차는 자정을 넘겨 끝날 수 있다.
            if rwtime.date_str() != last_guard_day and not state.measuring:
                last_guard_day = rwtime.date_str()
                try:
                    archive.guard()    # 로그·아카이브 용량 백스톱
                except Exception as e:
                    datalog.log("[main] 아카이브 백스톱 예외: %r" % e)

            # ★웹서버 생존 관측(2026-08-26) — 자가 치유 리스너가 유휴에도 하트비트를 갱신한다.
            #   오래 멎으면 리스너가 막힌 것이라 경고를 남긴다(자가 치유가 곧 되살리지만,
            #   반복되면 운영자가 원인을 봐야 한다). 재시작은 하지 않는다 — 살아 있는(막힌)
            #   스레드를 죽일 수단이 _thread 에 없어 이중 바인드 위험만 키운다.
            age = webserver.alive_age()
            if age is not None and age > config.WEB_HEARTBEAT_STALE_S:
                datalog.log("[main] ★웹서버 하트비트 %ds 정지 — 리스너 이상 의심" % int(age))
        except Exception as e:
            # ★로그에 남긴다(2026-10-26 v1.12.1) — 종전엔 print 뿐이라 시리얼을 안 보고 있으면
            #   루프가 매 틱 예외로 게이트에 못 미치는 상태를 알 길이 없었다(측정만 영영 안 됨).
            #   같은 예외가 반복되면 첫 번째와 150틱(약 5분)마다 한 번만 적는다.
            r = repr(e)
            if r != last_err:
                last_err, err_n = r, 0
            err_n += 1
            if err_n == 1 or err_n % 150 == 0:
                datalog.log("[main] 루프 예외%s: %s" % ((" x%d" % err_n) if err_n > 1 else "", r))
            else:
                print("[main] loop error: %s" % r)
        # 상태 LED 갱신(평상시 소등, 경고/치명 시 점등) — 예외와 무관하게 항상 반영.
        blink = not blink
        _update_led(blink)
        # ★단편화 예방(2026-08-26) — 상시 가동 + 웹/측정 할당의 누적 단편화를 매 틱 회수한다.
        #   SPIRAM 8MB 라 비용은 무시할 수준이고, 측정 종료 직후 틱에서 큰 리스트도 회수된다.
        gc.collect()
        time.sleep(2)                          # 조치 요청 반응성(웹 버튼 → 최대 2s)
