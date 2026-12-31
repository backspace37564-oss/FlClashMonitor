"""Inline home page. The six service buttons only select a view in this widget."""

import time
import unicodedata

import surface_art as art
from monitor import ROUTE_ORDER
from service_evidence import Check
from overview_state import effective_launch, viewport_density
from orbit_home import OrbitHome
from page_deck import parked
from ui_kit import (
    SwitchFeedbackView,
    SwitchTarget,
    _SwitchLayer,
    FONT_FAMILY,
    MotionClock,
    ease_out_back_soft,
    ease_out_cubic,
    raised_colors,
    PaintSurface,
    ScrollArea,
    accent_for,
    draw_dot,
    draw_rounded_rect,

    mix_color,
    service_icon_ink,
    stroke_icon,
    system_animations_enabled,
)


FONT_BADGE = (FONT_FAMILY, 9, "bold")
PROFILE_PAGE_SIZE = 4


def _live_catalog(model, launch):
    # The core can be running while its first route snapshot is still pending.
    # Keep the local catalog visible through that transition.
    if model.independent and launch and launch.live and getattr(launch, "sources", 0):
        return launch
    return None


def _subscription_action(model, catalog):
    if len(model.profiles) > 1:
        return "subscriptions"
    # The toolbar owns desk-sources. Reusing it would replace its click rectangle.
    if catalog or (model.independent and model.connected and model.profiles):
        return "desk-profile"
    if model.connected and model.profiles and model.profiles[0].local:
        return "library"
    return ""


class HomePage(ScrollArea):
    def __init__(self, master, command, *, open_rescue=None):
        super().__init__(master)
        if open_rescue is None:
            open_rescue = getattr(getattr(command, "__self__", None), "open_rescue", None)
        self.surface = Dashboard(self.inner, command, self.canvas, open_rescue=open_rescue)
        self.picker = None
        self.surface.pack(fill="x")
        if hasattr(self.canvas, "bind"):
            self.canvas.bind("<Configure>", self.surface.viewport_changed, add="+")

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self.surface.apply_theme(palette)
        if self.picker:
            self.picker.apply_theme(palette)

    def set_animation_enabled(self, enabled):
        super().set_animation_enabled(enabled)
        self.surface.set_animation_enabled(enabled)
        if self.picker:
            self.picker.set_animation_enabled(enabled)

    def choose_node(self, app, slot):
        if self.picker is None:
            from orbit_picker import Picker
            self.picker = Picker(self)
            self.surface.picker = self.picker
            self.picker.apply_theme(self.surface._palette)
            self.picker.set_animation_enabled(self.surface._animate)
        self.picker.open_for(app, slot)

    def suspend(self):
        if self.picker:
            self.picker.dismiss(immediate=True, focus=False)
        self.surface._unmap(None)


class Dashboard(OrbitHome, PaintSurface):
    """A single, responsive, keyboard-operable drawing surface in logical pixels."""
    _web_visible = False

    # ScrollArea already throttles width changes. The content height is an
    # output of paint(), so its Configure must not trigger a second frame.
    _resize_delay = 0
    _stretch = True
    _density = 0
    _session_revision = None
    _switch_anchor = None
    _feedback_layer = None
    _hero_bounds = None
    picker = None

    def _size_key(self, width, height):
        return width

    def __init__(self, parent, command, viewport=None, *, open_rescue=None):
        super().__init__(parent, 660, takefocus=True)
        self.command = command
        self.open_rescue = open_rescue
        self.service_checks = {}
        self.remember = None
        self.view = viewport
        self.model = None
        self.launch = None
        self._density = 0
        self._session_revision = None
        self._switch_anchor = self._feedback_layer = self._hero_bounds = None
        self.route_first = False
        from traffic_panel import Reading
        self.traffic_mode = 'off'
        self.traffic = Reading()
        self._reading_layout = None
        self.slot = "claude"
        self.expanded = False
        self._profiles_open = False
        self._profile_page = 0
        self.tools = False
        self._pressed_view = None
        self._shown_actions = {}
        self._keyboard = False
        self._content_width = 0.
        self._sections = {}
        self._reveal = ""
        self._reveal_job = None
        self.hits = {}
        self.region_links = {}
        self.hover = self.pressed = self.focus_key = ""
        self._animation = None
        self._animate = system_animations_enabled()
        self._knob = self._track_mix = self._knob_stretch = 0.
        self._switch_position = self._tab_item = self._tab_target = None
        self._slide_job = self._slide_from = None
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", self._leave)
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", self._focus)
        self.bind("<FocusOut>", self._blur)
        self.bind("<Unmap>", self._unmap, add="+")
        for key in ("Left", "Right", "Up", "Down", "Tab", "Return", "space", "Escape"):
            self.bind("<" + key + ">", self._key)
        self.bind("<Shift-Tab>", self._key)

    def apply_theme(self, palette):
        self._reading_layout = None
        self._stop_arc()
        self._stop_slide()
        self._stop_switch()
        super().apply_theme(palette)
        self.configure(bg=palette["bg"])

    def set_animation_enabled(self, enabled):
        self._animate = bool(enabled)
        if self._feedback_layer:
            self._feedback_layer.set_animation_enabled(enabled)
        if not enabled:
            self._stop_arc()
            self._reading_layout = None
            self._stop_slide()
            self._stop_switch()

    def _stop_switch(self):
        if hasattr(self, "tk"):
            clock = MotionClock.for_widget(self)
            for channel in ("switch", "switch-track", "switch-stretch"):
                clock.cancel(self, channel)
        self._animation = None
        self._knob_stretch = 0.
        if self.model:
            self._track_mix = self._knob = float(not self.model.paused and self.model.switch_enabled)
            if hasattr(self, "tk") and self._switch_position:
                self._switch_frame()

    def _move_knob(self, origin):
        target = float(not self.model.paused and self.model.switch_enabled)
        self._knob = origin
        clock = MotionClock.for_widget(self)
        clock.tween(self, "switch-track", self._track_mix, target, duration=.18, frame=self._paint_track)
        self._animation = clock.tween(self, "switch", origin, target, duration=.24,
                                      easing=ease_out_back_soft, frame=self._paint_knob)

    def _paint_track(self, value):
        self._track_mix = value
        self._switch_frame()

    def _press_knob(self, pressed):
        if not hasattr(self, "tk") or not self._animate:
            return
        clock = MotionClock.for_widget(self)
        clock.tween(self, "switch-stretch", self._knob_stretch, 4. if pressed else 0.,
                    duration=.095 if pressed else .24, easing=ease_out_cubic if pressed else ease_out_back_soft,
                    frame=self._stretch_knob)

    def _stretch_knob(self, value):
        self._knob_stretch = 0. if MotionClock.for_widget(self).reduce_motion else max(0., value)
        self._switch_frame()

    def _paint_knob(self, value):
        self._knob = value
        if value == float(not self.model.paused and self.model.switch_enabled):
            self._animation = None
        self._switch_frame()

    def viewport_changed(self, event):
        if event.height <= 1:
            return
        density = viewport_density(event.height, self.scale)
        room = 2 if event.height/self.scale >= 796 else 1 if event.height/self.scale >= 720 else 0
        if density != self._density or self._room != room:
            self._room = room
            self._density = density
            self._schedule_paint()

    def _effective_launch(self):
        return effective_launch(self.model, self.launch)

    def set_session_revision(self, revision):
        if self._session_revision != revision:
            had_previous = self._session_revision is not None
            self._session_revision = revision
            self.bind_switch_target(None)
            if had_previous:
                self.launch = None
                self._invalidate_actions()
                self._schedule_paint()

    def _invalidate_actions(self):
        if self.picker:
            self.picker.dismiss(immediate=True, focus=False)
        if hasattr(self, "_shown_actions"):
            self._shown_actions.clear()
        if hasattr(self, "region_links"):
            self.region_links.clear()
        self._reading_layout = self._pressed_view = self._hero_bounds = None
        self.pressed = self.hover = ""
        self.bind_switch_target(None)

    def bind_switch_target(self, target):
        """Bind the selected route to an opaque target supplied by the controller."""
        anchor = None
        if target is not None and self.model:
            if type(target) is not SwitchTarget:
                raise TypeError("Expected SwitchTarget")
            if self.model.independent == (target.mode != "classic"):
                anchor = (self.slot, self.model.line(self.slot).group, target)
        if anchor != getattr(self, "_switch_anchor", None):
            layer = self._feedback_layer
            if layer and layer.view:
                layer.clear(layer.view.operation_id)
            self._switch_anchor = anchor

    def _matches_switch(self):
        return (self._switch_anchor and self.model and
                self._switch_anchor[:2] == (self.slot, self.model.line(self.slot).group) and
                self.model.independent == (self._switch_anchor[2].mode != "classic"))

    def set_switch_feedback(self, view):
        if (type(view) is not SwitchFeedbackView or not self._matches_switch()
                or self._switch_anchor[2] != view.target):
            return False
        if self._feedback_layer is None:
            self._feedback_layer = _SwitchLayer(self)
            self._feedback_layer.set_animation_enabled(self._animate)
        if not self._feedback_layer.accept(view):
            return False
        self._feedback_layer.place(self._hero_bounds, self._palette, self.scale, fresh=True)
        return True

    def clear_switch_feedback(self, operation_id):
        return bool(self._feedback_layer and self._feedback_layer.clear(operation_id))

    def set_launch(self, launch, *, revision=None):
        if revision is not None and revision != self._session_revision:
            return
        if launch is not None and self.model is not None and not self.model.independent:
            return
        if launch != self.launch:
            self.launch = launch
            self._schedule_paint()

    def present(self, model):
        if model == self.model:
            return
        old = self.model
        self.model = model
        if not model.independent:
            self.launch = None
        if old and old.independent != model.independent:
            self.launch = None
            self._invalidate_actions()
            self._stop_reveal()
            self._stop_slide()
            self.tools = self.expanded = self._profiles_open = False
        elif self._switch_anchor and not self._matches_switch():
            self.bind_switch_target(None)
        if len(model.profiles) < 2:
            self._profiles_open = False
        if not self._profiles_open or (old and old.profiles and old.profiles[0].name != model.profiles[0].name):
            self._profile_page = 0
        self._profile_page = min(self._profile_page, max(0, (len(model.profiles)-2)//PROFILE_PAGE_SIZE))
        if not old or model.paused != old.paused or model.switch_enabled != old.switch_enabled:
            origin = self._knob
            if old and self._animate and not self._web_visible and not parked(self) and self.winfo_viewable():
                self._move_knob(origin)
            else:
                self._stop_switch()
        self._schedule_paint()

    def _stop_reveal(self):
        if self._reveal_job is not None:
            self.after_cancel(self._reveal_job)
            self._reveal_job = None
        self._reveal = ""

    def _unmap(self, _):
        """Stop native dashboard activity on unmap or retained-page departure."""
        self._stop_arc()
        self._reading_layout = None
        self._stop_reveal()
        self._stop_slide()
        self._stop_switch()
        self.pressed = self.hover = self.focus_key = ""
        self._pressed_view = None
        self._hover_cursor(False)

    def destroy(self):
        self._stop_arc()
        self.bind_switch_target(None)
        self._stop_reveal()
        self._stop_slide()
        self._stop_switch()
        self.remember = self.command = self.view = self.open_rescue = None
        super().destroy()

    def _hit(self, event):
        x, y = event.x / self.scale, event.y / self.scale
        return next((k for k, (a, b, c, d) in self.hits.items() if a <= x < c and b <= y < d), "")

    def _state(self, key):
        return 2 if key == self.pressed else int(key == self.hover)

    def _highlight(self, key):
        if not key or key not in self.hits:
            return
        state = self._state(key)
        if not self.restyle(key, state):
            self._schedule_paint()
        if key == "pause" and self._switch_position:
            cx, cy, _ = self._switch_position
            self._switch_position = (cx, cy, bool(state))
            self._press_knob(state == 2)
            self._switch_frame()
            self.itemconfigure("switch-label", text=self._switch_labels[bool(state)])
        elif key in ("attention", "details"):
            rest = getattr(self, "_attention_tone", "warn") if key == "attention" else "muted"
            self.itemconfigure("hint-"+key, fill=self._palette["text" if state else rest])

    def _hover_cursor(self, active):
        # Even a no-op Canvas configure invalidates the entire dashboard.
        # On departure that repaint would delay the incoming page.
        cursor = "hand2" if active else ""
        if str(self.cget("cursor")) != cursor:
            self.configure(cursor=cursor)

    def _hover_over(self, key):
        if key != self.hover:
            previous, self.hover = self.hover, key
            self._hover_cursor(bool(key))
            self._highlight(previous)
            self._highlight(key)

    def _motion(self, event):
        self._hover_over(self._hit(event))
        if self.orbit and self._graph_hit:
            self._graph_motion(event)

    def _leave(self, _):
        self._hover_over("")
        if self._graph_cursor:
            self._graph_motion(None)

    def _action_identity(self, key):
        if not self.model:
            return None
        return (self.model.independent, getattr(self, "_session_revision", None),
                Dashboard._action_context(self, key))

    def _action_context(self, key):
        if key.startswith("hero/"):
            row = self.model.line(self.slot)
            return key, row, self.model.connected, self.model.measuring, self.model.offer_import
        if key.startswith("period/"):
            return key, self.traffic_mode
        if key == "rescue":
            return key
        if key.startswith('traffic-'):
            return key, self.traffic_mode, self.model.connected
        if key.startswith("desk-"):
            return key, effective_launch(self.model, getattr(self, "launch", None)), self.region_links.get(key)
        row = self.model.line(self.slot)
        if key == "applications":
            return key, self.model.connected, self.model.line("other").group
        if key == "attention":
            return key, self.slot, tuple(r.slot for r in self.model.issues)
        if key in ("service", "measure"):
            return key, self.slot, row.group, row.node, row.checkable, self.model.measuring
        if key == "entry":
            return key, self.slot, row.action, self.model.independent
        if key.startswith("pick/") or key in ("details", "pick-other"):
            return key
        if key in ("subscriptions", "profiles-back", "profiles-next"):
            return key, self._profiles_open, self._profile_page, self.model.profiles
        if key in ("pause", "configure"):
            return (key, self.model.paused, self.model.automatic, self.model.startup_groups, self.model.connected,
                    self.slot if key == "configure" else None)
        if key in ("quick", "connect"):
            return (key, self.model.quick)
        if key == "import-subscription":
            return (key, self.model.offer_import)
        return (key, self.slot, row.group, row.node, row.controls)

    def _press(self, event):
        if self.picker and self.picker.dismiss():
            self.pressed = ""
            self._pressed_view = None
            return
        self.pressed = self._hit(event)
        self._pressed_view = self._shown_actions.get(self.pressed)
        if self.pressed:
            self.focus_set()
            self._keyboard = False
            self.focus_key = ""
            self.delete("key-ring")
            self._highlight(self.pressed)

    def _release(self, event):
        initial, self.pressed = self.pressed, ""
        self._highlight(initial)
        if (initial and initial == self._hit(event)
                and self._pressed_view == self._action_identity(initial)):
            self.focus_key = initial
            self.activate(initial)
        self._pressed_view = None

    def _initial_focus(self):
        for key in ("pick/" + self.slot, "desk-connect", "desk-nodes", "desk-sources"):
            if key in self.hits:
                return key
        return next(iter(self.hits), "")

    def _focus(self, _):
        if not self.pressed and not self.focus_key:
            self._move_focus(self._initial_focus())

    def _blur(self, _):
        previous = self.pressed
        self.focus_key = self.pressed = ""
        self._pressed_view = None
        self._highlight(previous)
        self.delete("key-ring")

    def _show_range(self, top, bottom):
        if self.view is None:
            return
        position = self.view.canvasy(0) / self.scale
        height = self.view.winfo_height() / self.scale
        if height < 2 or (top >= position and bottom <= position+height):
            return
        # A tall panel must reveal its first interactive row, not the footer.
        y = top-9 if top < position or bottom-top+18 > height else bottom-height+9
        extent = max(1, int(self.cget("height")))
        self.view.yview_moveto(max(0., min(1., y*self.scale/extent)))

    def _move_focus(self, key):
        self.focus_key = key
        self._keyboard = True
        if key in self.hits:
            _, top, _, bottom = self.hits[key]
            self._show_range(top, bottom)
        self._draw_focus()

    def _draw_focus(self):
        self.delete("key-ring")
        if self._keyboard and self.focus_key in self.hits:
            a, b, c, d = self.hits[self.focus_key]
            self._box(max(1, a-1), b-1, min(self._content_width-1, c+1), d+1, 11, "",
                      self._palette["focus_ring"], tags="key-ring")

    def _key(self, event):
        key = event.keysym
        if not self.model:
            return
        if key in ("Left", "Right") and self.focus_key and self.focus_key not in self.hits:
            self._move_focus(self._initial_focus())
            return "break"
        focus = self.focus_key or ""
        tab_focus = (focus if focus.startswith("pick/") and focus in self.hits
                     else ("pick/" + self.slot if not focus and "pick/" + self.slot in self.hits else ""))
        if key in ("Left", "Right") and not tab_focus:
            key = "Up" if key == "Left" else "Down"
        if key in ("Left", "Right"):
            tabs = ["pick/" + slot for slot in ROUTE_ORDER if "pick/" + slot in self.hits]
            index = (tabs.index(tab_focus) + (1 if key == "Right" else -1)) % len(tabs)
            self.activate(tabs[index])
            self._move_focus(tabs[index])
        elif key in ("Down", "Up", "Tab", "ISO_Left_Tab"):
            keys = tuple(self.hits)
            if not keys:
                return
            reverse = key in ("Up", "ISO_Left_Tab") or (key == "Tab" and event.state & 1)
            pos = keys.index(self.focus_key) if self.focus_key in keys else (-1 if not reverse else len(keys))
            nxt = pos + (-1 if reverse else 1)
            if not 0 <= nxt < len(keys) and key in ("Tab", "ISO_Left_Tab"):
                return
            self._move_focus(keys[nxt % len(keys)])
        elif key == "Escape":
            if not self.dismiss_details():
                return
        elif self.focus_key in self.hits:
            key = self.focus_key
            if event.state & 12:
                return "break"
            if self.view is not None and self.view.winfo_ismapped():
                _, top, _, bottom = self.hits[key]
                y = self.view.canvasy(0) / self.scale
                height = self.view.winfo_height() / self.scale
                if not y <= (top + bottom) / 2 < y + height:
                    self._move_focus(key)
                    return "break"
            self._move_focus(key)
            if self._shown_actions.get(key) == self._action_identity(key):
                self.activate(key)
        return "break"

    def dismiss_details(self):
        if self.picker and self.picker.dismiss():
            return True
        if not (self._profiles_open or self.expanded or self.tools or self._reveal):
            return False
        self._stop_reveal()
        if self._profiles_open:
            self._profiles_open = False
            self._profile_page = 0
            self._move_focus("subscriptions")
        else:
            self.expanded = self.tools = False
            self._move_focus(self._initial_focus())
        self._schedule_paint()
        return True

    def activate(self, key):
        if not self.model:
            return
        from_hero = key.startswith("hero/")
        if from_hero:
            if key not in self.hits:
                return
            key = key.partition("/")[2]
            if key == "mode":
                key = "controls"
        if key.startswith("period/"):
            from orbit_chart import PERIODS
            selected = next((n for n in PERIODS if key == f"period/{n}"), None)
            if selected and self.traffic_mode == "graph" and self._graph_seconds != selected:
                self._graph_seconds = selected
                self._schedule_paint()
            return
        if key.startswith("desk-") and (not self._effective_launch() or (self.hits and key not in self.hits)):
            return
        if key == "rescue":
            if self.open_rescue:
                self.open_rescue()
            elif self.command:
                self.command(key, self.slot)
            return
        previous = self.slot
        if key.startswith("pick/"):
            slot = key.partition("/")[2]
            if slot in ROUTE_ORDER:
                self.slot = slot
        elif key == "attention":
            issues = [r.slot for r in self.model.issues]
            if issues:
                self.slot = issues[(issues.index(self.slot) + 1) % len(issues)] if self.slot in issues else issues[0]
        elif key == "subscriptions":
            if len(self.model.profiles) < 2:
                return
            self._profiles_open = not self._profiles_open
            self._profile_page = 0
            self._reveal = key if self._profiles_open else ""
            if self._profiles_open and self.command:
                self.command(key, self.slot)
        elif key in ("profiles-back", "profiles-next"):
            if self._profiles_open:
                last = (len(self.model.profiles)-2)//PROFILE_PAGE_SIZE
                self._profile_page = max(0, min(last, self._profile_page + (1 if key == "profiles-next" else -1)))
                self._reveal = "subscriptions"
        elif key == "details":
            self.expanded = not self.expanded
            self._reveal = "details" if self.expanded else ""
        elif key in ("controls", "configure"):
            controls = self.model.line(self.slot).controls
            if key == "configure" and not (controls and controls.automatic):
                if self.command:
                    self.command("group-settings", self.slot)
            elif controls:
                at_top = self.orbit and (from_hero or key == "configure")
                self.tools = key == "configure" or not self.tools or self._tools_at_top != at_top
                self._tools_at_top = at_top
                self._reveal = "controls" if self.tools else ""
        elif key == "pick-other":
            self.slot = "other"
        elif key == "applications":
            if self.model.connected and self.command:
                self.command("manage", "other")
        elif key == "desk-profile":
            if self.command:
                self.command("desk-sources", self.slot)
        elif key == "entry":
            if self.command and self.model.line(self.slot).action == "entry":
                self.command("desk-sources", self.slot)
        elif key != "explain" and self.command:
            self.command(key, self.slot)
        if previous != self.slot:
            self.bind_switch_target(None)
            if getattr(self, 'remember', None):
                self.remember(self.slot)
            self._stop_reveal()
            self.tools = False
            self._stop_slide()
            if self._animate and not self._web_visible and not parked(self) and self.winfo_ismapped() and self._tab_item:
                coords = self.coords(self._tab_item)
                if coords:
                    self._slide_from = time.monotonic(), coords[0]
        if key == "explain" or (key == "attention" and self.model.issues):
            self._reveal = "route"
            if self._keyboard:
                self.focus_key = "details"
        self._schedule_paint()

    def _box(self, a, b, c, d, r, bg, border="", *, tags=()):
        s = self.scale
        draw_rounded_rect(self, a*s, b*s, c*s, d*s, r*s, fill=bg, outline=border, width=1,
                          tags=tags, stretch=True)

    def _text(self, x, y, text, width, size=10, color="text", bold=False, anchor="w", tail=False, *, tags=()):
        font = (FONT_FAMILY, size, "bold" if bold else "normal")
        # Controller-provided names may contain line separators.
        text = " ".join(str(text).split())
        # YaHei does not cover flag pairs and supplementary emoji. Draw the
        # meaningful name here, keep the unmodified controller key for actions.
        plain = "".join(c for c in text if not 0x1F000 <= ord(c) <= 0x1FAFF
                        and c not in ("\ufe0f", "\u200d") and unicodedata.category(c) != "Cc").strip()
        text = plain or text
        ink = self._palette.get(color, color)
        s = self.scale
        return self.label(round(x*s), round(y*s), text, max(0, round(width*s)-3),
                          font, ink, anchor=anchor, tail=tail, tags=tags) / s

    def _dot(self, x, y, r, color):
        s = self.scale
        draw_dot(self, x*s, y*s, r*s, color)

    def _icon(self, name, x, y, edge, color):
        stroke_icon(self, name, x*self.scale, y*self.scale, edge*self.scale, color)

    def _rule(self, x, y, end, color=None):
        self.create_line(round(x*self.scale), round(y*self.scale), round(end*self.scale), round(y*self.scale),
                         fill=color or self._palette["border"])

    def _hot(self, key, a, b, c, d):
        self.hits[key] = (a, b, c, d)
        return key in (self.hover, self.pressed)

    def _face(self, key, x, y, right, bottom, radius, normal, hover, outline=""):
        self._hot(key, x, y, right, bottom)
        s = self.scale
        self.face(key, (x*s, y*s, right*s, bottom*s), radius*s,
                  (normal, hover, self._palette["primary_pressed"] if normal == self._palette["primary"]
                   else mix_color(hover, self._palette["text"], .04)),
                  outlines=(outline,), state=self._state(key))

    def _button(self, key, x, y, width, label, *, dark=False):
        p = self._palette
        self._face(key, x, y-17, x+width, y+17, 12, p["primary" if dark else "card_alt"],
                   p["primary_hover" if dark else "card_hover"])
        self._text(x+width/2, y, label, width-8, 9, "primary_fg" if dark else "text", True, "center")

    def _switch_frame(self):
        if self._switch_position is None:
            return
        cx, cy, hot = self._switch_position
        p, s = self._palette, self.scale
        tint = getattr(self, "_track_mix", self._knob)
        color = mix_color(p["switch_off"], p["switch_on"], tint)
        if hot:
            color = mix_color(color, p["text"], .075)
        track, thumb, mark = self._switch_parts
        w, h = round(70*s), round(38*s)
        left, top = round(cx*s-w/2), round(cy*s-h/2)
        track = self.surface(track, (left, top, left+w, top+h), h//2, color,
                             slot="switch-track", live=0 < tint < 1)
        stretch = round(getattr(self, "_knob_stretch", 0.)*s)
        diameter = round(32*s)
        x = (cx-16+32*self._knob)*s + stretch*(.5-self._knob)
        l, t = round(x-(diameter+stretch)/2), round(cy*s-diameter/2)
        thumb = self.surface(thumb, (l, t, l+diameter+stretch, t+diameter),
                             diameter//2, p["switch_thumb"], slot="switch-thumb", live=bool(stretch))
        ink = p["success" if self._knob >= .5 else "muted"]
        mark = stroke_icon(self, "automatic" if self._knob >= .5 else "paused",
                           x-8*s, (cy-8)*s, 16*s, ink, item=mark)
        self._switch_parts = (track, thumb, mark)

    def _prepare_switch(self):
        if hasattr(self, "tk"):
            self.prepare_live("switch-track", 70*self.scale, 38*self.scale)
            self.prepare_live("switch-thumb", round(32*self.scale)+round(4*self.scale), 32*self.scale)
            for icon, tone in (("automatic", "success"), ("paused", "muted")):
                self._art.get(self, art.icon, (icon, round(16*self.scale), self._palette[tone]))
        self._switch_frame()

    def _power(self, w, compact):
        p, d = self._palette, self.model
        cx = w - (71 if compact else 97)
        self._switch_position = None
        self._switch_parts = (None, None, None)
        if not d.connected:
            self._button("connect", cx-49, 58 if d.offer_import else 78, 98, d.quick, dark=True)
            if d.offer_import:
                self._button("import-subscription", cx-49, 102, 98, "导入订阅")
            return
        configure = not d.switch_enabled and not d.paused
        half = 54 if compact else 69
        key = "configure" if configure else "pause"
        hot = bool(self._state(key))
        trim = getattr(self, "_hero_trim", 0)
        self._face(key, cx-half, 20, cx+half, 146-trim, 23, p["glass"], p["card"], p["rim"])
        self._text(cx, 45-trim*.4, "自动切换总开关", 2*half-8, 9 if compact else 10, "text", True, "center")
        if configure:
            # No enabled group: show a setup action, never a fake toggle.
            controls = d.line(self.slot).controls
            action = "设置本组" if controls and controls.automatic else "设置分流"
            self._text(cx, 77-trim*.65, "各组均未开启", 2*half-8, 9, "muted", anchor="center")
            self._box(cx-41, 99-trim, cx+41, 131-trim, 10, p["primary_container"])
            self._text(cx, 115-trim, action, 78, 9, "on_primary_container", True, "center")
            return
        self._switch_position = (cx, 83-trim*.65, hot)
        Dashboard._prepare_switch(self)
        state = ("本次已暂停" if d.temporary else "已暂停") if d.paused else (
            f"日常开 {d.automatic} 组" if d.automatic else "仅启动时选点")
        self._switch_labels = (state, "恢复各组" if d.paused else "暂停各组")
        self._text(cx, 122-trim, self._switch_labels[hot], 2*half-8, 9, "muted", anchor="center", tags="switch-label")

    def _chips(self, x, y, end, row):
        p = self._palette
        options = []
        if row.node:
            options.append((row.node, "text", True))
        if row.metric:
            options.append((row.metric, row.tone, False))
        if not options:
            options.append((row.rule, "muted", False))
        widths = []
        for title, tone, _ in options:
            mark = 13 if tone not in ("muted", "text") else 0
            widths.append(max(52, self.measure(title, (FONT_FAMILY, 9, "bold")) / self.scale+26+mark))
        for idx, (title, tone, tail) in enumerate(options):
            limit = end-x-sum(min(111, v)+8 for v in widths[idx+1:])
            if limit < 54:
                continue
            has_dot = tone not in ("muted", "text")
            mark = 13 if has_dot else 0
            width = min(limit, widths[idx])
            self._box(x, y-15, x+width, y+15, 15, p["glass"], p["border"])
            if has_dot:
                self._dot(x+13, y, 3.5, p[tone])
            self._text(x+(width+mark)/2, y, title, width-14-mark, 9, tone, True, "center", tail)
            x += width+8

    def _stop_slide(self):
        if self._slide_job is not None:
            MotionClock.for_widget(self).cancel(self, "service-slide")
            self._slide_job = None
        self._slide_from = None

    def _step_slide(self):
        if not self._tab_item or not self._slide_from:
            return
        left, top = self._tab_target
        if not self._animate or parked(self) or not self.winfo_ismapped():
            self._stop_slide()
            self.coords(self._tab_item, left, top)
            return
        start, origin = self._slide_from
        elapsed = time.monotonic() - start
        remaining = max(0., .240 - elapsed)
        if remaining <= 0.:
            self._stop_slide()
            self.coords(self._tab_item, left, top)
            return
        self.coords(self._tab_item, round(origin), top)
        self._slide_job = MotionClock.for_widget(self).tween(
            self, "service-slide", origin, left, duration=remaining, easing=ease_out_back_soft,
            frame=self._slide_frame)

    def _slide_frame(self, x):
        left, top = self._tab_target
        if x == left:
            self._slide_job = self._slide_from = None
        elif self._slide_from:
            self._slide_from = (self._slide_from[0], x)
        if self._tab_item:
            self.coords(self._tab_item, round(x), top)

    def _service_strip(self, w, pad, top, cols):
        p, d, s = self._palette, self.model, self.scale
        space = (w-2*pad+6)/cols
        width = space-6
        tabs = []
        for idx, item in enumerate(d.lines):
            x, y = pad+idx % cols*space, top+46*(idx // cols)
            key = "pick/" + item.slot
            if item.slot == self.slot:
                self._hot(key, x, y-19, x+width, y+19)
            else:
                self._face(key, x, y-19, x+width, y+19, 13, p["card"], p["card_hover"])
            tabs.append((item, x, y))
        current_x, current_y = next((x, y) for item, x, y in tabs if item.slot == self.slot)
        target = round(current_x*s), round((current_y-19)*s)
        if self._tab_target and self._tab_target[1] != target[1]:
            self._stop_slide()
        self._tab_target = target
        self._tab_item = self.stamp(*target, art.raised_pill, max(1, round(width*s)), round(38*s),
                                    round(13*s), *raised_colors(p))
        if self._slide_from:
            self._step_slide()
        for item, x, y in tabs:
            current = item.slot == self.slot
            font_width = self.measure(item.name, (FONT_FAMILY, 9, "bold")) / s
            icon = width >= font_width+45
            room = font_width + (24 if icon else 0) + 14
            offset = max(4, (width-room)/2)
            if icon:
                self._icon(item.slot, x+offset, y-9, 18, service_icon_ink(item.slot, p))
            xtext = x+offset+(23 if icon else 0)
            self._text(xtext, y, item.name, x+width-xtext-14, 9,
                       "on_primary_container" if current else "text", current)
            self._dot(x+min(width-8, xtext-x+font_width+10), y, 3.2,
                      p["border_strong" if item.tone == "muted" else item.tone])

    def _hero(self, w, pad, row):
        p, d, s = self._palette, self.model, self.scale
        self._attention_tone = "warn"
        small, tiny = w < 555, w < 396
        cols = 3 if w < 636 else 6
        extra = 36 if tiny and d.connected else 0
        count = len(d.issues)
        # On narrow windows the alert link gets its own row below the heading.
        compact_alert = d.connected and count and w < 555
        notice = row.alternate or row.shared
        hint_height = (32 + 30 * bool(compact_alert) + 23 * bool(notice)) if d.connected else 0
        trim = self._hero_trim = (0, 8, 16, 22)[self._density]
        bottom = 221 - trim + (46 if cols == 3 else 0) + extra + hint_height
        self._box(1, 3, w-1, bottom+2, 22, p["shade"])
        self._box(1, 1, w-1, bottom, 22, p["card"], p["border_subtle"])
        end = w - (136 if small else 181)
        globe = 0
        if _live_catalog(d, self._effective_launch()):
            from landing import draw_globe, globe_size
            globe = globe_size(w, live=True) if self._density < 2 else 0
            if globe:
                # The smaller globe starts below the alert row, beside the title.
                draw_globe(self, end-globe, 153-globe, globe)
        if not globe:
            # Only reflow breakpoints change the illustration, never every pixel.
            band = next(size for limit, size in ((396, 222), (490, 294), (555, 356), (636, 404),
                                                (720, 474), (850, 538), (1050, 700), (1400, 804),
                                                (float("inf"), 996)) if w < limit)
            art_width = max(1, round(min(band, w-2-22)*s))
            self.stamp(round((w-1)*s)-art_width, s, art.header, art_width, round((162+extra-trim)*s),
                       round(22*s), p["name"] == "dark", p["silk"], static=True)
        link = p["success" if d.connected else ("danger" if row.tone == "danger" else "muted")]
        pill = min(end-pad-91, 112 if d.connected else max(78, min(135, self.measure(d.connection, FONT_BADGE)/s+37)))
        self._box(pad, 20, pad+pill, 46, 13, mix_color(p["card"], link, .11))
        self._dot(pad+15, 33, 3.5, link)
        connection = "已连接" if d.connected and pill < 106 else d.connection
        self._text(pad+26, 33, connection, pill-30, 9, link, True)
        self._button("rescue", pad+pill+8, 33, min(102, end-pad-pill-8), "网络急救")
        left = pad+pill+122
        if d.connected:
            if compact_alert:
                left, end_alert = pad, w-pad
            else:
                end_alert = end
            if count:
                room = min(192 if compact_alert else 124, end_alert-left)
                severe = sum(item.tone == "danger" for item in d.issues)
                summary = f"{count} 项提示 ›" if room >= 74 else f"{count} 项 ›"
                if severe:
                    summary = (f"{severe} 异常 {count-severe} 提示 ›" if severe < count and room >= 112
                               else f"{severe} 异常 ›")
                cy = 201 - trim + extra + 23 * bool(notice) if compact_alert else 33
                hot = self._hot("attention", left, cy-15, left+room, cy+15)
                self._text(left+2, cy, summary, room-2, 9, "text" if hot else "danger" if severe else "warn", True,
                           tags="hint-attention")
        self._power(w, small)
        end -= globe
        size = 25 if w >= 720 else (21 if w >= 490 else 17)
        heading = pad
        accent = accent_for(row.slot, p)
        if d.connected and w >= 640:
            self._box(pad, 62-trim*.35, pad+42, 104-trim*.35, 14, mix_color(p["card"], accent, .11))
            self._icon(row.slot, pad+7, 69-trim*.35, 28, service_icon_ink(row.slot, p))
            heading += 55
        while self.measure(row.title, (FONT_FAMILY, size, "bold")) / s > end-heading-4 and size > 14:
            size -= 1
        if tiny and d.connected and len(row.title) > 7:
            self._text(pad, 79-trim*.35, row.name, end-pad, 13, "muted", True)
            self._text(pad, 116-trim*.55, row.status, end-pad, 16, "text", True)
        else:
            self._text(heading, 96 if tiny and d.connected else 82-trim*.35, row.title, end-heading, size, "text", True)
        if d.connected:
            self._chips(pad, 133+extra-trim*.85, w-pad if tiny else end, row)
            y = 169 - trim + extra
            hot = self._hot("explain", pad, y-16, w-pad, y+16)
            self._text(pad, y, row.reason, w-2*pad-74, 9 if w < 490 else 10, "text")
            self._text(w-pad, y, "查看操作 ›", 72, 9, "text" if hot else "on_primary_container", True, "e")
            if notice:
                self._text(pad, y+24, notice, w-2*pad, 9, "on_primary_container" if row.alternate else "warn", True)
        else:
            hint = ("无需 FlClash，可导入订阅" if d.offer_import else
                    "检查本机代理" if d.independent else "检查 FlClash 连接")
            self._text(pad, 126-trim, hint, end-pad, 10, "muted")
        self._service_strip(w, pad, 189+extra-trim+hint_height, cols)
        return bottom

    def _value(self, x, y, value, room, tone="text", size=16):
        # Dates and numbers shrink before elision, including at fractional DPI.
        while self.measure(value, (FONT_FAMILY, size, "bold")) / self.scale > room-5 and size > 10:
            size -= 1
        self._text(x, y, value, room, size, tone, True)

    def _subscription_card(self, width, y, catalog=None):
        p, d, s = self._palette, self.model, self.scale
        pad = 20 if width >= 420 else 14
        edge = width-pad
        accent = accent_for("google", p)
        current = d.profiles[0] if d.profiles else None
        action = _subscription_action(d, catalog)
        self._box(1, y+2, width-1, y+116, 19, p["shade"])
        if action:
            self._face(action, 1, y, width-1, y+114, 19, p["card"], p["card_hover"])
        else:
            self._box(1, y, width-1, y+114, 19, p["card"])
        if action == "subscriptions":
            count = f"已载入 {len(d.profiles)} 份" if d.truncated else f"全部 {len(d.profiles)} 份"
            text = "收起" if self._profiles_open else count
            self._text(edge-20, y+24, text, 92, 9, "on_primary_container", True, "e")
            self._icon("up" if self._profiles_open else "down", edge-15, y+16, 16, p["on_primary_container"])
        elif action:
            title = "管理订阅" if action == "desk-profile" else "查看节点"
            self._text(edge-18, y+24, title, 68, 9, "on_primary_container", True, "e")
            self._icon("next", edge-15, y+16, 15, p["on_primary_container"])
        tail = 98 if action == "subscriptions" else 84 if action else 0
        if catalog:
            icon, label = "sources", ("节点来源" if catalog.has_local_sources else "订阅与用量")
        elif current and current.local:
            icon, label = "library", "本地配置"
        else:
            icon, label = "calendar", "代理订阅"
        self._icon(icon, pad, y+15, 18, p["chart"] if catalog else accent)
        missing = not current and d.expiry[0] == d.usage[0] == "未提供"
        if catalog and (missing or (catalog.has_local_sources and current and current.local)):
            # Use the same saved information as the offline card while loading.
            self._text(pad+25, y+24, label+" · 本机记录", edge-pad-25-tail, 10, "text", True)
            self._text(pad, y+59, catalog.name, edge-pad, 15, "text", True)
            note = " · ".join(filter(None, (catalog.usage, catalog.expires)))
            self._text(pad, y+89, note, edge-pad, 9, "muted")
            return
        if current:
            label = current.name if current.name.startswith(label) else label + " · " + current.name
        elif d.connected and missing:
            label += " · 暂未读取，自动重试"
        self._text(pad+25, y+24, label, edge-pad-25-tail, 10, "text", True, tail=True)

        split = width*.49
        room = split-pad-9
        left, right = d.expiry, d.usage
        if not d.connected:
            left, right = ("—", "连接后读取日期", "muted"), ("—", "连接后读取用量", "muted")
        elif missing:
            left, right = ("—", "订阅日期", "muted"), ("—", "已用流量", "muted")
        else:
            if left[0] == "未提供":
                left = ("不适用" if current and current.local else "未提供", "订阅日期", "muted")
            else:
                remaining, deadline, tone = left
                date, _, hour = deadline.partition(" ")
                span = "剩 " + remaining if remaining.endswith("天") and remaining[0].isdigit() else remaining
                info = f"{hour} · {span}"
                if self.measure(info, (FONT_FAMILY, 9)) / s > room-4:
                    info = hour
                left = (date, info, tone)
            if right[0] == "未提供":
                right = ("不适用" if current and current.local else "未提供", "已用流量", "muted")
        if d.connected and current and current.local and left[0] == right[0] == "不适用":
            if catalog:
                # The adjacent distribution already shows selected / total.
                left = ("本地文件", "订阅来源", "text")
                regions = sum(name != "其他" for name, _ in catalog.regions)
            else:
                count, regions = d.local_inventory
                left = (str(count) if count else "—", "策略组内节点", "text")
            right = (str(regions) if regions else "—", "识别到的地区", "text")
            self.create_line(round(split*s), round((y+47)*s), round(split*s), round((y+95)*s), fill=p["border"])
            self._value(pad, y+59, left[0], room, "text")
            self._text(pad, y+89, left[1], room, 9, "muted")
            self._value(split+pad, y+59, right[0], edge-split-pad, "text")
            self._text(split+pad, y+89, right[1], edge-split-pad, 9, "muted")
            return
        self._value(pad, y+59, left[0], room, left[2])
        self._text(pad, y+89, left[1], room, 9, "muted")

        self.create_line(round(split*s), round((y+47)*s), round(split*s), round((y+95)*s), fill=p["border"])
        x = split + pad
        room = edge-x
        value, detail, tone = right
        if d.connected and value not in ("—", "不适用", "未提供"):
            detail = "已用 · " + detail
        ring = d.connected and d.fraction is not None and room >= 212
        if d.connected and d.fraction is not None:
            percent = f"{d.fraction*100:.1f}".removesuffix(".0")+"%"
            if 0 < d.fraction < .01:
                percent = "不足 1%"
            elif d.fraction < 1 and percent == "100%":
                percent = ">99.9%"
            color = p[tone] if tone in ("warn", "danger") else accent
            if ring:
                cx = edge-29
                self.stamp((cx-29)*s, (y+42)*s, art.usage_ring, round(58*s),
                           round(d.fraction*1000), p["card_alt"], color)
                self._text(cx, y+71, percent, 51, 8 if len(percent) > 4 else 9, tone, True, "center")
                room -= 68
            else:
                if self.measure(detail+" · "+percent, (FONT_FAMILY, 9)) / s < room-4:
                    detail += " · " + percent
                self._box(x, y+98, edge, y+102, 2, p["border"])
                if d.fraction:
                    self._box(x, y+98, x+max(2, room*d.fraction), y+102, 2, color)
        self._value(x, y+59, value, room, tone)
        self._text(x, y+(84 if d.fraction is not None and not ring else 89), detail, room, 9, "muted")

    def _other_card(self, x, y, edge, compact):
        p, other = self._palette, self.model.line("other")
        pad = 20 if edge-x >= 230 else 14
        left, right = x+pad, edge-pad
        bottom = y+(64 if compact else 114)
        self._box(x+1, y+2, edge-1, bottom+2, 19, p["shade"])
        self._face("pick-other", x+1, y, edge-1, bottom, 19, p["card"], p["card_hover"])
        color = p[other.tone if other.tone != "muted" else "subtle"]
        linked = self.model.connected
        self._dot(left+4, y+(20 if compact else 24), 3.5, color)
        self._text(left+14, y+(20 if compact else 24), "其他流量", 78, 10, "muted", True)
        if compact:
            end = right-99 if linked else right-18
            self._text(left, y+44, other.node or other.status, end-left, 11, "text", True, tail=True)
            if linked:
                self._hot("pick-other", x+1, y, right-94, bottom)
                self._button("applications", right-90, y+32, 90, "应用分流 ›")
            else:
                self._text(right, y+32, "›", 18, 14, "muted", anchor="e")
        else:
            self._text(right, y+24, "›", 18, 14, "muted", anchor="e")
            self._text(left, y+53, other.node or other.status, right-left, 14, "text", True, tail=True)
            if linked:
                self._hot("pick-other", x+1, y, edge-1, y+72)
                self._button("applications", left, y+89, right-left, "应用分流 ›")
            else:
                self._text(left, y+89, other.group or "查看线路", right-left, 9, "muted", tail=True)
        return bottom

    def _profile_rows(self, w, y):
        # Paging bounds the number of canvas primitives even with many profiles.
        # There is intentionally no per-row action that could switch the profile.
        p, d = self._palette, self.model
        pad = 20 if w >= 420 else 14
        right = w-pad
        compact = w < 605
        step = 62 if compact else 46
        start = self._profile_page * PROFILE_PAGE_SIZE
        others = d.profiles[1:]
        page = others[start:start+PROFILE_PAGE_SIZE]
        pages = (len(others)+PROFILE_PAGE_SIZE-1)//PROFILE_PAGE_SIZE
        bottom = y + 48 + len(page)*step + (46 if pages > 1 else 0)
        self._box(1, y+2, w-1, bottom+2, 19, p["shade"])
        self._box(1, y, w-1, bottom, 19, p["card"])
        room = w-2*pad
        deadline_x = pad+room*.35
        label = ("部分来源" if d.truncated else "其他来源") if any(item.local for item in page) else (
            "部分代理订阅" if d.truncated else "其他代理订阅")
        self._text(pad, y+22, label, room-112 if compact else deadline_x-pad-8, 9, "muted", True)
        if compact:
            self._text(right, y+22, "订阅日期", 112, 9, "muted", True, "e")
        else:
            self._text(deadline_x, y+22, "订阅日期", 160, 9, "muted", True)
            self._text(right, y+22, "已用 / 总量", 180, 9, "muted", True, "e")
        for i, item in enumerate(page):
            top = y+40+step*i
            self._rule(pad, top, right)
            date = item.deadline or ("本地来源" if item.local else "未提供日期")
            if compact:
                self._text(pad, top+19, item.name, room-144, 10, "text", True, tail=True)
                self._text(right, top+19, date, 140, 10, item.tone, anchor="e")
                self._text(pad, top+43, item.usage if item.usage != "未提供" else "未提供用量",
                           room-86 if item.deadline else room, 9, item.usage_tone, tail=True)
                if item.deadline:
                    self._text(right, top+43, item.remaining, 82, 9, item.tone, anchor="e")
            else:
                self._text(pad, top+23, item.name, deadline_x-pad-10, 10, "text", True, tail=True)
                if item.deadline and item.remaining == "时间已过":
                    date += " · 时间已过"
                self._text(deadline_x, top+23, date, 194, 10, item.tone)
                self._text(right, top+23, item.usage, right-deadline_x-198, 10, item.usage_tone, anchor="e")
        if pages > 1:
            if start:
                self._button("profiles-back", pad, bottom-27, 74, "上一页")
            if self._profile_page+1 < pages:
                self._button("profiles-next", right-74, bottom-27, 74, "下一页")
            caption = f"{self._profile_page+1} / {pages}" + (" · 部分" if d.truncated else "")
            self._text(w/2, bottom-27, caption, room-158, 9, "muted", anchor="center")
        return bottom

    def _metrics(self, w, pad, y):
        compact = w < 590
        width = w if compact else (2*w-13)/3
        catalog = _live_catalog(self.model, self._effective_launch())
        self._subscription_card(width, y, catalog)
        bottom = y+114
        if not compact:
            self._other_card(width+13, y, w, False)
        if self._profiles_open and len(self.model.profiles) > 1:
            bottom = self._profile_rows(w, bottom+9)
            self._sections["subscriptions"] = (y, bottom)
        if compact:
            bottom = self._other_card(0, bottom+12, w, True)
        if catalog:
            from landing import distribution
            bottom = distribution(self, w, pad, bottom+12, catalog)
        return bottom

    def _path(self, w, pad, y, row):
        p = self._palette
        if not self.model.connected or not row.group:
            self._text(pad, y, "尚未取得有效的分流路径", w-2*pad, 10, "muted")
            return
        items = (("本机", "screen"), (row.group, "routes"), (row.node or "待确认", "terminal"),
                 (row.name, row.slot))
        if row.group == "DIRECT" or row.node == row.group or w < 430:
            items = (items[0], (row.node or row.group, "terminal"), items[-1])
        show = w >= 640
        inset = 14 if show else 0
        icon_space = 23 if show else 0
        span = w-2*(pad+inset)
        desired = [self.measure(t, FONT_BADGE)/self.scale+8+icon_space for t, _ in items]
        count = len(items)-1
        max_label = max(44, (span-count*23-desired[0]-desired[-1])/(count-1))
        widths = [min(length, max_label) if 0<i<count else length for i, length in enumerate(desired)]
        gap = max(18, (span-sum(widths))/count)
        left = pad+inset
        if show:
            self._box(pad, y-20, w-pad, y+20, 13, p["card_alt"])
        for idx, (pair, width) in enumerate(zip(items, widths, strict=True)):
            text, glyph = pair
            if idx:
                if gap > 29:
                    self._rule(left+1, y, left+gap-18, p["border_strong"])
                self._icon("next", left+gap-19, y-7, 14, p["subtle"])
                left += gap
            if show:
                color = accent_for(row.slot, p) if idx == count else p["muted"]
                self._icon(glyph, left, y-8.5, 17, color)
            self._text(left+icon_space, y, text, width-icon_space, 9,
                       "muted" if not idx else "text", idx == count, tail=True)
            left += width

    def _controls(self, w, pad, y, row):
        p, d, controls = self._palette, self.model, row.controls
        if not controls:
            return
        narrow = w < 550
        self._box(pad, y, w-pad, y+(129 if narrow else 92), 12, p["card_alt"])
        start = pad+10
        end = w-pad-10
        items = [("manual", "手动"), ("monitor", "仅测速")]
        if controls.automatic:
            items.append(("auto", "自动切换"))
        available = end-start-(0 if narrow else 124)
        cell = min(108, (available+5)/len(items))
        for i, (mode, label) in enumerate(items):
            x = start+i*cell
            selected = controls.mode == mode
            self._face("mode/"+mode, x, y+10, x+cell-5, y+44, 9,
                       p["primary_container"] if selected else p["card"],
                       p["primary_container"] if selected else p["card_hover"])
            self._text(x+(cell-5)/2, y+27, label, cell-10, 9,
                       "on_primary_container" if selected else "text", True, "center")
        if controls.locked or controls.can_lock:
            self._button("lock", start if narrow else end-99, y+(68 if narrow else 27),
                         99, "解锁节点" if controls.locked else "锁定节点", dark=controls.locked)
        if controls.locked:
            note = "节点已锁定，启动时也不换点。"
        elif d.paused:
            note = "总开关已暂停，启动时也不换点。"
        elif controls.mode == "auto":
            note = "启动按已选地区选点，平时按策略自动切换。" if controls.startup else "本组定时测速，按所选地区和策略换点。"
        elif controls.startup:
            note = "启动时回到所选地区，平时" + ("仅测速。" if controls.mode == "monitor" else "手动换点。")
        elif controls.mode == "monitor":
            note = "本组只定时测速，不自动换点。"
        else:
            note = "本组不定时测速，也不自动换点。"
        self._text(start+2, y+(105 if narrow else 66), note, end-start-2, 9, "muted")

    def _detail(self, w, pad, y, row):
        p, d = self._palette, self.model
        narrow = w < 608
        manage = {"domestic": "查看测速项", "other": "应用分流"}.get(row.slot, "管理线路")
        actions = [("manage", manage),
                   ("observe", "查看趋势")]
        if row.action in ("settings", "group-settings"):
            actions[0] = (row.action, "检查分流" if row.action == "group-settings" else "检查设置")
        if row.action == "entry":
            actions[0] = ("entry", "连接与订阅")
        if row.checkable:
            measure = ("measure", "测速中…" if d.measuring == row.slot else "复测本组")
            actions.insert(0 if row.action == "measure" else len(actions), measure)
        if not d.connected:
            actions = [("settings", "连接设置")]
        records = [
            ("代理模式", {"rule": "规则分流", "global": "全局代理", "direct": "全部直连"}.get(d.mode, "待核对")),
            ("网络入口", d.system),
            ("本组测速", row.sample),
        ]
        if row.slot in ("claude", "muse"):
            records.append(("出口 IP", d.exit_note or "可在「一键自查」核对"))
        service = row.checkable and row.slot != "other" and d.connected
        stacked = service and w < 510
        top_offset = 43 * stacked
        height = 187 + (48 if narrow else 0) + top_offset
        opened = self.tools and row.controls and not (self.orbit and self._tools_at_top)
        controls_height = 145 if w < 550 else 108
        if opened:
            height += controls_height
        horizontal = (w >= 760 and all(self.measure(val, FONT_BADGE)/self.scale <
                      (w-2*pad)/len(records)-32 for _, val in records))
        if self.expanded:
            height += 52 + (73 if horizontal else 12+len(records)*36)
        extra = 0
        if self.orbit and self.traffic_mode == "graph" and d.connected:
            extra = 134 if w-2*pad < 530 else 90
            height += extra
        self._box(1, y+2, w-1, y+height+2, 21, p["shade"])
        self._box(1, y, w-1, y+height, 21, p["card_elevated"], p["border"])
        self._sections["route"] = (y, y+187+(48 if narrow else 0)+top_offset)
        label = f"{row.name} · {row.rule}" if d.connected else "连接检查"
        self._text(pad, y+31, label, w-2*pad-(218 if service and not stacked else 104), 11, "text", True)
        self._button("quick", w-pad-98, y+31, 98, d.quick)
        if service:
            self._button("service", pad if stacked else w-pad-212, y+31+top_offset, 106,
                         "入口检查中…" if d.measuring == "service/"+row.slot else "检查服务入口")
        y += top_offset
        check = self.service_checks.get(row.slot, Check()) if d.connected else Check()
        model = check.model if row.slot != "other" else "按应用查看实际去向"
        for offset, name, value, color in ((65, "服务入口", check.entry, check.tone),
                                           (90, "模型证据" if row.slot != "other" else "应用分流",
                                            model, check.model_tone)):
            self._text(pad, y+offset, name, 68, 9, "muted")
            self._text(pad+73, y+offset, value, w-2*pad-73, 9, color, True)
        note = ("同域中转无法按模型名区分流量。" if row.slot != "other" else
                "切换后仍有旧连接时，可在应用分流中核对。")
        if not d.connected:
            note = "连接后运行自查，核对服务入口。"
        if row.shared:
            note = row.shared
        elif service and row.slot != "domestic":
            note = "复测看节点延迟，检查入口看该服务的网络响应。"
        if row.action == "entry":
            local = self._effective_launch()
            if (d.independent and local and local.live and not local.interrupted
                    and not local.task and not local.owned and local.port):
                note = f"请核对应用代理 127.0.0.1:{local.port}，再试访问。"
            else:
                note = "系统代理和 TUN 均关闭，请检查应用代理设置。"
        self._text(pad, y+116, note, w-2*pad, 9, "muted")
        x = pad
        size = min(105, (w-2*pad-16)/max(1, len(actions))) if narrow else 103
        for key, title in actions:
            self._button(key, x, y+153, size, title)
            x += size + 8
        y += 153 + (48 if narrow else 0)
        if row.controls:
            mode = {"manual": "手动", "monitor": "仅测速", "auto": "自动切换"}[row.controls.mode]
            if row.controls.locked:
                mode = "节点锁定"
            elif d.paused and row.controls.mode == "auto":
                mode = "已暂停"
            self._button("controls", pad if narrow else x, y, 110, mode+" · "+("收起" if opened else "设置"),
                         dark=bool(opened))
        right = w-pad
        hot = self._hot("details", right-110, y-17, right, y+17)
        self._text(right-21, y, "收起详情" if self.expanded else "检查详情", 86, 9,
                   "text" if hot else "muted", True, "e", tags="hint-details")
        self._icon("up" if self.expanded else "down", right-16, y-8, 16, p["muted"])
        if opened:
            self._sections["controls"] = (y+28, y+controls_height+16)
            self._controls(w, pad, y+31, row)
            y += controls_height
        if self.expanded:
            self._sections["details"] = (y+26, y+52+(92 if horizontal else 30+len(records)*36))
            self._path(w, pad, y+51, row)
            y += 52
            self._rule(pad, y+26, right)
            for i, (name, value) in enumerate(records):
                if horizontal:
                    cell = (right-pad+22)/len(records)
                    left = pad + i*cell
                    if i:
                        self.create_line(round((left-15)*self.scale), round((y+44)*self.scale),
                                         round((left-15)*self.scale), round((y+85)*self.scale), fill=p["border"])
                    self._text(left, y+51, name, cell-26, 9, "muted")
                    self._text(left, y+77, value, cell-26, 9, "text", True)
                else:
                    line = y+52+i*36
                    self._text(pad, line, name, 93, 10, "muted")
                    self._text(right, line, value, w-2*pad-99, 10, "text", anchor="e")
        if extra:
            from traffic_panel import connection_lines
            left, room = pad, w-2*pad
            line_y = self._sections["route"][0]+height-extra+18
            self._connection_rect = left, line_y, room
            self._rule(left, line_y-20, w-pad, p["border_subtle"])
            for i, line in enumerate(connection_lines(row, self.traffic, room < 530)):
                self._text(left, line_y+22*i, line, room, 9, "muted" if i else "text",
                           not i, tags="traffic-reading")
        return height

    def paint(self, width, height):
        if self._web_visible or not self.model or width < 32:
            return
        w = width / self.scale
        launch = self._effective_launch()
        gap = (13, 10, 8, 6)[self._density]
        pad = 24 if w >= 720 else (18 if w >= 490 else 12)
        layout = (self.orbit, self._graph_seconds, self._room, width, self.scale, self.model, launch,
                  self._density, self.slot, self.traffic_mode, self.service_checks,
                  self.route_first, self.tools, self._tools_at_top, self.expanded,
                  self._profiles_open, self._profile_page)
        if (self._reading_layout == layout and not self._reveal
                and self._shown_reading != self.traffic):
            self.delete("traffic-reading")
            if self.orbit:
                from orbit_chart import reading
                reading(self)
            else:
                from traffic_panel import draw_reading
                draw_reading(self, w, pad, self._reading_top)
            self._shown_reading = self.traffic
            return
        self._reading_layout = None
        # Keep the last frame attached until shared Tk image handles acquire
        # their new owners. Detaching every image first recreates native pixmaps.
        if self._feedback_layer:
            self._feedback_layer.drop()
        self._hero_bounds = None
        prior = self.find_all()
        self._faces.clear()
        self.hits = {}
        self.region_links = {}
        self._sections = {}
        self._content_width = w
        self._connection_rect = self._graph_hit = self._graph_cursor = None
        row = self.model.line(self.slot)
        if launch and not launch.live:
            from landing import offline
            self._stop_arc()
            self._switch_position = self._tab_item = None
            bottom = offline(self, w, pad, launch)
        elif self.orbit:
            catalog = _live_catalog(self.model, launch)
            bottom = self._orbit_dashboard(w, pad, row, launch, catalog, _subscription_action(self.model, catalog))
            if self._reading_top is not None:
                self._reading_layout = layout
                self._shown_reading = self.traffic
        else:
            top = self._hero(w, pad, row)
            self._hero_bounds = (self.scale, self.scale, width-self.scale, top*self.scale)
            from traffic_panel import draw
            top, reading_top = draw(self, w, pad, top)
            if reading_top is not None:
                self._reading_top = reading_top
                self._shown_reading = self.traffic
                self._reading_layout = layout
            if self.route_first:
                bottom = self._metrics(w, pad, top+2*gap+self._detail(w, pad, top+gap, row))
            else:
                bottom = self._metrics(w, pad, top+gap)
                bottom += gap+self._detail(w, pad, bottom+gap, row)
        if prior:
            self.delete(*prior)
        if self.hover and self.hover not in self.hits:
            self.hover = ""
            self._hover_cursor(False)
        if self.pressed and (self.pressed not in self.hits
                             or self._pressed_view != self._action_identity(self.pressed)):
            previous, self.pressed = self.pressed, ""
            self._pressed_view = None
            self._highlight(previous)
        if self.focus_key in ("subscriptions", "profiles-next", "profiles-back") and self.focus_key not in self.hits:
            self.focus_key = next((key for key in ("profiles-next", "profiles-back", "subscriptions")
                                   if key in self.hits), "pick/" + self.slot)
        elif self.focus_key not in self.hits and self._keyboard and self.focus_get() is self:
            self.focus_key = (next((k for k in ("profiles-next", "profiles-back", "subscriptions")
                                    if k in self.hits), "") if self._profiles_open else "") or self._initial_focus()
            if self.focus_key:
                _, top, _, end = self.hits[self.focus_key]
                self._show_range(top, end)
        if self._feedback_layer and self._matches_switch():
            self._feedback_layer.place(self._hero_bounds, self._palette, self.scale)
        self._shown_actions = {key: self._action_identity(key) for key in self.hits}
        self._draw_focus()
        extent = round((bottom+3)*self.scale)
        if int(self.cget("height")) != extent:
            self.configure(height=extent)
        if self._reveal and self.view is not None and self.winfo_ismapped():
            if self._reveal_job is None:
                # Allow the enclosing scroll area to commit its new scrollregion.
                self._reveal_job = self.after(16, self._reveal_details)

    def _reveal_details(self):
        self._reveal_job = None
        target, self._reveal = self._reveal, ""
        if target in self._sections and not parked(self) and self.winfo_ismapped():
            self._show_range(*self._sections[target])
