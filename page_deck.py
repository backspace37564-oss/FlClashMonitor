"""Retain expensive native page contents between visits on Windows.

Tk still owns geometry and input. Only opaque, native child frames are eligible.
The embedded browser, popups and the top-level keep their own window styles.
"""
import ctypes
import os
import tkinter as tk
from contextlib import contextmanager


def parked(widget):
    """An off-screen sibling is mapped for reuse but is not user-visible."""
    prefixes = _parked_prefixes(widget)
    return bool(prefixes) and (str(widget) + ".").startswith(prefixes)


def _next(root, path, reverse):
    step = "tk_focusPrev" if reverse else "tk_focusNext"
    ignored = getattr(root, "_parked_pages", ())
    current = str(path)
    seen = set()
    while current not in seen:
        seen.add(current)
        current = str(root.tk.call(step, current))
        if not (current + ".").startswith(ignored):
            return current
    return ""


def focus_neighbor(widget, reverse):
    """WebView2's explicit Tab handoff follows the same route as Tk Tab."""
    if not _parked_prefixes(widget):
        return widget.tk_focusPrev() if reverse else widget.tk_focusNext()
    path = _next(widget._root(), widget, reverse)
    return widget.nametowidget(path) if path else None


def _parked_prefixes(widget):
    if not isinstance(widget, tk.Misc) or not hasattr(widget, "master"):
        return ()
    return getattr(widget._root(), "_parked_pages", ())


class _WindowsLayers:
    """Optional backing surfaces. Never use color keys or transparent input."""
    LAYERED = 0x00080000
    EXSTYLE = -20

    def __init__(self):
        from ctypes import wintypes as wt
        dll = ctypes.WinDLL("user32", use_last_error=True)

        def api(name, result, *params):
            function = getattr(dll, name)
            function.argtypes = params
            function.restype = result
            return function

        self.get_style = api("GetWindowLongW", wt.LONG, wt.HWND, ctypes.c_int)
        self.set_style = api("SetWindowLongW", wt.LONG, wt.HWND, ctypes.c_int, wt.LONG)
        self.get_class = api("GetClassLongW", wt.DWORD, wt.HWND, ctypes.c_int)
        self.opacity = api("SetLayeredWindowAttributes", wt.BOOL, wt.HWND, wt.DWORD, wt.BYTE, wt.DWORD)
        self.rect = api("GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
        self.at_point = api("WindowFromPoint", wt.HWND, wt.POINT)
        self.child = api("IsChild", wt.BOOL, wt.HWND, wt.HWND)

    def enable(self, hwnd):
        style = self.get_style(hwnd, self.EXSTYLE)
        if (not self.get_style(hwnd, -16) & 0x40000000 or  # WS_CHILD
                style & (self.LAYERED | 0x20) or           # already layered / WS_EX_TRANSPARENT
                self.get_class(hwnd, -26) & 0x60):         # class DC / own DC
            return False
        self.set_style(hwnd, self.EXSTYLE, style | self.LAYERED)
        if not self.get_style(hwnd, self.EXSTYLE) & self.LAYERED:
            return False
        if self.opacity(hwnd, 0, 255, 2):                    # LWA_ALPHA, fully opaque
            return True
        self.disable(hwnd)
        return False

    def disable(self, hwnd):
        style = self.get_style(hwnd, self.EXSTYLE)
        self.set_style(hwnd, self.EXSTYLE, style & ~self.LAYERED)

    def misses(self, hwnd, body):
        # Windows can accept the layer style yet pass clicks to its parent.
        # Count only a hit on an ancestor inside the viewport. Occlusion
        # by another app, popup or swap cover is not a failure.
        from ctypes import wintypes as wt
        rect, clip = wt.RECT(), wt.RECT()
        if not self.rect(hwnd, ctypes.byref(rect)) or not self.rect(body, ctypes.byref(clip)):
            return False
        x, y = max(rect.left, clip.left), max(rect.top, clip.top)
        right, bottom = min(rect.right, clip.right), min(rect.bottom, clip.bottom)
        if right - x < 4 or bottom - y < 4:
            return False
        for step in (2, 1, 3):
            hit = self.at_point(wt.POINT(x + (right-x)*step//4, y + (bottom-y)*step//4))
            if hit and hit != hwnd and self.child(hit, hwnd):
                return True
        return False


class PageDeck:
    """Retain only opted-in native children. Use normal pack/forget elsewhere."""

    def __init__(self, body, focus_target=None, *, on_reveal=None):
        self.body = body
        self.root = body._root()
        self._focus_target = focus_target
        self._on_reveal = on_reveal
        self.layers = {}
        self.refused = set()
        self.hidden = set()
        self.root._parked_pages = ()
        self._staged = {}
        self._tracked = set()
        # Offline editors must go through Unmap when the active data source changes.
        self._unmap_on_hide = set()
        self._check = None
        self._warm = None
        self._api = None
        self.root.bind("<FocusIn>", self._focus, add="+")
        if os.name == "nt":
            try:
                self._api = _WindowsLayers()
            except (AttributeError, OSError):
                return
            self.root.bind("<<NextWindow>>", self._forward, add="+")
            self.root.bind("<<PrevWindow>>", self._backward, add="+")
            body.bind("<Destroy>", self._cancel, add="+")
            body.bind("<Unmap>", self._cancel, add="+")
            body.bind("<Map>", self._restored, add="+")

    def front(self, panel):
        """Offer the live outgoing layer as a cover, never a screenshot."""
        if panel in self.layers and not parked(panel) and panel.winfo_viewable():
            return self._stage(panel)

    @contextmanager
    def _stage(self, panel):
        move = self._staged[panel] = {}
        try:
            yield panel
        finally:
            self._staged.pop(panel, None)
            # A redirect can reveal or destroy the outgoing panel again.
            if move and panel in self.hidden:
                if panel in self._unmap_on_hide:
                    self.mark_hidden(panel, False)
                    panel.place_forget()
                else:
                    panel.place(**move)

    def park(self, panel, **geometry):
        # Exclude from input and animation immediately. Only defer the
        # physical move until the incoming tree has had a chance to paint.
        self.mark_hidden(panel, True)
        if panel in self._staged:
            self._staged[panel].update(geometry)
        else:
            panel.place(**geometry)

    def mark_hidden(self, panel, value):
        if value:
            self.hidden.add(panel)
        else:
            self.hidden.discard(panel)
        self.root._parked_pages = tuple(str(p) + "." for p in self.hidden)

    def reveal(self, panel):
        # Moving a mapped child back into view does not send another <Map>.
        if panel in self.hidden:
            self.mark_hidden(panel, False)
            if self._on_reveal:
                self.root.after_idle(self._resume, panel)

    def _resume(self, panel):
        if panel.winfo_exists() and not parked(panel):
            self._on_reveal(panel)

    def _forget(self, event):
        panel = event.widget
        self._tracked.discard(panel)
        self._unmap_on_hide.discard(panel)
        self.layers.pop(panel, None)
        self.refused.discard(panel)
        if panel in self.hidden:
            self.mark_hidden(panel, False)

    def _tab(self, event, reverse):
        if self.hidden and isinstance(event.widget, tk.Misc):
            path = _next(self.root, event.widget, reverse)
            if path and path != str(event.widget):
                self.root.tk.call("tk::TabToWindow", path)
            return "break"

    def _forward(self, event):
        return self._tab(event, False)

    def _backward(self, event):
        return self._tab(event, True)

    def _focus(self, event):
        # An offline/online panel replacement really unmaps its old view.
        # A late focus_set can still reach that view after it left hidden.
        widget = event.widget
        if not isinstance(widget, tk.Misc):
            return
        unavailable = parked(widget) or (str(widget).startswith(str(self.body) + ".")
                                         and not widget.winfo_viewable() and self.body.winfo_viewable())
        if unavailable and str(self.root.tk.call("focus", "-displayof", self.root)) == str(widget):
            target = self._focus_target() if self._focus_target else None
            if target and target.winfo_viewable() and not parked(target):
                target.focus_set()
            else:
                self.root.focus_set()

    def _cancel(self, event):
        if event.widget is self.body:
            for token in (self._check, self._warm):
                if token is not None:
                    self.root.after_cancel(token)
            self._check = self._warm = None

    def _restored(self, _):
        if self.layers:
            self._validate_later()

    def _validate_later(self):
        if self._check is not None:
            self.root.after_cancel(self._check)
        self._check = self.root.after(75, self._validate)

    def _validate(self):
        self._check = None
        for panel, hwnd in tuple(self.layers.items()):
            if parked(panel) or not panel.winfo_viewable():
                continue
            page = panel.master is self.body
            viewport = self.body if page else panel.master.master
            if self._api.misses(hwnd, viewport.winfo_id()):
                self._disable(panel)
                if page:
                    self.show(panel)

    def prepare_section(self, section):
        """A section owns its placement and shares the page's hit check."""
        if self._enable(section):
            self._validate_later()

    def _enable(self, panel):
        if panel in self.layers:
            return True
        if not self._api or panel in self.refused:
            return False
        if panel not in self._tracked:
            panel.bind("<Destroy>", self._forget, add="+")
            self._tracked.add(panel)
        hwnd = panel.winfo_id()
        if not self._api.enable(hwnd):
            self.refused.add(panel)
            return False
        self.layers[panel] = hwnd
        return True

    def _disable(self, panel, *, refuse=True):
        if panel.master is self.body:
            self.hide(panel, discard=True)
        self._api.disable(self.layers.pop(panel))
        if refuse:
            self.refused.add(panel)

    def show(self, panel, *, retain=False, unmap_on_hide=False):
        if retain and self._enable(panel):
            if unmap_on_hide:
                self._unmap_on_hide.add(panel)
            if panel in self.hidden or panel.winfo_manager() != "place":
                panel.place(x=0, y=0, width=0, height=0, relwidth=1, relheight=1)
                panel.lift()
                self.reveal(panel)
                self._validate_later()
            return
        if panel in self.layers:
            self._disable(panel, refuse=False)
        if not panel.winfo_manager():
            panel.pack(in_=self.body, fill="both", expand=True)

    def hide(self, panel, *, discard=False):
        if panel not in self.layers:
            panel.pack_forget()
            return
        width, height = panel.winfo_width(), panel.winfo_height()
        unmap = panel in self._unmap_on_hide and panel not in self._staged
        if discard or unmap or width <= 1 or height <= 1 or not panel.winfo_manager():
            self.mark_hidden(panel, False)
            panel.place_forget()
            return
        # A fixed, clipped rectangle avoids relayout of inactive trees on
        # each WM_SIZE. It is outside the viewport, not under the pointer.
        self.park(panel, x=-width-2, y=0, width=width, height=height, relwidth=0, relheight=0)

    def warm(self, panel):
        if not self._api or panel.winfo_manager() or panel in self.refused:
            return
        if self._warm is None:
            self._warm = self.root.after_idle(self._prime, panel)

    def _prime(self, panel):
        self._warm = None
        if (not self.body.winfo_viewable() or panel.winfo_manager()
                or self.root.tk.call("grab", "current", self.root)):
            return
        width, height = self.body.winfo_width(), self.body.winfo_height()
        if width > 1 and height > 1 and self._enable(panel):
            # Mount only the existing form. Never select a tab, refresh the
            # controller, change a draft or start background network work.
            self.mark_hidden(panel, True)
            panel.place(x=-width-2, y=0, width=width, height=height)
