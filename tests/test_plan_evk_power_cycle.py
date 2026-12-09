"""plans/evk_power_cycle.py 的流程、error 記錄與收尾。不碰 eCAL、不真的等。"""

from __future__ import annotations

import importlib.util
import re
import sys
import threading
from pathlib import Path

import pytest

from teststation import client

PLAN = Path(__file__).resolve().parents[1] / "plans" / "evk_power_cycle.py"
spec = importlib.util.spec_from_file_location("evk_power_cycle", PLAN)
plan = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plan  # dataclass 要查得到自己的模組
spec.loader.exec_module(plan)

PSU, DUT = plan.PSU, plan.DUT

IPERF_OUTPUT = [
    "iperf3 -c 192.168.1.1",
    "Connecting to host 192.168.1.1, port 5201",
    "[ ID] Interval           Transfer     Bitrate         Retr",
    "[  5]   0.00-10.00  sec  1.10 GBytes   941 Mbits/sec    0             sender",
    "[  5]   0.00-10.04  sec  1.09 GBytes   938 Mbits/sec                  receiver",
    "",
    "iperf Done.",
    "root@evk1100-1-0-0:~# ",
]

IPERF_100M_OUTPUT = [
    "iperf3 -c 192.168.1.1",
    "[  5]   0.00-10.00  sec   113 MBytes  94.9 Mbits/sec    0             sender",
    "[  5]   0.00-10.04  sec   112 MBytes  93.8 Mbits/sec                  receiver",
    "iperf Done.",
    "root@evk1100-1-0-0:~# ",
]

PROMPT = "root@evk1100-1-0-0:~# "

IFCONFIG_OUTPUT = [
    "eth0      Link encap:Ethernet  HWaddr 00:0A:35:00:22:01",
    "          inet addr:192.168.1.10  Bcast:192.168.1.255  Mask:255.255.255.0",
    "          RX packets:812345 errors:0 dropped:0 overruns:0 frame:0",
]
"""ifconfig / ethtool / dmesg 的輸出只寫中間那段;Bench 自己補 echo 跟 prompt。"""

MAC_STATS_OUTPUT = [
    "NIC statistics:",
    "     tx_octets: 1231636135",
    "     tx_frames: 819459",
    "     rx_octets: 4236706",
    "     rx_frames: 81188",
    "     rx_symbol_errors: 0",
    "     rx_resource_errors: 0",
]

PHY_OUTPUT = [
    "Dumping PHY Registers for eth0 (Address: 3) ",
    "--- Standard Registers (0x00 - 0x1F) ---",
    "Register 0x00: 0x1140",
    "Register 0x01: 0x7949",
    "Register 0x05: 0000",
    "Register 0x1f: 0x0300",
    "--- MMD 2 (strap status / RGMII pad skew) ---",
    "MMD 2.0x00: 0000",
    "MMD 2.0x02: 0x0080",
    "MMD 2.0x03: ERROR (read failed)",
]

DMESG_OUTPUT = [
    "[    8.123456] macb ff0e0000.ethernet eth0: Link is Up - 1Gbps/Full - flow control tx",
    "[   75.654321] macb ff0e0000.ethernet eth0: Link is Down",
    "[   78.100000] macb ff0e0000.ethernet eth0: Link is Up - 100Mbps/Full - flow control off",
]


class FakeConsole:
    """收到命令就把 ``replies`` 裡對應的行放進來;``expect`` 用真的 client.Console 比對。"""

    def __init__(self, service):
        self.service = service
        self.status = "ok"
        self.inner = client.Console(service, subscribe=False)

    def flush(self):
        self.inner.flush()

    def expect(self, patterns, timeout):
        return self.inner.expect(patterns, 0)  # 不真的等:該來的已經來了

    def feed(self, lines):
        for line in lines:
            self.inner.feed(line)


class Bench:
    def __init__(self, *, boot=True, iperf=IPERF_OUTPUT, iperf_100m=IPERF_100M_OUTPUT,
                 ifconfig=IFCONFIG_OUTPUT, ethtool=(), dmesg=DMESG_OUTPUT,
                 mac_stats=MAC_STATS_OUTPUT, phy=PHY_OUTPUT, set_ip=(),
                 poweroff=True, reject=(), interrupt_at=None, stale_prompt=False,
                 uboot=True):
        self.sent: list[tuple[str, str]] = []
        self.slept: list[float] = []
        self.dut = FakeConsole(DUT)
        self.boot, self.iperf, self.poweroff = boot, iperf, poweroff
        self.uboot = uboot
        self.iperfs = [iperf, iperf_100m]
        self.shell = {plan.IFCONFIG: list(ifconfig), plan.SET_100M: list(ethtool),
                      plan.DMESG: list(dmesg), plan.MAC_STATS: list(mac_stats),
                      plan.PHY_DUMP: list(phy), plan.SET_IP: list(set_ip)}
        self.stale_prompt = stale_prompt
        self.reject, self.interrupt_at = set(reject), interrupt_at

    def cmd(self, service, line):
        self.sent.append((service, line))
        if (service, line) == self.interrupt_at:
            raise KeyboardInterrupt
        if (service, line) in self.reject:
            raise plan.PlanError(f"{service} {line}: ERR")
        if (service, line) == (PSU, "output_on") and self.uboot:
            self.dut.feed(["U-Boot 2022.01", "Hit any key to stop autoboot:  2 "])
        elif (service, line) == (DUT, "sendln boot") and self.boot:
            self.dut.feed(["boot", "Starting kernel ...",
                           "evk1100-1-0-0 login: root (automatic login)", "root@evk1100-1-0-0:~# "])
        elif line == f"sendln {plan.IPERF}":
            self.dut.feed(self.iperfs[sum(1 for s in self.sent if s == (DUT, line)) % 2 - 1])
        elif service == DUT and line.startswith("sendln ") and line[7:] in self.shell:
            command = line[7:]
            stale = [PROMPT] if self.stale_prompt else []  # 上一個命令的 prompt 在 flush 後才到
            self.dut.feed([*stale, PROMPT + command, *self.shell[command], PROMPT])
        elif (service, line) == (DUT, "sendln poweroff") and self.poweroff:
            self.dut.feed(["poweroff", "reboot: Power down"])
        return "OK"

    def sleep(self, seconds):
        self.slept.append(seconds)

    def run(self, **kw):
        return plan.run(self.cmd, self.dut, sleep=self.sleep, **kw)


def test_full_cycle_order_and_results():
    bench = Bench()
    [c] = bench.run(cycles=1)
    assert bench.sent == [
        (PSU, "output_off"),
        (PSU, "output_on"),
        (DUT, plan.ENTER),
        (DUT, plan.ENTER),
        (DUT, "sendln led mio36 off"),
        (DUT, "sendln led mio36 on"),
        (DUT, "sendln boot"),
        (DUT, "sendln ifconfig eth0 192.168.1.100"),
        (DUT, "sendln iperf3 -c 192.168.1.1"),
        (DUT, "sendln ifconfig eth0"),
        (DUT, "sendln ethtool -S eth0"),
        (DUT, "sendln ./phy.sh"),
        (DUT, "sendln ethtool -s eth0 speed 100 duplex full autoneg on"),
        (DUT, "sendln iperf3 -c 192.168.1.1"),
        (DUT, "sendln ifconfig eth0"),
        (DUT, "sendln ethtool -S eth0"),
        (DUT, "sendln ./phy.sh"),
        (DUT, "sendln dmesg | grep eth0"),
        (DUT, "sendln poweroff"),
        (PSU, "output_off"),
    ]
    assert bench.slept == [10, 1, 1, 1, plan.SETTLE_AFTER_BOOT, plan.SETTLE_AFTER_IP, 1, 1, plan.SETTLE_AFTER_100M, 1, 1,
                           plan.SETTLE_AFTER_POWEROFF]
    assert (c.boot, c.iperf, c.poweroff) == (True, True, True)
    assert (c.sender_mbps, c.receiver_mbps) == (941, 938)
    assert c.eth0_ip == c.eth0_ip_100m == "192.168.1.10"
    assert (c.set_100m, c.iperf_100m, c.link_100m) == (True, True, True)
    assert (c.sender_100m, c.receiver_100m) == (94.9, 93.8)
    assert c.rx_frames == c.rx_frames_100m == 81188
    assert c.phy_regs == c.phy_regs_100m == "00=1140 01=7949 05=0000 1f=0300"
    assert c.mmd == c.mmd_100m == "2.00=0000 2.02=0080"
    assert c.errors == []


def test_set_ip_failure_is_recorded_and_iperf_still_runs():
    bench = Bench(set_ip=["SIOCSIFADDR: No such device"])
    [c] = bench.run(cycles=1)
    assert c.errors[0] == "set IP: SIOCSIFADDR: No such device"
    assert c.iperf is True


def test_missing_phy_sh_is_not_an_error():
    bench = Bench(phy=["-sh: ./phy.sh: No such file or directory"])
    [c] = bench.run(cycles=1)
    assert c.phy_regs is None and c.mmd is None and c.errors == []


def test_mac_stats_without_rx_frames_is_not_an_error():
    bench = Bench(mac_stats=["no stats available"])
    [c] = bench.run(cycles=1)
    assert c.rx_frames is None and c.errors == []


def test_a_late_prompt_from_the_previous_command_is_not_mistaken_for_the_end():
    bench = Bench(stale_prompt=True)
    [c] = bench.run(cycles=1)
    assert c.eth0_ip == "192.168.1.10" and c.link_100m is True
    assert c.errors == []


def test_kernel_link_messages_during_ethtool_are_not_an_error():
    bench = Bench(ethtool=[DMESG_OUTPUT[1]])
    [c] = bench.run(cycles=1)
    assert c.set_100m is True and c.errors == []


def test_ethtool_missing_or_link_not_100m_is_recorded_and_the_cycle_goes_on():
    bench = Bench(ethtool=["-sh: ethtool: command not found"], dmesg=DMESG_OUTPUT[:1])
    [c] = bench.run(cycles=1)
    assert c.set_100m is False and c.link_100m is False
    assert c.errors == ["set 100M: -sh: ethtool: command not found",
                        "dmesg: no 'Link is Up - 100Mbps'"]
    assert c.iperf_100m is True and c.poweroff is True


def test_second_iperf_timeout_sends_ctrl_c_too():
    bench = Bench(iperf_100m=["iperf3 -c 192.168.1.1"])
    [c] = bench.run(cycles=1)
    assert c.iperf is True and c.iperf_100m is False
    assert "iperf 100M: no 'iperf Done.'" in c.errors[0]
    i = bench.sent.index((DUT, r"send \x03"))
    assert bench.sent[i + 1] == (DUT, "sendln ifconfig eth0")


def test_iperf_timeout_sends_ctrl_c_then_ifconfig():
    bench = Bench(iperf=["iperf3 -c 192.168.1.1", "Connecting to host 192.168.1.1, port 5201"])
    [c] = bench.run(cycles=1)
    assert c.iperf is False and "within 120s" in c.errors[0]
    i = bench.sent.index((DUT, r"send \x03"))
    assert bench.sent[i + 1] == (DUT, "sendln ifconfig eth0")
    assert c.eth0_ip == "192.168.1.10"


def test_ifconfig_without_ip_or_device_is_an_error():
    bench = Bench(ifconfig=["eth0      Link encap:Ethernet  HWaddr 00:0A:35:00:22:01"])
    [c] = bench.run(cycles=1)
    assert c.eth0_ip is None
    assert c.errors[0].startswith("ifconfig: eth0 has no IPv4 address: eth0      Link encap")

    bench = Bench(ifconfig=["ifconfig: eth0: error fetching interface information: "
                            "Device not found"])
    [c] = bench.run(cycles=1)
    assert c.eth0_ip is None and "Device not found" in c.errors[0]
    assert c.poweroff is True


def test_ifconfig_newer_format():
    bench = Bench(ifconfig=["eth0: flags=4163<UP,BROADCAST,RUNNING,MULTICAST>  mtu 1500",
                            "        inet 192.168.1.20  netmask 255.255.255.0"])
    [c] = bench.run(cycles=1)
    assert c.eth0_ip == "192.168.1.20"


def test_rest_between_cycles_but_not_after_the_last():
    bench = Bench()
    results = bench.run(cycles=3)
    assert len(results) == 3
    assert bench.slept.count(plan.REST) == 2
    assert bench.sent.count((PSU, "output_on")) == 3


def test_boot_timeout_skips_the_rest_and_powers_off():
    bench = Bench(boot=False)
    [c] = bench.run(cycles=1)
    assert c.boot is False and c.iperf is None and c.poweroff is None
    assert "boot" in c.errors[0]
    assert bench.sent[-2:] == [(DUT, "sendln boot"), (PSU, "output_off")]


def test_no_uboot_countdown_skips_the_rest_and_powers_off():
    bench = Bench(uboot=False)
    [c] = bench.run(cycles=1)
    assert c.boot is False and c.iperf is None
    assert "u-boot" in c.errors[0]
    assert bench.sent[-2:] == [(PSU, "output_on"), (PSU, "output_off")]


def test_iperf_failure_is_recorded_and_the_cycle_goes_on():
    bench = Bench(iperf=["iperf3 -c 192.168.1.1",
                         "iperf3: error - unable to connect to server: Connection refused",
                         "root@evk1100-1-0-0:~# "])
    [c] = bench.run(cycles=1)
    assert c.iperf is False and c.receiver_mbps is None
    assert "Connection refused" in c.errors[0]
    assert c.poweroff is True


def test_any_hostname_is_accepted():
    assert plan.PROMPT.match("root@evb3000:~# ")
    assert plan.PROMPT.match("root@evk1100-1-0-0:~#")
    assert not plan.PROMPT.match("root@evb3000:~# iperf3 -c 192.168.1.1")
    bench = Bench(iperf=[line.replace("evk1100-1-0-0", "evb3000") for line in IPERF_OUTPUT])
    [c] = bench.run(cycles=1)
    assert c.iperf is True


def test_prompt_glued_to_the_echo_is_not_the_end_of_iperf():
    bench = Bench(iperf=["root@evk1100-1-0-0:~# iperf3 -c 192.168.1.1", *IPERF_OUTPUT[1:]])
    [c] = bench.run(cycles=1)
    assert c.iperf is True and c.receiver_mbps == 938


def test_poweroff_timeout_still_cuts_power():
    bench = Bench(poweroff=False)
    [c] = bench.run(cycles=1)
    assert c.poweroff is False
    assert bench.sent[-1] == (PSU, "output_off")
    assert plan.SETTLE_AFTER_POWEROFF not in bench.slept


def test_serial_err_is_recorded_not_fatal():
    bench = Bench(reject=[(DUT, "sendln ./phy.sh")])
    results = bench.run(cycles=2)
    assert len(results) == 2
    assert results[0].phy_regs is None and "phy.sh" in results[0].errors[0]


def test_psu_err_stops_the_plan_with_results_so_far():
    bench = Bench()
    bench.cmd_calls = 0
    original = bench.cmd

    def cmd(service, line):
        if (service, line) == (PSU, "output_on") and bench.sent.count((PSU, "output_on")) == 1:
            bench.sent.append((service, line))
            raise plan.PlanError(f"{PSU} output_on: ERR")
        return original(service, line)

    with pytest.raises(plan.PlanError) as info:
        plan.run(cmd, bench.dut, sleep=bench.sleep, cycles=5)
    assert len(info.value.cycles) == 1
    assert bench.sent[-1] == (PSU, "output_off")


def test_ctrl_c_mid_cycle_cuts_power():
    bench = Bench(interrupt_at=(DUT, "sendln dmesg | grep eth0"))
    with pytest.raises(KeyboardInterrupt):
        bench.run(cycles=3)
    assert bench.sent[-1] == (PSU, "output_off")


def test_serial_node_in_error_gets_a_reconnect():
    bench = Bench()
    bench.dut.status = "error: could not open port 'COM9'"
    bench.run(cycles=1)
    assert bench.sent[2] == (DUT, "reconnect")


def test_parse_iperf_units():
    assert plan.parse_iperf(IPERF_OUTPUT) == (941, 938)
    assert plan.parse_iperf(["[  5] 0.00-10.00 sec 1.2 GBytes 1.05 Gbits/sec  receiver"]) \
        == (None, 1050)
    assert plan.parse_iperf(["[  5] 0.00-10.00 sec 100 KBytes 820 Kbits/sec  0  sender"]) \
        == (pytest.approx(0.82), None)


def test_summary_mentions_every_step():
    bench = Bench(iperf=["iperf3: error", "root@evk1100-1-0-0:~# "])
    results = bench.run(cycles=2)
    text = plan.summary(results)
    assert "開機       2/2 OK" in text
    assert "網路 iperf 0/2 OK" in text
    assert "關機       2/2 OK" in text
    assert "拍照" not in text
    assert "receiver no data" in text


# ------------------------------------------------------- client.Console

def test_console_expect_returns_the_lines_in_between():
    con = client.Console("Serial/COM9", subscribe=False)
    for line in ["a", "b", "done", "c"]:
        con.feed(line)
    m = con.expect(["done"], 0)
    assert (m.index, m.line, m.lines) == (1, "done", ["a", "b", "done"])
    assert con.pending() == ["c"]


def test_console_regex_and_timeout_keeps_lines():
    con = client.Console("Serial/COM9", subscribe=False)
    con.feed("x prompt")
    assert con.expect([re.compile(r"^prompt$")], 0.1) is None
    assert con.pending() == ["x prompt"]
    threading.Timer(0.1, con.feed, args=("prompt",)).start()
    assert con.expect(["nope", re.compile(r"^prompt$")], 2).index == 2
