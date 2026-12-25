"""One independently scheduled, resource-only obstacle check per village visit."""
from datetime import datetime
import math
import time
from zoneinfo import ZoneInfo

from loguru import logger

from coc_bot.accounts.store import read, write
from coc_bot.attack.recovery import pending as attack_pending
from coc_bot.builder_base.runner import state as builder_visit
from coc_bot.progression.obstacle_vision import (
    cleared, same_camera, selection_visible, targets,
)
from coc_bot.progression.space import SpaceMaker, home_builder_visible
from coc_bot.upgrades.holds import payment_held
from coc_bot.vision.donation_interface import home_bubble
from coc_bot.vision.popups import foreground, fresh_pair


def record_path(config, village):
    return config.data_dir/('builder_base' if village == 'builder' else 'upgrades')/'obstacles.json'


def overnight(now):
    local = datetime.fromtimestamp(now, ZoneInfo('America/Chicago'))
    # Leave time for the longest clearing animation and return trip before duty.
    return local.hour >= 22 or (local.hour, local.minute) < (6, 55)


def eligible(config, now, *, builder_turn=None):
    """Only idle, opted-in accounts. A held receipt cannot authorize a new charge."""
    if (not getattr(config, 'progression_clear_obstacles', False) or config.dry_run
            or not config.account_tag or not overnight(now)):
        return []
    folder = config.data_dir
    ledger = read(folder/'upgrades/state.json', {})
    layout = read(folder/'layouts/state.json', {})
    draft = layout.get('draft') or {}
    bb = read(folder/'builder_base/upgrades.json', {})
    setup = read(folder/'builder_base/setup.json', {})
    visit = builder_visit(config)
    if builder_turn is not None:
        if (visit.get('phase') != 'checking_obstacles' or visit.get('obstacles_only') != builder_turn
                or builder_turn.get('account') != config.account_tag):
            return []
    elif visit.get('phase'):
        return []
    if (attack_pending(config) or 'pending' in ledger or 'pending' in bb
            or setup.get('pending_payment') or draft.get('placement') or draft.get('payment')
            or layout.get('pending') or layout.get('last_survey', {}).get('payment')
            or read(folder/'reinforcements/state.json', {}).get('status') in ('send_pending', 'send_unconfirmed')):
        return []
    choices = []
    if ('upgrading' in config.account_roles and config.upgrade_buildings_enabled
            and not payment_held(ledger, 'obstacle')):
        choices.append('home')
    if ('builder_base' in config.account_roles and config.builder_base_upgrades_enabled
            and type(config.account_town_hall) is int and config.account_town_hall >= 6
            and setup.get('phase') in (None, 'complete')
            and setup.get('account', config.account_tag) == config.account_tag
            and not payment_held(bb, 'obstacle')):
        choices.append('builder')
    return choices


def due(config, now):
    """Do not rely on reaching the end of a paced attack checklist."""
    ready = []
    for village in eligible(config, now):
        try:
            saved = read(record_path(config, village), {})
        except ValueError:
            continue  # An unreadable optional schedule must never stop rotation.
        retry = saved.get('next_check_at', 0)
        if (saved.get('account', config.account_tag) == config.account_tag
                and saved.get('village', village) == village
                and type(saved.get('cursor', 0)) is int and saved.get('cursor', 0) >= 0
                and type(retry) in (int, float) and math.isfinite(retry) and 0 <= retry <= now):
            ready.append((retry, village))
    return min(ready, key=lambda item: item[0])[1] if ready else None


def begin(config, village):
    """Reserve this turn before leaving chat, including on interruption."""
    now = time.time()
    if village not in ('home', 'builder') or due(config, now) != village:
        return None
    path = record_path(config, village)
    old = read(path, {})
    turn = {'account': config.account_tag, 'village': village, 'at': now,
            'status': 'checking', 'cursor': old.get('cursor', 0),
            'next_check_at': now + 1800}
    if 'last_removed' in old:
        turn['last_removed'] = old['last_removed']
    write(path, turn)
    logger.info('Activity: Checking overnight obstacles in {}', 'Builder Base' if village == 'builder' else 'Home Village')
    return turn


def owns_turn(config, village, turn):
    return (isinstance(turn, dict) and turn.get('account') == config.account_tag
            and turn.get('village') == village and turn.get('status') == 'checking'
            and type(turn.get('at')) in (float, int) and 0 <= time.time() - turn['at'] < 1800
            and read(record_path(config, village), {}) == turn)


def finish(config, turn, result):
    village = turn['village']
    path = record_path(config, village)
    if turn['account'] != config.account_tag or read(path, {}) != turn:
        logger.warning('Obstacle check ownership changed, leaving the saved check untouched')
        return
    status = result['status']
    interval = 3600 if status in ('not_found', 'waiting', 'deferred') else 1200
    if status in ('removed', 'started'):
        interval = 900 if village == 'home' else 1800
    now = time.time()
    row = turn | result | {'checked_at': now, 'next_check_at': now+interval}
    if status == 'removed':
        row['last_removed'] = {k: row[k] for k in ('name', 'currency', 'spent', 'checked_at') if k in row}
    write(path, row)
    logger.info('Obstacle check account={} village={} result={} name={} spent={} {}',
                config.account_tag, village, status, row.get('name'), row.get('spent', 0),
                row.get('currency', ''))


class Sweep:
    """Only run under an already verified account session and its device lease."""

    def __init__(self, runner, client, *, builder=False):
        self.r = runner
        self.client = client
        self.builder = runner.reader if builder else None
        self.seasonal = runner.config.progression_clear_seasonal_obstacles
        self.turn = None

    def authorized(self):
        r = self.r
        village = 'builder' if self.builder is not None else 'home'
        return (not r.stopped() and owns_turn(r.config, village, self.turn)
                and self.seasonal == r.config.progression_clear_seasonal_obstacles
                and village in eligible(r.config, time.time(),
                                        builder_turn=self.turn if self.builder is not None else None))

    def village(self, frame):
        r = self.r
        if (r.stopped() or not home_bubble(frame) or foreground(frame, r.nav.classifier).blocked
                or r.nav.classifier.looks_like_blocking_popup(frame)):
            return False
        from coc_bot.builder_base.vision import BuilderReader
        if self.builder is not None:
            return self.builder.home(frame) and not self.builder.battle(frame)
        return home_builder_visible(frame) and not BuilderReader(r.stop).home(frame)

    def idle(self, frame):
        from coc_bot.progression.construction import placement_cancel
        if not self.village(frame) or selection_visible(frame):
            return False
        if self.builder is not None and (self.r._native_preview_cancel(frame) is not None
                                        or placement_cancel(frame, cancel_asset='no_builder')):
            return False
        return placement_cancel(frame) is None

    def candidates(self, frame):
        return targets(frame, builder=self.builder is not None, seasonal=self.seasonal)

    def inspect(self, frame, target):
        """Select from two stationary frames. Never follow a stale candidate list."""
        r = self.r
        fresh = r.capture.screenshot()
        if not fresh_pair(r.capture, frame, fresh) or not self.idle(fresh) or not same_camera(frame, fresh):
            return {'status': 'changed', 'message': 'Village or camera moved before selection'}
        again = next((hit for hit in self.candidates(fresh)
                      if hit.key == target.key and math.dist(hit.point, target.point) <= 3), None)
        if not again or not self.authorized():
            return {'status': 'changed', 'message': 'Obstacle is no longer ready for selection'}
        r.input.tap(*again.point, jitter=0)
        if r.wait(.5):
            return {'status': 'stopped'}
        def selected_here(image):
            return self.village(image) and same_camera(fresh, image)
        result = SpaceMaker(r).selected(target=again, builder=self.builder, guard=selected_here,
                                        can_pay=self.authorized)
        if result['status'] != 'making_room':
            return result
        # A paid removal may be in progress for up to a minute. Never touch
        # Cancel or Finish Now. Only report removal after observing empty ground.
        result.update(status='started', message='Removal paid, disappearance not verified')
        deadline = time.monotonic()+75
        previous = None
        while time.monotonic() < deadline and not r.wait(1.5):
            current = r.capture.screenshot()
            if not self.village(current):
                break
            if not cleared(fresh, current, again):
                previous = None
                continue
            if previous is not None and fresh_pair(r.capture, previous, current):
                result.update(status='removed', message='Removal paid and empty ground verified')
                break
            previous = current
        return result

    def run(self, turn):
        r = self.r
        self.turn = turn
        if not self.authorized():
            return {'status': 'deferred'}
        # A new screenshot and a verified village are required after every
        # camera move. The second Builder area is reached by panning the map.
        pans = [(.47,.58,.50,.26), (.50,.31,.50,.70)]
        if self.builder:
            pans = [(.35,.32,.70,.74)]*2 + [(.70,.62,.32,.22)]*3
        moves = ['zoom', *pans]
        deadline = time.monotonic()+35
        for index in range(len(moves)+1):
            frame = r.capture.screenshot()
            h,w = frame.shape[:2]
            if (r.stopped() or not overnight(time.time()) or self.client.wm_size() != (w,h)
                    or not self.idle(frame)):
                return {'status': 'deferred', 'message': 'Clear village not verified'}
            hits = self.candidates(frame)
            if hits:
                cursor = turn['cursor'] % len(hits)
                result = self.inspect(frame, hits[cursor])
                return result | {'candidate': hits[cursor].key,
                                 'cursor': 0 if result['status'] == 'removed' else cursor+1}
            if index == len(moves) or time.monotonic() >= deadline or not self.authorized():
                break
            fresh = r.capture.screenshot()
            if (not fresh_pair(r.capture, frame, fresh) or not self.idle(fresh)
                    or not same_camera(frame, fresh) or not self.authorized()):
                return {'status': 'deferred', 'message': 'Village changed before camera adjustment'}
            move = moves[index]
            if move == 'zoom':
                from coc_bot.adb.multitouch import Multitouch
                with Multitouch(self.client, (w,h)) as touch:
                    if r.stopped():
                        return {'status': 'stopped'}
                    touch.pinch()
            else:
                a,b,c,d = move
                r.input.swipe(round(w*a),round(h*b),round(w*c),round(h*d),duration_ms=350)
            if r.wait(.75):
                return {'status': 'stopped'}
        return {'status': 'not_found', 'message': 'No eligible obstacle recognized in surveyed views'}
