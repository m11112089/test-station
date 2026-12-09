"""EVK1100 上下電循環:開機 → iperf3(1G、100M)→ poweroff → 斷電 → 休息,共 50 次。

    PFR(COM7)開輸出
    等 COM9 出現 U-Boot 的 "Hit any key to stop autoboot"(120 s)
        沒等到:記一次 error,跳過本次其餘步驟(直接斷電)
    送 Enter 停下 autoboot → 1 s → Enter
    U-Boot 命令 led mio36 off → 1 s → led mio36 on → 1 s → boot
    等 COM9 出現 "root@"(任何主機名)或 "login: root (automatic login)"(120 s)
        沒等到:記一次 error,跳過本次其餘步驟(直接斷電)
    sleep SETTLE_AFTER_BOOT
    COM9 ifconfig eth0 192.168.1.100(設 IP),sleep 5 s
    COM9 iperf3 -c 192.168.1.1,等 "iperf Done." 或 prompt(120 s),解析速度
        timeout 時先送 Ctrl+C,把 shell 要回來
    COM9 ifconfig eth0 → 1 s → ethtool -S eth0 → 1 s → ./phy.sh
        記下 IP、MAC 硬體的 rx_frames、PHY 暫存器 0x00–0x1F(phy.sh 要先放到 /home/root/)
    COM9 ethtool -s eth0 speed 100 duplex full autoneg on(只廣告 100M 全雙工,重新協商)
    sleep 15 s
    COM9 iperf3 -c 192.168.1.1(同上),再做一次 ifconfig → ethtool -S → ./phy.sh
    COM9 dmesg | grep eth0,確認有 "Link is Up - 100Mbps"
    COM9 poweroff,等 "reboot: Power down"(120 s),收到後再等 20 s
    PFR 關輸出
    sleep REST(最後一次之後不睡)
    ifconfig / ethtool / dmesg 各等 echo 與 prompt 最多 10 s;輸出逐行寫進計畫的 log。
    最後印出:網路速度統計、各步驟成功次數、每次的結果

每一步沒等到只記 error、繼續往下(開機除外)。每次的結果即時寫進
``logs/plan_evk_power_cycle_<開始時間>.csv``,跑到一半中斷也留得住。

流程:
  1. UI 開 launch 檔起 PFR-100L(COM7)、Serial(COM9)與 Log。
     **PFR 的電壓 / 限流要先設好**(launch 的 setting 或面板)—— 計畫只開關輸出,不設值。
  2. ``uv run python plans/evk_power_cycle.py``(``--cycles 1 --rest 0`` 可先試跑一輪)
  3. Ctrl+C 隨時中止:一律先關 PFR 輸出,再印出已完成的統計。

開始前計畫會先關一次 PFR 輸出、等 10 s,確保第 1 輪是從斷電開始(不然等不到開機訊息)。
板子斷電時 USB-UART 若跟著消失,Serial node 會在 30 s 後放棄重連(``error``);
計畫上電後看到 ``error`` 會自己下 ``reconnect``。
"""

from __future__ import annotations

import argparse
import csv
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

from teststation import client

PSU = "PFR-100L/COM7"
DUT = "Serial/COM9"

CYCLES = 50
REST = 5 * 60

AUTOBOOT_PATTERNS = ("Hit any key to stop autoboot",)
"""上電後先等 U-Boot 的倒數,送 Enter 停下來,在 U-Boot 裡做事再 boot。"""
ENTER = r"send \r"
"""Serial node 的 send 認 ``\r``:只送一個 CR(U-Boot 的 Enter)。"""
UBOOT_COMMANDS = ("led mio36 off", "led mio36 on", "boot")
"""停下 autoboot 之後依序送的 U-Boot 命令,每個之間隔 UBOOT_STEP。"""
UBOOT_STEP = 1.0

BOOT_PATTERNS = ("root@", "login: root (automatic login)")
"""不綁主機名:板子換名字(evk1100-1-0-0、evb3000 ...)計畫照樣能用。"""
BOOT_TIMEOUT = 120.0
SETTLE_AFTER_BOOT = 40.0

IPERF = "iperf3 -c 192.168.1.1"
IPERF_TIMEOUT = 120.0
PROMPT = re.compile(r"^root@[^\s:]+:~#\s*$")
"""整行只有 prompt 才算。用子字串的話,剛好跟 echo 黏在同一行的
``root@<主機名>:~# iperf3 -c ...`` 會被當成「iperf 結束了」。"""

SHELL_TIMEOUT = 10.0
"""ifconfig / ethtool / dmesg 這類馬上回來的命令,等 echo 跟 prompt 各最多這麼久。"""
IFCONFIG = "ifconfig eth0"
_INET = re.compile(r"\binet (?:addr:)?(\d+\.\d+\.\d+\.\d+)")
SET_IP = "ifconfig eth0 192.168.1.100"
SETTLE_AFTER_IP = 5.0
"""設完 IP 後等這麼久再跑 iperf3。"""
SET_100M = "ethtool -s eth0 speed 100 duplex full autoneg on"
SETTLE_AFTER_100M = 15.0
"""改速後 link 會斷一下再重新連上,等它回來才測第二次 iperf。"""
MAC_STATS = "ethtool -S eth0"
"""MAC(GEM)硬體計數器。ifconfig 的 RX packets 是驅動交給 Linux 才算;這裡的 rx_frames 是
MAC 從 RGMII 收到就算 —— RX packets 0 時分得出「MAC 沒收到」(硬體)還是「沒交上來」(驅動 / DMA)。"""
_RX_FRAMES = re.compile(r"^\s*rx_frames:\s*(\d+)\s*$")
PHY_DUMP = "./phy.sh"
"""板子 /home/root/phy.sh(repo 的 scripts/phy.sh):用 phytool 印出 PHY 暫存器 0x00–0x1F。
console 登入後就在 /home/root,所以用相對路徑。"""
_PHY_REG = re.compile(r"^Register 0x([0-9a-fA-F]{2}):\s*(?:0x)?([0-9a-fA-F]+)\s*$")
_MMD_REG = re.compile(r"^MMD (\d+)\.0x([0-9a-fA-F]{2}):\s*(?:0x)?([0-9a-fA-F]+)\s*$")
DMESG = "dmesg | grep eth0"
LINK_100M = "Link is Up - 100Mbps"
_KERNEL = re.compile(r"^\s*\[\s*\d+\.\d+\]")  # kernel log 印到 console 上的行

POWEROFF_PATTERNS = ("reboot: Power down",)
POWEROFF_TIMEOUT = 120.0
SETTLE_AFTER_POWEROFF = 20.0
"""收到 "reboot: Power down" 之後,等這麼久才關 PFR 輸出。沒收到就不等(已經等了 120 s)。"""

_BITRATE = re.compile(r"([\d.]+)\s+([KMG]?)bits/sec.*\b(sender|receiver)\s*$")
_SCALE = {"": 1e-6, "K": 1e-3, "M": 1.0, "G": 1e3}


class PlanError(Exception):
    """某道命令回了 ERR。"""


class Console(Protocol):
    """``client.Console`` 用得到的部分;測試換成假的。"""

    service: str
    status: str

    def flush(self) -> None: ...

    def expect(self, patterns, timeout: float) -> client.Match | None: ...


def log(text: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {text}", flush=True)


def cmd(service: str, line: str) -> str:
    reply = client.call(service, line)
    log(f"{service:16} {line:24} -> {reply}")
    if not reply.startswith("OK"):
        raise PlanError(f"{service} {line}: {reply}")
    return reply


def parse_iperf(lines: list[str]) -> tuple[float | None, float | None]:
    """iperf3 client 的結尾兩行 → (sender, receiver) Mbits/s;找不到的是 None。

        [  5]   0.00-10.00  sec  1.10 GBytes   941 Mbits/sec    0             sender
        [  5]   0.00-10.04  sec  1.10 GBytes   938 Mbits/sec                  receiver
    """
    found: dict[str, float] = {}
    for line in lines:
        m = _BITRATE.search(line)
        if m:
            found[m.group(3)] = float(m.group(1)) * _SCALE[m.group(2)]
    return found.get("sender"), found.get("receiver")


# ------------------------------------------------------------------ 結果

@dataclass
class Cycle:
    number: int
    started: str = ""
    boot: bool | None = None
    iperf: bool | None = None
    sender_mbps: float | None = None
    receiver_mbps: float | None = None
    eth0_ip: str | None = None
    rx_frames: int | None = None
    """ethtool -S 的 rx_frames(MAC 硬體收到的 frame 數)。"""
    phy_regs: str | None = None
    """./phy.sh 讀到的 PHY 暫存器,``00=1140 01=7949 ...``。"""
    mmd: str | None = None
    """./phy.sh 讀到的 MMD 暫存器,``2.00=0008 2.01=0083 2.02=4001 ...``。"""
    set_100m: bool | None = None
    iperf_100m: bool | None = None
    sender_100m: float | None = None
    receiver_100m: float | None = None
    eth0_ip_100m: str | None = None
    rx_frames_100m: int | None = None
    phy_regs_100m: str | None = None
    mmd_100m: str | None = None
    link_100m: bool | None = None
    """dmesg 裡有沒有 "Link is Up - 100Mbps"。"""
    poweroff: bool | None = None
    errors: list[str] = field(default_factory=list)
    """None = 沒跑到(例如開機失敗就跳過了)。"""

    def error(self, text: str) -> None:
        self.errors.append(text)
        log(f"!! cycle {self.number}: {text}")


CSV_FIELDS = ("cycle", "started", "boot", "iperf", "sender_mbps", "receiver_mbps",
              "eth0_ip", "rx_frames", "phy_regs", "mmd", "set_100m", "iperf_100m", "sender_100m",
              "receiver_100m", "eth0_ip_100m", "rx_frames_100m", "phy_regs_100m", "mmd_100m",
              "link_100m",
              "poweroff", "errors")


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "OK" if value else "FAIL"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def row(c: Cycle) -> list[str]:
    return [_cell(v) for v in (c.number, c.started, c.boot, c.iperf, c.sender_mbps,
                               c.receiver_mbps, c.eth0_ip, c.rx_frames, c.phy_regs, c.mmd,
                               c.set_100m, c.iperf_100m, c.sender_100m, c.receiver_100m,
                               c.eth0_ip_100m, c.rx_frames_100m, c.phy_regs_100m, c.mmd_100m,
                               c.link_100m,
                               c.poweroff)] + ["; ".join(c.errors)]


# ------------------------------------------------------------------ 計畫

def _ensure_connected(cmd: Callable[[str, str], str], consoles: list[Console]) -> None:
    """Serial node 斷線太久會停在 error、不再自己重連;上電後幫它一把。"""
    for console in consoles:
        if console.status.startswith("error"):
            log(f"{console.service} is '{console.status}', reconnecting")
            cmd(console.service, "reconnect")


def shell(cmd: Callable[[str, str], str], dut: Console, command: str, c: Cycle,
          timeout: float = SHELL_TIMEOUT) -> list[str] | None:
    """在 COM9 打一行命令,回傳它印的輸出(不含 echo 與 prompt),逐行寫進計畫的 log。
    沒等到 echo 或 prompt 就記 error、回 None。

    先等 echo(結尾是命令本身的那行)再等 prompt:上一個命令的 prompt 可能在 flush
    之後才到,直接等 prompt 會被它騙。"""
    dut.flush()
    cmd(DUT, f"sendln {command}")
    if dut.expect((re.compile(re.escape(command) + r"\s*$"),), timeout) is None:
        c.error(f"{command}: no echo within {timeout:g}s")
        return None
    m = dut.expect((PROMPT,), timeout)
    if m is None:
        c.error(f"{command}: no prompt within {timeout:g}s")
        return None
    output = [line.rstrip() for line in m.lines[:-1] if line.strip()]
    for line in output:
        log(f"  {line}")
    return output


def check_eth0(cmd: Callable[[str, str], str], dut: Console, c: Cycle) -> str | None:
    """``ifconfig eth0`` → eth0 的 IPv4(沒有就記 error、回 None)。"""
    output = shell(cmd, dut, IFCONFIG, c)
    if output is None:
        return None
    for line in output:
        ip = _INET.search(line)
        if ip:
            return ip.group(1)
    c.error(f"ifconfig: eth0 has no IPv4 address: {output[0] if output else '(no output)'}")
    return None


def iperf(cmd: Callable[[str, str], str], dut: Console, c: Cycle, sleep: Callable[[float], None],
          label: str) -> tuple[bool, float | None, float | None]:
    """跑一次 iperf3 → (成功, sender, receiver)。timeout 就送 Ctrl+C,把 shell 要回來。"""
    dut.flush()
    cmd(DUT, f"sendln {IPERF}")
    m = dut.expect(("iperf Done.", PROMPT), IPERF_TIMEOUT)
    if m is None:
        c.error(f"{label}: no 'iperf Done.' or prompt within {IPERF_TIMEOUT:g}s")
        cmd(DUT, r"send \x03")  # Ctrl+C:iperf3 還佔著 shell,後面的命令才打得進去
        sleep(1)
        return False, None, None
    if m.index == 2:
        said = [line.strip() for line in m.lines[:-1] if line.strip()]
        c.error(f"{label}: ended without 'iperf Done.': {said[-1] if said else '(no output)'}")
        return False, None, None
    sender, receiver = parse_iperf(m.lines)
    if receiver is None:
        c.error(f"{label}: 'iperf Done.' but no receiver bitrate in the output")
        return False, sender, None
    log(f"{label}: sender {sender} / receiver {receiver} Mbits/s")
    return True, sender, receiver


def mac_stats(cmd: Callable[[str, str], str], dut: Console, c: Cycle) -> int | None:
    """``ethtool -S eth0`` → ``rx_frames``(輸出整段寫進 log)。不算 error:只是診斷資料。"""
    output = shell(cmd, dut, MAC_STATS, c)
    for line in output or []:
        m = _RX_FRAMES.match(line)
        if m:
            return int(m.group(1))
    return None


def parse_phy(lines: list[str]) -> tuple[str | None, str | None]:
    """phy.sh 的輸出 → (標準暫存器, MMD 暫存器),各串成一格:
    ``00=1140 01=7949 ... 1f=0300`` 與 ``2.00=0008 2.01=0083 ...``。讀失敗的 MMD 行不列。"""
    regs = [m.groups() for m in map(_PHY_REG.match, lines) if m]
    mmds = [m.groups() for m in map(_MMD_REG.match, lines) if m]
    return (" ".join(f"{reg.lower()}={int(value, 16):04x}" for reg, value in regs) or None,
            " ".join(f"{dev}.{reg.lower()}={int(value, 16):04x}" for dev, reg, value in mmds)
            or None)


def phy_regs(cmd: Callable[[str, str], str], dut: Console,
             c: Cycle) -> tuple[str | None, str | None]:
    """``./phy.sh`` → (標準暫存器, MMD 暫存器),方便在 CSV 裡比對好壞兩次開機。
    印不出暫存器(沒有 phy.sh / phytool)不算 error。"""
    output = shell(cmd, dut, PHY_DUMP, c)
    regs, mmd = parse_phy(output or [])
    if regs is None and output:
        log(f"phy.sh: no registers ({output[-1]})")
    return regs, mmd


def diagnose(cmd: Callable[[str, str], str], dut: Console, c: Cycle,
             sleep: Callable[[float], None]
             ) -> tuple[str | None, int | None, str | None, str | None]:
    """iperf 之後的診斷:ifconfig → 1 s → ethtool -S → 1 s → ./phy.sh。
    回傳 (eth0 IP, MAC 的 rx_frames, PHY 暫存器)。"""
    ip = check_eth0(cmd, dut, c)
    sleep(1)
    frames = mac_stats(cmd, dut, c)
    sleep(1)
    return ip, frames, *phy_regs(cmd, dut, c)


def network(cmd: Callable[[str, str], str], dut: Console, c: Cycle,
            sleep: Callable[[float], None]) -> None:
    """設 IP → 5 s → iperf3 → 診斷 → 降到 100M → iperf3 → 診斷 → dmesg | grep eth0。
    診斷 = ifconfig → 1 s → ethtool -S → 1 s → ./phy.sh。
    每一步失敗都只記 error,照樣往下做。"""
    output = shell(cmd, dut, SET_IP, c)
    if output is not None:
        # 成功時不印東西;kernel 的 log 行不算
        said = [line for line in output if not _KERNEL.match(line)]
        if said:
            c.error(f"set IP: {said[-1]}")
    sleep(SETTLE_AFTER_IP)

    c.iperf, c.sender_mbps, c.receiver_mbps = iperf(cmd, dut, c, sleep, "iperf")
    c.eth0_ip, c.rx_frames, c.phy_regs, c.mmd = diagnose(cmd, dut, c, sleep)

    output = shell(cmd, dut, SET_100M, c)
    if output is not None:
        # ethtool 成功時不印東西;"not found" 之類的就是失敗。
        # console 上同時會冒出 kernel 的 "[  75.6] macb ...: Link is Down",那不算。
        said = [line for line in output if not _KERNEL.match(line)]
        c.set_100m = not said
        if said:
            c.error(f"set 100M: {said[-1]}")
    sleep(SETTLE_AFTER_100M)

    c.iperf_100m, c.sender_100m, c.receiver_100m = iperf(cmd, dut, c, sleep, "iperf 100M")
    c.eth0_ip_100m, c.rx_frames_100m, c.phy_regs_100m, c.mmd_100m = diagnose(cmd, dut, c, sleep)

    output = shell(cmd, dut, DMESG, c)
    if output is not None:
        c.link_100m = any(LINK_100M in line for line in output)
        if not c.link_100m:
            c.error(f"dmesg: no '{LINK_100M}'")


def run_cycle(number: int, cmd: Callable[[str, str], str], dut: Console,
              sleep: Callable[[float], None]) -> Cycle:
    c = Cycle(number, started=f"{datetime.now():%Y-%m-%d %H:%M:%S}")
    log(f"===== cycle {number} =====")
    try:
        # ---- 開機
        dut.flush()
        cmd(PSU, "output_on")
        _ensure_connected(cmd, [dut])
        if dut.expect(AUTOBOOT_PATTERNS, BOOT_TIMEOUT) is None:
            c.boot = False
            c.error(f"u-boot: no '{AUTOBOOT_PATTERNS[0]}' within {BOOT_TIMEOUT:g}s")
            return c
        cmd(DUT, ENTER)
        sleep(UBOOT_STEP)
        cmd(DUT, ENTER)
        for i, command in enumerate(UBOOT_COMMANDS):
            if i:
                sleep(UBOOT_STEP)
            cmd(DUT, f"sendln {command}")
        c.boot = dut.expect(BOOT_PATTERNS, BOOT_TIMEOUT) is not None
        if not c.boot:
            c.error(f"boot: no {' / '.join(BOOT_PATTERNS)} within {BOOT_TIMEOUT:g}s")
            return c

        # ---- 網路
        sleep(SETTLE_AFTER_BOOT)
        network(cmd, dut, c, sleep)

        # ---- 關機
        dut.flush()
        cmd(DUT, "sendln poweroff")
        c.poweroff = dut.expect(POWEROFF_PATTERNS, POWEROFF_TIMEOUT) is not None
        if c.poweroff:
            sleep(SETTLE_AFTER_POWEROFF)
        else:
            c.error(f"poweroff: no 'reboot: Power down' within {POWEROFF_TIMEOUT:g}s")
    except PlanError as exc:
        if str(exc).startswith(PSU):
            raise  # 電源不聽話,後面幾十輪都沒有意義
        c.error(str(exc))
    finally:
        try:
            cmd(PSU, "output_off")
        except Exception as exc:
            log(f"!! {PSU} output_off failed: {exc}")
            raise
    return c


def run(cmd: Callable[[str, str], str], dut: Console, *,
        sleep: Callable[[float], None] = time.sleep, cycles: int = CYCLES,
        rest: float = REST, on_cycle: Callable[[Cycle], None] = lambda c: None) -> list[Cycle]:
    """跑完(或被 Ctrl+C / 電源 ERR 打斷)時,回傳已完成的那幾輪。打斷的例外照樣往外丟,
    結果放在例外的 ``cycles`` 屬性上,讓 main 還是能印統計。"""
    results: list[Cycle] = []
    try:
        cmd(PSU, "output_off")  # 從斷電開始,第 1 輪才等得到開機訊息
        sleep(10)
        for number in range(1, cycles + 1):
            c = run_cycle(number, cmd, dut, sleep)
            results.append(c)
            on_cycle(c)
            if number < cycles:
                log(f"rest {rest / 60:g} min")
                sleep(rest)
    except BaseException as exc:
        exc.cycles = results  # type: ignore[attr-defined]
        raise
    return results


# ------------------------------------------------------------------ 統計

def _count(results: list[Cycle], attr: str) -> str:
    ran = [getattr(c, attr) for c in results if getattr(c, attr) is not None]
    return f"{sum(ran)}/{len(ran)} OK" + (f"(另有 {len(results) - len(ran)} 次沒跑到)"
                                          if len(ran) < len(results) else "")


def _stats(values: list[float]) -> str:
    if not values:
        return "no data"
    text = f"min {min(values):.1f} / avg {statistics.mean(values):.1f} / max {max(values):.1f} Mbits/s"
    if len(values) > 1:
        text += f", stdev {statistics.stdev(values):.1f}"
    return f"{text}(n={len(values)})"


def summary(results: list[Cycle]) -> str:
    lines = [
        "",
        f"========== 統計:{len(results)} 次 ==========",
        f"開機       {_count(results, 'boot')}",
        f"網路 iperf {_count(results, 'iperf')}",
        f"  receiver {_stats([c.receiver_mbps for c in results if c.receiver_mbps is not None])}",
        f"  sender   {_stats([c.sender_mbps for c in results if c.sender_mbps is not None])}",
        f"降速 100M  {_count(results, 'set_100m')},dmesg link 100M {_count(results, 'link_100m')}",
        f"100M iperf {_count(results, 'iperf_100m')}",
        f"  receiver {_stats([c.receiver_100m for c in results if c.receiver_100m is not None])}",
        f"  sender   {_stats([c.sender_100m for c in results if c.sender_100m is not None])}",
        f"關機       {_count(results, 'poweroff')}",
        "",
        f"{'#':>3}  {'boot':4}  {'iperf':5}  {'recv Mbps':>9}  {'100M':4}  {'iperf':5}  "
        f"{'recv Mbps':>9}  {'eth0 ip':15}  {'poweroff':8}  errors",
    ]
    for c in results:
        cells = [_cell(v) for v in (c.boot, c.iperf, c.receiver_mbps, c.link_100m, c.iperf_100m,
                                    c.receiver_100m, c.eth0_ip, c.poweroff)]
        lines.append(f"{c.number:>3}  {cells[0]:4}  {cells[1]:5}  {cells[2]:>9}  {cells[3]:4}  "
                     f"{cells[4]:5}  {cells[5]:>9}  {cells[6]:15}  {cells[7]:8}  "
                     f"{'; '.join(c.errors)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cycles", type=int, default=CYCLES, help="次數,預設 50")
    parser.add_argument("--rest", type=float, default=REST / 60,
                        help=f"每次斷電後休息幾分鐘,預設 {REST / 60:g}")
    args = parser.parse_args(argv)

    sys.stdout.reconfigure(errors="replace")
    out = Path("logs") / f"plan_evk_power_cycle_{datetime.now():%Y-%m-%d_%H%M%S}.csv"
    out.parent.mkdir(exist_ok=True)
    results: list[Cycle] = []
    code = 0
    with client.session("plan-evk-power-cycle"), out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_FIELDS)

        def record(c: Cycle) -> None:
            writer.writerow(row(c))
            f.flush()

        dut = client.Console(DUT)
        time.sleep(2)  # 等訂閱跟 node 配對好
        try:
            for service in (PSU, DUT):  # 都在才開始,不然跑 25 小時才發現少一台
                client.call(service, "describe")
            results = run(cmd, dut, cycles=args.cycles, rest=args.rest * 60,
                          on_cycle=record)
        except KeyboardInterrupt as exc:
            results = getattr(exc, "cycles", results)
            log("aborted by user (PFR output off)")
            code = 130
        except (PlanError, client.ServiceUnavailable) as exc:
            results = getattr(exc, "cycles", results)
            log(f"stopped: {exc}")
            code = 1
        finally:
            dut.close()
    print(summary(results))
    print(f"\n每次的結果:{out}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
