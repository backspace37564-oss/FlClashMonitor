"""Card layout and input contracts without a Tk window or controller."""
import unittest
from collections import defaultdict
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from inventory_grid import CardBrowser, Entry, positions
from ui_kit import PaintSurface


HEAD = Entry((7, None), '星港节点 · 1', '36/36 个', '', None, 'open', True, False, False)
NODE = Entry((7, '日本 东京 01'), '日本 东京 01', HEAD.name, '日本', None,
             '待连接', True, False, False)


class Surface:
    label = PaintSurface.label

    def __init__(self, scale):
        self.scale = scale
        self.local = True
        self._palette = defaultdict(str)
        self._tags, self.targets, self.lines = {}, {}, []
        self._keyboard = False
        self.hover = None
        self.face = Mock()

    def measure(self, text, font):
        return round(self.scale * sum(7 if c.isascii() else 12 for c in text))

    def create_text(self, x, y, *, text, font, anchor, **kwargs):
        width = self.measure(text, font)
        left = x-width if anchor == 'e' else x
        self.lines.append((text, left, left+width, y))


class NodeCardTests(unittest.TestCase):
    def test_twelve_local_providers_pack_without_merging_tokens_or_controls(self):
        sections = []
        for i in range(12):
            header = replace(HEAD, token=(i, None))
            row = replace(NODE, token=(i, NODE.name), inline_source=f'本地 · 线路 {i}')
            sections.append((header, (row,)))
        for compact in (True, False):
            rows, height = positions(sections, 780, compact)
            self.assertLessEqual(len(rows), 4)
            self.assertLess(height, 400)
            found = []
            for y, bottom, line in rows:
                for node, x, right in line:
                    self.assertFalse(node.header)
                    found.append(node.token)
                    self.assertGreater(right-x, 155)
                    self.assertGreater(bottom-y, 73)
            self.assertEqual(found, [(i, NODE.name) for i in range(12)])
        sides = [sections[0], (replace(HEAD, state='folded'), ()), (HEAD, (NODE,)), sections[-1]]
        rows, _ = positions(sides, 780, False)
        self.assertEqual([r[2][0][0].header for r in rows], [False, True, True, False, False])

    def draw(self, entry, width=232, scale=1, compact=False):
        surface = Surface(scale)
        height = 38 if entry.header else 60 if compact else 68
        with patch('inventory_grid.stroke_icon'):
            CardBrowser._tile(surface, entry, 0, 0, width, height)
        return surface.lines

    def test_source_only_in_header(self):
        for item in (HEAD, replace(HEAD, state='folded')):
            texts = [line[0] for line in self.draw(item, 340)]
            self.assertIn('来源 ' + HEAD.name, texts)
            self.assertIn('已选 36/36 个', texts)
        for compact in (False, True):
            texts = [line[0] for line in self.draw(NODE, compact=compact)]
            self.assertCountEqual(texts, [NODE.name, '待连接', '未测速'])
        self.assertEqual(NODE.origin, HEAD.name)
        self.assertEqual(NODE.meter, '—')

    def test_narrow_card_keeps_status_and_suffix(self):
        item = replace(NODE, name='跨地区线路' * 8 + ' 09', state='当前节点',
                       region='新加坡', current=True, delay=1234, probe='shared-success')
        for scale in (1, 1.5, 2):
            lines = self.draw(item, 180, scale, True)
            self.assertTrue(lines[0][0].endswith('09'))
            footer = sorted((a, b, t) for t, a, b, y in lines if y == 44*scale)
            self.assertEqual([part[2] for part in footer], ['当前节点', '≈ 1234 ms'])
            self.assertLessEqual(footer[0][1]+7*scale, footer[1][0])
            self.assertLessEqual(footer[1][1], 180*scale)

    def test_offline_plan_hides_unmeasured_labels_and_marks_assignments(self):
        plain = replace(NODE, plan=(), state='可预选')
        for scale in (1, 1.5, 2):
            self.assertEqual([v[0] for v in self.draw(plain, 210, scale)], [NODE.name])
            selected = replace(plain, current=True, state='优先使用', plan=('google','other'))
            lines = self.draw(selected, 210, scale)
            self.assertEqual([v[0] for v in lines], [NODE.name, '优先使用'])
            self.assertLess(lines[-1][2], (210-2*18-9)*scale)
            elsewhere = replace(plain, plan=('codex',))
            self.assertIn('其他组预选', [v[0] for v in self.draw(elsewhere, 210, scale)])
        rows, _ = positions(((HEAD,(plain,)),), 330, False)
        self.assertEqual(rows[1][1] - rows[1][0], 58)

    def test_measured_exit_is_visible_even_if_country_stated_in_name(self):
        for plan,state in [((), '可预选'), (None,'可切换')]:
            row = replace(NODE, plan=plan, state=state, verified=True)
            self.assertIn('实测日本',[v[0] for v in self.draw(row)])
            moved = replace(row,region='英国')
            self.assertIn('英国',[v[0] for v in self.draw(moved)])
        off = replace(NODE,plan=(),state='未启用',region='英国',verified=True)
        self.assertIn('英国 · 未启用',[v[0] for v in self.draw(off)])

    def test_probe_states(self):
        for delay, probe, value in [(0, 'failed', '失败'), (0, '', '超时'), (82, '', '82 ms')]:
            item = replace(NODE, state='可切换', delay=delay, probe=probe)
            self.assertCountEqual([x[0] for x in self.draw(item)], [NODE.name, value])
            self.assertEqual(item.state, '可切换')

    def test_available_row_keeps_region_and_reference_without_duplicate_state(self):
        item = replace(NODE, name='Tokyo 09', state='可切换', delay=1234, probe='shared-success')
        for scale in (1, 1.5, 2):
            lines = self.draw(item, 180, scale, True)
            self.assertCountEqual([line[0] for line in lines], ['Tokyo 09', '日本', '≈ 1234 ms'])
        for state in ('池外', '本组锁定', '其他组', '未加载', '上次读取'):
            row = replace(NODE, state=state)
            self.assertIn(state, [line[0] for line in self.draw(row)])
        self.assertEqual(replace(NODE, plan=()).display_meter, '—')

    def test_quality_samples_do_not_describe_live_delay(self):
        from main import App
        from quality import quality_score

        labels = App._node_quality_labels
        fail = {'status': 'timeout'}
        ok = {'status': 'success', 'delay': 10}
        self.assertEqual(labels(quality_score([], 1000)), ('', '—'))
        self.assertEqual(labels(quality_score([ok, fail], 1000)), ('', '样本 2/3'))
        self.assertEqual(labels(quality_score([fail] * 3, 1000)), ('初评 0 分', '0分 不可用'))
        self.assertEqual(labels(quality_score([ok] * 5, 1000))[0], '质量 100 分')
        self.assertEqual(labels(quality_score([ok] * 5, 1000, now=100000)), ('', '评分待更新'))

    def test_display_titles_preserve_identity_and_disambiguate_duplicates(self):
        from all_nodes import node_source_titles, origin, source_titles

        items = [dict(name='星港节点', number=1), dict(name='同名', number=2),
                 dict(name='同名', number=3)]
        alias = '日本 〔2〕'
        app = SimpleNamespace(independent=True, data={alias: {'rw-source': '旧名 · 2'}},
                              backend=SimpleNamespace(sources=SimpleNamespace(items=items)))
        self.assertEqual(source_titles(app), {'星港节点 · 1': '星港节点',
                                             '同名 · 2': '#2 同名', '同名 · 3': '#3 同名'})
        self.assertEqual(node_source_titles(app, [alias]), {alias: '#2 同名'})
        self.assertEqual(origin(app, alias), '同名 · 2')
        self.assertEqual(app.data[alias]['rw-source'], '旧名 · 2')
        app.independent = False
        self.assertEqual(node_source_titles(app, [alias]), {alias: '旧名 · 2'})

    def test_table_captions_keep_token_star_and_focus(self):
        from all_nodes import AllNodes

        table = Mock()
        table.get_children.return_value = ()
        table.focus.return_value = 'old'
        table.insert.side_effect = ['group', 'new']
        pane = SimpleNamespace(table=table, _tree_view=None, single_source=None, _layout=Mock(),
                               local=True, lookup={'old': NODE.token})
        head = replace(HEAD, name='星港节点')
        row = replace(NODE, state='可切换', star=True)
        AllNodes._render_table(pane, ((head, (row,)),), True)
        self.assertEqual(table.insert.call_args.kwargs['values'],
                         (row.name, head.name, '日本', '未测速', '', '★'))
        self.assertEqual(pane.lookup['new'], NODE.token)
        table.focus.assert_called_with('new')
        table.selection_set.assert_called_once_with('new')
        pane._layout.fit.assert_called_once_with(single=True)
        pane._layout.fit_labels.assert_called_once_with()

    def test_fold_and_keyboard_targets(self):
        for compact, height in ((True, 60), (False, 68)):
            rows, _ = positions(((HEAD, (NODE,)),), 340, compact)
            self.assertEqual(rows[1][1]-rows[1][0], height)
        folded = replace(HEAD, state='folded')
        rows, _ = positions(((folded, ()),), 340, False)
        self.assertEqual(len(rows), 1)
        grid = SimpleNamespace(rows=rows, local=True, cursor_token=HEAD.token,
                               _layout_key=(340, 160), _positions={HEAD.token: (0, 0)},
                               _visible=lambda token: True, command=Mock())
        CardBrowser._key(grid, SimpleNamespace(keysym='Return', state=0))
        grid.command.assert_called_once_with('fold', HEAD.token)
