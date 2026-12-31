"""Short, interruptible entrances for the desktop's real Tk content."""

from contextlib import contextmanager
import tkinter as tk
from tkinter import ttk

from ui_kit import MotionClock, ScrollArea, bind_widget_event


def panel_ease(progress):
    """CSS cubic-bezier(.22, .74, .18, 1) used by the showcase panels."""
    # Solve the time component first. Its derivative stays positive.
    t = progress
    for _ in range(5):
        x = t * (.66 + t * (-.78 + 1.12 * t))
        t -= (x - progress) / (.66 + t * (-1.56 + 3.36 * t))
    return t * (2.22 + t * (-1.44 + .22 * t))


class PageMotion:
    """One moving surface at a time, inside a stationary clipping frame."""

    def __init__(self, root, swap):
        self.root = root
        self.clock = MotionClock.for_widget(root)
        self.swap = swap
        self._body = None
        self._offset = 0
        self._pressed = None
        self._scrolls = {}
        bind_widget_event(root, "<Unmap>", self._unmapped)
        bind_widget_event(root, "<FocusOut>", self._release)
        root.bind("<ButtonRelease-1>", self._release, add="+")
        for event in ("<ButtonPress-1>", "<ButtonPress-3>", "<MouseWheel>", "<KeyPress>"):
            root.bind(event, self._input, add="+")

    def mount(self, body):
        # place does not propagate the page's requested width/height back to
        # the viewport. Only x changes during a tween, even for long forms.
        body.place(x=0, y=0, relwidth=1, relheight=1)
        body.bind("<Unmap>", self._unmapped, add="+")
        body.bind("<Destroy>", self._unmapped, add="+")
        body.master.bind("<Enter>", self._input, add="+")

    def _watch_content(self, widget):
        # TCombobox posts and measures its list in the *class* binding. The
        # toplevel sees that press too late. Install once per page.
        if isinstance(widget, ttk.Combobox):
            widget.bind("<ButtonPress-1>", self._input, add="+")
            widget.bind("<Down>", self._input, add="+")
            # A transient list can otherwise reappear with a restored root.
            widget.bind("<Unmap>", lambda e: self._dismiss_list(e.widget), add="+")
        if isinstance(widget, ScrollArea):
            yield widget
        for child in widget.children.values():
            yield from self._watch_content(child)

    def prepare_page(self, page, *, showing, after_layout=None):
        if page not in self._scrolls:
            self._scrolls[page] = tuple(self._watch_content(page))
        if not showing:
            return
        # Re-packing an unchanged canvas can leave its actual window unmapped
        # until Expose, after the cover is gone. Invalidate just that item at
        # its current coordinates once the parent has its final geometry.
        missing = [a for a in self._scrolls[page]
                   if a.inner.winfo_exists() and not a.inner.winfo_ismapped()]
        if missing:
            if after_layout is not None:
                # Register with the swap, not after_idle: nested canvases
                # can still be unmapped on the first idle pass. Redirects
                # automatically discard this old destination's callback.
                after_layout.append(lambda: self._restore_canvases(missing))
                return
            page.update_idletasks()
            self._restore_canvases(missing)

    @staticmethod
    def _restore_canvases(missing):
        changed = None
        for area in missing:
            if (area.canvas.winfo_exists() and area.canvas.winfo_viewable()
                    and not area.inner.winfo_ismapped()):
                canvas, item = area.canvas, area._win_id
                canvas.coords(item, *canvas.coords(item))
                changed = canvas
        if changed is not None:
            changed.update_idletasks()

    def _dismiss_list(self, container):
        """Dismiss only the disappearing subtree's own Tcl combobox list."""
        call = self.root.tk.call
        grab = str(call("grab", "current", self.root))
        if grab.startswith(str(container) + ".") and call("winfo", "class", grab) == "ComboboxPopdown":
            call("ttk::combobox::Unpost", call("winfo", "parent", grab))

    def before_hide(self, container):
        self._dismiss_list(container)
        self.finish()

    def _inside(self, target):
        viewport = str(self._body.master)
        return target == viewport or target.startswith(viewport + ".")

    def _input(self, event):
        if self._body is None or not self._inside(str(event.widget)):
            return
        if event.type == tk.EventType.Enter:
            # Mapping or uncovering content under a stationary pointer can
            # synthesize crossing events. Only physical movement takes over.
            if (event.x_root, event.y_root) == self._pointer or self._pressed:
                return
        elif (event.type == tk.EventType.ButtonPress and event.num == 1
              and isinstance(event.widget, tk.Misc) and not isinstance(event.widget, ttk.Combobox)):
            # A direct press without prior motion must keep the same hit box
            # through release, including the very edge of a small switch.
            if event.widget.winfo_exists() and event.widget.winfo_viewable():
                self._pressed = event.widget
            return
        self.finish()

    def _release(self, _):
        if self._pressed is not None:
            self.finish()

    def _unmapped(self, event):
        if event.widget is self._body or event.widget is self.root:
            self.finish()

    def finish(self):
        if self._body is not None:
            self.clock.cancel(self._body, "page")
            self._move(0)

    def _frame(self, value):
        if self._pressed is not None:
            if (self.clock.reduce_motion or not self._pressed.winfo_exists()
                    or not self._pressed.winfo_viewable()):
                self.finish()
            return
        # When the pointer started inside the viewport there is no Enter.
        # Sample only while moving, without a permanent root Motion handler.
        if value and (point := self.root.winfo_pointerxy()) != self._pointer:
            self._pointer = point
            hit = self.root.tk.call("winfo", "containing", "-displayof", self.root, *point)
            if self._inside(str(hit)):
                self.finish()
                return
        self._move(value)

    def _move(self, value):
        x = round(value)
        if x != self._offset and (x or self._body.winfo_exists()):
            self._body.place_configure(x=x)
        self._offset = x
        if value == 0:
            self._pressed = None
            self._body = None

    @contextmanager
    def hold(self, host, body, *, enabled, scale):
        """Stage the first position under PageSwap, time only visible travel."""
        prepared = False

        def enter():
            nonlocal prepared
            self.finish()
            if (enabled and not self.clock.reduce_motion and body.winfo_viewable()
                    and not body.tk.call("grab", "current", body)):
                distance = min(round(17 * scale), body.master.winfo_width() // 20)
                if distance > 0:
                    self._body = body
                    self._pointer = body.winfo_pointerxy()
                    self._move(distance)
                    prepared = True

        try:
            with self.swap.hold(host, enabled=enabled):
                yield enter
            if prepared and self._body is body:
                token = self.clock.tween(body, "page", self._offset, 0, duration=.270,
                                         easing=panel_ease, frame=self._frame)
                if token is None:
                    self.finish()
        except Exception:
            if prepared and self._body is body:
                self.finish()
            raise
