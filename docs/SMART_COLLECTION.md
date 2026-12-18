# Automatic collection of useful screenshots

This optional recorder uses screenshots the bot already takes. It does not press
buttons, start extra attacks, upload images, change calibration, or train a model
automatically. Normal donation and farming rules still control every action.

## Start collecting

In the browser, open **Settings**, find Screenshot collection (use Advanced or
search if needed), enable it, and choose daily/storage limits. **Save** applies
while stopped; **Save & restart** while running waits for the current action and
restarts with the new settings. These settings persist across launches. The
desktop interface also exposes collection controls.

Alternatively, activate the project's virtual environment and launch with:

```bash
python -m coc_bot.main --collect-smart
```

This command opens the desktop GUI; press Start there. For terminal-only operation
add `--no-gui`. To compare
an existing experimental model, also add `--screen-model path/to/screens.npz`.
Model predictions are logged and attached to screenshots; they never control taps.
CLI collection options override the saved collection settings for that
launch; their default limits are used unless supplied explicitly. `--collect-smart`
takes precedence over the older `--record` mode. Legacy recording is separate
and is not covered by smart collection's quotas.

## What it keeps

- Visually different screens, including different layouts and appearances.
- Unfamiliar screens, conflicting rule classifications, and model disagreements.
- Examples of uncommon screens such as Shop, Clash Pass, popups and battle results.
- Failure incidents: up to two preceding screenshots, the failure screenshot,
  and the next two screenshots captured by the bot.

Image comparisons include the header, chat area and army bar so small interface
changes are less likely to disappear into unchanged scenery. Near-identical
screens are skipped across sessions, even if their classifications change.
Repeated incidents are counted rather than saving the same failure endlessly.
An existing reviewed `data/labelstudio/review/curated/tasks_curated_screens_v2.json`
dataset is also used for duplicate comparison when its source images are present.
This seed is optional; original files and annotations are never modified.

## Review unfamiliar popups

Open **Library → Popup review** on a phone or computer. **Pending** shows
saved incidents across the registered profiles, newest first. Each entry
identifies the profile, time, reason for review and repeat count. **Refresh
library** reloads the queue. Collection settings stay unchanged.

1. Inspect the foreground panel. Use **Zoom in** and pan to see small controls.
2. Tap a visible close X or select **Use suggested X** if the dashed ring is
   correct. With a keyboard, focus the image and use the arrows to adjust
   the marker. Hold Shift for ten-pixel steps.
3. Choose **No safe close** if the X is obscured, the controls conflict, or
   you cannot tell which panel is on top. Then select **Save label**.
4. Correct a label under **Reviewed**. If another reviewer changed it,
   refresh the queue before editing again.

Labels stay with the original profile and exact PNG. Saving a label never
sends input, changes the active account, resumes a paused worker or trains
a model. The review page uses saved images only. Local records live under
`data/collection/popup-review/` and `data/collection/popup-labels/` in each
profile. Treat them and the associated screenshots as private.

OpenCV proposes close locations on archived panels. Tesseract, when available,
checks the action area or shortfall header for prices, currencies and action labels. Only the warning
category is saved. A missing warning gives no permission to act. Near-duplicate
incidents share the first screenshot and a repeat count. A change in the X
or action area creates a separate case.

During play the bot prioritizes the foreground dialog over village and chat
controls. It can close a known announcement once after two independent native
captures agree on the event, artwork and bright X. A new popup needs its own
check. An unrecognized X never authorizes a close. A stationary obstruction
over a verified idle village can allow one guarded game reload. The bot
still has to verify the destination. A conflicting confirmation or persistent
obstruction pauses recovery with outstanding work preserved. A detected Android
permission prompt is excluded from Popup review. A suspected gem offer blocks
generic restarts. Existing transaction and matchmaking handlers still require
their own proof before acting.

## Collection behavior

The first screen classification is stored as a *hint*, not a verified label.
Screens captured without a classification inherit the previous hint and are
explicitly marked `screen_inherited`. Action metadata records what was issued;
an issued tap alone is not proof that the game responded.

## Limits and responsiveness

Defaults are 200 saved images per UTC day, 5 GB for `data/collection`, 20 ordinary
examples of each screen per day, and 10 distinct failure windows per day. At most
120 images are routine/new-appearance examples, reserving capacity for more
useful cases. A 2% random sample tags some distinct ordinary examples as routine.
Incident context can exceed the per-screen limit, but not the total daily limit.
The daily count survives restarts. Quotas reset at midnight UTC.

Popup reviews use the same daily image and incident budgets. Up to 1% of
the configured space, capped at 16 MiB, is reserved for popup screenshots.
This reserve cannot reclaim space from a full archive. Check the profile
warnings on **Popup review** and the last report in `status.json`. Collection
never increases a limit or discards older screenshots to make room. During
startup and account changes, collection requires an opted-in profile and
evidence of a dimmed village. Some interruptions may therefore have no image.

```bash
python -m coc_bot.main --collect-smart --collection-daily-limit 100 --collection-storage-gb 2
```

Selection, PNG compression and gallery writing happen in a background worker.
The capture queue is bounded; overloaded collection drops samples instead of
blocking gameplay. Raw screenshot buffering has a 64 MB budget, with additional
small fingerprint/index memory. Stop waits at most one second for the worker;
the worker finishes queued writes while the app remains open. Closing the entire
app can interrupt remaining queued samples. A file lock prevents overlapping
writers during rapid Stop/Start operations.

Collection pauses at its storage cap or below its free-disk reserve (256 MB).
It never deletes older datasets, reviewed images or calibration. Free space or
raise the collection cap, then restart the bot to resume. Limits cover this new
collection, not existing `data/frames` or debug logs. Metadata/gallery size is
reserved conservatively; limits are not a filesystem quota.

The battle completion watcher takes bounded, best-effort screenshots during its
wait (see [battle completion](BATTLE_COMPLETION.md)). Collection reuses these
captures; it does not run a separate ADB capture thread. Failure context is a sequence of available captures,
not a guaranteed number of seconds before/after an event. No active exploration
of menus is performed.

Generated attack diagnostics have a separate retention policy under `data/debug`.
They can be pruned without removing this collection or reviewed datasets. The
collection cap is not a cap on all profile storage. See
[storage safeguards](RELIABILITY.md#storage-and-private-data).

## Review and use the data

Browser **Library** shows a paged gallery and collection status. The desktop
Library also provides a local review link. For the detailed review, open
`data/collection/review.html` on the bot host, or use a private copied batch. A
LAN browser cannot open a Linux file path directly. The review groups the
latest 600 saved images by new appearances, disagreements, failures and ordinary
examples. Expand each image's details to see its action, phase and predictions.
`status.json` gives current-session statistics, storage usage and any pause reason. `catalog.jsonl`
contains the complete image index; `incidents.jsonl` links already-saved context
frames to incidents. Each session also has its own metadata and image index.

To prepare new examples for Label Studio:

```bash
python scripts/export_collection_tasks.py
```

Import `data/labelstudio/collection_tasks.json` into a Label Studio project configured
for local files rooted at the project's `data` folder. This requires a separately
configured Label Studio installation; running the export does not install or
start it. See [PERCEPTION.md](PERCEPTION.md) for labeling and training prerequisites. Suggested screen names
are metadata only: manually check each task and apply its correct label before
training. Do not treat bot rules or model guesses as ground truth. Screenshots
can contain player names and chat messages; inspect them before sharing.

Split training and evaluation by session so near-identical frames from one run
cannot make test results misleading. Keep an untouched test set and compare
accuracy separately for each screen type. Model updates remain a separate,
explicit task.

## Developer checks

With the project environment active, run
`python -m unittest discover -s tests -p "test_*popup*.py"`. These tests
use saved or constructed screens and simulated input. They cover hidden
controls, changed artwork at the same X, repeated captures, independent
stacked announcements, conflicting confirmations, stale labels and quotas.
The small event tests withhold each event's own close artwork and disable
known title matching. Before considering autonomous unfamiliar closes, also
hold out entire events and recording sessions. Track missed panels, wrong
inputs, unnecessary pauses and time to a verified destination separately.

Run `python scripts/verify_popup_review.py data/collection` against a local
copy of one profile's archive. The check reads the latest saved labels and
verifies each image hash. It disables known announcement matches. Pass
`--withhold hammer_jam_close` to also omit that event's X reference. Repeat
the flag for other templates used by the event. Keep complete recording
sessions separate when comparing variants.

The report counts distinct labeled images. It lists any suggested X on
**No safe close** images, counts missed foregrounds and missing suggestions,
and measures point error at a standard width of 1,853 pixels. Inspection
time covers only the offline detectors. The command exits unsuccessfully
for unsafe proposals, unreadable labels or images, or no reviewed images.
These comparisons cannot prove safe input or measure live recovery time.

Run `python scripts/verify_smart_collection.py`. These offline checks cover
cross-session duplicates, reviewed-seed comparison, failure context, persistent
quotas, storage protection, low disk space, action metadata, memory bounds,
single-writer protection and interrupted catalog tails. They do not contact ADB.

Integration hooks are in `vision/recorder.py`. `vision/collection.py` owns policy
and storage. Collection-hook failures must never block navigation or determine
which game action is safe.
