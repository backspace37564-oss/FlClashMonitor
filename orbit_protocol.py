"""Only display values and explicit UI intents cross the dashboard boundary.

There is no controller, filesystem or URL in the renderer. Caller owns lifetime,
visibility, and the GUI thread. An interface revision is local to one surface.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from math import isfinite
from time import monotonic

from monitor import ROUTE_ORDER
from orbit_art import projection
from orbit_home import _cta, _mode, _short_metric
from orbit_picker import Choices, choices, commit_selection, favorite_ids, options
from orbit_series import TrafficSeries
from service_evidence import Check
from standalone.sources import Problem
from subscription_summary import format_bytes
from traffic_panel import connection_lines


def label(value, limit=240):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _measurement(value):
    if type(value) in (int, float) and 0 <= value < 2**53 and isfinite(value):
        return round(value, 3)
    return None


def _line(row, model, surface):
    main, text, _ = _cta(row, model)
    primary = "policy" if main == "controls" else main
    secondary, secondary_text = (
        ("measure", "测速中…" if model.measuring == row.slot else "复测本组")
        if model.connected and row.checkable else
        ("import-subscription", "导入订阅") if model.offer_import else
        ("details", "查看详情") if model.connected else ("settings", "连接设置"))
    check = surface.service_checks.get(row.slot, Check()) if model.connected else Check()
    control = row.controls
    usable = (model.connected and row.node and row.node != "直连" and row.checkable
              and not row.exit_failed and row.status not in ("已拦截", "规则冲突"))
    area = row.area if row.area not in ("", "未识别", "其他") else "出口"
    if area != "出口" and not row.measured:
        area += " · 推断"
    return {
        "slot": row.slot, "label": row.name, "group": label(row.group),
        "node": label(row.node) if model.connected else "",
        "status": label(row.status), "tone": row.tone, "metric": label(_short_metric(row)),
        "note": label(row.alternate or row.shared or row.reason), "sample": label(row.sample),
        "reason": label(row.reason), "shared": label(row.shared), "action": row.action,
        "rule": label(row.rule), "entry": label(check.entry),
        "evidence": label(check.model) if row.slot != 'other' else '按应用查看实际去向',
        "camera": projection(row.area), "route": bool(usable), "area": label(area),
        "mode": _mode(row, model.paused), "primary": [primary, text],
        "secondary": [secondary, secondary_text], "canTest": bool(row.checkable and model.connected),
        "control": None if not control else {
            "mode": control.mode, "automatic": control.automatic, "locked": control.locked,
            "canLock": control.can_lock, "startup": control.startup,
        },
        "paths": [label(value, 320) for value in connection_lines(row, surface.traffic, True)]
        if model.connected and surface.traffic_mode == "graph" else [],
    }


def _meter(surface, model, series=None, window=None):
    data = surface.traffic
    show = surface.traffic_mode != "off" and model.connected
    graph = show and surface.traffic_mode == "graph"
    period = window or surface._graph_seconds
    rows, breaks = data.trail[-32:] if graph else (), ()
    if series is not None:
        if not graph:
            series.clear()
        else:
            points, breaks = series.window(surface._session_revision, data, period)
            if period > 60:
                rows = points
    return {
        "mode": surface.traffic_mode, "period": period, "breaks": breaks,
        "rates": list(map(_measurement, data.rates[:2])) if show and data.rates else [],
        "totals": list(map(_measurement, data.totals[:3])) if show and data.totals else [],
        "trail": [[_measurement(t), _measurement(down), _measurement(up)]
                  for t, down, up in rows],
        "note": label(data.note) if show else "",
    }


def _quota(surface, model):
    base = surface._effective_launch()
    local = bool(model.profiles and model.profiles[0].local)
    missing = model.usage[0] == model.expiry[0] == "未提供"
    saved = bool(base and base.live and base.sources and (missing or (base.has_local_sources and local)))
    fraction = model.fraction if model.connected and not saved else None
    profiles = [{"name": label(r.name), "remaining": label(r.remaining),
                 "deadline": label(r.deadline), "usage": label(r.usage), "local": r.local}
                for r in model.profiles]
    title = ("节点来源" if base and base.has_local_sources else
             "本地配置" if local else "订阅用量")
    return {
        "title": title, "profiles": profiles, "truncated": model.truncated, "local": local,
        "inventory": list(model.local_inventory), "saved": label(base.usage) if saved else "",
        "usageTone": model.usage[2], "expiryTone": model.expiry[2],
        "name": label(base.name if saved else profiles[0]["name"] if profiles else "当前订阅"),
        "usage": label(model.usage[0]), "detail": label(model.usage[1]),
        "remaining": label(format_bytes(model.remaining_bytes)) if model.remaining_bytes is not None else "",
        "expiry": label(base.expires if saved else model.expiry[1]), "until": label(model.expiry[0]),
        "fraction": fraction if _measurement(fraction) is not None and fraction <= 1 else None,
        "sources": base.sources if saved else 0,
        "nodes": base.selected if saved else 0,
    }


def _runtime(surface, model):
    launch = surface._effective_launch()
    if not model.independent or not launch:
        return None
    from landing import offline_summary, selection_summary
    intro = None
    if launch.live:
        title = launch.task or ('连接已中断' if launch.interrupted else (
            getattr(launch, 'capture_label', '') or ('已接入系统代理' if launch.owned else '仅开本机端口')))
    else:
        ready, title, note = offline_summary(launch)
        usage = _measurement(launch.fraction)
        intro = dict(ready=ready, recovery=launch.recovery, note=label(note),
                     name=label(launch.name), usage=label(launch.usage), expires=label(launch.expires),
                     fraction=usage if usage is not None and usage <= 1 else None,
                     sourceLabel=label(launch.source_label), local=launch.has_local_sources)
    return {"title": label(title), "port": launch.port, "busy": bool(launch.task),
            "interrupted": launch.interrupted, "live": launch.live,
            "draft": launch.draft, "selected": launch.selected, "total": launch.total,
            "sources": launch.sources, "intro": intro,
            "selectionLabel": label(selection_summary(launch)) if launch.live else "",
            "regions": [[label(name), count] for name, count, _ in _regions(launch)]}


def _regions(launch):
    from landing import region_cells
    return region_cells(launch.regions, 720) if launch and (launch.live or (
        launch.sources and launch.selected and not launch.recovery)) else ()


def project(surface, accent, series=None, window=None):
    """Explicit, bounded projection. Never serialize an application or a settings object."""
    model = surface.model
    view = getattr(surface._feedback_layer, 'view', None)
    return {
        "slot": surface.slot, "theme": surface._palette['name'], "accent": accent,
        "motion": bool(surface._animate), "routesFirst": surface.route_first,
        "connected": model.connected, "independent": model.independent,
        "status": label(model.connection), "uptime": label(model.uptime),
        "quick": label(model.quick), "paused": model.paused, "canPause": model.switch_enabled,
        "automatic": model.automatic, "startup": model.startup_groups,
        "temporary": model.temporary, "system": label(model.system),
        "issues": [row.slot for row in model.issues],
        "proxyMode": {"rule": "规则分流", "global": "全局代理", "direct": "全部直连"}.get(model.mode, "待核对"),
        "measuring": label(model.measuring), "note": label(model.exit_note),
        "lines": [_line(row, model, surface) for row in model.lines],
        "feedback": view.phase if view and surface._matches_switch() else "",
        "quota": _quota(surface, model), "traffic": _meter(surface, model, series, window),
        "runtime": _runtime(surface, model),
    }


def action_signature(surface):
    """Exclude live counters, include all ownership and action-changing fields."""
    m = surface.model
    delivery = surface._effective_launch()
    return (surface._session_revision, m.independent, m.connected, m.paused, m.switch_enabled, m.mode,
            m.offer_import, m.quick, bool(delivery and delivery.live),
            (delivery.task, delivery.sources, delivery.selected, delivery.draft,
             getattr(delivery, 'recovery', False), getattr(delivery, 'identity', ()),
             delivery.regions) if delivery else (), surface.traffic_mode,
            tuple((row.slot, row.group, row.node, row.controls, row.checkable, row.action)
                  for row in m.lines))


def _int(value):
    return type(value) is int and 0 <= value <= 2**53-1


@dataclass(frozen=True, repr=False)
class _ReturnChoice:
    """Keep exactly one previous selection, bound to the confirmed manual write."""
    scope: Choices
    old: str
    operation_id: int
    expires: float


class DashboardSession:
    """Accept only actions from the last matching, visible interface state."""

    def __init__(self, app):
        self.app = app
        self.surface = app.home.surface
        self.revision = self.seq = self.picker_id = 0
        self.signature = self.scope = None
        self.items = ()
        self.favorites = {}
        self.responses = deque(maxlen=8)
        self.series = TrafficSeries()
        self.window = None
        self.previous = None

    def close_picker(self):
        self.scope = None
        self.items = ()
        self.favorites.clear()

    def invalidate(self):
        self.signature = None
        self.previous = None
        self.series.pause()
        self.close_picker()
        self.responses.clear()

    def state(self):
        signature = action_signature(self.surface)
        if self.signature != signature:
            self.signature = signature
            self.revision += 1
            self.close_picker()
        started = getattr(self.app, '_home_started', None)
        elapsed = max(0, int(monotonic()-started)) if type(started) in (int, float) else None
        return dict(project(self.surface, self.app.views.values.get('accent', 'iris'),
                            self.series, self.window),
                    uptimeSeconds=elapsed, canReturn=self._can_return(),
                    type="state", revision=self.revision, ack=self.seq,
                    picker=self.picker_id if self.scope else 0)

    def _can_return(self):
        previous = self.previous
        if previous is None:
            return False
        s, expected = self.surface, previous.scope
        if (monotonic() >= previous.expires or expected.revision != s._session_revision
                or not s.model.connected):
            self.previous = None
            return False
        if s.slot != expected.slot:
            return False
        view = getattr(s._feedback_layer, 'view', None)
        row = s.model.line(s.slot)
        return bool(view and view.operation_id == previous.operation_id and view.phase == "confirmed"
                    and s._matches_switch() and row.controls and not row.controls.locked
                    and row.group == expected.group and row.node == expected.current)

    def _respond(self, kind, **data):
        self.responses.append(dict(type=kind, revision=self.revision, ack=self.seq, **data))

    def _expired(self):
        self.close_picker()
        self._respond("notice", text="线路或候选已变化，请按当前列表重新选择。")

    def _pick(self, slot, *, previous=False):
        scope = choices(self.app, slot)
        if previous and (not self._can_return() or scope != self.previous.scope):
            self.previous = None
            self._expired()
            return
        if not scope:
            self._respond("notice", text="本组暂时不能切换节点，请在「管理策略」核对线路和锁定状态。")
            return
        self.picker_id += 1
        self.scope = scope
        self.items = options(self.app, scope)
        preset = None
        if previous:
            preset = next((i for i, option in enumerate(self.items) if option.key == self.previous.old), None)
            if preset is None:
                self.previous = None
                self._expired()
                return
        self.favorites = favorite_ids(self.app, (o.key for o in self.items))
        self._respond("options", slot=slot, picker=self.picker_id, group=label(scope.group), preset=preset,
                      items=[{"id": i, "name": label(o.key), "detail": label(o.detail),
                              "ms": _measurement(o.milliseconds),
                              "star": self.favorites.get(o.key) in self.app.views.stars
                                      if self.favorites.get(o.key) else None,
                              "metric": label(o.latency), "tone": o.tone, "current": o.key == scope.current}
                             for i, o in enumerate(self.items)])

    def _candidate(self, event):
        ref, index = event.get("picker"), event.get("index")
        if not (_int(ref) and ref == self.picker_id and self.scope and _int(index)
                and index < len(self.items) and self.scope.slot == self.surface.slot):
            self._expired()
            return None
        return self.items[index].key

    def _star(self, event):
        name = self._candidate(event)
        if name is None:
            return
        app, scope = self.app, self.scope
        identity = self.favorites.get(name)
        if (not identity or type(event.get("enabled")) is not bool or choices(app, scope.slot) != scope
                or favorite_ids(app, (name,)).get(name) != identity):
            self._expired()
            return
        try:
            if (identity in app.views.stars) != event["enabled"]:
                app.views.toggle_star(identity)
        except Problem as exc:
            self._respond("notice", text=label(str(exc)))
            return
        self._respond("starred", picker=self.picker_id, index=event["index"],
                      enabled=identity in app.views.stars)

    def _submit(self, event):
        name = self._candidate(event)
        if name is None:
            return
        scope = self.scope
        before = getattr(self.app, "_probe_action", None)
        status = commit_selection(
            self.app, scope, name,
            still_open=lambda: self.scope is scope and self.app.active_page == 5 and not self.app.closing,
            dismiss=self.close_picker, invalidate=self._expired)
        if status == "busy":
            self._respond("notice", text="正在核对线路，请稍后再切换。")
        elif status == "submitted":
            op = getattr(self.app, "_probe_action", None)
            self.previous = None
            if (op is not None and op is not before and op.launch_kind == "manual"
                    and isinstance(scope, Choices) and op.revision == scope.revision
                    and scope.current in scope.names and name != scope.current):
                self.previous = _ReturnChoice(replace(scope, current=name), scope.current,
                                              op.operation_id, monotonic()+120)
            self._respond("submitted", picker=event["picker"])
        elif status == "invalid":
            self._respond("notice", text="请先选择其他节点。")

    def handle(self, event):
        app, surface = self.app, self.surface
        if (type(event) is not dict or app.closing or app.active_page != 5 or not surface.model
                or not surface.orbit or app.independent != surface.model.independent):
            return
        kind = event.get("type")
        seq, revision, slot = event.get("seq"), event.get("revision"), event.get("slot")
        if not (_int(seq) and seq > self.seq and _int(revision) and type(slot) is str and slot in ROUTE_ORDER):
            return
        self.seq = seq
        if (self.signature is None or revision != self.revision or surface._session_revision != app._session_revision()
                or action_signature(surface) != self.signature):
            self._expired()
            app._refresh_home()
            return
        if kind == "preview":
            self.close_picker()
            if surface.slot != slot:
                surface.activate("pick/" + slot)
                app._refresh_home()
            return
        if slot != surface.slot:
            self._expired()
            return
        if kind == "close":
            self.close_picker()
        elif kind == "favorite":
            self._star(event)
        elif kind == "commit":
            self._submit(event)
        elif kind == "action" and type(event.get("key")) is str:
            self._activate(event["key"], slot)
        elif kind == "shortcut" and type(event.get("key")) is str:
            self._shortcut(event["key"])

    def _shortcut(self, key):
        app = self.app
        if key in tuple("12345678"):
            order = (5, 0, app.inventory.index, 6, 4, 1, 3, 2)
            app.nav_items[order[int(key)-1]]._command()
        elif key == "find":
            app._shortcut_search()
        elif key == "settings":
            app._shortcut_appearance()
        elif key == "refresh":
            app.launch_multi(allow_switch=False)
        elif key == "rescue":
            app.open_rescue()
        elif key == "dismiss-toast":
            app.toasts.dismiss_if_unconsumed()
        elif key == "exit":
            app._confirm_exit(None)
        elif key == "primary":
            app._primary_shortcut(None)

    def _activate(self, key, slot):
        app, surface = self.app, self.surface
        m = surface.model
        row = m.line(slot)
        if key in ("desk-connect", "desk-port", "desk-sources", "desk-nodes", "desk-groups",
                   "desk-import/link", "desk-import/file", "desk-import/cache"):
            if not m.independent:
                return
            app._refresh_home()
            launch = surface._effective_launch()
            if not launch or launch.live or launch.task or action_signature(surface) != self.signature:
                self._expired()
                return
            from landing import offline_summary
            ready, _, _ = offline_summary(launch)
            allowed = {"desk-sources"}
            if ready:
                allowed.update(("desk-connect", "desk-port", "desk-groups"))
            if not launch.recovery:
                if launch.sources:
                    allowed.add("desk-nodes")
                else:
                    allowed.update(("desk-import/link", "desk-import/file", "desk-import/cache"))
            if key in allowed:
                app._home_action(key, slot)
            return
        if key in ("pick-node", "pick-previous"):
            app._refresh_home()
            if action_signature(surface) == self.signature:
                self._pick(slot, previous=key == "pick-previous")
            else:
                self._expired()
            return
        if key == "theme":
            app.toggle_theme()
        elif key == "rescue":
            app.open_rescue()
        elif key == "profiles":
            app.select_page(6)
        elif key in ("region/0","region/1","region/2","region/3","region/4","region/5") and m.independent:
            app._refresh_home()
            regions = _regions(surface._effective_launch())
            index = int(key[-1])
            if action_signature(surface) == self.signature and index < len(regions):
                app.inventory.show_regions(regions[index][2])
            else:
                self._expired()
        elif key == "appearance":
            app.select_page(2, settings_section="appearance")
        elif key == "applications" and m.connected:
            surface.activate("applications")
        elif key in ("period/300", "period/3600") and m.connected and surface.traffic_mode == "graph":
            self.window = int(key.split("/")[1])
        elif key in ("period/15", "period/30", "period/60"):
            self.window = None
            surface.activate(key)
        elif key == "pause" and (m.switch_enabled or m.paused):
            app._home_action("pause", slot)
        elif key == "import-subscription" and m.offer_import:
            app._home_action(key, slot)
        elif key == "desk-stop" and m.independent:
            launch = surface._effective_launch()
            if launch and launch.live and not launch.task:
                app._home_action(key, slot)
        elif key in ("mode/manual", "mode/monitor", "mode/auto", "lock") and m.connected and row.controls:
            app._home_action(key, slot)
        elif key == "subscriptions" and len(m.profiles) > 1:
            app._home_action(key, slot)
        elif key in ("service", "measure") and row.checkable and m.connected and (
                key != 'service' or slot != 'other'):
            app._home_action(key, slot)
        elif key in ("quick", "settings", "group-settings", "policies", "library",
                     "manage", "observe", "connect", "traffic-toggle", "traffic-graph"):
            app._home_action(key, slot)
