"""Serial node 與 TTL 子集的測試。

裝置用 ``FakeLine`` 代替 —— 一個假的 ``serial.Serial``:寫進去的位元組記下來,
``reply`` 決定對面怎麼回(預設像 Linux console 一樣 echo 回來)。
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from teststation import client
from teststation.nodes.serial_dut import node as serial_node
from teststation.nodes.serial_dut import ttl
from teststation.nodes.serial_dut.node import SerialNode, parse_format


class FakeLine:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.written = bytearray()
        self._out = bytearray()
        self._lock = threading.Lock()
        self.unplugged = False
        self.reply = None  # callable(bytes) -> bytes | None

    def inject(self, data: bytes) -> None:
        with self._lock:
            self._out += data

    @property
    def in_waiting(self) -> int:
        return len(self._out)

    def read(self, size: int = 1) -> bytes:
        if self.unplugged:
            raise OSError("device disconnected")
        with self._lock:
            data = bytes(self._out[:size])
            del self._out[:size]
        if not data:
            time.sleep(0.01)
        return data

    def write(self, data: bytes) -> int:
        if self.unplugged:
            raise OSError("device disconnected")
        self.written += data
        if self.reply:
            answer = self.reply(data)
            if answer:
                self.inject(answer)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def connected(monkeypatch):
    """已經連上假序列埠的 node,背景有一條執行緒在跑 poll。不起 eCAL。"""
    line = FakeLine()
    monkeypatch.setattr(serial_node.serial, "Serial", lambda *a, **kw: line.__init__(**kw) or line)
    node = SerialNode("COM5")
    raw: list[str] = []
    events: list[tuple[str, str]] = []
    node.publish_raw = raw.append
    node.activity = lambda kind, text, when=None: events.append((kind, text))
    node.open_device()
    stop = threading.Event()

    def pump():
        while not stop.is_set():
            try:
                node.poll()
            except serial_node.DeviceError:
                return  # 拔線的測試:真的 node 會進重連,這裡停下就好

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    yield SimpleNamespace(node=node, line=line, raw=raw, events=events)
    node._script_abort.set()
    stop.set()
    thread.join(timeout=2)


def until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# ------------------------------------------------------------- RxBuffer

def test_wait_consumes_through_the_match():
    rx = ttl.RxBuffer()
    rx.feed("boot...\r\nlogin: ")
    assert rx.wait(["login:"], 1) == (1, "login:")
    assert rx.pending() == " "


def test_wait_returns_the_earliest_match_and_its_index():
    rx = ttl.RxBuffer()
    rx.feed("ok then error")
    assert rx.wait(["error", "ok"], 1) == (2, "ok")
    assert rx.wait(["error", "ok"], 1) == (1, " then error")


def test_wait_times_out_with_zero():
    rx = ttl.RxBuffer()
    started = time.monotonic()
    assert rx.wait(["x"], 0.2) == (0, "")
    assert time.monotonic() - started >= 0.2


def test_wait_sees_data_arriving_later():
    rx = ttl.RxBuffer()
    threading.Timer(0.1, rx.feed, args=("# ",)).start()
    assert rx.wait(["#"], 2)[0] == 1


def test_waitln_needs_the_whole_line():
    rx = ttl.RxBuffer()
    rx.feed("temp=4")
    assert rx.wait(["temp="], 0.1, line=True) == (0, "")
    rx.feed("5.2\r\nnext")
    assert rx.wait(["temp="], 0.1, line=True) == (1, "temp=45.2")
    assert rx.pending() == "next"


def test_wait_can_be_aborted():
    rx = ttl.RxBuffer()
    abort = threading.Event()
    threading.Timer(0.1, abort.set).start()
    with pytest.raises(ttl.Aborted):
        rx.wait(["never"], None, abort=abort)


def test_buffer_keeps_only_the_tail():
    rx = ttl.RxBuffer(limit=10)
    rx.feed("0123456789abc")
    assert rx.pending() == "3456789abc"


# ---------------------------------------------------------------- 字串

def test_unescape():
    assert ttl.unescape(r"a\r\nb\t\x03\\") == b"a\r\nb\t\x03\\"
    assert ttl.unescape(r"c:\path\xZZ") == rb"c:\path\xZZ"
    assert ttl.unescape("溫度") == "溫度".encode()


# ---------------------------------------------------------------- 解析

SCRIPT = """\
; 開機登入
timeout = 5
sendln ''
wait 'login:' 'Password:'
if result=0 goto fail
sendln 'root'
send 'echo hi'#13#$0A
mpause 10
:ok
end
:fail
sendln 'reboot'
"""


def test_parse_script():
    script = ttl.parse(SCRIPT)
    ops = [s.op for s in script.steps]
    assert ops == ["timeout", "sendln", "wait", "if", "sendln", "send", "pause",
                   "end", "sendln"]
    assert script.steps[0].args == (5,)
    assert script.steps[1].args == (b"",)
    assert script.steps[2].args == ("login:", "Password:")
    assert script.steps[3].args == ("=", 0, "fail")
    assert script.steps[5].args == (b"echo hi\r\n",)
    assert script.steps[6].args == (0.01,)
    assert script.labels == {"ok": 7, "fail": 8}


def test_semicolon_inside_quotes_is_not_a_comment():
    script = ttl.parse("sendln 'a;b'  ; comment")
    assert script.steps[0].args == (b"a;b",)


@pytest.mark.parametrize("text, problem", [
    ("connect '/C=1'", "unsupported command 'connect'"),
    ("goto nowhere", "unknown label 'nowhere'"),
    ("if result=0 then", "only 'if result"),
    ("sendln 'open", "unterminated string"),
    ("wait", "needs at least one string"),
    ("pause x", "needs one integer"),
    (":a\n:a", "defined twice"),
])
def test_parse_errors_name_the_line(text, problem):
    with pytest.raises(ttl.TtlError, match=problem):
        ttl.parse(text)


# ------------------------------------------------------------------ 執行

class FakeIo:
    def __init__(self, answers=None):
        self.rx = ttl.RxBuffer()
        self.sent: list[bytes] = []
        self.answers = answers or {}

    def eol(self) -> bytes:
        return b"\r"

    def send(self, data: bytes) -> None:
        self.sent.append(data)
        answer = self.answers.get(data)
        if answer:
            self.rx.feed(answer)


def test_run_follows_the_happy_path():
    io = FakeIo({b"\r": "\r\nboard login: ", b"root\r": "root\r\n# "})
    outcome = ttl.run(ttl.parse(SCRIPT), io, abort=threading.Event(), sleep=lambda s: False)
    assert io.sent == [b"\r", b"root\r", b"echo hi\r\n"]
    assert outcome.timeouts == 0


def test_run_jumps_on_timeout():
    io = FakeIo()
    script = ttl.parse(SCRIPT.replace("timeout = 5", "mtimeout = 50"))
    outcome = ttl.run(script, io, abort=threading.Event(), sleep=lambda s: False)
    assert io.sent == [b"\r", b"reboot\r"]
    assert outcome.timeouts == 1


def test_run_counts_unhandled_timeouts():
    """TeraTerm 的語意:逾時後繼續跑。結果要說出來,不然看起來像成功。"""
    io = FakeIo()
    outcome = ttl.run(ttl.parse("mtimeout=20\nwait 'x'\nsendln 'y'"), io,
                      abort=threading.Event())
    assert io.sent == [b"y\r"]
    assert outcome.timeouts == 1


def test_run_retry_loop_can_be_aborted():
    abort = threading.Event()
    threading.Timer(0.2, abort.set).start()
    with pytest.raises(ttl.Aborted):
        ttl.run(ttl.parse(":top\nsendln ''\nmpause 20\ngoto top"), FakeIo(), abort=abort)


# ----------------------------------------------------------------- node

def test_format():
    assert parse_format("8n1") == (8, "N", 1.0)
    assert parse_format("7E2") == (7, "E", 2.0)
    with pytest.raises(ValueError):
        parse_format("9N1")


def test_opens_with_the_requested_settings_and_sends_nothing(monkeypatch):
    line = FakeLine()
    monkeypatch.setattr(serial_node.serial, "Serial", lambda *a, **kw: line.__init__(**kw) or line)
    node = SerialNode("COM5", baudrate=9600, data_format="7E1")
    node.activity = lambda *a, **kw: None
    node.open_device()
    assert line.kwargs["baudrate"] == 9600
    assert (line.kwargs["bytesize"], line.kwargs["parity"], line.kwargs["stopbits"]) == (7, "E", 1)
    assert line.written == b""


def test_received_lines_go_to_raw(connected):
    connected.line.inject(b"U-Boot 2024\r\nStarting kernel")
    assert until(lambda: connected.raw == ["U-Boot 2024", "Starting kernel"])


def test_utf8_split_across_reads_is_not_mangled(connected):
    data = "溫度 45\n".encode()
    connected.line.inject(data[:2])
    time.sleep(0.05)
    connected.line.inject(data[2:])
    assert until(lambda: connected.raw == ["溫度 45"])


def test_send_and_sendln(connected):
    node, line = connected.node, connected.line
    assert node.handle_line(r"send ls\x03") == "OK 3 bytes"
    assert node.handle_line("sendln echo  two  spaces") == "OK 18 bytes"
    assert bytes(line.written) == b"ls\x03echo  two  spaces\r"


def test_set_eol(connected):
    node, line = connected.node, connected.line
    assert node.handle_line("set_eol CRLF") == "OK crlf"
    node.handle_line("sendln x")
    assert bytes(line.written) == b"x\r\n"
    assert node.handle_line("set_eol nl").startswith("ERR")


def test_wait_command(connected):
    node, line = connected.node, connected.line
    line.reply = lambda data: b"uname -r\r\n6.1.0-axl\r\n# " if data == b"uname -r\r" else None
    node.handle_line("sendln uname -r")
    assert node.handle_line("waitln 2 6.1") == "OK 6.1.0-axl"
    assert node.handle_line("wait 2 #") == "OK #"
    reply = node.handle_line("wait 0.2 never")
    assert reply.startswith("ERR") and "not received within 0.2s" in reply
    assert node.handle_line("wait 0 x").startswith("ERR")


def test_flushrecv_drops_old_text(connected):
    node, line = connected.node, connected.line
    line.inject(b"old prompt #")
    assert until(lambda: "#" in node.rx.pending())
    assert node.handle_line("flushrecv") == "OK flushed"
    assert node.handle_line("wait 0.2 #").startswith("ERR")


def test_run_script_in_background(connected, tmp_path):
    node, line = connected.node, connected.line
    line.reply = lambda data: {b"\r": b"\r\nlogin: ", b"root\r": b"root\r\n# "}.get(bytes(data))
    script = tmp_path / "login.ttl"
    script.write_text("timeout = 2\nsendln ''\nwait 'login:'\nsendln 'root'\nwait '#'\n",
                      encoding="utf-8")
    assert node.handle_line(f"run_script {script}") == "OK started login.ttl (5 steps)"
    assert until(lambda: node.handle_line("script").startswith("OK done login.ttl"))
    assert bytes(line.written) == b"\rroot\r"
    assert any(kind == "SCR" and "matched '#'" in text for kind, text in connected.events)


def test_script_path_with_spaces(connected, tmp_path):
    script = tmp_path / "my scripts" / "a.ttl"
    script.parent.mkdir()
    script.write_text("sendln 'x'\n", encoding="utf-8")
    assert connected.node.handle_line(f"run_script {script}").startswith("OK started a.ttl")


def test_bad_script_sends_nothing(connected, tmp_path):
    script = tmp_path / "bad.ttl"
    script.write_text("sendln 'x'\nconnect '/C=3'\n", encoding="utf-8")
    reply = connected.node.handle_line(f"run_script {script}")
    assert reply == "ERR line 2: unsupported command 'connect'"
    assert connected.line.written == b""
    assert connected.node.handle_line("run_script nowhere.ttl").startswith("ERR cannot read")


def test_script_blocks_manual_io_until_aborted(connected, tmp_path):
    node = connected.node
    script = tmp_path / "hang.ttl"
    script.write_text("wait 'never'\n", encoding="utf-8")
    node.handle_line(f"run_script {script}")
    assert node.handle_line("sendln x").startswith("ERR a script is running")
    assert node.handle_line("run_script x").startswith("ERR a script is already running")
    assert node.handle_line("abort_script") == "OK aborted hang.ttl"
    assert node.handle_line("sendln x") == "OK 2 bytes"


def test_timed_out_script_says_so(connected, tmp_path):
    node = connected.node
    script = tmp_path / "t.ttl"
    script.write_text("mtimeout = 50\nwait 'never'\n", encoding="utf-8")
    node.handle_line(f"run_script {script}")
    assert until(lambda: node.handle_line("script").startswith("OK done"))
    assert "1 wait(s) timed out" in node.handle_line("script")


def test_unplugged_enters_reconnect(connected):
    node = connected.node
    entered: list[str] = []
    node._enter_reconnecting = entered.append
    connected.line.unplugged = True
    assert node.handle_line("sendln x").startswith("ERR device error")
    assert entered


# --------------------------------------------------------------- client

def test_wait_calls_get_a_longer_timeout():
    assert client.call_timeout_ms("sendln x") == client.CALL_TIMEOUT_MS
    assert client.call_timeout_ms("wait 60 login:") == client.CALL_TIMEOUT_MS + 60000
    assert client.call_timeout_ms("waitln 1.5 x") == client.CALL_TIMEOUT_MS + 1500
    assert client.call_timeout_ms("wait abc") == client.CALL_TIMEOUT_MS
