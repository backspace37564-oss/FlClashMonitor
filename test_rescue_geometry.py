"""Exercise the shipped widgets using Tk's Windows font metrics; no desktop input."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import tkinter as tk
from unittest import TestCase

from network_rescue import RescuePanel, Advice
from network_watch import Network


class RescueGeometry(TestCase):
    def test_real_tk_metrics_keep_all_actions_inside_card(self):
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        path = Path(self.enterContext(TemporaryDirectory()))/'network.json'
        for percent in (100, 150, 200, 300):
            root.tk.call('tk', 'scaling', percent * 96 / 7200)
            area = tk.Frame(root)
            page = tk.Frame(area)
            page.pack()
            app = SimpleNamespace(main_area=area, page_host=page, _themed_widgets=[],
                                  _card_frames=[], _text_labels=[], _muted_labels=[])
            panel = RescuePanel(app, path)
            panel.watch.network = Network('a'*64, True)
            panel.advice = Advice('整组测速没有返回结果',
                                  '暂时无法判断节点是否可用。可用原目标逐个复测已选节点，成功后仅开本机端口。',
                                  '逐个复测','individual')
            panel.draw()
            for width in (704, 420, 900, 360, 704):
                with self.subTest(percent=percent, width=width):
                    panel.layout(width)
                    root.update_idletasks()
                    self.assertLessEqual(panel.bar.winfo_reqwidth(),width)
                    self.assertLessEqual(panel.head.winfo_reqwidth(),width)
                    self.assertLessEqual(panel.detail.winfo_reqwidth(),width)
                    self.assertEqual(len(panel.bar.grid_slaves()),4)
                    cells = [(b.grid_info()['row'], b.grid_info()['column'])
                             for b in panel.bar.grid_slaves()]
                    self.assertEqual(len(set(cells)),4)
            area.destroy()
            root.update_idletasks()
