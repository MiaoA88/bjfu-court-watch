"""Render notifications without network or persistence side effects."""
import re
from collections import Counter
from datetime import date, datetime
from typing import Any

from .matcher import Hit, Slot, cell_keys
from .timeutil import weekday_cn


def _court_labels(slots: list[Slot]) -> dict[str, str]:
    """只缩短不会引起重名的标准场地名，去重仍使用原始 ID。"""
    names = {slot.resource_id: slot.resource_name for slot in slots}
    short = {key: re.sub(r"^(\d+号)塑胶场地$", r"\1场", name) for key, name in names.items()}
    counts = Counter(short.values())
    return {key: label if counts[label] == 1 else names[key] for key, label in short.items()}


def _span(slot: Slot) -> str:
    return f"{slot.start:%H:%M}–{slot.end:%H:%M}"


def render_message(
    hits: list[Hit],
    hall_id: Any,
    moment: datetime,
    detail_url: str | None,
    *,
    max_items: int | None = None,
    all_hits: list[Hit] | None = None,
    scan_log: str | None = None,
) -> tuple[str, str]:
    """标题只计新增格子；正文列出全部匹配空场并加粗新增场地。"""
    if not hits:
        body = f"目标时段暂无可约场地。\n\n_查询时间 {moment.strftime('%m-%d %H:%M')} · 场馆 {hall_id}_"
        return "🏸 暂无空场", body

    fresh_keys = set(cell_keys(hits, hall_id))
    first = min((s for h in hits for s in h.slots), key=lambda s: (s.date, s.start, s.resource_name))
    more = " 等" if len(fresh_keys) > 1 else ""
    title = f"🏸 周{weekday_cn(first.date)} {_span(first)}{more} {len(fresh_keys)} 个新增空场"

    visible = hits if all_hits is None else all_hits
    current = {s.key(hall_id): s for h in visible for s in h.slots}
    labels = _court_labels(list(current.values()))
    by_day: dict[date, dict[tuple, list[Slot]]] = {}
    for slot in current.values():
        by_day.setdefault(slot.date, {}).setdefault((slot.start, slot.end), []).append(slot)
    total_spans = sum(len(spans) for spans in by_day.values())
    lines = [f"本轮新增 **{len(fresh_keys)}** 个，当前共有 **{len(current)}** 个空场。", ""]
    shown = 0
    for day in sorted(by_day):
        if max_items is not None and shown >= max_items:
            break
        lines.append(f"**{day.month} 月 {day.day} 日 · 周{weekday_cn(day)}**")
        lines.append("")
        for _, slots in sorted(by_day[day].items()):
            if max_items is not None and shown >= max_items:
                break
            names = []
            for slot in sorted(slots, key=lambda s: _court_key(s.resource_name)):
                name = labels[slot.resource_id]
                names.append(f"**{name}**" if slot.key(hall_id) in fresh_keys else name)
            lines.append(f"- {_span(slots[0])}　{'、'.join(names)}")
            shown += 1
        lines.append("")
    if total_spans > shown:
        lines.extend([f"…另有 {total_spans - shown} 个时段未列出", ""])
    lines.extend(["---", "", "加粗场地为本轮新增空场。", ""])
    if scan_log:
        lines.extend([scan_log, ""])
    lines.append(f"_更新于 {moment.month} 月 {moment.day} 日 {moment:%H:%M}_")
    return title, "\n".join(lines)


def _court_key(name: str) -> tuple[int, str]:
    """让 1号、2号、10号 按数字排，而不是字典序。"""
    digits = ""
    for char in name:
        if char.isdigit():
            digits += char
        else:
            break
    return (int(digits) if digits else 9999, name)
