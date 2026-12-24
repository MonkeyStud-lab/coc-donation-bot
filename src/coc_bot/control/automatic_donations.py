"""Opt-in donation setup. Only the screen size and message bounds are saved."""
from coc_bot.accounts.startup import idle_for_restart
from coc_bot.calibration.transactions import calibration_locked
from coc_bot.config import load_config, save_calibrated
from coc_bot.control.settings import RevisionConflict
from coc_bot.vision.donation_calibration import REFERENCE, _reference as panel_reference
from coc_bot.vision.donation_interface import chat_areas, chat_tab, reference, supported_size
from coc_bot.vision.popups import foreground, fresh_pair


def can_enable(config):
    # Never replace an existing calibration, including a partially completed one.
    return not (config.automatic_donations or config.frame_width or config.frame_height
                or config.rois or config.tap_points or config.templates or config.colors
                or config.grid or (config.farm_deploy_sequence or {}).get('taps')
                or (config.data_dir/'calibrated.yaml').exists()
                or any(config.templates_dir.rglob('*.png')))


def detect(session, cancel):
    """Only native screenshots from this session can establish the interface."""
    def take():
        if cancel.is_set():
            raise ValueError('Setup cancelled.')
        return session.capture.screenshot()

    first, second = take(), take()
    if cancel.is_set() or not fresh_pair(session.capture, first, second):
        raise ValueError('Two fresh Android screenshots are required. Try again.')
    h, w = second.shape[:2]
    if not supported_size(w, h):
        raise ValueError('Automatic setup needs a standard landscape screen from 1280 to 2560 pixels wide.')
    tab = chat_tab(first)
    if (not tab or tab != chat_tab(second)
            or any(foreground(f).blocked for f in (first, second))):
        raise ValueError('Open English clan chat with no keyboard, donation panel or popup, then try again.')
    if (any(reference(name) is None for name in ('chat_bubble', 'chat_build', 'chat_donate',
                                                 'chat_request_jump', 'donation_elixir_pair'))
            or any(panel_reference(name) is None for name in REFERENCE)):
        raise ValueError('The installed bot is missing automatic donation references.')
    return w, h, chat_areas(w, h, tab)


@calibration_locked
def _save(session, cancel, expected, result):
    from coc_bot.control.calibration import calibration_revision
    config = load_config()
    if (expected != calibration_revision() or config.data_dir != session.config.data_dir
            or config.adb_device != session.config.adb_device):
        raise RevisionConflict('The account, device or setup changed. Refresh before trying again.')
    if not can_enable(config) or not idle_for_restart(config):
        raise ValueError('Automatic setup requires a blank profile without pending work.')
    config.frame_width, config.frame_height, config.rois = result
    config.automatic_donations = True
    if cancel.is_set():
        raise ValueError('Setup cancelled.')
    save_calibrated(config)


def run_setup(session, cancel, expected, enable):
    from coc_bot.control.calibration import calibration_revision
    from coc_bot.runtime.device_lease import DeviceLease
    with DeviceLease(session.config.adb_device):
        if calibration_revision() != expected:
            raise RevisionConflict('Setup changed. Refresh before trying again.')
        result = detect(session, cancel)
        if enable:
            _save(session, cancel, expected, result)
        return {'automatic_donations': 'enabled' if enable else 'compatible',
                'width': result[0], 'height': result[1]}


@calibration_locked
def use_manual_setup(expected):
    from coc_bot.control.calibration import calibration_revision, checklist
    from coc_bot.control.backups import create_backup
    config = load_config()
    if expected != calibration_revision():
        raise RevisionConflict('Setup changed. Refresh before trying again.')
    if not config.automatic_donations or not idle_for_restart(config):
        raise ValueError('Finish current work before switching setup modes.')
    create_backup(stamp_prefix='before_manual_')
    # Remove only the two generated regions. Leaving them in place makes an
    # otherwise blank manual profile appear ready to start.
    for key in ('chat_panel', 'chat_requests'):
        config.rois.pop(key, None)
    config.automatic_donations = False
    save_calibrated(config)
    return checklist()
