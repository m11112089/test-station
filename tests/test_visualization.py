from pathlib import Path

from teststation import visualization
from teststation.nodes.log import sync


def _power(points: list[tuple[str, float]]) -> sync.Series:
    s = sync.Series("PFR-100L/COM7/power", unit="W", name="power")
    for when, value in points:
        s.t.append(sync.to_ms(when))
        s.v.append(value)
    return s


def _plan(tmp_path: Path) -> Path:
    path = tmp_path / "plan.csv"
    path.write_text(
        "cycle,started,boot,iperf,errors\n"
        "1,2026-12-06 10:00:00,OK,OK,\n"
        "2,2026-12-06 10:10:00,OK,FAIL,iperf: boom\n"
        "3,2026-12-06 10:20:00,OK,OK,\n",
        encoding="utf-8")
    return path


def test_events_end_at_power_off_and_mark_failures(tmp_path):
    power = _power([
        ("2026-12-06 10:00:01.000", 5.0),
        ("2026-12-06 10:00:30.000", 0.0),   # 瞬間掉落,沒維持 5 s,不算斷電
        ("2026-12-06 10:00:31.000", 5.0),
        ("2026-12-06 10:01:00.000", 0.0),
        ("2026-12-06 10:01:06.000", 0.0),
        ("2026-12-06 10:10:05.000", 5.0),
        ("2026-12-06 10:12:00.000", 0.0),
        ("2026-12-06 10:12:10.000", 0.0),
    ])
    bands = visualization.load_events([_plan(tmp_path)], [power], cycle_length=60)
    assert [(b["ok"], b["label"]) for b in bands] == [(True, "#1"), (False, "#2"), (True, "#3")]
    assert bands[0]["t1"] == sync.to_ms("2026-12-06 10:01:00.000")
    assert bands[1]["t1"] == sync.to_ms("2026-12-06 10:12:00.000")
    assert "iperf: boom" in bands[1]["detail"]
    # 第 3 次量不到斷電 → 用 cycle_length
    assert bands[2]["t1"] - bands[2]["t0"] == 60_000


def test_report_carries_bands(tmp_path):
    data = tmp_path / "data.csv"
    data.write_text("t,topic,name,value,unit\n"
                    "2026-12-06 10:00:01.000,PFR-100L/COM7/power,power,5.0,W\n"
                    "2026-12-06 10:00:10.000,PFR-100L/COM7/power,power,0.0,W\n",
                    encoding="utf-8")
    target = visualization.build(data, events=[_plan(tmp_path)])
    html = target.read_text(encoding="utf-8")
    assert '"ok":false' in html and '"label":"#2"' in html
