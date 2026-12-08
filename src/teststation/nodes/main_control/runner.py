"""Main-Control 用來跑一份計畫的外殼:``python -m ...runner <plan.py> [args...]``。

計畫照常以 ``__main__`` 執行(跟手動 ``uv run python plans/x.py`` 一模一樣),
外殼只多做一件事:stdin 收到一行 ``abort`` 就讓主執行緒收到 ``KeyboardInterrupt``,
等同按了 Ctrl+C —— 計畫的 ``except KeyboardInterrupt`` / ``finally``(關電源輸出)照樣會跑。

為什麼不直接對子行程送 Ctrl+C:Windows 上 ``CTRL_C_EVENT`` 只能送給整個 console,
會連 UI 起的其他 node 一起打死;``CTRL_BREAK_EVENT`` 不會變成 ``KeyboardInterrupt``,
計畫的 ``finally`` 根本跑不到。

**``time.sleep`` 會被換掉。** ``_thread.interrupt_main()`` 在 Windows 上叫不醒正在
``time.sleep(1800)`` 的主執行緒(實測:要等 sleep 自己結束)。所以外殼把 ``time.sleep``
換成等一個 Event,abort 時一起設起來 —— sleep 立刻返回,KeyboardInterrupt 緊接著發生。
abort 之後所有 ``time.sleep`` 都立刻返回(計畫正在收尾,不該再等)。
"""

from __future__ import annotations

import _thread
import runpy
import sys
import threading
import time
from pathlib import Path

ABORT = "abort"

_aborted = threading.Event()


def _sleep(seconds: float) -> None:
    if seconds < 0:
        raise ValueError("sleep length must be non-negative")
    _aborted.wait(seconds)


def _watch_stdin() -> None:
    for line in sys.stdin:
        if line.strip() == ABORT:
            print("--- abort requested (Ctrl+C)", flush=True)
            _thread.interrupt_main()  # 先排好 KeyboardInterrupt,
            _aborted.set()            # 再叫醒 sleep


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("usage: runner <plan.py> [args...]")
    plan = Path(sys.argv[1])
    sys.argv = [str(plan), *sys.argv[2:]]
    sys.path.insert(0, str(plan.parent))
    time.sleep = _sleep  # 在載入計畫之前換,`from time import sleep` 與預設參數也拿到這個
    threading.Thread(target=_watch_stdin, daemon=True).start()
    runpy.run_path(str(plan), run_name="__main__")


if __name__ == "__main__":
    main()
