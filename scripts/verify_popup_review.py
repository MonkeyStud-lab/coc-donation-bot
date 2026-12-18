"""Compare offline X proposals with reviewed PNGs. No device or profile selection."""
import argparse
from collections import Counter
import json
from math import dist
from pathlib import Path
import sys
from time import perf_counter
from unittest.mock import patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from coc_bot.vision import popup_review, popups  # noqa: E402


def replay(root, *, withhold=()):
    """Count each archived identity once. Missing or changed evidence cannot pass."""
    labels = {path.stem for path in (root / 'popup-labels').glob('*.json')}
    counts = Counter()
    errors, elapsed = [], []
    unsafe = []
    reference = popups._reference

    def other_events(name):
        return None if name in withhold else reference(name)

    # Disable all known event matches. The proposal still has to stand on
    # unrelated X references when evaluating an event held out by the reviewer.
    with patch.object(popups, 'home_announcement', return_value=None), \
            patch.object(popups, '_reference', side_effect=other_events):
        for entry in popup_review.entries(root):
            label = entry['label']
            if label is None:
                continue
            ident = entry['id']
            try:
                data = popup_review.image_bytes(root, ident)
                frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
            except (ValueError, OSError, cv2.error):
                continue
            if frame is None or frame.shape[:2] != (entry['height'], entry['width']):
                continue
            labels.discard(ident)
            counts['reviewed'] += 1
            start = perf_counter()
            view = popups.foreground(frame)
            point = popups.review_proposal(frame)
            elapsed.append(1000 * (perf_counter() - start))
            if not view.blocked:
                counts['missed_foreground'] += 1
            if label['decision'] == 'unsafe':
                counts['no_safe_close'] += 1
                if point is not None:
                    counts['unsafe_proposals'] += 1
                    unsafe.append(ident)
            else:
                counts['marked_x'] += 1
                if point is None:
                    counts['missing_proposals'] += 1
                else:
                    # Normalize the click error across phone and desktop captures.
                    errors.append(dist(point, (label['x'], label['y'])) * 1853 / entry['width'])
    counts['unreadable_labels_or_images'] = len(labels)
    return {
        **{key: counts[key] for key in ('reviewed', 'no_safe_close', 'marked_x', 'missed_foreground',
                                       'unsafe_proposals', 'missing_proposals', 'unreadable_labels_or_images')},
        'max_error_px_at_1853_width': round(max(errors), 2) if errors else None,
        'median_inspection_ms': round(float(np.median(elapsed)), 1) if elapsed else None,
        'unsafe_proposal_ids': sorted(unsafe),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('collection', type=Path, help='One local data/collection directory')
    parser.add_argument('--withhold', action='append', default=[],
                        choices=('hammer_jam_close', 'black_friday_close', 'mass_mommas_close',
                                 'gold_pass_offer_close'), help='Omit an event X reference. Repeat as needed.')
    args = parser.parse_args()
    report = replay(args.collection, withhold=args.withhold)
    print(json.dumps(report, indent=2))
    return int(not report['reviewed'] or report['unsafe_proposals'] or report['unreadable_labels_or_images'])


if __name__ == '__main__':
    raise SystemExit(main())
