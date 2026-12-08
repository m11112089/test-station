# Serial — INTERFACE

通用 COM 收送 node:接任何講文字的序列埠裝置(DUT console、開發板、AT 命令模組…),
用法類似 TeraTerm + TTL 巨集。

Service 名稱:`Serial/<port>`,例如 `Serial/COM9`。

**連上時什麼都不送**(打一個 Enter 都可能是一道命令)。不掃描,一定要給 `--port`。

## 命令

| method | 參數 | 說明 | 回覆範例 |
|---|---|---|---|
| `send` | `<text>` | 送出,**不加換行**。可寫 `\r \n \t \e \0 \\ \xHH` | `OK 3 bytes` |
| `sendln` | `<text>` | 送出並加換行(見 `set_eol`)。跳脫字元同上 | `OK 9 bytes` |
| `wait` | `<timeout> <text>` | 最多等 `timeout` 秒(0 < t ≤ 3600),等 `text` 出現;回覆是那一行到符合處 | `OK root@evk1100:~#` |
| `waitln` | `<timeout> <text>` | 同上,但要等**整行**收完;回覆是含 `text` 的那整行 | `OK Linux evk1100 5.15.36-xilinx ...` |
| `flushrecv` | — | 清空接收緩衝區 | `OK flushed` |
| `set_eol` | `cr` / `lf` / `crlf` | `sendln` 的換行;是 setting | `OK crlf` |
| `run_script` | `<path>` | 在背景執行 TTL 腳本(路徑相對於 repo 根目錄,可含空白) | `OK started boot.ttl (12 steps)` |
| `abort_script` | — | 中止腳本 | `OK aborted boot.ttl` |
| `script` | — | 腳本狀態:`idle` / `running <檔> line N: ...` / `done ...` / `failed ...` / `aborted ...` | `OK done boot.ttl in 3.2s` |
| `describe` / `set_channel` / `reconnect` | | 共通命令 | |

* **沒等到是 `ERR`**:`ERR 'login:' not received within 5s`。
* **`wait` 看的是緩衝區,不是「從現在開始」**。收到的字都先進緩衝區,`wait` 從上次消耗到的位置往後找、
  找到就消耗到符合處(跟 TeraTerm 一樣)—— 所以回應比 `wait` 先到也不會漏。
  反過來,很久以前收到的舊 prompt 也還在,**要等「新的」回應先 `flushrecv` 再 `sendln`**。
* **echo 也算收到的字**:Linux console 會把打進去的命令 echo 回來,`sendln seq 1 300` 之後
  `waitln 10 300` 會先比對到 echo 的那行 `seq 1 300`。要等結果,挑 echo 裡沒有的字。
* `send` / `sendln` 的參數是整行剩下的文字,**空白原樣保留**。單送一個 Enter:`send \r`。
* `wait` 的呼叫會阻塞到等到或逾時;`teststation.client.call` 會依第一個參數自動延長呼叫逾時。
* 腳本執行中,`send` / `sendln` / `wait` / `waitln` / `flushrecv` 一律回 `ERR a script is running`,
  免得吃掉腳本在等的字。要插手先 `abort_script`。
* UI 的 DUT console:輸入框按 Enter 送的是 `sendln <text>`。

## TTL 腳本

副檔名 `.ttl`,UTF-8。支援 TeraTerm 巨集的子集,**整份先解析,有任何一行不支援就整份不跑**
(回 `ERR line 2: unsupported command 'connect'`,一個字都不送)。

| 指令 | 說明 |
|---|---|
| `send <值> ...` | 送出。值可以是 `'字串'`、`"字串"`、`#13`、`#$0D`,或整數(字元碼);相鄰的串接:`'ls'#13` |
| `sendln [<值> ...]` | 同上加換行;`sendln` 不帶參數 = 只送換行 |
| `wait <字串> ...` | 等任一字串,`result` = 第幾個(1 起),逾時 = 0 |
| `waitln <字串> ...` | 同上,要整行收完 |
| `flushrecv` | 清空接收緩衝區 |
| `pause <秒>` / `mpause <毫秒>` | 等待 |
| `timeout = <秒>` / `mtimeout = <毫秒>` | `wait` 的逾時,0 = 無限等(預設,可 `abort_script`) |
| `:label` / `goto label` | |
| `if result=N goto label` | 也接受 `==`、`<>`、`!=`;`if result goto label` = 非 0 就跳 |
| `end` / `exit` | 結束 |
| `; ...` | 註解 |

**跟 TeraTerm 一樣,`wait` 逾時後腳本繼續往下跑**(`result` = 0)。沒接 `if result=0 goto` 的話,
腳本會一路跑完 —— 所以 `script` 會回 `done x.ttl in 12.0s, 1 wait(s) timed out`,activity 也記成 `ERR`。

沒有變數、沒有 `then ... endif`、沒有 `connect` / `logopen` / `messagebox`。
流程複雜的寫成 `plans/` 的 Python,直接用上面的 `sendln` / `wait` 命令。範例:[scripts/petalinux_info.ttl](../../../../scripts/petalinux_info.ttl)。

每一步都記在 activity:`SCR boot.ttl:6 wait '# ' 'login:'`、`SCR boot.ttl line 6: matched '# ': root@...`。

## Topic

| topic | 內容 |
|---|---|
| `Serial/<port>/raw` | 收到的每一行(純文字,去掉 `\r\n`)。沒換行的半行(`login: `)停 0.3 s 沒新字也會先送出 |
| `Serial/<port>/status` | `ok` / `reconnecting` / `error: <msg>`,1 Hz |
| `Serial/<port>/activity` | service 呼叫、`TX` 送出的內容、`SCR` 腳本進度 |

`raw` 可以在 Log 的 `record` 選,寫進 `console.log`。

## 啟動

```
uv run python -m teststation.nodes.serial_dut.node --port COM9
uv run python -m teststation.nodes.serial_dut.node --port COM9 --baud 9600 --format 7E1 --eol crlf
uv run python -m teststation.nodes.serial_dut.node --port COM9 --script scripts/petalinux_info.ttl
```

| 選項 | 預設 | 說明 |
|---|---|---|
| `--port` | (必填) | COM |
| `--baud` | 115200 | 鮑率 |
| `--format` | 8N1 | 資料位元 / 同位 / 停止位元,例如 `7E1`、`8N2` |
| `--eol` | cr | `sendln` 的換行(TeraTerm 預設也是 CR) |
| `--script` | — | 連上之後跑一次這份腳本(先驗語法,錯了 node 不起來) |

launch 檔:

```yaml
nodes:
  - run: serial_dut
    args: --port COM9
```

## 實機驗證

PetaLinux 2022.2(`evk1100`,5.15.36-xilinx,COM9 115200 8N1):`sendln` / `wait` / `waitln` 經 eCAL
呼叫正常;`scripts/petalinux_info.ttl` 跑完(已登入時走 `# ` 分支);`seq 1 300` 一口氣 300 行,
`raw` 收到 300/300。
