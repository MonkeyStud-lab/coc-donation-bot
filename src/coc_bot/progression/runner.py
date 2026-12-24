"""Complete-list progression using the existing upgrade transaction checks."""
import time
import hashlib
import json
import cv2
from coc_bot.upgrades.runner import UpgradeRunner, write_json
from coc_bot.upgrades.vision import Candidate, compact
from coc_bot.upgrades.policy import BUILDINGS, PROTECTED, reason
from coc_bot.upgrades.scroll import menu_list_unchanged
from coc_bot.progression.policy import EXTRA_BUILDINGS, HEROES, priority, town_hall_blockers
from coc_bot.progression.reader import ProgressionReader, row_key, same_row_observation


class ResearchUnavailable(ValueError):
    pass


class ProgressionRunner(UpgradeRunner):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.reader = ProgressionReader(self.stop)
        self.inventory = None

    def open_menu(self, kind):
        if kind != 'research':return super().open_menu(kind)
        frame=self.capture.screenshot()
        if self.stopped():return None
        if self.reader.menu_kind(frame) == 'research':return super().open_menu(kind)
        frame=super().open_menu('buildings')
        if frame is None or self.stopped():return None
        if self.reader.research_locked(frame):
            second=self.capture.screenshot()
            if self.stopped():return None
            if self.reader.research_locked(second):
                raise ResearchUnavailable('Laboratory is locked; checking buildings and farming instead')
            raise ValueError('Laboratory availability changed; no research input sent')
        return super().open_menu(kind)

    def clear_filters(self, frame):
        opened = self.reader.filters_open(frame)
        if not opened and self.reader.unfiltered_top(frame):
            return frame
        h,w = frame.shape[:2]
        if not opened:
            self.input.tap(round(w*.758),round(h*.032),jitter=0)
            if self.wait(): return None
        for _ in range(9):
            frame = self.capture.screenshot()
            if self.stopped(): return None
            point = self.reader.selected_filter(frame)
            if point is None:
                self.input.tap(round(w*.27),round(h*.60),jitter=0)
                if self.wait(): return None
                frame = self.capture.screenshot()
                if not self.reader.unfiltered_top(frame):
                    raise ValueError('The unfiltered building list could not be verified')
                return frame
            self.input.tap(*point,jitter=0)
            if self.wait(): return None
        raise ValueError('Build filters did not clear')

    def _home_research_start(self, frame):
        """Army Upgrades can show no suggestions. Never open building filters here."""
        from coc_bot.runtime.verification import save_frame

        if self.reader.menu_kind(frame) != 'research':
            raise ValueError('Laboratory tab changed before inventory')
        if self.reader.unfiltered_top(frame):
            return frame
        # A freshly opened research list can still be settling. Recheck the
        # title and slot on a new frame before classifying an empty list.
        if self.wait(.4):
            return None
        fresh = self.capture.screenshot()
        if self.stopped():
            return None
        if self.reader.menu_kind(fresh) != 'research':
            raise ValueError('Laboratory tab changed during inventory')
        if self.reader.unfiltered_top(fresh):
            return fresh
        empty = all(self.reader.availability(view, 'research') == (1,1)
                    and not self.reader.rows(view, verified_kind='research') for view in (frame, fresh))
        if empty and all(self.reader.research_complete_label(view) for view in (frame, fresh)):
            raise ResearchUnavailable('Laboratory reports all upgrades complete at the current level')
        save_frame(self.config, 'research-without-suggestions', fresh)
        if empty:
            raise ResearchUnavailable('No research rows visible on two Laboratory checks; retrying next visit')
        raise ValueError('Laboratory list heading is unverified; no research selected')

    def scan(self, frame, kind='buildings'):
        if kind == 'research' and self.home_research:
            frame = self._home_research_start(frame)
        else:
            frame = self.clear_filters(frame)
        if frame is None or self.stopped(): raise ValueError('Stopped')
        # Check the tab at acquisition. Each swipe below verifies its new
        # screenshot before it becomes the next page, including the last one.
        if self.reader.menu_kind(frame) != kind:
            raise ValueError('Building list changed during inventory')
        inventory = {'rows':[], 'complete':False, 'unfiltered':True, 'unknown':False,
                     'busy':None, 'balances':self.reader.balances(frame), 'hall':None,'hall_verified':False}
        availability = self.reader.availability(frame, kind)
        if availability:
            inventory['busy'] = availability[0] != availability[1]
        seen = set()
        directory=getattr(self,'inventory_directory','progression')
        evidence = self.config.data_dir/directory/'screens'
        evidence.mkdir(parents=True,exist_ok=True)
        end_confirmed=False
        for page in range(20):
            if self.stopped(): raise ValueError('Stopped')
            # Fixed names retain at most twenty current pages per tab.
            cv2.imwrite(str(evidence/(kind+'-'+str(page)+'.png')),frame)
            for row in self.reader.rows(frame, verified_kind=kind):
                if (compact(row['name'])==getattr(self,'hall_identity','townhall')
                    and type(row.get('target_level')) is int and 3<=row['target_level']<=19):
                    second=self.capture.screenshot()
                    if self.stopped():raise ValueError('Stopped')
                    matching=next((r for r in self.reader.rows(second) if same_row_observation(row,r,second.shape)
                                   and r.get('target_level')==row['target_level']),None)
                    if matching:
                        inventory['hall']=row['target_level']-1;inventory['hall_verified']=True
                key = row_key(row)
                if key not in seen:
                    inventory['rows'].append(row); seen.add(key)
                if row['currency'] not in ('gems','free') and (not row['name'] or not row['cost'] or not row['currency']):
                    inventory['unknown'] = True
            if end_confirmed:
                inventory['complete']=True
                break
            h,w = frame.shape[:2]
            self.input.swipe(round(w*.87),round(h*.82),round(w*.87),round(h*.40),duration_ms=350)
            if self.wait(): raise ValueError('Stopped')
            after = self.capture.screenshot()
            if self.reader.menu_kind(after)!=kind:raise ValueError('Building list changed during inventory')
            if menu_list_unchanged(frame,after):
                # A different, short swipe rules out repeated rows lining up
                # after a full-page scroll. Only two stationary gestures may
                # certify completeness for construction/Town Hall decisions.
                self.input.swipe(round(w*.87),round(h*.78),round(w*.87),round(h*.643),duration_ms=180)
                if self.wait():raise ValueError('Stopped')
                confirmed=self.capture.screenshot()
                if self.stopped():raise ValueError('Stopped')
                if self.reader.menu_kind(confirmed)!=kind:raise ValueError('Building list changed during end verification')
                if menu_list_unchanged(after,confirmed):
                    # Read the final settled rows before certifying the full
                    # inventory; a newly exposed bottom row cannot be omitted.
                    frame=confirmed;end_confirmed=True
                    continue
                after=confirmed
            frame = after
        self.inventory = inventory
        write_json(self.config.data_dir/(directory+'/'+kind+'-inventory.json'), inventory | {'at':time.time()})
        if (kind == 'buildings' and getattr(self,'hall_identity','townhall') == 'townhall'
            and inventory['complete'] and inventory['hall_verified']):
            from coc_bot.accounts.hall import observe_hall
            observe_hall(self.config, inventory['hall'])
        return inventory

    def eligibility(self, kind, candidate, balances, availability):
        name = compact(candidate.name)
        if kind != 'buildings':
            return super().eligibility(kind, candidate, balances, availability)
        if name in {compact(n) for n in self.config.upgrade_excluded_names.split(',') if n.strip()}:
            return 'Excluded in upgrade settings'
        if name == 'townhall':
            blockers = town_hall_blockers(self.inventory or {})
            if blockers: return '; '.join(blockers)
        elif name in HEROES:
            return 'Heroes are not building progression'
        elif name not in BUILDINGS | EXTRA_BUILDINGS:
            return 'Building identity is not supported'
        # Shared resource/reserve/slot checks still apply to newly supported buildings.
        checked = candidate if name not in PROTECTED | EXTRA_BUILDINGS else Candidate(
            'Army Camp',candidate.cost,candidate.currency,candidate.point)
        return reason(self.config,'buildings',checked,balances,availability)

    def filter_resource(self, frame, resource):
        if resource not in ('gold','elixir'):
            raise ValueError('New construction requires a gold or elixir filter')
        frame=self.clear_filters(frame)
        if frame is None:return None
        h,w=frame.shape[:2]
        self.input.tap(round(w*.758),round(h*.032),jitter=0)
        if self.wait():return None
        opened=self.capture.screenshot()
        if not self.reader.filters_open(opened) or self.reader.selected_filter(opened) is not None:
            raise ValueError('Construction resource filter could not be established')
        x=.418 if resource=='gold' else .561
        point=(round(w*x),round(h*.24))
        self.input.tap(*point,jitter=0)
        if self.wait():return None
        chosen=self.reader.selected_filter(self.capture.screenshot())
        if chosen is None or max(abs(a-b) for a,b in zip(chosen,point))>5:
            raise ValueError('Construction resource filter did not select the intended currency')
        settled=self.reader.selected_filter(self.capture.screenshot())
        if settled!=chosen or self.stopped():
            raise ValueError('Construction resource filter changed before returning to the list')
        self.input.tap(round(w*.27),round(h*.60),jitter=0)
        if self.wait():return None
        frame=self.capture.screenshot()
        # The current UI does not always print "Filtered". Two settled native
        # checkbox observations prove the currency selection; find_row still
        # requires the exact fresh building/name/price/currency before any preview.
        if self.reader.menu_kind(frame)!='buildings':
            raise ValueError('Filtered building list was not verified')
        return frame

    def find_row(self, wanted, kind='buildings'):
        # Reopen to reset scrolling; only an identical fresh row can be selected.
        frame = self.capture.screenshot()
        if self.reader.menu_kind(frame):
            self.input.tap(round(frame.shape[1]*.984),round(frame.shape[0]*.032),jitter=0)
            if self.wait(): return None
        frame = self.open_menu(kind)
        if frame is None: return None
        if kind == 'buildings':
            self._building_selection_start = frame
        if wanted.get('new'):
            # Remove gem-only purchases from the list before selecting any
            # new-building row, including if recommendations reorder.
            frame=self.filter_resource(frame,wanted['currency'])
            if frame is None:return None
        for _ in range(20):
            if self.stopped(): return None
            matches = [r for r in self.reader.rows(frame) if not r.get('red') and row_key(r) == row_key(wanted)]
            if matches: return matches[0], frame
            previous=frame;h,w=frame.shape[:2]
            self.input.swipe(round(w*.87),round(h*.82),round(w*.87),round(h*.40),duration_ms=350)
            if self.wait(): return None
            frame=self.capture.screenshot()
            if self.reader.menu_kind(frame)!=kind:return None
            if menu_list_unchanged(previous,frame):return None
        return None

    def inspect(self, kind, frame):
        if kind not in ('buildings','research') or not getattr(self,'target',None):
            return super().inspect(kind,frame)
        rows = self.reader.rows(frame)
        balances = self.reader.balances(frame)
        available = self.reader.availability(frame,kind)
        choices = []
        for row in rows:
            if row.get('red') or row_key(row) != row_key(self.target):
                continue
            candidate = Candidate(row['name'],row['cost'],row['currency'],row['point'])
            choices.append(candidate.public() | {'skip':self.eligibility(kind,candidate,balances,available)})
        return {'kind':kind,'availability':available,'balances':balances,
                'recommendations':choices,'section_complete':True}

    def run(self, kind, *, execute=False, expected=None):
        result=self._run_once(kind,execute=execute,expected=expected)
        target=getattr(self,'target',None)
        if (execute and kind=='buildings' and isinstance(target,dict)
            and result.get('status') in ('blocked','changed','no_room') and not self.stopped()
            and not self.state().get('pending')):
            # A failed unpaid preview must not idle every other builder forever.
            # Keep the row in the full inventory so it still blocks Town Hall.
            from coc_bot.accounts.store import read,write
            path=self.path.with_name('candidate-retries.json')
            retries=read(path,{})
            retries[self.retry_key(target)]={'retry_at':time.time()+300,'reason':result.get('message')}
            if target.get('new'):
                retries['construction']={'retry_at':time.time()+300,'reason':result.get('message')}
            write(path,retries)
            return result|{'retry_other_candidates':True}
        return result

    @staticmethod
    def retry_key(row):
        return hashlib.sha256(json.dumps(row_key(row)).encode()).hexdigest()

    def _run_once(self, kind, *, execute=False, expected=None):
        self.target = None
        self._building_selection_start = None
        if kind not in ('buildings','research'):
            return super().run(kind,execute=execute,expected=expected)
        state = self.state()
        if 'held_payment' in state:
            if not execute:
                return self.reconcile_held(state)
            return {'status':'needs_review','message':'Home upgrades are held for review of an earlier payment'}
        if state.get('pending'):
            if not isinstance(state['pending'],dict):
                return {'status':'needs_review','message':'Previous upgrade journal is malformed'}
            if state['pending'].get('kind')=='wall':
                from coc_bot.progression.walls import WallUpgrade
                receipt=state['pending']
                if any(type(receipt.get(k)) is not int for k in ('remaining_before','target_level','balance_before','cost')):
                    return {'status':'needs_review','message':'Wall receipt lacks an independent before observation'}
                try:return WallUpgrade(self).recover(state)
                finally:
                    if not self.stopped():self.close()
            if state['pending'].get('kind') in ('construction','obstacle'):
                return {'status':'needs_review','message':'Interrupted progression spending needs verification before any new payment'}
            # Reconciliation must not fall through to the legacy Suggested
            # selection and bypass the full new-building/Town Hall inventory.
            recovery=state['pending'].get('kind')
            if recovery not in ('buildings','research','pets'):
                return {'status':'needs_review','message':'Previous upgrade category is unknown'}
            try:
                frame=self.open_menu(recovery)
                if frame is None:return {'status':'stopped'}
                if not self._verify_pending(state,recovery,frame) and not self._completed_research(state,frame):
                    return {'status':'needs_review','message':'Previous upgrade outcome is uncertain; no retry will be sent'}
                return {'status':'recovered','message':'Previous upgrade confirmed; the next check will rescan progression priorities'}
            finally:
                if not self.stopped():self.close()
        try:
            previous = self.capture.screenshot()
            from coc_bot.progression.construction import controls
            placement=controls(previous)
            if placement and not self.stopped():
                # A stopped pre-purchase preview may survive the last run.
                # Cancel it; never confirm an old, unjournaled placement.
                self.input.tap(*placement['cancel'],jitter=0)
                if self.wait():return {'status':'stopped'}
                previous=self.capture.screenshot()
            if self.reader.filters_open(previous):
                previous = self.clear_filters(previous)
            if previous is not None and self.reader.menu_kind(previous):
                self.input.tap(round(previous.shape[1]*.984),round(previous.shape[0]*.032),jitter=0)
                if self.wait():return {'status':'stopped'}
            frame = self.open_menu(kind)
            if frame is None:return {'status':'stopped'}
            availability=self.reader.availability(frame,kind)
            reserve=self.config.upgrade_builders_reserved if kind=='buildings' else 0
            if availability is not None and availability[0]<=reserve:
                return {'status':'busy','availability':availability,
                        'message':'No available builders' if kind=='buildings' else 'Laboratory is already busy'}
            inventory = self.scan(frame,kind)
            if not inventory['complete']:
                return {'status':'blocked','availability':availability,
                        'message':'Complete building inventory could not be read; no progression spending'}
            ordinary = [r for r in inventory['rows'] if r['name'] and r['currency'] != 'gems'
                        and compact(r['name']) not in HEROES]
            if kind=='buildings' and inventory['unknown']:
                unreadable=[r for r in inventory['rows'] if r['currency'] not in ('gems','free')
                            and (not r['name'] or not r['cost'] or not r['currency'])]
                # An unreadable price on a named existing building cannot be
                # spent, but need not idle every other builder. Unknown names
                # or new construction still block priority selection. The
                # inventory's unknown flag continues to block Town Hall.
                if not unreadable or any(not r['name'] or r['new'] for r in unreadable):
                    return {'status':'blocked','availability':availability,
                            'message':'Construction priorities are unreadable; no progression spending'}
            if kind == 'research':
                from coc_bot.progression.army import research_priority
                units = {'electrodragon':'electro_dragon','wallbreaker':'wall_breaker',
                         'barbarian':'barbarian','archer':'archer','giant':'giant','wizard':'wizard',
                         'dragon':'dragon','balloon':'balloon','rage':'rage','healingspell':'healing',
                         'healing':'healing','lightning':'lightning','freeze':'freeze','poison':'poison'}
                try:
                    used=json.loads((self.config.data_dir/'progression/army.json').read_text())['troops']
                    if not isinstance(used,dict):used={}
                except (OSError,ValueError,KeyError,TypeError):used={}
                # Farming units get priority, but finishing them must not leave
                # the Laboratory idle while other verified research remains.
                candidates = sorted(ordinary,
                                    key=lambda r:(units.get(compact(r['name'])) not in used,
                                                  compact(r['name']) not in units,
                                                  research_priority(units[compact(r['name'])])
                                                  if compact(r['name']) in units else 999))
            else:
                # The lab unlocks the next troop levels. It is the one existing
                # building allowed ahead of still-unbuilt structures; all other
                # existing upgrades retain construction-first ordering.
                candidates = sorted(ordinary,key=priority)
            free = self.reader.availability(self.capture.screenshot(),kind)
            from coc_bot.accounts.store import read
            retries=read(self.path.with_name('candidate-retries.json'),{}) if kind=='buildings' else {}
            choices = []
            for row in candidates:
                if time.time()<retries.get(self.retry_key(row),{}).get('retry_at',0):continue
                if row.get('new') and time.time()<retries.get('construction',{}).get('retry_at',0):continue
                if row.get('red') or not row['cost'] or row['currency'] not in ('gold','elixir','dark_elixir'):
                    continue
                candidate = Candidate(row['name'],row['cost'],row['currency'],row['point'])
                if not self.eligibility(kind,candidate,inventory['balances'],free):choices.append(row)
            if not choices:
                new = kind == 'buildings' and any(
                    r['new'] and r['cost'] and compact(r['name']) in BUILDINGS | EXTRA_BUILDINGS
                    for r in ordinary)
                return {'status':'waiting','message':'Build new structures first; waiting for resources or builders' if new
                        else 'No eligible research; waiting for resources or a free Laboratory' if kind=='research'
                        else 'No eligible building; Town Hall remains gated by the full inventory',
                        'availability':free,'town_hall_blockers':town_hall_blockers(inventory) if kind=='buildings' else []}
            self.target = choices[0]
            token = hashlib.sha256(json.dumps([kind,compact(self.target['name']),self.target['cost'],
                                              self.target['currency']]).encode()).hexdigest()
            if expected is not None and expected != token:
                return {'status':'changed','message':'Progression priority changed; check again before starting'}
            if not execute:
                return {'kind':kind,'status':'ready','selected':self.target,'inventory':inventory,'token':token,
                        'availability':free,'balances':inventory['balances'],
                        'recommendations':[r|{'skip':None} for r in choices],
                        'town_hall_blockers':town_hall_blockers(inventory)}
            if self.target['new']:
                from coc_bot.progression.construction import Construction
                return Construction(self).start(self.target,inventory)
            if compact(self.target['name']) == 'wall':
                from coc_bot.progression.walls import WallUpgrade
                return WallUpgrade(self).run(self.target)
            if self.find_row(self.target,kind) is None:
                return {'status':'changed','message':'The selected upgrade is no longer visible'}
            return super().run(kind,execute=True,expected=expected)
        except ResearchUnavailable as exc:
            return {'status':'waiting','message':str(exc)}
        except ValueError as exc:
            return {'status':'stopped' if self.stopped() else 'blocked','message':str(exc)}
        finally:
            if not self.stopped():self.close()
