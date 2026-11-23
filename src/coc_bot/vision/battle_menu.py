"""Readable anchors for multiplayer selection, army confirmation and battle."""
from functools import lru_cache
import cv2
import re
from coc_bot.vision.ocr import read_short_label


def _white_label(frame, bounds, stop_check=None):
    h, w = frame.shape[:2]
    left, top, right, bottom = bounds
    crop = frame[int(h*top):int(h*bottom), int(w*left):int(w*right)]
    if not crop.size:
        return ""
    white = cv2.inRange(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV),
                        (0, 0, 160), (180, 70, 255))
    return read_short_label(white, stop_check=stop_check) or ""


def army_confirmation_button(frame, *, stop_check=None):
    """Authorize Attack only with the army-page headers and green Attack CTA."""
    h, w = frame.shape[:2]
    button = frame[int(h*.85):int(h*.94), int(w*.78):int(w*.98)]
    if not button.size:
        return None
    green = cv2.inRange(cv2.cvtColor(button, cv2.COLOR_BGR2HSV),
                        (30, 70, 100), (90, 255, 255))
    if float(green.mean())/255 < .25:
        return None
    regular = ("myarmy" in _white_label(frame, (.13,.075,.29,.13), stop_check)
               and "cookbook" in _white_label(frame, (.71,.075,.87,.13), stop_check))
    starter = (not regular and "myarmy" in _white_label(frame, (.40,.075,.61,.13), stop_check)
               and "reinforcements" in _white_label(frame, (.31,.712,.51,.76), stop_check))
    if not (regular or starter):
        return None
    if "attack" not in _white_label(frame, (.84,.86,.96,.92), stop_check):
        return None
    return int(w*.884), int(h*.890)


def battlefield_ready(frame, *, stop_check=None):
    """Require readable scout controls, rather than scenery/card colors.

    The opponent must show End Battle/Surrender and either Next, the battle
    countdown label, or Overall Damage. The latter remains fixed during combat.
    Unknown/OCR failures never authorize taps.
    """
    end = _white_label(frame, (.015,.715,.13,.775), stop_check)
    # The game's heavy font commonly reads the final lowercase l as i.
    if not (any(word in end for word in ("endbattle", "endbattie")) or
            re.search(r'surre{1,2}nder', end)):
        return False
    next_label = _white_label(frame, (.89,.66,.985,.715), stop_check)
    if "next" in next_label:
        return True
    timer = _white_label(frame, (.43,.01,.57,.05), stop_check)
    if re.search(r'battb?le(?:starts|e(?:n|fi)ds)i+n', timer):
        return True
    # Defender labels can sit beside the countdown and contaminate the wider
    # crop after scouting ends. The shorter active-battle title fits this crop.
    timer = _white_label(frame, (.45,.02,.55,.047), stop_check)
    if re.search(r'battb?lee(?:n|fi)dsi+n', timer):
        return True
    return bool(re.search(r'[oq]veralldamage',
                         _white_label(frame, (.83,.695,.985,.73), stop_check)))


def active_battle_ready(frame, *, stop_check=None, timer_confirmed=False):
    """Two independent active-battle labels when a unit tooltip covers Surrender.

    Used only after the executor has already established the battlefield. A
    timer-shaped patch or a portrait alone never authorizes a map input.
    """
    # A previously verified battle can supply an unchanged, bright timer
    # heading. The independent damage label still needs fresh recognition.
    if not timer_confirmed:
        timer = _white_label(frame, (.45,.02,.55,.047), stop_check)
        # The outlined second t can be read as b; n can split as fi.
        if not re.search(r'ba(?:ttb?|tb)lee(?:n|fi)dsi+n', timer):
            return False
    damage = _white_label(frame, (.83,.695,.985,.73), stop_check)
    # The outlined O sometimes reads as q against green scenery. The entire
    # damage label and independent timer are still required.
    return bool(re.search(r'[oq]veralldamage', damage))


@lru_cache(maxsize=1)
def _delivery_lettering():
    from coc_bot.vision.notices import _reference
    reference = _reference('snack_delivered')
    if reference is not None:
        return cv2.inRange(reference, (0,0,0), (75,75,75))
    return None


def _delivered_above_button(frame, x, y, bw, bh):
    # The delivery sentence stays above Continue across reward themes. Match
    # its dark letter outlines independently of the artwork behind the text.
    glyphs = _delivery_lettering()
    if glyphs is None:
        return False
    region = frame[max(0,y-round(bh*1.3)):y, max(0,x-bw):x+2*bw]
    if not region.size:
        return False
    outlines = cv2.inRange(region,(0,0,0),(75,75,75))
    outlines = cv2.GaussianBlur(outlines,(3,3),.7)
    # The template was captured with a 304-pixel-wide native Continue button.
    for adjustment in (1, 1.005, .995, 1.01, .99):
        scale = bw/304 * adjustment
        template = cv2.resize(glyphs,None,fx=scale,fy=scale)
        if any(a>b for a,b in zip(template.shape,outlines.shape)):
            continue
        template = cv2.GaussianBlur(template,(3,3),.7)
        if cv2.matchTemplate(outlines,template,cv2.TM_CCOEFF_NORMED).max() >= .80:
            return True
    return False


def reward_continue_button(frame, *, stop_check=None):
    """Find Continue on a known resource reveal or a verified item delivery."""
    h, w = frame.shape[:2]
    # The full-screen reward hall is warm brown on both sides. A resource
    # heading over the home village or a shop card is not a reward reveal.
    reward_hall = True
    for left, right in ((.02, .22), (.78, .98)):
        side = frame[int(h*.20):int(h*.80), int(w*left):int(w*right)]
        if not side.size:
            return None
        warm = cv2.inRange(cv2.cvtColor(side, cv2.COLOR_BGR2HSV),
                           (5, 65, 25), (35, 255, 255))
        if float(warm.mean())/255 < .55:
            reward_hall = False
            break
    # A storage-overflow notice shifts Continue upwards. Locate the actual
    # button before reading its label or deciding where to tap.
    left, top = int(w*.39), int(h*.78)
    region = frame[top:int(h*.98), left:int(w*.62)]
    if not region.size:
        return None
    green = cv2.inRange(cv2.cvtColor(region, cv2.COLOR_BGR2HSV),
                        (30, 70, 100), (90, 255, 255))
    contours, _ = cv2.findContours(green, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    buttons = []
    for contour in contours:
        x, y, bw, bh = cv2.boundingRect(contour)
        if (w*.11 < bw < w*.18 and h*.06 < bh < h*.11
                and cv2.contourArea(contour) > bw*bh*.7):
            buttons.append((left+x, top+y, bw, bh))
    if len(buttons) != 1:
        return None
    x, y, bw, bh = buttons[0]
    title = _white_label(frame, (.40,.27,.62,.32), stop_check) if reward_hall else ""
    resources = {"capitalgold", "gold", "elixir", "darkelixir", "raidmedals",
                 "gems", "buildergold", "builderelixir"}
    # Bold lettering can turn Dark Elixir into 'ddrkelixir'. Allow one
    # substituted letter in long titles, still requiring backdrop + Continue.
    readable = title in resources or any(
        len(title) == len(name) and len(name) >= 5
        and sum(a != b for a, b in zip(title, name)) <= 1
        for name in resources
    )
    if not readable and not _delivered_above_button(frame,x,y,bw,bh):
        return None
    label = ((x+bw*.10)/w, (y+bh*.18)/h, (x+bw*.90)/w, (y+bh*.77)/h)
    if _white_label(frame, label, stop_check) != "continue":
        return None
    return x+bw//2, y+bh//2


def home_build_control_visible(frame):
    """The village Build control is absent from defense/live replay screens."""
    h,w=frame.shape[:2]
    button=frame[int(h*.80):int(h*.99),int(w*.88):int(w*.99)]
    if not button.size:
        return False
    hsv=cv2.cvtColor(button,cv2.COLOR_BGR2HSV)
    gold=cv2.inRange(hsv,(5,85,90),(35,255,255))
    if float(gold.mean())/255 < .25:
        return False
    label=frame[int(h*.93):int(h*.985),int(w*.88):int(w*.99)]
    white=cv2.inRange(cv2.cvtColor(label,cv2.COLOR_BGR2HSV),(0,0,160),(180,60,255))
    return 'build' in (read_short_label(white) or '')


def direct_match_button(frame, *, stop_check=None):
    """Return the verified left Find a Match CTA, never the ranked action.

    Both the Multiplayer tab and the CTA text must agree. Color only limits OCR
    work; it never authorizes matchmaking on its own. Coordinates scale with
    the frame and are derived from the visible button, not old calibration.
    """
    h, w = frame.shape[:2]
    x0, y0 = int(w*.035), int(h*.675)
    # Starter accounts use a wider left card. Keep the full Find a Match text
    # inside this crop while excluding the separate ranked card to its right.
    crop = frame[y0:int(h*.86), x0:int(w*.41)]
    if not crop.size:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (5, 85, 100), (35, 255, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        x, y, width, height = cv2.boundingRect(contour)
        if not (width > w*.16 and height > h*.07 and 2 < width/height < 5):
            continue
        # The compact drawer starts the title farther left than the wide one.
        if "multiplayer" not in _white_label(frame, (.050,.055,.205,.104), stop_check):
            return None
        label = crop[y+int(height*.12):y+int(height*.55), x:x+width]
        # The gold fill is bright enough to defeat the old white-on-green OCR
        # preprocessing. Isolate low-saturation white lettering first.
        white = cv2.inRange(cv2.cvtColor(label, cv2.COLOR_BGR2HSV), (0, 0, 190), (180, 60, 255))
        text = read_short_label(white, stop_check=stop_check) or ""
        if "findamatch" in text or "findmatch" in text:
            return x0+x+width//2, y0+y+height//2
    return None
