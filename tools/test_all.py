#!/usr/bin/env python3
"""하드웨어 없이 도는 테스트를 전부 동시에 돌린다 — python3 tools/test_all.py [-v]

실패한 것은 출력을 모두, 통과한 것은 요약만 보인다(-v 면 모두). 하나라도 실패하면 종료 코드 1.
"""
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = [["test_measure_sim.py", "--part", str(n)] for n in (1, 2, 3, 4)]
JOBS += [["test_archive.py"], ["test_kamoer_x4.py"], ["test_kamoer_web.py"]]


def main():
    t0 = time.time()
    run = []
    for job in JOBS:
        out = tempfile.TemporaryFile()
        p = subprocess.Popen([sys.executable, os.path.join(HERE, job[0])] + job[1:],
                             stdout=out, stderr=subprocess.STDOUT)
        run.append((" ".join(job), p, out))
    bad = total = 0
    for name, p, out in run:
        code = p.wait()
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
        n = text.count("  [PASS] ") + text.count("  [FAIL] ")
        total += n
        bad += code != 0
        if code or "-v" in sys.argv:
            print(text)
        print("%s %s — 검사 %d건" % ("실패" if code else "통과", name, n))
    print("%s — 검사 %d건, %.0f초" % ("FAILURES" if bad else "ALL PASS", total, time.time() - t0))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
