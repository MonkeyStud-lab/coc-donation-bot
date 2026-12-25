"""Durable attack ownership and conservative recovery. Never replay deployment.

All callers must already own DeviceLease. A checkpoint write is mandatory before
input: unlike optional diagnostics, an unwritable checkpoint blocks the action.
"""
import json
import hashlib
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import NamedTuple
import uuid

import cv2
from loguru import logger

from coc_bot.attack.army import check_stop
from coc_bot.vision.popups import foreground, fresh_pair
from coc_bot.vision.screens import BotMode, ScreenType


class RecoveryRequired(ValueError):
    pass


class _RewardQueueStalled(RecoveryRequired):
    """Only verified free reward controls were blocking a journaled Home return."""


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix=path.name+'.', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        # Persist the rename on Linux as well as the file's contents.
        if os.name != 'nt':
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(descriptor)
            finally: os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class AttackCheckpoint:
    def __init__(self, config):
        self.config = config
        self.path = config.data_dir / 'attack-planner' / 'attack-pending.json'

    def load(self):
        if not self.path.exists():
            return None
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            if (not isinstance(value, dict) or value.get('version') != 1 or
                    not isinstance(value.get('id'), str) or
                    not isinstance(value.get('phase'), str) or
                    not isinstance(value.get('attempts'), int) or value['attempts'] < 0 or
                    not isinstance(value.get('at'), (int, float)) or not math.isfinite(value['at'])):
                raise ValueError('invalid checkpoint fields')
            if value.get('device') != self.config.adb_device:
                raise ValueError('checkpoint belongs to another Android device')
            return value
        except (OSError, ValueError, TypeError) as exc:
            raise RecoveryRequired('Attack checkpoint cannot be read safely. Preserve '
                                   'attack-pending.json and inspect it before restarting: '+str(exc)) from exc

    def begin(self, phase='attack_menu'):
        if self.load() is not None:
            raise RecoveryRequired('An unfinished attack must be recovered before starting another')
        atomic_json(self.path, dict(version=1, id=uuid.uuid4().hex, device=self.config.adb_device,
                                   phase=phase, at=time.time(), attempts=0, deployment_possible=False))

    def update(self, phase=None, **fields):
        value = self.load()
        if value is None:
            return
        value.update(fields)
        if phase is not None:
            value['phase'] = phase
        value['updated_at'] = time.time()
        atomic_json(self.path, value)

    def complete(self):
        # Keep one bounded record for diagnostics before clearing ownership.
        value = self.load()
        if value is not None:
            value.update(phase='completed', completed_at=time.time())
            atomic_json(self.path.with_name('last-attack.json'), value)
            self.path.unlink()


def pending(config):
    return ((config.data_dir/'attack-planner/attack-pending.json').exists() or
            (config.data_dir/'attack-planner/camera-pending.json').exists())


class VerifiedDeployment(NamedTuple):
    checkpoint: dict
    camera: dict | None
    wait_until: float


def verified_deployment(config) -> VerifiedDeployment | None:
    """Read-only proof for renderer recovery. Never confirms Home or clears a checkpoint."""
    from coc_bot.accounts.store import read
    state = AttackCheckpoint(config).load()
    if (not state or state['phase'] not in ('deployment_finished', 'returning_home', 'home_confirmed')
            or state.get('deployment_possible') is not True or state.get('entered_opponent') is not True
            or not re.fullmatch(r'[a-f0-9]{32}', state['id'])
            or not isinstance(state.get('journal'), str)
            or not re.fullmatch(r'[a-f0-9]{32}\.jsonl', state['journal'])):
        return None
    journal = config.data_dir/'debug/attack-executions'/state['journal']
    if not journal.is_file() or journal.is_symlink() or journal.stat().st_size > 2_000_000:
        return None
    events = [json.loads(line) for line in journal.read_text(encoding='utf-8').splitlines()]
    if (len(events) < 3 or not all(isinstance(e, dict) for e in events)
            or events[0].get('event') != 'started' or events[-1].get('event') != 'finished'
            or any(e.get('event') in ('started', 'finished') for e in events[1:-1])):
        return None
    end = events[-1]
    batches = [e.get('batch_size', 1) for e in events if e.get('event') == 'deployment_verified']
    if (end.get('success') is not True or end.get('uncertain_tap') is not False
            or type(end.get('verified_taps')) is not int or not batches
            or any(type(size) is not int or size <= 0 for size in batches)
            or sum(batches) != end['verified_taps']
            or end.get('first_attempt_at') != state.get('first_attempt_at')):
        return None
    times = [state['at'], events[0].get('at'), end.get('first_attempt_at'), end.get('first_deploy_at'),
             *(e.get('at') for e in events if e.get('event') == 'deployment_verified'),
             end.get('at'), state.get('updated_at')]
    if (any(type(t) not in (float, int) or not math.isfinite(t) or t <= 0 for t in times)
            or times != sorted(times) or times[-1] > time.time()):
        return None
    marker = config.data_dir/'attack-planner/camera-pending.json'
    camera = read(marker, {}) if marker.exists() else None
    if camera is not None and (camera.get('device') != config.adb_device
            or type(camera.get('at')) not in (int, float)
            or not state['at'] <= camera['at'] <= state['first_attempt_at']):
        return None
    return VerifiedDeployment(state, camera, end['first_deploy_at'] + max(240, config.farm_battle_timeout_seconds))


def finish_attack(session, *, tracker=None):
    checkpoint = AttackCheckpoint(session.config)
    state = checkpoint.load()
    if state is None or state['phase'] != 'home_confirmed':
        raise RecoveryRequired('Home must be confirmed before clearing the interrupted attack')
    if state.get('deployment_possible') or (state.get('entered_opponent') and not state.get('abort_end_taps')):
        if tracker is None:
            from coc_bot.runtime.tracker import RuntimeTracker
            tracker = RuntimeTracker(session.config)
        tracker.mark_farm_success(attack_id=state['id'])
    checkpoint.complete()


def accept_home_zoom_limit(session):
    """Automatic mapping can use a verified nearby game zoom endpoint.

    Preserve a separate reference and block legacy pixel recipes. This never
    grants opponent-map permission and never relaxes their geometry thresholds.
    """
    from coc_bot.vision.battle_menu import home_build_control_visible
    from coc_bot.attack.camera import compare_camera, compare_home_zoom
    from coc_bot.adb.multitouch import Multitouch
    root=session.config.data_dir/'attack-planner'
    marker=root/'camera-pending.json'
    if not marker.exists():
        return False
    original=cv2.imread(str(root/'camera-before.png'))
    before=session.capture.screenshot()
    if original is None or before.shape!=original.shape or not home_build_control_visible(before):
        return False
    def measure(a,b):
        evidence=compare_camera(a,b)
        return evidence if evidence.get('verified') else compare_home_zoom(a,b)
    evidence=measure(original,before)
    if (not (evidence.get('verified') or evidence.get('verified_zoom')) or
            not .93<=evidence.get('scale',0)<=1.07):
        return False
    check_stop(session.client.stop_check)
    with Multitouch(session.client,(before.shape[1],before.shape[0])) as touch:
        touch.pinch()  # One strong zoom-out test; an ignored tiny gesture is not proof.
    session._sleep(.7)
    after=session.capture.screenshot()
    check_stop(session.client.stop_check)
    if after.shape!=before.shape or not home_build_control_visible(after):
        return False
    endpoint=measure(before,after)
    final=measure(original,after)
    if (not (endpoint.get('verified') or endpoint.get('verified_zoom')) or
            abs(endpoint.get('scale',0)-1)>=.005 or
            not (final.get('verified') or final.get('verified_zoom')) or
            not .93<=final.get('scale',0)<=1.07):
        return False
    # Retain the first incompatible reference even if later attacks use a new
    # home baseline. No calibration YAML, portraits or routines are changed.
    legacy=root/'camera-legacy-blocked.json'
    if not legacy.exists():
        image=root/'camera-legacy-before.png'
        with image.open('wb') as handle:
            handle.write((root/'camera-before.png').read_bytes());handle.flush();os.fsync(handle.fileno())
        atomic_json(legacy, dict(device=session.config.adb_device,scale=final['scale'],
                                 at=time.time(),reason='verified nearby zoom limit'))
    marker.unlink()
    logger.warning('Home zoom limit verified. Automatic mapping may continue; '
                   'the legacy tap sequence remains blocked until its camera is restored.')
    return True


def accept_automatic_home_camera(session):
    """Retire an unmatched reference only for automatic, freshly mapped attacks.

    Two independently captured home views must establish a stationary world.
    This does not confirm clan chat, complete the attack checkpoint, or grant
    deployment permission. Fixed-coordinate recipes retain their original guard.
    """
    if getattr(session.config, 'farm_engine', 'sequence') != 'automatic':
        return False
    from coc_bot.attack.camera import compare_camera, compare_home_zoom
    from coc_bot.vision.battle_menu import home_build_control_visible
    root = session.config.data_dir / 'attack-planner'
    marker = root / 'camera-pending.json'
    if not marker.exists():
        return False
    state = json.loads(marker.read_text(encoding='utf-8'))
    if state.get('device') != session.config.adb_device:
        return False
    original_path = root / 'camera-before.png'
    original = cv2.imread(str(original_path))
    if original is None:
        return False
    stop = session.client.stop_check
    check_stop(stop)
    before = session.capture.screenshot()
    if before.shape != original.shape or not home_build_control_visible(before):
        return False
    session._sleep(.7)
    check_stop(stop)
    after = session.capture.screenshot()
    check_stop(stop)
    if after.shape != before.shape or not home_build_control_visible(after):
        return False
    evidence = compare_camera(before, after)
    if not evidence.get('verified'):
        evidence = compare_home_zoom(before, after)
    if not (evidence.get('verified') or evidence.get('verified_zoom')):
        return False
    # Scale-only agreement cannot establish a stationary view. Require the
    # verified transform, with small translation, rotation and scale change.
    import numpy as np
    matrix = np.asarray(evidence.get('transform'), dtype=float)
    if matrix.shape != (2, 3) or not np.isfinite(matrix).all():
        return False
    scale = math.hypot(matrix[0, 0], matrix[1, 0])
    rotation = math.degrees(math.atan2(matrix[1, 0], matrix[0, 0]))
    h, w = after.shape[:2]
    if (abs(scale - 1) >= .005 or abs(rotation) >= .3 or
            abs(matrix[0, 2]) >= w*.005 or abs(matrix[1, 2]) >= h*.005):
        return False
    check_stop(stop)
    legacy = root / 'camera-legacy-blocked.json'
    if legacy.exists():
        old = json.loads(legacy.read_text(encoding='utf-8'))
        if (old.get('device') != session.config.adb_device or
                cv2.imread(str(root / 'camera-legacy-before.png')) is None):
            return False
    else:
        # The guard is written last; interrupted writes retain camera-pending.
        with (root / 'camera-legacy-before.png').open('wb') as handle:
            handle.write(original_path.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
        atomic_json(legacy, dict(device=session.config.adb_device, at=time.time(),
                                reason='automatic mode adopted a verified stable home camera'))
    atomic_json(root / 'camera-remapped.json', {
        'device': session.config.adb_device, 'at': time.time(),
        'previous_reference_sha256': hashlib.sha256(original_path.read_bytes()).hexdigest(),
        'reason': 'original reference unmatched; two stable home observations',
        'evidence': evidence, 'legacy_sequence_blocked': True,
        'battlefield_mapping_ready': False,
    })
    check_stop(stop)
    marker.unlink()
    logger.warning('Stable home camera confirmed for automatic mapping; the old '
                   'fixed-tap sequence remains blocked. Clan chat must still be confirmed.')
    return True


def can_recover_returning_attack(config, *, allow_search=False):
    """A post-battle relaunch must not interrupt a different pending action."""
    from coc_bot.accounts.startup import idle_outside_attack
    if config.dry_run:
        return False
    state = AttackCheckpoint(config).load()
    if state is None:
        return False
    search = (allow_search and state['phase'] == 'matchmaking'
              and state.get('deployment_possible') is False and not state.get('entered_opponent'))
    if state['phase'] == 'deployment_finished':
        receipt = verified_deployment(config)
        if not receipt or receipt.checkpoint != state or time.time() < receipt.wait_until:
            return False
    elif state['phase'] != 'returning_home' and not search:
        return False
    return idle_outside_attack(config)


def reserve_return_notice(checkpoint, attack_id, view):
    """Record a verified dismissal before input in both normal and saved returns."""
    state = checkpoint.load()
    if (not state or state['id'] != attack_id or not can_recover_returning_attack(checkpoint.config)):
        raise RecoveryRequired('Another pending action blocks return-home navigation')
    if state.get('notice_taps', 0) >= 6:
        raise RecoveryRequired('The return notice limit has already been reached.')
    fields = {'notice_taps': state.get('notice_taps', 0) + 1}
    if view.kind == 'announcement':
        closed = state.get('closed_announcements', [])
        if view.name in closed:
            raise RecoveryRequired('The announcement persisted after closing. Attack saved for review.')
        fields['closed_announcements'] = [*closed, view.name]
    checkpoint.update(**fields)
    return fields


def _return_notice(frame, view=None):
    from coc_bot.vision.notices import defense_results_return_button, welcome_back_button
    view = view or foreground(frame)
    if view.kind == 'announcement':
        return view.point
    if view.kind not in ('clear', 'uncertain') or view.name:
        return None
    return welcome_back_button(frame) or defense_results_return_button(frame)


def _relaunch_after_results(session, checkpoint, frame, *, popup=False):
    from coc_bot.adb.app import AppController
    from coc_bot.adb.client import AdbError, AdbStopped
    from coc_bot.vision.battle_menu import active_battle_ready, battlefield_ready, home_build_control_visible
    from coc_bot.progression.home import recover_home_overlay, stalled_home_popup

    stop = session.client.stop_check
    state = checkpoint.load()
    if (frame is None or not state or state.get('relaunch_attempted', False) is not False
            or not can_recover_returning_attack(session.config)):
        return False
    nav = session.attack_nav

    def finished(image):
        from coc_bot.vision.notices import reward_reveal_visible
        results = (nav.classify(image, mode=BotMode.ATTACK) == ScreenType.BATTLE_RESULTS
                   and nav.classifier.looks_like_results_side_silhouettes(image))
        earned_reward = state.get('entered_opponent') is True and reward_reveal_visible(image)
        idle = nav.classifier.find_reload_game_button(image)
        notice = _return_notice(image) or isinstance(idle, tuple) and len(idle) == 2
        return ((results or earned_reward or notice) and not battlefield_ready(image, stop_check=stop)
                and not active_battle_ready(image, stop_check=stop))

    check_stop(stop)
    if not popup and not finished(frame):
        return False
    first_view = foreground(frame, nav.classifier)
    from coc_bot.vision.notices import panel_stamp, same_panel
    stamp = panel_stamp(frame) if first_view.kind == 'announcement' else None
    session._sleep(4. if popup else 1.)
    check_stop(stop)
    fresh = session.capture.screenshot()
    check_stop(stop)
    if popup:
        if foreground(fresh, nav.classifier).kind != 'uncertain':
            return False
        if not fresh_pair(session.capture, frame, fresh):
            raise RecoveryRequired('Two independent screenshots are required to restart Clash.')
        if not stalled_home_popup(frame, fresh, nav.classifier, stop):
            check_stop(stop)
            raise RecoveryRequired('The popup or battle state changed. No restart was sent.')
    else:
        if fresh.shape != frame.shape or foreground(fresh, nav.classifier) != first_view:
            return False
        if first_view.blocked and not fresh_pair(session.capture, frame, fresh):
            raise RecoveryRequired('Two independent screenshots are required to restart Clash.')
        if stamp is not None and not same_panel(stamp, fresh):
            raise RecoveryRequired('The announcement changed. No restart was sent.')
        if not finished(fresh):
            return False
    if checkpoint.load() != state or not can_recover_returning_attack(session.config):
        raise RecoveryRequired('Pending actions changed while confirming the post-battle screen')
    check_stop(stop)
    # Reserve the single restart before sending it so a worker restart cannot
    # repeat it. Preserve the existing attack and camera receipts.
    checkpoint.update(relaunch_attempted=True)
    check_stop(stop)
    logger.warning('Stuck on {} — relaunching Clash once',
                   'an unknown popup over the village' if popup else 'a verified post-battle screen')
    app = AppController(session.client, session.config, session.capture)
    app.stop_check = stop
    app.force_stop()
    check_stop(stop)
    app.launch()
    deadline = time.monotonic() + session.config.game_load_timeout_seconds
    while time.monotonic() < deadline:
        check_stop(stop)
        try:
            frame = session.capture.screenshot()
        except AdbStopped:
            raise
        except AdbError:
            pass  # Capture can be unavailable briefly while Clash starts.
        else:
            check_stop(stop)
            from coc_bot.vision.notices import reward_reveal_visible
            if nav.donation_nav is not None and reward_reveal_visible(frame):
                # The app has loaded. The return-home loop owns the reward queue
                # and its progress timeout, even when the queue outlasts launch.
                return True
            # The checkpoint owner handles a new popup on a fresh capture.
            # Never bypass a saved one-shot action here during app startup.
            view = foreground(frame, nav.classifier)
            if view.blocked:
                return True
            if not can_recover_returning_attack(session.config):
                raise RecoveryRequired('Another pending action blocks navigation after restart')
            if nav.donation_nav is not None and recover_home_overlay(nav.donation_nav, frame, view=view):
                session._sleep(1.)
                continue
            if home_build_control_visible(frame):
                return True
        session._sleep(1.)
    raise RecoveryRequired('Clash relaunched but Home could not be verified. '
                           'Open your home village manually, then press Start. No deployment was replayed.')


def recover_attack(session, *, tracker=None, verify_account=False):
    delay = 30
    while True:
        try:
            return _recover_attack(session, tracker=tracker, verify_account=verify_account)
        except _RewardQueueStalled:
            logger.warning('Waiting {}s before rechecking earned rewards; attack remains on hold', delay)
            session._sleep(delay)
            check_stop(session.client.stop_check)
            if not can_recover_returning_attack(session.config):
                raise RecoveryRequired('Another pending action blocks reward recovery')
            verify_account = True
            delay = min(300, delay*2)


def _recover_attack(session, *, tracker, verify_account):
    """Recover only navigation; no army selection, map inputs or upgrade actions.

    Unknown screens exhaust three observation attempts and fail closed. Stalled
    results or a persistent village popup allow one relaunch per attack. Stop never triggers
    cleanup taps, and a live battle is allowed to finish.
    """
    if not pending(session.config):
        return False
    checkpoint = AttackCheckpoint(session.config)
    state = checkpoint.load()
    if state is None:
        # Upgrade older releases' persisted camera marker conservatively.
        checkpoint.begin('legacy_camera_recovery')
        checkpoint.update(deployment_possible=True)
        state = checkpoint.load()
    stop = session.client.stop_check
    nav = session.attack_nav
    nav.mode = BotMode.ATTACK
    donation = nav.donation_nav
    from coc_bot.vision.battle_menu import (home_build_control_visible, army_confirmation_button,
                                          battlefield_ready, active_battle_ready, reward_continue_button)
    from coc_bot.attack.planned_farmer import restore_camera
    from coc_bot.vision.connection_dialog import recover_connection_error
    from coc_bot.progression.home import report_popup, verify_announcement
    from coc_bot.vision.opponent_search import search_return_button
    deadline = time.monotonic()+240
    reward_stage = None
    reward_stall_at = None
    reward_limit = None
    reward_transition_until = 0.
    waiting_for_reward = False
    frame = None
    previous = None
    previous_at = 0.
    reload_grace_until = 0.
    logger.warning('Recovering interrupted attack ({}) — deployment will not be replayed', state['phase'])
    if state['phase'] == 'deployment_finished' and can_recover_returning_attack(session.config):
        # Android may have restarted before Return Home was ever tapped. Use
        # the return navigator in memory only. The receipt stays unchanged
        # until a real control or destination is verified on the new screen.
        state = state | {'phase': 'returning_home'}
        verify_account = True
    returning = state['phase'] in ('returning_home', 'home_confirmed')
    if state['phase']=='aborting_unstarted' and not state.get('deployment_possible'):
        from coc_bot.attack.abort import leave_unstarted_opponent
        leave_unstarted_opponent(session)
    while time.monotonic() < deadline:
        waiting_for_reward = False
        check_stop(stop)
        frame = session.capture.screenshot()
        check_stop(stop)
        view = foreground(frame, nav.classifier)
        if state['phase'] == 'matchmaking' and not state.get('deployment_possible'):
            if (view.kind == 'connection' and donation is not None
                    and can_recover_returning_attack(session.config, allow_search=True)
                    and recover_connection_error(donation, frame)):
                reload_grace_until = time.monotonic() + session.config.game_load_timeout_seconds
                session._sleep(1.)
                continue
            target = None if view.blocked else search_return_button(frame)
            if target is not None:
                if not state.get('search_cancel_sent'):
                    fresh = session.capture.screenshot()
                    check_stop(stop)
                    if not foreground(fresh, nav.classifier).blocked and search_return_button(fresh) == target:
                        checkpoint.update(search_cancel_sent=True)
                        state['search_cancel_sent'] = True
                        session.input.tap(*target, jitter=0)
                        logger.info('Timed-out opponent search — returning Home before deployment')
                        reload_grace_until = time.monotonic() + session.config.game_load_timeout_seconds
                session._sleep(1.)
                continue
        if donation is not None and state['phase'] == 'returning_home':
            if view.kind == 'reload':
                if state.get('reload_sent'):
                    if time.monotonic() >= reload_grace_until:
                        break
                    session._sleep(1.)
                    continue
                fresh = session.capture.screenshot()
                check_stop(stop)
                if not fresh_pair(session.capture, frame, fresh) or foreground(fresh, nav.classifier) != view:
                    raise RecoveryRequired('Could not confirm the same inactivity dialog. Attack saved for review.')
                if not can_recover_returning_attack(session.config):
                    raise RecoveryRequired('Another pending action blocks Clash reload')
                checkpoint.update(reload_sent=True)
                state['reload_sent'] = True
                if donation._dismiss_popup(fresh, previous=frame) is False:
                    raise RecoveryRequired('Inactivity reload was blocked. Attack saved for review.')
                reload_grace_until = time.monotonic() + session.config.game_load_timeout_seconds
                session._sleep(1.)
                continue
            # Home controls can show through an announcement or defense report.
            notice = _return_notice(frame, view)
            if notice is not None:
                if not can_recover_returning_attack(session.config):
                    raise RecoveryRequired('Another pending action blocks return-home navigation')
                closed = donation.__dict__.setdefault('_closed_announcements', set())
                if view.kind == 'announcement':
                    if view.name in state.get('closed_announcements', ()) or view.name in closed:
                        report_popup(donation, frame, 'persistent')
                        raise RecoveryRequired('The announcement persisted after closing. Attack saved for review.')
                if state.get('notice_taps', 0) >= 6:
                    break
                if view.kind == 'announcement':
                    verified = verify_announcement(session.capture, nav.classifier, frame, view, stop, donation)
                else:
                    fresh = session.capture.screenshot()
                    check_stop(stop)
                    fresh_view = foreground(fresh, nav.classifier)
                    verified = (fresh_pair(session.capture, frame, fresh) and fresh_view == view
                                and _return_notice(fresh, fresh_view) == notice)
                check_stop(stop)
                if not verified:
                    if view.kind != 'announcement' and fresh_view.blocked:
                        report_popup(donation, fresh, 'ambiguous')
                    raise RecoveryRequired('The return notice changed or could not be verified. Attack saved for review.')
                state.update(reserve_return_notice(checkpoint, state['id'], view))
                if view.kind == 'announcement':
                    closed.add(view.name)
                check_stop(stop)
                session.input.tap(*notice, jitter=0)
                session._sleep(1.)
                continue
        from coc_bot.progression.home import recover_home_bonus
        if not view.blocked and donation is not None and recover_home_bonus(donation,frame):
            session._sleep(.6)
            continue
        if view.blocked:
            # The shaded controls belong to Home, but cannot verify a return.
            # Try specific free notices before considering a restart. An old
            # exhausted unknown-screen budget must not strand this checkpoint.
            from coc_bot.progression.home import recover_home_overlay
            if not can_recover_returning_attack(session.config):
                raise RecoveryRequired('Another pending action blocks popup recovery')
            if donation is not None and recover_home_overlay(donation, frame, view=view):
                session._sleep(1.)
                continue
            if state.get('relaunch_attempted'):
                if donation is not None:
                    report_popup(donation, frame, 'persistent')
                break
            from coc_bot.vision.notices import dimmed_home_popup
            if view.kind != 'uncertain' or not dimmed_home_popup(frame):
                raise RecoveryRequired('Unverified notice during Home recovery. The attack is preserved.')
            if _relaunch_after_results(session, checkpoint, frame, popup=True):
                return _recover_attack(session, tracker=tracker, verify_account=True)
            continue  # Re-evaluate a changed screen without tapping through it.
        if donation is not None and nav.classifier._clan_chat_anchor_visible(frame):
            home = True
            if (session.config.data_dir/'attack-planner/camera-pending.json').exists():
                check_stop(stop)
                donation.close_clan_chat(frame)
                session._sleep(.4)
                village = session.capture.screenshot()
                home = not foreground(village, nav.classifier).blocked and home_build_control_visible(village)
        else:
            # Generic HOME/results labels and green scenery are insufficient.
            home = home_build_control_visible(frame)
        if home:
            check_stop(stop)
            if verify_account or state.get('reload_sent') or state.get('relaunch_attempted'):
                from coc_bot.accounts.navigation import verify_session
                verify_session(session, stop)
            try:
                restore_camera(session)
            except ValueError as exc:
                if (getattr(session.config,'farm_engine','sequence')!='automatic' or
                        'did not converge' not in str(exc) or not accept_home_zoom_limit(session)):
                    raise
            check_stop(stop)
            if donation is None or not donation.ensure_clan_chat():
                raise RecoveryRequired('Attack recovery could not confirm clan chat; automatic actions remain blocked')
            check_stop(stop)
            if getattr(session.config,'donation_enabled',True):
                destination = session.capture.screenshot()
                if (foreground(destination, nav.classifier).blocked
                        or not nav.classifier._clan_chat_anchor_visible(destination)):
                    raise RecoveryRequired('Attack recovery did not see the unobstructed clan chat anchor. Automatic actions remain blocked')
            checkpoint.update('home_confirmed')
            finish_attack(session, tracker=tracker)
            logger.info('Interrupted attack recovered — home, camera and clan chat confirmed')
            return True

        target = nav.battle_completion.detect(frame)
        if target is not None:
            now = time.monotonic()
            stable = (previous is not None and now-previous_at >= 1 and
                      max(abs(target[i]-previous[i]) for i in (0, 1)) < max(frame.shape[:2])*.02)
            previous, previous_at = target, now
            if stable:
                check_stop(stop)
                taps = checkpoint.load().get('return_taps', 0)
                if taps >= 3:
                    break
                checkpoint.update('returning_home', return_taps=taps+1)
                state['phase'] = 'returning_home'
                session.input.tap(*target, jitter=0)
                returning = True
                previous = None
            session._sleep(1.2)
            continue
        previous = None
        if battlefield_ready(frame, stop_check=stop) or active_battle_ready(frame, stop_check=stop):
            # Restarting cannot tell whether an intended tap landed. Waiting is
            # safe even when the original executor failed before its first troop.
            checkpoint.update('recovering_battle', deployment_possible=True, entered_opponent=True)
            state['phase'] = 'recovering_battle'
            state['deployment_possible'] = True
            session._sleep(2.)
            continue
        if donation is not None and state['phase'] == 'returning_home':
            from coc_bot.progression.home import recover_free_chest, recover_reward_summary
            from coc_bot.vision.notices import reward_reveal_visible
            # Prefer the verified free Skip when present. Each helper checks a
            # fresh frame before input. An animation by itself only allows waiting.
            if recover_reward_summary(donation, frame):
                stage = 'summary'
            elif recover_free_chest(donation, frame):
                stage = 'chest'
            elif reward_reveal_visible(frame):
                stage = 'animation'
            else:
                stage = None
            if stage is not None:
                now = time.monotonic()
                waiting_for_reward = True
                if reward_limit is None:
                    reward_limit = now + 900
                if reward_stall_at is None or (stage != 'animation' and stage != reward_stage):
                    reward_stall_at = min(now + 45, reward_limit)
                    deadline = max(deadline, reward_stall_at)
                if stage != 'animation':
                    reward_stage = stage
                    reward_transition_until = min(now + 6, reward_stall_at)
                if now >= reward_stall_at:
                    logger.warning('Reward recovery timed out at the {} stage', stage)
                    break
                session._sleep(1.)
                continue
        else:
            reward = reward_continue_button(frame, stop_check=stop)
            if reward is not None:
                check_stop(stop)
                session.input.tap(*reward, jitter=0)
                session._sleep(1.)
                continue
        if (army_confirmation_button(frame, stop_check=stop) is not None or
                nav.classifier.find_direct_match_button(frame) is not None):
            # Only verified pre-battle controls authorize BACK. Never use the
            # generic BATTLE/MATCHMAKING classification to authorize an input.
            check_stop(stop)
            attempts = checkpoint.load()['attempts']
            if attempts >= 3:
                break
            checkpoint.update(attempts=attempts+1)
            session.input.back()
            session._sleep(1.)
            continue
        if time.monotonic() < max(reload_grace_until, reward_transition_until):
            session._sleep(1.)
            continue
        if returning:
            # Brief loading/reward transition after a verified results tap.
            returning = False
            session._sleep(2.)
            continue
        attempts = checkpoint.load()['attempts']
        if attempts >= 3:
            break
        checkpoint.update(attempts=attempts+1)
        folder = session.config.data_dir/'debug'
        folder.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(folder/'attack-recovery-unknown.png'), frame)
        session._sleep(2.)
    if _relaunch_after_results(session, checkpoint, frame):
        return _recover_attack(session, tracker=tracker, verify_account=True)
    if (waiting_for_reward and checkpoint.load().get('relaunch_attempted')
            and can_recover_returning_attack(session.config)):
        check_stop(stop)
        if reward_stage is not None or reward_reveal_visible(session.capture.screenshot()):
            raise _RewardQueueStalled('Earned rewards are still blocking the Home return')
    raise RecoveryRequired('Attack recovery paused: game screen could not be verified. '
                           'Open your home village manually, then press Start. No deployment was replayed.')
