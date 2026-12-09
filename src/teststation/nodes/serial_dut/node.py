"""Serial node —— 通用 COM 收送,外加 TeraTerm 巨集(TTL)子集。

接任何講文字的序列埠裝置:DUT 的 console、開發板、模組的 AT 命令……
收到的每一行發佈到 ``Serial/<port>/raw``(UI 的 DUT console、Log 的 console.log 都吃這個),
送出用 ``send`` / ``sendln``,等回應用 ``wait`` / ``waitln``,整段流程可以寫成 ``.ttl`` 腳本用
``run_script`` 跑。腳本語法見 ``ttl.py``。

**連上時什麼都不送** —— 不知道對面是什麼,打一個 Enter 都可能是一道命令。
裝置不同、沒有能辨識它的方法,所以**不掃描,一定要給 ``--port``**。

Topic:``Serial/<port>/raw``(文字,一行一筆)。不發佈量測值。
"""

from __future__ import annotations

import argparse
import codecs
import sys
import threading
import time
from pathlib import Path

import serial

from ...core.describe import Arg, Command
from ...core.node import DeviceError, Node
from . import ttl

DEVICE = "Serial"

DEFAULT_BAUD = 115200
DEFAULT_FORMAT = "8N1"
DEFAULT_EOL = "cr"
"""``sendln`` 的換行。TeraTerm 預設「送出換行 = CR」,大部分 console 也只認 CR。"""

READ_TIMEOUT = 0.1
"""poll 每次最多等這麼久的資料,讓主迴圈能及時反應停止。"""

WRITE_TIMEOUT = 2.0
"""送不出去(流量控制卡住、線斷了)超過這麼久就算裝置錯誤。"""

PARTIAL_LINE_AFTER = 0.3
"""沒有換行的半行(``login: `` 這種提示)停多久沒新字就先發佈出去,不然 console 上永遠看不到。"""

MAX_WAIT = 3600
"""``wait`` / ``waitln`` 命令的逾時上限(秒)。client 會依第一個參數延長呼叫逾時,見 client.call。"""

PARITIES = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD,
            "M": serial.PARITY_MARK, "S": serial.PARITY_SPACE}


def parse_format(text: str) -> tuple[int, str, float]:
    """``8N1`` → (bytesize, parity, stopbits)。"""
    text = text.strip().upper()
    if len(text) < 3 or text[0] not in "5678" or text[1] not in PARITIES \
            or text[2:] not in ("1", "1.5", "2"):
        raise ValueError(f"format must look like 8N1 / 7E1 / 8N2, got {text!r}")
    return int(text[0]), PARITIES[text[1]], float(text[2:])


class SerialNode(Node):
    device = DEVICE
    has_raw = True

    def __init__(self, port: str, *, baudrate: int = DEFAULT_BAUD,
                 data_format: str = DEFAULT_FORMAT, eol: str = DEFAULT_EOL) -> None:
        self._baudrate = baudrate
        self._format = parse_format(data_format)
        self._format_text = data_format.upper()
        if eol not in ttl.EOLS:
            raise ValueError(f"eol must be one of {'/'.join(ttl.EOLS)}, got {eol!r}")
        self._eol = eol
        super().__init__(port)

        self._serial: serial.Serial | None = None
        self._write_lock = threading.Lock()
        self.rx = ttl.RxBuffer()
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._line = ""
        self._last_rx = 0.0

        self._script_thread: threading.Thread | None = None
        self._script_abort = threading.Event()
        self._script_state = "idle"

    # ------------------------------------------------------------------ 命令

    def commands(self) -> list[Command]:
        wait_args = (Arg("timeout", unit="s", min=0, max=MAX_WAIT), Arg("text"))
        return [
            Command("send", "送出(不加換行)", self._cmd_send,
                    args=(Arg("text"),), variadic=True),
            Command("sendln", "送出一行", self._cmd_sendln,
                    args=(Arg("text"),), variadic=True),
            Command("wait", "等字串出現", self._cmd_wait, args=wait_args, variadic=True),
            Command("waitln", "等含字串的一整行", self._cmd_waitln,
                    args=wait_args, variadic=True),
            Command("flushrecv", "清空接收緩衝區", self._cmd_flushrecv),
            Command("set_eol", "sendln 的換行 cr/lf/crlf", self._cmd_set_eol,
                    args=(Arg("eol"),), setting=True),
            Command("run_script", "執行 TTL 腳本", self._cmd_run_script,
                    args=(Arg("path"),), variadic=True),
            Command("abort_script", "中止腳本", self._cmd_abort_script, style="danger"),
            Command("script", "腳本狀態", self._cmd_script),
        ]

    def _no_script(self) -> None:
        """腳本跑的時候,命令列不能插手收送 —— 會吃掉腳本在等的字,或把字插進它的命令中間。"""
        if self.script_running:
            raise RuntimeError("a script is running; abort_script first")

    def _cmd_send(self, text: str) -> str:
        self._no_script()
        data = ttl.unescape(text)
        self.write(data)
        return f"{len(data)} bytes"

    def _cmd_sendln(self, text: str) -> str:
        self._no_script()
        data = ttl.unescape(text) + self.eol()
        self.write(data)
        return f"{len(data)} bytes"

    def _cmd_wait(self, timeout: str, text: str, *, line: bool = False) -> str:
        self._no_script()
        seconds = float(timeout)
        if seconds <= 0:
            # 命令列的 wait 是一次 service 呼叫,不能無限等;無限等只給腳本用。
            raise ValueError("timeout must be > 0")
        found, matched = self.rx.wait([text], seconds, line=line)
        if not found:
            raise TimeoutError(f"{text!r} not received within {seconds:g}s")
        return matched.strip() or text

    def _cmd_waitln(self, timeout: str, text: str) -> str:
        return self._cmd_wait(timeout, text, line=True)

    def _cmd_flushrecv(self) -> str:
        self._no_script()
        self.rx.flush()
        return "flushed"

    def _cmd_set_eol(self, eol: str) -> str:
        eol = eol.lower()
        if eol not in ttl.EOLS:
            raise ValueError(f"eol must be one of {'/'.join(ttl.EOLS)}, got {eol!r}")
        self._eol = eol
        return eol

    # ------------------------------------------------------------------ 腳本

    @property
    def script_running(self) -> bool:
        return self._script_thread is not None and self._script_thread.is_alive()

    def _cmd_run_script(self, path: str) -> str:
        """解析成功就在背景開跑、立刻回 OK;解析失敗回 ERR,一個字都不送。

        背景跑是因為腳本可能要等好幾分鐘(開機),一次 service 呼叫撐不了那麼久。
        進度看 ``script``,或 activity 裡的 ``SCR``。
        """
        if self.script_running:
            raise RuntimeError("a script is already running")
        file = Path(path)
        try:
            script = ttl.parse(file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise RuntimeError(f"cannot read {file}: {exc.strerror or exc}") from exc
        self._script_abort.clear()
        self._script_state = f"running {file.name}"
        self._script_thread = threading.Thread(
            target=self._run_script, args=(file.name, script), daemon=True)
        self._script_thread.start()
        return f"started {file.name} ({len(script.steps)} steps)"

    def _run_script(self, name: str, script: ttl.Script) -> None:
        def on_step(step: ttl.Step) -> None:
            self._script_state = f"running {name} line {step.line_no}: {step.source}"
            self.activity("SCR", f"{name}:{step.line_no} {step.source}")

        started = time.monotonic()
        try:
            outcome = ttl.run(script, self, abort=self._script_abort,
                              log=lambda text: self.activity("SCR", f"{name} {text}"),
                              on_step=on_step)
        except ttl.Aborted:
            self._script_state = f"aborted {name}"
            self.activity("ERR", f"script {name} aborted")
            return
        except Exception as exc:  # 送不出去等等:腳本停下,node 照常(重連交給 poll)
            self._script_state = f"failed {name}: {exc}"
            self.activity("ERR", f"script {name} failed: {exc}")
            return
        took = time.monotonic() - started
        note = f", {outcome.timeouts} wait(s) timed out" if outcome.timeouts else ""
        self._script_state = f"done {name} in {took:.1f}s{note}"
        self.activity("ERR" if outcome.timeouts else "SCR", self._script_state)

    def _cmd_abort_script(self) -> str:
        if not self.script_running:
            return "no script running"
        self._script_abort.set()
        self._script_thread.join(timeout=3)
        return self._script_state

    def _cmd_script(self) -> str:
        """``idle`` / ``running <檔名> line N: ...`` / ``done ...`` / ``failed ...`` / ``aborted ...``。

        `done` 後面若有 ``wait(s) timed out``,表示有 wait 沒等到(TTL 的語意是繼續跑)。
        """
        return self._script_state

    # ---------------------------------------------------------------- 收送

    def eol(self) -> bytes:
        return ttl.EOLS[self._eol]

    def send(self, data: bytes) -> None:
        """給 ttl.run 用(``ttl.Io``)。"""
        self.write(data)

    def write(self, data: bytes) -> None:
        if self._serial is None:
            raise RuntimeError("not connected")
        try:
            with self._write_lock:
                self._serial.write(data)
                self._serial.flush()
        except (OSError, serial.SerialException) as exc:
            raise DeviceError(str(exc)) from exc
        self.activity("TX", data.decode("utf-8", "replace")
                      .replace("\r", "\\r").replace("\n", "\\n"))

    def open_device(self) -> None:
        bytesize, parity, stopbits = self._format
        try:
            self._serial = serial.Serial(
                self.port, baudrate=self._baudrate, bytesize=bytesize, parity=parity,
                stopbits=stopbits, timeout=READ_TIMEOUT, write_timeout=WRITE_TIMEOUT)
        except (OSError, serial.SerialException, ValueError) as exc:
            self._serial = None
            raise DeviceError(str(exc)) from exc
        self._decoder.reset()
        self._line = ""
        self.activity("SYS", f"{self.port} {self._baudrate} {self._format_text}, "
                             f"sendln eol {self._eol.upper()}")

    def close_device(self) -> None:
        if self._serial is not None:
            try:
                self._serial.close()
            finally:
                self._serial = None

    def poll(self) -> None:
        if self._serial is None:
            raise DeviceError("not connected")
        try:
            data = self._serial.read(self._serial.in_waiting or 1)
        except (OSError, serial.SerialException) as exc:
            raise DeviceError(str(exc)) from exc
        now = time.monotonic()
        if data:
            self._last_rx = now
            self.receive(self._decoder.decode(data))
        elif self._line and now - self._last_rx >= PARTIAL_LINE_AFTER:
            self.publish_raw(self._line)
            self._line = ""

    def receive(self, text: str) -> None:
        """收到的文字:進 wait 的緩衝區,完整的行發佈到 raw。"""
        if not text:
            return
        self.rx.feed(text)
        *lines, self._line = (self._line + text).split("\n")
        for line in lines:
            self.publish_raw(line.rstrip("\r"))

    def stop(self) -> None:
        self._script_abort.set()
        super().stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serial_dut", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", required=True, help="COM,例如 COM5(不掃描)")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD, help="鮑率")
    parser.add_argument("--format", default=DEFAULT_FORMAT, help="資料格式,例如 8N1、7E1")
    parser.add_argument("--eol", default=DEFAULT_EOL, choices=sorted(ttl.EOLS),
                        help="sendln 的換行")
    parser.add_argument("--script", help="連上之後執行這份 TTL 腳本(只跑一次)")
    args = parser.parse_args(argv)

    try:
        node = SerialNode(args.port, baudrate=args.baud, data_format=args.format, eol=args.eol)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.script:
        try:  # 先驗語法,錯了就別起來
            ttl.parse(Path(args.script).read_text(encoding="utf-8"))
        except (OSError, ttl.TtlError) as exc:
            print(f"error: {args.script}: {exc}", file=sys.stderr)
            return 2
        threading.Thread(target=_run_when_ready, args=(node, args.script), daemon=True).start()
    print(f"{node.prefix} starting")
    try:
        node.run()
    except KeyboardInterrupt:
        pass
    return 0


def _run_when_ready(node: SerialNode, path: str) -> None:
    while node.status != "ok":
        time.sleep(0.2)
    print(f"run_script {path} -> {node.handle_line(f'run_script {path}')}")


if __name__ == "__main__":
    raise SystemExit(main())
