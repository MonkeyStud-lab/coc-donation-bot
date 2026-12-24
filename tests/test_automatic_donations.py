"""Offline native-control replay. No ADB connection or real game input."""
import shutil
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np
import yaml

from coc_bot.calibration.profiles import check_calibration
from coc_bot.bot import DonationBot
from coc_bot.config import load_config, profile_root
from coc_bot.control.automatic_donations import run_setup, use_manual_setup
from coc_bot.control.backups import list_backups, restore_backup
from coc_bot.control.calibration import Captures, calibration_revision, checklist
from coc_bot.control.settings import RevisionConflict
from coc_bot.donation.capacity_parser import RequestCapacity
from coc_bot.donation.chat_check import ChatCheckUnverified, peek_requests
from coc_bot.donation.chat_monitor import ChatMonitor
from coc_bot.donation.executor import DonationExecutor
from coc_bot.donation.icon_matcher import IconMatcher
from coc_bot.donation.inventory import InventorySlot
from coc_bot.donation.navigator import Navigator
from coc_bot.donation.resource_mode import elixir_is_selected
from coc_bot.vision.donation_interface import chat_areas, chat_tab, home_bubble, reference
from coc_bot.vision.screens import BotMode, ScreenClassifier, ScreenType

ROOT = Path(__file__).resolve().parents[1]
CARDS = ROOT / 'tests/fixtures/requests'


def chat(request=False):
    # Live control strips are separate from the reference captures. Replace
    # masked areas with neutral surfaces to avoid simulating battle silhouettes.
    frame = cv2.imread(str(CARDS / 'auto-chat-controls.png'))
    frame[74:965, :714] = [59, 56, 53]
    frame[:, 805:] = [83, 154, 97]
    if request:
        card = cv2.imread(str(CARDS / 'donor-chat-request.png'))
        frame[660:957, :692] = card[660:957, :692]
    return frame


def home():
    frame = np.full((1048, 1853, 3), [83, 154, 97], np.uint8)
    for name, x, y in [('chat_bubble', 53, 472), ('chat_build', 1650, 848)]:
        tile = reference(name)
        frame[y:y+tile.shape[0], x:x+tile.shape[1]] = tile
    return frame


def panel():
    return cv2.imread(str(CARDS / 'troop-only-open.png'))


def request_strip(name):
    frame = chat()
    frame[819:897, 32:650] = cv2.imread(str(CARDS / name))
    return frame


def jump_chat(y, x=44):
    frame = chat()
    badge = reference('chat_request_jump')
    h, w = badge.shape[:2]
    frame[y:y+h, x:x+w] = badge
    return frame


class Frames:
    def __init__(self, *frames, native=True):
        self.frames = list(frames)
        self.native = native

    def screenshot(self):
        return (self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]).copy()

    def native_pair(self, first, second):
        return self.native and first is not second


class AutomaticDonations(TestCase):
    def setUp(self):
        # Use only a temporary local device lock, even inside a CasaOS image.
        env = patch.dict('os.environ', {'COC_HOST_SOCKET': ''})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        shutil.copytree(ROOT / 'config', root / 'config')
        default = root / 'config/default.yaml'
        defaults = yaml.safe_load(default.read_text(encoding='utf-8'))
        defaults['adb']['device'] = 'offline-auto-test'
        default.write_text(yaml.safe_dump(defaults), encoding='utf-8')
        self.addCleanup(profile_root.reset, profile_root.set(root))
        self.path = root / 'data/calibrated.yaml'
        self.cancel = threading.Event()
        self.input = Mock()
        self.input.client.stop_check = self.cancel.is_set
        self.session = SimpleNamespace(
            config=load_config(),
            capture=Frames(chat()), input=self.input,
        )
        self.config = replace(self.session.config, automatic_donations=True, frame_width=1853,
                              frame_height=1048, rois=chat_areas(1853, 1048, chat_tab(chat())))

    def setup_screen(self, enable=True, expected=None):
        return run_setup(self.session, self.cancel, expected or calibration_revision(), enable)

    def test_only_blank_profile_opt_in_round_trips_without_taps_or_templates(self):
        self.assertTrue(checklist()['can_enable_automatic'])
        self.assertEqual(self.setup_screen(False)['automatic_donations'], 'compatible')
        self.assertFalse(self.path.exists())
        self.assertEqual(self.setup_screen()['automatic_donations'], 'enabled')
        config = load_config()
        self.assertTrue(config.calibrated and config.automatic_donations)
        self.assertFalse(config.tap_points or config.templates or config.colors or config.grid)
        self.assertFalse(config.farm_calibrated)
        self.assertEqual(set(config.rois), {'chat_requests', 'chat_panel'})
        self.assertEqual(check_calibration(config, (1853, 1048)), [])
        self.assertTrue(check_calibration(config, (1920, 1080)))
        self.assertFalse(checklist()['can_enable_automatic'])
        self.assertTrue(checklist()['automatic'])
        captures = Captures()
        meta = captures.add(chat())
        with self.assertRaisesRegex(ValueError, 'manual'):
            captures.save(meta['id'], 'open_chat', [10, 10], meta['revision'])
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'blank'):
            self.setup_screen()
        self.assertEqual(original, self.path.read_bytes())
        self.assertFalse(use_manual_setup(calibration_revision())['automatic'])
        self.assertFalse(load_config().calibrated)
        self.assertTrue(check_calibration(load_config()))
        backup, = list_backups()
        self.assertTrue(backup.stamp.startswith('before_manual_'))
        restore_backup(backup)
        self.assertEqual(original, self.path.read_bytes())
        self.assertFalse(self.input.method_calls)

    def test_unlinked_template_and_incomplete_installation_prevent_enabling(self):
        config = load_config()
        with patch('coc_bot.control.automatic_donations.panel_reference', return_value=None):
            with self.assertRaisesRegex(ValueError, 'missing'):
                self.setup_screen()
        config.templates_dir.mkdir(exist_ok=True, parents=True)
        orphan = config.templates_dir / 'open_chat.png'
        orphan.write_bytes(b'keep')
        self.assertFalse(checklist()['can_enable_automatic'])
        with self.assertRaisesRegex(ValueError, 'blank'):
            self.setup_screen()
        self.assertEqual(orphan.read_bytes(), b'keep')
        self.assertFalse(self.path.exists())

    def test_terminal_calibrator_leaves_automatic_controls_alone(self):
        from coc_bot.calibration.wizard import CalibrationWizard
        self.setup_screen()
        wizard = CalibrationWizard(load_config())
        status = wizard.step_status()
        managed = ['home', 'clan_chat', 'donation_request', 'donation_panel', 'slot_colors', 'grid']
        self.assertTrue(all(status[key] for key in managed), status)
        self.assertFalse(status['farm'])
        with patch.object(wizard, '_ensure_connected'), patch.object(wizard, '_save') as save, \
                patch.object(wizard, '_handlers', return_value={key: Mock() for key in managed}) as handlers:
            wizard.run_steps(managed)
            wizard.run_steps(['clan_chat'], only_part='chat_request_jump')
            save.assert_not_called()
            self.assertFalse(any(fn.called for fn in handlers.return_value.values()))

    def test_partial_custom_or_changed_profile_is_never_overwritten(self):
        stale = calibration_revision()
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text('tap_points: {open_chat: [1, 2]}\n')
        original = self.path.read_bytes()
        self.assertFalse(checklist()['can_enable_automatic'])
        with self.assertRaises(RevisionConflict):
            self.setup_screen(expected=stale)
        with self.assertRaisesRegex(ValueError, 'blank'):
            self.setup_screen()
        self.setup_screen(False)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.input.method_calls)

    def test_no_write_if_a_frame_changes_is_shared_or_is_not_native(self):
        still = chat()
        shifted = chat()
        shifted[405:547, 721:798] = 0
        shared = Frames(still)
        shared.screenshot = lambda: still
        for capture in (Frames(still, shifted), Frames(still, panel()), Frames(home()),
                        Frames(still, native=False), shared, Frames(still//2),
                        Frames(cv2.resize(still, (960, 540))), Frames(cv2.resize(still, (1600, 1200)))):
            with self.subTest(capture=capture), self.assertRaises(ValueError):
                self.session.capture = capture
                self.setup_screen()
            self.assertFalse(self.path.exists())
        self.assertFalse(self.input.method_calls)

    def test_cancel_pending_or_changed_device_blocks_save(self):
        with patch('coc_bot.control.automatic_donations.idle_for_restart', return_value=False), self.assertRaises(ValueError):
            self.setup_screen()
        self.session.config.adb_device = 'different-device'
        with self.assertRaises(RevisionConflict):
            self.setup_screen()
        self.cancel.set()
        with self.assertRaisesRegex(ValueError, 'cancelled'):
            self.setup_screen()
        self.assertFalse(self.path.exists())
        self.assertFalse(self.input.method_calls)

    def test_replay_across_resolutions_with_only_bundled_icons(self):
        for w, h in [(1280, 720), (1366, 768), (1440, 810), (1600, 900),
                     (1853, 1048), (1920, 1080), (2560, 1440)]:
            with self.subTest(size=(w, h)):
                v, f, p = [cv2.resize(i, (w, h), interpolation=cv2.INTER_AREA)
                           for i in (home(), chat(True), panel())]
                config = replace(self.config, frame_width=w, frame_height=h,
                                 rois=chat_areas(w, h, chat_tab(f)))
                classifier = ScreenClassifier(config)
                self.assertEqual(classifier.classify(v, mode=BotMode.DONATE), ScreenType.HOME)
                self.assertEqual(classifier.classify(f, mode=BotMode.DONATE), ScreenType.CLAN_CHAT)
                self.assertEqual(classifier.classify(p, mode=BotMode.DONATE), ScreenType.DONATION_PANEL)
                monitor = ChatMonitor(config, Frames(f), self.input)
                request = monitor.find_donate_request(f)
                self.assertIsNotNone(request)
                self.assertEqual(request.capacity.troop_remaining, 50)
                self.assertIsNone(monitor.find_donate_request(p))
                executor = DonationExecutor(config, Frames(p), self.input)
                self.assertTrue(executor._prepare_layout(p))
                self.assertTrue(executor._ensure_elixir_resource())
                if shutil.which('tesseract'):
                    self.assertEqual(executor._read_counter(p, 'donation_troop_bar'), (0, 40))
                parser = executor.inventory_parser
                parser.icon_matcher = IconMatcher(config, icons_dir=self.path.parent / 'missing')
                found = parser.parse_bar_slots(p, 'donation_troop_bar')
                self.assertTrue({'dragon', 'balloon', 'wizard'} <= {s.unit_id for s in found})
        self.assertFalse(self.input.method_calls)

    def test_native_request_jump_rereads_the_destination(self):
        for top in (164, 848):
            with self.subTest(top=top):
                self.input.reset_mock()
                badge = jump_chat(top)
                capture = Frames(badge, badge, chat(True))
                nav = Navigator(self.config, capture, self.input)
                monitor = ChatMonitor(self.config, capture, self.input)
                with patch.object(nav, '_sleep', return_value=False):
                    request = peek_requests(capture, nav, monitor, self.cancel.is_set)
                self.assertEqual(request.capacity.troop_remaining, 50)
                self.input.tap.assert_called_once_with(59, top+17, jitter=0)

    def test_latest_arrow_and_jump_require_clear_stable_frames(self):
        arrow = cv2.imread(str(ROOT/'src/coc_bot/donation/assets/chat-latest-arrow.png'))
        f = chat()
        f[868:868+arrow.shape[0], 42:42+arrow.shape[1]] = arrow
        nav = Navigator(self.config, Frames(f), self.input)
        with patch.object(nav, '_sleep', return_value=False):
            self.assertTrue(nav.tap_request_jump_if_visible(f))
        self.input.tap.assert_called_once_with(60, 895, jitter=0)
        self.input.reset_mock()
        badge = jump_chat(164)
        with_request = chat(True)
        with_request[164:199,44:75] = reference('chat_request_jump')
        for first, second, native in ((f, f, False), (badge, jump_chat(848), True),
                (badge, with_request, True), (badge, panel(), True), (badge, badge//2, True),
                (with_request, with_request, True), (jump_chat(164, 252), jump_chat(164, 252), True)):
            nav = Navigator(self.config, Frames(second, native=native), self.input)
            self.assertFalse(nav.tap_request_jump_if_visible(first))
        self.assertFalse(self.input.method_calls)

    def test_unreadable_request_cannot_earn_quiet_time_or_permit_a_farm(self):
        bot = DonationBot.__new__(DonationBot)
        bot.config = replace(self.config, scan_interval_ms=(0, 0))
        bot._stop_requested = False
        bot.should_stop = self.cancel.is_set
        bot._settings_stop_ready = lambda: False
        bot._fleet_donation_watch = lambda: True
        bot._maybe_save_debug = Mock()
        bot._maybe_run_farm = Mock()
        bot.tracker = Mock()
        bot._set_state = lambda state: setattr(bot, '_state', state)
        for frame in (chat(True), jump_chat(164)):
            bot.capture = Frames(frame, native=False)
            bot.chat_monitor = ChatMonitor(bot.config, bot.capture, self.input)
            bot.navigator = Navigator(bot.config, bot.capture, self.input)
            with patch.object(bot.chat_monitor.capacity_parser, 'parse', return_value=None):
                for state in ('scan_chat', 'scroll_chat'):
                    bot._state = state
                    bot._daytime_quiet_since = -700
                    bot._daytime_donor_tick()
                    self.assertIsNone(bot._daytime_quiet_since)
                with self.assertRaises(ChatCheckUnverified):
                    peek_requests(bot.capture, bot.navigator, bot.chat_monitor, bot.should_stop)
        self.assertFalse(self.input.method_calls)
        bot._maybe_run_farm.assert_not_called()
        bot.navigator.capture = bot.chat_monitor.capture = bot.capture = Frames(chat())
        bot._daytime_quiet_since = -700
        bot._daytime_donor_tick()
        bot._maybe_run_farm.assert_called_once_with(daytime_idle=True)

    def test_navigation_requires_two_native_unobstructed_frames(self):
        v, f = home(), chat()
        nav = Navigator(self.config, Frames(v), self.input)
        nav._open_clan_chat(v)
        self.input.tap.assert_called_once_with(*home_bubble(v), jitter=0)
        self.input.reset_mock()
        nav.capture = Frames(f)
        self.assertTrue(nav.close_clan_chat(f))
        self.input.tap.assert_called_once_with(*chat_tab(f), jitter=0)
        self.input.reset_mock()
        for capture in (Frames(panel()), Frames(v, native=False), Frames(f//2)):
            nav.capture = capture
            nav._open_clan_chat(v)
            self.assertFalse(nav.close_clan_chat(f))
        blocked = v.copy()
        blocked[848:1017, 1650:1811] = 0
        self.assertIsNone(home_bubble(blocked))
        self.assertFalse(self.input.method_calls)

    def test_request_that_moves_or_loses_capacity_never_opens(self):
        card = chat(True)
        monitor = ChatMonitor(self.config, Frames(card), self.input)
        request = monitor.find_donate_request()
        self.assertIsNotNone(request)
        for capture in (Frames(card, native=False), Frames(card, chat()), Frames(card, panel())):
            monitor.capture = capture
            self.assertFalse(monitor.open_donation(request))
        monitor.capture = Frames(card)
        with patch.object(monitor.capacity_parser, 'parse', return_value=None):
            self.assertIsNone(monitor.find_donate_request())
            self.assertFalse(monitor.open_donation(request))
        self.assertFalse(self.input.method_calls)
        self.assertTrue(monitor.open_donation(request))
        self.input.tap.assert_called_once_with(*request.button_match.center, jitter=0)

    def test_dimmed_button_or_missing_capacity_anchors_block_input(self):
        card = chat(True)
        monitor = ChatMonitor(self.config, Frames(card), self.input)
        request = monitor.find_donate_request()
        self.assertIsNotNone(request)
        dim = card.copy()
        dim[822:895, 461:650] //= 2
        hidden = card.copy()
        hidden[834:886, 82:130] = 48
        for damaged in (dim, hidden):
            monitor.capture = Frames(card, damaged)
            self.assertIsNone(monitor.find_donate_request(damaged))
            self.assertFalse(monitor.open_donation(request))
        self.input.tap.assert_not_called()

    def test_fill_needs_the_same_visible_sender_and_two_independent_full_reads(self):
        frame = chat()
        frame[710:719, :690] = (56, 59, 65)
        frame[719:925, 33:688] = (46, 48, 52)
        frame[819:897, 32:650] = cv2.imread(str(CARDS / 'partial-troop-bar.png'))
        anonymous = frame.copy()
        cv2.putText(frame, 'Offline', (74, 749), cv2.FONT_HERSHEY_SIMPLEX, .7, (255, 255, 255), 2)
        monitor = ChatMonitor(self.config, Frames(frame), self.input)
        request = monitor.find_donate_request()
        self.assertTrue(request.card_header)
        self.assertIsNone(monitor.find_donate_request(anonymous).card_header)
        self.assertFalse(monitor.verified_fill(request))
        full = replace(request.capacity, troop_remaining=0)
        changed = frame.copy()
        changed[733:744, 70:170] = 110
        with patch.object(monitor.capacity_parser, 'parse', return_value=full):
            for capture in (Frames(frame, native=False), Frames(frame, changed),
                            Frames(anonymous), Frames(frame, panel())):
                monitor.capture = capture
                self.assertFalse(monitor.verified_fill(request))
            monitor.capture = Frames(frame)
            self.assertTrue(monitor.verified_fill(request))
        self.assertFalse(self.input.method_calls)

    def test_scroll_in_either_direction_requires_same_native_panel(self):
        p = panel()
        key = 'donation_troop_bar'
        for reverse in (False, True):
            for capture in (Frames(p, native=False), Frames(p, chat()), Frames(p, home())):
                executor = DonationExecutor(self.config, Frames(p), self.input)
                self.assertTrue(executor._prepare_layout(p))
                executor._expected_counters[key] = (0, 40)
                executor._request_remaining[key] = 10
                executor.capture = capture
                self.assertFalse(executor._scroll_bar(key, scroll_i=0, max_scrolls=1, reverse=reverse))
        self.assertFalse(self.input.method_calls)

    def test_no_fallback_to_a_saved_point_or_unknown_resource_mode(self):
        p = panel()
        other = p.copy()
        # Retain both icons but change the shading on the active toggle.
        other[312:391, 1238:1260] = 220
        self.assertTrue(elixir_is_selected(self.config, p))
        self.assertFalse(elixir_is_selected(self.config, other))
        self.config.tap_points['donation_elixir_button'] = (1, 1)
        for capture in (Frames(p, native=False), Frames(p, other), Frames(p, chat())):
            ex = DonationExecutor(self.config, capture, self.input)
            self.assertFalse(ex._prepare_layout(home()))
            self.assertFalse(ex._prepare_layout(cv2.resize(p, (1280, 720))))
            if ex._prepare_layout(p):
                self.assertFalse(ex._ensure_elixir_resource())
        self.assertFalse(self.input.method_calls)

    def test_standard_panel_with_spells_and_partly_obscured_toggles(self):
        f = cv2.imread(str(CARDS / 'specific-request.png'))
        for w,h in [(1280, 720), (1440, 810), (1853, 1048), (1920, 1080), (2560, 1440)]:
            with self.subTest(size=(w, h)):
                config = replace(self.config, frame_width=w, frame_height=h)
                frame = cv2.resize(f, (w,h), interpolation=cv2.INTER_AREA)
                ex = DonationExecutor(config, Frames(frame), self.input)
                self.assertTrue(ex._prepare_layout(frame))
                self.assertTrue(ex._ensure_elixir_resource())
                self.assertIsNotNone(ex.inventory_parser.layout_session.layout.bar('donation_spell_bar'))
                if shutil.which('tesseract'):
                    self.assertEqual(ex._read_counter(frame, 'donation_troop_bar'), (0, 40))
                    self.assertEqual(ex._read_counter(frame, 'donation_spell_bar'), (0, 3))
                # Reverse both button faces while leaving their icons in place.
                other = f.copy()
                for x in (1240, 1484):
                    other[94:173, x:x+42] = f[94:173, x:x+42][::-1]
                self.assertFalse(elixir_is_selected(config, cv2.resize(other, (w,h))))
        self.assertFalse(elixir_is_selected(self.config, f//2))
        self.assertFalse(self.input.method_calls)

    def test_slot_needs_independent_evidence_immediately_before_tapping(self):
        p = panel()
        changed = p.copy()
        changed[312:391, 1238:1260] = 220
        key = 'donation_troop_bar'
        for second, native, counter in ((p, False, (0, 40)), (changed, True, (0, 40)),
                (chat(), True, (0, 40)), (p, True, (5, 40))):
            ex = DonationExecutor(self.config, Frames(p), self.input)
            self.assertTrue(ex._prepare_layout(p))
            ex._request_remaining[key] = 10
            ex._expected_counters[key] = (0, 40)
            slot = ex.inventory_parser.parse_bar_slots(p, key, identify=False)[0]
            ex.capture = Frames(p, second, native=native)
            with patch.object(ex, '_read_counter', side_effect=[(0, 40), counter]):
                self.assertFalse(ex._tap_colored_slots([slot]))
            self.assertTrue(ex._counter_unsettled)
        self.assertFalse(self.input.method_calls)

    def test_donor_limit_and_recipient_space_are_independent(self):
        p = panel()
        executor = DonationExecutor(self.config, Frames(p), self.input)
        # Read the donor cap twice, then verify the exact delta for each
        # balloon. A third donation must never consume the donor's spare room.
        key = 'donation_troop_bar'
        executor._request_remaining[key] = 10
        self.assertTrue(executor._prepare_layout(p))
        executor._quality_open = True
        executor._quality_targets = {'balloon': 3}
        executor._quality_spent = 0
        slots = executor.inventory_parser.parse_bar_slots(p, key)
        balloon, = [s for s in slots if s.unit_id == 'balloon']
        with patch.object(executor, '_read_counter', side_effect=[
                (0, 40), (0, 40), (0, 40), (0, 40), (5, 40), (5, 40), (5, 40), (10, 40)]):
            self.assertTrue(executor._ensure_elixir_resource())
            self.assertTrue(executor._tap_colored_slots([balloon] * 3))
        self.assertEqual(self.input.tap.call_count, 2)
        self.assertEqual(executor._expected_counters[key], (10, 40))
        self.assertEqual(executor._request_remaining[key], 0)
        self.assertEqual(executor._quality_spent, 10)
        self.assertFalse(executor._counter_unsettled)

    def test_two_counters_distinguish_empty_troops_from_spell_only(self):
        for name, available in [('empty-troops-and-spell.png', 25), ('full-troops-empty-spell.png', 0)]:
            frame = request_strip(name)
            for w, h in ((1280, 720), (1366, 768), (1440, 810), (1600, 900), (1853, 1048),
                         (1920, 1080), (2048, 1152), (2304, 1296), (2560, 1440)):
                with self.subTest(name=name, width=w):
                    f = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
                    config = replace(self.config, frame_width=w, frame_height=h, rois=chat_areas(w, h, chat_tab(f)))
                    request = ChatMonitor(config, Frames(f), self.input).find_donate_request(f)
                    self.assertIsNotNone(request)
                    self.assertTrue(request.full_capacity_read)
                    self.assertEqual(request.capacity, RequestCapacity(available, 25, 1, 1, 0, 0))
        self.assertFalse(self.input.method_calls)

    def test_two_counters_require_wide_troop_bar_and_readable_spell_count(self):
        no_cart = chat(True)
        no_cart[831:889, 334:456] = 48
        no_spell_count = request_strip('empty-troops-and-spell.png')
        no_spell_count[834:882, 391:450] = 48
        no_flasks = request_strip('full-troops-empty-spell.png')
        no_flasks[830:886, 330:389] = 48
        for frame in (no_cart, no_spell_count, no_flasks):
            monitor = ChatMonitor(self.config, Frames(frame), self.input)
            self.assertIsNone(monitor.find_donate_request(frame))
        self.assertFalse(self.input.method_calls)

    def test_full_troop_bar_permits_only_the_remaining_spell(self):
        frame = request_strip('full-troops-empty-spell.png')
        request = ChatMonitor(self.config, Frames(frame), self.input).find_donate_request(frame)
        p = cv2.imread(str(CARDS / 'specific-request.png'))
        executor = DonationExecutor(self.config, Frames(p), self.input)
        # Simulate one available spell and a donor with room for three.
        spell = InventorySlot('lightning', 1, (840, 740), 'spell')
        with patch.object(executor.inventory_parser, 'parse_bar_slots', return_value=[spell]) as slots, \
                patch.object(executor, '_read_counter', side_effect=[(0, 3)] * 4 + [(1, 3)]) as counter, \
                patch.object(executor, '_finish_donation'):
            self.assertTrue(executor.donate_for_request(is_specific=False, capacity=request.capacity))
        for call in slots.call_args_list + counter.call_args_list:
            self.assertEqual(call.args[1], 'donation_spell_bar')
        self.input.tap.assert_called_once_with(*spell.center, jitter=0)
        self.assertEqual(executor._request_remaining['donation_spell_bar'], 0)
        self.assertEqual(executor._expected_counters, {'donation_spell_bar': (1, 3)})
        self.assertFalse(executor._counter_unsettled)

    def test_partly_filled_troop_bar_excludes_a_balloon_that_will_not_fit(self):
        # An actual 19/20 request. The filled blue bar touches the silhouette.
        frame = request_strip('partial-troop-bar.png')
        for w in (1280, 1366, 1440, 1600, 1853, 1920, 2048, 2304, 2560):
            with self.subTest(width=w):
                h = round(w * 1048 / 1853)
                f = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
                config = replace(self.config, frame_width=w, frame_height=h, rois=chat_areas(w, h, chat_tab(f)))
                request = ChatMonitor(config, Frames(f), self.input).find_donate_request(f)
                self.assertIsNotNone(request)
                self.assertTrue(request.full_capacity_read)
                self.assertEqual(request.capacity, RequestCapacity(1, 20, 0, 0, 0, 0))
        p = panel()
        key = 'donation_troop_bar'
        executor = DonationExecutor(self.config, Frames(p), self.input)
        self.assertTrue(executor._prepare_layout(p))
        executor._quality_open = True
        executor._quality_targets = {'balloon': 1}
        executor._expected_counters[key] = (0, 40)
        executor._request_remaining[key] = 1
        slots = executor.inventory_parser.parse_bar_slots(p, key)
        balloon, = [s for s in slots if s.unit_id == 'balloon']
        with patch.object(executor, '_read_counter', return_value=(0, 40)):
            self.assertFalse(executor._tap_colored_slots([balloon]))
        self.input.tap.assert_not_called()

    def test_inconsistent_first_read_does_not_authorize_donation(self):
        executor = DonationExecutor(self.config, Frames(panel()), self.input)
        with patch.object(executor, '_read_counter', side_effect=[(0, 40), (0, 80)]):
            self.assertFalse(executor.donate_for_request(
                is_specific=False, capacity=RequestCapacity(10, 10, 0, 0, 0, 0)))
        self.input.tap.assert_not_called()
        self.input.swipe.assert_not_called()

    def test_missing_full_or_unsettled_counter_blocks_additional_taps(self):
        p = panel()
        for before in (None, (40, 40), (0, 80), (5, 40), (0, 40)):
            self.input.reset_mock()
            executor = DonationExecutor(self.config, Frames(p), self.input)
            executor._expected_counters['donation_troop_bar'] = (0, 40)
            executor._request_remaining['donation_troop_bar'] = 10
            self.assertTrue(executor._prepare_layout(p))
            slots = executor.inventory_parser.parse_bar_slots(p, 'donation_troop_bar', identify=False)
            self.assertGreater(len(slots), 1)
            with patch.object(executor, '_read_counter', return_value=before), patch.object(
                    executor, '_counter_advanced', return_value=False):
                made = executor._tap_colored_slots(slots)
                self.assertEqual(made, before == (0, 40))
                self.assertTrue(executor._counter_unsettled)
                self.assertFalse(executor._tap_colored_slots(slots))
                self.assertEqual(self.input.tap.call_count, int(made))
