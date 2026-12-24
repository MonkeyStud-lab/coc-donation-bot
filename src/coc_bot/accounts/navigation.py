"""Account navigation with fresh anchors and independent player-tag reads.

Never logs OCR output or captures login screens to disk. Unknown layouts stop.
"""
from functools import lru_cache
from difflib import SequenceMatcher
from pathlib import Path
import re
import time
import tempfile
import hashlib
from collections import OrderedDict
from loguru import logger
import cv2
import numpy as np
from coc_bot.vision.popups import foreground, fresh_pair
from coc_bot.accounts.store import tag
from coc_bot.upgrades.vision import text, crop
from coc_bot.stop import interrupted_sleep


@lru_cache(maxsize=12)
def anchor(name):
    return cv2.imread(str(Path(__file__).with_name('assets')/(name+'.png')))


def find(frame, name, bounds=(0, 0, 1, 1)):
    if frame is None:
        return None
    # Artwork was inspected at 1853x1048. Scale the observation, not tap output.
    canvas = cv2.resize(frame, (1853, 1048))
    template = anchor(name)
    region = crop(canvas, bounds)
    if template is None or region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
        return None
    _, score, _, point = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))
    if score < .90 and name in ('switch_heading','switch_close'):
        # Supercell ID can render its drawer at a smaller scale than the village.
        template=cv2.resize(template,None,fx=.85,fy=.85,interpolation=cv2.INTER_AREA)
        _, score, _, point=cv2.minMaxLoc(cv2.matchTemplate(region,template,cv2.TM_CCOEFF_NORMED))
    if score < .90:
        alternate = {'my_profile': 'my_profile_inactive', 'settings_tab': 'settings_tab_active'}.get(name)
        if alternate:
            return find(frame, alternate, bounds)
        return None
    x = point[0] + round(bounds[0]*1853) + template.shape[1]/2
    y = point[1] + round(bounds[1]*1048) + template.shape[0]/2
    return round(x*frame.shape[1]/1853), round(y*frame.shape[0]/1048)


@lru_cache(maxsize=1)
def _tag_font():
    with np.load(Path(__file__).with_name('assets')/'tag_glyphs.npz',allow_pickle=False) as archive:
        return {key:archive[key] for key in archive.files}


def _tag_parts(image, cyan):
    hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    mask=cv2.inRange(hsv,(92,60,220),(108,255,255)) if cyan else cv2.inRange(hsv,(0,0,185),(180,100,255))
    _,_,stats,_=cv2.connectedComponentsWithStats(mask)
    boxes=sorted([(x,y,w,h) for x,y,w,h,area in stats[1:]
                  if h>=image.shape[0]*.35 and area>=7],key=lambda b:b[0])
    if not 6<=len(boxes)<=16:return None
    # A tag is one distinct glyph row, not merged background or overlapping text.
    if any(w>h*1.2 or w<h*.20 for x,y,w,h in boxes):return None
    if any(a[0]+a[2]>=b[0] for a,b in zip(boxes,boxes[1:])):return None
    if max(y+h for x,y,w,h in boxes)-min(y+h for x,y,w,h in boxes)>image.shape[0]*.18:return None
    return mask,boxes


def _font_character(glyph):
    h,w=glyph.shape;shape=cv2.resize(glyph,(24,32),interpolation=cv2.INTER_AREA)/255
    scores={}
    for key,packed in _tag_font().items():
        label=key.split('_')[0];label='#' if label=='hash' else label
        reference=packed[:-1].reshape(32,24)
        overlap=float(np.minimum(shape,reference).sum())/max(1,float(np.maximum(shape,reference).sum()))
        score=overlap-min(.3,abs(w/h-float(packed[-1]))*.25)
        scores[label]=max(scores.get(label,0),score)
    ranked=sorted(scores.items(),key=lambda v:v[1],reverse=True)
    return ranked[0][0] if len(ranked)>1 and ranked[0][1]>=.94 and ranked[0][1]-ranked[1][1]>=.06 else None


def read_tag(frame, box, stop=None, *, cyan=False):
    from coc_bot.runtime.processes import run_process
    image = crop(frame, box)
    parts=_tag_parts(image,cyan)
    if parts is None or stop and stop():return None
    mask,boxes=parts
    if cyan:
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        gray = cv2.bitwise_not(cv2.inRange(hsv, (92,80,200), (108,220,255)))
    else:
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        gray = cv2.bitwise_not(cv2.inRange(hsv, (0,0,200), (180,80,255)))
    gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    gray = cv2.copyMakeBorder(gray,15,15,15,15,cv2.BORDER_CONSTANT,value=255)
    with tempfile.TemporaryDirectory(prefix='coc-tag-') as folder:
        path = Path(folder)/'tag.png'
        cv2.imwrite(str(path), gray)
        result = run_process(['tesseract',str(path),'stdout','--psm','7','-c',
                              'tessedit_char_whitelist=#0289PYLQGRJCUV'],
                             text=True, timeout=4, stop_check=stop)
        raw = (result.stdout or '').strip().replace(' ', '')
        # Deleted characters cannot pass simply because the shortened tag is valid.
        match = re.fullmatch(r'#?([0289PYLQGRJCUV]{5,15})', raw)
        if match and len(match[1])+1==len(boxes):
            letters = list(match[1])
            for i, (letter, (x, y, w, h)) in enumerate(zip(letters, boxes[1:])):
                if letter in '0QJU':
                    # Whole-line OCR can swap these even with the right length.
                    # Only resolve the same pair with an independently matched
                    # glyph. The saved account must never influence this read.
                    visual = _font_character(mask[y:y+h, x:x+w])
                    pair = ('0', 'Q') if letter in '0Q' else ('J', 'U')
                    if visual in pair:
                        letters[i] = visual
            return tag('#'+''.join(letters))
        characters=[]
        for x,y,w,h in boxes:
            if stop and stop():return None
            glyph=mask[y:y+h,x:x+w];label=_font_character(glyph)
            if label is None:
                isolated=cv2.copyMakeBorder(255-cv2.resize(glyph,None,fx=4,fy=4,interpolation=cv2.INTER_CUBIC),
                                           24,24,24,24,cv2.BORDER_CONSTANT,value=255)
                cv2.imwrite(str(path),isolated)
                result=run_process(['tesseract',str(path),'stdout','--psm','10','-c',
                                    'tessedit_char_whitelist=#0289PYLQGRJCUV'],text=True,timeout=4,stop_check=stop)
                label=(result.stdout or '').strip()
            if not re.fullmatch(r'[#0289PYLQGRJCUV]',label or ''):return None
            characters.append(label)
        raw=''.join(characters)
    # No O/0, B/8 or I/1 substitution. Every visible character must be accounted for.
    return tag(raw) if re.fullmatch(r'#[0289PYLQGRJCUV]{5,15}',raw) else None


def read_name(image, stop=None):
    """Names nominate a chooser card; only the independently read tag verifies it."""
    value=text(image,stop=stop).strip()
    if value or stop and stop():return value
    mask=cv2.inRange(cv2.cvtColor(image,cv2.COLOR_BGR2HSV),(0,0,190),(180,80,255))
    points=cv2.findNonZero(mask)
    if points is None:return ''
    x,y,w,h=cv2.boundingRect(points)
    tight=cv2.resize(255-mask[y:y+h,x:x+w],None,fx=3,fy=3,interpolation=cv2.INTER_CUBIC)
    tight=cv2.copyMakeBorder(tight,20,20,20,20,cv2.BORDER_CONSTANT,value=255)
    from coc_bot.runtime.processes import run_process
    with tempfile.TemporaryDirectory(prefix='coc-name-') as folder:
        path=Path(folder)/'name.png';cv2.imwrite(str(path),tight)
        result=run_process(['tesseract',str(path),'stdout','--psm','8','-l','eng'],
                           text=True,timeout=4,stop_check=stop)
    return (result.stdout or '').strip() if result.returncode==0 else ''


def profile_scroll_point(frame):
    """Start on a native flat panel, outside the embedded 3-D hero viewer."""
    canvas=cv2.resize(frame,(1853,1048));hsv=cv2.cvtColor(canvas,cv2.COLOR_BGR2HSV)
    cream=cv2.inRange(hsv,(10,0,190),(50,50,255))
    blue=cv2.inRange(hsv,(105,20,105),(120,100,215))
    for mask in (cream,blue):
        choices=[]
        for left,right in ((850,1200),(300,550),(1450,1620)):
            allowed=(mask[250:900,left:right]>0).mean(1)>.94
            uniform=canvas[250:900,left:right].std(axis=1).max(axis=1)<6
            allowed &= uniform
            start=None
            for y in range(len(allowed)+1):
                if y<len(allowed) and allowed[y]:
                    if start is None:start=y
                elif start is not None:
                    if y-start>=12:
                        center=250+(start+y)//2
                        if center<=880:choices.append((y-start,(left+right)//2,center))
                    start=None
        if choices:
            _,x,y=max(choices)
            return round(x*frame.shape[1]/1853),round(y*frame.shape[0]/1048)
    return None


def profile_strip_still_visible(frame,point):
    if point is None:return False
    x=round(point[0]*1853/frame.shape[1]);y=round(point[1]*1048/frame.shape[0])
    canvas=cv2.resize(frame,(1853,1048));area=canvas[y-4:y+5,x-65:x+66]
    if area.shape!=(9,131,3):return False
    hsv=cv2.cvtColor(area,cv2.COLOR_BGR2HSV)
    cream=cv2.inRange(hsv,(10,0,190),(50,50,255))
    blue=cv2.inRange(hsv,(105,20,105),(120,100,215))
    return bool(((cream|blue)>0).mean()>.97 and area.std(axis=1).max()<6)


def profile_uncovered(frame):
    """Bright native Profile text/X reject dimmed controls below a popup."""
    canvas=cv2.resize(frame,(1853,1048))
    def white(image):return cv2.inRange(cv2.cvtColor(image,cv2.COLOR_BGR2HSV),(0,0,245),(180,50,255))
    for name,box in (('my_profile',(.1,.02,.24,.13)),('menu_close',(.84,.02,.91,.14))):
        point=find(canvas,name,box);reference=anchor(name)
        if point is None or reference is None:return False
        h,w=reference.shape[:2];x,y=point
        region=canvas[y-h//2:y-h//2+h,x-w//2:x-w//2+w]
        if region.shape!=reference.shape or (white(region)>0).sum()<max(25,(white(reference)>0).sum()*.8):return False
    return True


def picker_rows(frame, stop=None, *, include_game_name=True):
    """Return visible Supercell ID names only; never parse login/email fields."""
    if not find(frame, 'switch_heading', (.71, .30, 1, .48)):
        raise ValueError('Saved-account chooser is not visible')
    canvas = cv2.resize(frame, (1853, 1048))
    # White account cards below the chooser heading. Login has no town-hall line.
    gray = cv2.cvtColor(canvas, cv2.COLOR_BGR2GRAY)
    mask = cv2.inRange(gray[490:1040, 1340:], 248, 255)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    result = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not 400 <= w <= 505 or not 75 < h < 150 or not 4.3 <= w/h <= 4.9:
            continue
        top = y+490
        left = x+1340
        card = cv2.resize(canvas[top:top+h,left:left+w],(487,106))
        detail = text(card[65:94,102:427], stop=stop)
        if 'town hall' not in detail.lower():
            continue
        name = text(card[17:46,102:402], stop=stop).strip()
        game_name = text(card[45:68,137:427], stop=stop).strip() if include_game_name else ''
        if name and len(name) <= 60:
            hall = re.fullmatch(r'town hall\s*:\s*(\d{1,2})', detail.strip(), re.IGNORECASE)
            result.append({'name': name, 'game_name': game_name,
                           'hall': int(hall[1]) if hall else None, 'point': (round((left+w*.47)*frame.shape[1]/1853),
                                                   round((top+h/2)*frame.shape[0]/1048))})
    return sorted(result, key=lambda r: r['point'][1])


class SwitchNotReady(ValueError):
    """The selected village has not reached a verifiable screen."""


class PopupBlocked(SwitchNotReady):
    """Keep the saved switch, but do not retry an exhausted popup."""


class TagConflict(SwitchNotReady):
    """Profile was stable but Settings could not corroborate it."""

    def __init__(self, profile_tag):
        super().__init__('Could not verify the same player tag on Profile and Settings')
        self.profile_tag = profile_tag


def saved_switch(nav, store, *, resume=False):
    state = store.load()
    pending = state.get('pending') or {}
    if (pending.get('kind') != 'switch' or not pending.get('target')
            or not pending.get('previous') or pending['previous'] != state['active']):
        raise ValueError('No valid saved switch to resume')
    previous = store.account(pending['previous'])
    target = store.account(pending['target'])
    if not previous or not target:
        raise ValueError('A saved switch account disappeared')
    nav.switch_profiles = (store, (previous['id'], target['id']))
    if not resume:
        try:
            return nav.switch(target)
        except PopupBlocked:
            raise
        except SwitchNotReady as exc:
            logger.warning('Account switch interrupted: {}; checking the loaded village', exc)
    nav.check()
    nav.session.navigator.classifier.arm_live_replay_watch()
    identity = nav.identity(target)
    nav.check()
    if identity['tag'] == target['tag']:
        logger.info('Saved switch destination already verified: {}', target['nickname'])
        nav.button('menu_close', (.84, .02, .91, .14))
        return identity
    if identity['tag'] != previous['tag']:
        raise ValueError(f"Unexpected village {identity['tag']} during saved switch; selection paused")
    logger.info('Previous village verified; selecting {} once', target['nickname'])
    return nav.switch(target)


class AccountNavigator:
    allow_popup_restart = False
    _popup_relaunched = False

    def __init__(self, session, stop=lambda: False):
        self.session, self.stop = session, stop
        self.capture = session.capture
        # Practice mode still navigates; only donation/deployment inputs are dry-run.
        self.input = getattr(session, 'nav_input', None) or session.input
        self._picker_cache=OrderedDict()
        self._chooser_observation=None
        self._names_only=False
        self.metrics={'captures':0,'chooser_reads':0,'chooser_cache_hits':0}

    def check(self):
        if self.stop():
            raise ValueError('Account operation stopped; verify the loaded account before starting')

    def frame(self):
        self.check()
        frame = self.capture.screenshot()
        if 'metrics' in self.__dict__:self.metrics['captures']+=1
        self.check()
        return frame

    def tap(self, point):
        self.check()
        self._chooser_observation=None
        self.input.tap(*point, jitter=0)
        if interrupted_sleep(.5, self.stop):
            self.check()

    def button(self, name, bounds=(0, 0, 1, 1), *, frame=None):
        point = find(self.frame() if frame is None else frame, name, bounds)
        if not point:
            raise ValueError('Account controls changed or are covered; open your home village and retry')
        self.tap(point)

    def recover_stalled_bank(self,frame,elapsed):
        from coc_bot.vision.notices import stalled_season_bank_visible
        if elapsed<30 or self.__dict__.get('_season_bank_relaunched') or not stalled_season_bank_visible(frame):return False
        from coc_bot.accounts.startup import unresolved
        if unresolved(self.session.config) or not self.switch_restart_safe():return False
        self.check()
        if not stalled_season_bank_visible(self.frame()):return False
        self.check()
        self._season_bank_relaunched=True
        logger.warning('Season payout animation stalled without controls — relaunching once; account identity still requires verification')
        self.session.app.force_stop()
        self.check()
        self.session.app.launch()
        return True

    def switch_restart_safe(self):
        profiles = getattr(self, 'switch_profiles', None)
        if profiles is None:
            return True
        from coc_bot.accounts.startup import idle_for_restart
        from coc_bot.config import load_config
        store, account_ids = profiles
        for account_id in set(account_ids):
            with store.scope(account_id):
                if not idle_for_restart(load_config()):
                    return False
        return True

    def require_idle_recovery(self):
        """Re-read the live journals and switch intent immediately before input."""
        from coc_bot.accounts.startup import idle_for_restart
        self.check()
        profiles = getattr(self, 'switch_profiles', None)
        if not (profiles or self.allow_popup_restart) or self.session.config.dry_run:
            raise PopupBlocked('Automatic account recovery is disabled for this session')
        if profiles:
            if not self.switch_restart_safe():
                raise PopupBlocked('An unfinished action blocks account recovery')
            store, ids = profiles
            current = store.load()
            intent = current.get('pending') or {}
            if (intent.get('kind') != 'switch' or current['active'] != ids[0]
                    or ids != (intent.get('previous'), intent.get('target'))):
                raise ValueError('Saved switch changed during recovery')
        elif not idle_for_restart(self.session.config):
            raise PopupBlocked('An unfinished action blocks account recovery')
        self.check()

    def check_restart_screen(self, frame, *, verified_donation=False):
        from coc_bot.vision.battle_menu import active_battle_ready, battlefield_ready
        classifier = self.session.navigator.classifier
        self.check()
        # Orange and green troop art can trip the coarse surrender colour
        # test. A real two-button prompt always takes foreground precedence.
        if (foreground(frame, classifier).blocked or classifier.looks_like_live_replay(frame)
                or (not verified_donation and classifier.looks_like_surrender_dialog(frame))
                or battlefield_ready(frame, stop_check=self.stop)
                or active_battle_ready(frame, stop_check=self.stop)):
            raise PopupBlocked('A battle or foreground prompt blocks relaunch')
        self.check()

    def recover_donation_panel(self, frame):
        """A handoff can start while the last donation panel is still open."""
        from coc_bot.vision.donation_calibration import confirm_donation_header, donation_header
        if not (self.allow_popup_restart or getattr(self, 'switch_profiles', None)):
            return False
        title = donation_header(frame)
        if title is None:
            return False
        if getattr(self, '_panel_relaunched', False):
            raise PopupBlocked('Donation panel persisted after relaunch. Account verification is pending.')
        tried = getattr(self, '_panel_close_sent', False)
        if tried and interrupted_sleep(3, self.stop):
            self.check()
        classifier = self.session.navigator.classifier
        fresh = confirm_donation_header(self.capture, classifier, frame, title, self.stop)
        if fresh is None:
            self.check()
            # A changing screen needs a new decision, never an old coordinate.
            if getattr(self, '_panel_unconfirmed', False):
                raise PopupBlocked('Donation panel did not settle on independent captures')
            self._panel_unconfirmed = True
            return True
        if not tried:
            self.require_idle_recovery()
            self._panel_close_sent = True
            logger.info('Verified open donation panel before account identification, closing once with Back')
            self.input.back()
        else:
            self.check_restart_screen(fresh, verified_donation=True)
            self.require_idle_recovery()
            self._panel_relaunched = True
            self._loading_relaunched = True
            logger.warning('Donation panel stayed open after Back, relaunching Clash once before checking identity')
            self.session.app.force_stop()
            self.check()
            self.session.app.launch()
        return True

    def recover_home_popup(self, frame, view=None):
        """An opaque village prompt may justify a restart, never a guessed identity."""
        from coc_bot.progression.home import stalled_home_popup
        from coc_bot.vision.notices import dimmed_home_popup
        profiles = getattr(self, 'switch_profiles', None)
        view = view or foreground(frame, self.session.navigator.classifier)
        if not view.blocked:
            return False
        if view.kind == 'required_update':
            raise PopupBlocked('Clash requires an update before the saved account can be verified.')
        if (self._popup_relaunched or not (profiles or self.allow_popup_restart)
                or view.kind != 'uncertain' or not dimmed_home_popup(frame)):
            from coc_bot.progression.home import report_popup
            report_popup(self.session.navigator, frame, 'persistent' if self._popup_relaunched else 'ambiguous')
            raise PopupBlocked('A popup still covers the village. Account verification is pending.')
        self.check()
        if interrupted_sleep(4, self.stop):
            self.check()
        fresh = self.frame()
        classifier = self.session.navigator.classifier
        if foreground(fresh, classifier) != view:
            return True  # The new foreground gets its own decision.
        if not fresh_pair(self.session.capture, frame, fresh):
            raise PopupBlocked('Two independent village captures are required before a restart.')
        if not stalled_home_popup(frame, fresh, classifier, self.stop):
            self.check()
            raise PopupBlocked('The popup or battle state changed. No restart was sent.')
        self.require_idle_recovery()
        self._popup_relaunched = True
        logger.warning('Unknown popup over the village — relaunching Clash once before identity verification')
        self.session.app.force_stop()
        self.check()
        self.session.app.launch()
        return True

    def recover_tag_conflict(self, conflict, intent):
        """Relaunch at most once per saved handoff, only from idle Settings."""
        from coc_bot.vision.screens import ScreenType
        if getattr(self, '_identity_relaunched', False) or not getattr(self, 'switch_profiles', None):
            return False
        store, ids = self.switch_profiles
        if intent.get('kind') != 'switch' or ids != (intent.get('previous'), intent.get('target')):
            return False
        accounts = [store.account(i) for i in ids]
        if not all(accounts) or conflict.profile_tag not in {a['tag'] for a in accounts}:
            return False
        classifier = self.session.navigator.classifier
        for _ in range(2):
            frame = self.frame()
            if (classifier.classify(frame) != ScreenType.SETTINGS
                    or not find(frame, 'menu_close', (.84,.02,.91,.14))
                    or not find(frame, 'id_heading', (.16,.13,.36,.24))
                    or not find(frame, 'id_switch', (.62,.13,.70,.25))
                    or find(frame, 'switch_heading', (.71,.30,1,.48))):
                return False
        if not self.switch_restart_safe():
            raise ValueError('Account switch recovery is blocked by an unfinished action')
        current = store.load()
        if current['pending'] != intent or current['active'] != intent['previous']:
            raise ValueError('Saved switch changed during recovery')
        self.check()
        self._identity_relaunched = True
        logger.warning('Profile and Settings disagree during saved switch. Relaunching Clash once to verify again')
        self.session.app.force_stop()
        self.check()
        self.session.app.launch()
        return True

    def waiting_for_switch(self, frame):
        if not (getattr(self, 'switch_profiles', None) or self.allow_popup_restart):
            return False
        classifier = self.session.navigator.classifier
        if classifier.looks_like_live_replay(frame) is True:
            self._loading_since = None
            return True
        if classifier._template_visible(frame, 'loading') is not True:
            self._loading_since = None
            return False
        stamp = cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA)
        now = time.monotonic()
        since = getattr(self, '_loading_since', None)
        if since is None or cv2.absdiff(stamp, self._loading_stamp).mean() > 2:
            self._loading_since, self._loading_stamp = now, stamp
        elif now - since >= 180 and getattr(self, '_loading_relaunched', False):
            raise PopupBlocked('Clash is still on the same loading screen after relaunch. Check for a required update.')
        elif now - since >= 45 and not getattr(self, '_loading_relaunched', False):
            fresh = self.frame()
            if (fresh_pair(self.capture, frame, fresh)
                    and not foreground(fresh, classifier).blocked
                    and classifier.looks_like_live_replay(fresh) is not True
                    and classifier._template_visible(fresh, 'loading') is True
                    and cv2.absdiff(cv2.resize(fresh, (64, 36), interpolation=cv2.INTER_AREA), stamp).mean() <= 2):
                self.check_restart_screen(fresh)
                self.require_idle_recovery()
                self._loading_relaunched = True
                self._loading_since = None
                logger.warning('Clash loading screen unchanged for 45s, relaunching once before checking identity')
                self.session.app.force_stop()
                self.check()
                self.session.app.launch()
        return True

    def menu(self, *, allow_drawer_restart=True, allow_reward_retry=True):
        frame = self.frame()
        nav = self.session.navigator
        # These dialogs can leave menu anchors visible underneath them. Recover
        # them before any anchor can authorize a tab or identity read.
        from coc_bot.progression.home import recover_home_overlay
        from coc_bot.vision.battle_menu import home_build_control_visible
        from coc_bot.progression.preparation import army_editor_close_button,picker_editor_visible
        from coc_bot.vision.battle_menu import direct_match_button
        from coc_bot.upgrades.vision import UpgradeReader
        from coc_bot.progression.troop_info import read_info
        from coc_bot.vision.notices import reward_reveal_visible,stalled_season_bank_visible
        sidebar_reader=UpgradeReader(self.stop)
        sidebar_closed=info_closed=picker_closed=False
        started=time.monotonic();unknown=0
        for _ in range(200):
            if time.monotonic()-started>360:raise SwitchNotReady('Account notices did not finish; verification remains pending')
            view = foreground(frame, nav.classifier)
            if not view.blocked and self.recover_donation_panel(frame):unknown=0
            elif recover_home_overlay(nav,frame,view=view):unknown=0
            elif self.recover_home_popup(frame, view):unknown=0
            elif self.waiting_for_switch(frame):unknown=0
            elif reward_reveal_visible(frame):unknown=0  # Native reward animation; no input.
            elif stalled_season_bank_visible(frame):
                # The pig/coins animate; fixed hall chrome establishes this
                # control-free scene. Wait thirty seconds, then recover once,
                # without spending the unknown-screen budget on unrelated OCR.
                unknown=0
                self.recover_stalled_bank(frame,time.monotonic()-started)
            elif isinstance(frame,np.ndarray) and (info:=read_info(frame,self.stop)) is not None:
                if info_closed or read_info(self.frame(),self.stop)!=info:
                    raise ValueError('Troop Info did not settle before account recovery')
                self.tap(info['close']);info_closed=True
            elif picker_editor_visible(frame,self.stop):
                second=self.frame()
                if picker_closed or not picker_editor_visible(second,self.stop):
                    raise ValueError('Troop picker did not settle before account recovery')
                self.tap((round(frame.shape[1]*.50),round(frame.shape[0]*.17)))
                picker_closed=True
            elif isinstance(frame,np.ndarray) and (kind:=sidebar_reader.menu_kind(frame)):
                # Build/Research can remain open after an interrupted visit.
                # Recheck its exact heading and bright X before closing it;
                # never send the avatar tap through a purchase dialog.
                if sidebar_closed or sidebar_reader.menu_kind(self.frame())!=kind:
                    raise ValueError('Upgrade sidebar did not settle before account recovery')
                self.tap((round(frame.shape[1]*.984),round(frame.shape[0]*.032)))
                sidebar_closed=True
            elif ((find(frame,'my_profile',(.1,.02,.24,.13)) and find(frame,'menu_close',(.84,.02,.91,.14)))
                  or find(frame,'switch_heading',(.71,.30,1,.48)) or home_build_control_visible(frame)
                  or nav.classifier._clan_chat_anchor_visible(frame) or army_editor_close_button(frame,self.stop)
                  or direct_match_button(frame,stop_check=self.stop) is not None):break
            else:
                unknown+=1
                if unknown>=20:
                    if self.recover_stalled_bank(frame,time.monotonic()-started):unknown=0
                    else:
                        self.log_switch_frame('menu timeout', frame)
                        raise SwitchNotReady('No familiar village or menu was visible in 20 checks. Account verification is pending.')
            if interrupted_sleep(1,self.stop):self.check()
            frame=self.frame()
        else:raise SwitchNotReady('The village did not settle during account verification.')
        if find(frame, 'switch_heading', (.71, .30, 1, .48)):
            self.button('switch_close', (.94, 0, 1, .12))
            frame = self.frame()
        if find(frame, 'my_profile', (.1, .02, .24, .13)) and find(frame, 'menu_close', (.84, .02, .91, .14)):
            return frame
        # A rejected army read can leave My Army open. Close only its exact
        # heading and visible X, independent of uncertain troop/capacity reads.
        from coc_bot.progression.preparation import army_editor_close_button
        close=army_editor_close_button(frame,self.stop)
        if close:
            if army_editor_close_button(self.frame(),self.stop)!=close:
                raise ValueError('Army menu changed before account recovery')
            self.tap(close)
            frame=self.frame()
        from coc_bot.vision.battle_menu import direct_match_button
        drawer = direct_match_button(frame,stop_check=self.stop)
        if drawer is not None:
            if direct_match_button(self.frame(),stop_check=self.stop) != drawer:
                raise ValueError('Multiplayer menu changed before account recovery')
            self.check()
            self.input.back()
            interrupted_sleep(.6,self.stop)
            frame=self.frame()
        if nav.classifier._clan_chat_anchor_visible(frame):
            nav.close_clan_chat(frame)
            frame = self.frame()
        # Drawer closing animations and capture coordination can retain the
        # previous panel briefly. Wait for the same existing home anchors; do
        # not relax them or tap the avatar through an unverified transition.
        for _ in range(20):
            if (not foreground(frame, nav.classifier).blocked and home_build_control_visible(frame)
                    and nav.classifier._open_chat_icon_visible(frame)):break
            if interrupted_sleep(.3,self.stop):self.check()
            frame=self.frame()
        if foreground(frame, nav.classifier).blocked:
            raise SwitchNotReady('A popup covered Home during account verification')
        if not home_build_control_visible(frame) or not nav.classifier._open_chat_icon_visible(frame):
            if (allow_drawer_restart and drawer is not None
                    and direct_match_button(frame,stop_check=self.stop) == drawer):
                from coc_bot.accounts.startup import unresolved
                from coc_bot.accounts.store import read
                config = self.session.config
                castle = read(config.data_dir/'reinforcements/state.json', {})
                builders = read(config.data_dir/'builder_base/upgrades.json', {})
                if (self.switch_restart_safe() and not unresolved(config) and not builders.get('pending')
                        and castle.get('status') not in ('send_pending', 'send_unconfirmed')
                        and direct_match_button(self.frame(), stop_check=self.stop) == drawer):
                    self.check()
                    logger.warning('Multiplayer menu stayed open after Back; relaunching once to resume the handoff')
                    self.session.app.force_stop()
                    self.check()
                    self.session.app.launch()
                    return self.menu(allow_drawer_restart=False, allow_reward_retry=allow_reward_retry)
            raise ValueError('Return to your home village before changing accounts')
        self.tap((round(frame.shape[1]*100/1853), round(frame.shape[0]*112/1048)))
        frame = self.frame()
        if not find(frame, 'my_profile', (.1, .02, .24, .13)) or not find(frame, 'menu_close', (.84, .02, .91, .14)):
            # A second earned reward can open just after the village reappears.
            if allow_reward_retry and recover_home_overlay(nav,frame):
                return self.menu(allow_drawer_restart=allow_drawer_restart, allow_reward_retry=False)
            raise SwitchNotReady('Could not open the account menu')
        return frame

    def identity(self, expected=None, *, selected=False):
        frame=self.menu()
        if expected and expected.get('tag'):
            self.button('settings_tab', (.45, .02, .85, .13), frame=frame)
            tags = []
            for _ in range(2):
                settings = self.frame()
                if not (find(settings, 'id_heading', (.16,.13,.36,.24))
                        and find(settings, 'id_switch', (.62,.13,.70,.25))):
                    break
                tags.append(read_tag(settings, (844/1853,201/1048,1170/1853,235/1048),
                                     self.stop, cyan=True))
            if len(tags) == 2 and tags[0] == tags[1] and tags[0]:
                if tags[0] == expected['tag']:
                    name = read_name(crop(settings,(844/1853,155/1048,1170/1853,197/1048)), self.stop)
                    saved = expected.get('game_name', '')
                    if selected or (name and name.strip().casefold() == saved.strip().casefold()):
                        logger.info('Verified {} using two Settings tag reads and {}', tags[0],
                                    'selected Supercell ID' if selected else 'saved village name')
                        return {'tag': tags[0], 'name': name or saved}
                elif selected:
                    raise SwitchNotReady('A different account loaded; automation remains paused')
            # A missing label or uncertain read still has the original independent Profile check.
            frame=self.menu()
        self.button('my_profile', (.1, .02, .24, .13),frame=frame)
        frame = self.frame()
        first = read_tag(frame, (315/1853, 309/1048, 650/1853, 345/1048), self.stop)
        if not first:
            # Fresh profiles can still be populating after the tab has appeared.
            # Let that transition settle before sending a scroll gesture.
            interrupted_sleep(1,self.stop)
            frame=self.frame()
            first=read_tag(frame,(315/1853,309/1048,650/1853,345/1048),self.stop)
        for _ in range(20):
            if first:
                break
            # Profile can retain its previous scroll position (including achievements).
            self.check()
            from coc_bot.progression.home import recover_home_overlay
            if not profile_uncovered(frame):
                if recover_home_overlay(self.session.navigator,frame):
                    raise SwitchNotReady('Game reloaded during identity verification; retry the saved account operation')
                raise ValueError('Profile is covered or closed; no scrolling input sent')
            if not (find(frame,'my_profile',(.1,.02,.24,.13)) and find(frame,'menu_close',(.84,.02,.91,.14))):
                raise ValueError('Profile closed while finding the player tag; no scrolling input sent')
            h,w = frame.shape[:2]
            # The 3-D viewer can cover most of the page. Locate a stationary
            # native background strip rather than repeatedly dragging it.
            point=profile_scroll_point(frame)
            fresh=self.frame()
            latest=read_tag(fresh,(315/1853,309/1048,650/1853,345/1048),self.stop)
            if latest:
                first=latest;frame=fresh;break
            if point is None or not profile_strip_still_visible(fresh,point):
                # Inertia can move the page between captures. Wait for an
                # observed native strip; never scroll through a moving viewer.
                interrupted_sleep(.35,self.stop);frame=self.frame()
                first=read_tag(frame,(315/1853,309/1048,650/1853,345/1048),self.stop)
                continue
            self.input.swipe(*point,point[0],round(h*970/1048),duration_ms=120)
            interrupted_sleep(.7, self.stop)
            frame = self.frame()
            first = read_tag(frame, (315/1853,309/1048,650/1853,345/1048), self.stop)
        if not first:
            raise SwitchNotReady('Own player tag could not be read')
        if read_tag(self.frame(),(315/1853,309/1048,650/1853,345/1048),self.stop)!=first:
            raise SwitchNotReady('Profile tag did not settle. Open the home village and try again.')
        name = read_name(crop(frame, (315/1853, 266/1048, 700/1853, 309/1048)), self.stop)
        self.button('settings_tab', (.45, .02, .85, .13))
        frame = self.frame()
        if not find(frame, 'id_heading', (.16, .13, .36, .24)) or not find(frame, 'id_switch', (.62, .13, .70, .25)):
            raise ValueError('Link this village to Supercell ID in the game before adding it')
        second = read_tag(frame, (844/1853, 201/1048, 1170/1853, 235/1048), self.stop, cyan=True)
        if first != second or read_tag(self.frame(),(844/1853,201/1048,1170/1853,235/1048),self.stop,cyan=True)!=first:
            raise TagConflict(first)
        # Outlined white names can disappear against Settings' blue banner in
        # ordinary grayscale OCR. Do not discard a readable Profile name when
        # that independent Settings name is blank; neither name proves identity.
        region=crop(frame,(844/1853,155/1048,1170/1853,197/1048))
        settings_name=read_name(region,self.stop)
        return {'tag': first, 'name': settings_name or name.strip()}

    def chooser(self):
        self._chooser_observation=None
        frame = self.frame()
        if not find(frame, 'switch_heading', (.71,.30,1,.48)):
            menu=self.menu()
            self.button('settings_tab', (.45, .02, .85, .13),frame=menu)
            self.button('id_switch', (.62, .13, .70, .25))
            frame=None
        previous = None
        for _ in range(8):
            if frame is None:frame=self.frame()
            if find(frame, 'switch_heading', (.71, .30, 1, .48)):
                rows=self._read_cards(frame)
                if rows and previous is not None and self._same_cards(previous,rows):
                    self._chooser_observation=(frame,rows)
                    return frame
                previous = rows
            interrupted_sleep(.5, self.stop)
            frame=None
        raise ValueError('Saved-account chooser did not open')

    def learn(self):
        identity = self.identity()
        rows = self.saved_cards()
        normalize = lambda s: ''.join(c for c in s.casefold() if c.isalnum())
        matches = [r for r in rows if normalize(r['game_name']) == normalize(identity['name'])]
        if not matches:
            ranked = sorted(((SequenceMatcher(None,normalize(r['game_name']),normalize(identity['name'])).ratio(),i)
                             for i,r in enumerate(rows)), reverse=True)
            if ranked and ranked[0][0] >= .6 and (len(ranked)==1 or ranked[0][0]-ranked[1][0] > .2):
                matches = [rows[ranked[0][1]]]
        if len(matches) != 1 or sum(self.card_key(r)==self.card_key(matches[0]) for r in rows)!=1:
            raise ValueError('Current village is not uniquely named in the chooser. Give it a distinct game name and retry.')
        identity['selector'] = matches[0]['name']
        identity['hall'] = matches[0].get('hall')
        # Names only nominate a card. Reload it and prove the player tag before saving the link.
        self.switch(identity)
        identity['name']=matches[0]['game_name'] or identity['name']
        return identity

    def log_switch_frame(self, stage, frame):
        # Correlate repeated screens without retaining login or chooser pixels.
        if isinstance(frame, np.ndarray):
            thumb = cv2.resize(frame, (32, 18), interpolation=cv2.INTER_AREA)
            logger.info('Account switch {}: frame {}', stage, hashlib.sha256(thumb.tobytes()).hexdigest()[:16])

    def switch(self, account):
        started=time.monotonic()
        # Registration still inventories all IDs. Routine switching only needs
        # a stable visible candidate; its independently read player tag remains
        # mandatory after loading, regardless of the chooser's displayed name.
        self._names_only=True
        try:card=self.target_card({'name':account.get('selector','')})
        finally:self._names_only=False
        selected=time.monotonic()
        logger.info('Account switch timing: chooser selection {:.2f}s',selected-started)
        if self._chooser_observation is not None:
            self.log_switch_frame('chooser selection', self._chooser_observation[0])
        self.tap(card['point'])
        self.session.navigator.classifier.arm_live_replay_watch()
        # A village can be under attack when its saved account is opened.
        # Allow that defense to finish and the independently recognized summary
        # to close; do not mistake a one-minute load deadline for failed login.
        # Stop remains checked on every frame, and identity is still mandatory.
        deadline = time.monotonic()+240
        while time.monotonic() < deadline:
            frame = self.frame()
            from coc_bot.progression.home import recover_home_overlay
            view = foreground(frame, self.session.navigator.classifier)
            if (recover_home_overlay(self.session.navigator,frame,view=view)
                    or self.recover_home_popup(frame, view) or self.waiting_for_switch(frame)):
                if interrupted_sleep(.5,self.stop):self.check()
                continue
            from coc_bot.vision.battle_menu import home_build_control_visible
            home = home_build_control_visible(frame) and self.session.navigator.classifier._open_chat_icon_visible(frame)
            menu = find(frame,'my_profile',(.1,.02,.24,.13)) and not find(frame,'switch_heading',(.71,.30,1,.48))
            if home or menu:
                self.log_switch_frame('village candidate', frame)
                loaded=time.monotonic()
                logger.info('Account switch timing: account loading {:.2f}s',loaded-selected)
                identity = self.identity(account, selected=True)
                if identity['tag'] != account['tag']:
                    raise SwitchNotReady('A different account loaded; automation remains paused')
                self.button('menu_close', (.84, .02, .91, .14))
                logger.info('Account switch timing: identity verification {:.2f}s; total {:.2f}s; {}',
                            time.monotonic()-loaded,time.monotonic()-started,getattr(self,'metrics',{}))
                return identity|{'hall':card.get('hall')}
            interrupted_sleep(1, self.stop)
        self.log_switch_frame('load timeout', frame)
        raise SwitchNotReady('Account did not finish loading. Return to its home village in Live view, release control, then retry in Accounts.')

    @staticmethod
    def card_key(row):
        # Supercell ID names are the chooser's selector. Smaller village-name
        # and hall text may OCR differently after scrolling; neither authorizes
        # identity, which is proved from the reloaded village's player tag.
        return ''.join(c for c in row['name'].casefold() if not c.isspace())

    def _read_cards(self,frame):
        """Reuse OCR for identical chooser pixels, never for player-tag proof.

        Fresh screenshots still establish visibility and scroll stability. This
        cache is local to one navigator and cannot authorize a post-input tap.
        """
        self.check()
        if not find(frame,'switch_heading',(.71,.30,1,.48)):
            raise ValueError('Saved-account chooser is not visible')
        cache=self.__dict__.setdefault('_picker_cache',OrderedDict())
        summary=self.__dict__.get('_names_only',False)
        canvas=cv2.resize(frame,(1853,1048))
        key=(frame.shape,summary,hashlib.sha256(canvas[490:1040,1340:].tobytes()).digest())
        if key in cache:
            cache.move_to_end(key)
            if 'metrics' in self.__dict__:self.metrics['chooser_cache_hits']+=1
            return [dict(row) for row in cache[key]]
        rows=picker_rows(frame,self.stop,include_game_name=not summary)
        self.check()
        if 'metrics' in self.__dict__:self.metrics['chooser_reads']+=1
        cache[key]=[dict(row) for row in rows]
        while len(cache)>24:cache.popitem(last=False)
        return rows

    @classmethod
    def _same_cards(cls,first,second):
        return ([cls.card_key(r) for r in first]==[cls.card_key(r) for r in second]
                and all(abs(a['point'][0]-b['point'][0])<=4 and abs(a['point'][1]-b['point'][1])<=4
                        and a.get('hall')==b.get('hall') for a,b in zip(first,second)))

    def target_card(self,wanted):
        """Use one stable viewport when possible; reacquire after any scrolling."""
        if not wanted.get('name','').strip():raise ValueError('Saved account selector is empty')
        self.chooser()
        observation=self.__dict__.get('_chooser_observation')
        frame,rows=observation if observation is not None else self.stable_cards()
        matches=[r for r in rows if self.card_key(r)==self.card_key(wanted)]
        if len(matches)>1:raise ValueError('Saved account cards have duplicate names; no account was selected')
        if matches:return matches[0]
        self.chooser_top()
        previous=None
        for _ in range(16):
            _,rows=self.stable_cards()
            matches=[r for r in rows if self.card_key(r)==self.card_key(wanted)]
            if len(matches)>1:raise ValueError('Saved account cards have duplicate names; no account was selected')
            if matches:return matches[0]
            keys=[self.card_key(r) for r in rows]
            if keys==previous:break
            previous=keys;self.scroll_cards()
        raise ValueError('Saved account moved or disappeared; no account was selected')

    def stable_cards(self):
        frame = self.frame()
        first = self._read_cards(frame)
        fresh=self.frame()
        second = self._read_cards(fresh)
        if not first or frame.shape!=fresh.shape or not self._same_cards(first,second):
            raise ValueError('Saved-account cards have not settled; no account was selected')
        return fresh, second

    def scroll_cards(self, *, top=False):
        self._chooser_observation=None
        frame = self.frame()
        if not find(frame, 'switch_heading', (.71,.30,1,.48)):
            raise ValueError('Saved-account chooser closed; no scrolling input sent')
        self.check()
        h,w = frame.shape[:2]
        a,b = (.55,.90) if top else (.90,.55)
        self.input.swipe(round(w*.86),round(h*a),round(w*.86),round(h*b),duration_ms=400)
        if interrupted_sleep(.4,self.stop): self.check()

    def chooser_top(self):
        self.chooser()
        previous = None
        for _ in range(12):
            _, rows = self.stable_cards()
            keys = [self.card_key(r) for r in rows]
            if keys == previous: return
            previous = keys
            self.scroll_cards(top=True)
        raise ValueError('Too many saved IDs to verify the beginning of the account list')

    def saved_cards(self):
        """Inspect the complete chooser; never assume four visible IDs are all IDs."""
        self.chooser_top()
        all_rows = []
        previous = None
        for _ in range(16):
            _, rows = self.stable_cards()
            keys = [self.card_key(r) for r in rows]
            if keys == previous:
                if len({self.card_key(r) for r in all_rows}) != len(all_rows):
                    raise ValueError('Saved IDs have duplicate names; give them distinct Supercell ID names')
                return [{k:v for k,v in r.items() if k!='point'} for r in all_rows]
            old = [self.card_key(r) for r in all_rows]
            overlap = next((n for n in range(min(len(old),len(keys)),0,-1) if old[-n:]==keys[:n]),0)
            if all_rows and not overlap:
                raise ValueError('Saved-account list changed while scrolling; retry without changing IDs')
            all_rows.extend(rows[overlap:])
            previous = keys
            self.scroll_cards()
        raise ValueError('Saved-account list did not finish; no identity link was saved')

    def card_point(self, wanted):
        self.chooser_top()
        previous = None
        for _ in range(16):
            _, rows = self.stable_cards()
            matches = [r for r in rows if self.card_key(r)==self.card_key(wanted)]
            if len(matches)==1: return matches[0]['point']
            keys = [self.card_key(r) for r in rows]
            if keys==previous: break
            previous=keys
            self.scroll_cards()
        raise ValueError('Saved account moved or disappeared; no account was selected')


def verify_session(session, stop=lambda: False):
    """Called inside the device lease, before any automatic actions or recording."""
    expected = session.config.account_tag
    if not expected:
        # A legacy CLI cannot bypass the web app's managed-account identity gate.
        if (session.config.data_dir/'accounts/registry.json').exists():
            raise ValueError('Managed accounts must be started from the web app')
        return
    from coc_bot.accounts.handoff import VerifiedHandoff
    proof=session.__dict__.pop('_verified_handoff',None)
    if isinstance(proof,VerifiedHandoff) and proof.consume(session.config):
        if stop():raise ValueError('Account operation stopped before handoff confirmation')
        frame=session.capture.screenshot()
        if stop():raise ValueError('Account operation stopped during handoff confirmation')
        from coc_bot.vision.battle_menu import home_build_control_visible
        if not foreground(frame, session.navigator.classifier).blocked and (
                (home_build_control_visible(frame) and session.navigator.classifier._open_chat_icon_visible(frame))
                or session.navigator.classifier._clan_chat_anchor_visible(frame)):
            logger.info('Account handoff: reusing fresh same-lease identity proof after a current village check')
            return
        logger.info('Account handoff screen changed; repeating full identity verification')
    nav = AccountNavigator(session, stop)
    nav.allow_popup_restart = True
    if nav.identity()['tag'] != expected:
        raise ValueError('Loaded account differs from the selected profile. Open Accounts to finish adding or confirm the loaded account.')
    nav.button('menu_close', (.84, .02, .91, .14))
