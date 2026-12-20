"""Known non-purchase notices, independent of scenery and account identity."""
from functools import lru_cache
from pathlib import Path
import cv2
import numpy as np
import hashlib
from coc_bot.vision.auxiliary import bright_close_icon


@lru_cache(maxsize=64)
def _reference(name):
    return cv2.imread(str(Path(__file__).with_name('assets')/(name+'.png')))


def reward_reveal_visible(frame):
    """Wait through known chest/reward animations without unrelated OCR/input."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return False
    image=cv2.resize(frame,(1853,1048))
    for pairs in ((('free_chest_left',(230,260,365,690)),('free_chest_right',(1325,260,1480,680))),
                  (('free_reward_floor',(15,795,365,1048)),('free_reward_column',(1570,185,1710,650)))):
        verified=True
        for name,box in pairs:
            ref=_reference(name)
            if ref is None:verified=False;break
            x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
            _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
            observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
            if score<.98 or observed.mean()<ref.mean()*.85:verified=False;break
        if verified:return True
    return False


def free_reward_skip_confirm_button(frame):
    """Confirm only the notice explicitly saying rewards will still be received."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048));point=None
    for name,box in [('free_skip_confirm_title',(610,270,1240,385)),
                     ('free_skip_confirm_message',(530,405,1330,540)),
                     ('free_skip_confirm_yes',(925,570,1330,785))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.97 or observed.mean()<ref.mean()*.90:return None
        if name=='free_skip_confirm_yes':
            point=(round((x0+x+ref.shape[1]/2)*frame.shape[1]/1853),
                   round((y0+y+ref.shape[0]/2)*frame.shape[0]/1048))
    return point


def free_reward_skip_button(frame):
    """Skip an already-delivered reward reveal, requiring Continue and Skip."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048));point=None
    for name,box in [('free_reward_continue',(785,830,1100,1010)),
                     ('free_reward_skip',(1590,890,1853,1010)),
                     ('free_reward_floor',(15,795,365,1048))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        threshold=.96 if name=='free_reward_continue' else .97
        if score<threshold or observed.mean()<ref.mean()*.90:return None
        if name=='free_reward_skip':
            point=(round((x0+x+ref.shape[1]/2)*frame.shape[1]/1853),
                   round((y0+y+ref.shape[0]/2)*frame.shape[0]/1048))
    return point


def _reward_anchor(image, name, bounds, threshold=.98):
    x0, y0, x1, y1 = bounds
    ref = _reference(name)
    if ref is None:
        return None
    region = image[y0:y1, x0:x1]
    _, score, _, (x,y) = cv2.minMaxLoc(cv2.matchTemplate(region, ref, cv2.TM_CCOEFF_NORMED))
    if score < threshold or region[y:y+ref.shape[0], x:x+ref.shape[1]].mean() < ref.mean()*.90:
        return None
    return x0+x+ref.shape[1]//2, y0+y+ref.shape[0]//2


def snack_box_ready(image):
    """The earned snack box has a kitchen backdrop and remaining rolling pins."""
    return bool(_reward_anchor(image, 'snack_pancakes', (65,550,330,760))
                and _reward_anchor(image, 'snack_spoon', (1390,500,1740,710))
                and _reward_anchor(image, 'snack_roll', (730,816,1105,925), .94))


def delivered_snack_button(frame):
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:
        return None
    image = cv2.resize(frame,(1853,1048))
    if not _reward_anchor(image, 'snack_delivered', (420,738,1420,850)):
        return None
    point = _reward_anchor(image, 'snack_continue', (680,817,1160,986))
    if point:
        return round(point[0]*frame.shape[1]/1853), round(point[1]*frame.shape[0]/1048)


def free_chest_tap_point(frame,stop=None):
    """Already-open reward chest: native hall plus unused hammer and rarity."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048))
    if snack_box_ready(image):
        return round(frame.shape[1]*.50),round(frame.shape[0]*.54)
    for name,box in [('free_chest_left',(230,260,365,690)),
                     ('free_chest_right',(1325,260,1480,680))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.98 or observed.mean()<ref.mean()*.85:return None
    ref=_reference('free_chest_hammer');region=image[825:930,730:1100]
    if ref is None:return None
    _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
    if score<.94 or region[y:y+ref.shape[0],x:x+ref.shape[1]].mean()<ref.mean()*.85:return None
    # The Tap caption disappears after the first strike. The remaining native
    # bright hammers and rarity label still prove this exact free reveal stage.
    ref=_reference('free_chest_tap');region=image[210:315,820:1020]
    prompted=ref is not None and cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED).max()>=.94
    # The Rare plaque is embossed. Its edge produced extra OCR letters on
    # kingofcoc3103 after the first strike. The hall and hammer are still required.
    if not prompted and not _reward_anchor(image,'free_chest_rare_label',(810,705,1040,815),.95):
        from coc_bot.upgrades.vision import compact,text,crop
        try:rarity=compact(text(crop(image,(.42,.705,.59,.765)),stop=stop))
        except (OSError,RuntimeError,TimeoutError):return None
        if rarity not in ('common','rare','epic','legendary'):return None
    return round(frame.shape[1]*.50),round(frame.shape[0]*.54)


def free_chest_skip_button(frame,stop=None):
    """Skip free chest animations; the next modal must prove rewards are kept."""
    if free_chest_tap_point(frame,stop) is None:return None
    image=cv2.resize(frame,(1853,1048));ref=_reference('free_reward_skip')
    if ref is None:return None
    region=image[890:1010,1590:1853]
    _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
    observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
    if score<.97 or observed.mean()<ref.mean()*.90:return None
    return (round((1590+x+ref.shape[1]/2)*frame.shape[1]/1853),
            round((890+y+ref.shape[0]/2)*frame.shape[0]/1048))


def stalled_season_bank_visible(frame):
    """The inspected control-free season payout scene, not a purchase/reveal."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return False
    image=cv2.resize(frame,(1853,1048))
    for name,box in [('season_bank_shield',(725,20,1100,360)),
                     ('season_bank_plinth',(615,715,1220,1005)),
                     ('season_bank_wall',(180,550,360,720))]:
        ref=_reference(name)
        if ref is None:return False
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.96 or observed.mean()<ref.mean()*.85:return False
    return True


def _announcement_close(frame, anchors, *, red_x=True):
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image = frame if frame.shape[:2] == (1048, 1853) else cv2.resize(frame, (1853, 1048))
    point = None
    for name,box in anchors:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.97 or observed.mean()<ref.mean()*.90:return None
        if name.endswith('_close'):
            if red_x and not bright_close_icon(observed):
                return None
            point=(round((x0+x+ref.shape[1]/2)*frame.shape[1]/1853),
                   round((y0+y+ref.shape[0]/2)*frame.shape[0]/1048))
    return point


def hammer_jam_close_button(frame):
    """Close the inspected free announcement, never its Watch action."""
    return _announcement_close(frame, [('hammer_jam_title',(480,645,1380,760)),
                                      ('hammer_jam_message',(415,740,1440,855)),
                                      ('hammer_jam_close',(1520,50,1650,175))])


def mass_mommas_close_button(frame):
    """Recognize the event announcement and locate its close control."""
    return _announcement_close(frame, [
        ('mass_mommas_title', (550, 645, 1300, 765)),
        ('mass_mommas_go', (720, 825, 1130, 980)),
        ('mass_mommas_close', (1520, 50, 1670, 175)),
    ])


def town_hall_19_close_button(frame):
    """Dismiss the Town Hall 19 announcement using its own close control."""
    return _announcement_close(frame, [
        ('th19_title', (480, 650, 1390, 770)),
        ('th19_watch', (750, 840, 1080, 960)),
        ('th19_close', (1530, 55, 1650, 170)),
    ])


def gold_pass_offer_close_button(frame):
    """Dismiss the native pass advertisement, never its purchase action."""
    return (_announcement_close(frame, [('gold_pass_offer_heading',(730,610,1150,710)),
                                        ('gold_pass_offer_message',(700,680,1170,755)),
                                        ('gold_pass_offer_close',(1565,65,1680,175))])
            or _announcement_close(frame, [('gold_pass_discount_title',(600,645,1250,760)),
                                          ('gold_pass_discount_message',(390,740,1440,825)),
                                          ('hammer_jam_close',(1520,50,1650,175))])
            or _announcement_close(frame, [('gold_pass_pick_title',(495,625,1360,765)),
                                          ('gold_pass_pick_action',(745,830,1110,950)),
                                          ('black_friday_close',(1520,55,1650,180))]))


def black_friday_close_button(frame):
    chrome = [('black_friday_heading', (650, 60, 1200, 165)),
              ('black_friday_close', (1520, 55, 1650, 180))]
    point = _announcement_close(frame, chrome)
    if point is None:return None
    if _announcement_close(frame, [*chrome, ('black_friday_message', (480,625,1370,755))]):
        return point
    # The last-chance edition changes the headline and artwork. Require the
    # original store chrome and an explicitly labelled free dismissal control.
    from coc_bot.vision.ocr import read_short_label
    image = cv2.resize(frame,(1853,1048))
    button = image[849:917,786:1064]
    green = cv2.inRange(cv2.cvtColor(button,cv2.COLOR_BGR2HSV),(30,90,80),(90,255,255))
    if green.mean()/255 > .28 and read_short_label(button) == 'dismiss':
        return point
    return None


def complete_set_close_button(frame):
    """Complete Your Set! shares the store X, but has its own title and Dismiss button."""
    return _announcement_close(frame, [
        ('complete_set_title', (500, 633, 1360, 756)),
        ('complete_set_dismiss', (725, 814, 1135, 970)),
        ('black_friday_close', (1520, 55, 1650, 180)),
    ])


def home_announcement(frame):
    """Keep the event identity as well as its often shared close location."""
    for name, detect in (
        ('complete_set', complete_set_close_button), ('black_friday', black_friday_close_button),
        ('hammer_jam', hammer_jam_close_button), ('gold_pass', gold_pass_offer_close_button),
        ('mass_mommas', mass_mommas_close_button), ('town_hall_19', town_hall_19_close_button),
    ):
        point = detect(frame)
        if point is not None:
            return name, point
    return None


def home_announcement_close_button(frame):
    match = home_announcement(frame)
    return match[1] if match else None


def dimmed_home_popup(frame):
    """Detect a lit foreground over the dimmed village. Never authorizes a tap."""
    if (not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3
            or not frame.shape[0] or not 1.6 < frame.shape[1] / frame.shape[0] < 1.95):
        return False
    # Both bottom controls survive news cards, even when the usual Home OCR
    # cannot read the shaded Build label. The sword distinguishes Builder Base.
    gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (926, 524),
                      interpolation=cv2.INTER_AREA)
    for name, region, threshold in (
        ('dimmed_build', gray[407:522, 810:925], .95),
        ('dimmed_battle', gray[408:522, 8:114], .81),  # sword artwork varies
    ):
        ref = _reference(name)
        if ref is None:
            return False
        template = ref[:, :, 0]
        _, score, _, (x, y) = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))
        observed = region[y:y+template.shape[0], x:x+template.shape[1]]
        if score < threshold or not .80 * template.mean() <= observed.mean() <= 1.25 * template.mean():
            return False
    return cv2.countNonZero(cv2.inRange(gray[50:475, 145:781], 210, 255)) >= 300


def panel_stamp(frame):
    """Sample the artwork, captions and buttons without the surrounding village."""
    return cv2.resize(frame, (96, 54), interpolation=cv2.INTER_AREA)[6:48, 16:80].copy()


def same_panel(stamp, fresh):
    # A small confirmation over the artwork can disappear in a global mean.
    difference = cv2.absdiff(stamp, panel_stamp(fresh))
    return (difference.mean() < 4 and
            cv2.resize(difference, (16, 14), interpolation=cv2.INTER_AREA).max() < 35)


def same_home_popup(first, second):
    """Reject loading transitions, stacked dialogs and changed foregrounds."""
    if (not dimmed_home_popup(first) or not dimmed_home_popup(second)
            or first.shape != second.shape):
        return False

    return same_panel(panel_stamp(first), second)


def required_update_visible(frame):
    """Clash's Update-only system dialog over Loading. Never supply a tap."""
    if (not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3
            or frame.dtype != np.uint8 or frame.shape[0] < 480):
        return False
    h, w = frame.shape[:2]
    if not 1.70 < w / h < 1.84:
        return False
    # Cheap rejection on normal captures. Even the first probe runs on the
    # full-size native frame, never on a compressed dashboard preview.
    if not 19 <= frame[h // 2, w // 2, 1] <= 37:
        return False
    card = _reference('required_update')
    loading = _reference('required_update_loading')
    if card is None or loading is None:
        return False
    image = frame if (w, h) == (1853, 1048) else cv2.resize(frame, (1853, 1048))
    # Independently verify the heading, message and sole action. Reject an
    # extra dismissal/payment control anywhere else on the dark sheet.
    roi = image[390:594, 512:1340]
    score = cv2.matchTemplate(roi, card, cv2.TM_CCOEFF_NORMED)
    _, peak, _, (x, y) = cv2.minMaxLoc(score)
    if peak < .89:
        return False
    seen = roi[y:y+card.shape[0], x:x+card.shape[1]]
    for t, b, r in ((4, 42, 219), (45, 78, 430), (119, 152, 74)):
        if cv2.matchTemplate(seen[t:b, :r], card[t:b, :r], cv2.TM_CCOEFF_NORMED)[0, 0] < .87:
            return False
    if (seen[85:, 80:].max() > 65 or seen[:, 434:].max() > 65
            or cv2.absdiff(seen, card).mean() > 5):
        return False
    # The optional village offer and a plain boot screen both fail here.
    word = cv2.matchTemplate(image[846:933, 800:1054], loading, cv2.TM_CCOEFF_NORMED)
    return bool(word.max() >= .84)


def optional_update_visible(frame):
    """The dismissible Update Available offer over Home, never the required update at boot."""
    if not dimmed_home_popup(frame):
        return False
    ref = _reference('optional_update')
    if ref is None:
        return False
    card = cv2.resize(frame, (926, 524), interpolation=cv2.INTER_AREA)[142:380, 254:673]
    if card.shape != ref.shape or cv2.absdiff(card, ref).mean() > 5:
        return False
    # Independently require the heading, the optional wording and the Update
    # button. The button is a visual landmark only, never an input target.
    for top, bottom in ((0, 47), (70, 129), (150, 238)):
        score = cv2.matchTemplate(card[top:bottom], ref[top:bottom], cv2.TM_CCOEFF_NORMED)
        if score[0, 0] < .98:
            return False
    return True


def event_ended_button(frame):
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048))
    def matches(name,box):
        ref=_reference(name)
        if ref is None:return False
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        return score>=.96 and observed.mean()>=ref.mean()*.82
    if not matches('event_ended_confirm',(770,800,1090,970)):return None
    spotlight = matches('event_mini_spotlight_title',(680,380,1170,480))
    if not spotlight and not matches('event_ended_title',(680,400,1170,510)):return None
    # After the trading period, this free notice reports medals already
    # converted into resources. Match its fixed wording, never the variable
    # amount, and retain the same title/button/brightness checks.
    if not (matches('event_ended_message',(400,560,1440,750)) or
            (matches('event_converted_message',(400,560,1440,750)) and
             matches('event_converted_prefix',(400,620 if spotlight else 650,1200,725)))):return None
    green=cv2.inRange(cv2.cvtColor(image[830:940,800:1060],cv2.COLOR_BGR2HSV),(30,80,140),(90,255,255)).mean()/255
    return (round(frame.shape[1]*.50),round(frame.shape[0]*(.815 if spotlight else .847))) if green>.50 else None


def welcome_back_button(frame):
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048))
    for name,box in [('welcome_title',(590,90,1270,158)),('welcome_okay',(870,850,1020,905))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.97 or observed.mean()<ref.mean()*.85:return None
    green=cv2.inRange(cv2.cvtColor(image[835:918,850:1044],cv2.COLOR_BGR2HSV),
                      (30,70,140),(90,255,255)).mean()/255
    return (round(frame.shape[1]*.511),round(frame.shape[0]*.835)) if green>.5 else None


def defense_results_return_button(frame):
    """The completed defense summary, not an in-progress or inferred replay."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048));point=None
    for name,box in [('defense_results_defender',(565,80,730,140)),
                     ('defense_results_attacker',(1120,80,1290,140)),
                     ('defense_results_damage',(825,250,1040,315)),
                     ('defense_results_return',(10,815,240,1040))]:
        ref=_reference(name)
        if ref is None:return None
        # The village behind the lettering varies. Keep all four independent
        # landmarks and the undimmed-brightness check. Match the interior of
        # the return card so Android's bottom navigation strip cannot cover it.
        if name=='defense_results_return':
            ref=ref[38:-38,8:-8]
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.94 or observed.mean()<ref.mean()*.85:return None
        if name=='defense_results_return':
            point=(round((x0+x+ref.shape[1]/2)*frame.shape[1]/1853),
                   round((y0+y+ref.shape[0]/2)*frame.shape[0]/1048))
    return point


def home_star_bonus_button(frame):
    """Acknowledge delivered Home Village loot, never an offer or purchase."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    claim = _announcement_close(frame, [
        ('claim_bonus_title',(540,152,1310,286)),
        ('claim_bonus_treasury',(600,463,1250,558)),
        ('claim_bonus_close',(765,750,1090,900))], red_x=False)  # Delivered loot has a green button.
    if claim is not None:return claim
    image=cv2.resize(frame,(1853,1048));point=None
    for name,box in [('home_star_bonus_title',(560,60,1320,160)),
                     ('home_star_bonus_message',(640,410,1570,490)),
                     ('home_star_bonus_okay',(790,820,1095,960))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.97 or observed.mean()<ref.mean()*.90:return None
        if name=='home_star_bonus_okay':
            point=(round((x0+x+ref.shape[1]/2)*frame.shape[1]/1853),
                   round((y0+y+ref.shape[0]/2)*frame.shape[0]/1048))
    green=cv2.inRange(cv2.cvtColor(image[834:944,795:1083],cv2.COLOR_BGR2HSV),
                      (30,70,140),(90,255,255)).mean()/255
    return point if green>.5 else None


def event_story_button(frame):
    value=story_dialogue(frame)
    return value['point'] if value else None


def battle_menu_tip_button(frame):
    """The first-use Battle Logs/Edit Army speech is navigation only."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048));point=None
    for name,box in [('battle_tip_caption',(790,700,1320,840)),
                     ('battle_tip_corner',(790,665,860,740)),
                     ('battle_tip_bottom',(1240,810,1310,890))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.97 or observed.mean()<ref.mean()*.90:return None
        if name=='battle_tip_caption':
            point=(round((x0+x+ref.shape[1]/2)*frame.shape[1]/1853),
                   round((y0+y+ref.shape[0]/2)*frame.shape[0]/1048))
    return point


def _craft_event_dialogue(image):
    """Recognize only the Craft Event introduction, never the crafting or trade menu."""
    # These bubbles have different ornaments from the ordinary event story.
    # Match the entire caption instead of lowering the generic corner thresholds.
    if image[556:636, 456:466].mean() < 240 or image[556:636, 911:921].mean() < 240:
        return None

    def caption(panel, names):
        gray = cv2.cvtColor(panel, cv2.COLOR_BGR2GRAY)
        thumb = cv2.resize(gray, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
        for name in names:
            ref = _reference('craft_' + name)
            if ref is None:
                continue
            template = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY)
            if cv2.matchTemplate(thumb, template, cv2.TM_CCOEFF_NORMED)[0, 0] >= .97:
                return name
        return None

    title = caption(image[452:528, 448:924], ('producing', 'material'))
    panel = image[452:772, 448:924] if title else image[510:686, 448:924]
    hsv = cv2.cvtColor(panel, cv2.COLOR_BGR2HSV)
    if (cv2.inRange(hsv, (0, 0, 190), (180, 46, 255)).mean() / 255 < .72
            or cv2.inRange(hsv, (30, 90, 120), (90, 255, 255)).mean() / 255 > .005
            or cv2.inRange(hsv, (0, 120, 160), (10, 255, 255)).mean() / 255 > .02):
        return None
    if not title:
        line = caption(panel, ('equipment', 'forge', 'village', 'battles'))
        return (line, (686, 598)) if line else None

    # Both material panels have a dark lower rim. A heading alone is insufficient.
    rim = image[740:752, 540:830].mean(axis=2)
    if np.mean((rim < 165).sum(axis=0) >= 3) < .95:
        return None
    if title == 'material':
        if (image[667:720, 607:764].mean(axis=2) < 80).mean() < .04:
            return None
        return title, (685, 484)

    # The free reveal label bobs and blinks. The enclosing card stays fixed.
    # Use a stable point and signature for the existing two-frame check.
    ref = _reference('craft_tap')
    if ref is None:
        return None
    gray = cv2.cvtColor(image[545:732, 590:782], cv2.COLOR_BGR2GRAY)
    # Match the dark outline against the moving background, smoothing resampling noise.
    mask = cv2.GaussianBlur(cv2.inRange(gray, 0, 96), (0, 0), 1.7)
    template = cv2.GaussianBlur(ref[:, :, 0], (0, 0), 1.7)
    score = cv2.matchTemplate(mask, template, cv2.TM_CCOEFF_NORMED).max()
    return (title, (686, 630)) if score >= .90 else None


def story_dialogue(frame):
    """Ornate speech bubbles have text, white interiors and no action buttons."""
    if not isinstance(frame,np.ndarray) or not 1.6<frame.shape[1]/frame.shape[0]<1.95:return None
    image=cv2.resize(frame,(1853,1048))
    craft = _craft_event_dialogue(image)
    if craft:
        name, (x, y) = craft
        return {'point': (round(x * frame.shape[1] / 1853), round(y * frame.shape[0] / 1048)),
                'signature': 'craft_' + name}
    points=[]
    for name,box in [('event_story_corner',(280,220,1480,890)),
                     ('event_story_bottom',(450,360,1670,1000))]:
        ref=_reference(name)
        if ref is None:return None
        x0,y0,x1,y1=box;region=image[y0:y1,x0:x1]
        _,score,_,(x,y)=cv2.minMaxLoc(cv2.matchTemplate(region,ref,cv2.TM_CCOEFF_NORMED))
        observed=region[y:y+ref.shape[0],x:x+ref.shape[1]]
        if score<.96 or observed.mean()<ref.mean()*.90:return None
        points.append((x0+x,y0+y))
    (a,b),(c,d)=points;c+=21;d+=28
    if not 370<c-a<750 or not 100<d-b<310:return None
    inner=image[b+30:d-28,a+25:c-25]
    hsv=cv2.cvtColor(inner,cv2.COLOR_BGR2HSV);gray=cv2.cvtColor(inner,cv2.COLOR_BGR2GRAY)
    if (cv2.inRange(hsv,(0,0,190),(180,45,255)).mean()/255<.55 or
        cv2.inRange(hsv,(30,90,120),(90,255,255)).mean()/255>.02 or (gray<100).mean()<.01):return None
    signature=hashlib.sha256(cv2.resize((gray<100).astype('uint8'),(220,70)).tobytes()).hexdigest()[:16]
    return {'point':(round((a+c)/2*frame.shape[1]/1853),round((b+d)/2*frame.shape[0]/1048)),
            'signature':signature}
