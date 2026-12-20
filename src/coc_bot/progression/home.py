"""Home confirmation for accounts which cannot or should not open clan chat."""
import time
import weakref
import numpy as np
from loguru import logger
from coc_bot.stop import interrupted_sleep
from coc_bot.vision.battle_menu import home_build_control_visible
from coc_bot.auxiliary_recovery import AuxiliaryRecovery
from coc_bot.vision.battle_menu import _white_label
from coc_bot.vision.notices import panel_stamp, same_panel
from coc_bot.vision.popups import foreground, fresh_pair


def report_popup(nav, frame, reason='unfamiliar'):
    """Only archive the observation. Review labels never flow back into play."""
    from coc_bot.vision.recorder import note_popup
    previous = nav.__dict__.get('_reported_popup')
    if not isinstance(frame, np.ndarray) or (previous and previous() is frame):
        return
    nav._reported_popup = weakref.ref(frame)
    note_popup(getattr(nav, 'config', None), frame, reason)


def destination_confirmed(nav):
    """Only a confirmed destination ends a sequence of stacked notices."""
    nav.__dict__.pop('_closed_announcements', None)
    nav.__dict__.pop('_update_back_sent', None)


def stalled_home_popup(frame, fresh, classifier, stop):
    """Only a stationary modal over the village can justify an app restart."""
    from coc_bot.vision.battle_menu import active_battle_ready, battlefield_ready
    from coc_bot.vision.notices import same_home_popup
    if (stop and stop()) or not same_home_popup(frame, fresh):
        return False
    for image in (frame, fresh):
        if ((stop and stop()) or classifier.looks_like_live_replay(image)
                or classifier.looks_like_surrender_dialog(image)
                or battlefield_ready(image, stop_check=stop)
                or active_battle_ready(image, stop_check=stop)):
            return False
    return not (stop and stop())


def recover_home_bonus(nav,frame):
    from coc_bot.vision.notices import home_star_bonus_button
    point=home_star_bonus_button(frame)
    if point is None:
        nav.__dict__.pop('_home_bonus_taps',None)
        return False
    if nav.__dict__.get('_home_bonus_taps',0)>=2 or nav._stopping():return False
    if home_star_bonus_button(nav.capture.screenshot())!=point or nav._stopping():return False
    nav._home_bonus_taps=nav.__dict__.get('_home_bonus_taps',0)+1
    logger.info('Home Star Bonus received — acknowledging delivered loot')
    nav.input.tap(*point,jitter=0)
    return True


def verify_announcement(capture, classifier, frame, view, stopping, nav):
    if view.kind != 'announcement' or stopping():
        return False
    stamp = panel_stamp(frame)
    fresh = capture.screenshot()
    if stopping():
        return False
    current = foreground(fresh, classifier)
    if current != view or not fresh_pair(capture, frame, fresh) or not same_panel(stamp, fresh):
        if current.blocked and not stopping():
            report_popup(nav, fresh, 'ambiguous')
        return False
    return not stopping()


def recover_home_announcement(nav, frame, view=None):
    classifier = getattr(nav, 'classifier', None)
    view = view or foreground(frame, classifier)
    if view.kind != 'announcement' or nav._stopping():
        return False
    closed = nav.__dict__.setdefault('_closed_announcements', set())
    # Home and chat may each finish an attack, including on accounts that
    # never open chat. Carry the same one-shot rule into saved recovery.
    from coc_bot.attack.recovery import AttackCheckpoint, reserve_return_notice
    config = getattr(nav, 'config', None)
    checkpoint = AttackCheckpoint(config) if config is not None else None
    state = checkpoint.load() if checkpoint is not None else None
    if view.name in closed or (state and view.name in state.get('closed_announcements', ())):
        report_popup(nav, frame, 'persistent')
        return False
    if not verify_announcement(nav.capture, classifier, frame, view, nav._stopping, nav):
        return False
    if state:
        reserve_return_notice(checkpoint, state['id'], view)
    elif checkpoint is not None and checkpoint.load() is not None:
        return False
    if nav._stopping():
        return False
    # A loading frame or a second announcement cannot rearm the first.
    closed.add(view.name)
    logger.info('Verified {} announcement on two captures, closing once', view.name)
    nav.input.tap(*view.point, jitter=0)
    return True


def recover_optional_update(nav, frame):
    """Android Back dismisses this specific offer without entering the store."""
    from coc_bot.vision.notices import optional_update_visible
    if not optional_update_visible(frame):
        return False
    if nav._stopping() or nav.__dict__.get('_update_back_sent'):
        return False
    fresh = nav.capture.screenshot()
    if (nav._stopping() or not fresh_pair(nav.capture, frame, fresh)
            or foreground(fresh, getattr(nav, 'classifier', None)).kind != 'update'
            or nav._stopping()):
        return False
    nav._update_back_sent = True
    logger.info('Verified optional Clash update over Home — dismissing with Back')
    nav.input.back()
    return True


def recover_free_chest(nav,frame):
    from coc_bot.vision.notices import free_chest_tap_point
    point=free_chest_tap_point(frame,nav._stopping)
    if point is None or nav._stopping() or nav.__dict__.get('_free_chest_taps',0)>=60:return False
    if free_chest_tap_point(nav.capture.screenshot(),nav._stopping)!=point or nav._stopping():return False
    nav._free_chest_taps=nav.__dict__.get('_free_chest_taps',0)+1
    nav.__dict__.pop('_resource_reward_taps', None)
    logger.info('Free reward chest — following verified Tap prompt')
    nav.input.tap(*point,jitter=0)
    return True


def recover_reward_summary(nav, frame, *, confirmation=None):
    from coc_bot.vision.battle_menu import reward_continue_button
    from coc_bot.vision.notices import free_reward_skip_button,free_reward_skip_confirm_button,free_chest_skip_button,delivered_snack_button
    def button(image):
        return (delivered_snack_button(image) or free_reward_skip_confirm_button(image) or free_reward_skip_button(image)
                or free_chest_skip_button(image,nav._stopping)
                or reward_continue_button(image,stop_check=nav._stopping))
    point = confirmation.point if confirmation else button(frame)
    if point is None or nav._stopping() or nav.__dict__.get('_resource_reward_taps',0)>=60:return False
    fresh = nav.capture.screenshot()
    if confirmation:
        if (not fresh_pair(nav.capture, frame, fresh)
                or foreground(fresh, getattr(nav, 'classifier', None)) != confirmation):
            return False
    elif button(fresh) != point:
        return False
    if nav._stopping():return False
    nav._resource_reward_taps=nav.__dict__.get('_resource_reward_taps',0)+1
    nav.__dict__.pop('_free_chest_taps', None)
    logger.info('Delivered reward summary — advancing before village verification')
    nav.input.tap(*point,jitter=0)
    return True


def recover_foreground(nav, frame, view):
    """A failed known action must never fall through to a background action.

    None leaves specialized free reward and summary checks to the caller.
    """
    from coc_bot.vision.connection_dialog import recover_connection_error
    if view.kind == 'reload':
        return nav._dismiss_popup(frame) is not False
    if view.kind == 'connection':
        return recover_connection_error(nav, frame)
    if view.kind == 'update':
        return recover_optional_update(nav, frame)
    if view.kind == 'required_update':
        # Only the device owner can update the app. Never Back through it.
        return False
    if view.kind == 'confirmation':
        if view.name == 'free_reward_skip':
            return recover_reward_summary(nav, frame, confirmation=view)
        report_popup(nav, frame, 'ambiguous')
        return False
    if view.kind == 'announcement':
        return recover_home_announcement(nav, frame, view)
    if view.kind == 'uncertain' and view.name == 'event_card':
        # No generic claim, reward or dialogue actions on new announcement art.
        report_popup(nav, frame)
        return False
    return None


def recover_home_overlay(nav, frame, *, view=None):
    """Recover independently recognized, non-spending notices and summaries."""
    if not isinstance(frame,np.ndarray):return False
    view = view or foreground(frame, getattr(nav, 'classifier', None))
    handled = recover_foreground(nav, frame, view)
    if handled is not None:
        return handled
    if recover_reward_summary(nav,frame):return True
    if recover_free_chest(nav,frame):return True
    if recover_home_bonus(nav,frame):return True
    # This same mandatory free calendar can appear while loading a saved
    # account. Dismiss it before identity verification, without treating the
    # source account's tag/settings as proof of the destination's identity.
    from coc_bot.builder_base.vision import BuilderReader
    calendar=nav.__dict__.get('_calendar_reader')
    if calendar is None:
        calendar=BuilderReader(nav._stopping);nav._calendar_reader=calendar
    close=calendar.daily_reward_close(frame)
    if close:
        claim=calendar.daily_reward_claim(frame);point=claim or close
        key='claim' if claim else 'close'
        counts=nav.__dict__.setdefault('_calendar_taps',{})
        if nav._stopping() or counts.get(key,0)>=2:return False
        fresh=nav.capture.screenshot()
        if (calendar.daily_reward_close(fresh)!=close or calendar.daily_reward_claim(fresh)!=claim
            or nav._stopping()):return False
        counts[key]=counts.get(key,0)+1
        logger.info('Free daily calendar — {}', 'claiming available reward' if claim else 'closing claimed calendar')
        nav.input.tap(*point,jitter=0)
        return True
    nav.__dict__.pop('_calendar_taps',None)
    from coc_bot.vision.notices import event_ended_button,story_dialogue,welcome_back_button,battle_menu_tip_button,defense_results_return_button
    result=defense_results_return_button(frame)
    if result:
        if (nav._stopping() or nav.__dict__.get('_defense_results_taps',0)>=2
            or defense_results_return_button(nav.capture.screenshot())!=result or nav._stopping()):return False
        nav._defense_results_taps=nav.__dict__.get('_defense_results_taps',0)+1
        logger.info('Completed defense summary — returning to village before account verification')
        nav.input.tap(*result,jitter=0)
        return True
    nav.__dict__.pop('_defense_results_taps',None)
    welcome=welcome_back_button(frame)
    if welcome:
        if welcome_back_button(nav.capture.screenshot())==welcome and not nav._stopping():
            nav.input.tap(*welcome,jitter=0)
            return True
        return False
    event=event_ended_button(frame)
    if event:
        fresh=nav.capture.screenshot()
        second=event_ended_button(fresh)
        if second==event and not nav._stopping():
            nav.input.tap(*second,jitter=0)
            return True
        return False
    tip=battle_menu_tip_button(frame)
    if tip:
        if (battle_menu_tip_button(nav.capture.screenshot())!=tip or nav._stopping()
            or nav.__dict__.get('_battle_tip_taps',0)>=2):return False
        nav._battle_tip_taps=nav.__dict__.get('_battle_tip_taps',0)+1
        nav.input.tap(*tip,jitter=0)
        return True
    story=story_dialogue(frame)
    if story:
        second=story_dialogue(nav.capture.screenshot())
        if second!=story or nav._stopping():return False
        counts=nav.__dict__.setdefault('_story_counts',{})
        key=story['signature']
        if counts.get(key,0)>=2:return False
        counts[key]=counts.get(key,0)+1
        if key.startswith('craft_'):
            logger.info('Advancing verified Craft Event tutorial caption {}', key)
        nav.input.tap(*story['point'],jitter=0)
        return True
    title=_white_label(frame,(.30,.075,.70,.155),nav._stopping)
    okay=_white_label(frame,(.45,.80,.57,.88),nav._stopping)
    if title=='welcomebackchief' and okay=='okay' and not nav._stopping():
        nav.input.tap(round(frame.shape[1]*.511),round(frame.shape[0]*.835),jitter=0)
        return True
    if view.blocked:
        report_popup(nav, frame)
    return False


def ensure_home(nav, timeout=15):
    deadline = time.monotonic() + timeout
    recovery = AuxiliaryRecovery(nav.classifier, nav.input, nav._stopping)
    observations = 0
    while time.monotonic() < deadline and not nav._stopping():
        frame = nav.capture.screenshot()
        if nav._stopping():
            return False
        view = foreground(frame, nav.classifier)
        if recover_home_overlay(nav,frame,view=view):
            observations = 0
        elif view.blocked:
            return False
        elif nav.classifier._clan_chat_anchor_visible(frame):
            nav.close_clan_chat(frame)
            observations = 0
        elif nav.classifier.auxiliary_page(frame) is not None:
            if not recovery.close(frame):
                return False
            observations = 0
        elif home_build_control_visible(frame) and not nav.classifier.looks_like_blocking_popup(frame):
            observations += 1
            if observations >= 2:
                destination_confirmed(nav)
                return True
        else:
            observations = 0
        if interrupted_sleep(.4, nav._stopping):
            return False
    return False
