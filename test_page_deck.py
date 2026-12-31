"""Retained-page boundary tests. No real desktop or window handles required."""
from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

import page_deck
from page_deck import PageDeck, _WindowsLayers, _next, focus_neighbor, parked


class DashboardCursorTests(unittest.TestCase):
    def test_departure_and_button_to_button_hover_skip_redundant_canvas_configure(self):
        from overview import Dashboard
        surface = Dashboard.__new__(Dashboard)
        surface._stop_arc = surface._stop_reveal = Mock()
        surface._stop_slide = surface._stop_switch = Mock()
        surface._highlight = Mock()
        surface.cget = Mock(return_value="")
        surface.configure = Mock()
        surface._unmap(None)
        surface.configure.assert_not_called()
        surface._hover_over("first")
        surface.configure.assert_called_once_with(cursor="hand2")
        surface.cget.return_value = "hand2"
        surface.configure.reset_mock()
        surface._hover_over("second")
        surface.configure.assert_not_called()
        surface._highlight.assert_called_with("second")
        surface._unmap(None)
        surface.configure.assert_called_once_with(cursor="")
        self.assertEqual(surface.hover, "")


class WindowsSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.api = api = _WindowsLayers.__new__(_WindowsLayers)
        self.style = 0x100
        api.get_style = lambda _, index: self.style if index == -20 else 0x40000000
        api.set_style = Mock(side_effect=lambda _, index, value: setattr(self, 'style', value))
        api.get_class = Mock(return_value=0)
        api.opacity = Mock(return_value=True)

    def test_fully_opaque_and_release_preserves_other_style_changes(self):
        self.assertTrue(self.api.enable(123))
        self.api.opacity.assert_called_once_with(123, 0, 255, 2)
        self.assertEqual(self.style, 0x100 | self.api.LAYERED)
        self.style |= 2
        self.api.disable(123)
        self.assertEqual(self.style, 0x102)

    def test_skip_non_child_preexisting_layer_transparent_and_class_dc(self):
        for flags, window, cls in [(0, 0, 0), (0x80000, 1, 0), (0x20, 1, 0),
                                   (0, 1, 0x20), (0, 1, 0x40)]:
            with self.subTest(flags=flags, window=window, cls=cls):
                self.api.get_style = lambda _, index: flags if index == -20 else window << 30
                self.api.get_class.return_value = cls
                self.assertFalse(self.api.enable(123))
        self.api.set_style.assert_not_called()
        self.api.opacity.assert_not_called()

    def test_failed_opacity_rolls_back_and_rejected_style_is_safe(self):
        self.api.opacity.return_value = False
        self.assertFalse(self.api.enable(123))
        self.assertEqual(self.style, 0x100)
        self.api.set_style.side_effect = None
        self.assertFalse(self.api.enable(123))
        self.api.opacity.assert_called_once()

    def test_only_an_ancestor_inside_the_clipped_viewport_is_a_miss(self):
        def rect(hwnd, dest):
            area = dest._obj
            area.left, area.right = 10, 510
            area.top, area.bottom = (-900, 2700) if hwnd == 1 else (50, 350)
            return True

        self.api.rect = rect
        self.api.child = lambda ancestor, child: (ancestor, child) in {(2, 1), (1, 3)}
        for hit in (None, 1, 2, 3, 990):
            self.api.at_point = Mock(return_value=hit)
            self.assertEqual(self.api.misses(1, 2), hit == 2)
            position = self.api.at_point.call_args_list[0].args[0]
            self.assertEqual((position.x, position.y), (260, 200))
        self.api.at_point = Mock(side_effect=[3, 990, 2])
        self.assertTrue(self.api.misses(1, 2))
        self.api.rect = Mock(return_value=False)
        self.assertFalse(self.api.misses(1, 2))


class DeckTests(unittest.TestCase):
    def setUp(self):
        self.root = root = Mock(master=None)
        root.tk.call.return_value = ''
        self.body = self.frame('.body', root, 1)
        self.panel = self.frame('.body.page', self.body, 2)
        self.section = self.frame('.body.page.form', self.panel, 3)
        self.field = self.frame('.body.page.form.input', self.section, 4)
        self.other = self.frame('.body.page2', self.body, 5)
        self.api = Mock()
        self.api.misses.return_value = False
        with patch.object(page_deck.os, 'name', 'nt'), patch.object(page_deck, '_WindowsLayers', return_value=self.api):
            self.deck = PageDeck(self.body)
        root.after.side_effect = ['job'+str(i) for i in range(20)]
        root.after_idle.return_value = 'idle'

    def frame(self, path, parent, handle):
        widget = tk.Frame.__new__(tk.Frame)
        widget._w, widget.master, widget.tk = path, parent, self.root.tk
        widget._root = Mock(return_value=self.root)
        widget.winfo_id, widget.winfo_manager = Mock(return_value=handle), Mock(return_value='')
        widget.winfo_width, widget.winfo_height = Mock(return_value=810), Mock(return_value=640)
        widget.winfo_viewable = Mock(return_value=True)
        for method in ('place', 'pack', 'place_forget', 'pack_forget', 'lift', 'bind'):
            setattr(widget, method, Mock())
        return widget

    def test_visibility_boundary_includes_descendants_but_not_similar_names(self):
        self.deck.mark_hidden(self.panel, True)
        self.deck.mark_hidden(self.section, True)
        self.assertTrue(parked(self.field))
        self.assertTrue(parked(self.panel))
        self.assertFalse(parked(self.other))
        self.deck.mark_hidden(self.panel, False)
        self.assertTrue(parked(self.field))
        self.deck.mark_hidden(self.section, False)
        self.assertFalse(parked(self.field))
        self.assertFalse(parked(None))

    def test_tab_reverse_tab_and_browser_handoff_skip_parked_controls(self):
        self.deck.mark_hidden(self.section, True)
        for backward in (False, True):
            self.root.tk.call.side_effect = [str(self.field), str(self.other)]
            self.panel.nametowidget = Mock(return_value=self.other)
            self.assertIs(focus_neighbor(self.panel, backward), self.other)
            self.root.tk.call.assert_called_with('tk_focusPrev' if backward else 'tk_focusNext', str(self.field))
        self.root.tk.call.side_effect = [str(self.field), str(self.field)]
        self.assertEqual(_next(self.root, self.panel, False), '')

    def test_late_focus_cannot_type_into_a_hidden_field(self):
        self.deck.mark_hidden(self.section, True)
        self.root.tk.call.return_value = str(self.field)
        self.deck._focus(SimpleNamespace(widget=self.field))
        self.root.focus_set.assert_called_once()
        self.root.tk.call.return_value = str(self.other)
        self.deck._focus(SimpleNamespace(widget=self.field))
        self.root.focus_set.assert_called_once()

    def test_discarded_panel_can_no_longer_take_focus_after_a_late_callback(self):
        self.root.tk.call.return_value = str(self.field)
        self.field.winfo_viewable.return_value = False
        self.deck._focus(SimpleNamespace(widget=self.field))
        self.root.focus_set.assert_called_once()
        self.field.winfo_viewable.return_value = True
        self.deck._focus(SimpleNamespace(widget=self.field))
        self.deck._focus(SimpleNamespace(widget=".tcl_popdown"))
        self.root.focus_set.assert_called_once()

    def test_keep_measured_size_while_hidden_and_restore_relative_sizing(self):
        page = self.panel
        self.deck.show(page, retain=True)
        page.winfo_manager.return_value = 'place'
        self.deck.hide(page)
        self.assertTrue(parked(page))
        options = page.place.call_args.kwargs
        self.assertLess(options['x']+options['width'], 0)
        self.assertEqual((options['relwidth'], options['relheight']), (0, 0))
        self.deck.show(page, retain=True)
        self.assertFalse(parked(page))
        page.place.assert_called_with(x=0, y=0, width=0, height=0, relwidth=1, relheight=1)
        self.api.enable.assert_called_once()

    def test_rejected_style_falls_back_to_pack_without_retry_on_each_click(self):
        self.api.enable.return_value = False
        self.deck.show(self.panel, retain=True)
        self.deck.show(self.panel, retain=True)
        self.api.enable.assert_called_once_with(2)
        self.panel.pack.assert_called_with(in_=self.body, fill='both', expand=True)
        self.panel.place.assert_not_called()

    def test_live_layer_is_excluded_until_move_even_on_error(self):
        panel = self.panel
        self.assertIsNone(self.deck.front(panel))
        self.deck.show(panel, retain=True)
        panel.winfo_manager.return_value = "place"
        panel.place.reset_mock()
        with self.assertRaisesRegex(ValueError, "interrupted"), self.deck.front(panel):
            self.deck.hide(panel)
            self.assertTrue(parked(panel))
            self.assertIsNone(self.deck.front(panel))
            panel.place.assert_not_called()
            raise ValueError("interrupted")
        panel.place.assert_called_once()
        self.assertLess(panel.place.call_args.kwargs["x"], 0)
        self.assertFalse(self.deck._staged)

    def test_offline_replacement_really_unmaps_after_handoff(self):
        panel = self.panel
        self.deck.show(panel, retain=True, unmap_on_hide=True)
        panel.winfo_manager.return_value = "place"
        with self.deck.front(panel):
            self.deck.hide(panel)
            self.assertTrue(parked(panel))
            panel.place_forget.assert_not_called()
        panel.place_forget.assert_called_once()
        self.assertFalse(parked(panel))
        self.deck.hide(panel)
        self.assertEqual(panel.place_forget.call_count, 2)

    def test_redirected_transition_cannot_park_the_destination(self):
        self.deck.show(self.panel, retain=True)
        self.panel.winfo_manager.return_value = "place"
        with self.deck.front(self.panel):
            self.deck.hide(self.panel)
            self.deck.show(self.panel, retain=True)
        self.assertEqual(self.panel.place.call_args.kwargs["x"], 0)
        self.assertFalse(parked(self.panel))

    def test_destroyed_live_layer_drops_validation_and_pending_move(self):
        self.deck.show(self.panel, retain=True)
        self.panel.winfo_manager.return_value = "place"
        self.panel.place.reset_mock()
        with self.deck.front(self.panel):
            self.deck.hide(self.panel)
            self.deck._forget(SimpleNamespace(widget=self.panel))
        self.deck._validate()
        self.panel.place.assert_not_called()
        self.api.misses.assert_not_called()
        self.assertNotIn(self.panel, self.deck._tracked)
        self.assertFalse(self.deck.layers or self.deck.hidden)

    def test_unmapped_or_hidden_views_do_not_trigger_fallback(self):
        self.deck.show(self.panel, retain=True)
        self.deck.mark_hidden(self.panel, True)
        self.deck._validate()
        self.deck.mark_hidden(self.panel, False)
        self.panel.winfo_viewable.return_value = False
        self.deck._validate()
        self.api.misses.assert_not_called()

    def test_missed_click_disables_only_the_affected_surface(self):
        self.deck.show(self.panel, retain=True)
        self.deck.prepare_section(self.section)
        self.api.misses.side_effect = lambda handle, _: handle == 3
        self.deck._validate()
        self.assertIn(self.panel, self.deck.layers)
        self.assertIn(self.section, self.deck.refused)
        self.api.disable.assert_called_once_with(3)
        self.section.place_forget.assert_not_called()
        self.api.misses.side_effect = lambda handle, _: True
        self.deck._validate()
        self.panel.pack.assert_called_with(in_=self.body, fill='both', expand=True)
        self.assertIn(self.panel, self.deck.refused)

    def test_switching_renderers_does_not_blacklist_the_native_page(self):
        self.deck.show(self.panel, retain=True)
        self.deck.show(self.panel, retain=False)
        self.assertNotIn(self.panel, self.deck.refused)
        self.assertNotIn(self.panel, self.deck.layers)
        self.deck.show(self.panel, retain=True)
        self.assertEqual(self.api.enable.call_count, 2)

    def test_startup_preparation_coalesces_and_respects_dialog_and_hide(self):
        self.deck.warm(self.panel)
        self.deck.warm(self.panel)
        self.root.after_idle.assert_called_once()
        self.deck._cancel(SimpleNamespace(widget=self.body))
        self.root.after_cancel.assert_called_once_with('idle')
        self.root.tk.call.return_value = '.dialog'
        self.deck._prime(self.panel)
        self.panel.place.assert_not_called()
        self.api.enable.assert_not_called()
        self.root.tk.call.return_value = ''
        self.deck._prime(self.panel)
        self.assertTrue(parked(self.panel))
        self.panel.lift.assert_not_called()
