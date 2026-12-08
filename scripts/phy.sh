#!/bin/sh
# 把 PHY 的標準暫存器 0x00–0x1F 全部讀出來(需要 phytool)。
# 放在 /home/root/,chmod +x phy.sh,之後 ./phy.sh 就好;
# 別的介面 / 位址:./phy.sh eth1 7
IFACE=${1:-eth0}
ADDR=${2:-3}

if ! command -v phytool >/dev/null 2>&1; then
    echo "phy.sh: phytool not found"
    exit 1
fi

echo "Dumping PHY Registers for $IFACE (Address: $ADDR) "
echo "--- Standard Registers (0x00 - 0x1F) ---"
i=0
while [ "$i" -le 31 ]; do
    # phytool 的位置寫法是 介面/PHY 位址/暫存器,例如 eth0/3/0
    value=$(phytool read "$IFACE/$ADDR/$i" 2>&1) || value="ERROR ($value)"
    printf "Register 0x%02x: %s\n" "$i" "$value"
    i=$((i + 1))
done

# MMD 間接讀取(datasheet 4.x):0x0D 寫 device,0x0E 寫暫存器號,
# 0x0D 再寫 0x4000|device(data、不自動遞增),然後讀 0x0E。
mmd_read() {
    phytool write "$IFACE/$ADDR/13" "$1" &&
    phytool write "$IFACE/$ADDR/14" "$2" &&
    phytool write "$IFACE/$ADDR/13" "$(printf '0x%04x' $((0x4000 | $1)))" &&
    phytool read "$IFACE/$ADDR/14"
}

echo "--- MMD 2 (strap status / RGMII pad skew) ---"
for reg in 0 1 2 3 4 5 6 8; do
    # 2.0 Common Control、2.1 Strap Status、2.2 Strap Override(RW)、2.3 Strap Status(RO)、
    # 2.4/2.5/2.6/2.8 RGMII pad skew
    value=$(mmd_read 2 "$reg" 2>&1) || value="ERROR ($value)"
    printf "MMD 2.0x%02x: %s\n" "$reg" "$value"
done
