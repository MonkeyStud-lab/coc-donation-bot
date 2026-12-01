from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from coc_bot.adb.capture import ScreenCapture
from coc_bot.adb.input import InputController
from coc_bot.attack.deployer import EdgeDeployer
from coc_bot.attack.navigator import AttackNavigator
from coc_bot.config import BotConfig
from coc_bot.donation.navigator import Navigator
from coc_bot.runtime.game_state import GameState, GameStateMachine
from coc_bot.stop import interrupted_sleep
from coc_bot.vision.matcher import TemplateMatcher
from coc_bot.vision.screens import BotMode, ScreenType


@dataclass(frozen=True)
class FarmResult:
    success: bool
    reason: str
    # True once troops were deployed — advances the auto-farm interval clock even
    # if leave/chat confirm fails (otherwise failures retry every fail-cooldown).
    counts_toward_interval: bool = False
    interval_recorded: bool = False


class AttackFarmer:
    """Orchestrate one unranked farm attack via the programmed deploy sequence."""

    def __init__(
        self,
        config: BotConfig,
        capture: ScreenCapture,
        input_ctrl: InputController,
        matcher: TemplateMatcher | None = None,
        donation_navigator: Navigator | None = None,
        game_state: GameStateMachine | None = None,
    ) -> None:
        self.config = config
        self.capture = capture
        self.input = input_ctrl
        self.matcher = matcher or TemplateMatcher(threshold=config.template_threshold)
        self.donation_nav = donation_navigator
        self.game_state = game_state
        self.attack_nav = AttackNavigator(
            config, capture, input_ctrl, self.matcher, donation_navigator
        )
        self.deployer = EdgeDeployer(config, input_ctrl)
        self.stop_check: Callable[[], bool] | None = None
        self._on_mode: Callable[[BotMode], None] | None = None
        self.tracker = None
        self.finish_after_star = False

    def _stopping(self) -> bool:
        return bool(self.stop_check and self.stop_check())

    def _sleep(self, seconds: float) -> bool:
        return interrupted_sleep(seconds, self.stop_check)

    def _stopped_mid_battle(self) -> FarmResult:
        """
        Stop was pressed after troops were deployed.

        We honour the stop immediately (no more taps), but the attack is still
        running in-game: say so loudly so the user knows to tap Return Home
        themselves once the battle timer ends.
        """
        logger.warning(
            "Stopped mid-battle — troops are deployed and the attack is still running in Clash. "
            "Tap Return Home in-game when it finishes (or press Start again to let the bot recover)."
        )
        return FarmResult(False, "stopped", counts_toward_interval=True)

    def _gs(self, state: GameState, reason: str) -> None:
        from coc_bot.attack.recovery import AttackCheckpoint
        checkpoint = AttackCheckpoint(self.config)
        phases = {GameState.ATTACK_MENU: 'attack_menu', GameState.MATCHMAKING: 'matchmaking',
                  GameState.IN_BATTLE: 'opponent', GameState.RETURNING_HOME: 'returning_home'}
        if state in phases:
            if state == GameState.ATTACK_MENU and checkpoint.load() is None:
                checkpoint.begin()
            else:
                checkpoint.update(phases[state], **({'entered_opponent':True} if state == GameState.IN_BATTLE else {}))
        if self.game_state is not None:
            self.game_state.transition(state, reason=reason)

    def _set_mode(self, mode: BotMode) -> None:
        self.attack_nav.mode = mode
        if self.donation_nav is not None:
            self.donation_nav.mode = mode
        if self._on_mode is not None:
            self._on_mode(mode)

    def run_one_attack(self) -> FarmResult:
        from dataclasses import replace
        from coc_bot.attack.planned_farmer import context
        from coc_bot.attack.recovery import AttackCheckpoint, recover_attack, finish_attack
        from coc_bot.runtime.screenshot_retention import prune_attack_diagnostics
        session = context(self)
        if recover_attack(session, tracker=self.tracker):
            return FarmResult(False, 'Interrupted attack recovered; no new attack started', interval_recorded=True)
        prune_attack_diagnostics(self.config.data_dir)
        try:
            result = self._run_one_attack()
            state = AttackCheckpoint(self.config).load()
            if state is not None and state['phase'] == 'home_confirmed' and not self._stopping():
                finish_attack(session, tracker=self.tracker)
                result = replace(result, interval_recorded=True)
            return result
        finally:
            prune_attack_diagnostics(self.config.data_dir)

    def _run_one_attack(self) -> FarmResult:
        if (getattr(self.config,'farm_engine','sequence')=='sequence' and
                (self.config.data_dir/'attack-planner/camera-legacy-blocked.json').exists()):
            return FarmResult(False,'The saved sequence camera changed. Restore its camera in Tools before using fixed taps.')
        if (getattr(self.config,'farm_engine','sequence')=='sequence' and
                (self.config.data_dir/'attack-planner/camera-pending.json').exists()):
            return FarmResult(False, 'Return home and use Attacks → Restore camera before the old sequence.')
        if not self.config.farm_calibrated:
            return FarmResult(False, "farm not calibrated (need attack_button, unranked_battle, return_home)")

        if getattr(self.config,'farm_engine','sequence') in ('planner','automatic'):
            from coc_bot.attack.planned_farmer import run_planned_attack
            return run_planned_attack(self,automatic=self.config.farm_engine=='automatic')

        from coc_bot.config import normalize_farm_deploy_sequence

        sequence = normalize_farm_deploy_sequence(self.config.farm_deploy_sequence)
        if not sequence.get("taps"):
            return FarmResult(
                False,
                "no farm deploy sequence — Setup → Farm → Deploy tap sequence",
            )

        logger.info(
            "Starting farm attack (sequence taps={}, side={}, pan_swipes={})",
            len(sequence["taps"]),
            sequence.get("side", self.config.farm_deploy_side),
            sequence.get("pan_swipes", self.config.farm_pan_swipes),
        )

        if self._stopping():
            return FarmResult(False, "stopped")

        # Leave chat with full classify, then lock to attack screens.
        self._set_mode(BotMode.HOME)
        self._gs(GameState.HOME, "leave chat for farm")
        if not self.attack_nav.leave_chat_for_home():
            if self._stopping():
                return FarmResult(False, "stopped")
            self._abort_to_chat()
            return FarmResult(False, "could not reach home")

        from coc_bot.attack.planned_farmer import context, restore_camera
        try:
            restore_camera(context(self))
        except ValueError as exc:
            return FarmResult(False,str(exc))

        if self._stopping():
            return FarmResult(False, "stopped")

        self._set_mode(BotMode.ATTACK)

        if self.donation_nav is not None:
            frame = self.capture.screenshot()
            if self.attack_nav.classifier.looks_like_blocking_popup(frame):
                self.donation_nav._dismiss_popup(frame)  # noqa: SLF001

        self._gs(GameState.ATTACK_MENU, "open Attack menu")
        if not self.attack_nav.open_attack_menu():
            if self._stopping():
                return FarmResult(False, "stopped")
            self._abort_to_chat()
            return FarmResult(False, "could not open Attack menu")

        if self._stopping():
            return FarmResult(False, "stopped")

        self._gs(GameState.MATCHMAKING, "start unranked Battle")
        if not self.attack_nav.start_unranked_battle():
            if self._stopping():
                return FarmResult(False, "stopped")
            self._abort_to_chat()
            return FarmResult(False, "could not start unranked Battle")

        if self._stopping():
            return FarmResult(False, "stopped")

        if not self.attack_nav.wait_for_battle():
            if self._stopping():
                return FarmResult(False, "stopped")
            frame = self.capture.screenshot()
            # Opponent may already be loaded even if wait_for_battle mis-timed.
            if (
                self.attack_nav.classifier.find_reload_game_button(frame) is None
                and self.attack_nav.battlefield_ready(frame)
            ):
                logger.warning(
                    "wait_for_battle returned false but battle is on screen — deploying anyway"
                )
            else:
                logger.warning("Did not reach battle field — aborting without deploy")
                # Keep the search checkpoint until its native cancel and Home
                # are verified. Changing phase here disables search recovery.
                from coc_bot.attack.recovery import recover_attack
                recover_attack(context(self), tracker=self.tracker)
                return FarmResult(False, self.attack_nav.match_failure_reason or "matchmaking timeout")

        self._gs(GameState.IN_BATTLE, "battlefield ready")
        if self._stopping():
            return FarmResult(False, "stopped")

        frame = self.capture.screenshot()
        if not self.attack_nav.battlefield_ready(frame):
            logger.warning("Deployment blocked: scout controls are not visible on the fresh frame")
            return FarmResult(False, "battlefield verification failed before deploy")
        if self._stopping():
            return FarmResult(False, "stopped")
        logger.info(
            "Opponent ready — replaying deploy sequence ({} taps, side={})",
            len(sequence["taps"]),
            sequence.get("side", self.config.farm_deploy_side),
        )
        # Timer starts when the first troop goes down (beginning of dump).
        deploy_started = time.time()
        from coc_bot.attack.recovery import AttackCheckpoint
        AttackCheckpoint(self.config).update('deploying', deployment_possible=True,
                                             first_attempt_at=deploy_started)
        taps = self.deployer.dump_army_along_edge(frame)
        AttackCheckpoint(self.config).update('deployment_finished')
        logger.info("Deploy finished — {} sequence taps", taps)
        if taps <= 0:
            if self._stopping():
                return FarmResult(False, "stopped")
            self._abort_to_chat()
            return FarmResult(False, "deploy sequence produced no taps")
        # From here on, this attempt counts toward the farm interval clock.

        if self._stopping():
            return self._stopped_mid_battle()

        # Confirm results visually, with the fixed battle window as fallback.
        # Leave confirmation still uses the existing home / clan-chat rules.
        end_screen = self.attack_nav.wait_for_battle_end(since=deploy_started)
        if self._stopping() or end_screen == ScreenType.UNKNOWN:
            return self._stopped_mid_battle()

        self._gs(GameState.BATTLE_RESULTS, self.attack_nav.last_battle_end_reason)
        logger.info("Confirming leave after battle ({}, screen={})",
                    self.attack_nav.last_battle_end_reason, end_screen.value)
        self._gs(GameState.RETURNING_HOME, "tap Return Home")
        if not self.attack_nav.return_home_from_attack():
            if self._stopping():
                return FarmResult(False, "stopped", counts_toward_interval=True)
            self._abort_to_chat()
            return FarmResult(
                False,
                "could not confirm home after Return Home tap",
                counts_toward_interval=True,
            )

        self._gs(GameState.HOME, "home confirmed after farm")
        if self._stopping():
            return FarmResult(False, "stopped", counts_toward_interval=True)

        # Star Bonus / news modals after Return Home — corner-tap dismiss.
        if self.donation_nav is not None:
            frame = self.capture.screenshot()
            if self.attack_nav.classifier.looks_like_blocking_popup(frame):
                logger.info("Dismissing post-farm popup before reopening chat")
                self.donation_nav._dismiss_popup(frame)  # noqa: SLF001
                if self._sleep(0.9):
                    return FarmResult(False, "stopped", counts_toward_interval=True)

        self._set_mode(BotMode.DONATE)
        if self.donation_nav is not None:
            ok = self.donation_nav.ensure_clan_chat()
            if self._stopping():
                return FarmResult(False, "stopped", counts_toward_interval=True)
            if not ok:
                return FarmResult(
                    False,
                    "attack finished but could not reopen clan chat",
                    counts_toward_interval=True,
                )

        self._gs(GameState.CLAN_CHAT, "farm success — chat open")
        AttackCheckpoint(self.config).update('home_confirmed')
        logger.info("Farm attack completed successfully")
        return FarmResult(True, "ok", counts_toward_interval=True)

    def _abort_to_chat(self) -> None:
        if self._stopping():
            return
        from coc_bot.vision import recorder

        recorder.note_event("farm_abort", phase=self.game_state.state.value if self.game_state else "unknown")
        self._gs(GameState.RECOVERING, "farm abort")
        try:
            self.attack_nav.return_home_from_attack()
        except Exception:  # noqa: BLE001
            logger.exception("return_home during farm abort failed")
        self._set_mode(BotMode.DONATE)
        if self.donation_nav is not None and not self._stopping():
            try:
                self.donation_nav.ensure_clan_chat()
            except Exception:  # noqa: BLE001
                logger.exception("ensure_clan_chat during farm abort failed")
        self._gs(GameState.CLAN_CHAT, "farm abort — chat open")
