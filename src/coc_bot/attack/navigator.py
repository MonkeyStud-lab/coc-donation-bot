from __future__ import annotations

import time
from collections.abc import Callable

import cv2
import numpy as np
from loguru import logger

from coc_bot.adb.capture import ScreenCapture
from coc_bot.adb.input import InputController
from coc_bot.config import BotConfig
from coc_bot.auxiliary_recovery import AuxiliaryRecovery
from coc_bot.donation.navigator import Navigator
from coc_bot.stop import interrupted_sleep
from coc_bot.vision.matcher import TemplateMatcher
from coc_bot.vision.popups import foreground, fresh_pair
from coc_bot.vision.screens import BotMode, ScreenClassifier, ScreenType
from coc_bot.vision.battle_completion import BattleCompletionDetector


class AttackNavigator:
    """Home → Attack → unranked Battle → matchmaking → battle → results → home."""

    def __init__(
        self,
        config: BotConfig,
        capture: ScreenCapture,
        input_ctrl: InputController,
        matcher: TemplateMatcher | None = None,
        donation_navigator: Navigator | None = None,
    ) -> None:
        self.config = config
        self.capture = capture
        self.input = input_ctrl
        self.matcher = matcher or TemplateMatcher(threshold=config.template_threshold)
        self.classifier = ScreenClassifier(config, self.matcher)
        self.donation_nav = donation_navigator
        self.mode = BotMode.ATTACK
        self._template_cache: dict[str, np.ndarray] = {}
        self.stop_check: Callable[[], bool] | None = None
        self.battle_completion = BattleCompletionDetector()
        self.last_battle_end_reason = "not_waited"
        self.match_failure_reason = None

    def _stopping(self) -> bool:
        return bool(self.stop_check and self.stop_check())

    def classify(self, frame: np.ndarray, mode: BotMode | None = None) -> ScreenType:
        """Classify using the attack navigator's current mode (or an override)."""
        return self.classifier.classify(frame, mode=mode if mode is not None else self.mode)

    def _sleep(self, seconds: float) -> bool:
        return interrupted_sleep(seconds, self.stop_check)

    def load_template(self, key: str) -> np.ndarray | None:
        if key in self._template_cache:
            return self._template_cache[key]
        rel = self.config.templates.get(key)
        if not rel:
            return None
        path = self.config.templates_dir / rel
        if not path.exists():
            return None
        img = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if img is not None:
            self._template_cache[key] = img
        return img

    def _scaled_point(self, key: str, frame: np.ndarray) -> tuple[int, int] | None:
        """Return a tap point scaled to the current frame size if needed."""
        point = self.config.tap_points.get(key)
        if not point or len(point) < 2:
            return None
        x, y = int(point[0]), int(point[1])
        fh, fw = frame.shape[:2]
        cw = int(self.config.frame_width or 0)
        ch = int(self.config.frame_height or 0)
        if cw > 0 and ch > 0 and (cw != fw or ch != fh):
            x = int(round(x * fw / cw))
            y = int(round(y * fh / ch))
            logger.debug(
                "Scaled tap {} from {}x{} calib → ({}, {}) on {}x{}",
                key,
                cw,
                ch,
                x,
                y,
                fw,
                fh,
            )
        return x, y

    def _tap_named(self, key: str, frame: np.ndarray | None = None) -> bool:
        """Tap a calibrated point (resolution-scaled), then template, then key-specific fallback."""
        if frame is None:
            frame = self.capture.screenshot()
        point = self._scaled_point(key, frame)
        if point:
            logger.info("Tap {} at ({}, {})", key, point[0], point[1])
            self.input.tap(point[0], point[1], jitter=0 if key == "attack_button" else None)
            return True
        template = self.load_template(key)
        if template is not None:
            match = self.matcher.find(frame, template)
            if match:
                cx, cy = match.center
                logger.info("Tap {} via template at ({}, {})", key, cx, cy)
                self.input.tap(cx, cy)
                return True
        # Attack! map button — bottom-left on modern home UI.
        if key == "attack_button":
            h, w = frame.shape[:2]
            fx, fy = int(w * 0.065), int(h * 0.90)
            logger.warning("attack_button missing — fallback tap ({}, {})", fx, fy)
            self.input.tap(fx, fy, jitter=0)
            return True
        logger.warning("No tap point or template for {}", key)
        return False

    def leave_chat_for_home(self, timeout: float = 15.0) -> bool:
        """Close donation panel / clan chat so Attack is reachable on home."""
        deadline = time.time() + timeout
        prev_mode = self.mode
        self.mode = BotMode.ANY
        home_nudges = 0
        auxiliary_recovery = AuxiliaryRecovery(self.classifier, self.input, self._stopping)
        try:
            while time.time() < deadline:
                if self._stopping():
                    logger.info("leave_chat_for_home: stop requested — aborting")
                    return False
                frame = self.capture.screenshot()
                if foreground(frame, self.classifier).blocked:
                    if self.donation_nav is None or self.donation_nav._dismiss_popup(frame) is False:
                        return False
                    if self._sleep(1.0):
                        return False
                    continue
                if self.classifier.auxiliary_page(frame) is not None:
                    if not auxiliary_recovery.close(frame) or self._sleep(0.6):
                        return False
                    continue
                # Busy chat cards can look like the gold Attack chip. A positive
                # calibrated chat anchor must be closed before accepting it.
                if self.donation_nav is not None and self.classifier._clan_chat_anchor_visible(frame):
                    self.donation_nav.close_clan_chat(frame)
                    if self._sleep(.8):
                        return False
                    continue
                # Ground truth for farm: Attack! visible ⇒ ready (ignore false clan_chat).
                if self.attack_button_visible(frame):
                    logger.info("Home ready — Attack! chip visible")
                    return True
                if self._attack_menu_open(frame):
                    return True

                screen = self.classify(frame, mode=BotMode.ANY)
                if screen == ScreenType.LIVE_REPLAY or self.classifier.looks_like_live_replay(frame):
                    logger.info("leave_chat_for_home: Live Replay — waiting")
                    if self._sleep(3.0):
                        return False
                    continue
                if screen == ScreenType.HOME:
                    # Home but no Attack! chip — something (shop, info card, chat)
                    # probably still covers it. Nudge a few times before trusting HOME.
                    self._nudge_clear_home_overlays(frame)
                    home_nudges += 1
                    check = self.capture.screenshot()
                    if not foreground(check, self.classifier).blocked and self.attack_button_visible(check):
                        return True
                    if home_nudges >= 3:
                        logger.warning(
                            "Home classified but Attack! chip not found after {} nudges — proceeding",
                            home_nudges,
                        )
                        return True
                    continue
                if screen == ScreenType.DONATION_PANEL and self.donation_nav is not None:
                    self.donation_nav.close_donation_panel(frame)
                    if self._sleep(0.6):
                        return False
                    continue
                if screen == ScreenType.POPUP and self.donation_nav is not None:
                    self.donation_nav._dismiss_popup(frame)  # noqa: SLF001
                    if self._sleep(0.8):
                        return False
                    continue
                if screen == ScreenType.CLAN_CHAT:
                    # Orange ``<`` tab on the chat edge — NOT the same as open_chat.
                    if self.donation_nav is not None:
                        self.donation_nav.close_clan_chat(frame)
                    else:
                        self._close_clan_chat_fallback(frame)
                    if self._sleep(0.8):
                        return False
                    continue
                if screen in (
                    ScreenType.ATTACK_MENU,
                    ScreenType.MATCHMAKING,
                    ScreenType.BATTLE,
                    ScreenType.BATTLE_RESULTS,
                ):
                    self.return_home_from_attack()
                    if self._sleep(1.0):
                        return False
                    continue
                if screen == ScreenType.LOADING:
                    if self._sleep(1.5):
                        return False
                    continue
                # A transition or an unidentified panel cannot authorize a tap.
                if self._sleep(0.5):
                    return False
            logger.warning("Could not reach home before attack")
            frame = self.capture.screenshot()
            if foreground(frame, self.classifier).blocked or self.classifier._clan_chat_anchor_visible(frame):
                return False
            return self.attack_button_visible(frame) or (
                self.classify(frame, mode=BotMode.HOME) == ScreenType.HOME
            )
        finally:
            self.mode = BotMode.ATTACK if prev_mode == BotMode.ANY else prev_mode

    def _nudge_clear_home_overlays(self, frame: np.ndarray) -> None:
        """Tap empty village space so shop/info cards do not cover the Attack button."""
        if self._stopping() or self.classifier.looks_like_blocking_popup(frame):
            return
        h, w = frame.shape[:2]
        self.input.tap(int(w * 0.50), int(h * 0.28), jitter=2)
        self._sleep(0.35)

    def _close_clan_chat_fallback(self, frame: np.ndarray) -> None:
        """Close chat when donation Navigator is unavailable."""
        point = self.config.tap_points.get("close_chat")
        if point:
            self.input.tap(int(point[0]), int(point[1]), jitter=0)
            return
        h, w = frame.shape[:2]
        # Typical orange < tab on the right edge of an open chat panel.
        self.input.tap(int(w * 0.32), int(h * 0.48), jitter=0)

    def find_attack_button_candidates(self, frame: np.ndarray) -> list[tuple[int, int]]:
        """Few high-confidence Attack! taps — avoid long grids that re-close the menu."""
        h, w = frame.shape[:2]
        candidates: list[tuple[int, int]] = []

        blob = self._find_attack_button_blob(frame)
        if blob is not None:
            candidates.append(blob)

        scaled = self._scaled_point("attack_button", frame)
        if scaled:
            ax, ay = scaled
            if ax < w * 0.22 and ay > h * 0.75:
                candidates.append((ax, ay))
            else:
                logger.warning(
                    "Ignoring attack_button calib ({}, {}) — outside bottom-left Attack zone",
                    ax,
                    ay,
                )

        template = self.load_template("attack_button")
        if template is not None:
            match = self.matcher.find(
                frame,
                template,
                threshold=max(0.68, self.config.template_threshold - 0.14),
            )
            if match:
                candidates.append(match.center)

        for nx, ny in ((0.065, 0.90), (0.080, 0.88), (0.050, 0.92)):
            candidates.append((int(w * nx), int(h * ny)))

        cleaned: list[tuple[int, int]] = []
        seen: set[tuple[int, int]] = set()
        for x, y in candidates:
            x = int(max(4, min(w - 4, x)))
            y = int(max(4, min(h - 4, y)))
            key = (x // 14, y // 14)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append((x, y))
        return cleaned

    def _find_attack_button_blob(self, frame: np.ndarray) -> tuple[int, int] | None:
        """Find the large orange Attack! rectangle (map icon) in the bottom-left."""
        if self.classifier.find_direct_match_button(frame) is not None:
            return None
        h, w = frame.shape[:2]
        x0, x1 = 0, int(w * 0.15)
        y0, y1 = int(h * 0.78), h
        crop = frame[y0:y1, x0:x1]
        if crop.size == 0:
            return None

        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        warm = cv2.inRange(hsv, (5, 70, 70), (35, 255, 255))
        warm = cv2.morphologyEx(
            warm, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11))
        )
        warm = cv2.morphologyEx(
            warm, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        )
        contours, _ = cv2.findContours(warm, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return None

        best = None
        best_score = -1.0
        crop_h, crop_w = crop.shape[:2]
        min_area = crop_w * crop_h * 0.05
        for cnt in contours:
            area = float(cv2.contourArea(cnt))
            if area < min_area:
                continue
            bx, by, bw, bh = cv2.boundingRect(cnt)
            aspect = bw / max(1, bh)
            if aspect < 0.45 or aspect > 2.8:
                continue
            cx, cy = bx + bw / 2.0, by + bh / 2.0
            score = area + cy * 2.0 - cx * 0.5
            if score > best_score:
                best_score = score
                best = (int(x0 + cx), int(y0 + cy))
        return best

    def attack_button_visible(self, frame: np.ndarray) -> bool:
        return self._find_attack_button_blob(frame) is not None

    def _attack_menu_open(self, frame: np.ndarray, *, had_attack_chip: bool = False) -> bool:
        if self.classifier.find_direct_match_button(frame) is not None:
            return True
        if self.classifier.is_donation_panel(frame):
            return False
        full_screen = self.classifier.classify(frame, mode=BotMode.ANY)
        if full_screen in (ScreenType.CLAN_CHAT, ScreenType.LIVE_REPLAY):
            return False
        screen = self.classify(frame, mode=BotMode.ATTACK)
        if screen in (ScreenType.ATTACK_MENU, ScreenType.MATCHMAKING):
            return True
        if self.classifier._looks_like_attack_menu(frame):  # noqa: SLF001
            return True
        # Chip vanished after a tap — stop. Re-tapping closes the picker.
        if had_attack_chip and not self.attack_button_visible(frame):
            logger.info(
                "Attack! chip gone after tap (screen={}) — treating as menu open",
                screen.value,
            )
            return True
        return False

    def open_attack_menu(self) -> bool:
        frame = self.capture.screenshot()
        frame = self._close_confirmed_chat(frame)
        if frame is None:
            return False
        if self._attack_menu_open(frame):
            return True

        if not self.attack_button_visible(frame):
            logger.info("Attack! not visible yet — clearing chat/overlays")
            self.leave_chat_for_home(timeout=12.0)
            frame = self.capture.screenshot()
            frame = self._close_confirmed_chat(frame)
            if frame is None:
                return False
            if self._attack_menu_open(frame):
                return True

        had_chip = self.attack_button_visible(frame)
        candidates = self.find_attack_button_candidates(frame)
        touch = None
        try:
            touch = self.input.client.wm_size()
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "Trying {} Attack! candidate(s) (chip_visible={}, frame={}x{}, wm={})",
            len(candidates),
            had_chip,
            frame.shape[1],
            frame.shape[0],
            touch,
        )

        debug_dir = self.config.data_dir / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)

        for i, (x, y) in enumerate(candidates):
            if i == 0:
                marked = frame.copy()
                cv2.circle(marked, (x, y), 18, (0, 255, 255), 3)
                path = debug_dir / "attack_pre_tap.png"
                cv2.imwrite(str(path), marked)
                logger.info("Saved {}", path)

            logger.info("Trying Attack! at ({}, {})", x, y)
            self.input.tap(x, y, jitter=0)
            if self._sleep(1.6):
                return False
            check = self.capture.screenshot()
            cv2.imwrite(str(debug_dir / "attack_post_tap.png"), check)

            if foreground(check, self.classifier).blocked:
                return False
            if self._attack_menu_open(check, had_attack_chip=had_chip):
                logger.info("Attack menu opened after tap at ({}, {})", x, y)
                # Only remember this point when the menu is *positively* identified.
                # "Chip vanished" alone can mean a shop/chat overlay swallowed the tap;
                # caching that would poison every later Attack! tap this session.
                if self.classifier._looks_like_attack_menu(check) or self.classify(  # noqa: SLF001
                    check, mode=BotMode.ATTACK
                ) in (ScreenType.ATTACK_MENU, ScreenType.MATCHMAKING):
                    self.config.tap_points["attack_button"] = [x, y]
                return True

            if self.attack_button_visible(check):
                self._nudge_clear_home_overlays(check)
                frame = self.capture.screenshot()
                if foreground(frame, self.classifier).blocked:
                    return False
                had_chip = self.attack_button_visible(frame)
                continue

            logger.warning(
                "Attack! chip state unclear after tap at ({}, {}) screen={}",
                x,
                y,
                self.classify(check, mode=BotMode.ATTACK).value,
            )
            break

        logger.warning("Could not open Attack menu — see data/debug/attack_*.png")
        return False

    def _close_confirmed_chat(self, frame):
        """Return a fresh frame only after the calibrated drawer anchor clears."""
        if foreground(frame, self.classifier).blocked:
            return None
        if self.donation_nav is None or not self.classifier._clan_chat_anchor_visible(frame):
            return frame
        self.donation_nav.close_clan_chat(frame)
        if self._sleep(.8):
            return None
        fresh=self.capture.screenshot()
        if foreground(fresh, self.classifier).blocked or self.classifier._clan_chat_anchor_visible(fresh):
            logger.warning('Clan chat still covers Attack — refusing candidate taps')
            return None
        return fresh

    def start_unranked_battle(self, *, require_direct: bool = False) -> bool:
        """Open unranked, then confirm the visible army page before search."""
        if self._stopping():
            return False
        frame = self.capture.screenshot()
        if foreground(frame, self.classifier).blocked:
            return False
        direct = self.classifier.find_direct_match_button(frame)
        if direct is not None:
            logger.info("Unranked Find a Match — opening army confirmation")
            self.input.tap(*direct, jitter=0)
            return not self._sleep(1.0)
        if require_direct:
            logger.warning("Retained Find a Match control is no longer verified")
            return False
        if not self._tap_named("unranked_battle", frame):
            return False
        if self._sleep(1.0):
            return False
        if self.config.farm_direct_search:
            logger.info("Calibrated direct-search menu — skipping legacy Find a Match tap")
            return True
        if self.config.tap_points.get("find_match") or self.config.templates.get("find_match"):
            frame = self.capture.screenshot()
            if foreground(frame, self.classifier).blocked:
                return False
            self._tap_named("find_match", frame)
            if self._sleep(1.0):
                return False
        return True

    def battlefield_ready(self, frame) -> bool:
        from coc_bot.vision.battle_menu import battlefield_ready
        return battlefield_ready(frame, stop_check=self.stop_check)

    def wait_for_battle(self, timeout: float | None = None) -> bool:
        from coc_bot.attack.search_gold import collect_search_gold, gold_shortfall_close
        from coc_bot.vision.opponent_search import search_return_button
        from coc_bot.vision.battle_menu import army_confirmation_button, home_build_control_visible
        from coc_bot.vision.notices import panel_stamp, same_panel
        from coc_bot.vision.popups import fresh_pair

        self.match_failure_reason = None
        timeout = timeout if timeout is not None else float(self.config.farm_match_timeout_seconds)
        deadline = time.monotonic() + timeout
        last_screen = "unknown"
        army_taps = 0
        last_army_tap = 0.0
        home_frames = 0
        retried = False
        saved_popup = False
        while time.monotonic() < deadline:
            if self._stopping():
                logger.info("wait_for_battle: stop requested — aborting")
                return False
            frame = self.capture.screenshot()
            view = foreground(frame, self.classifier)
            if view.kind == 'connection':
                self.match_failure_reason = 'Connection lost while searching for an opponent'
                self._save_matchmaking_frame(frame, 'connection-lost')
                return False
            if view.kind == 'reload':
                self._save_matchmaking_frame(frame, 'reload')
                if self.donation_nav is not None:
                    self.donation_nav._dismiss_popup(frame)
                return False
            if not view.blocked and search_return_button(frame) is not None:
                last_screen = 'matchmaking'
                home_frames = 0
                if self._sleep(.6):
                    return False
                continue
            army_button = None if view.blocked else army_confirmation_button(frame, stop_check=self.stop_check)
            if self._stopping():
                return False
            if army_button is not None:
                home_frames = 0
                if army_taps < 2 and time.monotonic() - last_army_tap >= 5:
                    logger.info("Army confirmation verified — tapping Attack! at {}", army_button)
                    self.input.tap(*army_button, jitter=0)
                    army_taps += 1
                    last_army_tap = time.monotonic()
                if self._sleep(1.0):
                    return False
                continue
            screen = self.classify(frame, mode=BotMode.ATTACK)
            last_screen = screen.value
            if not view.blocked and self.battlefield_ready(frame):
                logger.info("Battlefield verified: independent combat controls visible (screen={})", screen.value)
                return True
            fee_candidate = (view.kind == 'clear' or view.kind == 'uncertain' and not view.name
                             or view.name == 'single_action')
            gold_close = gold_shortfall_close(frame) if screen == ScreenType.POPUP and fee_candidate else None
            if gold_close is not None:
                self._save_matchmaking_frame(frame, 'gold-shortfall')
                self.match_failure_reason = 'Not enough gold for matchmaking; gem offer skipped'
                stamp = panel_stamp(frame)
                fresh = self.capture.screenshot()
                if (not fresh_pair(self.capture, frame, fresh) or foreground(fresh, self.classifier) != view
                        or not same_panel(stamp, fresh) or gold_shortfall_close(fresh) != gold_close
                        or self._stopping()):
                    return False
                self.input.tap(*gold_close, jitter=0)
                logger.info('Matchmaking gold shortfall — closed gem offer')
                if self._sleep(.7) or retried or deadline - time.monotonic() < 25:
                    return False
                if not collect_search_gold(self):
                    logger.warning('Matchmaking blocked: no verified Gold Mine gain')
                    return False
                logger.info('Matchmaking gold collected — retrying once')
            elif view.blocked:
                if self.donation_nav is None or self.donation_nav._dismiss_popup(frame) is False:
                    return False
                if self._sleep(.6):
                    return False
                continue
            # The Attack chip alone can false-match the battlefield. Only two
            # consecutive village frames with the independent Build control
            # permit restarting a search that has returned to Home.
            if screen == ScreenType.HOME and self._attack_chip_on_home(frame) and home_build_control_visible(frame):
                home_frames += 1
            else:
                home_frames = 0
            if gold_close is not None or home_frames >= 2:
                if gold_close is None:
                    self._save_matchmaking_frame(frame, 'returned-home')
                    if self._stopping() or retried or deadline - time.monotonic() < 15:
                        logger.warning('Matchmaking ended at verified Home without an opponent')
                        return False
                    logger.warning('Matchmaking returned to verified Home — retrying once')
                retried = True
                self.match_failure_reason = None
                if not self.open_attack_menu() or not self.start_unranked_battle():
                    return False
                home_frames = army_taps = 0
                last_army_tap = 0.0
                continue
            if home_frames:
                if self._sleep(.6):
                    return False
                continue
            if screen == ScreenType.MATCHMAKING:
                logger.debug("wait_for_battle: still searching (matchmaking)")
                if self._sleep(0.6):
                    return False
                continue
            if screen == ScreenType.BATTLE_RESULTS or self.classifier._looks_like_battle_results(  # noqa: SLF001
                frame
            ):
                # Load screens often false-trigger results. Only abort when side
                # silhouettes look like a real finished fight.
                if self.classifier.looks_like_results_side_silhouettes(frame):
                    logger.warning(
                        "Saw battle results before deploy — opponent may have ended early"
                    )
                    return False
                logger.debug(
                    "Ignoring false battle_results during matchmaking (screen={})",
                    screen.value,
                )
                if self._sleep(0.6):
                    return False
                continue
            # Only treat as "returned home" when village chrome is actually visible.
            # A broad Attack-chip color match also fires on opponent scenery.
            # Wait through uncertain frames; only the positive battle gate can deploy.
            if screen == ScreenType.POPUP and self.donation_nav is not None:
                if not saved_popup:
                    self._save_matchmaking_frame(frame, 'popup')
                    saved_popup = True
                self.donation_nav._dismiss_popup(frame)  # noqa: SLF001
            logger.debug("wait_for_battle: screen={}", screen.value)
            if self._sleep(0.6):
                return False
        logger.warning("Matchmaking timed out after {}s (last_screen={})", timeout, last_screen)
        # Final peek — opponent may have loaded on the last tick.
        frame = self.capture.screenshot()
        if foreground(frame, self.classifier).blocked:
            return False
        if not self._stopping() and self.battlefield_ready(frame):
            logger.info("Battle field ready on final check")
            return True
        self._save_matchmaking_frame(frame, 'timeout')
        return False

    def _save_matchmaking_frame(self, frame, reason):
        try:
            folder = self.config.data_dir / 'debug'
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f'matchmaking-{reason}.png'
            if cv2.imwrite(str(path), frame):
                logger.info('Matchmaking diagnostic saved: {}', path)
        except (OSError, cv2.error) as exc:
            logger.debug('Could not save matchmaking diagnostic: {}', exc)

    def wait_for_battle_end(
        self,
        timeout: float | None = None,
        *,
        since: float | None = None,
        finish_after_star: bool = False,
    ) -> ScreenType:
        """
        Recognize results after deploy, keeping the original fixed-time fallback.
        Only this attack phase uses the conservative two-label detector. Generic
        classifier guesses cannot end an attack early.
        """
        total = timeout if timeout is not None else float(self.config.farm_battle_timeout_seconds)
        started = since if since is not None else time.time()
        remaining = max(0.0, total - (time.time() - started))
        logger.info(
            "Watching for battle results; timer fallback in {:.0f}s ({}s from first deploy)",
            remaining,
            int(total),
        )
        deadline = time.monotonic() + remaining
        previous = None
        previous_at = 0.0
        last_diagnostic_reason = None
        star_target = None
        star_attempted = False
        self.last_battle_end_reason = "watching"
        while deadline - time.monotonic() > 4.0:
            if self._stopping():
                return ScreenType.UNKNOWN
            # Same capture owner, bounded ADB time, no reconnect/retry loop.
            frame = self.capture.observe(timeout_seconds=min(3.0, deadline - time.monotonic() - 1),
                                         stop_check=self.stop_check)
            if self._stopping():
                return ScreenType.UNKNOWN
            view = foreground(frame, self.classifier)
            if view.kind == 'reload':
                if self.donation_nav is not None:
                    self.donation_nav._dismiss_popup(frame)
                self.last_battle_end_reason = "inactivity_disconnect"
                return ScreenType.POPUP
            if view.blocked:
                # A transient overlay breaks both confirmation sequences. Let
                # the battle run without pressing a control underneath it.
                previous = star_target = None
                if self._sleep(1.0):
                    return ScreenType.UNKNOWN
                continue
            target = self.battle_completion.detect(frame) if frame is not None else None
            reason = self.battle_completion.last_reason if frame is not None else "capture_unavailable"
            logger.debug("Battle end observation: {}", reason)
            if (target is None and frame is not None and reason != "missing_return_home"
                    and reason != last_diagnostic_reason):
                self._save_battle_end_frame(frame, "uncertain")
                last_diagnostic_reason = reason
            now = time.monotonic()
            if target is not None:
                stable = (previous is not None and now - previous_at >= 1.0
                          and max(abs(target[i] - previous[i]) for i in (0, 1))
                          < max(frame.shape[:2]) * .02)
                if stable:
                    if self._stopping():
                        return ScreenType.UNKNOWN
                    self.last_battle_end_reason = "results_confirmed"
                    self._save_battle_end_frame(frame, "confirmed")
                    logger.info("Battle results confirmed on two screenshots — Return Home at {}", target)
                    from coc_bot.vision import recorder

                    recorder.note_event("action_confirmed", action="battle_end", source="two_results_labels")
                    self.input.tap(*target, jitter=0)
                    if self._sleep(1.5):
                        return ScreenType.UNKNOWN
                    return ScreenType.BATTLE_RESULTS
                previous, previous_at = target, now
            else:
                previous = None
            if finish_after_star and not star_attempted:
                from coc_bot.attack.star_finish import finish_star_battle, starred_end_button

                candidate = starred_end_button(frame, self.stop_check) if frame is not None and target is None else None
                if candidate is not None and candidate == star_target and not self._stopping():
                    star_attempted = True
                    finish_star_battle(self, frame, candidate)
                star_target = candidate
            # Confirm a possible result promptly; otherwise poll at a modest
            # rate. Neither elapsed time nor a single frame proves completion.
            if self._sleep(min(1.0 if target is not None else 2.0,
                               max(0.0, deadline - time.monotonic()))):
                return ScreenType.UNKNOWN
        if self._sleep(max(0.0, deadline - time.monotonic())):
            return ScreenType.UNKNOWN

        if self._stopping():
            return ScreenType.UNKNOWN

        frame = self.capture.screenshot()
        if self._stopping():
            return ScreenType.UNKNOWN
        if foreground(frame, self.classifier).kind == 'reload':
            if self.donation_nav is not None:
                self.donation_nav._dismiss_popup(frame)
            self.last_battle_end_reason = "inactivity_disconnect"
            return ScreenType.POPUP
        if self.classifier.looks_like_blocking_popup(frame):
            # Return-home navigation will inspect the foreground on a new frame.
            self.last_battle_end_reason = "popup_obstructed"
            return ScreenType.POPUP
        self.last_battle_end_reason = "timer_fallback"
        self._save_battle_end_frame(frame, "fallback")
        if not star_attempted:
            logger.info("Battle timer done — forcing Return Home coordinates (no vision skip)")
            self._tap_return_home_coords(frame)
        if self._sleep(1.5):
            return ScreenType.UNKNOWN
        return ScreenType.BATTLE_RESULTS

    def _save_battle_end_frame(self, frame, reason):
        """Keep one diagnostic frame per outcome, never an unbounded recording."""
        try:
            folder = self.config.data_dir / "debug"
            folder.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(folder / ("battle-end-" + reason + ".png")), frame)
        except (OSError, cv2.error):
            logger.debug("Could not save battle-end diagnostic frame")

    def _tap_return_home_coords(self, frame: np.ndarray) -> bool:
        """Use the legacy timer fallback only on an unobstructed frame."""
        if self.classifier.looks_like_blocking_popup(frame) or self._stopping():
            return False
        point = self._scaled_point("return_home", frame)
        if point:
            logger.info("Tap return_home at ({}, {})", point[0], point[1])
            self.input.tap(point[0], point[1], jitter=0)
            return True
        h, w = frame.shape[:2]
        fx, fy = int(w * 0.50), int(h * 0.88)
        logger.info("return_home fallback tap ({}, {})", fx, fy)
        self.input.tap(fx, fy, jitter=0)
        return True

    def _return_overlay(self, frame):
        """Handle known Home notices before using any controls visible behind them."""
        from coc_bot.progression.home import recover_home_bonus, recover_home_overlay
        nav = self.donation_nav
        view = foreground(frame, self.classifier)
        if view.blocked:
            if nav is not None and recover_home_overlay(nav, frame, view=view):
                return "handled"
            logger.warning("Village covered by a popup — deferring to saved attack recovery")
            return "blocked"
        if nav is not None and recover_home_bonus(nav, frame):
            return "handled"
        return None

    def return_home_from_attack(self) -> bool:
        """
        After Return Home (or while leaving attack UI): only chase home village.

        Recover known interruptions and confirm village/chat anchors. Another
        Return Home tap requires matching native results labels on two frames.
        """
        auxiliary_recovery = AuxiliaryRecovery(self.classifier, self.input, self._stopping)
        for _ in range(16):
            if self._stopping():
                logger.info("return_home_from_attack: stop requested — aborting")
                return False
            frame = self.capture.screenshot()
            overlay = self._return_overlay(frame)
            if overlay == "blocked":
                return False
            if overlay == "handled":
                if self._sleep(.6):return False
                continue
            screen = self.classify(frame, mode=BotMode.ATTACK)

            from coc_bot.vision.battle_menu import reward_continue_button
            reward = reward_continue_button(frame, stop_check=self.stop_check)
            if self._stopping():
                return False
            if reward is not None:
                logger.info("Resource reward verified — tapping Continue at {}", reward)
                self.input.tap(*reward, jitter=0)
                if self._sleep(1.0):
                    return False
                continue

            if (screen in (ScreenType.SHOP, ScreenType.SETTINGS, ScreenType.CLASH_PASS, ScreenType.BUILD_MENU)
                    or (screen == ScreenType.UNKNOWN and self.classifier.auxiliary_page(frame) is not None)):
                if not auxiliary_recovery.close(frame) or self._sleep(0.6):
                    return False
                continue

            # Defense spectator — wait; do not tap Return Home / BACK.
            if screen == ScreenType.LIVE_REPLAY or self.classifier.looks_like_live_replay(frame):
                logger.info("return_home_from_attack: Live Replay — waiting for defense to end")
                if self._sleep(3.0):
                    return False
                continue

            # Android BACK mid-battle opens this — Cancel, never Okay / never BACK again.
            if self.classifier.looks_like_surrender_dialog(frame):
                cancel = self.classifier.find_surrender_cancel_button(frame)
                if cancel:
                    logger.info(
                        "Surrender dialog — tapping Cancel at ({}, {})",
                        cancel[0],
                        cancel[1],
                    )
                    self.input.tap(cancel[0], cancel[1], jitter=0)
                if self._sleep(1.0):
                    return False
                continue

            if screen == ScreenType.POPUP and self.donation_nav is not None:
                from coc_bot.progression.home import recover_home_overlay
                if not recover_home_overlay(self.donation_nav, frame):
                    return False
                if self._sleep(0.9):
                    return False
                continue

            # The dimmed opponent village can still trigger the Attack chip.
            # Only both results labels may override it, never a generic screen type.
            target = self.battle_completion.detect(frame)
            if target is not None:
                fresh = self.capture.screenshot()
                if (self._stopping() or not fresh_pair(self.capture, frame, fresh)
                        or foreground(fresh, self.classifier).blocked):
                    return False
                second = self.battle_completion.detect(fresh)
                if (self._stopping() or second is None
                        or max(abs(a-b) for a, b in zip(target, second)) > max(frame.shape[:2]) * .01):
                    return False
                logger.info('Return Home verified on two results frames at {}', second)
                self.input.tap(*second, jitter=0)
                if self._sleep(1.4):
                    return False
                continue

            if self._village_home_anchors_visible(frame) or screen in (
                ScreenType.HOME,
                ScreenType.CLAN_CHAT,
            ):
                if (
                    self.donation_nav is not None
                    and self.classifier.looks_like_blocking_popup(frame)
                ):
                    from coc_bot.progression.home import recover_home_overlay
                    if not recover_home_overlay(self.donation_nav, frame):
                        return False
                    if self._sleep(0.9):
                        return False
                    continue
                logger.info(
                    "Village visible (screen={}) — confirming via clan chat",
                    screen.value,
                )
                outcome = self._confirm_leave_via_clan_chat()
                if outcome == "confirmed":
                    return True
                if outcome in ("stopped", "blocked"):
                    return False
                if self._sleep(0.8):
                    return False
                continue

            if screen == ScreenType.ATTACK_MENU:
                self.input.back()
                if self._sleep(0.8):
                    return False
                continue

            if screen == ScreenType.MATCHMAKING:
                logger.info("return_home_from_attack: matchmaking — BACK to cancel search")
                self.input.back()
                if self._sleep(1.0):
                    return False
                continue

            # A generic results label can also describe a shop's green footer.
            # Never turn that label into a tap on unverified stored coordinates.
            logger.warning('Return Home control is unverified (screen={}); no recovery tap sent',screen.value)
            return False
        outcome = self._confirm_leave_via_clan_chat()
        return outcome == "confirmed"

    def _village_home_anchors_visible(self, frame) -> bool:
        """True when Attack! / open-chat / clan-chat UI says we are on the village."""
        if self._attack_chip_on_home(frame):
            return True
        if self.classifier._open_chat_icon_visible(frame):  # noqa: SLF001
            return True
        if self.classifier._clan_chat_anchor_visible(frame):  # noqa: SLF001
            return True
        return False

    def _attack_chip_on_home(self, frame) -> bool:
        """
        Attack! bottom-left chip — strong proof we are on the home village.

        Uses both the blob finder and the warm-color heuristic so a miss on one
        still reconsider home.
        """
        if self.attack_button_visible(frame):
            return True
        if self.classifier._home_attack_chip_visible(frame):  # noqa: SLF001
            return True
        if self.classifier._template_visible(frame, "attack_button"):  # noqa: SLF001
            return True
        return False

    def _confirm_leave_via_clan_chat(self, timeout: float = 12.0) -> str:
        """
        After Return Home: only look for home village, then open clan chat.

        Does not check battle-results / green CTA / battlefield heuristics — those
        false-trigger on the real home village and loop Return Home taps.

        Returns: confirmed | failed | stopped | blocked
        """
        from coc_bot.progression.home import destination_confirmed, ensure_home
        if not getattr(self.config, 'donation_enabled', True) and self.donation_nav is not None:
            return 'confirmed' if ensure_home(self.donation_nav, timeout) else ('stopped' if self._stopping() else 'unknown')
        if self.donation_nav is None:
            frame = self.capture.screenshot()
            if foreground(frame, self.classifier).blocked or self.classifier.auxiliary_page(frame) is not None:
                return "failed"
            if self._attack_chip_on_home(frame) or self._village_home_anchors_visible(frame):
                logger.info("Leave confirm (no donation nav) — Attack!/village anchors")
                return "confirmed"
            return "failed"

        deadline = time.time() + timeout
        opened_once = False
        auxiliary_recovery = AuxiliaryRecovery(self.classifier, self.input, self._stopping)
        while time.time() < deadline:
            if self._stopping():
                return "stopped"
            frame = self.capture.screenshot()
            overlay = self._return_overlay(frame)
            if overlay == "blocked":
                return "blocked"
            if overlay == "handled":
                if self._sleep(.6):return 'stopped'
                continue

            # A sequence of resource reveals can interrupt home confirmation.
            # Check each fresh frame before any village/chat anchors.
            from coc_bot.vision.battle_menu import reward_continue_button
            reward = reward_continue_button(frame, stop_check=self.stop_check)
            if self._stopping():
                return "stopped"
            if reward is not None:
                logger.info("Leave confirm: resource reward — tapping Continue at {}", reward)
                self.input.tap(*reward, jitter=0)
                if self._sleep(1.0):
                    return "stopped"
                continue

            if self.classifier.auxiliary_page(frame) is not None:
                if not auxiliary_recovery.close(frame):
                    return "stopped" if self._stopping() else "failed"
                if self._sleep(0.6):
                    return "stopped"
                continue

            if self.classifier._clan_chat_anchor_visible(frame):  # noqa: SLF001
                destination_confirmed(self.donation_nav)
                logger.info("Leave confirmed — clan chat is open")
                return "confirmed"

            screen = self.classify(frame, mode=BotMode.ATTACK)
            if screen == ScreenType.POPUP:
                from coc_bot.progression.home import recover_home_overlay
                if not recover_home_overlay(self.donation_nav, frame):
                    return "blocked"
                if self._sleep(0.9):
                    return "stopped"
                continue

            if screen == ScreenType.CLAN_CHAT:
                destination_confirmed(self.donation_nav)
                logger.info("Leave confirmed — clan chat is open")
                return "confirmed"

            # Home village only — open clan chat. Ignore results/battle labels.
            if self._attack_chip_on_home(frame) or self._village_home_anchors_visible(frame):
                logger.info(
                    "Leave confirm: home village visible — opening clan chat"
                )
                self.donation_nav._open_clan_chat(frame)  # noqa: SLF001
                opened_once = True
                if self._sleep(1.1):
                    return "stopped"
                continue

            if screen == ScreenType.HOME:
                logger.info("Leave confirm: screen=home — opening clan chat")
                self.donation_nav._open_clan_chat(frame)  # noqa: SLF001
                opened_once = True
                if self._sleep(1.1):
                    return "stopped"
                continue

            if opened_once:
                if self._sleep(0.6):
                    return "stopped"
            else:
                if self._sleep(0.8):
                    return "stopped"

        logger.warning("Leave confirm timed out — could not open clan chat")
        from coc_bot.vision import recorder

        recorder.note_event("return_home_confirm_failed")
        return "failed"
