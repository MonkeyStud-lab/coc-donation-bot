"""Normal clan requests for accounts with an unlocked Clan Castle."""
from functools import lru_cache
from pathlib import Path
import time
import cv2
from loguru import logger
from coc_bot.attack.army import check_stop
from coc_bot.attack.recovery import atomic_json
from coc_bot.accounts.store import read
from coc_bot.progression.preparation import ArmyPreparation, army_editor_close_button, army_heading_visible, _capacity_area


@lru_cache(maxsize=16)
def reference(name):
    return cv2.imread(str(Path(__file__).parents[1]/'vision/assets'/('request_'+name+'.png')))


def match(frame, name, bounds):
    from coc_bot.upgrades.vision import crop
    ref=reference(name)
    if ref is None:return None
    scale=frame.shape[1]/1853
    ref=cv2.resize(ref,None,fx=scale,fy=scale,interpolation=cv2.INTER_AREA)
    # The fill bar overlaps the right side of both troop icons. Match only
    # fixed artwork, keeping the full box for reading digits.
    full_width = ref.shape[1]
    margin = {'chat_troop': 6, 'chat_sword': 8}.get(name)
    if margin:
        ref = ref[:, :max(1, full_width - round(margin * scale))]
    region=crop(frame,bounds);rh,rw=ref.shape[:2]
    if region.shape[0]<rh or region.shape[1]<rw:return None
    _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
    if score < .97:
        # Subpixel alignment changes fine outlines even at the native resolution.
        # Keep the confidence and brightness gates on the smoothed artwork.
        sigma = max(.9, scale * 1.5)
        smooth=lambda img: cv2.GaussianBlur(img,(0,0),sigma)
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(smooth(region),smooth(ref),cv2.TM_CCOEFF_NORMED))
    if score<.97 or abs(float(region[y:y+rh,x:x+rw].mean())-float(ref.mean()))>8:return None
    return round(bounds[0]*frame.shape[1])+x,round(bounds[1]*frame.shape[0])+y,full_width,rh


def center(box):
    return box[0]+box[2]//2,box[1]+box[3]//2


def request_dialog(frame):
    if match(frame,'dialog_title',(.27,.05,.73,.16)) is None:return None
    send=match(frame,'send',(.50,.60,.73,.80))
    cancel=match(frame,'cancel',(.27,.60,.49,.80))
    return {'send':center(send),'cancel':center(cancel)} if send and cancel else None


def castle_contents(frame, stop=None):
    if not army_heading_visible(frame,stop):return None
    values=[]
    for name in ('troop','spell','siege'):
        icon=match(frame,'castle_'+name,(.02,.69,.79,.79))
        if icon is None:
            if name=='troop':return None
            continue
        x,y,w,h=icon
        # Include the entire final digit. A filled 10/10 is wider than 0/10.
        area=frame[y:y+h,x+w:x+w+round(frame.shape[1]*.057)]
        if h < 40:
            area=cv2.resize(area,None,fx=43/h,fy=43/h)
        value=_capacity_area(area,stop)
        if value is None:return None
        values.append((name,*value))
    return tuple(values)


def available_button(frame, stop=None):
    if not army_heading_visible(frame,stop):return None
    box=match(frame,'available',(.80,.73,.99,.86))
    return center(box) if box else None


def eligible(config):
    return bool(getattr(config,'account_tag',None) and
                (getattr(config,'account_town_hall',0) or 0)>=3 and not config.dry_run)


def verified_troops(first, second, stop):
    """Troop housing is independent of the spell and siege inventories."""
    a, b = castle_contents(first, stop), castle_contents(second, stop)
    if not a or a != b or b[0][0] != 'troop':
        return None
    _, used, total = b[0]
    if type(used) is not int or type(total) is not int or total <= 0 or not 0 <= used <= total:
        return None
    return b


def verify_received(session, sent_at):
    """Read the requester's castle on return. Never open a request or change its cooldown."""
    config = session.config
    path = config.data_dir/'reinforcements/state.json'
    receipt = read(path, {})
    if (not eligible(config) or receipt.get('account_tag') != config.account_tag
            or receipt.get('status') != 'sent' or receipt.get('send_started_at') != sent_at
            or type(sent_at) not in (int, float) or not 0 <= time.time() - sent_at <= 600
            or receipt.get('troop_before') != 0 or 'received_at' in receipt):
        return
    prep = ArmyPreparation(session)
    stop = session.client.stop_check
    try:
        first = prep.open(require_capacity=False)
        check_stop(stop)
        contents = verified_troops(first, session.capture.screenshot(), stop)
        if not contents or contents[0][2] != receipt.get('troop_total'):
            logger.warning('Clan Castle receipt: account={} housing unverified', config.account_tag)
            return
        _, used, total = contents[0]
        now = time.time()
        receipt.update(troop_after=used, received_at=now)
        atomic_json(path, receipt)
        logger.info('Clan Castle receipt: account={} troops={}/{} outcome={} seconds_from_send={:.2f}',
                    config.account_tag, used, total, 'full' if used == total else 'partial' if used else 'empty',
                    now - sent_at)
    finally:
        if not (stop and stop()):
            prep.close()


def request_if_empty(session, *, open_army_frame=None):
    """Check a fresh My Army view, optionally owned by army preparation."""
    config=session.config
    if not eligible(config):return False
    path=config.data_dir/'reinforcements/state.json'
    state=read(path,{})
    same = state.get('account_tag') == config.account_tag
    if same and time.time() < state.get('next_check_at', 0):
        return False
    unsettled = same and state.get('status') in ('send_pending', 'send_unconfirmed')
    started = time.monotonic()
    evidence = {}
    def record(status, delay=600):
        atomic_json(path,{'account_tag':config.account_tag,'status':status,'at':time.time(),
                          'next_check_at':time.time()+delay, **evidence})
        if status not in ('checking', 'send_pending'):
            logger.info('Clan Castle request: account={} outcome={} seconds={:.2f} troops={}/{} slice={}',
                        config.account_tag, status, time.monotonic()-started,
                        evidence.get('troop_before'), evidence.get('troop_total'), evidence.get('slice'))
    if not unsettled:
        record('checking')
    prep=ArmyPreparation(session) if open_army_frame is None else None
    stop=session.client.stop_check
    try:
        first=prep.open(require_capacity=False) if prep is not None else open_army_frame
        check_stop(stop)
        second=session.capture.screenshot()
        contents = verified_troops(first, second, stop)
        if unsettled:
            # A timer expiring is no acknowledgement. Only a same-capacity
            # receipt can resolve a lost Send response. Never replay the tap.
            received = bool(contents and contents[0][1] and contents[0][2] == state.get('troop_total'))
            if received:
                state.update(status='received', troop_after=contents[0][1], received_at=time.time())
            state['next_check_at'] = time.time() + (60 if received else 600)
            atomic_json(path, state)
            logger.info('Clan Castle outstanding send: account={} outcome={}', config.account_tag, state['status'])
            return True
        if not contents:
            record('contents_unverified');return True
        for kind, used, total in contents:
            evidence[kind + '_before'] = used
            evidence[kind + '_total'] = total
        from coc_bot.donation.castle_slice import fill_free_castle, slice_control
        control = slice_control(second)
        if (control and control == slice_control(first)
                and all(army_editor_close_button(f, stop) for f in (first, second))):
            evidence['slice'] = control.charges
        if evidence['troop_before'] != 0:
            # A normal battle can consume the castle before the next visit.
            record('not_empty', 60);return True
        if 'slice' in evidence:
            record(fill_free_castle(session, control, evidence['troop_total']), 120)
            return True
        point=available_button(second,stop)
        if point is None or available_button(first,stop) != point:
            record('empty_request_unavailable');return True
        check_stop(stop);session.input.tap(*point,jitter=0);session._sleep(.5)
        first=session.capture.screenshot();second=session.capture.screenshot()
        dialog=request_dialog(first)
        if not dialog or dialog!=request_dialog(second):
            record('request_dialog_unverified');return True
        # Intent is durable before Send. A restart cannot immediately duplicate
        # a request whose acknowledgement was lost. Native cooldown also gates it.
        evidence['send_started_at'] = time.time()
        record('send_pending',1200)
        check_stop(stop);session.input.tap(*dialog['send'],jitter=0);session._sleep(1.)
        first=session.capture.screenshot();second=session.capture.screenshot()
        if all(army_heading_visible(frame,stop) and available_button(frame,stop) is None
               for frame in (first,second)):
            record('sent',1200)
        else:record('send_unconfirmed',1200)
        return True
    finally:
        if not (stop and stop()):
            frame=session.capture.screenshot();dialog=request_dialog(frame)
            if dialog and dialog==request_dialog(session.capture.screenshot()):
                check_stop(stop);session.input.tap(*dialog['cancel'],jitter=0);session._sleep(.5)
            if prep is not None:
                prep.close()
