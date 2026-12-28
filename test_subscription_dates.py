"""Pure subscription projections. No Tk root, local catalog, file or network access."""
from dataclasses import asdict
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from landing import snapshot, usage_line
from overview_state import ProfileLine
from standalone.source_groups import SourceGroups
from standalone.sources import Sources, usage
from subscription_strip import SubscriptionStrip, Tile, preview_window, profile_tiles, tiles, visible
from subscription_summary import Profile, Subscription, Subscriptions, parse_subscription


MONTH_START = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
GIB = 2**30


def source(key, name, report):
    return dict(id=key, name=name, number=key, count=1, blob=str(key), web=True, usage=report)


def catalog(*items):
    store = SimpleNamespace(items=items, selected=tuple(i['id'] for i in items),
                            active=items[0], mix={}, source_groups=SourceGroups())
    app = SimpleNamespace(backend=SimpleNamespace(sources=store, core=None),
                          local_task='', connection_loss='')
    return store, snapshot(app)


class SubscriptionDates(unittest.TestCase):
    def test_compact_catalog_keeps_dates_readable_and_all_sources_reachable(self):
        rows = tuple(Tile(i, f'订阅 {i}', i == 0, '', '', None) for i in range(7))
        self.assertEqual(preview_window((), None, 616, 158), ((), 0, None, None))
        self.assertEqual(preview_window(rows[:3], 2, 616, 158), (rows[:3], 0, None, None))
        self.assertEqual(preview_window(rows[:3], 2, 620, 175), (rows[:3], 0, None, None))
        self.assertEqual(preview_window(rows[:3], 2, 616, 208), (rows[1:3], 32, 0, None))
        for width, longest in ((616, 158), (760, 208), (1400, 120), (616, 700)):
            for index, start in ((2, 6), (3, 0)):
                seen, current = set(), start
                for _ in rows:
                    page = preview_window(rows, current, width, longest)
                    self.assertIn(rows[current], page[0])
                    seen.update(row.identity for row in page[0])
                    current = page[index]
                    if current is None:
                        break
                self.assertIsNone(current)
                self.assertEqual(seen, set(range(len(rows))))

    def test_side_preview_uses_only_its_visible_button_and_accepts_id_zero(self):
        strip = SimpleNamespace(disabled=False, winfo_height=lambda: 113, hits={2: (34, 290)},
                                _edges={0: (0, 35, 26, 79)}, reviewed=2, command=lambda k: calls.append(k))
        calls = []
        strip._hit = lambda event: SubscriptionStrip._hit(strip, event)
        click = SimpleNamespace(x=13, y=60)
        self.assertIsNone(strip._hit(SimpleNamespace(x=13, y=10)))
        self.assertEqual(strip._hit(SimpleNamespace(x=56, y=10)), 2)
        strip.pressed = strip._hit(click)
        SubscriptionStrip._release(strip, click)
        self.assertEqual(calls, [0])
        strip.disabled = True
        self.assertIsNone(strip._hit(click))

    def test_file_providers_share_one_home_summary_without_borrowing_any_date(self):
        web = source(1, '日常', {'expires': MONTH_START})
        files = [dict(source(k, f'Local{k}', {}), web=False, provider_key=str(k)) for k in range(2,14)]
        store, home = catalog(web, *files)
        self.assertEqual(home.name, '1 份订阅 · 12 个本地来源')
        self.assertEqual(home.expires, '')
        store.display_groups = SourceGroups()
        store.data = {'items':store.items, 'active':1, 'mix':{'ids':store.selected}}
        summary = Sources.summary(store)
        self.assertEqual(summary.current.usage.expires, MONTH_START)
        self.assertEqual(len(summary.others), 1)
        self.assertTrue(summary.others[0].local)
        self.assertIn('12 个本地来源', summary.others[0].name)
        store.data['active'] = 8
        local = Sources.summary(store)
        self.assertEqual(local.current.identity, 8)
        self.assertIsNone(local.active.expires)
        self.assertEqual(local.others[0].usage.expires, MONTH_START)
        self.assertEqual(catalog(*files)[1].name, '12 个本地来源')

    def test_month_boundary_and_self_hosted_label_are_not_a_date_kind(self):
        raw = dict(upload=0, download=GIB, total=2*GIB, expire=MONTH_START)
        report = parse_subscription(json.dumps(raw))
        header = usage('; '.join(f'{key}={value}' for key, value in raw.items()))
        self.assertEqual(asdict(report), header)
        item = source(1, 'AMAZON 自建', header)
        store, home = catalog(item)
        store.source_groups.hosted.add((1, 'node'))
        tile = next(tiles(store))
        classic = profile_tiles(Subscriptions(Profile(1, '普通订阅', report)))[0]
        local = datetime.fromtimestamp(MONTH_START).strftime('%Y-%m-%d %H:%M')
        self.assertEqual(home.expires, '订阅日期 ' + local[:10])
        self.assertEqual(home.expires, classic.note)
        self.assertEqual(tile.note, classic.note + ' · 自建')
        self.assertEqual((home.usage, home.fraction), ('已用 1/2 GiB', .5))
        self.assertIn(home.usage, tile.detail)
        self.assertEqual(classic.detail, home.usage)
        self.assertEqual(usage_line(dict(item, name='已改名')), usage_line(item))
        self.assertEqual(tile.hint, classic.hint)
        for text in (local, '本地时间', '可能', '流量重置', '有效期', '上报'):
            self.assertIn(text, tile.hint)

    def test_crossing_the_reported_time_does_not_infer_expiry_or_reset_counters(self):
        stamp = MONTH_START + 123456
        report = Subscription(3, 4, stamp)
        profile = Profile(1, '普通订阅', report)
        self.assertEqual(report.remaining(stamp-3*86400)[0], '3 天')
        self.assertEqual(report.remaining(stamp-1)[0], '不足 1 天')
        for now in (stamp, stamp+1, stamp+90*86400):
            row = ProfileLine.describe(profile, now)
            self.assertEqual((row.remaining, row.tone), ('时间已过', 'muted'))
            self.assertEqual(row.deadline, report.date_text)
            self.assertEqual((row.usage, report.fraction), ('3 B / 4 B', .75))

    def test_invalid_or_unrenderable_dates_preserve_reported_traffic(self):
        for stamp in (None, 0, -1, True, '1', [], {}, float('inf'), float('nan'),
                      MONTH_START*1000, 10**100):
            with self.subTest(stamp=stamp):
                report = Subscription(1, 2, stamp)
                self.assertEqual(report.remaining(MONTH_START), ('未提供', '', 'muted'))
                self.assertEqual(usage_line(dict(web=True, usage=dict(used=1, total=2, expires=stamp))),
                                 ('已用 1/2 B', .5, ''))
                self.assertNotIn('有效期', report.hint())
        with patch('subscription_summary.datetime') as clock:
            clock.fromtimestamp.side_effect = OSError('platform time limit')
            valid = Subscription(1, 2, MONTH_START)
            self.assertEqual(valid.remaining(0), ('未提供', '', 'muted'))
            self.assertEqual(valid.compact(web=True), ('已用 1/2 B', .5, ''))

    def test_missing_traffic_is_distinct_from_zero_usage_and_unknown_quota(self):
        for info in (None, [], 'broken', {}, dict(total=0, used=0)):
            with self.subTest(info=info):
                self.assertEqual(usage_line(dict(web=True, usage=info)),
                                 ('暂无流量信息', None, ''))
        for used in (None, False, -1, float('nan'), 10**100):
            partial = Subscription(used, 20)
            self.assertEqual(partial.compact(web=True), ('用量未知 · 共 20 B', None, ''))
            self.assertEqual(partial.usage(), ('未提供', '共 20 B', 'muted'))
        self.assertEqual(Subscription(0, GIB).compact(web=True), ('已用 0 B/1 GiB', 0, ''))
        for total in (None, 0, -1, True, float('inf'), 10**100):
            self.assertEqual(Subscription(512, total).compact(web=True), ('已用 512 B', None, ''))
        dated = Subscription(None, GIB, MONTH_START)
        self.assertTrue(dated.compact(web=True)[2])
        self.assertNotIn('上报', dated.hint())
        self.assertEqual(usage_line(dict(web=False)), ('本地文件', None, ''))

    def test_headerless_refresh_keeps_last_report_without_claiming_fresh_usage(self):
        old = source(1, '自建', usage(f'upload=1; download=2; total=4; expire={MONTH_START}'))
        # Exercise the real metadata merge, keeping the commit entirely in memory.
        saved = {}
        store = SimpleNamespace(items=[old], data={'active': 1}, revision=0,
                                commit=lambda items, active, expected=None: saved.update(items=items, active=active))
        with patch('standalone.sources.time.time', return_value=MONTH_START + 60):
            fresh = Sources.refresh_metadata(store, old, '')
        self.assertEqual(saved['items'], [fresh])
        self.assertGreater(fresh['updated'], fresh['usage']['expires'])
        self.assertEqual(usage_line(fresh), usage_line(old))
        row = next(tiles(catalog(fresh)[0]))
        self.assertEqual(row.ratio, .75)
        self.assertIn('上次上报', row.hint)
        self.assertIn('可能滞后', row.hint)

    def test_overage_is_visible_even_when_rounding_masks_a_single_byte(self):
        self.assertNotIn('超额', Subscription(GIB, GIB).compact(web=True)[0])
        for used, expected in ((GIB+1, '超额 1 B'), (2*GIB, '已用 2/1 GiB · 超额')):
            report = Subscription(used, GIB)
            self.assertEqual(report.compact(web=True), (expected, 1., ''))
            self.assertEqual(report.usage()[2], 'danger')
            self.assertIn('超额', report.usage()[1])
            self.assertEqual(report.used, used)

    def test_mixed_home_and_preview_keep_each_subscriptions_own_date(self):
        first = source(1, '同名', usage(f'expire={MONTH_START}; upload=3; total=4'))
        second = source(2, '同名', {})
        store, home = catalog(first, second)
        self.assertEqual((home.fraction, home.expires), (None, ''))
        self.assertNotIn('到期', home.usage)
        rows = tuple(tiles(store))
        self.assertEqual(rows[0].badge, '主订阅')
        self.assertNotIn('主订阅',rows[0].note)
        self.assertEqual(rows[1].note, '未提供日期')
        preview = SimpleNamespace(rows=rows, reviewed=1)
        self.assertIn('上报', SubscriptionStrip.with_hint(preview, '预览'))
        preview.reviewed = 2
        self.assertEqual(SubscriptionStrip.with_hint(preview, '预览'), '预览')
        self.assertEqual(visible(rows, 2, 440, text_width=210), rows[1:])
        self.assertEqual(visible(rows, 2, 520, text_width=210), rows)


if __name__ == '__main__':
    unittest.main()
