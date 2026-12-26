"""Pure home projections only. No Tk interpreter, backend or stored subscriptions."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

from landing import Launch, distribution_actions, globe_size, region_cells
from overview import Dashboard, _live_catalog, _subscription_action
from overview_state import Overview, ProfileLine


REGIONS = (("日本", 7), ("香港", 5), ("美国", 3), ("英国", 2),
           ("新加坡", 2), ("德国", 1), ("其他", 1))
CATALOG = Launch(identity=(), sources=2, total=25, selected=21, regions=REGIONS,
                 name="示例", usage="暂无流量信息", fraction=None, expires="", task="",
                 live=True, port=0, owned=False, interrupted=False, draft=False)
MISSING = ("未提供", "", "muted")
HOME = Overview(lines=(), connected=True, paused=False, uptime="", automatic=0,
                connection="", system="", expiry=MISSING, usage=MISSING,
                fraction=None, quick="", independent=True)
PROFILE = ProfileLine("示例", "", "", "muted", "", "muted", False)


class HomeContinuityTests(unittest.TestCase):
    def test_catalog_survives_route_loading_but_stays_out_of_classic_and_offline(self):
        for connected in (False, True):
            model = replace(HOME, connected=connected)
            self.assertIs(_live_catalog(model, CATALOG), CATALOG)
            self.assertIsNone(_live_catalog(replace(model, independent=False), CATALOG))
            self.assertIsNone(_live_catalog(model, replace(CATALOG, live=False)))
            self.assertIsNone(_live_catalog(model, replace(CATALOG, sources=0)))
            self.assertIsNone(_live_catalog(model, None))

    def test_card_keeps_its_own_hit_key_and_multiple_profile_expansion(self):
        single = replace(HOME, profiles=(PROFILE,))
        many = replace(single, profiles=(PROFILE, replace(PROFILE, name="第二份")))
        self.assertEqual(_subscription_action(replace(HOME, connected=False), CATALOG), "desk-profile")
        self.assertEqual(_subscription_action(single, CATALOG), "desk-profile")
        self.assertEqual(_subscription_action(many, CATALOG), "subscriptions")
        self.assertEqual(_subscription_action(replace(many, independent=False), None), "subscriptions")
        classic = replace(single, independent=False)
        self.assertEqual(_subscription_action(classic, None), "")
        local = replace(classic, profiles=(replace(PROFILE, local=True),))
        self.assertEqual(_subscription_action(local, None), "library")
        self.assertEqual(_subscription_action(replace(local, connected=False), None), "")

    def test_illustration_uses_the_same_breakpoint_and_bounded_sizes(self):
        for live in (False, True):
            self.assertEqual(globe_size(579.9, live=live), 0)
            sizes = {globe_size(w, live=live) for w in range(580, 1600)}
            self.assertEqual(sizes, {104, 148} if live else {172, 214})

    def test_only_live_distribution_needs_an_all_nodes_button(self):
        for right in (330, 562, 896):
            offline = distribution_actions(right, live=False)
            self.assertEqual([(k, label) for k, _, _, label in offline], [("desk-groups", "分组预选")])
            buttons = distribution_actions(right, live=True)
            self.assertEqual([(k, label) for k, _, _, label in buttons],
                             [("desk-nodes", "全部节点"), ("desk-groups", "策略组")])
            (_, x, width, _), (_, x2, width2, _) = buttons
            self.assertGreaterEqual(x, 150)
            self.assertLess(x+width, x2)
            self.assertLessEqual(x2+width2, right)

    def test_overflow_preserves_counts_and_exact_region_filters(self):
        self.assertEqual(region_cells((), 300), ())
        self.assertEqual(region_cells(REGIONS[:2], 300), (("日本", 7, ("日本",)), ("香港", 5, ("香港",))))
        for room, limit in ((318, 2), (555, 5), (1200, 6)):
            cells = region_cells(REGIONS, room)
            self.assertEqual(len(cells), limit)
            self.assertEqual(sum(count for _, count, _ in cells), CATALOG.selected)
            self.assertEqual(tuple(n for _, _, names in cells for n in names), tuple(n for n, _ in REGIONS))
            self.assertEqual(cells[-1][0], "其余")
            self.assertEqual(cells[-1][1], sum(v for _, v in REGIONS[limit-1:]))

    def test_same_region_slot_after_resize_cannot_retarget_a_held_click(self):
        key = "desk-region/1"

        def identity(room):
            names = region_cells(REGIONS, room)[1][2]
            state = SimpleNamespace(model=HOME, launch=CATALOG, region_links={key: names})
            return Dashboard._action_identity(state, key)

        self.assertNotEqual(identity(318), identity(555))
        self.assertEqual(identity(555), identity(1200))


if __name__ == "__main__":
    unittest.main()
