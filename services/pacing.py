import random
import math
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Tuple
from browser.session import interruptible_wait, WaitInterruptionReason
from src.logger import logger


class PacingKind(str, Enum):
    ACTION = "action"
    PAGE_SETTLE = "page_settle"
    PRE_LIKE = "pre_like"
    POST_LIKE = "post_like"
    EXCLUDED_POST = "excluded_post"
    NEXT_POST = "next_post"
    PAUSE = "pause"


@dataclass
class PacingResult:
    kind: PacingKind
    seconds: float
    reason: WaitInterruptionReason = WaitInterruptionReason.COMPLETED

    @property
    def interrupted(self) -> bool:
        """하위 호환성: 작업 중지(STOPPED)인 경우에만 True 반환 (SKIPPED는 다음 작업 계속 진행)"""
        return self.reason == WaitInterruptionReason.STOPPED

    @property
    def stopped(self) -> bool:
        return self.reason == WaitInterruptionReason.STOPPED

    @property
    def skipped(self) -> bool:
        return self.reason == WaitInterruptionReason.SKIPPED

    @property
    def completed(self) -> bool:
        return self.reason == WaitInterruptionReason.COMPLETED


class PacingService:
    """
    모바일 피드 어시스턴트 작업 속도 조절(Pacing) 서비스
    - 모든 랜덤 시간 계산 및 interruptible 대기를 단일 모듈에서 총괄
    """
    def __init__(
        self,
        config,
        stop_event: Optional[threading.Event] = None,
        state_manager = None,
        pause_event: Optional[threading.Event] = None,
        skip_event: Optional[threading.Event] = None,
        run_control = None,
    ):
        self.config = config
        self.run_control = run_control
        self.stop_event = stop_event or (getattr(run_control, "stop_event", None))
        self.state_manager = state_manager
        self.pause_event = pause_event or (getattr(run_control, "pause_event", None))
        self.skip_event = skip_event or (getattr(run_control, "skip_event", None) or threading.Event())

    def interrupt(self):
        """대기 중인 페이싱 지연을 즉각 깨우고 다음 단계로 진행"""
        self.skip_event.set()

    def _range(self, min_key: str, max_key: str, default_min: float = 1.0, default_max: float = 2.5) -> Tuple[float, float]:
        def duration(key, default):
            try:
                value = float(self.config.get(key, default))
                if not math.isfinite(value):
                    raise ValueError("non-finite duration")
                return max(0.0, value)
            except (TypeError, ValueError):
                logger.log(f"[PACING][INVALID_CONFIG] {key}: 기본값 {default}초 사용", "WARNING")
                return default
        low = duration(min_key, default_min)
        high = duration(max_key, default_max)
        if high < low:
            low, high = high, low
        return low, high

    def _wait_internal(self, seconds: float, stage: str = "pacing") -> WaitInterruptionReason:
        if self.run_control and hasattr(self.run_control, "interruptible_wait"):
            return self.run_control.interruptible_wait(seconds, stage=stage)
        return interruptible_wait(self.stop_event, seconds, pause_event=self.pause_event, skip_event=self.skip_event)

    def wait_action(self) -> PacingResult:
        """글 진입 후 공감 전, 공감 후 댓글 열기 전 등 짧은 UI 동작 사이 대기"""
        if not self.config.get("pacing_enabled", True):
            reason = self._wait_internal(0.0, stage="pacing_action")
            return PacingResult(PacingKind.ACTION, 0.0, reason)
        if self.skip_event and self.skip_event.is_set():
            return PacingResult(PacingKind.ACTION, 0.0, WaitInterruptionReason.SKIPPED)

        low, high = self._range("action_delay_min", "action_delay_max", 1.0, 2.5)
        if high <= 0:
            reason = self._wait_internal(0.0, stage="pacing_action")
            return PacingResult(PacingKind.ACTION, 0.0, reason)

        seconds = round(random.uniform(low, high), 2)
        reason = self._wait_internal(seconds, stage="pacing_action")
        return PacingResult(PacingKind.ACTION, seconds, reason)

    def _wait_named(self, kind: PacingKind, min_key: str, max_key: str, default_min: float, default_max: float) -> PacingResult:
        if not self.config.get("pacing_enabled", True):
            reason = self._wait_internal(0.0, stage=f"pacing_{kind.value}")
            return PacingResult(kind, 0.0, reason)
        if self.skip_event and self.skip_event.is_set():
            return PacingResult(kind, 0.0, WaitInterruptionReason.SKIPPED)

        low, high = self._range(min_key, max_key, default_min, default_max)
        if high <= 0:
            reason = self._wait_internal(0.0, stage=f"pacing_{kind.value}")
            return PacingResult(kind, 0.0, reason)
        seconds = round(random.uniform(low, high), 2)
        reason = self._wait_internal(seconds, stage=f"pacing_{kind.value}")
        return PacingResult(kind, seconds, reason)

    def wait_page_settle(self) -> PacingResult:
        return self._wait_named(PacingKind.PAGE_SETTLE, "page_settle_min", "page_settle_max", 1.0, 2.0)

    def plan_pre_like_delay(self) -> float:
        """본문 확인 시점부터 실제 공감 mutation까지의 목표 지연시간을 1회 샘플링한다."""
        if not self.config.get("pacing_enabled", True):
            return 0.0
        low, high = self._range("pre_like_delay_min", "pre_like_delay_max", 5.0, 10.0)
        if high <= 0:
            return 0.0
        return round(random.uniform(low, high), 2)

    def wait_pre_like(self) -> PacingResult:
        # 하위 호환용. 신규 processor 경로는 plan_pre_like_delay()로 절대시각을 계획한다.
        return self._wait_named(PacingKind.PRE_LIKE, "pre_like_delay_min", "pre_like_delay_max", 5.0, 10.0)

    def wait_post_like(self) -> PacingResult:
        return self._wait_named(PacingKind.POST_LIKE, "post_like_delay_min", "post_like_delay_max", 2.0, 5.0)

    def wait_excluded_post(self) -> PacingResult:
        return self._wait_named(
            PacingKind.EXCLUDED_POST, "excluded_post_delay_min", "excluded_post_delay_max", 0.3, 0.8
        )

    def wait_next_post(self) -> PacingResult:
        """한 글 처리가 완료된 후 다음 글로 이동하기 전 대기"""
        if not self.config.get("pacing_enabled", True):
            reason = self._wait_internal(0.0, stage="pacing_next_post")
            return PacingResult(PacingKind.NEXT_POST, 0.0, reason)
        if self.skip_event and self.skip_event.is_set():
            return PacingResult(PacingKind.NEXT_POST, 0.0, WaitInterruptionReason.SKIPPED)

        low, high = self._range("next_post_delay_min", "next_post_delay_max", 2.0, 5.0)
        if high <= 0:
            reason = self._wait_internal(0.0, stage="pacing_next_post")
            return PacingResult(PacingKind.NEXT_POST, 0.0, reason)

        seconds = round(random.uniform(low, high), 2)
        if self.state_manager:
            from app.state import FeedState
            self.state_manager.update(new_state=FeedState.PACING, message=f"다음 글로 이동 전 대기 중... ({seconds:.1f}초)")

        logger.log(f"[PACING] 다음 글 진입 전 {seconds:.1f}초 대기...")
        reason = self._wait_internal(seconds, stage="pacing_next_post")
        if reason == WaitInterruptionReason.SKIPPED:
            self.skip_event.clear()
        return PacingResult(PacingKind.NEXT_POST, seconds, reason)

    def maybe_pause(self) -> Optional[PacingResult]:
        """일정 확률로 발생하는 안전한 긴 휴지(Pause)"""
        if not self.config.get("pacing_enabled", True) or not self.config.get("random_pause_enabled", True):
            return None
        if self.skip_event and self.skip_event.is_set():
            return PacingResult(PacingKind.PAUSE, 0.0, WaitInterruptionReason.SKIPPED)

        chance = float(self.config.get("random_pause_chance", 0.10))
        chance = max(0.0, min(1.0, chance))

        if random.random() >= chance:
            return None

        low, high = self._range("random_pause_min", "random_pause_max", 8.0, 20.0)
        if high <= 0:
            return None

        seconds = round(random.uniform(low, high), 1)
        if self.state_manager:
            from app.state import FeedState
            self.state_manager.update(new_state=FeedState.PAUSED, message=f"잠시 쉬는 중... ({seconds:.1f}초)")

        logger.log(f"☕ [PAUSE] 작업 간격 조정을 위해 {seconds:.1f}초 동안 잠시 대기합니다.")
        reason = self._wait_internal(seconds, stage="pacing_pause")
        if reason == WaitInterruptionReason.SKIPPED:
            self.skip_event.clear()
        return PacingResult(PacingKind.PAUSE, seconds, reason)

    def reset(self) -> None:
        """세션 종료 또는 리셋 시 상태 초기화"""
        self.skip_event.clear()
