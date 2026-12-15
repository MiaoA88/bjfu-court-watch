"""每日启动和通知正文；复用扫描测试替身。"""
from datetime import date

import pytest

from src import cli
from src.ehall import TransportError
from test_cli import write_config as cli_config, make_args, slot, stub_pipeline


def write_config(tmp_path, **overrides):
    overrides.setdefault("notify", {"provider": "wxpusher_spt", "announce_schedule_changes": False})
    return cli_config(tmp_path, **overrides)


def test_start_notification_sent_once_per_day(tmp_path, monkeypatch):
    cfg = write_config(tmp_path)
    recorder = stub_pipeline(monkeypatch, [slot(date(2026, 11, 2), 20, 21)])

    assert cli.cmd_watch(make_args(cfg, "2026-11-02T15:00:00")) == 0
    starts = [t for t, _ in recorder.sent if "启动" in t]
    assert len(starts) == 1

    # 同日第二次：不再发
    assert cli.cmd_watch(make_args(cfg, "2026-11-02T15:05:00")) == 0
    assert len([t for t, _ in recorder.sent if "启动" in t]) == 1

    assert cli.cmd_watch(make_args(cfg, "2026-11-03T15:00:00")) == 0
    assert len([t for t, _ in recorder.sent if "启动" in t]) == 2


def test_start_notification_body_shows_schedule(tmp_path, monkeypatch):
    cfg = write_config(
        tmp_path,
        schedule=[
            {"weekday": 1, "time_windows": ["20:00-21:00"]},
            {"weekday": 6, "time_windows": ["14:00-22:00"]},
        ],
    )
    recorder = stub_pipeline(monkeypatch, [])
    assert cli.cmd_watch(make_args(cfg, "2026-11-02T15:00:00")) == 0

    body = next(b for t, b in recorder.sent if "启动" in t)
    assert "周一 20:00-21:00" in body
    assert "周六 14:00-22:00" in body
    assert "本次要查" in body


def test_start_notification_can_be_disabled(tmp_path, monkeypatch):
    cfg = write_config(tmp_path, notify={"provider": "wxpusher_spt", "announce_start": False})
    recorder = stub_pipeline(monkeypatch, [])
    assert cli.cmd_watch(make_args(cfg, "2026-11-02T15:00:00")) == 0
    assert [t for t, _ in recorder.sent if "启动" in t] == []


def test_start_notification_still_sent_outside_window(tmp_path, monkeypatch):
    """窗口外也要发：这是判断"调度器到底有没有派活"的唯一信号。

    2026-11-04 全天没有任何消息，就是因为唯一一次 schedule 落在 04:31，
    被窗口闸门挡住后直接 return，连启动通知都没发。
    """
    cfg = write_config(tmp_path)
    recorder = stub_pipeline(monkeypatch, [])
    assert cli.cmd_watch(make_args(cfg, "2026-11-02T23:00:00")) == 0

    starts = [t for t, _ in recorder.sent if "启动" in t]
    assert len(starts) == 1
    body = next(b for t, b in recorder.sent if "启动" in t)
    assert "扫描窗口" in body and "之外" in body, "应说明本次落在窗口外、不会查询"
    assert "不会查询场地" in body


def test_scan_and_skip_written_to_step_summary(tmp_path, monkeypatch):
    """每次运行都写 job summary，用于在 Actions 页面核对调度频次。"""
    cfg = write_config(tmp_path)
    stub_pipeline(monkeypatch, [])
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    cli.cmd_watch(make_args(cfg, "2026-11-02T15:00:00"))
    cli.cmd_watch(make_args(cfg, "2026-11-02T23:30:00"))

    text = summary.read_text(encoding="utf-8")
    assert "扫描完成" in text and "无需推送" in text and "扫描窗口外" in text
    assert "本轮跳过" in text and "查询 1 天" in text
    assert text.count("- ") == 2


@pytest.mark.parametrize("moment,fail_query", [
    ("2026-11-04T15:00:00", False),  # 本周目标已过去
    ("2026-11-02T15:00:00", True),
])
def test_start_notice_even_without_targets_or_when_query_fails(tmp_path, monkeypatch, moment, fail_query):
    cfg = write_config(tmp_path)
    recorder = stub_pipeline(monkeypatch, [])
    def fetch(*args, **kwargs):
        if fail_query:
            raise TransportError("offline")
        pytest.fail("无目标日期不应查询")
    monkeypatch.setattr(cli, "fetch_slots", fetch)
    for _ in range(2):
        assert cli.cmd_watch(make_args(cfg, moment)) == 0
    assert len([t for t, _ in recorder.sent if "启动" in t]) == 1


def test_hit_body_contains_details_and_concise_scan_log(tmp_path, monkeypatch):
    cfg = write_config(tmp_path)
    recorder = stub_pipeline(monkeypatch, [slot(date(2026, 11, 2), 20, 21)])
    cli.cmd_watch(make_args(cfg, "2026-11-02T15:00:00"))
    body = next(b for t, b in recorder.sent if "空场" in t)
    assert "**1号场**" in body and "20:00–21:00" in body
    assert "今日第 1 次扫描 · 剩余约 83 次" in body
    assert "查询 1 天 · 检查 1 格 · 耗时" in body
    assert "更新于 11 月 2 日 15:00" in body


def test_one_new_cell_among_old_cells_has_singular_title_and_bold_only_new(tmp_path, monkeypatch):
    from test_dedup import Harness, cell
    h = Harness(tmp_path, monkeypatch)
    h.run([cell(19), cell(20, "5号场")])
    assert h.run([cell(19), cell(20, "5号场"), cell(21)])[1] == 1
    title, body = h.recorder.sent[-1]
    assert title == "🏸 周一 21:00–22:00 1 个新增空场"
    assert "本轮新增 **1** 个，当前共有 **3** 个空场" in body
    assert "19:00–20:00　6号场" in body
    assert "20:00–21:00　5号场" in body
    assert "21:00–22:00　**6号场**" in body
    assert "今日第 2 次扫描" in body


def test_multiple_new_courts_same_span_are_both_visible_and_bold(tmp_path, monkeypatch):
    from test_dedup import Harness, cell
    h = Harness(tmp_path, monkeypatch)
    h.run([cell(20, "1号场")])
    h.run([cell(20, "1号场"), cell(20, "2号场"), cell(20, "3号场")])
    title, body = h.recorder.sent[-1]
    assert title == "🏸 周一 20:00–21:00 等 2 个新增空场"
    assert "20:00–21:00　1号场、**2号场**、**3号场**" in body


def test_scan_counter_includes_failures_resets_daily_and_ignores_skips(tmp_path, monkeypatch):
    from src.state import State
    cfg = write_config(tmp_path, schedule=[{"weekday": 7, "time_windows": ["20:00-22:00"]}])
    stub_pipeline(monkeypatch, [])
    def fail(*args, **kwargs):
        raise TransportError("offline")
    monkeypatch.setattr(cli, "fetch_slots", fail)
    for moment in ("2026-11-02T15:00:00", "2026-11-02T15:05:00", "2026-11-02T23:00:00"):
        cli.cmd_watch(make_args(cfg, moment))
    assert State.load(tmp_path / "state.json").scan_count == 2
    cli.cmd_watch(make_args(cfg, "2026-11-03T15:00:00"))
    state = State.load(tmp_path / "state.json")
    assert state.scan_count == 1 and state.scan_on == "2026-11-03"


def test_finished_window_skips_query_and_scan_count(tmp_path, monkeypatch):
    from src.state import State
    cfg = write_config(tmp_path)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    stub_pipeline(monkeypatch, [])
    monkeypatch.setattr(cli, "build_client", lambda *a, **kw: pytest.fail("目标已结束"))
    assert cli.cmd_watch(make_args(cfg, "2026-11-02T21:00:00")) == 0
    assert State.load(tmp_path / "state.json").scan_count == 0
    assert "本周已无有效目标时段" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("minimum,expected", [(1, 1), (2, 0)])
def test_scan_crossing_start_time_filters_before_matching(tmp_path, monkeypatch, minimum, expected):
    from src.state import State
    cfg = write_config(tmp_path, schedule=[{"weekday": 1, "time_windows": ["19:00-21:00"]}],
                       matching={"min_consecutive_slots": minimum})
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    day = date(2026, 11, 2)
    slots = [slot(day, 19, 20), slot(day, 20, 21)]
    recorder = stub_pipeline(monkeypatch, slots)
    times = iter([cli._resolve_now("2026-11-02T18:59:58"), cli._resolve_now("2026-11-02T19:00:00")])
    monkeypatch.setattr(cli, "now", lambda: next(times))
    assert cli.cmd_watch(make_args(cfg, None)) == 0
    hits = [(t, b) for t, b in recorder.sent if "空场" in t]
    assert len(hits) == expected
    saved = State.load(tmp_path / "state.json")
    assert set(saved.notified) == ({slots[1].key(54)} if expected else set())
    if hits:
        assert "20:00–21:00" in hits[0][0] and "19:00–20:00" not in hits[0][1]
    text = summary.read_text(encoding="utf-8")
    assert "检查 1 格" in text and f"新增 {expected} 格" in text
    assert ("投递成功" if expected else "无需推送") in text


def test_failed_query_summary_omits_raw_response(tmp_path, monkeypatch):
    cfg = write_config(tmp_path)
    stub_pipeline(monkeypatch, [])
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    def fail(*args, **kwargs):
        raise TransportError("mock response body")
    monkeypatch.setattr(cli, "fetch_slots", fail)
    assert cli.cmd_watch(make_args(cfg, "2026-11-02T15:00:00")) == 0
    text = summary.read_text(encoding="utf-8")
    assert "查询未完成" in text and "未发送空场提醒" in text
    assert "mock response body" not in text
