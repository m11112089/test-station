"""Main-Control:跑計畫、輸出變成 raw、abort 走 Ctrl+C 讓計畫自己收尾、不正常結束補關輸出。

真的起子行程跑小計畫,不起 eCAL(publish_raw / activity / services / client.call 換掉)。
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from teststation.nodes.main_control import node as mc
from teststation.nodes.main_control.node import MainControlNode

SLEEPY = """\
import sys, time
print("args", sys.argv[1:], flush=True)
print("溫度 ok", flush=True)
try:
    time.sleep(60)          # 計畫常見的長 sleep:abort 要能叫醒它
    print("woke up normally")
except KeyboardInterrupt:
    print("interrupted", flush=True)
    raise SystemExit(130)
finally:
    print("finally: output_off", flush=True)
"""


@pytest.fixture
def station(tmp_path, monkeypatch):
    plans = tmp_path / "plans"
    plans.mkdir()
    (plans / "sleepy.py").write_text(SLEEPY, encoding="utf-8")
    (plans / "quick.py").write_text("print('hello')\n", encoding="utf-8")
    (plans / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    node = MainControlNode(plans)
    lines: list[str] = []
    calls: list[tuple[str, str]] = []
    node.publish_raw = lines.append
    node.activity = lambda kind, text, when=None: None
    node.services = lambda: ["Log", "PFR-100L/COM7", "PEL-3031E/COM3", "Serial/COM9",
                             "Main-Control"]
    monkeypatch.setattr(mc.client, "call",
                        lambda service, line, **kw: calls.append((service, line)) or "OK")
    yield SimpleNamespace(node=node, lines=lines, calls=calls, plans=plans)
    if node.running:
        node._proc.kill()


def until(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def finished(node):
    return not node.running and not node._cmd_status().startswith("running")


def test_quick_plan_output_and_no_safety_off(station):
    node = station.node
    assert node.handle_line("run quick.py").startswith("OK started quick.py")
    assert until(lambda: "--- done quick.py (exit 0)" in station.lines)
    assert "hello" in station.lines
    assert node.handle_line("status") == "OK done quick.py (exit 0)"
    assert station.calls == []


def test_abort_wakes_a_sleeping_plan_and_its_finally_runs(station):
    node = station.node
    assert node.handle_line("run sleepy.py --cycles 1 --rest 0").startswith("OK started")
    assert until(lambda: "溫度 ok" in station.lines)
    assert "args ['--cycles', '1', '--rest', '0']" in station.lines
    assert node.handle_line("status").startswith("OK running sleepy.py --cycles 1")
    assert node.handle_line("run quick.py").startswith("ERR sleepy.py --cycles 1 --rest 0 is still")

    started = time.monotonic()
    assert node.handle_line("abort").startswith("OK aborting")
    assert until(lambda: any(l.startswith("--- aborted") for l in station.lines))
    assert time.monotonic() - started < 10, "abort had to wait for the sleep to end"
    assert "interrupted" in station.lines
    assert "finally: output_off" in station.lines
    assert "woke up normally" not in station.lines


def test_abnormal_end_turns_off_loads_then_supplies(station):
    node = station.node
    node.handle_line("run broken.py")
    assert until(lambda: len(station.calls) == 2)
    assert station.calls == [("PEL-3031E/COM3", "load_off"), ("PFR-100L/COM7", "output_off")]
    assert node.handle_line("status") == "OK failed broken.py (exit 1)"
    assert any("RuntimeError: boom" in l for l in station.lines)


def test_only_plans_in_the_folder(station):
    node = station.node
    (station.plans.parent / "outside.py").write_text("print('x')\n", encoding="utf-8")
    assert node.handle_line("run ../outside.py").startswith("ERR plan must be")
    assert node.handle_line("run nope.py").startswith("ERR no plan 'nope.py'")
    assert node.handle_line("abort") == "OK no plan running"
