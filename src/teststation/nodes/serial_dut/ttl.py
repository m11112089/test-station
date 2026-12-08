"""TeraTerm 巨集(TTL)的子集:收送緩衝區、腳本解析、直譯器。

不碰 eCAL 也不碰序列埠 —— node 把它接到 COM 上,測試直接餵字串。

**收的那一半**(``RxBuffer``)照 TeraTerm 的語意:收到的字元都先進緩衝區,
``wait`` 從「上次 wait 消耗到的位置」往後找,找到就消耗到符合處為止。
所以回應比 ``wait`` 先到也不會漏;反過來,很久以前收到、沒人 wait 過的字也還在,
要丟掉舊資料請先 ``flushrecv``。

**腳本**支援的指令(其餘一律在**開始前**就報錯,不會跑到一半才發現):

=========================  ==============================================
``send <值> ...``           送出;字串、``#13`` / ``#$0D`` 字元碼、整數(字元碼)可串接
``sendln [<值> ...]``       同上,最後加換行(node 的 eol 設定)
``wait <字串> ...``         等任一字串;``result`` = 第幾個(1 起算),逾時 = 0
``waitln <字串> ...``       同上,但要整行收完;符合的那行放進 log
``flushrecv``               清空接收緩衝區
``pause <秒>``              ``mpause <毫秒>``
``timeout = <秒>``          ``mtimeout = <毫秒>``;wait 的逾時,0 = 無限等(預設)
``:label`` / ``goto label``
``if result=N goto label``  也接受 ``<>``、``!=``,或只寫 ``if result goto``(非 0)
``end`` / ``exit``          結束
=========================  ==============================================

``;`` 之後是註解。沒有變數、沒有 ``then ... endif``:控制流程複雜的話寫成
``plans/`` 的 Python,用 node 的 ``sendln`` / ``wait`` 命令。
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

RX_LIMIT = 64 * 1024
"""接收緩衝區最多留多少字元;超過丟最舊的。開機 log 一次幾十 KB 是常態。"""

EOLS = {"cr": b"\r", "lf": b"\n", "crlf": b"\r\n"}


class Aborted(Exception):
    """腳本被 abort。"""


class TtlError(Exception):
    """腳本解析錯誤,或執行時的錯誤(例如送不出去)。訊息帶行號。"""


# ------------------------------------------------------------------ 接收

class RxBuffer:
    """收到的文字,給 wait / waitln 消耗。執行緒安全:讀序列埠與 wait 在不同執行緒。"""

    def __init__(self, limit: int = RX_LIMIT) -> None:
        self._text = ""
        self._limit = limit
        self._cond = threading.Condition()

    def feed(self, text: str) -> None:
        with self._cond:
            self._text += text
            if len(self._text) > self._limit:
                self._text = self._text[-self._limit:]
            self._cond.notify_all()

    def flush(self) -> None:
        with self._cond:
            self._text = ""

    def pending(self) -> str:
        with self._cond:
            return self._text

    def wait(self, patterns: list[str], timeout: float | None, *, line: bool = False,
             abort: threading.Event | None = None) -> tuple[int, str]:
        """等任一 pattern 出現,回 ``(第幾個, 內容)``;逾時回 ``(0, "")``。

        找最早出現的那個(TeraTerm 也是這樣),同位置時取清單裡先列的。
        ``line=False``:內容是「符合處所在那一行的開頭」到符合處結尾,消耗到符合處。
        ``line=True``:要整行(以 ``\\n`` 結尾)才算,內容是那整行,消耗到行尾。
        ``timeout`` 為 None 或 0 表示無限等;``abort`` 被設起來就丟 ``Aborted``。
        """
        if not patterns or any(p == "" for p in patterns):
            raise TtlError("wait needs non-empty strings")
        deadline = None if not timeout else time.monotonic() + timeout
        with self._cond:
            while True:
                found = self._find(patterns, line)
                if found:
                    return found
                if abort is not None and abort.is_set():
                    raise Aborted()
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return 0, ""
                # 分段等,讓 abort 能及時生效。
                self._cond.wait(0.2 if remaining is None else min(remaining, 0.2))

    def _find(self, patterns: list[str], line: bool) -> tuple[int, str] | None:
        text = self._text
        if line:
            start = 0
            while (end := text.find("\n", start)) >= 0:
                current = text[start:end].rstrip("\r")
                for index, pattern in enumerate(patterns, 1):
                    if pattern in current:
                        self._text = text[end + 1:]
                        return index, current
                start = end + 1
            return None
        best: tuple[int, int, int] | None = None  # (位置, 第幾個, 結尾)
        for index, pattern in enumerate(patterns, 1):
            pos = text.find(pattern)
            if pos >= 0 and (best is None or pos < best[0]):
                best = (pos, index, pos + len(pattern))
        if best is None:
            return None
        pos, index, end = best
        line_start = max(text.rfind("\n", 0, pos), text.rfind("\r", 0, pos)) + 1
        self._text = text[end:]
        return index, text[line_start:end]


# ------------------------------------------------------------------ 字串

_ESCAPES = {"r": b"\r", "n": b"\n", "t": b"\t", "e": b"\x1b", "0": b"\x00", "\\": b"\\"}


def unescape(text: str) -> bytes:
    """命令列的 ``send`` / ``sendln`` 用:``\\r \\n \\t \\e \\0 \\\\ \\xHH``,其餘原樣(UTF-8)。

    命令是一行純文字、沒有引號,控制字元只能這樣寫。
    """
    out = bytearray()
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in _ESCAPES:
                out += _ESCAPES[nxt]
                i += 2
                continue
            if nxt == "x" and re.fullmatch(r"[0-9A-Fa-f]{2}", text[i + 2:i + 4]):
                out.append(int(text[i + 2:i + 4], 16))
                i += 4
                continue
        out += ch.encode("utf-8")
        i += 1
    return bytes(out)


_PIECE = re.compile(r"""'([^']*)'|"([^"]*)"|\#\$([0-9A-Fa-f]+)|\#(\d+)""")


def _split_words(text: str, line_no: int) -> list[str]:
    """以空白切開,引號內的空白不算;``;`` 之後是註解。"""
    words, current, quote = [], "", None
    for ch in text:
        if quote:
            current += ch
            if ch == quote:
                quote = None
        elif ch in "'\"":
            current += ch
            quote = ch
        elif ch == ";":
            break
        elif ch.isspace():
            if current:
                words.append(current)
                current = ""
        else:
            current += ch
    if quote:
        raise TtlError(f"line {line_no}: unterminated string")
    if current:
        words.append(current)
    return words


def _value(word: str, line_no: int) -> bytes:
    """一個參數:``'abc'#13#10`` 這種串接,或一個整數(字元碼,TTL 的 ``send 13``)。"""
    if re.fullmatch(r"\d+", word):
        return bytes([_byte(int(word), line_no)])
    out = bytearray()
    pos = 0
    while pos < len(word):
        m = _PIECE.match(word, pos)
        if not m:
            raise TtlError(f"line {line_no}: expected a string, got {word!r}")
        single, double, hex_code, dec_code = m.groups()
        if hex_code is not None:
            out.append(_byte(int(hex_code, 16), line_no))
        elif dec_code is not None:
            out.append(_byte(int(dec_code), line_no))
        else:
            out += (single if single is not None else double).encode("utf-8")
        pos = m.end()
    return bytes(out)


def _byte(code: int, line_no: int) -> int:
    if not 0 <= code <= 255:
        raise TtlError(f"line {line_no}: character code {code} out of range")
    return code


# ------------------------------------------------------------------ 解析

@dataclass(frozen=True)
class Step:
    line_no: int
    op: str
    args: tuple = ()
    source: str = ""


@dataclass
class Script:
    steps: list[Step] = field(default_factory=list)
    labels: dict[str, int] = field(default_factory=dict)


_IF = re.compile(r"^if\s+result\s*(?:(=|==|<>|!=)\s*(-?\d+))?\s+goto\s+(\w+)$", re.I)
_ASSIGN = re.compile(r"^(timeout|mtimeout)\s*=\s*(\d+)$", re.I)


def parse(text: str) -> Script:
    """整份腳本先解析完;有任何一行看不懂就整份不跑。"""
    script = Script()
    for line_no, raw in enumerate(text.splitlines(), 1):
        source = raw.strip()
        words = _split_words(source, line_no)
        if not words:
            continue
        source = " ".join(words)
        head = words[0].lower()

        if head.startswith(":"):
            label = words[0][1:].lower()
            if not label or len(words) > 1:
                raise TtlError(f"line {line_no}: bad label {source!r}")
            if label in script.labels:
                raise TtlError(f"line {line_no}: label {label!r} defined twice")
            script.labels[label] = len(script.steps)
            continue

        if m := _ASSIGN.match(source):
            seconds = int(m.group(2)) / (1000 if m.group(1).lower() == "mtimeout" else 1)
            step = Step(line_no, "timeout", (seconds,), source)
        elif head == "if":
            m = _IF.match(source)
            if not m:
                raise TtlError(f"line {line_no}: only 'if result[=N] goto <label>' is supported")
            op, number, label = m.groups()
            step = Step(line_no, "if", (op or "!=", int(number or 0), label.lower()), source)
        elif head in ("send", "sendln"):
            if head == "send" and len(words) < 2:
                raise TtlError(f"line {line_no}: send needs a value")
            data = b"".join(_value(w, line_no) for w in words[1:])
            step = Step(line_no, head, (data,), source)
        elif head in ("wait", "waitln"):
            if len(words) < 2:
                raise TtlError(f"line {line_no}: {head} needs at least one string")
            patterns = tuple(_value(w, line_no).decode("utf-8", "replace") for w in words[1:])
            if any(p == "" for p in patterns):
                raise TtlError(f"line {line_no}: {head} with an empty string")
            step = Step(line_no, head, patterns, source)
        elif head in ("pause", "mpause"):
            if len(words) != 2 or not words[1].isdigit():
                raise TtlError(f"line {line_no}: {head} needs one integer")
            seconds = int(words[1]) / (1000 if head == "mpause" else 1)
            step = Step(line_no, "pause", (seconds,), source)
        elif head == "goto":
            if len(words) != 2:
                raise TtlError(f"line {line_no}: goto needs one label")
            step = Step(line_no, "goto", (words[1].lower(),), source)
        elif head in ("flushrecv", "end", "exit"):
            if len(words) != 1:
                raise TtlError(f"line {line_no}: {head} takes no arguments")
            step = Step(line_no, "end" if head == "exit" else head, (), source)
        else:
            raise TtlError(f"line {line_no}: unsupported command {words[0]!r}")
        script.steps.append(step)

    for step in script.steps:
        label = step.args[-1] if step.op in ("goto", "if") else None
        if label is not None and label not in script.labels:
            raise TtlError(f"line {step.line_no}: unknown label {label!r}")
    return script


# ------------------------------------------------------------------ 執行

class Io(Protocol):
    """直譯器需要的收送能力。node 提供真的,測試提供假的。"""

    rx: RxBuffer

    def send(self, data: bytes) -> None: ...

    def eol(self) -> bytes: ...


@dataclass
class Outcome:
    timeouts: int = 0
    """wait / waitln 逾時的次數。TeraTerm 的語意是逾時後繼續跑(result = 0),
    沒接 ``if result=0 goto`` 的腳本會一路跑完 —— 所以結果要把它講出來。"""


def run(script: Script, io: Io, *, abort: threading.Event,
        log: Callable[[str], None] = lambda _: None,
        on_step: Callable[[Step], None] = lambda _: None,
        sleep: Callable[[float], bool] | None = None) -> Outcome:
    """執行腳本。``abort`` 被設起來就丟 ``Aborted``;送不出去丟 ``TtlError``。"""
    pause = sleep or abort.wait  # Event.wait 回 True = 被 abort
    outcome = Outcome()
    result = 0
    timeout = 0.0
    pc = 0
    while pc < len(script.steps):
        if abort.is_set():
            raise Aborted()
        step = script.steps[pc]
        on_step(step)
        pc += 1
        if step.op == "send":
            io.send(step.args[0])
        elif step.op == "sendln":
            io.send(step.args[0] + io.eol())
        elif step.op in ("wait", "waitln"):
            result, text = io.rx.wait(list(step.args), timeout,
                                      line=step.op == "waitln", abort=abort)
            if result:
                log(f"line {step.line_no}: matched {step.args[result - 1]!r}: {text.strip()}")
            else:
                outcome.timeouts += 1
                log(f"line {step.line_no}: timeout after {timeout:g}s waiting for "
                    f"{' / '.join(repr(p) for p in step.args)}")
        elif step.op == "flushrecv":
            io.rx.flush()
        elif step.op == "pause":
            if pause(step.args[0]):
                raise Aborted()
        elif step.op == "timeout":
            timeout = step.args[0]
        elif step.op == "goto":
            pc = script.labels[step.args[0]]
        elif step.op == "if":
            op, number, label = step.args
            if (result == number) == (op in ("=", "==")):
                pc = script.labels[label]
        elif step.op == "end":
            break
    return outcome
