"""Offline grouping and rollback with isolated encrypted files, no controller or GUI."""
import base64
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from inventory_grid import Entry
from monitor import Settings
from subscription_strip import tiles
from . import flcache, sources
from .backend import Backend
from .desktop import Desktop
from .policy_scope import GROUPS, staged_groups, tag_changes, verify_pins
from .poolset import outline, prepare
from .source_groups import presentation, wg_nodes
from .sources import Problem, Sources


def wg(i, name=None):
    def fixture(n):
        return base64.b64encode(bytes([n])*32).decode()
    return {'name':name or f'节点 {i}', 'type':'wireguard', 'server':f'192.0.2.{i}',
            'port':45000+i, 'ip':f'10.0.0.{i}', 'private-key':fixture(i),
            'public-key':fixture(100+i), 'reserved':[1,2,i], 'udp':True, 'mtu':1320}


def payload(*nodes):
    return json.dumps({'proxies':list(nodes)}, ensure_ascii=False).encode()


def inspect(raw, *_):
    return [row['name'] for row in json.loads(raw)['proxies']]


class SourceGrouping(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.b = Backend.__new__(Backend)
        self.b.root, self.b.core, self.b._fetch_cooldowns = self.root, None, {}
        self.s = self.b.sources = Sources(self.root)
        self.inspect = self.enterContext(patch('standalone.backend.inspect', side_effect=inspect))
        self.fetch = self.enterContext(patch('standalone.backend.fetch', side_effect=AssertionError('offline')))
        self.settings = Settings()

    def save(self, i, *nodes, local=False):
        label = '同名配置'
        url = '' if local else f'https://fixture.invalid/{i}?token=private'
        common = (11 if local else i,label,not local,1,b'',{},False)
        snapshot = (flcache.FileSnapshot(*common,f'{i:064x}',f'{i:032x}',label,root_key='a'*64)
                    if local else flcache.Snapshot(*common,root_key='a'*64))
        return self.s.save(label,url,payload(*nodes),'',inspect,snapshot=snapshot,activate=False)

    def disk(self):
        return {p.name:p.read_bytes() for p in self.s.folder.iterdir()}

    def test_dedicated_wg_subscription_with_no_other_cache(self):
        owner = self.save(13,wg(1),wg(2))
        s = Sources(self.root)
        self.assertEqual(s.source_groups.hosted, {(owner['id'],'节点 1'),(owner['id'],'节点 2')})
        self.assertIn('自建',next(tiles(s)).note)
        self.assertFalse(s.source_groups.owners)

    def test_complete_matches_fold_across_profile_ids_without_rewriting_legacy_locks(self):
        a = self.save(11,wg(6))
        self.save(12,wg(7))
        owner = self.save(13,wg(1),wg(2))
        local = self.save(14,wg(1,'旧名'),local=True)
        second = self.save(15,wg(2),local=True)
        selected = [a['id'],local['id'],owner['id'],second['id']]
        self.b.mix_sources(selected,{str(owner['id']):['节点 1']},self.settings)
        pin = '旧名 〔4〕'
        self.s.remember({GROUPS[0]:pin})
        locked = replace(self.settings,group_policies=tag_changes(
            self.settings,{GROUPS[0]:dict(pinned_node=pin)},self.s))
        before = self.disk()
        store = Sources(self.root)
        view = store.source_groups
        self.assertEqual(view.owners, {local['id']:owner['id'],second['id']:owner['id']})
        self.assertEqual(len(store.display_items),3)
        self.assertEqual(len(list(tiles(store))),3)
        self.assertEqual(len(store.summary().others),2)
        self.assertEqual(len(view.hidden(selected,store.mix['excluded'])),2)
        original = (local['id'],'旧名')
        self.assertNotIn(original,view.hidden(selected,store.mix['excluded'],[original]))
        self.assertEqual(outline(store.items,store.selected,store.mix['excluded'])[1][pin],original)
        verify_pins(locked,store)
        target, packets = prepare(store,store.mix)
        self.assertEqual(target['id'],a['id'])
        self.assertEqual(packets[1][2],payload(wg(1,'旧名')))
        self.assertEqual(self.disk(),before)

    def test_same_label_different_key_options_and_ambiguous_owner_never_fold(self):
        self.save(11,wg(1),wg(2))
        self.save(12,wg(2))
        self.save(13,wg(2),local=True)
        for n, diff in enumerate([{'private-key':wg(3)['private-key']},{'public-key':wg(3)['public-key']},
                                  {'reserved':[4,5,6]}, {'udp':False}, {'mtu':1420}, {'server':'192.0.2.8'},
                                  {'port':1}, {'dns':['192.0.2.9']}],14):
            self.save(n,{**wg(1),**diff},local=True)
        self.save(24,wg(1),wg(3),local=True)
        self.assertFalse(self.s.source_groups.owners)
        self.assertEqual(len(self.s.display_items),len(self.s.items))

    def test_manual_group_is_reversible_no_dedup_no_priority_or_mix_change(self):
        owner = self.save(11,wg(1),wg(2))
        child = self.save(12,{**wg(1),'mtu':1450},local=True)
        self.b.mix_sources([owner['id'],child['id']],{str(owner['id']):['节点 1']},self.settings)
        before = self.s.mix
        original = self.s.read(child)
        self.s.group_provider(child,owner)
        store = Sources(self.root)
        local = store.items[1]
        self.assertEqual(store.display_items,[owner])
        self.assertEqual(store.display_groups.owner(local['id']),owner['id'])
        self.assertEqual(presentation(store).owner(local['id']),local['id'])
        for view in (store.display_groups, presentation(store), staged_groups(store)):
            self.assertFalse(view.copies)
            self.assertFalse(view.aliases)
        self.assertFalse(store.display_groups.hidden(store.selected,store.mix['excluded']))
        self.assertEqual(store.read(local),original)
        self.assertEqual(store.mix,before)
        self.assertIn('已选 2 个 · 共 3 条',next(tiles(store)).detail)
        token = local['id'],'节点 1'
        row = Entry(token,token[1],'','',None,'',True,False,False,self_hosted=True,local_number=2)
        self.assertEqual(row.caption,'自建 #2 · 节点 1')
        self.assertEqual(row.token,token)
        store.group_provider(local,None)
        self.assertEqual(Sources(self.root).display_items,[owner,child])
        with self.assertRaises(Problem):
            store.group_provider(owner,child)

    def test_legacy_index_waits_for_all_profiles_before_inferring_unique_owner(self):
        first = self.save(11,wg(1))
        second = self.save(12,wg(1))
        local = self.save(13,wg(1),local=True)
        rows = [dict(row) for row in self.s.items]
        rows[1].pop('names')
        self.s.commit(rows,first['id'])
        store = Sources(self.root)
        self.assertFalse(store.source_groups.owners)
        self.assertNotIn(second['blob'],store._wg_evidence)
        self.b.sources = store
        self.b.index_names()
        self.assertFalse(store.source_groups.owners)
        self.assertIn((second['id'],'节点 1'),store.source_groups.hosted)
        store.delete(second)
        self.assertEqual(store.source_groups.owners,{local['id']:first['id']})

    def test_prospective_groups_are_private_until_commit_and_discarded_on_failure(self):
        owner = self.save(11,wg(3))
        child = self.save(12,wg(1,'旧名称'),local=True)
        self.b.mix_sources([owner['id'],child['id']],{},self.settings)
        current = self.s.source_groups
        old_disk, old_cache = self.disk(), dict(self.s._wg_evidence)
        raw = payload(wg(3),wg(1))
        expected = {child['id']:owner['id']}
        staged = []
        def install(item, data, publish):
            self.assertIs(self.s.source_groups,current)
            self.assertFalse(self.s.source_groups.owners)
            self.assertEqual(self.s._wg_evidence[item['blob']],wg_nodes(data,item['names']))
            view = staged_groups(self.s,(item,data))
            self.assertEqual(view.owners,expected)
            staged.append(view)
            if len(staged) == 1:
                raise Problem('取消安装')
            publish({})
            self.assertEqual(self.s.source_groups,view)

        def update():
            return self.s.save('', '', raw, '', inspect, old=owner, install=install)

        with self.assertRaisesRegex(Problem,'取消安装'):
            update()
        self.assertEqual(self.disk(),old_disk)
        self.assertEqual(self.s._wg_evidence,old_cache)
        self.assertIs(self.s.source_groups,current)
        fresh = update()
        self.assertEqual(Sources(self.root).source_groups,staged[-1])
        undo = self.b.preview_update(fresh,self.settings,rollback=True)
        self.b.apply_update(fresh,undo,self.settings)
        self.assertEqual(Sources(self.root).source_groups,current)

    def test_alias_merge_depth_and_ambiguous_yaml_are_rejected_before_expansion(self):
        from .source_groups import UniqueLoader
        import yaml
        raw = b'proxies:\n - &base {type: wireguard, name: one}\n - {<<: *base, name: two}\n'
        bomb = b'x: &x [x]\ny: &y [*x,*x]\nz: &z [*y,*y]\nproxies: [*z,*z]\n'
        for doc in (raw,bomb,b'proxies: &loop [*loop]',b'v: '+b'['*45+b']'*45,b'a: 1\na: 2'):
            with self.assertRaises(ValueError):
                yaml.load(doc,Loader=UniqueLoader)
            self.assertFalse(wg_nodes(doc,['one']))
        reject = Mock(side_effect=AssertionError('unexpected engine inspection'))
        with self.assertRaisesRegex(Problem,'别名'):
            self.s.save('来源','',bomb,'',reject)
        reject.assert_not_called()
        self.assertFalse(self.s.items)
        old = self.save(11,wg(1))
        legacy = dict(old)
        legacy.pop('blob_sha256')
        legacy.pop('names')
        self.s.commit([legacy],old['id'])
        self.s.file(old).write_bytes(sources.seal(b'https://fixture.invalid/old\0'+bomb))
        before = self.disk()
        with self.assertRaisesRegex(Problem,'别名'):
            self.b.index_names()
        self.inspect.assert_not_called()
        self.assertEqual(self.disk(),before)

    def test_hidden_provider_can_roll_back_only_its_own_copy(self):
        owner = self.save(11,wg(1),wg(2))
        first = self.save(12,wg(1),local=True)
        old = self.save(13,wg(3),local=True)
        choice = flcache.FileSnapshot(11,old['name'],False,2,b'',{},False,
                                      old['provider_key'],'1'*32,root_key=old['cache_root'])
        data = payload(wg(2))
        with patch.object(flcache,'read',return_value=(choice,'',data)):
            review = self.b.preview_update(old,self.settings,choice=choice)
            child = self.b.apply_update(old,review,self.settings,choice=choice)
        self.assertEqual(self.s.display_items,[owner])
        anchor = SimpleNamespace(winfo_rootx=lambda:0,winfo_rooty=lambda:0,winfo_height=lambda:0)
        screen = SimpleNamespace(backend=self.b,root=None,s=self.settings,local_task='',
                                 _review=lambda:owner,replace_file_btn=anchor,_work=Mock(),
                                 _local_view=Mock(),_review_update=Mock())
        with patch('standalone.desktop.tk.Menu') as menu:
            Desktop._update_file(screen)
            commands = [c.kwargs for c in menu.return_value.add_command.call_args_list]
        undo, = [c for c in commands if c['label'].startswith('回退副本')]
        self.assertIn('#3 ',undo['label'])
        undo['command']()
        screen._review_update.assert_called_once_with(child,rollback=True)
        review = self.b.preview_update(child,self.settings,rollback=True)
        with patch('standalone.desktop.messagebox.askyesno',return_value=True):
            Desktop._confirm_local_update(screen,child,None,review=review)
        self.assertEqual(screen._work.call_args.kwargs['refresh_target'],child)
        restored = screen._work.call_args.args[2]()
        self.assertEqual(self.s.read(restored)[1],payload(wg(3)))
        self.assertEqual(self.s.items[:2],[owner,first])
        self.assertEqual(self.s.display_items,[owner,restored])
        undo['command']()
        screen._review_update.assert_called_once()
        screen._local_view.assert_called_once()
        self.fetch.assert_not_called()

    def update_payload(self, raw):
        self.fetch.side_effect = None
        self.fetch.return_value = (raw,'total=100')

    def test_preview_cancel_confirm_restart_rollback_and_no_second_download(self):
        old = self.save(11,wg(1),wg(2),wg(3))
        before = self.disk()
        new_raw = payload(wg(1),{**wg(2),'udp':False},wg(4))
        self.update_payload(new_raw)
        review = self.b.preview_update(old,self.settings)
        self.assertEqual((review.removed,review.added,review.changed_wg),(1,1,1))
        self.assertNotIn('private',repr(review)+review.describe(old))
        screen = SimpleNamespace(backend=self.b,root=None,s=self.settings,_work=Mock())
        with patch('standalone.desktop.messagebox.askyesno',return_value=False) as ask:
            Desktop._confirm_local_update(screen,old,None,review=review)
        self.assertEqual(ask.call_args.kwargs['default'],'no')
        screen._work.assert_not_called()
        self.assertEqual(self.disk(),before)
        fresh = self.b.apply_update(old,review,self.settings)
        self.fetch.assert_called_once()
        self.assertEqual(self.s.read(fresh)[1],new_raw)
        self.assertEqual(self.s.previous_version(fresh),payload(wg(1),wg(2),wg(3)))
        self.assertNotIn(wg(1)['private-key'].encode(),b''.join(self.disk().values()))
        self.b.sources = Sources(self.root)
        undo = self.b.preview_update(fresh,self.settings,rollback=True)
        restored = self.b.apply_update(fresh,undo,self.settings)
        self.fetch.assert_called_once()
        self.assertEqual(restored['id'],old['id'])
        self.assertEqual(restored['usage'],old['usage'])
        self.assertEqual(self.b.sources.read(restored)[1],payload(wg(1),wg(2),wg(3)))
        self.assertEqual(len(list(self.s.folder.glob('*.previous'))),1)
        self.assertEqual(self.b.sources.previous_version(restored),new_raw)

    def test_preflight_rejects_removed_lock_stale_selection_and_silent_removal(self):
        old = self.save(11,wg(1),wg(2))
        before = self.disk()
        self.update_payload(payload(wg(2)))
        lock = replace(self.settings, group_policies={GROUPS[0]:{'pinned_node':'节点 1'}})
        with self.assertRaisesRegex(Problem,'锁定'):
            self.b.preview_update(old,lock)
        with self.assertRaisesRegex(Problem,'预检'):
            self.b.add(old=old)
        self.assertEqual(self.disk(),before)
        review = self.b.preview_update(old,self.settings)
        self.save(12,wg(3))
        before = self.disk()
        with self.assertRaises(Problem):
            self.b.apply_update(old,review,self.settings)
        self.assertEqual(self.disk(),before)

    def test_backup_write_failure_and_damaged_rollback_leave_current_subscription(self):
        old = self.save(11,wg(1))
        self.update_payload(payload(wg(1),wg(2)))
        before = self.disk()
        atomic = sources.atomic
        def fail_backup(path, data):
            if path.suffix == '.previous':
                raise OSError('full')
            atomic(path,data)
        review = self.b.preview_update(old,self.settings)
        with patch.object(sources,'atomic',side_effect=fail_backup), self.assertRaises(OSError):
            self.b.apply_update(old,review,self.settings)
        self.assertEqual(self.disk(),before)
        fresh = self.b.apply_update(old,review,self.settings)
        self.s.file(fresh).with_suffix('.previous').write_bytes(b'corrupt')
        before = self.disk()
        with self.assertRaises(Problem):
            self.b.preview_update(fresh,self.settings,rollback=True)
        self.assertEqual(self.disk(),before)
        self.assertEqual(self.s.read(fresh)[1],payload(wg(1),wg(2)))
