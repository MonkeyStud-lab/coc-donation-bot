"""Bounded resource-only obstacle removal, with separate seasonal consent."""
import time
import re
import uuid
import cv2
import numpy as np
from pathlib import Path
from functools import lru_cache
from coc_bot.upgrades.vision import crop,text,currency,resource_amount
from coc_bot.upgrades.runner import write_json
from coc_bot.upgrades.holds import payment_held
from coc_bot.vision.battle_menu import home_build_control_visible
from coc_bot.vision.popups import fresh_pair
from coc_bot.progression.reader import selected_title, balance_amount, counter_digit_variants
from coc_bot.progression.obstacle_vision import ORDINARY, action_point, permitted_name


@lru_cache(maxsize=1)
def removal_digit_variants():
    with np.load(Path(__file__).with_name('assets')/'removal_digits.npz',allow_pickle=False) as archive:
        return {key:archive[key] for key in archive.files}


def obstacle(frame, stop=None, *, allow_seasonal=False, target=None, builder=None):
    """Read only the tile bearing Remove. The shovel can shift it away from center."""
    if not (builder.home(frame) if builder is not None else home_build_control_visible(frame)):
        return None
    h,w=frame.shape[:2]
    point=action_point(frame)
    if point is None:
        # Keep the original centered OCR path for a blocked construction.
        # A routine visit always needs the exact native word as well as the title.
        if target is not None or builder is not None:return None
        if text(crop(frame,(.455,.809,.55,.855)),stop=stop).strip().lower()!='remove':return None
        point=(round(w*.5),round(h*.831))
    x,y=point
    if abs(y/h-.831)>.008:return None
    name=selected_title(frame,(.32,.64,.68,.697),stop)
    if not permitted_name(name, allow_seasonal):return None
    if target is not None:
        village = 'builder_' if builder is not None else 'home_'
        if not target.key.startswith(village) or not target.accepts(name,allow_seasonal):return None
    def tile(left,top,right,bottom):
        return frame[y+round(top*h/1048):y+round(bottom*h/1048),
                     x+round(left*w/1853):x+round(right*w/1853)]
    price_image=tile(-73,-122,73,-84)
    red=cv2.cvtColor(price_image,cv2.COLOR_BGR2HSV)
    if np.count_nonzero(((red[:,:,0]<10)|(red[:,:,0]>170)) &
                        (red[:,:,1]>125) & (red[:,:,2]>150))>5:return None
    price=resource_amount(price_image,stop)
    # The beige removal tile can merge into the white digit mask. Isolate
    # neutral lettering and use inspected price-font variants, retaining the
    # strict glyph score/margin. Conflicting readings never authorize payment.
    white=cv2.inRange(cv2.cvtColor(price_image,cv2.COLOR_BGR2HSV),(0,0,235),(180,30,255))
    from coc_bot.upgrades.digits import read_digits
    alternate=read_digits(cv2.cvtColor(white,cv2.COLOR_GRAY2BGR),extra_templates=removal_digit_variants())
    alternate=int(alternate) if alternate and re.fullmatch(r'\d{1,5}',alternate) else None
    if price is not None and alternate is not None and price!=alternate:return None
    if price is None:price=alternate
    icon=tile(-30,-81,30,-29)
    if cv2.inRange(cv2.cvtColor(icon,cv2.COLOR_BGR2HSV),(35,100,150),(90,255,255)).mean()/255>.06:
        return None
    resource=currency(icon)
    limit=80_000 if builder is not None else 50_000
    if type(price) is not int or not 0<price<=limit or resource not in ('gold','elixir'):return None
    return {'name':name,'cost':price,'currency':resource,
            'point':(x,y-round(48*h/1048))}


@lru_cache(maxsize=2)
def _builder_face(name):
    return cv2.imread(str(Path(__file__).with_name('assets')/(name+'.png')))


def home_builder_visible(frame):
    """Home-only HUD identity, independent of builder count or reservations."""
    image=cv2.resize(frame,(1853,1048));region=image[720:842,1550:1845]
    for name in ('home_builder','home_builder_low'):
        reference=_builder_face(name)
        if reference is None:continue
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,reference,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+reference.shape[0],x:x+reference.shape[1]]
        if score>=.96 and observed.mean()>=reference.mean()*.85:return True
    return False


def free_builders(frame, stop=None):
    image=cv2.resize(frame,(1853,1048));region=image[720:842,1550:1845]
    from coc_bot.upgrades.digits import read_digits
    readings=set()
    for name in ('home_builder','home_builder_low'):
        reference=_builder_face(name)
        if reference is None:continue
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,reference,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+reference.shape[0],x:x+reference.shape[1]]
        if score<.96 or observed.mean()<reference.mean()*.85:continue
        cx=1550+x+reference.shape[1]//2;top=720+y;bottom=top+reference.shape[0]
        digits=(image[bottom+1:bottom+39,cx-38:cx+39] if name=='home_builder' else
                image[top+3:top+44,cx+20:cx+120])
        value=read_digits(digits,fraction=True,extra_templates=counter_digit_variants())
        if value is None:
            # The inspected low-hall slash is wider than the older font's.
            # Require all three visible components and its actual diagonal;
            # match both numeric glyphs separately rather than dropping one.
            white=cv2.inRange(cv2.cvtColor(digits,cv2.COLOR_BGR2HSV),(0,0,200),(180,70,255))
            _,_,stats,_=cv2.connectedComponentsWithStats(white)
            parts=sorted([(a,b,w,h) for a,b,w,h,area in stats[1:]
                          if h>=digits.shape[0]*.45 and area>=8])
            if len(parts)==3:
                a,b,w,h=parts[1];yy,xx=np.nonzero(white[b:b+h,a:a+w])
                diagonal=(len(xx)>2 and np.std(xx)>0 and np.std(yy)>0 and np.corrcoef(xx,yy)[0,1]<-.80)
                if diagonal:
                    values=[read_digits(cv2.cvtColor(white[b:b+h,a:a+w],cv2.COLOR_GRAY2BGR),
                                        extra_templates=counter_digit_variants()) for a,b,w,h in (parts[0],parts[2])]
                    if all(v and re.fullmatch(r'\d',v) for v in values):value='/'.join(values)
        if value is None:continue
        match=re.fullmatch(r'(\d)/(\d)',value)
        if not match:continue
        free,total=map(int,match.groups())
        if 0<=free<=total<=6 and total:readings.add((free,total))
    return next(iter(readings)) if len(readings)==1 else None


def home_gems(frame,stop=None):
    """Locate the green gem icon; Dark Elixir occupies the third row later on."""
    locations=[]
    for icon,value in (((.962,.16,.996,.222),(.86,.174,.958,.208)),
                       ((.962,.23,.996,.292),(.86,.244,.958,.278))):
        region=crop(frame,icon)
        if not region.size:continue
        green=cv2.inRange(cv2.cvtColor(region,cv2.COLOR_BGR2HSV),(35,90,180),(90,255,255))
        if green.mean()/255>.23:locations.append(value)
    return balance_amount(crop(frame,locations[0]),stop) if len(locations)==1 else None


def candidates(frame):
    h,w=frame.shape[:2];hsv=cv2.cvtColor(frame,cv2.COLOR_BGR2HSV)
    mask=cv2.inRange(hsv,(30,80,25),(95,255,125))
    mask|=cv2.inRange(hsv,(0,0,70),(180,45,200))
    mask|=cv2.inRange(hsv,(0,100,40),(30,255,140))
    region=mask[round(h*.24):round(h*.72),round(w*.23):round(w*.77)]
    contours,_=cv2.findContours(region,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    points=[]
    for contour in contours:
        x,y,bw,bh=cv2.boundingRect(contour)
        if not 12<bw<w*.055 or not 12<bh<h*.08 or cv2.contourArea(contour)<80:continue
        points.append((round(w*.23)+x+bw//2,round(h*.24)+y+bh//2))
    return sorted(points,key=lambda p:(p[0]-w*.5)**2+(p[1]-h*.55)**2)[:10]


class SpaceMaker:
    def __init__(self,runner):self.r=runner

    def selected(self, *, target=None, builder=None, guard=None, can_pay=None):
        """Remove one selected obstacle only after two matching observations."""
        r=self.r
        if not r.config.progression_clear_obstacles:return {'status':'disabled'}
        if builder is not None and target is None:return {'status':'blocked'}
        seasonal=getattr(r.config,'progression_clear_seasonal_obstacles',False)
        def offer(frame):
            return obstacle(frame,r.stop,allow_seasonal=seasonal,target=target,builder=builder)
        frame=r.capture.screenshot()
        if guard and not guard(frame):return {'status':'changed','message':'Village selection changed'}
        first=offer(frame)
        if first is None:return {'status':'not_obstacle'}
        fresh=r.capture.screenshot()
        if target is not None and not fresh_pair(r.capture, frame, fresh):
            return {'status':'changed','message':'Two native obstacle observations are required'}
        if guard and not guard(fresh):return {'status':'changed','message':'Village selection changed'}
        second=offer(fresh)
        if first!=second:return {'status':'changed','message':'Obstacle selection changed before payment'}
        resource=first['currency']
        prefix='builder_base_' if builder is not None else 'upgrade_'
        reserve=getattr(r.config,prefix+resource+'_reserve')
        def balances(image):
            if builder is not None:
                from coc_bot.builder_base.resources import ResourceReader
                values=ResourceReader(builder).balances(image)
                return values.get(resource),values.get('gems')
            box={'gold':(.82,.035,.958,.072),'elixir':(.82,.103,.958,.14)}[resource]
            return balance_amount(crop(image,box),r.stop),home_gems(image,r.stop)
        before,gems=balances(fresh)
        if (type(before) is not int or type(gems) is not int or gems<0 or before-first['cost']<max(0,reserve)
                or target is not None and balances(frame)!=(before,gems)):
            return {'status':'waiting','message':'Resource/gem balance or removal budget is unverified'}
        if target is not None:
            # The balance pass can take several seconds. Re-read the button just
            # before payment. Background animation shows through the translucent tile.
            last=r.capture.screenshot()
            if (not fresh_pair(r.capture,fresh,last) or not guard or not guard(last)
                    or offer(last)!=first or not can_pay or not can_pay()):
                return {'status':'changed','message':'Removal is no longer available'}
        state=r.state()
        if 'pending' in state or payment_held(state, 'obstacle'):
            return {'status':'needs_review','message':'Previous builder spending is unresolved'}
        if r.stopped() or getattr(r.config,'dry_run',False):return {'status':'stopped'}
        intent=first|{'kind':'obstacle','phase':'confirming','at':time.time(),
                      'operation':uuid.uuid4().hex, 'point':list(first['point']),
                      'account':getattr(r.config,'account_tag',None),
                      'village':'builder' if builder is not None else 'home',
                      'balance_before':before,'gems_before':gems}
        state['pending']=intent
        write_json(r.path,state)
        if r.stopped():return {'status':'needs_review'}
        r.input.tap(*first['point'],jitter=0)
        # Re-read animating balances, never repeat the tap. Require two stable
        # debit observations for routine maintenance in either village.
        agreed=0
        previous=None
        for attempt in range(5 if target is not None else 1):
            if r.wait(.5 if attempt else 1):return {'status':'needs_review'}
            after_frame=r.capture.screenshot()
            if guard and not guard(after_frame):break
            after,after_gems=balances(after_frame)
            if type(after_gems) is int and after_gems<gems:break
            if (after==before-first['cost'] and type(after_gems) is int and after_gems>=gems
                    and (action_point(after_frame) is None if target is not None else offer(after_frame) is None)):
                if agreed and not fresh_pair(r.capture,previous,after_frame):
                    break
                agreed+=1
                previous=after_frame
                if agreed==(2 if target is not None else 1):break
            else:agreed=0
        state=r.state()
        if agreed!=(2 if target is not None else 1) or state.get('pending')!=intent:
            return {'status':'needs_review','message':'Obstacle removal receipt is uncertain; repeating payment is blocked'}
        # Preserve last_completed for the building/research history on Accounts.
        key='last_obstacle' if target is not None else 'last_completed'
        state[key]=state.pop('pending')|{'phase':'confirmed','gems_after':after_gems,'balance_after':after}
        write_json(r.path,state)
        return {'status':'making_room','name':first['name'],'currency':first['currency'],'spent':first['cost'],
                'message':'Clearing '+first['name']+'; wait for removal to finish before placing buildings'}

    def run(self):
        r=self.r
        if not r.config.progression_clear_obstacles:
            return {'status':'no_room','message':'Placement needs room; ordinary-obstacle clearing is disabled'}
        frame=r.capture.screenshot()
        if not home_build_control_visible(frame):return {'status':'blocked','message':'Home was not verified for making room'}
        for point in candidates(frame):
            if r.stopped():return {'status':'stopped'}
            if not home_build_control_visible(r.capture.screenshot()):
                return {'status':'blocked','message':'A menu covered the village during obstacle search'}
            r.input.tap(*point,jitter=0)
            if r.wait(.3):return {'status':'stopped'}
            result=self.selected()
            if result['status']!='not_obstacle':return result
        if not r.stopped():
            # A guessed map tap can select another building or open a popup.
            # Leave navigation to the runner's verified menu/chat cleanup.
            from coc_bot.runtime.verification import save_frame
            save_frame(r.config,'construction-no-room',r.capture.screenshot())
        return {'status':'no_room','message':'No verified ordinary obstacle could safely create room; placement remains paused'}
