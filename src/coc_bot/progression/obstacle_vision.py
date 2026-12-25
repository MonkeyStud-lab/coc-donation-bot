"""Screen proposals for village clearing. A sprite match never authorizes payment."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re

import cv2
import numpy as np


# Recognize complete captions only. In particular, never accept an unknown name
# containing "tree" or a "Remove" action on an unrelated building or statue.
ORDINARY = {'tree', 'trunk', 'treetrunk', 'treestump', 'bush', 'mushroom',
            'stone', 'rock', 'log', 'smalltree', 'bigtree', 'grove',
            'root', 'smallroot', 'largeroot', 'gembox'}
SEASONAL = {'kumquattree', 'curiousstump', 'clashmastree', 'spookytree',
            'luckyshrub', 'fortunetree', 'rabbitlantern',
            'glowylantern', 'luckyletterbox', 'sinistersapling', 'ghostpost',
            'halloweencauldron', 'halloweenheadstone', 'scarypumpkin',
            'witchshat', 'vacanttomb', 'trickortreat', '7thbirthdaysurprise',
            'mysteriousobject', 'frozenpond'}
FAMILIES = {
    'tree': {'tree', 'smalltree', 'bigtree'}, 'grove': {'grove'},
    'trunk': {'treestump', 'trunk', 'treetrunk'}, 'log': {'trunk', 'treetrunk', 'log'},
    'stone': {'stone', 'rock'}, 'root': {'root', 'smallroot', 'largeroot'},
    'bush': {'bush', 'mushroom'}, 'flower': {'bush', 'mushroom'},
    'gembox': {'gembox'}, 'stump': {'curiousstump'}, 'kumquat': {'kumquattree'},
    'clashmas': {'clashmastree'}, 'spooky': {'spookytree', 'sinistersapling'},
    'crystal': {'mysteriousobject', 'frozenpond'},
    'cake': {'anniversarycake', '7thbirthdaysurprise'},
}
SEASONAL_ART = {'stump', 'kumquat', 'clashmas', 'spooky', 'cake', 'crystal'}


def permitted_name(name, seasonal=False):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9 '’]{2,64}", name):
        return None
    key = name.lower().replace(' ', '').replace('witch’s', 'witchs').replace("witch's", 'witchs')
    if key in ORDINARY or seasonal and key in SEASONAL:
        return key
    if seasonal and re.fullmatch(r'(?:[5-9]|1[0-9])thanniversarycake', key):
        return 'anniversarycake'
    return None


@lru_cache(maxsize=1)
def references():
    with np.load(Path(__file__).with_name('assets')/'obstacle_candidates.npz',
                 allow_pickle=False) as data:
        return dict(data)


@dataclass(frozen=True)
class Target:
    key: str
    point: tuple[int, int]
    size: tuple[int, int]
    score: float

    def accepts(self, name, seasonal):
        family = self.key.split('_')[1].rstrip('0123456789')
        key = permitted_name(name, seasonal)
        return key is not None and key in FAMILIES.get(family, ())

    def patch(self, frame):
        x, y = self.point
        w, h = self.size
        return frame[y-h//2:y+h//2, x-w//2:x+w//2]


def targets(frame, *, builder, seasonal):
    """Search zoomed village artwork at several scales, excluding HUD and action bar."""
    h, w = frame.shape[:2]
    if not 1.65 < w/h < 1.91:
        return []
    small = cv2.resize(frame, (926, 524), interpolation=cv2.INTER_AREA)
    area = small[60:350, 114:812]
    gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
    found = []
    for key, ref in references().items():
        village, family = key.split('_')
        if (village == 'builder') != builder:
            continue
        if not seasonal and family.rstrip('0123456789') in SEASONAL_ART:
            continue
        for scale in (.88, 1., 1.13):
            rgb = cv2.resize(ref, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
            rh, rw = rgb.shape[:2]
            score = cv2.matchTemplate(gray, cv2.cvtColor(rgb, cv2.COLOR_BGR2GRAY), cv2.TM_CCOEFF_NORMED)
            # A brighter relative in a different biome can have identical edges.
            for _ in range(4):
                _, quality, _, (x, y) = cv2.minMaxLoc(score)
                if quality < .78:
                    break
                score[max(0,y-rh//2):y+rh//2+1, max(0,x-rw//2):x+rw//2+1] = -1
                if cv2.absdiff(rgb, area[y:y+rh, x:x+rw]).mean() > 29:
                    continue
                u, v = (114+x+rw/2)/926, (60+y+rh/2)/524
                if v > .645 or u > .765 and v < .39 or u < .21 and v < .19:
                    continue
                point = round(w*u), round(h*v)
                found.append(Target(key, point, (round(rw*w/926), round(rh*h/524)), quality))
    result = []
    for item in sorted(found, key=lambda t: (t.key.endswith('gembox'), t.score), reverse=True):
        if not any(abs(item.point[0]-a.point[0]) < 18 and abs(item.point[1]-a.point[1]) < 18
                   for a in result):
            result.append(item)
    return result


@lru_cache(maxsize=2)
def action_template(name):
    return cv2.imread(str(Path(__file__).parents[1]/'layouts/assets'/(name+'.png')))


def action_point(frame, name='remove_word'):
    """Find the native word on the village bar. Shovel ownership can shift it."""
    h, w = frame.shape[:2]
    ref = action_template(name)
    if ref is None or not 1.65 < w/h < 1.91:
        return None
    panel = cv2.resize(frame, (1853, 1048))[710:929, 435:1418]
    scores = cv2.matchTemplate(panel, ref, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    rh, rw = ref.shape[:2]
    if score < .97 or panel[y:y+rh, x:x+rw].mean() < ref.mean()*.90:
        return None
    scores[max(y-rh//2,0):y+rh//2+1, max(x-rw//2,0):x+rw//2+1] = -1
    if scores.max() >= .95:
        return None
    return round((435+x+rw//2)*w/1853), round((710+y+rh//2)*h/1048)


def selection_visible(frame):
    """Reject an open selection before a map gesture, even when OCR fails."""
    if action_point(frame) or action_point(frame, 'removal_cancel'):
        return True
    title = cv2.resize(frame, (1853, 1048))[672:724, 595:1258]
    # The pale lettering is much less saturated than roofs, walls and grass.
    yellow = cv2.inRange(cv2.cvtColor(title, cv2.COLOR_BGR2HSV), (20,35,220), (42,130,255))
    _, _, boxes, _ = cv2.connectedComponentsWithStats(yellow)
    return sum(1 for x,y,w,h,area in boxes[1:]
               if 22 <= h <= 46 and 0 < y < 52-h and area > 65) >= 3


def same_camera(before, after):
    from coc_bot.attack.camera import compare_camera
    if before.shape != after.shape:
        return False
    movement = compare_camera(before, after)
    return (movement['verified'] and abs(movement['scale']-1) < .003
            and abs(movement['rotation_degrees']) < .1
            and np.linalg.norm(np.asarray(movement['transform'])[:,2]) < 3)


def cleared(before, after, target):
    """A changed button or resource count alone cannot prove an object is gone."""
    if before.shape != after.shape or selection_visible(after):
        return False
    patch = target.patch(after)
    old = target.patch(before)
    if cv2.absdiff(patch, old).mean() < 16:
        return False
    # Require an exposed patch of ground, with none of the old sprite's detail.
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    if not 24 < gray.mean() < 236 or np.mean(cv2.Canny(gray, 65, 145) > 0) > .045 or gray.std() > 22:
        return False
    return same_camera(before, after)
