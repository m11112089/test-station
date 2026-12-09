"""`uv run visualization <data.csv>` —— 事後產生互動式報告。

**記錄與視覺化是分開的。** Log 只負責把選定的 topic 寫成 CSV;要看圖就拿那個 CSV
跑這個指令。好處是想換畫法、想重畫半年前的 run,都不必重跑測試 ——
CSV 才是資料,報告只是它的一種樣子。

```
uv run visualization logs/2026-09-21_101548_burn_in_45C/data.csv
uv run visualization data.csv -o /tmp/看一下.html --open
uv run visualization data.csv --events logs/plan_evk_power_cycle_*.csv
```

`--events` 吃測試計畫寫的 CSV(要有 `cycle`、`started`、`errors` 欄),每個 cycle
畫一段底色:綠 = 成功、紅 = 失敗(errors 不是空的,或任何欄位是 FAIL)。
一段從 `started` 開始,到電源供應器的 power 回到 0 為止(DUT 斷電);找不到
power 的 topic 或量不到斷電時,就用 `--cycle-length` 當長度。
"""

from __future__ import annotations

import argparse
import csv
import sys
import webbrowser
from pathlib import Path

from .nodes.log import report, sync

OFF_WATTS = 0.1
"""power 低於這個值算 DUT 斷電。"""
OFF_HOLD_MS = 5_000
"""要連續斷電這麼久才算數,避免開機途中的瞬間掉落被當成結束。"""
CYCLE_LENGTH = 5 * 60.0
"""量不到斷電時,一段的預設長度(秒)。"""


def _power(series: list[sync.Series], topic: str = "") -> sync.Series | None:
    """要用來判斷斷電的 series:指定的 topic,否則第一條以 /power 結尾的。"""
    for s in series:
        if (s.topic == topic) if topic else s.topic.endswith("/power"):
            return s
    return None


def _power_off(power: sync.Series | None, start: int, limit: int) -> int | None:
    """start 之後,power 先上來、再連續 OFF_HOLD_MS 都低於 OFF_WATTS 的那一刻。"""
    if power is None:
        return None
    on = False
    off_since: int | None = None
    for t, v in zip(power.t, power.v):
        if t < start:
            continue
        if t > limit:
            break
        if v >= OFF_WATTS:
            on, off_since = True, None
        elif on:
            off_since = t if off_since is None else off_since
            if t - off_since >= OFF_HOLD_MS:
                return off_since
    return None


def _failed(row: dict[str, str]) -> bool:
    return bool((row.get("errors") or "").strip()) or any(
        (v or "").strip() == "FAIL" for v in row.values())


def load_events(paths: list[Path], series: list[sync.Series], *, power_topic: str = "",
                cycle_length: float = CYCLE_LENGTH) -> list[dict]:
    """測試計畫的 CSV → 報告的 bands(每個 cycle 一段,帶 ok / label / detail)。"""
    starts: list[tuple[int, Path, dict[str, str]]] = []
    for path in paths:
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                try:
                    starts.append((sync.to_ms(row["started"] + ".000"), path, row))
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    starts.sort(key=lambda item: item[0])

    power = _power(series, power_topic)
    fallback = int(cycle_length * 1000)
    bands = []
    for i, (t0, path, row) in enumerate(starts):
        limit = starts[i + 1][0] if i + 1 < len(starts) else t0 + 24 * 3600 * 1000
        t1 = _power_off(power, t0, limit) or min(t0 + fallback, limit)
        ok = not _failed(row)
        bands.append({
            "t0": t0, "t1": t1, "ok": ok,
            "label": f"#{row.get('cycle', '?')}",
            "detail": f"{path.name} cycle {row.get('cycle', '?')}: "
                      + ("OK" if ok else (row.get("errors") or "FAIL")),
        })
    return bands


def build(csv_path: Path, output: Path | None = None, title: str = "",
          events: list[Path] | None = None, power_topic: str = "",
          cycle_length: float = CYCLE_LENGTH) -> Path:
    """讀 CSV,寫出報告,回傳它的路徑。"""
    series = sync.load(csv_path)
    if not series:
        raise ValueError(f"{csv_path} 裡沒有可畫的資料")
    bands = load_events(events or [], series, power_topic=power_topic,
                        cycle_length=cycle_length)
    data = report.build_data(
        series, title=title or csv_path.parent.name or csv_path.stem, bands=bands
    )
    target = output or csv_path.with_name("report.html")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(report.render(data), encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="visualization", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path, help="Log 產出的 data.csv")
    parser.add_argument("-o", "--output", type=Path,
                        help="輸出的 HTML(預設:CSV 旁邊的 report.html)")
    parser.add_argument("-t", "--title", default="", help="報告標題(預設:run 資料夾名)")
    parser.add_argument("--events", type=Path, nargs="+", default=[],
                        help="測試計畫的結果 CSV,每個 cycle 用綠 / 紅底標出成功 / 失敗")
    parser.add_argument("--power-topic", default="",
                        help="判斷 DUT 斷電用的 topic(預設:第一條以 /power 結尾的)")
    parser.add_argument("--cycle-length", type=float, default=CYCLE_LENGTH,
                        help=f"量不到斷電時一段的長度(秒),預設 {CYCLE_LENGTH:g}")
    parser.add_argument("--open", action="store_true", help="產生後用瀏覽器打開")
    args = parser.parse_args(argv)

    for path in [args.csv, *args.events]:
        if not path.is_file():
            print(f"ERR 找不到 {path}", file=sys.stderr)
            return 1
    try:
        target = build(args.csv, args.output, args.title, args.events, args.power_topic,
                       args.cycle_length)
    except (ValueError, OSError) as exc:
        print(f"ERR {exc}", file=sys.stderr)
        return 1

    size = target.stat().st_size
    print(f"{target}  ({size / 1024 / 1024:.1f} MB,plotly 已內嵌,離線可看)")
    if args.open:
        webbrowser.open(target.resolve().as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
