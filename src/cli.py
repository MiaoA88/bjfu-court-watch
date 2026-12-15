"""CLI commands and watch orchestration; domain logic lives in dedicated modules."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any

from .availability import AVAILABLE_STATUS, fetch_slots, probe
from .config import DEFAULT_CONFIG, load_config
from .dedup import pick_fresh as _pick_fresh
from .ehall import (
    BASE_URL,
    ApiError,
    AuthExpired,
    EhallClient,
    SchemaChanged,
    TransportError,
)
from .matcher import Hit, Slot, cell_keys, drop_started, select
from .messages import render_message
from .notify import NotifyError, build_notifier
from .schedule import (
    DEFAULT_INTERVAL_MINUTES,
    Target,
    cron_expression,
    daily_runs,
    describe,
    describes_targets,
    fingerprint,
    monthly_runs,
    parse_schedule,
    plan_targets,
    remaining_runs,
)
from .state import State
from .timeutil import DEFAULT_ACTIVE_HOURS, TZ, in_active_window, now, weekday_cn

log = logging.getLogger("court")


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else None


def build_client(cfg: dict[str, Any], *, require_cookie: bool = True) -> EhallClient | None:
    cookie = _env("EHALL_COOKIE")
    if not cookie:
        if require_cookie:
            raise SystemExit("缺少环境变量 EHALL_COOKIE（浏览器 Cookie）")
        return None
    http_cfg = cfg.get("http") or {}
    return EhallClient(
        cookie,
        user_agent=_env("EHALL_UA"),
        timeout=float(http_cfg.get("timeout_seconds", 15)),
        retries=int(http_cfg.get("retries", 2)),
    )


def _state_path(cfg: dict[str, Any]) -> Path:
    return Path((cfg.get("state") or {}).get("path", ".state/notified.json"))


# --------------------------------------------------------------------- watch
def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    moment = _resolve_now(args.now)
    active_hours = cfg.get("active_hours") or list(DEFAULT_ACTIVE_HOURS)
    notify_cfg = cfg.get("notify") or {}
    rules = parse_schedule(cfg.get("schedule"))
    if not rules:
        raise SystemExit("schedule 为空：请配置要盯的星期与时段")
    targets = plan_targets(rules, moment)
    state_path = _state_path(cfg)
    state = State.load(state_path)
    state.prune(moment.date())
    notifier = build_notifier(
        notify_cfg.get("provider", "wxpusher_spt"), _env("WXPUSHER_SPT"),
        dry_run=args.dry_run,
    )
    in_window = in_active_window(moment, active_hours)
    result = "⚠️ 运行异常中断"
    try:
        _start_notice_if_needed(cfg, notifier, state, rules, targets, moment)

        current_fingerprint = fingerprint(rules)
        if state.schedule_fingerprint != current_fingerprint:
            if not notify_cfg.get("announce_schedule_changes", True):
                state.schedule_fingerprint = current_fingerprint
            elif _announce_schedule(notifier, rules, moment):
                state.schedule_fingerprint = current_fingerprint

        if not in_window or not targets:
            reason = "扫描窗口外" if not in_window else "本周已无有效目标时段"
            result = f"⏸ 本轮跳过 · {reason}"
            log.info("%s，本次不查询场地", reason)
            return 0

        log.info("本次要查：%s", describes_targets(targets))
        hall_id = cfg.get("venue", {}).get("hall_id", 54)
        if state.scan_on != moment.date().isoformat():
            state.scan_on = moment.date().isoformat()
            state.scan_count = 0
        state.scan_count += 1
        started = monotonic()
        try:
            pages = _fetch_days(cfg, targets, args.sleep_between)
        except AuthExpired as exc:
            result = "⚠️ 本轮查询未完成 · 登录信息缺失或已失效 · 未发送空场提醒"
            log.error("登录状态失效：%s", exc)
            if not state.auth_alert_sent:
                state.auth_alert_sent = _send_notice(
                    notifier, "⚠️ ehall 登录态失效",
                    "请重新登录预约页，复制完整 Cookie 更新 EHALL_COOKIE；浏览器变化时同步更新 EHALL_UA。",
                )
            return 0
        except (ApiError, SchemaChanged, TransportError) as exc:
            if isinstance(exc, TransportError):
                reason = "网络或 HTTP 请求失败"
            elif isinstance(exc, SchemaChanged):
                reason = "接口数据格式异常"
            else:
                reason = "接口返回业务错误"
            result = f"⚠️ 本轮查询未完成 · {reason} · 未发送空场提醒"
            log.error("查询失败：%s：%s", type(exc).__name__, exc)
            return 0

        # 查询可能跨过开场时间，必须在合并连续场次和更新去重记录前统一过滤。
        checked_at = _resolve_now(args.now)
        all_slots, hits = _match_future(cfg, pages, checked_at)
        state.auth_alert_sent = False
        fresh = _pick_fresh(hits, all_slots, state, hall_id)
        fresh_keys = cell_keys(fresh, hall_id)
        counts = f"当前空场 {len(cell_keys(hits, hall_id))} 格 · 新增 {len(fresh_keys)} 格"
        stats = f"查询 {len(pages)} 天 · 检查 {len(all_slots)} 格 · 耗时 {monotonic() - started:.1f} 秒"
        log.info("%s · %s", stats, counts)
        if not fresh:
            result = f"✅ 扫描完成 · {stats} · {counts} · 无需推送"
            return 0

        interval = cfg.get("scan_interval_minutes", DEFAULT_INTERVAL_MINUTES)
        remaining = remaining_runs(checked_at, active_hours, interval)
        scan_log = f"今日第 {state.scan_count} 次扫描 · 剩余约 {remaining} 次  \n{stats}"
        detail_url = notify_cfg.get("detail_url")
        title, body = render_message(fresh, hall_id, checked_at, detail_url, all_hits=hits, scan_log=scan_log)
        try:
            notifier.send(title, body, detail_url)
        except NotifyError as exc:
            result = f"⚠️ 扫描完成 · {stats} · {counts} · 空场推送失败"
            log.error("推送失败：%s", exc)
            return 1
        if getattr(notifier, "delivers", False) and not args.dry_run:
            for key in fresh_keys:
                state.mark_notified(key, checked_at)
            result = f"✅ 扫描完成 · {stats} · {counts} · 空场投递成功"
        else:
            result = f"⚠️ 扫描完成 · {stats} · {counts} · 未配置推送，仅记录日志"
        return 0
    finally:
        if not args.dry_run:
            state.save(state_path)
            _write_summary(moment, active_hours, result)


def _fetch_days(cfg: dict, targets: list[Target], sleep_between: float) -> list[tuple[Target, list[Slot]]]:
    """接口按整天返回。任何一天失败都不提交本轮观测。"""
    client = build_client(cfg, require_cookie=False)
    if client is None:
        raise AuthExpired("缺少 EHALL_COOKIE")
    venue = cfg.get("venue", {})
    pages = []
    for target in targets:
        if pages and sleep_between:
            _sleep(sleep_between)
        slots = fetch_slots(
            client, hall_id=venue.get("hall_id", 54), day=target.date,
            page_size=venue.get("page_size", 20),
            available_status=venue.get("available_status", AVAILABLE_STATUS),
        )
        pages.append((target, slots))
    return pages


def _match_future(
    cfg: dict, pages: list[tuple[Target, list[Slot]]], moment: datetime,
) -> tuple[list[Slot], list[Hit]]:
    venue = cfg.get("venue", {})
    resource_ids = {str(value) for value in venue.get("resource_ids", [])}
    all_slots: list[Slot] = []
    hits: list[Hit] = []
    for target, slots in pages:
        if resource_ids:
            slots = [s for s in slots if s.resource_id.split("#", 1)[0] in resource_ids]
        kept = drop_started(slots, moment)
        all_slots.extend(kept)
        hits.extend(select(
            kept, target_dates=[target.date], windows=list(target.windows),
            min_consecutive_slots=cfg.get("matching", {}).get("min_consecutive_slots", 1),
            include=venue.get("resource_name_include"), exclude=venue.get("resource_name_exclude"),
        ))
    return all_slots, hits


# --------------------------------------------------------------------- announce
def cmd_announce(args: argparse.Namespace) -> int:
    """手动预览或推送当前盯场表，不修改自动公告指纹。"""
    cfg = load_config(args.config)
    rules = parse_schedule(cfg.get("schedule"))
    if not rules:
        print("✗ schedule 为空")
        return 1

    moment = _resolve_now(args.now)
    active_hours = tuple(cfg.get("active_hours") or DEFAULT_ACTIVE_HOURS)
    interval = cfg.get("scan_interval_minutes", DEFAULT_INTERVAL_MINUTES)
    targets = plan_targets(rules, moment)

    lines = [
        "### ⚙️ 盯场表已生效",
        "",
        f"**扫描窗口** {active_hours[0]}-{active_hours[1]} · 每 {interval} 分钟",
        "",
        "**每周盯场**",
    ]
    for rule in rules:
        lines.append(f"- {rule.label}")
    lines += ["", f"**本次要查**：{describes_targets(targets) if targets else '（本周已无目标）'}", ""]
    lines.append(f"_更新于 {moment.strftime('%m-%d %H:%M')}_")

    notifier = build_notifier(
        (cfg.get("notify") or {}).get("provider", "wxpusher_spt"),
        _env("WXPUSHER_SPT"),
        dry_run=args.dry_run,
    )
    detail_url = (cfg.get("notify") or {}).get("detail_url")
    try:
        notifier.send("⚙️ 盯场表已生效", "\n".join(lines), detail_url)
    except NotifyError as exc:
        print(f"✗ 推送失败：{exc}")
        return 1
    if not args.dry_run and not getattr(notifier, "delivers", False):
        print("✗ 未实际推送：缺少 WXPUSHER_SPT")
        return 1
    print("✓ 已预览当前盯场表" if args.dry_run else "✓ 已推送当前盯场表")
    return 0


# --------------------------------------------------------------------- probe
def cmd_probe(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    venue = cfg.get("venue", {})
    hall_id = args.hall or venue.get("hall_id", 54)
    client = None if args.anonymous else build_client(cfg)
    print("匿名探测，仅检查网络连通性" if args.anonymous else "逐日查询场地余量")
    results = probe(
        client, hall_id, out_dir=args.out, days=args.days, sleep_between=args.sleep,
        page_size=venue.get("page_size", 20), available_status=venue.get("available_status", AVAILABLE_STATUS),
    )
    if args.anonymous:
        print(f"共探测 {len(results)} 天，收到 {sum('http' in r for r in results)} 次 HTTP 响应。")
        return 0

    usable = [r for r in results if r.get("available")]
    print(f"\n共探测 {len(results)} 天，其中 {len(usable)} 天存在可约格子。")
    if usable:
        print("\n可约概况：")
        for record in usable:
            print(f"  {record['date']}  可约 {record['available']} 格")
    return 0


# --------------------------------------------------------------------- smoke
def cmd_smoke(args: argparse.Namespace) -> int:
    """只验证连通性：不读配置、不推送，打印信封的 e 值。"""
    import requests

    cookie = _env("EHALL_COOKIE")
    headers = {"User-Agent": _env("EHALL_UA") or "curl/8"}
    if cookie:
        headers["Cookie"] = cookie

    url = f"{BASE_URL}/site/reservation/hall"
    print(f"GET {url}")
    print(f"Cookie: {'已提供（长度 %d）' % len(cookie) if cookie else '未提供（匿名）'}")
    try:
        response = requests.get(url, headers=headers, timeout=20, allow_redirects=False)
    except requests.RequestException as exc:
        print(f"\n结果：网络层失败 → {exc}")
        print("判定：runner 到 ehall 不通（可能被 WAF 拦或需要校内网络）。")
        return 1

    print(f"HTTP {response.status_code}  content-type={response.headers.get('Content-Type')}")
    head = (response.text or "")[:300].replace("\n", " ")
    print(f"响应片段：{head!r}\n")

    if response.status_code in (301, 302, 303, 307, 308):
        print("判定：被重定向到登录页 → 网络可达，Cookie 无效或已过期。")
        return 0
    try:
        payload = json.loads(response.text)
        code = str(payload.get("e"))
    except (json.JSONDecodeError, AttributeError):
        print("判定：返回的不是 JSON 信封 → 大概率被 WAF 拦截或需要校内网络。")
        return 1

    if code == "10042":
        print("判定：网络可达，仅缺登录态（e=10042）。方案可行，继续配 Cookie。")
        return 0
    if code in {"0", "1000"}:
        print("判定：Cookie 有效，接口直接返回数据。")
        return 0
    print(f"判定：返回了业务码 {code}，需要人工看一眼响应体。")
    return 0


# --------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> int:
    """Validate config and print the intended external schedule without network access."""
    config_path = Path(args.config)
    try:
        cfg = load_config(config_path)
    except SystemExit as exc:
        print(f"✗ {exc}")
        return 1
    rules = parse_schedule(cfg.get("schedule"))
    if not rules:
        print("✗ schedule 为空：请配置要盯的星期与时段")
        return 1

    active_hours = tuple(cfg.get("active_hours") or DEFAULT_ACTIVE_HOURS)
    interval = cfg.get("scan_interval_minutes", DEFAULT_INTERVAL_MINUTES)
    moment = _resolve_now(args.now)

    print(f"✓ 配置可解析：{config_path}")
    print(f"  盯场表：{describe(rules)}")
    print(f"  扫描窗口：{active_hours[0]}-{active_hours[1]}（北京时间）")

    targets = plan_targets(rules, moment)
    today = f"{moment:%Y-%m-%d} 周{weekday_cn(moment.date())}"
    print(f"  {today} 会查：{describes_targets(targets) if targets else '（本周已无目标，不会发请求）'}")

    per_day = daily_runs(active_hours, interval)
    per_month = monthly_runs(active_hours, interval)
    print(f"  查询间隔：{interval} 分钟 → {per_day} 次/天")
    print(f"  cron-job.org 计划：{cron_expression(active_hours, interval, utc=False)}（时区 Asia/Shanghai）")
    print("  请人工核对外部调度器；check 不读取或修改 cron-job.org 配置。")
    print(f"  运行规模：{per_day} 次/天，按 31 天最多 {per_month} 次/月（不含额外手动运行）")
    print("  此处估算运行次数；实际费用取决于仓库方案、runner 类型和作业时长。")

    workflow = config_path.parent / ".github" / "workflows" / "watch.yml"
    if not workflow.exists():
        return 0

    import yaml
    try:
        document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("workflow 顶层必须是映射")
        triggers = document.get("on", document.get(True))
        if not isinstance(triggers, dict) or "workflow_dispatch" not in triggers:
            raise ValueError("watch.yml 必须配置 workflow_dispatch")
    except (OSError, yaml.YAMLError, ValueError) as exc:
        print(f"✗ workflow 配置有误：{exc}")
        return 1
    if "schedule" in triggers:
        # 调度已迁到 cron-job.org；watch.yml 里残留 schedule 会形成两套定时器。
        print("✗ watch.yml 仍有 cron 行：调度已交给 cron-job.org，请删除 schedule 触发")
        return 1

    print("✓ watch.yml 无 GitHub 侧调度（由 cron-job.org 触发 workflow_dispatch）")
    return 0


# --------------------------------------------------------------------- 工具
def _write_summary(moment: datetime, active_hours, result: str) -> None:
    """仅向 Actions 摘要写入本轮结果，不附加接口原文。"""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    line = f"- 北京时间 {moment:%Y-%m-%d %H:%M}（窗口 {active_hours[0]}–{active_hours[1]}） · {result}\n"
    try:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        log.warning("无法写入 Actions 摘要")


def _send_notice(notifier, title: str, body: str, url=None) -> bool:
    """通知成功投递后才记账；失败留待下一轮。"""
    try:
        notifier.send(title, body, url)
        return bool(getattr(notifier, "delivers", False))
    except NotifyError as exc:
        log.error("%s推送失败：%s", title, exc)
        return False


def _start_notice_if_needed(cfg, notifier, state, rules, targets, moment) -> None:
    notify_cfg = cfg.get("notify") or {}
    today = moment.date().isoformat()
    if not notify_cfg.get("announce_start", True) or state.started_on == today:
        return
    active_hours = cfg.get("active_hours") or list(DEFAULT_ACTIVE_HOURS)
    if not in_active_window(moment, active_hours):
        action = "本次在扫描窗口之外，不会查询场地。"
    elif not targets:
        action = "本周已无目标，不会查询场地。"
    else:
        action = "本次将尝试查询场地。"
    body = (
        f"### ▶️ 今日首次运行\n\n**扫描窗口** {active_hours[0]}-{active_hours[1]}，{action}\n\n"
        f"**盯场表**：{describe(rules)}\n\n**本次要查**：{describes_targets(targets)}\n\n"
        f"_启动于 {moment:%m-%d %H:%M}_"
    )
    if _send_notice(notifier, "▶️ 场地监控已启动", body, notify_cfg.get("detail_url")):
        state.started_on = today


def _announce_schedule(notifier, rules, moment: datetime) -> bool:
    """盯场表变化时推一条，让人一眼看到线上到底在盯什么。"""
    body = "\n".join(f"- {rule.label}" for rule in rules)
    message = (
        "盯场表已生效，之后每天按以下时段持续监控：\n\n"
        f"{body}\n\n"
        f"_更新于 {moment.strftime('%m-%d %H:%M')}_"
    )
    return _send_notice(notifier, "⚙️ 盯场表已更新", message)


def _resolve_now(value: str | None) -> datetime:
    if not value:
        return now()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def _sleep(seconds: float) -> None:
    import time as _t

    _t.sleep(seconds)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="court", description="北林羽毛球场捡漏监控")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="配置文件路径")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    watch = sub.add_parser("watch", help="查询并推送（正式运行）")
    watch.add_argument("--dry-run", action="store_true", help="只打印不推送、不写状态")
    watch.add_argument("--now", help="伪造当前时间（ISO8601，测试用）")
    watch.add_argument("--sleep-between", type=float, default=1.0, help="多日期查询之间的间隔秒数")
    watch.set_defaults(func=cmd_watch)

    probe_cmd = sub.add_parser("probe", help="逐日拉取余量，检查接口是否可用")
    probe_cmd.add_argument("--hall", help="场馆 id，默认取 config 里的 hall_id")
    probe_cmd.add_argument("--days", type=int, default=8, help="从今天起连续查几天")
    probe_cmd.add_argument("--out", default="probe-out", help="原始响应落盘目录")
    probe_cmd.add_argument("--sleep", type=float, default=0.6, help="每次请求之间的间隔")
    probe_cmd.add_argument("--anonymous", action="store_true", help="不带 Cookie，只验证网络")
    probe_cmd.set_defaults(func=cmd_probe)

    smoke = sub.add_parser("smoke", help="连通性验证（GitHub Actions 首次部署用）")
    smoke.set_defaults(func=cmd_smoke)

    check = sub.add_parser("check", help="校验配置并打印外部调度计划（不自动同步）")
    check.add_argument("--now", help="伪造当前时间（ISO8601）")
    check.set_defaults(func=cmd_check)

    announce = sub.add_parser("announce", help="把当前生效的盯场表推送到手机")
    announce.add_argument("--now", help="伪造当前时间（ISO8601）")
    announce.add_argument("--dry-run", action="store_true", help="只打印不推送")
    announce.set_defaults(func=cmd_announce)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    try:
        return int(args.func(args))
    except SystemExit:
        raise
    except Exception as exc:  # 兜底：把栈打全，便于在 Actions 日志里定位
        log.exception("未预期的异常：%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
