"""A transient picker, anchored to the selected service. No independent proxy writes."""
from dataclasses import dataclass, field
import tkinter as tk
from tkinter import ttk

from monitor import (candidate_pool, group_policy, nested_candidate_pool, nested_leaf_owners,
                     region_label)
from ui_kit import (CardFrame, FONT, FONT_BOLD, FONT_SM, FONT_TITLE, FONT_FAMILY,
                    MotionClock, PaintSurface, PillButton, WheelMotion, RoundPanel,
                    ease_out_cubic, fit_text, mix_color, stroke_icon)


@dataclass(frozen=True)
class Choices:
    revision: int
    slot: str
    group: str
    current: str = field(repr=False)
    names: tuple[str, ...] = field(repr=False)
    owners: tuple = field(repr=False)
    stamps: tuple = field(repr=False)
    areas: tuple
    manual_only: bool
    pair: str = field(repr=False)


def choices(app, slot):
    """Reuse the same selector/nested-selector policy as manual_node and All Nodes."""
    home = app.home.surface
    model = home.model
    if (app.active_page != 5 or not home.orbit or not model or not model.connected
            or slot != home.slot or slot == "domestic" or model.independent != app.independent
            or app.connection_stale or app.config_read_failed or app.closing
            or app.independent and not app._live()):
        return None
    row = model.line(slot)
    if (not row.controls or not row.controls.automatic or row.controls.locked or not row.group
            or row.group != app.s.route_bindings.get(slot) or row.group not in app.data):
        return None
    policy = group_policy(app.s, row.group)
    if policy.get("pinned_node"):
        return None
    owners = nested_leaf_owners(app.data, row.group, app.s)
    pool = (nested_candidate_pool(app.data, row.group, policy, app.s, owners=owners)
            if owners else candidate_pool(app.data, row.group, policy))
    manual = not pool.regions and not policy["auto_switch_enabled"]
    names = pool.members if manual else pool.nodes
    from all_nodes import node_stamp
    return Choices(app._session_revision(), slot, row.group, row.node, tuple(names),
                   tuple(owners.items()), tuple(node_stamp(app.data, name) for name in names),
                   tuple(pool.regions), manual, policy.get("ssh_pair", ""))


def _clean(label):
    return " ".join(str(label).split())


@dataclass(frozen=True)
class Option:
    key: str = field(repr=False)
    detail: str = field(repr=False)
    latency: str
    tone: str
    milliseconds: float | None = None


def favorite_ids(app, names):
    """Map live aliases to inventory identities without guessing a subscription."""
    from all_nodes import display_sources, favorite_identity, origin
    if not app.independent:
        return {name: favorite_identity(app, (None, name)) for name in names}
    from standalone.poolset import source_label
    store = app.backend.sources
    view = display_sources(store)
    by_source = {source_label(s): (s['id'], set(s.get('names') or ())) for s in store.items}
    result = {}
    for name in names:
        source = by_source.get(origin(app, name))
        original = app.data.get(name, {}).get('rw-original', name)
        if source and original in source[1]:
            result[name] = favorite_identity(app, (source[0], original), view)
    return result


def options(app, scope):
    from all_nodes import node_source_titles, origin
    titles = node_source_titles(app, scope.names)
    reference = app._catalog_reader()
    result = app.route_results.get(scope.group)
    values = result.values if result and not result.error else {}
    own = getattr(values, "own", values)
    rows = []
    for node in scope.names:
        source = titles.get(node) or origin(app, node)
        detail = "   ·   ".join(filter(None, (region_label(node, app.data), source)))
        measured = node in own
        ms = values.get(node) if node in values else reference(scope.group, node) if reference else None
        if ms is None:
            value, tone = ("未通过", "warn") if measured else ("未测速", "subtle")
        else:
            value = f"{ms} ms" if measured else f"参考 {ms} ms"
            tone = "success" if measured else "muted"
        rows.append(Option(node, detail, value, tone, ms))
    rows.sort(key=lambda item: item.key != scope.current)
    return tuple(rows)


def commit_selection(app, scope, name, *, still_open, dismiss, invalidate):
    """A single commit path for the native and accelerated pickers."""
    if not scope or not name or name == scope.current or name not in scope.names:
        return "invalid"
    app._refresh_home()
    if not still_open() or choices(app, scope.slot) != scope:
        invalidate()
        return "changed"
    if (app.runtime_busy or app.diagnostic_busy or app.diagnostic_repairing
            or app.egress_busy or app.override_cancel is not None or app._binding_in_progress()):
        app.display("正在核对线路，完成后可继续切换。", "#deab22")
        return "busy"
    dismiss()
    if app.s.group != scope.group:
        app.activate_group(scope.group)
    # Saving the previous group's draft may itself change the source.
    if app.s.group != scope.group or choices(app, scope.slot) != scope:
        app.display("策略组状态已变化，请按当前列表重新选点。", "#deab22")
        return "changed"
    if scope.manual_only or name in dict(scope.owners):
        app.manual_node(name, inventory_group=scope.group)
    else:
        app.manual_node(name)
    return "submitted"


class Candidates(PaintSurface):
    """Virtual list with stable hit targets when the filter or scroll position changes."""

    def __init__(self, master, changed, confirm):
        super().__init__(master, 290, takefocus=True)
        self.changed = changed
        self.confirm = confirm
        self.rows = ()
        self.current = self.selected = self.hovered = self.pressed = None
        self.step = round(62*self.scale)
        self._shown = None
        self._wheel = WheelMotion(self, invalidate=self._reset_press, changed=self._moved)
        self.bind("<MouseWheel>", self._scroll)
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", self._out)
        self.bind("<ButtonPress-1>", self._press, add="+")
        self.bind("<Double-ButtonPress-1>", self._double)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", self._schedule_paint)
        self.bind("<FocusOut>", self._schedule_paint)
        for k in ("Up", "Down", "Home", "End", "Prior", "Next", "Return", "space"):
            self.bind("<"+k+">", self._key)

    def _reset_press(self):
        self.pressed = self.hovered = None

    def _scroll(self, event):
        self._wheel.push(event.delta)
        return "break"

    def scroll(self, *args):
        self._wheel.takeover()
        self._reset_press()
        self.yview(*args)
        self._moved()

    def _range(self):
        first = max(0, int(self.canvasy(0) // self.step)-1)
        stop = min(len(self.rows), first+self.winfo_height()//self.step+4)
        return first, stop

    def _moved(self):
        if self._shown != self._range():
            self._schedule_paint()

    def show(self, rows, current):
        self.rows, self.current = rows, current
        self.selected = self._shown = None
        self._reset_press()
        self._wheel.takeover()
        self.configure(scrollregion=(0, 0, 0, self.step*len(rows)))
        self.yview_moveto(0)
        self._schedule_paint()
        self.changed(None)

    def _hit(self, event):
        if self._shown is None or not (0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()):
            return None
        index, within = divmod(self.canvasy(event.y), self.step)
        if self._shown[0] <= index < self._shown[1] and 2 <= within < self.step-2:
            return int(index)
        return None

    def _hover(self, event):
        index = self._hit(event)
        if index != self.hovered:
            previous, self.hovered = self.hovered, index
            self.configure(cursor="hand2" if index is not None else "")
            self._highlight(previous)
            self._highlight(index)

    def _out(self, _):
        previous, self.hovered = self.hovered, None
        self._highlight(previous)

    def _highlight(self, index):
        if index is not None:
            self.restyle(str(index), 1 if index == self.hovered else 0)

    def _press(self, event):
        self.focus_set()
        self.pressed = self._hit(event)

    def _release(self, event):
        index, self.pressed = self.pressed, None
        if index is not None and index == self._hit(event):
            self.choose(index)

    def _double(self, event):
        index = self._hit(event)
        self.pressed = None
        if index is not None and self.rows[index].key == self.selected:
            self.confirm()
        return "break"

    def _key(self, event):
        if not self.rows:
            return "break"
        if event.keysym in ("Return", "space"):
            if self.selected is not None:
                self.confirm()
            return "break"
        old = next((i for i,r in enumerate(self.rows) if r.key == self.selected), -1)
        jump = max(1, self.winfo_height()//self.step-1)
        new = {"Home": 0, "End": len(self.rows)-1, "Prior": old-jump, "Next": old+jump,
               "Down": old+1, "Up": old-1}[event.keysym]
        self.choose(min(len(self.rows)-1, max(0, new)))
        return "break"

    def choose(self, index):
        self.selected = self.rows[index].key
        self.changed(self.selected)
        y = self.step*index
        top = self.canvasy(0)
        if y < top or y+self.step > top+self.winfo_height():
            start = y if y < top else y+self.step-self.winfo_height()
            self.scroll("moveto", max(0, start)/(len(self.rows)*self.step))
        self._schedule_paint()

    def paint(self, width, height):
        p, s = self._palette, self.scale
        old = self.find_all()
        self._faces.clear()
        self._shown = self._range()
        if not self.rows:
            self.label(width/2, height/2, "没有符合条件的节点", width-14, FONT_BOLD, p["muted"], anchor="center")
        for i in range(*self._shown):
            row = self.rows[i]
            top, right = self.step*i, width-4
            chosen, now = row.key == self.selected, row.key == self.current
            bg = p["active_card" if chosen else "card"]
            hover = mix_color(bg, p["chart"], .08)
            self.face(str(i), (1, top+2*s, right, top+self.step-2*s), 12*s,
                      (bg, hover), outlines=(p["active_border"] if chosen else "",),
                      state=int(self.hovered == i))
            label_end = right-(68 if now else 43)*s
            self.label(14*s, top+20*s, _clean(row.key), label_end-14*s, FONT_BOLD, p["text"], tail=True)
            self.label(14*s, top+42*s, _clean(row.detail), right-133*s, FONT_SM, p["subtle"], tail=True)
            if now:
                self.label(right-14*s, top+20*s, "当前", 51*s, FONT_SM, p["chart"], anchor="e")
            elif chosen:
                stroke_icon(self, "checked", right-31*s, top+12*s, 17*s, p["chart"])
            self.label(right-14*s, top+42*s, row.latency, 108*s, FONT_SM, p[row.tone], anchor="e")
        if old:
            self.delete(*old)

    def destroy(self):
        self._wheel.cancel()
        self.changed = self.confirm = None
        super().destroy()


class Picker(CardFrame):
    """Inline, reversible right drawer. Browsing never writes a setting."""

    def __init__(self, page):
        super().__init__(page, padx=19, pady=17)
        self.page = page
        self.app = None
        self.scope = None
        self._open_fraction = 0.
        self._clock = MotionClock.for_widget(page)
        self._motion = True
        self._items = ()
        self._width = 0
        self._frames, self._labels, self._buttons = [], [], []

        def frame(master, **pack):
            f = tk.Frame(master, bd=0)
            f.pack(fill="x", **pack)
            self._frames.append(f)
            return f

        def label(master, text, font=FONT_SM, tone="muted", **pack):
            lbl = tk.Label(master, text=text, font=font, anchor="w", bd=0)
            lbl.pack(**pack)
            self._labels.append((lbl, tone))
            return lbl

        def button(master, text, command, side="right", variant="tonal"):
            b = PillButton(master, text=text, command=command, variant=variant, padx=12, pady=7)
            b.pack(side=side)
            self._buttons.append(b)
            return b

        self.header = frame(self.body)
        self.close_btn = button(self.header, "收起", self.dismiss)
        self.heading = label(self.header, "切换节点", FONT_TITLE, "text", side="left")
        self.description = label(self.body, "", fill="x", pady=(8, 16))
        self.search_box = RoundPanel(self.body, radius=11)
        self.search_box.pack(fill="x")
        self.query = tk.StringVar(master=self)
        label(self.search_box, "搜索", tone="subtle", side="left", padx=(13, 8))
        self.search = tk.Entry(self.search_box, textvariable=self.query, width=1, bd=0, relief="flat",
                               highlightthickness=0, font=FONT)
        self.search.pack(side="left", fill="x", expand=True, padx=(0, 13), pady=10)
        self.search.bind("<FocusIn>", self._search_focus)
        self.search.bind("<FocusOut>", self._search_focus)
        self.search.bind("<Down>", self._focus_first)
        self.search.bind("<Return>", self._focus_first)
        self._trace = self.query.trace_add("write", self._filter)
        self.count = label(self.body, "", fill="x", pady=(13, 5))
        footer = frame(self.body, side="bottom", pady=(15, 0))
        self.more_btn = button(footer, "管理策略", self._manage, side="left")
        self.confirm_btn = button(footer, "确认切换", self.commit, variant="primary")
        self.note = label(self.body, "", tone="muted", side="bottom", fill="x", pady=(10, 0))
        self.focus_label = label(self.body, "", font=FONT_BOLD, tone="text", side="bottom", fill="x")
        self.listbox = Candidates(self.body, self._choice, self.commit)
        self.bar = ttk.Scrollbar(self.body, orient="vertical", command=self.listbox.scroll,
                                 style="Card.Vertical.TScrollbar")
        self.bar.pack(side="right", fill="y", pady=(0,12))
        self.listbox._wheel.watch_scrollbar(self.bar)
        self.listbox.configure(yscrollcommand=self.bar.set)
        self.listbox.pack(fill="both", expand=True, pady=(0, 12))
        self._cached_text = {}
        self.body.bind("<Configure>", self._layout)
        self.page.bind("<Configure>", self._resized, add="+")
        self.page.bind("<Unmap>", self._unmap, add="+")
        self.bind("<Destroy>", self._cleanup, add="+")

    def _search_focus(self, _=None):
        p = self._palette
        color = p["active_border"] if self.focus_get() is self.search else p["border"]
        self.search_box.panel(p["card_alt"], color, outside=p["card"])

    def apply_theme(self, p):
        super().apply_theme(p)
        for frame in self._frames:
            frame.configure(bg=p["card"])
        for widget, tone in self._labels:
            widget.configure(bg=p["card_alt" if widget.master is self.search_box else "card"], fg=p[tone])
        for button in self._buttons:
            button.apply_theme(p)
        self.search.configure(bg=p["card_alt"], fg=p["text"], insertbackground=p["text"],
                              selectbackground=p["tonal"], selectforeground=p["tonal_ink"])
        self._search_focus()
        self.listbox.apply_theme(p)

    def set_animation_enabled(self, enabled):
        self._motion = enabled
        self.listbox._wheel.set_animation_enabled(enabled)
        for button in self._buttons:
            button.set_animation_enabled(enabled)
        if not enabled and (self._open_fraction or self.scope):
            self._clock.cancel(self.page, "orbit-drawer")
            self._move(float(self.scope is not None))

    def _cleanup(self, e):
        if e.widget is self:
            self._clock.cancel(self.page, "orbit-drawer")
            self.query.trace_remove("write", self._trace)
            self.scope = self.app = None

    def _layout(self, _=None):
        width = max(100, self.body.winfo_width()-3)
        for label, text in self._cached_text.items():
            def measure(s):
                return int(self.tk.call("font", "measure", label.cget("font"), s))
            label.configure(text=fit_text(measure, text, width, tail=True))

    def _resized(self, e):
        if e.widget is self.page and self._open_fraction:
            self._move(self._open_fraction)

    def _move(self, fraction):
        self._open_fraction = fraction
        if fraction <= 0:
            self.place_forget()
            if self.scope is None:
                self._items = ()
                self.query.set("")
                self.listbox.show((), "")
                self._cached_text.clear()
                for label in (self.description, self.focus_label, self.note):
                    label.configure(text="")
            return
        width = min(self.page.winfo_width(), round(420*self.listbox.scale))
        self.place(relx=1., x=round(width*(1-fraction)), y=0, relheight=1., width=width, anchor="ne")

    def _slide(self, target):
        self._clock.cancel(self.page, "orbit-drawer")
        if not self._motion or not self.page.winfo_viewable():
            self._move(target)
            return
        self._clock.tween(self.page, "orbit-drawer", self._open_fraction, target,
                          duration=.22 if target else .15, frame=self._move,
                          easing=ease_out_cubic, restore=False)

    def open_for(self, app, slot):
        scope = choices(app, slot)
        if scope is None:
            app.display("当前线路无法直接换点，请检查策略组和节点锁定。", "#deab22")
            app.focus_route(slot, open_apps=False)
            return
        self.app = app
        self.scope = scope
        self._items = options(app, scope)
        self.heading.configure(text=app.home.surface.model.line(slot).name + " · 切换节点")
        self._cached_text[self.description] = "当前  " + _clean(scope.current or "未选节点")
        self.query.set("")
        self._slide(1.)
        # CardFrame derives from Canvas whose .lift() raises a *canvas item*.
        tk.Misc.tkraise(self)
        self.search.focus_set()

    def _focus_first(self, _):
        if self.listbox.rows:
            self.listbox.focus_set()
            self.listbox.choose(0)
        return "break"

    def _filter(self, *_):
        if not self.scope:
            return
        phrase = self.query.get().casefold().strip()
        matches = tuple(row for row in self._items if phrase in (row.key+" "+row.detail).casefold())
        self.listbox.show(matches, self.scope.current)
        inferred = any(row.detail.startswith("≈") for row in matches)
        tip = "   ·   ≈ 按名称推断地区" if inferred else ""
        self.count.configure(text=f"{len(matches)} 个候选"+tip)

    def _choice(self, name):
        scope = self.scope
        if scope is None:
            return
        current = scope.current == name
        if not scope.names:
            caption, note = "本组暂时没有可用候选", "可在「管理策略」调整地区或刷新订阅。"
        elif not name:
            caption, note = "选择一个节点", "单击预选，双击或确认后切换。"
        elif current:
            caption, note = _clean(name), "这是当前节点，无需重复切换。"
        else:
            caption, note = _clean(name), "只切换「" + _clean(scope.group) + "」，保留自动切换设置。"
        self._cached_text[self.focus_label] = caption
        self._cached_text[self.note] = note
        self._layout()
        self.confirm_btn.configure(state="normal" if name and not current else "disabled")

    def _manage(self):
        if self.scope:
            app, slot = self.app, self.scope.slot
            self.dismiss(immediate=True)
            app.focus_route(slot, open_apps=False)

    def _unmap(self, _):
        self.dismiss(immediate=True, focus=False)

    def dismiss(self, *, immediate=False, focus=True):
        if not self.scope and not self._open_fraction:
            return False
        self.app = self.scope = None
        self.confirm_btn.configure(state="disabled")
        if focus and self.page.winfo_viewable():
            self.page.surface.focus_set()
        if immediate:
            self._clock.cancel(self.page, "orbit-drawer")
            self._move(0.)
        else:
            self._slide(0.)
        return True

    def guard(self):
        """Invalidate an open list when a profile, source, pin or active exit changes."""
        if self.scope and self.scope != choices(self.app, self.scope.slot):
            app = self.app
            self.dismiss(immediate=True)
            app.display("线路或候选已变化，请按新列表重新选点。", "#deab22")

    def commit(self):
        app, scope, name = self.app, self.scope, self.listbox.selected
        commit_selection(app, scope, name, still_open=lambda: self.scope is scope,
                         dismiss=lambda: self.dismiss(immediate=True), invalidate=self.guard)
