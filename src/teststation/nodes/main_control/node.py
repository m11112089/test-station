"""Main-Control —— 測試計畫 runner(README 4)。UI 一開就起,跟 Log 一樣不列在 launch 檔裡。

``run <plan> [args]`` 把 ``plans/<plan>`` 當成子行程跑(經 ``runner.py``),它印的每一行
發佈到 ``Main-Control/raw``:UI「測試計畫」分頁顯示這個,Log 也可以把它錄進 console.log。

``abort`` 對計畫送 Ctrl+C,計畫自己的 ``finally`` 負責收尾(例如先關負載再關電源)。
**計畫不是正常結束(abort、例外、exit code 非 0)時,Main-Control 再補一刀**:
對站上所有 PEL 下 ``load_off``、所有 PFR 下 ``output_off``。計畫自己收過尾的話這只是重複,
沒有害處;計畫被殺掉或收尾失敗的話,這是最後一道。

一次只跑一份計畫。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import ecal.nanobind_core as ecal

from ... import client
from ...core.describe import Arg, Command
from ...core.node import Node
from .runner import ABORT

SERVICE = "Main-Control"
RUNNER = "teststation.nodes.main_control.runner"

ABORT_GRACE = 60.0
"""abort 之後等計畫自己收尾多久;超過就殺掉(然後照樣補關輸出)。"""

SAFE_OFF = (("PEL-3031E/", "load_off"), ("PFR-100L/", "output_off"))
"""計畫不正常結束時要補送的命令。先關負載再關電源,跟計畫裡的順序一樣。"""


class MainControlNode(Node):
    device = SERVICE
    components = ecal.init.ALL  # 補關輸出時要探索站上有哪些 service
    has_raw = True

    def __init__(self, plans_dir: Path) -> None:
        super().__init__()
        self._plans_dir = plans_dir.resolve()
        self._proc: subprocess.Popen | None = None
        self._plan = ""
        self._started = 0.0
        self._aborted = False
        self._last = "idle"
        self._lock_run = threading.Lock()

    def commands(self) -> list[Command]:
        return [
            Command("run", "執行計畫", self._cmd_run, args=(Arg("plan"),), variadic=True),
            Command("abort", "中止計畫", self._cmd_abort, style="danger"),
            Command("status", "計畫狀態", self._cmd_status),
        ]

    # ------------------------------------------------------------------ 命令

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def resolve(self, name: str) -> Path:
        """只准跑 plans/ 底下的 .py,不接受路徑跳出去。"""
        path = (self._plans_dir / name).resolve()
        if path.parent != self._plans_dir or path.suffix != ".py":
            raise ValueError(f"plan must be a .py file directly in {self._plans_dir.name}/")
        if not path.is_file():
            raise FileNotFoundError(f"no plan {name!r} in {self._plans_dir.name}/")
        return path

    def _cmd_run(self, line: str) -> str:
        name, *args = line.split()
        with self._lock_run:
            if self.running:
                raise RuntimeError(f"{self._plan} is still running; abort it first")
            path = self.resolve(name)
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
            self._proc = subprocess.Popen(
                [sys.executable, "-u", "-m", RUNNER, str(path), *args],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=self._plans_dir.parent, env=env)
            self._plan = " ".join([name, *args])
            self._started = time.monotonic()
            self._aborted = False
            self._last = f"running {self._plan}"
        self.publish_raw(f"--- run {self._plan}")
        threading.Thread(target=self._pump, args=(self._proc,), daemon=True).start()
        return f"started {self._plan} (pid {self._proc.pid})"

    def _cmd_abort(self) -> str:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return "no plan running"
        self._aborted = True
        try:
            proc.stdin.write(f"{ABORT}\n".encode())
            proc.stdin.flush()
        except OSError:
            pass  # 已經在結束了
        threading.Thread(target=self._kill_if_stuck, args=(proc,), daemon=True).start()
        return f"aborting {self._plan}"

    def _cmd_status(self) -> str:
        if self.running:
            minutes = (time.monotonic() - self._started) / 60
            return f"running {self._plan} ({minutes:.1f} min)"
        return self._last

    # ------------------------------------------------------------------ 子行程

    def _pump(self, proc: subprocess.Popen) -> None:
        for raw in proc.stdout:
            self.publish_raw(raw.decode("utf-8", "replace").rstrip("\r\n"))
        code = proc.wait()
        how = "aborted" if self._aborted else ("done" if code == 0 else "failed")
        self._last = f"{how} {self._plan} (exit {code})"
        self.publish_raw(f"--- {self._last}")
        self.activity("SYS" if how == "done" else "ERR", self._last)
        if how != "done":
            self.safe_off()

    def _kill_if_stuck(self, proc: subprocess.Popen) -> None:
        try:
            proc.wait(ABORT_GRACE)
        except subprocess.TimeoutExpired:
            self.publish_raw(f"--- plan did not stop within {ABORT_GRACE:g}s, killing it")
            proc.kill()

    def services(self) -> list[str]:
        return [s.service_name for s in ecal.monitoring.get_monitoring().servers]

    def safe_off(self) -> None:
        names = sorted(set(self.services()))
        for prefix, line in SAFE_OFF:
            for name in names:
                if not name.startswith(prefix):
                    continue
                try:
                    reply = client.call(name, line)
                except Exception as exc:
                    reply = f"ERR {exc}"
                self.publish_raw(f"--- safety: {name} {line} -> {reply}")

    # ------------------------------------------------------------------ Node

    def open_device(self) -> None:
        pass

    def close_device(self) -> None:
        pass

    def poll(self) -> None:
        time.sleep(0.5)

    def stop(self) -> None:
        """node 被收掉時,還在跑的計畫一起中止(它的 finally 照樣會跑)。"""
        if self.running:
            self._cmd_abort()
        super().stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="main_control", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plans", default="plans", help="計畫所在資料夾")
    args = parser.parse_args(argv)
    node = MainControlNode(Path(args.plans))
    print(f"{node.prefix} starting")
    try:
        node.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
