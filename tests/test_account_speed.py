import tempfile,time,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
import numpy as np

from coc_bot.accounts.navigation import AccountNavigator,SwitchNotReady,saved_switch,verify_session
from coc_bot.accounts.handoff import VerifiedHandoff
from coc_bot.runtime.device_lease import DeviceLease


class AccountSpeedTests(unittest.TestCase):
    def card(self,name='Target',point=(1570,600)):
        return {'name':name,'game_name':'','hall':12,'point':point}

    def nav(self):
        session=SimpleNamespace(capture=Mock(),input=Mock())
        session.capture.screenshot.return_value=np.zeros((1048,1853,3),np.uint8)
        return AccountNavigator(session)

    def test_visible_target_uses_the_stable_viewport_without_full_discovery(self):
        n=self.nav();n.chooser=Mock();n.saved_cards=Mock();n.chooser_top=Mock();n.stable_cards=Mock()
        n._chooser_observation=(object(),[self.card()])
        self.assertEqual(n.target_card({'name':'Target'}),self.card())
        n.saved_cards.assert_not_called();n.chooser_top.assert_not_called();n.stable_cards.assert_not_called()

    def test_missing_target_relocates_after_scrolling_and_duplicate_visible_names_block(self):
        n=self.nav();n.chooser=Mock();n.chooser_top=Mock();n.scroll_cards=Mock()
        n._chooser_observation=(object(),[self.card('Other')])
        target=self.card(point=(1570,720))
        n.stable_cards=Mock(side_effect=[(object(),[self.card('Other')]),(object(),[target])])
        self.assertEqual(n.target_card({'name':'Target'}),target);n.scroll_cards.assert_called_once()
        n._chooser_observation=(object(),[self.card(),self.card(point=(1570,720))])
        with self.assertRaisesRegex(ValueError,'duplicate'):n.target_card({'name':'Target'})
        n.input.tap.assert_not_called()

    def test_identical_pixels_reuse_name_ocr_but_changed_chooser_or_resolution_does_not(self):
        n=self.nav();image=n.frame();moved=image.copy();moved[600,1500]=255
        with patch('coc_bot.accounts.navigation.find',return_value=(1,1)),\
             patch('coc_bot.accounts.navigation.picker_rows',return_value=[self.card()]) as parse:
            self.assertEqual(n._read_cards(image),n._read_cards(image.copy()))
            self.assertEqual(parse.call_count,1)
            n._read_cards(moved);self.assertEqual(parse.call_count,2)
            n._read_cards(np.zeros((720,1280,3),np.uint8));self.assertEqual(parse.call_count,3)
        with patch('coc_bot.accounts.navigation.find',return_value=None):
            with self.assertRaisesRegex(ValueError,'not visible'):n._read_cards(image)

    def test_chooser_requires_two_stable_frames_but_only_one_identical_ocr_parse(self):
        n=self.nav()
        with patch('coc_bot.accounts.navigation.find',return_value=(1,1)),\
             patch('coc_bot.accounts.navigation.picker_rows',return_value=[self.card()]) as parse,\
             patch('coc_bot.accounts.navigation.interrupted_sleep',return_value=False):
            n.chooser()
        self.assertEqual(n.capture.screenshot.call_count,2);self.assertEqual(parse.call_count,1)
        self.assertFalse(n._same_cards([self.card()],[self.card(point=(1570,620))]))
        self.assertFalse(n._same_cards([self.card()],[self.card()|{'hall':13}]))

    def test_wrong_loaded_identity_still_blocks_switch(self):
        n=self.nav();n.target_card=Mock(return_value=self.card());n.identity=Mock(return_value={'tag':'#OTHER'})
        n.tap=Mock();n.button=Mock()
        with patch('coc_bot.progression.home.recover_home_overlay',return_value=False),\
             patch('coc_bot.vision.battle_menu.home_build_control_visible',return_value=True):
            n.session.navigator=Mock()
            with self.assertRaisesRegex(ValueError,'different account'):n.switch({'selector':'Target','tag':'#PYLQG'})
        n.button.assert_not_called()

    def test_interrupted_switch_reconciles_the_live_tag_before_any_retry(self):
        store = Mock()
        store.load.return_value = {'active':'a','pending':{'kind':'switch','previous':'a','target':'b'}}
        accounts = {key:{'id':key,'tag':'#'+key,'nickname':key} for key in 'ab'}
        store.account.side_effect = accounts.get
        for live_tag, selections in [('#a',2), ('#b',1), ('#c',1)]:
            with self.subTest(live_tag=live_tag):
                nav = Mock()
                nav.switch.side_effect = [SwitchNotReady('loading'), {'tag':'#b'}]
                nav.identity.return_value = {'tag':live_tag}
                if live_tag == '#c':
                    with self.assertRaisesRegex(ValueError, 'Unexpected village'):
                        saved_switch(nav, store)
                else:
                    self.assertEqual(saved_switch(nav, store)['tag'], '#b')
                nav.identity.assert_called_once_with(accounts['b'])
                self.assertEqual(nav.switch.call_count, selections)

    def test_loading_relaunch_requires_stable_frames_clear_journals_and_only_runs_once(self):
        nav = self.nav()
        nav.session.navigator = Mock()
        nav.session.app = Mock()
        nav.session.config = SimpleNamespace(dry_run=False)
        store = Mock()
        store.load.return_value = {'active':'a','pending':{'kind':'switch','previous':'a','target':'b'}}
        nav.switch_profiles = (store, ('a','b'))
        nav.switch_restart_safe = Mock(return_value=False)
        classifier = nav.session.navigator.classifier
        classifier.looks_like_live_replay.return_value = False
        classifier.looks_like_surrender_dialog.return_value = False
        classifier._template_visible.return_value = True
        frame = nav.frame()
        nav.capture.native_pair.return_value = True
        nav.capture.screenshot.return_value = frame.copy()
        with patch('coc_bot.accounts.navigation.time.monotonic', return_value=0) as clock:
            self.assertTrue(nav.waiting_for_switch(frame))
            clock.return_value = 46
            with self.assertRaisesRegex(SwitchNotReady, 'unfinished action'):
                nav.waiting_for_switch(frame)
            nav.session.app.force_stop.assert_not_called()
            nav.switch_restart_safe.return_value = True
            changed = np.full_like(frame, 255)
            clock.return_value = 48
            nav.waiting_for_switch(changed)
            nav.session.app.force_stop.assert_not_called()
            clock.return_value = 100
            nav.capture.screenshot.return_value = changed.copy()
            nav.waiting_for_switch(changed)
            clock.return_value = 160
            nav.waiting_for_switch(changed)
        nav.session.app.force_stop.assert_called_once()
        nav.session.app.launch.assert_called_once()

    def test_stop_prevents_cached_chooser_reads_and_cached_button_taps(self):
        n=self.nav();n.stop=lambda:True
        with self.assertRaises(ValueError):n._read_cards(np.zeros((1048,1853,3),np.uint8))
        with patch('coc_bot.accounts.navigation.find',return_value=(1,1)):
            with self.assertRaises(ValueError):n.button('menu_close',frame=object())
        n.input.tap.assert_not_called()

    def test_tag_relaunch_refuses_unsafe_or_changed_switches(self):
        from coc_bot.accounts.navigation import TagConflict
        from coc_bot.vision.screens import ScreenType
        intent = {'kind': 'switch', 'previous': 'a', 'target': 'b'}
        for case in ('battle', 'covered', 'chooser', 'unknown', 'pending', 'changed', 'stop'):
            with self.subTest(case=case):
                nav = self.nav()
                nav.session.app = Mock()
                nav.session.navigator = Mock()
                store = Mock()
                store.account.side_effect = {'a': {'tag': '#PYLQG'}, 'b': {'tag': '#YQGRJPC2L'}}.get
                store.load.return_value = {'active': 'a', 'pending': None if case == 'changed' else intent}
                nav.switch_profiles = (store, ('a', 'b'))
                nav.switch_restart_safe = Mock(return_value=case != 'pending')
                classifier = nav.session.navigator.classifier
                classifier.classify.side_effect = [ScreenType.SETTINGS,
                    ScreenType.BATTLE if case == 'battle' else ScreenType.SETTINGS]
                def find(frame, key, bounds):
                    if key == 'switch_heading':
                        return case == 'chooser'
                    return not (case == 'covered' and key == 'id_switch')
                nav.stop = lambda: case == 'stop'
                conflict = TagConflict('#P9C02GJ89' if case == 'unknown' else '#YQGRJPC2L')
                with patch('coc_bot.accounts.navigation.find', side_effect=find):
                    if case in ('pending', 'changed', 'stop'):
                        with self.assertRaisesRegex(ValueError, 'unfinished|changed|stopped'):
                            nav.recover_tag_conflict(conflict, intent)
                    else:
                        self.assertFalse(nav.recover_tag_conflict(conflict, intent))
                nav.session.app.force_stop.assert_not_called()
                nav.session.app.launch.assert_not_called()


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.config=SimpleNamespace(account_tag='#PYLQG',data_dir=Path(self.temp.name),adb_device='offline-speed-test')

    def proof(self,lease,**kw):
        return VerifiedHandoff(self.config.account_tag,self.config.data_dir,self.config.adb_device,lease,**kw)

    def test_proof_is_one_use_and_cannot_survive_lease_release(self):
        with DeviceLease(self.config.adb_device) as lease:
            proof=self.proof(lease);self.assertTrue(proof.consume(self.config));self.assertFalse(proof.consume(self.config))
            expired=self.proof(lease,issued_at=time.monotonic()-31)
            self.assertFalse(expired.consume(self.config));released=self.proof(lease)
        self.assertFalse(released.consume(self.config))

    def test_wrong_device_profile_tag_or_thread_cannot_reuse_identity(self):
        with DeviceLease(self.config.adb_device) as lease:
            for field,value in [('adb_device','other'),('account_tag','#OTHER'),('data_dir',Path(self.temp.name)/'other')]:
                config=SimpleNamespace(**(vars(self.config)|{field:value}))
                self.assertFalse(self.proof(lease).consume(config))
            self.assertFalse(self.proof(lease,thread=-1).consume(self.config))

    def test_fresh_proof_uses_current_village_frame_instead_of_repeating_tag_navigation(self):
        session=SimpleNamespace(config=self.config,capture=Mock(),navigator=Mock(),input=Mock())
        session.navigator.classifier._open_chat_icon_visible.return_value=True
        with DeviceLease(self.config.adb_device) as lease:
            session._verified_handoff=self.proof(lease)
            with patch('coc_bot.vision.battle_menu.home_build_control_visible',return_value=True),\
                 patch.object(AccountNavigator,'identity') as identity:
                verify_session(session)
                identity.assert_not_called();session.capture.screenshot.assert_called_once()
            self.assertNotIn('_verified_handoff',session.__dict__)

    def test_changed_screen_falls_back_to_the_complete_independent_identity_check(self):
        session=SimpleNamespace(config=self.config,capture=Mock(),navigator=Mock(),input=Mock())
        session.navigator.classifier._clan_chat_anchor_visible.return_value=False
        with DeviceLease(self.config.adb_device) as lease:
            session._verified_handoff=self.proof(lease)
            with patch('coc_bot.vision.battle_menu.home_build_control_visible',return_value=False),\
                 patch.object(AccountNavigator,'identity',return_value={'tag':'#PYLQG'}) as identity,\
                 patch.object(AccountNavigator,'button') as close:
                verify_session(session)
                identity.assert_called_once();close.assert_called_once()
