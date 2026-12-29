"""Per-selector source preference. The order never grants access to extra nodes."""

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import re
import tkinter as tk
from tkinter import ttk

from resident_priority import ClassicScope, read_scope, scope_lock


FIELD = "source_priority"
FOLDS = "source_priority_folds"
LOCAL_ID = "rw-source-id"
LOCAL_OWNER = "rw-source-owner"
RECONFIRM = "来源归属已变化，已暂停本组自动换点。请重新确认首选或重置主备顺序。"


def validate_order(order):
    """Use catalog ids or scoped provider digests, never names, URLs or positions."""
    if not isinstance(order, (list, tuple)):
        raise ValueError("来源顺序应为列表")
    for key in order:
        if type(key) is int and 0 < key < 2**63:
            continue
        if type(key) is str and re.fullmatch(r"classic:[0-9a-f]{64}", key):
            continue
        raise ValueError("来源标识无效，请重新选择主备来源")
    if len(set(order)) != len(order) or len({type(key) for key in order}) > 1:
        raise ValueError("来源顺序不能重复或混用两种运行模式")
    return tuple(order)


def validate_folds(pairs):
    if not isinstance(pairs, (list, tuple)):
        raise ValueError("来源归属记录无效")
    seen = set()
    for pair in pairs:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or any(type(key) is not int or not 0 < key < 2**63 for key in pair)
                or pair[0] == pair[1] or pair[0] in seen):
            raise ValueError("来源归属记录无效")
        seen.add(pair[0])


@dataclass(frozen=True)
class ResolvedOrder:
    order: tuple
    folds: tuple = ()
    blocked: bool = False

    def apply(self, policy):
        result = dict(policy)
        result[FIELD] = list(self.order)
        if self.folds or FOLDS in policy:
            result[FOLDS] = [list(pair) for pair in self.folds]
        return result


def stamp(policy):
    return tuple(policy.get(FIELD, ())), tuple(tuple(pair) for pair in policy.get(FOLDS, ()))


def resolve(policy, independent, owners=None):
    """Each mode has its own settings file. Ignore foreign backup identifiers."""
    kind = int if independent else str
    keys = tuple(k for k in policy.get(FIELD, ()) if type(k) is kind)
    if not independent or not keys:
        return ResolvedOrder(keys)
    owners = owners or {}
    # Physical ids survive in the catalog and in manual selections. Collapse
    # only proven relationships, preserving the earliest priority on collision.
    order = tuple(dict.fromkeys(owners.get(key, key) for key in keys))
    prior = tuple(tuple(pair) for pair in policy.get(FOLDS, ()))
    if any(parent in keys and owners.get(child) != parent for child, parent in prior):
        return ResolvedOrder(keys, prior, blocked=True)
    folds = tuple(sorted((child, parent) for child, parent in owners.items() if parent in order))
    return ResolvedOrder(order, folds)


def migrate(policy, owners):
    """Record only unambiguous folds. A split requires a user decision."""
    state = resolve(policy, True, owners)
    return state.apply(policy) if state.order and not state.blocked else policy


def local_owners(app):
    if not app.independent:
        return {}
    from standalone.source_groups import presentation
    store = app.backend.sources
    return {} if store.recovery_required else presentation(store).owners


def save_verified_folds(app):
    """Use current settings on the UI thread, so a queued edit can never win over a manual one."""
    if (not app.independent or app.backend.sources.recovery_required or getattr(app, "busy", False)
            or getattr(app, "local_task", "") or getattr(app, "changing_live", False)
            or getattr(app, "config_read_failed", False) or getattr(app, "closing", False)
            or getattr(app, "override_cancel", None) is not None):
        return False
    owners = local_owners(app)
    policies = {group: migrate(raw, owners) for group, raw in app.s.group_policies.items()}
    return policies != app.s.group_policies and app.save(group_policies=policies)


def provider_key(profile, provider):
    """A classic provider name is unique only under its active profile."""
    return _provider_key(profile.profile if isinstance(profile, ClassicScope) else profile, provider)


@lru_cache(maxsize=512)
def _provider_key(profile, provider):
    if profile is None:
        return None
    raw = json.dumps([profile, provider or "default"], ensure_ascii=True, separators=(",", ":"))
    return "classic:" + hashlib.sha256(raw.encode("ascii")).hexdigest()


def same_source(old, new, *, authorize=False):
    """Never equate a bare profile number to a fully attributed snapshot."""
    if old is None or new is None or type(old) is not type(new):
        return False
    if not isinstance(old, ClassicScope):
        return old == new
    if authorize:
        return old.provenance() == new.provenance()
    return old.semantic_key() == new.semantic_key()


def mounts_changed(old, new):
    """Legacy boolean API. A lost proof must still stop a manual File write."""
    return not same_source(old, new)


def managed_endpoint(settings):
    """Distinguish a different controller from unreadable preferences."""
    from monitor import local_controller_port
    from flclash_setup import CONTROLLER, SetupError, find_client_root, read_preferences
    port = local_controller_port(settings.api)
    if not port:
        return "unmanaged"
    try:
        try:
            root = find_client_root()
        except SetupError:
            # No installation is positive evidence of a generic controller.
            # A partially installed or inaccessible client remains unknown.
            from flclash_runtime import client_root
            candidate = client_root()
            if candidate is None:
                import os
                if os.environ.get("APPDATA"):
                    return "unmanaged"
            else:
                try:
                    candidate.stat()
                except FileNotFoundError:
                    return "unmanaged"
            return "unknown"
        _, config, patch = read_preferences(root)
        address = patch.get("external-controller") or CONTROLLER
        configured = local_controller_port("http://" + address)
        secret = patch.get("secret", "")
        if not configured or not isinstance(secret, str):
            return "unknown"
        if configured != port or secret != settings.secret:
            return "unmanaged"
        return "managed" if type(config.get("currentProfileId")) is int else "unknown"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "unknown"


def origin_matches(settings, origin, profile=None):
    """An ID from the subscription list alone is not proof of controller ownership."""
    return (isinstance(origin, tuple) and len(origin) >= 5 and type(origin[1]) is int
            and profile in (None, origin[1]) and origin[3] == settings.api
            and origin[4] == hashlib.sha256(settings.secret.encode("utf-8")).digest())


def has_file_providers(rows):
    # HTTP and inline providers also have names. Only positive File evidence
    # can turn an otherwise valid single profile into a pending mount.
    for row in rows.values():
        if not isinstance(row, dict):
            continue
        if row.get("use") or any(str(row.get(key, "")).casefold() == "file"
                                 for key in ("provider-type", "vehicle-type", "provider-vehicle-type",
                                             "provider-name")):
            return True
        if str(row.get("provider-name", "")).startswith(("[订阅] ", "[自建] ")):
            return True
    return False


def source_ownership(settings, origin, scope, *, managed=None, profile=None, file_required=False):
    """A failed read can withhold permission, but cannot turn a known client into a generic one."""
    if not origin:
        remote = scope == ("controller", settings.api)
        if file_required or (scope is not None and not remote) or profile is not None:
            return "unknown"
        if managed is None:
            managed = managed_endpoint(settings)
        return "generic" if managed == "unmanaged" else "unknown"
    if not isinstance(origin, tuple) or len(origin) < 5 or profile not in (None, origin[1]):
        return "unknown"
    matched = origin_matches(settings, origin, profile)
    if scope is not None:
        if not isinstance(scope, ClassicScope) or not scope.matches(settings, origin[1], origin):
            return "unknown"
        if scope.revision:
            # Older selection tuples can lack a digest. A complete matching
            # scope independently binds the API, credential and profile file.
            if matched or (origin[3] == settings.api and origin[4] == b"" and not scope.origin_controller):
                return "confirmed"
            return "unknown"
        if scope.unavailable or scope.sources:
            return "unknown"
    return "confirmed" if matched and not file_required else "unknown"


def depends_on_unavailable(scope, rows, group):
    """Walk candidates too. A failure in an unrelated File does not disqualify verified inline nodes."""
    missing = getattr(scope, "unavailable", ())
    if not missing:
        return False
    todo, seen = [group], set()
    while todo:
        name = todo.pop()
        if not isinstance(name, str) or name in seen:
            continue
        seen.add(name)
        row = rows.get(name, {})
        use = row.get("use") or ()
        if isinstance(use, str):
            use = (use,)
        if isinstance(use, (tuple, list, set)) and any(
                isinstance(provider, str) and provider in missing for provider in use):
            return True
        if "all" in row:
            todo.extend(row.get("all") or ())
        elif row.get("provider-name") in missing or (
                not row.get("provider-name") and not scope.is_inline(name, row)):
            return True
    return False


def classic_scope(settings):
    """Worker only. Publish with the matching app.data as app._priority_scope."""
    from monitor import local_controller_port
    port = local_controller_port(settings.api)
    if not port:
        return ("controller", settings.api)
    from flclash_setup import find_client_root
    from subscription_summary import _profile_id
    try:
        # Capture the active profile after waiting for any cold parse. Never
        # reuse the previous group's profile check for a later write.
        with scope_lock:
            root = find_client_root()
            profile = _profile_id(settings, root, port)
            if profile is None:
                return None
            evidence = read_scope(root, settings, profile)
            # The selected profile can change during the first large YAML parse.
            if evidence.revision and _profile_id(settings, root, port) != profile:
                return None
            return evidence
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _classic_keys(scope, name, row):
    provider = row.get("provider-name", "")
    if provider == "" and isinstance(scope, ClassicScope) and scope.is_inline(name, row):
        return provider_key(scope.profile, "default"), None
    if not isinstance(provider, str) or not provider.strip():
        return None, None
    if isinstance(scope, ClassicScope):
        pid = scope.resident(provider, name, row)
        stable = provider_key(pid, "default") if pid is not None else None
        return provider_key(scope.profile, provider), stable
    return provider_key(scope, provider), None


def snapshot_sources(data, nodes, order, scope=None, *, independent=False):
    if not order:
        return {}
    if independent:
        result = {}
        for name in nodes:
            row = data.get(name, {})
            physical = row.get(LOCAL_ID)
            owner = row.get(LOCAL_OWNER, physical)
            if type(physical) is int and type(owner) is int:
                result[name] = owner
        return result
    if scope is None:
        return {}
    # A bare /proxies response has no attribute. An explicit None records a
    # failed profile check for this read, even if a later check succeeds.
    if isinstance(scope, ClassicScope) or type(scope) is int:
        attached = getattr(data, "priority_scope", scope)
        if attached is not scope and not same_source(attached, scope):
            return {}
        if isinstance(scope, ClassicScope) and not scope.matches_origin(getattr(data, "origin", None)):
            return {}
    result = {}
    for name in nodes:
        local, stable = _classic_keys(scope, name, data.get(name, {}))
        if local:
            # Previously saved per-profile plans still apply where they were
            # created. Never translate them to another profile by caption.
            result[name] = stable if stable and stable in order else local
    return result


def ranked(nodes, order, sources, *, saved=None, best_only=False):
    """Stable within a source. Unlisted checked sources form the last fallback."""
    if not order:
        return tuple(nodes)
    if not sources:
        return ()
    ranks = {key: index for index, key in enumerate(order)}
    def rank(name):
        if name == saved:
            return -1
        return ranks.get(sources.get(name), len(ranks))
    result = sorted((name for name in nodes if name in sources), key=rank)
    if best_only and result:
        best = rank(result[0])
        return tuple(name for name in result if rank(name) == best)
    return tuple(result)


def source_options(app, group, *, replacements=None):
    """Return active ids and safe, display-only captions for this selector."""
    from monitor import members, local_controller_port, nested_leaf_owners, nested_node
    if app.independent:
        from standalone.poolset import source_captions, source_label
        from standalone.source_groups import presentation
        store = app.backend.sources
        if store.recovery_required:
            return {}
        groups = presentation(store)
        visible = groups.items(store.items)
        captions = source_captions(visible)
        labels = {p["id"]: captions[source_label(p)] for p in visible}
        active = dict.fromkeys(groups.owner(key) for key in store.selected)
        return {key: labels[key] for key in active if key in labels}
    if getattr(app, "connection_stale", False) or getattr(app, "_profile_confirming", False):
        return {}
    origin = getattr(app.data, "origin", None)
    if not local_controller_port(app.s.api):
        scope = ("controller", app.s.api)
    else:
        # A subscription notification can precede the next /proxies snapshot.
        # Never offer even profile-local keys across that mismatch.
        evidence = getattr(app, "_priority_scope", None)
        known = getattr(app, "_subscription_identity", None)
        current = getattr(getattr(app, "_home_subscription", None), "current", None)
        attached = getattr(app.data, "priority_scope", None)
        if attached is None and hasattr(app.data, "priority_scope"):
            return {}
        if origin and (not isinstance(origin, tuple) or len(origin) < 2
                       or getattr(origin, "api", app.s.api) != app.s.api
                       or (hasattr(origin, "secret_digest") and
                           origin.secret_digest != hashlib.sha256(app.s.secret.encode("utf-8")).digest())):
            return {}
        if isinstance(attached, ClassicScope):
            if isinstance(evidence, ClassicScope) and attached != evidence:
                return {}
            evidence = attached
        scope = origin[1] if origin else known
        if scope is None and isinstance(attached, ClassicScope):
            scope = attached.profile
        if (type(scope) is not int or not 0 <= scope < 2**63
                or any(type(pid) is int and 0 <= pid < 2**63 and pid != scope
                       for pid in (known, getattr(current, "identity", None)))):
            return {}
        if isinstance(evidence, ClassicScope):
            if not evidence.matches(app.s, scope, origin):
                return {}
            scope = evidence
    order = app.s.group_policies.get(group, {}).get(FIELD, ())
    labels = {}
    nodes = (nested_leaf_owners(app.data, group, app.s) if nested_node(app.data, group, app.s)
             else members(app.data, group))
    for name in nodes:
        row = app.data[name]
        local, stable = _classic_keys(scope, name, row)
        if not local:
            continue
        key = stable or local
        if key not in labels:
            provider = row.get("provider-name", "")
            caption = "配置节点" if provider in ("", "default") else provider
            if len(caption) > 80 or any(s in caption for s in ("://", "?", "\\", "@")):
                caption = f"附加来源 {len(labels) + 1}"
            labels[key] = f"常驻 · {caption}" if stable else caption
            if stable and local in order and stable not in order:
                labels[local] = f"仅本配置 · {caption}"
                if replacements is not None:
                    replacements[stable] = local
    return labels


def edit_order(order, action, key, available, *, replacements=None):
    """Operate on ids captured by the rendered control, never a caption."""
    result = list(order)
    if replacements and action in ("first", "append") and key in available and key not in result:
        # Upgrade only on an explicit click. Keep the position if the user
        # is retaining a backup rather than promoting it to primary.
        old = replacements.get(key)
        if old in result:
            result[result.index(old)] = key
            if action == "append":
                return list(validate_order(result))
    if action == "reset":
        return []
    if action == "remove":
        result.remove(key)
    elif key not in available:
        raise ValueError("该来源未启用，请先在全部节点中应用勾选")
    elif action == "first":
        result = [key, *(k for k in result if k != key)]
    elif action == "append" and key not in result:
        result.append(key)
    elif action == "up" and key in result:
        index = result.index(key)
        if index:
            result[index - 1], result[index] = key, result[index - 1]
    else:
        raise ValueError("来源顺序已变化，请刷新后重试")
    return list(validate_order(result))


class SourcePriorityPanel(tk.Frame):
    """Embedded editor shared by live group settings and offline node planning."""

    def __init__(self, master, app, *, group=None, on_saved=None):
        from ui_kit import FONT_BOLD, FONT_SM, PillButton
        super().__init__(master, bd=0)
        self.app = app
        self.group = group or (lambda: app.s.group)
        self.on_saved = on_saved
        self._migration_pending = False
        self.stamp = None
        self._keys = ()
        line = tk.Frame(self, bd=0)
        line.pack(fill="x")
        app._card_frames.extend((self, line))
        title = tk.Label(line, text="主备来源", font=FONT_BOLD, anchor="w")
        app._text_labels.append(title)
        self.combo = ttk.Combobox(line, width=19, state="readonly", font=FONT_SM)
        self.combo.bind("<<ComboboxSelected>>", self._buttons)
        self.combo.bind("<MouseWheel>", lambda _: "break")
        self.buttons = {}
        for action, label in (("first", "设为首选"), ("append", "加入备用"), ("remove", "移除"), ("reset", "重置")):
            btn = PillButton(line, text=label, command=lambda k=action: self._edit(k),
                             variant="tonal" if action == "first" else "ghost", padx=7, pady=2)
            self.buttons[action] = btn
            app._themed_widgets.append(btn)
        app._flow_controls(line, ((title, self.combo), (self.buttons["first"], self.buttons["append"]),
                                  (self.buttons["remove"], self.buttons["reset"])))
        self.note = tk.Label(self, anchor="w", font=FONT_SM, wraplength=450)
        self.note.pack(fill="x", pady=(1, 0))
        app._muted_labels.append(self.note)
        app._wrap_text(self.note)
        self.feedback = None
        self.preferred = PillButton(self, text="查看首选节点", command=self._show_preferred,
                                    variant="tonal", padx=8, pady=3)
        app._themed_widgets.append(self.preferred)
        self.pair_view = None
        if app.independent:
            from standalone import pair_tools
            self.pair_button = PillButton(self, text="启用同机备用", command=lambda: pair_tools.toggle(self),
                                          variant="tonal", padx=8, pady=3)
            app._themed_widgets.append(self.pair_button)
        self.refresh()

    def _state(self):
        group = self.group()
        app = self.app
        state = resolve(app.s.group_policies.get(group, {}), app.independent, local_owners(app))
        valid = bool(group and group not in ("DIRECT", "GLOBAL", "REJECT")
                     and list(app.s.known_bindings.values()).count(group) == 1
                     and group != app.s.known_bindings.get("domestic"))
        if group in getattr(app, "data", {}):
            valid = valid and str(app.data[group].get("type", "")).lower() == "selector"
        options = source_options(app, group) if valid else {}
        return group, state, tuple(options.items()), valid

    def _migrate(self):
        self._migration_pending = False
        if save_verified_folds(self.app) and self.on_saved:
            self.on_saved()

    def _show_preferred(self):
        from priority_feedback import status
        group = self.group()
        current = status(self.app, group)
        if (group != self.app.s.group or self._state() != self.stamp or not current
                or current != self.feedback or not current.preferred_candidates):
            self.refresh()
            self.app.display("本组来源或候选已变化，请重新核对。", "#deab22")
            return
        self.app.inventory.show_preferred()

    def refresh(self):
        if self.app.independent and not self._migration_pending:
            owners = local_owners(self.app)
            if owners and any(migrate(raw, owners) != raw for raw in self.app.s.group_policies.values()):
                self._migration_pending = True
                self.after_idle(self._migrate)
        stamp = self._state()
        from priority_feedback import status
        feedback = (status(self.app, stamp[0]) if stamp[3] and stamp[1].order
                    and not stamp[1].blocked and getattr(self.app, "data", None) else None)
        pair = None
        if self.app.independent:
            from standalone.pair_tools import view
            pair = view(self.app, stamp[0])
        if stamp == self.stamp and pair == self.pair_view and feedback == self.feedback:
            return
        self.feedback = feedback
        self.pair_view = pair
        if pair:
            self.pair_button.set_text(pair.label)
            self.pair_button.configure(state="normal" if pair.active or pair.ready else "disabled")
            if not self.pair_button.winfo_manager():
                self.pair_button.pack(anchor="w", pady=(3, 1))
        elif self.app.independent and self.pair_button.winfo_manager():
            self.pair_button.pack_forget()
        idx = self.combo.current()
        previous = self._keys[idx] if 0 <= idx < len(self._keys) else None
        self.stamp = stamp
        group, state, pairs, valid = stamp
        order = state.order
        labels = dict(pairs)
        self._keys = tuple(dict.fromkeys((*order, *labels)))
        values = []
        for i, key in enumerate(self._keys):
            prefix = ("首选" if i == 0 else f"备用 {i}") if i < len(order) else "可选"
            values.append(prefix + " · " + labels.get(key, "暂不可用"))
        self.combo.configure(values=values, state="readonly" if values else "disabled")
        if values:
            self.combo.current(self._keys.index(previous) if previous in self._keys else 0)
        else:
            self.combo.set("暂无可选来源")
        if not valid:
            text = "请选择独立绑定的代理策略组。"
        elif state.blocked:
            text = RECONFIRM
        elif not labels:
            text = "等待可用来源，已保存的顺序会保留。"
        elif order:
            text = " → ".join(labels.get(k, "暂不可用") for k in order[:3])
            if len(order) > 3:
                text += f" … 共 {len(order)} 份"
            text += " · 其余已选来源最后尝试，健康备用不自动切回。"
        else:
            text = "未指定顺序，沿用本组策略。设置顺序不会立即换点。"
        if feedback:
            text = feedback.title + " · " + feedback.detail + "\n" + text
        if feedback and not feedback.using_preferred and feedback.preferred_candidates and not (pair and pair.active):
            self.preferred.set_text(f"查看首选节点 · {len(feedback.preferred_candidates)}")
            if not self.preferred.winfo_manager():
                self.preferred.pack(anchor="w", pady=(3, 1))
        elif self.preferred.winfo_manager():
            self.preferred.pack_forget()
        if not self.app.independent and not feedback and any(label.startswith("常驻 · ") for label in labels.values()):
            text += " 要在更换主配置后沿用首选，请选带「常驻」的来源并设为首选。"
        self.note.configure(text=pair.note if pair and (pair.active or not feedback) else text)
        self._buttons()

    def _buttons(self, _event=None):
        _, state, pairs, valid = self.stamp
        order = state.order
        idx = self.combo.current()
        key = self._keys[idx] if 0 <= idx < len(self._keys) else None
        active = key in dict(pairs)
        self.buttons["append"].set_text("上移" if key in order else "加入备用")
        self.buttons["first"].set_text("确认首选" if state.blocked else "设为首选")
        enabled = {"first": active and (state.blocked or order[:1] != (key,)),
                   "append": not state.blocked and active and (key not in order or idx > 0),
                   "remove": not state.blocked and key in order, "reset": bool(order)}
        for action, button in self.buttons.items():
            locked = self.pair_view and self.pair_view.active
            button.configure(state="normal" if valid and not locked and enabled[action] else "disabled")

    def _edit(self, action):
        app = self.app
        if getattr(self, 'pair_view', None) and self.pair_view.active:
            app.display("请先解除同机备用，再设置跨来源切换。", "#deab22")
            return
        if self._state() != self.stamp:
            self.refresh()
            app.display("策略组或来源已变化，请重新选择。", "#deab22")
            return
        group, state, pairs, valid = self.stamp
        order = state.order
        if state.blocked and action not in ("first", "reset"):
            app.display(RECONFIRM, "#deab22")
            return
        if (not valid or getattr(app, "local_task", "") or getattr(app, "override_cancel", None) is not None
                or (getattr(app, "busy", False) and getattr(app, "last_launch_kind", "") == "manual")):
            app.display("请等待来源更新完成，再调整主备顺序。", "#deab22")
            return
        idx = self.combo.current()
        key = self._keys[idx] if 0 <= idx < len(self._keys) else None
        replacements = {}
        if not app.independent and action in ("first", "append") and key not in order:
            source_options(app, group, replacements=replacements)
        if action == "append" and key in order:
            action = "up"
        try:
            updated = edit_order(order, action, key, dict(pairs), replacements=replacements)
        except ValueError as exc:
            app.display(str(exc), "#deab22")
            return
        if group in app.s.group_policies:
            raw = dict(app.s.group_policies[group])
        else:
            # Preserve first-bind defaults, including an offline region pool
            # that has not been initialized yet.
            raw = app._policy_defaults(app.s, {group})["group_policies"][group]
        # A backup merge must also be able to restore an explicit reset.
        raw[FIELD] = updated
        if app.independent:
            raw[FOLDS] = []
            raw = migrate(raw, local_owners(app))
        if app.save(group_policies={**app.s.group_policies, group: raw}):
            self.refresh()
            if self.on_saved:
                self.on_saved()
            app.display(f"已保存「{group}」的来源顺序，当前选点保持不变。", "#219b67")
