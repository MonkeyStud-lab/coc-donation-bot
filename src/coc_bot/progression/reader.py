"""Read all priced building rows, including New and Other upgrades."""
import re
import cv2
import numpy as np
from functools import lru_cache
from pathlib import Path
from coc_bot.upgrades.vision import UpgradeReader, compact, text, currency, resource_amount, amount, crop


def row_key(row):
    return (compact(row['name']), row.get('new'), row.get('level'), row.get('cost'), row.get('currency'))


def _new_label(image, stop):
    # Blank slots have a vertical gradient with at most one shade of horizontal
    # variation. Any visible lettering still goes through the normal OCR check.
    if not image.size or np.ptp(image, axis=1).max() <= 1:
        return False
    return compact(text(image, stop=stop)) == 'new'


def _row_title(title, stop):
    """Keep the original glyph mask for quantity checks on stacked walls."""
    hsv = cv2.cvtColor(title, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (35,80,170), (90,255,255))

    def read(value):
        mask = cv2.inRange(hsv, (0,0,value), (180,80,255)) | green
        padded = cv2.copyMakeBorder(mask, 6,6,6,6, cv2.BORDER_CONSTANT, value=0)
        return text(255-padded, stop=stop).strip(), mask

    name, letters = read(205)
    if not name:
        name = text(title, stop=stop).strip()
    if not name:
        # The shadow on Hero Hall can merge into the letters. Require both
        # brighter masks to read the same words before rescuing a blank name.
        first, _ = read(225)
        second, _ = read(235)
        if compact(first) and compact(first) == compact(second):
            name = first
    return name, letters


def _card_price(image, stop):
    """Red prices remain useful for inventory, but can never authorize spending."""
    from coc_bot.upgrades.digits import read_digits
    price = resource_amount(image, stop)
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)

    def red(saturation):
        return (cv2.inRange(hsv,(0,saturation,140),(12,255,255)) |
                cv2.inRange(hsv,(170,saturation,140),(180,255,255)))

    mask = red(90)
    if cv2.countNonZero(mask) <= 30:
        return price, False
    red_image = cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR)
    value = amount(red_image, stop)
    if value is None:
        digits = read_digits(red_image, extra_templates=red_digit_variants())
        if digits and re.fullmatch(r'\d{1,9}', digits):
            value = int(digits)
    if value is None:
        # The thicker red font can join neighboring glyphs. Only report this
        # price if OCR of the complete number agrees with the thinner mask.
        thin = cv2.cvtColor(red(135), cv2.COLOR_GRAY2BGR)
        digits = read_digits(thin, extra_templates=red_digit_variants())
        if digits and re.fullmatch(r'\d{1,9}', digits) and text(255-mask, digits=True, stop=stop) == digits:
            value = int(digits)
    return value, True


def _blue_card_label(frame, y, stop):
    # The small icon to the left and the saturated blue background confuse
    # grayscale OCR. The word "New" is printed in bright colored letters.
    h, w = frame.shape[:2]
    tag = frame[y+round(h*.028):y+round(h*.065), round(w*.791):round(w*.857)]
    bright = cv2.inRange(cv2.cvtColor(tag, cv2.COLOR_BGR2HSV), (0,0,230), (180,255,255))
    return compact(text(255-bright, stop=stop)) == 'new'


def wall_quantity(name, letters, *, extra_templates=None):
    """Read the suffix's actual glyphs; never translate an OCR '&' into 6."""
    stacked=re.fullmatch(r'(?i)\s*wall\s*[x×]\s*(\S{1,3})\s*',name)
    _,_,stats,_=cv2.connectedComponentsWithStats(letters)
    parts=sorted([(x,y,w,h) for x,y,w,h,area in stats[1:]
                  if h>=letters.shape[0]*.30 and area>=8])
    if stacked is None:
        return 1 if re.fullmatch(r'(?i)\s*wall\s*',name) and len(parts)==4 else None
    # W, a, l, l, x must all remain visible before the one-to-three digits.
    if not 6<=len(parts)<=8:return None
    tail=parts[5:]
    if any(h<max(v[3] for v in parts)*.75 for x,y,w,h in tail):return None
    x=min(v[0] for v in tail);y=min(v[1] for v in tail)
    right=max(a+c for a,b,c,d in tail);bottom=max(b+d for a,b,c,d in tail)
    from coc_bot.upgrades.digits import read_digits
    value=read_digits(cv2.cvtColor(letters[y:bottom,x:right],cv2.COLOR_GRAY2BGR),
                      extra_templates=counter_digit_variants()|red_digit_variants()|(extra_templates or {}))
    if not value or not re.fullmatch(r'\d{1,3}',value) or len(value)!=len(tail):return None
    # Conflicting valid OCR cannot authorize a quantity decrement receipt.
    if stacked[1].isdigit() and int(stacked[1])!=int(value):return None
    return int(value) if 1<=int(value)<=500 else None


def same_row_observation(first, second, shape):
    """Allow tiny scroll settling while requiring the same complete row identity."""
    if row_key(first)!=row_key(second):return False
    h,w=shape[:2]
    limits=(w*.005,h*.01,w*.005,h*.01)
    return all(abs(a-b)<=limit for a,b,limit in zip(first['box'],second['box'],limits))


def selected_title(frame, bounds, stop=None):
    image = crop(frame,bounds)
    mask = cv2.inRange(cv2.cvtColor(image,cv2.COLOR_BGR2HSV),(15,35,220),(65,200,255))
    count,labels,stats,_=cv2.connectedComponentsWithStats(mask)
    clean=np.zeros_like(mask)
    parts=[i for i in range(1,count) if stats[i,3]>image.shape[0]*.40 and stats[i,4]>15]
    typical=float(np.median([stats[i,3] for i in parts])) if parts else 0
    for i in parts:
        x,y,w,h,_=stats[i]
        clipped=x==0 or y==0 or x+w==image.shape[1] or y+h==image.shape[0]
        if clipped:
            # The inspected roof fragment is short, wide and cut by this crop.
            # A clipped character must block the title, not lose a leading digit.
            if h>=typical*.8 or w<=h*1.6:return ''
            continue
        clean[labels==i]=255
    return text(255-clean,stop=stop)


@lru_cache(maxsize=1)
def red_digit_variants():
    with np.load(Path(__file__).with_name('assets')/'red_digits.npz',allow_pickle=False) as archive:
        variants = {key:archive[key] for key in archive.files}
    # The inspected capacity font supplies the same small outlined digits at
    # multiple pixel widths. Keep the normal strict score and ambiguity margin.
    with np.load(Path(__file__).with_name('assets')/'capacity_digits.npz',allow_pickle=False) as archive:
        variants.update({key:archive[key] for key in archive.files if key.split('_')[0]!='slash'})
    return variants


@lru_cache(maxsize=1)
def counter_digit_variants():
    with np.load(Path(__file__).with_name('assets')/'counter_digits.npz',allow_pickle=False) as archive:
        return {key:archive[key] for key in archive.files}


@lru_cache(maxsize=1)
def building_level_digit_variants():
    with np.load(Path(__file__).with_name('assets')/'building_level_digits.npz',allow_pickle=False) as archive:
        return {key:archive[key] for key in archive.files}


def balance_amount(image, stop=None):
    original=amount(image,stop)
    bright=cv2.inRange(cv2.cvtColor(image,cv2.COLOR_BGR2HSV),(0,0,230),(180,75,255))
    isolated=amount(cv2.cvtColor(bright,cv2.COLOR_GRAY2BGR),stop)
    if original is not None and isolated is not None and original!=isolated:return None
    if original is not None or isolated is not None:return original if original is not None else isolated
    # Empty resource bars show scenery and colored highlights behind the value.
    # Bound the complete bright digit group before matching the ORIGINAL glyphs.
    _,_,stats,_=cv2.connectedComponentsWithStats(bright)
    boxes=[(x,y,w,h) for x,y,w,h,area in stats[1:]
           if h>=image.shape[0]*.32 and area>=5 and .10<w/h<1.3]
    if not boxes:return None
    x=min(b[0] for b in boxes);y=min(b[1] for b in boxes)
    right=max(a+c for a,b,c,d in boxes);bottom=max(b+d for a,b,c,d in boxes)
    bounded=image[y:bottom,x:right]
    value=amount(bounded,stop)
    if value is not None:return value
    # Small white counters at starter halls use the same inspected outlined
    # font as capacity/price digits. Match the complete isolated group with
    # those existing variants; keep the strict glyph score and margin.
    from coc_bot.upgrades.digits import read_digits
    digits=read_digits(bounded,extra_templates=red_digit_variants())
    if digits and re.fullmatch(r'\d{1,9}',digits):return int(digits)
    # Pale scenery behind the translucent HUD can join the numeral outlines.
    # Require two strict glyph matches at separate brightness thresholds; never
    # turn a free-form OCR guess (e.g. 87 184 -> 873184) into spendable funds.
    readings=[]
    hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    for threshold in (235,240):
        mask=cv2.inRange(hsv,(0,0,threshold),(180,75,255))
        value=read_digits(cv2.cvtColor(mask,cv2.COLOR_GRAY2BGR),extra_templates=red_digit_variants())
        if value and re.fullmatch(r'\d{1,9}',value):readings.append(int(value))
    if len(set(readings))>1:return None
    if len(readings)==2:return readings[0]
    # A separate pale patch of scenery can survive the bright mask to the left
    # of the counter. Keep the entire aligned number, including leading digits;
    # never replace this with a fixed, narrower text crop.
    anchor=max(boxes,key=lambda b:b[0]+b[2])
    height=anchor[3];baseline=anchor[1]+height
    group=[b for b in boxes if abs(b[3]-height)<=height*.15
           and abs(b[1]+b[3]-baseline)<=height*.15]
    if len(group)<2 or len(group)==len(boxes):return None
    group.sort(key=lambda b:b[0])
    x=min(b[0] for b in group);y=min(b[1] for b in group)
    right=max(a+c for a,b,c,d in group);bottom=max(b+d for a,b,c,d in group)
    if x<=1 or right>=image.shape[1]-1:return None
    if any(b[0]-a[0]-a[2]>height for a,b in zip(group,group[1:])):return None
    # Nearby or overlapping unmatched shapes might be a clipped leading digit.
    # Only an isolated patch well outside the number may be excluded.
    if any(b not in group and not (b[0]+b[2]<x-height*1.5 or b[0]>right+height*1.5)
           for b in boxes):return None
    bounded=image[y:bottom,x:right]
    first=read_digits(bounded,extra_templates=red_digit_variants())
    clean=cv2.inRange(cv2.cvtColor(bounded,cv2.COLOR_BGR2HSV),(0,0,235),(180,75,255))
    second=read_digits(cv2.cvtColor(clean,cv2.COLOR_GRAY2BGR),extra_templates=red_digit_variants())
    if (first and first==second and re.fullmatch(r'\d{2,9}',first)
        and len(first)==len(group) and int(first)<=500_000_000
        and all(v==int(first) for v in readings)):return int(first)
    return None


class ProgressionReader(UpgradeReader):
    home_building_cards = True
    row_background_fraction = .32

    def wall_digit_templates(self):
        return {}

    def research_complete_label(self, frame):
        """Read the centered notice on an already verified, empty Army Upgrades tab."""
        tile = crop(frame, (.74,.49,.995,.532))
        letters = cv2.inRange(cv2.cvtColor(tile,cv2.COLOR_BGR2HSV), (0,0,172), (180,77,255))
        return ' '.join(text(255-letters, stop=self.stop).lower().split()) == 'all upgrades complete'

    def research_locked(self, frame):
        """Recognize the actual padlock in the Research tab, not a missing list."""
        if self.menu_kind(frame) != 'buildings':return False
        image=cv2.resize(frame,(1853,1048),interpolation=cv2.INTER_AREA)
        region=cv2.cvtColor(image[945:1020,1495:1580],cv2.COLOR_BGR2GRAY)
        reference=cv2.imread(str(Path(__file__).with_name('assets')/'research_lock.png'),cv2.IMREAD_GRAYSCALE)
        if reference is None:return False
        edges=cv2.Canny(region,60,150);target=cv2.Canny(reference,60,150)
        if np.count_nonzero(edges)<50:return False
        return float(cv2.matchTemplate(edges,target,cv2.TM_CCOEFF_NORMED).max())>=.94

    def target_level(self, frame, row):
        """Read only the black numeric target-level badge, never thumbnail art."""
        h,w=frame.shape[:2]
        _,top,_,_=row['box']
        region=frame[top+round(h*.035):top+round(h*.068),round(w*.736):round(w*.757)]
        dark=cv2.inRange(cv2.cvtColor(region,cv2.COLOR_BGR2HSV),(0,0,0),(180,255,65))
        # Thumbnail shadows can join the badge through a one-pixel bridge.
        # Separate that bridge before measuring the plate; otherwise thumbnail
        # highlights can become the tallest "digit" and hide a thin leading 1.
        kernel=max(2,round(w/1853*3))
        separated=cv2.morphologyEx(dark,cv2.MORPH_OPEN,np.ones((kernel,kernel),np.uint8))
        readings=[]
        for index,mask in enumerate((dark,separated)):
            contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
            badges=[]
            for contour in contours:
                x,y,bw,bh=cv2.boundingRect(contour)
                if not h*.012<bh<h*.028 or not .7<bw/bh<1.35:continue
                if cv2.contourArea(contour)/(bw*bh)<.50:continue
                from coc_bot.upgrades.digits import glyphs,read_digits
                badge=region[y:y+bh,x:x+bw]
                if index:badge=cv2.resize(badge,None,fx=2,fy=2,interpolation=cv2.INTER_NEAREST)
                count=len(glyphs(badge))
                if count not in (1,2):continue
                label=read_digits(badge,extra_templates=building_level_digit_variants())
                if label is None:label=text(badge,digits=True,stop=self.stop)
                # OCR can silently drop a thin leading 1: 13 must not become 3.
                # Every visible digit component must be represented in the result.
                if re.fullmatch(r'\d{1,2}',label) and len(label)==count and 1<=int(label)<=30:badges.append(int(label))
            if len(badges)==1:readings.append(badges[0])
        # Small wall badges can lose their border during separation. Preserve
        # the original observation, while conflicting valid reads still block.
        return readings[0] if readings and len(set(readings))==1 else None

    def balances(self, frame):
        value = super().balances(frame)
        for resource,box in (('gold',(.525,.035,.679,.072)),('elixir',(.525,.103,.679,.14))):
            if value[resource] is None:value[resource]=balance_amount(crop(frame,box),self.stop)
        # Low halls put the gem counter in the position used by dark elixir later.
        if currency(crop(frame,(.684,.16,.719,.22))) != 'dark_elixir':
            value['dark_elixir'] = None
        return value

    def rows(self, frame, *, verified_kind=None):
        """Reuse a tab check only when it was made on this exact frame."""
        kind = self.menu_kind(frame) if verified_kind is None else verified_kind
        if kind not in ('buildings', 'research'):
            raise ValueError('The Build list is not verified')
        return self._read_rows(frame, kind)

    def _card_bands(self, frame, kind):
        h, w = frame.shape[:2]
        top, bottom = round(h*.105), round(h*.89)
        strip = frame[top:bottom, round(w*.80):round(w*.97)]
        hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (7,45,getattr(self,'row_min_value',120)), (30,190,220))
        # Long names cover most of the middle of a row. Still require a full
        # height card with intact background at both ends of the text block.
        rows = (mask.mean(axis=1)/255 > self.row_background_fraction).astype(np.uint8)
        home = self.home_building_cards and kind == 'buildings'
        if home:
            blue = cv2.inRange(hsv, (88,134,131), (106,255,255)).mean(axis=1)/255 > .45
            rows[blue] = 1
        rows = cv2.morphologyEx(rows[:,None], cv2.MORPH_CLOSE,
                               np.ones((getattr(self,'row_close_pixels',5),1),np.uint8))[:,0]
        start = None
        for y, value in enumerate(np.append(rows, 0)):
            if value and start is None:
                start = y
            if value or start is None:
                continue
            a, b = top+start, top+y; start = None
            if b-a < h*.060 or a <= top or b >= bottom:
                continue
            is_blue = home and blue[a-top:b-top].mean() > .7
            yield a, b, is_blue, home and h*.09 <= b-a <= h*.105

    def _read_rows(self, frame, kind):
        h, w = frame.shape[:2]
        found = []
        for a, b, is_blue, tall in self._card_bands(frame, kind):
            # Tall Town Hall cards center both lines and extend their thumbnail
            # into the normal title crop. Keep the actual box for revalidation.
            line = a + ((b-a-round(h*.065))//2 if tall else 0)
            title = frame[line+3:min(b,line+round(h*.035)),
                          round(w*(.797 if tall else .775)):round(w*(.92 if is_blue else .925))]
            name, letters = _row_title(title, self.stop)
            quantity=wall_quantity(name,letters,extra_templates=self.wall_digit_templates())
            if quantity is not None and re.match(r'(?i)^\s*wall\s*[x×]',name):name='Wall'
            name = re.sub(r'(?i)\s+[x×]\s*\d+(?:\s+[\W\d_]+)?\s*$','',name).strip(' _=|.;—')
            name = {'clancastile':'Clan Castle','cannnon':'Cannon'}.get(compact(name),name)
            detail = frame[line+round(h*.035):min(b, line+round(h*.060)), round(w*.775):round(w*.85)]
            price_image = frame[line+round(h*.026):min(b,line+round(h*.065)), round(w*.85):round(w*.980)]
            price, red = _card_price(price_image, self.stop)
            resource_icon = frame[line+round(h*.028):min(b,line+round(h*.066)), round(w*.978):round(w*.996)]
            resource = currency(resource_icon)
            gem = cv2.inRange(cv2.cvtColor(resource_icon,cv2.COLOR_BGR2HSV),(35,70,130),(90,255,255))
            if gem.mean()/255 > .13:
                resource = 'gems'
            new = _blue_card_label(frame, line, self.stop) if is_blue else _new_label(detail, self.stop)
            if (is_blue and not new) or (tall and compact(name) != 'townhall'):
                # A shape alone cannot identify a new placement or a Hall.
                name, price, resource = '', None, None
            elif is_blue and price is None and resource is None:
                tile = frame[line+round(h*.026):b, round(w*.934):round(w*.996)]
                white = cv2.inRange(cv2.cvtColor(tile,cv2.COLOR_BGR2HSV),(0,0,205),(180,80,255))
                if compact(text(255-white, stop=self.stop)) == 'free':
                    price, resource = 0, 'free'
            if compact(name)=='boat' and price is None and resource is None:
                from coc_bot.builder_base.vision import BuilderReader
                if BuilderReader(self.stop).find(frame,'setup_boat_free',(.93,a/h,.99,b/h),threshold=.94):
                    price,resource=0,'free'
            # Thumbnail levels are too small to authorize progression. Read the
            # full confirmation title instead of treating artwork as a number.
            level = None
            found.append({'name':name.strip(), 'cost':price, 'currency':resource, 'new':new,
                          'level':level, 'state':'upgrade', 'point':(round(w*.86), (a+b)//2), 'box':(round(w*.733),a,round(w*.267),b-a)})
            if red:found[-1]['red']=True
            if compact(name)=='wall':found[-1]['quantity']=quantity
            if not tall and compact(name) in ('townhall','clancastle','wall'):
                found[-1]['target_level']=self.target_level(frame,found[-1])
        return found

    def filters_open(self, frame):
        return (compact(self.label(frame,(.348,.14,.49,.184)))=='resource'
                and compact(self.label(frame,(.348,.30,.43,.34)))=='type'
                and compact(self.label(frame,(.348,.553,.47,.60)))=='sorting')

    def selected_filter(self, frame):
        if not self.filters_open(frame):
            raise ValueError('Build filter controls could not be verified')
        for x,y in ((.418,.24),(.561,.24),(.704,.24),(.418,.397),(.561,.397),
                    (.418,.495),(.561,.495),(.704,.495)):
            image = crop(frame,(x-.062,y-.033,x+.062,y+.033))
            yellow = cv2.inRange(cv2.cvtColor(image,cv2.COLOR_BGR2HSV),(15,110,210),(36,255,255))
            if yellow.mean()/255 > .40:
                return round(x*frame.shape[1]),round(y*frame.shape[0])
        return None

    def unfiltered_top(self, frame):
        return any(label=='suggestedupgrades' for label,_,_ in self._headings(frame))
