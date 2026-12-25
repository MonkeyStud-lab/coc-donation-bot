"""Bounded upgrade operation, sharing the bot's single device owner and Stop."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import re
import tempfile

from loguru import logger
from coc_bot.stop import interrupted_sleep
from coc_bot.upgrades.holds import for_review, payment_held
from coc_bot.upgrades.policy import reason
from coc_bot.upgrades.timers import detail_estimates, menu_status
from coc_bot.upgrades.vision import UpgradeReader, compact


def write_json(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temporary=tempfile.mkstemp(dir=path.parent,suffix='.tmp')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(value,stream,indent=2)
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class UpgradeReturnUnverified(ValueError):
    """The upgrade menu closed without a verified return to the village."""


class UpgradeRunner:
    home_research = True
    def __init__(self, config, capture, input_ctrl, navigator, stop=None):
        self.config,self.capture,self.input,self.nav=config,capture,input_ctrl,navigator
        self.stop=stop
        self.reader=UpgradeReader(stop)
        self._building_selection_start = None
        self.path=config.data_dir/'upgrades/state.json'

    def stopped(self):
        return bool(self.stop and self.stop())

    def eligibility(self, kind, candidate, balances, availability):
        return reason(self.config, kind, candidate, balances, availability)

    def payment_receipt(self,kind,candidate,confirmation,report,frame):
        if kind == 'research':
            title = confirmation.get('level_text', '')
            match = re.search(r'\blevel\s+(\d{1,2})\s*\??\s*$', title, re.I)
            if match and 2 <= int(match[1]) <= 30:
                return {'level_before': int(match[1])-1, 'target_level': int(match[1])}
        return {}

    def _research_level(self, frame, name):
        from coc_bot.progression.reader import ProgressionReader
        reader = ProgressionReader(self.stop)
        if reader.menu_kind(frame) != 'research':
            return None
        rows = [row for row in reader.rows(frame) if compact(row['name']) == compact(name)]
        return reader.target_level(frame, rows[0]) if len(rows) == 1 else None

    def _completed_research(self, state, frame):
        p = state.get('pending') or {}
        level = p.get('target_level')
        badge = p.get('row_badge_before')
        if (not self.home_research or p.get('kind') != 'research' or not p.get('name')
                or type(level) is not int or not 2 <= level <= 30 or type(badge) is not int
                or badge not in (level-1, level)):
            return False
        from coc_bot.upgrades.scroll import menu_list_unchanged
        for page in range(5):
            if (self.stopped() or self.reader.menu_kind(frame) != 'research'
                    or self.reader.availability(frame, 'research') != (1, 1)):
                return False
            visible = self._research_level(frame, p['name'])
            if visible is not None:
                if visible != badge + 1 or self.wait():
                    return False
                fresh = self.capture.screenshot()
                if (self.stopped() or self.reader.menu_kind(fresh) != 'research'
                        or self.reader.availability(fresh, 'research') != (1, 1)
                        or self._research_level(fresh, p['name']) != visible):
                    return False
                state['last_completed'] = state.pop('pending') | {
                    'phase': 'confirmed', 'verified_by': 'research_level', 'level_after': level,
                    'row_badge_after': visible}
                write_json(self.path, state)
                return True
            if page == 4 or self.stopped():
                break
            h, w = frame.shape[:2]
            self.input.swipe(round(w*.87), round(h*.82), round(w*.87), round(h*.34), duration_ms=300)
            if self.wait():
                break
            previous, frame = frame, self.capture.screenshot()
            if menu_list_unchanged(previous, frame):
                break
        return False

    def wait(self, seconds=.6):
        return interrupted_sleep(seconds,self.stop)

    def state(self):
        if not self.path.exists(): return {}
        try:
            value=json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(value,dict): raise ValueError()
            return value
        except (ValueError,OSError):
            # Never silently lose a possible in-flight spending operation.
            return {'pending':{'phase':'unknown','error':'Upgrade journal is unreadable'}}

    def close(self):
        if self.stopped(): return
        # Only verified menu/detail controls are tapped; never press Android BACK.
        for _ in range(3):
            frame=self.capture.screenshot()
            if self.stopped(): return
            if self.reader.menu_kind(frame):
                self.input.tap(round(frame.shape[1]*.984),round(frame.shape[0]*.032),jitter=0)
                if self.wait(): return
            else:
                point=self.reader.detail_close(frame)
                if point is None or self.state().get('pending'):break
                if self.stopped():return
                self.input.tap(*point,jitter=0)
                if self.wait():return
        if not self.nav.ensure_clan_chat() and not self.stopped():
            raise UpgradeReturnUnverified('Home navigation was not verified after closing upgrades')

    def open_menu(self, kind):
        frame=self.capture.screenshot()
        current=self.reader.menu_kind(frame)
        close=self.reader.detail_close(frame) if current is None else None
        if close is not None:
            if self.stopped(): return None
            self.input.tap(*close,jitter=0)
            if self.wait(): return None
            frame=self.capture.screenshot()
            current=self.reader.menu_kind(frame)
        if current is None:
            if not self.nav.ensure_clan_chat():
                raise ValueError('Could not establish home village and clan chat')
            frame=self.capture.screenshot()
            if self.stopped(): return None
            donating = getattr(self.config, 'donation_enabled', True)
            if donating and not self.nav.classifier._clan_chat_anchor_visible(frame):
                raise ValueError('Clan-chat anchor is missing; upgrade navigation blocked')
            if donating:
                self.nav.close_clan_chat(frame)
            if self.wait(): return None
            frame=self.capture.screenshot()
            from coc_bot.vision.battle_menu import home_build_control_visible
            if not home_build_control_visible(frame):
                raise ValueError('Home Build control is not verified')
            if self.stopped(): return None
            self.input.tap(round(frame.shape[1]*.931),round(frame.shape[0]*.896),jitter=0)
            if self.wait(): return None
            frame=self.capture.screenshot()
            current=self.reader.menu_kind(frame)
            if current is None:
                raise ValueError('Build menu did not open; no upgrades attempted')
        if current != kind:
            if self.stopped(): return None
            self.input.tap(round(frame.shape[1]*{'buildings':.761,'research':.829,'pets':.967}[kind]),
                           round(frame.shape[0]*.932),jitter=0)
            if self.wait(): return None
            frame=self.capture.screenshot()
        if self.reader.menu_kind(frame) != kind:
            raise ValueError('Wrong Build tab; upgrade blocked')
        return frame

    def inspect(self, kind, frame):
        availability=self.reader.availability(frame,kind)
        if kind == 'pets' and availability != (1, 1):
            return {'kind':kind, 'availability':availability, 'recommendations':[],
                    'section_complete':True, 'balances':{}}
        balances=self.reader.balances(frame)
        rows,end=(self.reader.pet_candidates(frame) if kind=='pets' else self.reader.candidates(frame))
        choices=[candidate.public()|{'skip':self.eligibility(kind,candidate,balances,availability)}
                 for candidate in rows]
        if kind=='pets': choices.sort(key=lambda c:c.get('assigned') is not False)
        return {'kind':kind,'availability':availability,'balances':balances,
                'recommendations':choices,'section_complete':end}

    def _slot_status(self, frame, availability, kind):
        result = {'availability': availability}
        if self.home_research:
            result.update(menu_status(frame, availability, kind, self.stop))
        return result

    def _active_names(self, frame, kind):
        if kind == 'pets' or (kind == 'research' and self.home_research):
            return self.reader.active_names(frame, kind=kind)
        return self.reader.active_names(frame)

    def _pending_running(self, pending, kind, frame):
        if pending.get('kind') != kind: return False
        active=self._active_names(frame, kind)
        available=self.reader.availability(frame,kind)
        # Research and pets each own one slot. Duplicate building names are ambiguous:
        # require a decrease from the saved availability as well as the active name.
        busy=available is not None and available[0] < pending.get('free_before',0)
        count=sum(name==compact(pending.get('name','')) for name in active)
        new_timer=count>pending.get('active_before',0)
        return new_timer and busy

    def _verify_pending(self, state, kind, frame):
        pending=state.get('pending')
        if not pending: return True
        if self._pending_running(pending, kind, frame):
            pending['phase']='confirmed'
            state['last_completed']=pending
            state.pop('pending',None)
            write_json(self.path,state)
            logger.info('Upgrade confirmed running: {}',pending['name'])
            return True
        return False

    def _reopen_buildings(self, frame):
        """Reset the scroll position so the active timers are visible."""
        if self.stopped() or self.reader.menu_kind(frame) != 'buildings':
            return None
        self.input.tap(round(frame.shape[1]*.984), round(frame.shape[0]*.032), jitter=0)
        if self.wait():
            return None
        try:
            return self.open_menu('buildings')
        except ValueError as exc:
            logger.warning('Could not reopen Buildings to verify upgrade: {}', exc)
            return None

    def _confirm_building_debit(self, state, frame, before):
        """Only the live payment attempt can use the immediate balance and worker deltas."""
        receipt = state['pending']
        currency = receipt['currency']
        cost = receipt['cost']
        balance = before['balances'].get(currency)
        free, total = before['availability']
        if (not self.home_research or currency not in ('gold', 'elixir', 'dark_elixir')
                or type(cost) is not int or cost <= 0 or type(balance) is not int or balance < cost or free < 1):
            return False
        for observation in range(2):
            if (self.stopped() or self.reader.menu_kind(frame) != 'buildings'
                    or self.reader.availability(frame, 'buildings') != (free - 1, total)
                    or self.reader.balances(frame).get(currency) != balance - cost):
                return False
            if observation == 0:
                if self.wait():
                    return False
                frame = self.capture.screenshot()
        state['last_completed'] = state.pop('pending') | {
            'phase': 'confirmed', 'verified_by': 'builder_and_exact_debit',
            'balance_before': balance, 'balance_after': balance-cost, 'free_after': free-1}
        write_json(self.path, state)
        return True

    def _check_hold(self, state, kind, execute):
        if not payment_held(state, kind):
            return None
        if not execute:
            return self.reconcile_held(state, kind=kind)
        return {'status':'needs_review','message':f'An earlier {kind} payment is held for review'}

    def reconcile_held(self, state, *, kind=None, key='held_payment'):
        """Inspect the original purchase once. Keep the durable hold until proof."""
        blocked = {'status': 'needs_review', 'message': 'Home upgrade payment remains held'}
        if kind is None and isinstance(state.get(key), dict):
            kind = state[key].get('kind')
        if kind not in ('buildings', 'research', 'pets'):
            return blocked
        if key == 'pending':
            # Legacy parked receipts can still be stored as the pending intent.
            if payment_held(state, kind) or not isinstance(state.get('pending'), dict):
                return blocked
            review = state | {'pending':state['pending'].copy()}
        else:
            review = for_review(state, kind)
        receipt = review and review.get('pending')
        if (not isinstance(receipt, dict) or self.stopped() or getattr(self.config, 'dry_run', False)
                or receipt.get('kind') != kind
                or not receipt.get('name') or type(receipt.get('free_before')) is not int
                or type(receipt.get('active_before')) is not int):
            return blocked
        # Both proof routines write only on confirmation. Never put this
        # temporary pending key on disk or enter a purchase routine.
        try:
            try:
                frame = self.open_menu(kind)
            except ValueError as exc:
                logger.info('Held upgrade menu could not be read: {}', exc)
                return blocked
            if frame is None or self.stopped():
                return {'status': 'stopped'}
            if self.reader.menu_kind(frame) != kind:
                return blocked
            if self._pending_running(receipt, kind, frame):
                if self.wait():return {'status':'stopped'}
                fresh = self.capture.screenshot()
                if (not self.stopped() and self.reader.menu_kind(fresh) == kind
                        and self._verify_pending(review, kind, fresh)):
                    return {'status': 'recovered', 'message': 'Held upgrade timer verified twice'}
            elif self._completed_research(review, frame):
                return {'status': 'recovered', 'message': 'Held upgrade verified from the village'}
            return blocked
        finally:
            if not self.stopped():
                self.close()

    def run(self, kind, *, execute=False, expected=None):
        if kind not in ('buildings','research','pets'): raise ValueError('Unknown upgrade category')
        if self.stopped(): return {'status':'stopped'}
        state=self.state()
        if held := self._check_hold(state, kind, execute):
            return held
        if (type(self) is UpgradeRunner and kind=='buildings' and not state.get('pending')
            and getattr(self.config,'upgrade_lab_priority',False)):
            frame=self.open_menu(kind)
            if frame is None:return {'status':'stopped'}
            available=self.reader.availability(frame,kind)
            if available and available[0]>self.config.upgrade_builders_reserved:
                from coc_bot.progression.runner import ProgressionRunner
                runner=ProgressionRunner(self.config,self.capture,self.input,self.nav,self.stop)
                preview=runner.run(kind,execute=False)
                if preview.get('status')=='ready' and compact(preview['selected']['name'])=='laboratory':
                    return runner.run(kind,execute=True,expected=expected) if execute else preview
                if self.stopped():return {'status':'stopped'}
        recovery_kind=kind
        if 'pending' in state:
            pending=state['pending']
            if not isinstance(pending,dict) or pending.get('kind') not in ('buildings','research','pets'):
                return {'status':'needs_review','message':'Previous upgrade category is unknown; manual review is required',
                        'pending':pending}
            recovery_kind=pending['kind']
        report={'kind':kind,'status':'skipped'}
        detail_open=False
        try:
            # Reconcile on the pending operation's tab before considering any
            # new spending, even if that category's automation is now disabled.
            try:
                frame=self.open_menu(recovery_kind)
            except ValueError as exc:
                # An unavailable pet tab must not win every paced checkpoint.
                # Never defer an outstanding receipt or a failed Home return.
                if kind != 'pets' or state.get('pending') or isinstance(exc, UpgradeReturnUnverified):
                    raise
                return {'kind':kind, 'status':'blocked', 'message':str(exc)}
            if frame is None: return {'status':'stopped'}
            if not self._verify_pending(state,recovery_kind,frame):
                if self._completed_research(state, frame):
                    return {'status':'recovered','message':'Research level increase verified'}
                return {'status':'needs_review','message':'Previous upgrade outcome is uncertain; no retry will be sent',
                        'pending':state.get('pending')}
            if recovery_kind != kind:
                if self.stopped(): return {'status':'stopped'}
                frame=self.open_menu(kind)
                if frame is None: return {'status':'stopped'}
            building_top = self._building_selection_start
            if building_top is None:
                building_top = frame
            report=self.inspect(kind,frame)
            if kind == 'pets' and report.get('availability') == (0, 1):
                return report | self._slot_status(frame, report['availability'], kind) | {
                    'status':'busy', 'message':'Pet House is already busy'}
            if kind == 'pets' and report.get('availability') != (1, 1):
                return report | {'status':'blocked', 'message':'Pet upgrade slot could not be verified'}
            # Bounded list exploration. Only a verified Suggested section qualifies.
            from coc_bot.upgrades.scroll import menu_list_unchanged
            seen=set();all_choices=[];at_end=False
            for page in range(5):
                for item in report['recommendations']:
                    identity=(compact(item['name']),item['cost'],item['currency'])
                    if identity not in seen:
                        seen.add(identity);all_choices.append(item)
                eligible=next((item for item in report['recommendations'] if not item['skip']),None)
                if eligible or report['section_complete'] or at_end: break
                # No builders/research slot: never scroll the whole menu needlessly.
                a=report['availability']
                if a is None or a[0] <= (self.config.upgrade_builders_reserved if kind=='buildings' else 0): break
                if self.stopped(): return {'status':'stopped'}
                previous=frame;h,w=frame.shape[:2]
                self.input.swipe(round(w*.87),round(h*.82),round(w*.87),round(h*.34),duration_ms=300)
                if self.wait(): return {'status':'stopped'}
                frame=self.capture.screenshot()
                if self.reader.menu_kind(frame)!=kind: raise ValueError('Build menu changed while scrolling')
                at_end=menu_list_unchanged(previous,frame)
                report=self.inspect(kind,frame)
            report['recommendations']=all_choices
            report['selected']=eligible
            report['status']='ready' if eligible else 'nothing_eligible'
            if eligible is None:
                label='pet' if kind=='pets' else 'Suggested'
                report['message']=f'No eligible {label} upgrade; reserves, availability and exclusions were applied'
                return report | self._slot_status(building_top, report.get('availability'), kind)
            identity=[kind,compact(eligible['name']),eligible['cost'],eligible['currency']]
            if kind=='pets': identity.append(eligible.get('assigned'))
            fingerprint=hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            report['token']=fingerprint
            if not execute: return report
            if expected is not None and expected != fingerprint:
                return report|{'status':'changed','message':'Recommendation changed; check the new preview before starting'}
            # Re-read balances and availability on a separate fresh frame immediately
            # before selecting the card. A mismatch cannot authorize spending.
            fresh=self.capture.screenshot()
            if self.reader.menu_kind(fresh)!=kind: raise ValueError('Build menu changed before selection')
            second=self.inspect(kind,fresh)
            stable=next((item for item in second['recommendations'] if compact(item['name'])==compact(eligible['name'])
                         and item['cost']==eligible['cost'] and item['currency']==eligible['currency']
                         and (kind!='pets' or item.get('assigned')==eligible.get('assigned')) and not item['skip']),None)
            if stable is None or second['balances']!=report['balances'] or second['availability']!=report['availability']:
                return report|{'status':'changed','message':'Availability, price or resources changed; nothing was spent'}
            if self.stopped(): return {'status':'stopped'}
            from coc_bot.upgrades.vision import Candidate
            candidate=Candidate(eligible['name'],eligible['cost'],eligible['currency'],tuple(stable['point']),stable.get('assigned'))
            active = self._active_names(building_top if kind == 'buildings' else fresh, kind)
            active_before=sum(name==compact(candidate.name) for name in active)
            self.input.tap(*candidate.point,jitter=0)
            detail_open=True
            if self.wait(): return {'status':'stopped'}
            frame=self.capture.screenshot()
            confirmation=self.reader.confirmation(frame,candidate)
            if not confirmation:
                # One overwritten image makes a changed confirmation inspectable
                # without accumulating another screenshot collection.
                import cv2
                import numpy as np
                if isinstance(frame,np.ndarray):
                    try:
                        self.path.parent.mkdir(parents=True,exist_ok=True)
                        cv2.imwrite(str(self.path.with_name('last-blocked-confirmation.png')),frame)
                    except OSError:
                        pass
                return report|{'status':'blocked','message':'Upgrade confirmation name, price or resource could not be verified'}
            # A second independent screenshot must agree on the spending target.
            check=self.reader.confirmation(self.capture.screenshot(),candidate)
            if check != confirmation:
                return report|{'status':'blocked','message':'Confirmation changed; nothing was spent'}
            pending={'kind':kind,'name':candidate.name,'cost':candidate.cost,'currency':candidate.currency,
                     'free_before':report['availability'][0],'phase':'confirming',
                     'active_before':active_before,
                     'at':datetime.now(timezone.utc).isoformat()}
            pending.update(self.payment_receipt(kind,candidate,confirmation,report,frame))
            if self.home_research and 'level_before' in pending:
                before = self._research_level(fresh, candidate.name)
                if before in (pending['level_before'], pending['target_level']):
                    pending['row_badge_before'] = before
            state['pending']=pending
            write_json(self.path,state) # durable intent BEFORE the spending tap
            if self.stopped():
                state.pop('pending');write_json(self.path,state)
                return {'status':'stopped'}
            logger.info('Starting recommended {} upgrade: {} for {} {}',kind,candidate.name,candidate.cost,candidate.currency)
            self.input.tap(*confirmation['point'],jitter=0)
            if self.wait(1.0): return {'status':'needs_review','pending':pending}
            frame=self.capture.screenshot()
            target_level = pending.get('target_level')
            response = self.reader.purchase_response(frame, kind, candidate, self.nav.classifier,
                                                     target_level=target_level)
            saw_response = response is not None
            saw_shortfall = response is not None and response[0] == 'shortfall'
            for _ in range(3):
                if self.wait(.7):
                    return {'status':'needs_review','pending':pending}
                frame = self.capture.screenshot()
                current = self.reader.purchase_response(frame, kind, candidate, self.nav.classifier,
                                                        target_level=target_level)
                if current is not None:
                    saw_response = True
                    saw_shortfall |= current[0] == 'shortfall'
                    if current == response and (not saw_shortfall or current[0] == 'shortfall'):
                        break
                response = current
            else:
                if saw_response:
                    return report|{'status':'needs_review','message':'Post-purchase screen changed before settlement'}
            if response is not None:
                outcome, close = response
                rejected = outcome == 'shortfall'
                receipt = state.pop('pending') | {
                    'phase': 'rejected' if rejected else 'confirmed',
                    'verified_by': {'shortfall':'resource_shortfall_popup','running':'running_detail',
                                    'menu':'purchase_closed_to_menu','home':'purchase_closed_to_home'}[outcome]}
                state['last_rejected' if rejected else 'last_completed'] = receipt
                write_json(self.path, state)
                detail_open = False
                if close and not self.stopped():
                    self.input.tap(*close, jitter=0)
                    self.wait()
                if rejected:
                    return report|{'status':'blocked','message':'Game declined the upgrade: insufficient resources'}
                slots = {'availability': None}
                if outcome == 'menu':
                    slots = self._slot_status(frame, self.reader.availability(frame, kind), kind)
                elif outcome == 'running' and self.home_research and kind in ('research', 'pets'):
                    ends = detail_estimates(frame)
                    slots['estimated_ends'] = ends
                    slots['upgrades'] = [{'name':candidate.name, 'estimated_end':ends[0] if ends else None}]
                return report|{'status':'started','started_name':candidate.name,
                               'message':f'{candidate.name} purchase accepted ({outcome})',
                               **slots}
            if (self.reader.running_detail(frame, candidate, target_level=target_level) or
                    kind=='pets' and self.reader.detail_close(frame) is not None):
                # Starting research leaves a details dialog open. Only close its
                # verified X; Finish Now buttons must never receive another tap.
                # Pet animation can keep the original Upgrade heading visible
                # briefly after payment. Closing its verified X is safe; only
                # the menu's active timer and busy slot can confirm success.
                point = self.reader.detail_close(frame)
                if not point or self.stopped(): return {'status':'needs_review','pending':pending}
                self.input.tap(*point, jitter=0)
                if self.wait(): return {'status':'needs_review','pending':pending}
                frame=self.capture.screenshot()
            if self.home_research and kind == 'research' and self.reader.menu_kind(frame) != kind:
                from coc_bot.runtime.verification import save_frame
                from coc_bot.vision.battle_menu import home_build_control_visible
                save_frame(self.config, 'research-after-payment', frame)
                for _ in range(3):
                    if self.wait(1):
                        break
                    frame = self.capture.screenshot()
                    if self.reader.menu_kind(frame) == kind:
                        break
                    if self.reader.running_detail(frame, candidate, target_level=target_level):
                        point = self.reader.detail_close(frame)
                        if point and not self.stopped():
                            self.input.tap(*point, jitter=0)
                        continue
                    if home_build_control_visible(frame) and self.nav.classifier._open_chat_icon_visible(frame):
                        try:
                            reopened = self.open_menu(kind)
                        except ValueError:
                            break
                        if reopened is not None:
                            frame = reopened
                        break
            if self.reader.menu_kind(frame) != kind:
                # Do not confirm another popup, spend gems or consume a magic item.
                pending['phase']='uncertain';write_json(self.path,state)
                return report|{'status':'needs_review','message':'Upgrade tap sent; result is unverified. Automatic retries blocked'}
            detail_open=False
            for attempt in range(3):
                if (self._verify_pending(state,kind,frame) or
                        kind == 'buildings' and self._confirm_building_debit(state, frame, second)):
                    return report|{'status':'started','started_name':candidate.name,
                                   'message':f'{candidate.name} upgrade is running',
                                   **self._slot_status(frame, self.reader.availability(frame,kind), kind)}
                if self.wait(1.0): break
                if kind == 'buildings' and attempt == 0:
                    frame = self._reopen_buildings(frame)
                    if frame is None:
                        break
                else:
                    frame=self.capture.screenshot()
            from coc_bot.runtime.verification import save_frame
            save_frame(self.config, 'upgrade-timer-unverified', frame)
            return report|{'status':'needs_review','message':'Could not confirm the upgrade timer; no retry will be sent'}
        finally:
            if not self.stopped():
                if detail_open:
                    # Close only a still-verified upgrade details dialog, never an
                    # unknown gem/shortfall dialog. Home recovery must not guess.
                    frame=self.capture.screenshot()
                    close=self.reader.detail_close(frame)
                    if close is not None:
                        self.input.tap(*close,jitter=0)
                        self.wait()
                        detail_open=False
                if not detail_open:
                    self.close()
