"""检查外部调度入口、状态缓存和离线验证工作流。"""

from pathlib import Path

import yaml

from src.schedule import cron_expression, parse_schedule

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config.yaml"
WORKFLOW = ROOT / ".github" / "workflows" / "watch.yml"
TESTS = ROOT / ".github" / "workflows" / "tests.yml"


def all_workflows() -> list[Path]:
    return sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def load_yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def trigger_block(workflow: dict) -> dict:
    # PyYAML 按 YAML 1.1 把裸 `on:` 解析成布尔 True
    return workflow.get("on") or workflow.get(True)


def test_watch_has_no_github_schedule():
    """调度已交给 cron-job.org，watch.yml 不应再保留 schedule。

    实测 GitHub 免费 runner 对 */5 cron 三天只触发 3 次、单次延迟 6 小时以上，
    因此改用外部定时器调 workflow_dispatch。留着 schedule 会形成两套定时器打架。
    """
    workflow = load_yaml(WORKFLOW)
    trigger = trigger_block(workflow)
    assert "schedule" not in trigger, "watch.yml 不应再有 schedule 触发"
    assert "workflow_dispatch" in trigger, "必须保留 workflow_dispatch 供外部调用"


def test_scan_interval_is_sane_for_external_cron():
    """config 的间隔要能被 cron-job.org 的 cron 表达（1-59 分钟）。"""
    config = load_yaml(CONFIG)
    interval = int(config.get("scan_interval_minutes", 5))
    assert 1 <= interval <= 59
    assert cron_expression(tuple(config["active_hours"]), interval, utc=False)


def test_workflow_passes_all_three_secrets():
    workflow = load_yaml(WORKFLOW)
    steps = workflow["jobs"]["watch"]["steps"]
    env = next(step["env"] for step in steps if step.get("name") == "Watch")
    for name in ("EHALL_COOKIE", "EHALL_UA", "WXPUSHER_SPT"):
        assert f"${{{{ secrets.{name} }}}}" == env[name]


def test_workflows_are_valid_yaml():
    for path in all_workflows():
        workflow = load_yaml(path)
        assert isinstance(workflow, dict)
        assert trigger_block(workflow)
        assert workflow.get("jobs")


def test_state_is_saved_on_failed_watch_and_reruns():
    steps = load_yaml(WORKFLOW)["jobs"]["watch"]["steps"]
    restore = next(s for s in steps if s.get("uses") == "actions/cache/restore@v4")
    save = next(s for s in steps if s.get("uses") == "actions/cache/save@v4")
    assert "always()" in save["if"]
    assert "hashFiles" in save["if"]
    assert "github.run_attempt" in save["with"]["key"]
    assert restore["with"]["key"] == save["with"]["key"]


def test_ci_runs_offline_tests_and_config_check_without_announcement():
    workflow = load_yaml(TESTS)
    trigger = trigger_block(workflow)
    assert {"push", "pull_request", "workflow_dispatch"} <= trigger.keys()
    assert "paths" not in (trigger["push"] or {})
    assert workflow["permissions"]["contents"] == "read"
    steps = workflow["jobs"]["pytest"]["steps"]
    runs = " ".join(str(step.get("run", "")) for step in steps)
    assert "-m pytest" in runs and "src.cli check" in runs
    assert all(cmd not in runs for cmd in ("git push", "git commit", "src.cli announce", "src.cli watch"))
    assert all("WXPUSHER_SPT" not in step.get("env", {}) for step in steps)


def test_config_schedule_is_not_empty():
    config = load_yaml(CONFIG)
    assert parse_schedule(config["schedule"]), "schedule 为空会导致监控永不运行"
