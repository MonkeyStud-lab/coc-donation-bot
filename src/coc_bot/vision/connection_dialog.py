"""Recognize the native connection failure, requiring its message and action."""
from functools import lru_cache
from pathlib import Path
import cv2
import numpy as np


@lru_cache(maxsize=8)
def _anchor(name):
    return cv2.imread(str(Path(__file__).with_name('assets')/('connection_'+name+'.png')),cv2.IMREAD_GRAYSCALE)


def connection_retry_button(frame):
    if (not isinstance(frame,np.ndarray) or frame.ndim!=3 or frame.shape[2]!=3
            or frame.dtype!=np.uint8 or not frame.shape[0]):return None
    h,w=frame.shape[:2]
    if not 1.5<=w/h<=2.1:return None
    # The managed worker also checks native captures outside navigation.
    # Reject ordinary frames cheaply using the plain centre of the dark sheet.
    if not 19 <= frame[h//2,w//2,1] <= 37:return None
    canvas = frame if (w, h) == (1853, 1048) else cv2.resize(frame, (1853, 1048))
    region = cv2.cvtColor(canvas[350:660, 400:1460], cv2.COLOR_BGR2GRAY)
    scaled = (w,h) != (1853,1048)
    if scaled:
        region=cv2.GaussianBlur(region,(3,3),0)
    for prefix in ('','compact_','compact_error_'):
        point=_find_action(canvas,region,prefix,scaled)
        if point is not None:
            return round(point[0]*w/1853),round(point[1]*h/1048)
    return None


def _find_action(canvas,region,prefix,scaled=False):
    # Reject ordinary frames cheaply. A title must leave room for two more
    # rows, and its left edge must be within 12 px of the longer message.
    # Retain the full-region checks below, including competing higher matches.
    # Compact "Connection lost" and "Connection error" share only the
    # action. Keep the title and full sentence paired in each variant.
    title, message = _anchor(prefix+'title'), _anchor(prefix+'message')
    retry = _anchor('compact_retry' if prefix else 'retry')
    if title is None or message is None or retry is None:
        return None
    if scaled:
        title,message,retry=(cv2.GaussianBlur(t,(3,3),0) for t in (title,message,retry))
    height = region.shape[0] - message.shape[0] - retry.shape[0] - 8 - 35
    width = region.shape[1] - message.shape[1] + 12 + title.shape[1]
    if height < title.shape[0] or width < title.shape[1]:
        return None
    possible = cv2.matchTemplate(region[:height, :width], title, cv2.TM_CCOEFF_NORMED)
    if cv2.minMaxLoc(possible)[1] < .92:
        return None
    matches=[]
    for template in (title, message, retry):
        _,score,_,point=cv2.minMaxLoc(cv2.matchTemplate(region,template,cv2.TM_CCOEFF_NORMED))
        if score<.94:return None
        matches.append((400+point[0],350+point[1],template.shape[1],template.shape[0]))
    (tx,ty,_,th),(mx,my,_,mh),(rx,ry,rw,rh)=matches
    if max(tx,mx,rx)-min(tx,mx,rx)>12 or not 8<=my-ty-th<=35 or not 35<=ry-my-mh<=90:return None
    # The native dialog has just one action. Reject a second control.
    if canvas[ry-4:ry+rh+4,rx+rw+4:1296].max()>65:return None
    action=cv2.cvtColor(canvas[ry:ry+rh,rx:rx+rw],cv2.COLOR_BGR2HSV)
    cyan=cv2.inRange(action,(75,60,170),(110,255,255))
    if np.count_nonzero(cyan)/cyan.size<.04:return None
    return rx+rw/2,ry+rh/2


def recover_connection_error(nav,frame):
    """Three independently verified retries per two minutes; Stop always wins."""
    import time
    from loguru import logger
    from coc_bot.vision.popups import foreground, fresh_pair
    point=connection_retry_button(frame)
    if point is None or nav._stopping():return False
    now=time.monotonic()
    retries=[at for at in nav.__dict__.get('_connection_retry_times',[]) if now-at<120]
    nav._connection_retry_times=retries
    # Recognized but cooling down: consume this frame so no fallback chat or
    # corner tap can target the underlying loading screen.
    if len(retries)>=3 or retries and now-retries[-1]<10:return True
    fresh = nav.capture.screenshot()
    if nav._stopping() or not fresh_pair(nav.capture, frame, fresh):
        return False
    current = foreground(fresh, getattr(nav, 'classifier', None))
    if current.kind != 'connection' or current.point != point or nav._stopping():
        return False
    logger.warning('Clash connection error — retrying game connection ({}/3)',len(retries)+1)
    nav.input.tap(*point,jitter=0)
    retries.append(now)
    return True
