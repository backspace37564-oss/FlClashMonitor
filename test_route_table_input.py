import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock

from main import App


class RouteTableInputTests(unittest.TestCase):
    def setUp(self):
        table = self.table = Mock()
        table.winfo_viewable.return_value = True
        table.winfo_height.return_value = 180
        table.focus.return_value = "A"
        table.selection.return_value = ("A",)
        table.bbox.return_value = (1, 60, 640, 52)
        table.identify_row.return_value = "A"
        self.app = NS(table=table, table_menu=Mock(), active_page=0,
                      s=NS(view_mode="table"), _search_job=None,
                      _table_rows={"A": (), "B": ()}, display=Mock(), manual_node=Mock())

    def press(self, state=0):
        self.assertEqual(App._table_return(self.app, NS(state=state)), "break")

    def test_context_menu_moves_item_focus_with_selection(self):
        self.table.identify_row.return_value = "B"
        App._table_context_menu(self.app, NS(y=75, x_root=40, y_root=90))
        self.table.focus.assert_called_once_with("B")
        self.table.selection_set.assert_called_once_with("B")
        self.table.focus_set.assert_not_called()
        self.app.manual_node.assert_not_called()

    def test_ambiguous_or_pending_selection_is_inert(self):
        for selection in ((), ("B",), ("A", "B")):
            self.table.selection.return_value = selection
            self.press()
        self.table.selection.return_value = ("A",)
        self.app._search_job = "pending"
        self.press()
        self.app._search_job = None
        del self.app._table_rows["A"]
        self.press()
        self.app.manual_node.assert_not_called()

    def test_hidden_clipped_or_reordered_row_is_inert(self):
        for bounds in ((), (1, -6, 640, 52), (1, 145, 640, 52)):
            self.table.bbox.return_value = bounds
            self.press()
        self.table.bbox.return_value = (1, 60, 640, 52)
        self.table.identify_row.return_value = "B"
        self.press()
        self.app.manual_node.assert_not_called()

    def test_only_visible_table_accepts_unmodified_return(self):
        for state in (1, 4, 8, 0x20000):
            self.press(state)
        self.app.active_page = 5
        self.press()
        self.app.active_page = 0
        self.app.s.view_mode = "cards"
        self.press()
        self.app.s.view_mode = "table"
        self.table.winfo_viewable.return_value = False
        self.press()
        self.app.manual_node.assert_not_called()
        self.table.winfo_viewable.return_value = True
        self.press()
        self.app.manual_node.assert_called_once_with("A")
