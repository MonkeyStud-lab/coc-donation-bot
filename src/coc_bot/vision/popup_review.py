"""Offline popup evidence. No device, controller or input permissions here."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading

import cv2

from coc_bot.accounts.store import write
from coc_bot.runtime.processes import run_process
from coc_bot.vision.popups import prompt_layout, review_proposal


REASONS = ('unfamiliar', 'ambiguous', 'persistent')
RISKS = ('payment', 'action', 'uncertain', 'unavailable')
_DIGEST = re.compile(r'[0-9a-f]{64}')
_IMAGE = re.compile(r'sessions/[0-9]{8}_[0-9]{6}_[a-f0-9]{8}/[0-9]{6,}\.png')
_LABEL_LOCK = threading.Lock()


class ReviewConflict(ValueError):
    """The saved screenshot or its label changed after the page was opened."""


def text_risk(text: str) -> str:
    """Missing currency or unrecognized wording never certifies a safe action."""
    if re.search(r'[$€£¥₹]|\d[.,]\d{2}\b|\b(?:usd|eur|gbp|buy|purchase|pay|price|cost|'
                 r'gems?|gold|elixir|medals?|coins?|spend|upgrade)\b', text, re.I):
        return 'payment'
    # Tesseract also reads the final H in the outlined Watch button as U.
    if re.search(r'\b(?:claim|collect|watc[hu]|confirm|redeem|accept|subscribe|ok(?:ay)?)\b', text, re.I):
        return 'action'
    return 'uncertain'


def popup_risk(frame) -> str:
    """Read only the action area of an archived incident, off the input path."""
    if not shutil.which('tesseract'):
        return 'unavailable'
    h, w = frame.shape[:2]
    # The shortfall modal puts its resource warning in the header and
    # shows only a number and gem on the purchase button.
    if prompt_layout(frame) == 'single_action':
        actions = frame[round(h*.26):round(h*.36), round(w*.28):round(w*.67)]
    else:
        actions = frame[round(h*.61):round(h*.93), round(w*.21):round(w*.79)]
    if not actions.size:
        return 'uncertain'
    try:
        # CoC captions and price labels have bright characters with a dark outline.
        # Neutral gray buttons can be brighter than 230. Keep only the white
        # lettering so the price does not merge into its background.
        mask = cv2.inRange(actions, (246, 246, 246), (255, 255, 255))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'actions.png'
            if not cv2.imwrite(str(path), cv2.bitwise_not(mask)):
                return 'unavailable'
            result = run_process(['tesseract', str(path), 'stdout', '-l', 'eng', '--psm', '11'],
                                 timeout=1.5)
        if result.returncode == 0:
            return text_risk(result.stdout.decode('utf-8', 'replace'))
    except (OSError, subprocess.TimeoutExpired, cv2.error):
        pass
    return 'unavailable'


def _path(root: Path, folder: str, ident: str):
    if not _DIGEST.fullmatch(ident):
        raise ValueError('Invalid popup ID')
    path = root / folder / (ident + '.json')
    if path.resolve() != root.resolve() / folder / path.name:
        raise ValueError('Invalid popup archive path')
    return path


def _json(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Invalid popup record')
    return data


def _valid_point(x, y, width, height):
    return type(x) is int and type(y) is int and 0 <= x < width and 0 <= y < height


def _entry(root, ident):
    row = _json(_path(root, 'popup-review', ident))
    if (row.get('id') != ident or not isinstance(row.get('file'), str) or not _IMAGE.fullmatch(row['file'])
            or any(type(row.get(k)) is not int or row[k] <= 0 for k in ('width', 'height', 'count'))
            or row.get('reason') not in REASONS or row.get('risk') not in RISKS):
        raise ValueError('Invalid popup record')
    for key in ('first_seen', 'last_seen'):
        if not isinstance(row.get(key), str) or datetime.fromisoformat(row[key]).tzinfo is None:
            raise ValueError('Invalid popup date')
    point = row.get('suggestion')
    if point is not None and (not isinstance(point, list) or len(point) != 2
                              or not _valid_point(*point, row['width'], row['height'])):
        raise ValueError('Invalid popup suggestion')
    image = root / row['file']
    if image.resolve() != root.resolve() / row['file'] or not image.is_file():
        raise FileNotFoundError('Missing popup image')
    return row, image


def register(root, record, frame, reason):
    """Each suggestion and OCR hint belongs to one exact, immutable PNG."""
    ident = record['popup_id']
    path = _path(root, 'popup-review', ident)
    if path.exists() and repeat(root, ident, record['ts'], reason):
        return
    write(path, {
        'id': ident, 'file': record['file'], 'width': record['width'], 'height': record['height'],
        'first_seen': record['ts'], 'last_seen': record['ts'], 'count': 1, 'reason': reason,
        'suggestion': review_proposal(frame), 'risk': popup_risk(frame),
    })


def repeat(root, ident, timestamp, reason):
    try:
        entry, _ = _entry(root, ident)
    except (OSError, ValueError, TypeError):
        return False
    entry['last_seen'] = timestamp
    entry['count'] += 1
    entry['reason'] = max(entry['reason'], reason, key=REASONS.index)
    write(_path(root, 'popup-review', ident), entry)
    return True


def _label(root, ident, width, height):
    path = _path(root, 'popup-labels', ident)
    if not path.exists():
        return None
    label = _json(path)
    if (label.get('id') != ident or type(label.get('revision')) is not int or label['revision'] < 1
            or label.get('decision') not in ('close', 'unsafe')):
        raise ValueError('Invalid popup label')
    if label['decision'] == 'close':
        if not _valid_point(label.get('x'), label.get('y'), width, height):
            raise ValueError('Invalid popup label point')
    elif label.get('x') is not None or label.get('y') is not None:
        raise ValueError('Unexpected popup label point')
    return {key: label[key] for key in ('decision', 'x', 'y', 'revision')}


def entries(root):
    """List only archived observations. Never return raw OCR text or file paths."""
    for path in (root / 'popup-review').glob('*.json'):
        try:
            entry, _ = _entry(root, path.stem)
            yield {key: entry[key] for key in ('id', 'width', 'height', 'first_seen', 'last_seen',
                   'count', 'reason', 'suggestion', 'risk')} | {
                       'label': _label(root, path.stem, entry['width'], entry['height'])}
        except (OSError, ValueError, TypeError, KeyError):
            continue


def capacity_warning(root):
    """Summarize the recorder's last report, including older full archives."""
    try:
        status = _json(root / 'status.json')
        limits = status['limits']
        day = datetime.now(timezone.utc).date().isoformat()
        if (status.get('paused') == 'Storage limit reached'
                or status['approximate_storage_bytes'] >= limits['storage_bytes']):
            return 'Screenshot storage is full. New popups cannot be saved.'
        if status.get('paused'):
            return 'Screenshot collection is paused. Check the Screenshots tab.'
        if (status.get('daily_saved', {}).get(day, 0) >= limits['daily_limit']
                or status.get('daily_incidents', {}).get(day, 0) >= limits['incident_limit']):
            return 'Today’s collection limit has been reached.'
        if status.get('popup_reserve_only'):
            return 'Only the space reserved for popup screenshots remains.'
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def image_bytes(root, ident):
    entry, image = _entry(root, ident)
    data = image.read_bytes()
    if (hashlib.sha256(data).hexdigest() != ident or not data.startswith(b'\x89PNG\r\n\x1a\n')
            or int.from_bytes(data[16:20], 'big') != entry['width']
            or int.from_bytes(data[20:24], 'big') != entry['height']):
        raise ReviewConflict('The archived screenshot changed. Refresh the review queue.')
    return data


def save_label(root, ident, *, decision, x, y, revision):
    """Write training data only. Labels are never used for live classification."""
    with _LABEL_LOCK:
        data = image_bytes(root, ident)
        width, height = int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')
        if decision == 'close':
            if not _valid_point(x, y, width, height):
                raise ValueError('Choose an X inside the archived screenshot')
        elif decision != 'unsafe' or x is not None or y is not None:
            raise ValueError('No safe close cannot include a point')
        previous = _label(root, ident, width, height)
        if type(revision) is not int or revision != (previous['revision'] if previous else 0):
            raise ReviewConflict('This label changed. Refresh the review queue.')
        label = {'decision': decision, 'x': x, 'y': y, 'revision': revision + 1}
        write(_path(root, 'popup-labels', ident),
              {**label, 'id': ident, 'reviewed_at': datetime.now(timezone.utc).isoformat()})
        return label
