# Main-Control — INTERFACE

測試計畫 runner。固定 service 名稱 `Main-Control`,**UI 一開就起**(launch 檔裡的 `run: main_control` 會被跳過)。

## 命令

| method | 參數 | 說明 | 回覆範例 |
|---|---|---|---|
| `run` | `<plan> [args]` | 執行 `plans/<plan>`(只能是那個資料夾底下的 `.py`)。一次只跑一份 | `OK started evk_power_cycle.py --cycles 1 (pid 4908)` |
| `abort` | — | 等同 Ctrl+C;60 s 內沒結束就殺掉 | `OK aborting evk_power_cycle.py` |
| `status` | — | `idle` / `running <plan> (N min)` / `done` / `failed` / `aborted <plan> (exit N)` | `OK running evk_power_cycle.py (12.5 min)` |

* 計畫以子行程執行:`python -m teststation.nodes.main_control.runner plans/<plan> [args]`,cwd 是 repo 根目錄。
  跟手動 `uv run python plans/<plan>` 行為相同。
* **abort 走 `KeyboardInterrupt`**,計畫的 `except KeyboardInterrupt` / `finally` 照樣會跑。
  runner 把 `time.sleep` 換成可被 abort 叫醒的版本 —— Windows 上 `_thread.interrupt_main()`
  叫不醒原生的 `time.sleep`(實測要等它睡完)。
* **不正常結束(abort、例外、exit code 非 0)時補關輸出**:站上所有 `PEL-3031E/*` 下 `load_off`,
  再對所有 `PFR-100L/*` 下 `output_off`。結果印在 `raw`(`--- safety: PFR-100L/COM7 output_off -> OK`)。
* 不碰 Log。

## Topic

| topic | 內容 |
|---|---|
| `Main-Control/raw` | 計畫 stdout / stderr 的每一行,外加 `--- run ...`、`--- done ... (exit 0)` 這類標記 |
| `Main-Control/status` | `ok`,1 Hz |
| `Main-Control/activity` | service 呼叫、計畫結束 |
