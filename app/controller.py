import random
import re
import threading
import traceback
from typing import Optional, List, Set
from app.models import (
    FeedSourceType, FeedPost, PostProcessResult, LikeProcessResult, CommentProcessResult,
    CommentSubmitState, LikeState, PostActionPlan
)
from app.state import StateManager, FeedState
from app.errors import (
    UserStopRequestedError, FatalSessionError, RecoverablePostError,
    PostNavigationMismatchError, PostDOMContractError, BrowserDisconnectedError
)
from app.processor import PostProcessor, StopRequestedException
from app.run_control import RunControl, RunControlState
from app.policy import resolve_run_policy, RunMode
from app.feed_queue import FeedQueue
from app.feed_comment_policy import FeedCommentPolicy
from browser.session import BrowserSession, interruptible_wait
from naver.sources import NeighborFeedSource, RecommendationFeedSource, DirectUrlSource, TargetedSearchFeedSource, FeedSource
from naver.auth_guard import NaverAuthGuard
from services.config import ConfigService, resolve_comment_workflow
from services.history import HistoryStore
from services.pacing import PacingService
from services.clipboard_bridge import ClipboardCommandBridge
from services.blog_popularity import BlogPopularityService
from services.blog_neighbor_count import BlogNeighborCountService
from services.like_transaction import LikeCircuitBreaker
from services.buddy_list_collector import BuddyListCollector
from services.relationship_resolver import RelationshipResolver, RelationshipType
import time
from naver.comment_guard import (
    ServerCommentDuplicateGuard,
    CommentPresenceState,
    CommentPresenceResult,
)
from naver.interaction import CommentInteractionService
from naver.editor_adapter import MobileDOMResolver
from services.sampling_service import SamplingHistoryManager
from services.style_service import StylePlanService
from services.gemini_extension_bridge import GeminiExtensionBridge
from services.display_awake import DisplayAwakeGuard
from src.logger import logger


class FeedController:
    """
    모바일 피드 어시스턴트 메인 컨트롤러 (V13.3):
    - Pre-flight Login Guard: 비로그인 상태 작업 방지 (남의 조회수만 올려주는 헛돌기 차단)
    - 브라우저 세션 생명주기 및 Fatal/Recoverable 분리
    - FeedSource를 통한 포스트 디스커버리 (Card Gate 위임)
    - PostProcessor를 통한 개별 포스트 공감/Gemini댓글 생성/승인 처리
    - Detail Page Close 시 1회 재생성 재시도 및 Context Close 시 즉시 Fatal 중단
    - 멱등성 및 필터 건너뜀이 max_items 목표치를 소비하지 않도록 분리
    - Gemini 연결 사전 검증 (3초 grace 및 원인별 세분화)
    - PacingService를 통한 안전한 작업 간격 및 휴지 제어
    """
    def __init__(
        self,
        config: ConfigService,
        history: HistoryStore,
        state_mgr: Optional[StateManager] = None,
        stop_event: Optional[threading.Event] = None,
        command_bridge: Optional[ClipboardCommandBridge] = None,
        pause_event: Optional[threading.Event] = None,
        gemini_extension_bridge: Optional[GeminiExtensionBridge] = None,
        skip_event: Optional[threading.Event] = None,
        run_control: Optional[RunControl] = None,
    ):
        self.config_service = config
        if hasattr(config, "load") and callable(getattr(config, "load")):
            self.config = config.load()
        else:
            self.config = config
        self.history = history
        self.state_mgr = state_mgr or StateManager()
        self.stop_event = stop_event or threading.Event()
        self.pause_event = pause_event or threading.Event()
        self.skip_event = skip_event or threading.Event()
        self.command_bridge = command_bridge or ClipboardCommandBridge()
        self.gemini_extension_bridge = gemini_extension_bridge
        self.session: Optional[BrowserSession] = None
        self._display_awake = DisplayAwakeGuard()

        if run_control is not None:
            self.run_control = run_control
            self.stop_event = run_control.stop_event
            self.pause_event = run_control.pause_event
            self.skip_event = run_control.skip_event
        else:
            self.run_control = RunControl(
                stop_event=self.stop_event,
                pause_event=self.pause_event,
                skip_event=self.skip_event,
                state_manager=self.state_mgr,
            )
            self.stop_event = self.run_control.stop_event
            self.pause_event = self.run_control.pause_event
            self.skip_event = self.run_control.skip_event

        self.pacing = PacingService(
            self.config,
            stop_event=self.stop_event,
            state_manager=self.state_mgr,
            pause_event=self.pause_event,
            skip_event=self.skip_event,
            run_control=self.run_control,
        )
        self.sampling_manager = SamplingHistoryManager()
        self.campaign_id = self.config.get("campaign_id") or f"camp_{int(time.time())}"
        if self.config.get("campaign_id") != self.campaign_id:
            self.config["campaign_id"] = self.campaign_id
            if hasattr(self.config_service, "set"):
                try:
                    self.config_service.set("campaign_id", self.campaign_id)
                except Exception:
                    pass
        self._thread: Optional[threading.Thread] = None
        self.like_success_count = 0
        self.comment_submitted_count = 0
        self.skipped_count = 0
        self.failed_count = 0
        self.consecutive_gemini_failures = 0
        self.gemini_consecutive_failure_limit = int(self.config.get("gemini_consecutive_failure_limit", 3))

    @staticmethod
    def _register_effective_action(
        result: PostProcessResult,
        post: FeedPost,
        completed_post_keys: Set[str],
        max_items: int,
        comments_only: bool = False,
    ) -> bool:
        """
        댓글 모드에서는 이번 실행의 신규 등록만, 공감 전용 모드에서는 확인된 신규 공감만 센다.
        """
        comment = getattr(result, "comment_result", None)
        comment_done = bool(comment and comment.status == CommentSubmitState.SUBMITTED and not comment.already_present)
        like_done = FeedController._is_verified_new_like(getattr(result, "like_result", None))
        if post.key in completed_post_keys or not (comment_done or (like_done and not comments_only)):
            return False
        completed_post_keys.add(post.key)
        logger.log(
            f"  🎯 [PROGRESS] {'댓글 등록' if comments_only else '유효 처리'} {len(completed_post_keys)}/{max_items} "
            f"(댓글={'O' if comment_done else 'X'}, 공감={'O' if like_done else 'X'}) {post.key}"
        )
        return True

    @staticmethod
    def _is_verified_new_like(result: Optional[LikeProcessResult]) -> bool:
        return bool(result and result.action_taken and result.state_after == LikeState.LIKED)

    @staticmethod
    def _preserve_comment_result(current_result, post: FeedPost, error: Exception) -> CommentProcessResult:
        if current_result and current_result.post.key == post.key:
            comment = current_result.comment_result
            if comment.status in (CommentSubmitState.SUBMITTED, CommentSubmitState.SUBMISSION_UNKNOWN):
                return comment
        return CommentProcessResult(status=CommentSubmitState.FAILED, error=str(error))

    def _handle_post_result(self, result: PostProcessResult) -> None:
        """포스트 처리 결과에 따라 통계 및 Gemini 연속 실패 회로차단기를 갱신합니다."""
        raw_err = getattr(result.comment_result, "error", "")
        cmt_err = raw_err.lower() if isinstance(raw_err, str) else ""

        # Gemini 통신/연결 실패 판정 (자료 부족인 context_insufficient는 통신 실패에서 분리/제외)
        is_gemini_failure = False
        status = getattr(result.comment_result, "status", None)
        if cmt_err and status in (CommentSubmitState.FAILED, CommentSubmitState.SKIPPED):
            is_gemini_failure = cmt_err.startswith("gemini_failed") or cmt_err in (
                "failed", "timeout", "publish_rejected", "response_timeout", "extension_not_ready", "dom_unsupported", "runtime_busy"
            )

        if self._is_verified_new_like(result.like_result):
            self.like_success_count += 1

        gemini_generation_success = bool(
            (result.comment_result.status == CommentSubmitState.SUBMITTED and not result.comment_result.already_present)
            or (result.comment_result.draft_text and not is_gemini_failure and cmt_err != "context_insufficient")
        )

        if result.comment_result.status == CommentSubmitState.SUBMITTED:
            if not result.comment_result.already_present:
                self.comment_submitted_count += 1
                self.consecutive_gemini_failures = 0
        elif result.comment_result.status == CommentSubmitState.SUBMISSION_UNKNOWN:
            self.state_mgr.update(inc_submission_unknown=True)
        elif result.comment_result.status == CommentSubmitState.SKIPPED:
            self.skipped_count += 1
            # 랜덤 제외, 댓글 비활성, 사용자 스킵, 자료 부족은 실패 카운트를 초기화하지 않고 보존
            if gemini_generation_success:
                self.consecutive_gemini_failures = 0

        like_error = result.like_result.error
        non_failure_like_reasons = {
            "user_skipped", "user_skipped_pre_like", "stopped_pre_like",
            "low_confidence_skip", "low_confidence_precondition",
        }
        if is_gemini_failure or (like_error and like_error not in non_failure_like_reasons) or result.comment_result.status == CommentSubmitState.FAILED:
            self.failed_count += 1

        if is_gemini_failure:
            self.consecutive_gemini_failures += 1
            logger.log(f"  ⚠️ [CONTROLLER] Gemini 실패 카운트 증가: {self.consecutive_gemini_failures}/{self.gemini_consecutive_failure_limit} (오류: {cmt_err})")
            if self.consecutive_gemini_failures >= self.gemini_consecutive_failure_limit:
                logger.log(f"🚨 [CONTROLLER] Gemini 연결/생성이 {self.consecutive_gemini_failures}회 연속 실패하여 작업을 일시 정지합니다.", "ERROR")
                self.run_control.request_pause("gemini_circuit_breaker")
                self.pause_event.set()
                self.state_mgr.update(
                    new_state=FeedState.PAUSED,
                    pause_reason="gemini_circuit_breaker",
                    message=f"Gemini {self.consecutive_gemini_failures}회 연속 실패로 일시 정지됨. 네트워크 또는 확장 프로그램 상태를 확인 후 재개하세요."
                )

    def request_skip_current_post(self):
        """현재 처리 중인 글을 건너뛰고 다음 글로 즉시 이동"""
        self.run_control.request_skip()
        self.pacing.interrupt()
        if hasattr(self, "processor") and self.processor and getattr(self.processor, "gemini_extension_bridge", None):
            self.processor.gemini_extension_bridge.cancel_command()
        if self.command_bridge:
            self.command_bridge.send_skip_post()

    def run(self):
        self._run()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self.stop_event.clear()
        if self.pause_event:
            self.pause_event.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self.run_control.request_stop("user_stop")
        self.pacing.interrupt()
        if hasattr(self, "processor") and self.processor and getattr(self.processor, "gemini_extension_bridge", None):
            self.processor.gemini_extension_bridge.cancel_command()
        if self.session:
            self.session.close(reason="user_stop")
            self.session = None

    def recover_unconfirmed_submissions(self, page=None) -> int:
        """
        미확정(SUBMISSION_UNKNOWN) 상태로 남아있는 모든 포스트에 대해
        실제 네이버 서버 댓글 목록을 조회하여 상태를 복구(SUBMITTED 확정 또는 해제)합니다.
        """
        if not hasattr(self.history, "get_unconfirmed_posts"):
            return 0
        unconfirmed = self.history.get_unconfirmed_posts()
        if not isinstance(unconfirmed, dict) or not unconfirmed:
            return 0

        logger.log(f"🔍 [RECOVERY] 미확정(SUBMISSION_UNKNOWN) 포스트 {len(unconfirmed)}건에 대해 서버 검증 복구를 시작합니다...")
        resolved_count = 0
        allocated_page = False
        check_page = page

        try:
            if not check_page:
                if not self.session:
                    return 0
                check_page = self.session.get_detail_page()
                allocated_page = True

            unconfirmed_items = list(unconfirmed.items())
            for idx, (post_key, post_data) in enumerate(unconfirmed_items):
                if self.stop_event and self.stop_event.is_set():
                    break
                if self.run_control:
                    self.run_control.checkpoint("recovery_post")
                url = post_data.get("url")
                if not url:
                    continue
                expected_text = (post_data.get("comment", {}).get("submitted_text") or "").strip()
                logger.log(f"  🔍 [RECOVERY] ({idx + 1}/{len(unconfirmed_items)}) 대상 확인 중: {post_key} ({url})")
                try:
                    check_page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    if self.run_control:
                        self.run_control.checkpoint("recovery_comment_layer")
                    if self.pacing:
                        settle_res = self.pacing.wait_page_settle()
                        if settle_res.stopped or (self.stop_event and self.stop_event.is_set()):
                            break
                        act_res = self.pacing.wait_action()
                        if act_res.stopped or (self.stop_event and self.stop_event.is_set()):
                            break
                    open_ok, open_reason = CommentInteractionService.open_comment_layer(check_page, self.stop_event)
                    if not open_ok:
                        logger.log(f"  ⚠️ [RECOVERY] 댓글 레이어 오픈 불가({open_reason}) -> 미확정 격리 유지: {post_key}")
                    else:
                        editor_context = MobileDOMResolver.get_comment_editor_context(check_page)
                        presence_frame = editor_context["frame"] if editor_context else check_page
                        pres = ServerCommentDuplicateGuard.scan_page_for_my_comment(
                            presence_frame,
                            stop_event=self.stop_event,
                            expected_text=expected_text
                        )
                        if pres.state == CommentPresenceState.PRESENT:
                            logger.log(f"  ✅ [RECOVERY] 서버 목록에서 본인 댓글이 확인되었습니다 -> SUBMITTED로 확정: {post_key}")
                            self.history.resolve_unconfirmed_post(post_key, CommentSubmitState.SUBMITTED)
                            resolved_count += 1
                        elif pres.state == CommentPresenceState.ABSENT and pres.list_complete:
                            logger.log(f"  ℹ️ [RECOVERY] 서버 목록에 댓글이 없음이 확인되었습니다 -> 미확정 해제 및 재시도 허용: {post_key}")
                            self.history.clear_unconfirmed_post(post_key)
                            resolved_count += 1
                        else:
                            logger.log(f"  ⚠️ [RECOVERY] 댓글 상태 불완전(UNKNOWN) -> 중복 방지를 위해 미확정 격리 유지: {post_key}")
                except StopRequestedException:
                    raise
                except Exception as rec_err:
                    logger.log(f"  ⚠️ [RECOVERY] {post_key} 검증 중 예외 발생: {rec_err}", "WARNING")

                if idx < len(unconfirmed_items) - 1 and self.pacing:
                    p_res = self.pacing.wait_next_post()
                    if p_res.stopped or (self.stop_event and self.stop_event.is_set()):
                        break
                    p_pause = self.pacing.maybe_pause()
                    if p_pause and (p_pause.stopped or (self.stop_event and self.stop_event.is_set())):
                        break
        finally:
            if allocated_page and check_page:
                try:
                    check_page.close()
                except Exception:
                    pass
        return resolved_count

    def pause(self, reason: str = "user_manual_pause"):
        self.run_control.request_pause(reason)

    def resume(self):
        self.run_control.request_resume()

    def _run(self):
        if hasattr(self.config_service, "load") and callable(getattr(self.config_service, "load")):
            loaded = self.config_service.load()
            self.config = loaded if isinstance(loaded, dict) else self.config_service
        else:
            self.config = self.config_service

        policy = resolve_run_policy(self.config)
        source_type = policy.source_type
        max_items = int(self.config.get("max_feed_items", 20))
        like_enabled = policy.effective_like_enabled
        cfg_dict = self.config.data if hasattr(self.config, "data") else (self.config if isinstance(self.config, dict) else {})
        comment_workflow = resolve_comment_workflow(cfg_dict)
        comment_enabled = policy.effective_comment_enabled
        auto_comment_submit_enabled = comment_workflow.effective_auto_submit_enabled if not policy.is_sweep_mode else False
        auto_comment_chance = comment_workflow.chance
        comment_template = str(self.config.get("comment_template", ""))
        secret_comment = bool(self.config.get("secret_comment", False))
        auto_comment_delay_min = float(self.config.get("auto_comment_delay_min", 3.0))
        auto_comment_delay_max = float(self.config.get("auto_comment_delay_max", 6.0))
        direct_urls = self.config.get("direct_urls", [])

        ai_clipboard_enabled = bool(self.config.get("ai_clipboard_enabled", True))
        ai_context_max_chars = int(self.config.get("ai_context_max_chars", 700))
        ai_prompt_style = str(self.config.get("ai_prompt_style", "warm_short"))

        gemini_browser_mode = str(self.config.get("gemini_browser_mode", "extension_existing_chrome"))
        gemini_web_enabled = bool(self.config.get("gemini_web_enabled", True)) if not policy.is_sweep_mode else False
        gemini_mode = str(self.config.get("gemini_mode", "new"))
        gemini_custom_url = str(self.config.get("gemini_custom_url", "https://gemini.google.com/app"))
        gemini_url = gemini_custom_url if (gemini_mode == "custom" and gemini_custom_url) else "https://gemini.google.com/app"

        neighbor_mutual_only = policy.neighbor_mutual_only
        neighbor_like_sweep_mode = policy.is_sweep_mode

        if neighbor_like_sweep_mode:
            logger.log("  ⚡ [NEIGHBOR_SWEEP] 서로이웃 공감 훑기 모드 활성화: 서로이웃만 강제(mutual_only=True), 댓글/Gemini 작업 비활성화 (Like-only)")

        # [RUN_CONFIG] 실행 환경 스냅샷 로깅 (이웃 새글/직접입력일 때는 탐색 카테고리/토픽필터 n/a 표시)
        discovery_cats = self.config.get("discovery_categories", ["FOOD", "CAFE", "PARENTING", "LIVING", "TRAVEL", "LIFESTYLE"])
        is_discovery_source = source_type in (FeedSourceType.TARGETED_SEARCH, FeedSourceType.RECOMMENDATION)
        if source_type == FeedSourceType.RECOMMENDATION:
            log_cats = "맛집 (fallback=푸드)"
        elif is_discovery_source:
            log_cats = ",".join(discovery_cats)
        else:
            log_cats = "n/a (neighbor mode)"
        log_topic_filter = str(self.config.get("topic_filter_enabled", True)) if is_discovery_source else "n/a (neighbor mode)"

        from services.runtime_contract import get_runtime_versions_summary
        ver_summary = get_runtime_versions_summary(cfg_dict)

        # 추천피드 이웃수 상한 (0/None = 필터 OFF). 서로이웃/검색/직접 입력에는 적용하지 않는다.
        rec_neighbor_max = self.config.get("recommendation_neighbor_count_max")
        try:
            rec_neighbor_max = int(rec_neighbor_max) if rec_neighbor_max is not None else None
            if rec_neighbor_max is not None and rec_neighbor_max < 0:
                rec_neighbor_max = 0
        except (ValueError, TypeError):
            rec_neighbor_max = None
        rec_neighbor_filter_enabled = bool(
            source_type == FeedSourceType.RECOMMENDATION
            and rec_neighbor_max is not None
            and rec_neighbor_max > 0
        )

        logger.log(
            f"[RUN_CONFIG]\n"
            f"python_commit={ver_summary['python_commit']}\n"
            f"extension_build={ver_summary['extension_build']}\n"
            f"config_version={ver_summary['config_version']}\n"
            f"source={source_type.value}\n"
            f"categories={log_cats}\n"
            f"max_items={max_items}\n"
            f"like_enabled={like_enabled}\n"
            f"comment_enabled={comment_enabled} (mode={comment_workflow.mode.value})\n"
            f"auto_comment_submit={auto_comment_submit_enabled} (chance={auto_comment_chance})\n"
            f"topic_filter={log_topic_filter}\n"
            f"like_threshold={self.config.get('like_count_skip_threshold', 999)}\n"
            f"visitor_threshold={self.config.get('daily_visitor_skip_threshold', 10000)}\n"
            f"gemini_enabled={gemini_web_enabled}\n"
            f"gemini_mode={gemini_browser_mode}\n"
            f"neighbor_count_filter={rec_neighbor_filter_enabled}\n"
            f"neighbor_count_max={rec_neighbor_max if rec_neighbor_max is not None else 0}\n"
            f"neighbor_count_unknown_policy=skip\n"
            f"neighbor_count_source=detail_then_profile\n"
            f"eligibility_stage=card+detail\n"
            f"eligibility_scope=whole_post\n"
            f"python_dirty={ver_summary.get('python_dirty', 'unknown')}"
        )

        if source_type != FeedSourceType.RECOVERY and comment_enabled and gemini_web_enabled and gemini_browser_mode == "extension_existing_chrome":
            if self.gemini_extension_bridge:
                preflight = self.gemini_extension_bridge.await_ready(timeout=6.0, stop_event=self.stop_event)
                if not preflight.ready:
                    detail = f"{preflight.status}: {preflight.message}" if preflight.message else preflight.status
                    self.state_mgr.update(new_state=FeedState.ERROR, message=f"Gemini 확장 연결 실패: {detail}")
                    logger.log(f"[GEMINI][PREFLIGHT] 피드 시작 차단: {detail}", "ERROR")
                    return

        BlogPopularityService.clear_cache()
        BlogNeighborCountService.clear_cache()
        LikeCircuitBreaker.reset()

        self.state_mgr.reset(total_targets=max_items)
        self.state_mgr.update(new_state=FeedState.STARTING_BROWSER, message="브라우저 세션 시작 중...")

        self.session = BrowserSession(headless=False, stop_event=self.stop_event)
        final_close_reason = "completed"

        try:
            if comment_enabled:
                self._display_awake.start()
            self.run_control.checkpoint("before_browser_start")
            self.session.start()

            is_logged_in, missing_cookies = NaverAuthGuard.check_login_cookies(self.session.context)
            if not is_logged_in:
                err_msg = "네이버 로그인이 필요합니다."
                self.state_mgr.update(new_state=FeedState.ERROR, message=err_msg)
                logger.log("❌ [LOGIN_REQUIRED] 네이버 로그인이 필요합니다.", "ERROR")
                return

            unconf = self.history.get_unconfirmed_posts() if hasattr(self.history, "get_unconfirmed_posts") else None
            if source_type == FeedSourceType.RECOVERY:
                if isinstance(unconf, dict) and unconf:
                    self.state_mgr.update(message=f"미확정 댓글 복구 모드 실행 중... ({len(unconf)}건)")
                    resolved = self.recover_unconfirmed_submissions()
                    logger.log(f"✅ [RECOVERY_MODE] 미확정 복구 완료: 대상 {len(unconf)}건 중 {resolved}건 처리")
                else:
                    logger.log("ℹ️ [RECOVERY_MODE] 복구할 미확정(SUBMISSION_UNKNOWN) 포스트가 없습니다.")
                self.state_mgr.update(new_state=FeedState.COMPLETED, message="미확정 댓글 복구 모드 완료")
                return

            if (
                bool(self.config.get("recover_unconfirmed_on_startup", False))
                and source_type != FeedSourceType.RECOMMENDATION
                and comment_enabled
                and isinstance(unconf, dict)
                and unconf
            ):
                self.state_mgr.update(message="미확정 댓글 서버 상태 복구 확인 중...")
                self.recover_unconfirmed_submissions()

            feed_page = self.session.get_feed_page()
            gemini_page = self.session.get_gemini_page() if (gemini_web_enabled and gemini_browser_mode == "managed_playwright") else None
            visitor_lookup_needed = bool(
                (like_enabled or source_type == FeedSourceType.RECOMMENDATION)
                and not (source_type == FeedSourceType.NEIGHBOR and neighbor_like_sweep_mode)
                and self.config.get("daily_visitor_guard_enabled", True)
            )
            # 추천피드 이웃수 필터는 일 방문자 가드 OFF 상태에서도 프로필 조회 페이지가 필요하다
            stats_page_needed = visitor_lookup_needed or rec_neighbor_filter_enabled
            stats_page = self.session.get_stats_page() if stats_page_needed else None

            self.state_mgr.update(new_state=FeedState.OPENING_SOURCE, message=f"피드 소스({source_type.value}) 접속 중...")

            # max_items = 실제 댓글 등록/공감 성공 목표 수. 스킵/가드 제외/실패 글은 목표를 소모하지 않으므로
            # 후보 탐색 한도(max_candidate_scan)를 넉넉히 잡고, 소스도 같은 한도까지 탐색하게 한다.
            max_candidate_scan = (
                max(max_items * 15, 100)
                if (source_type == FeedSourceType.NEIGHBOR and neighbor_mutual_only)
                else max(max_items * 30, 300) if source_type == FeedSourceType.RECOMMENDATION
                else max(max_items * 5, 50)
            )
            # 추천 피드는 스킵/가드 제외가 이어져도 목표 달성까지 계속 탐색한다(로딩 정체 허용 횟수 확대).
            stall_limit = 30 if source_type == FeedSourceType.RECOMMENDATION else 6

            source: FeedSource
            if source_type == FeedSourceType.NEIGHBOR:
                source = NeighborFeedSource(
                    feed_page, max_items=max_candidate_scan, stop_event=self.stop_event,
                    pause_event=self.pause_event, run_control=self.run_control,
                )
            elif source_type == FeedSourceType.TARGETED_SEARCH:
                source = TargetedSearchFeedSource(
                    feed_page,
                    max_items=max_candidate_scan,
                    stop_event=self.stop_event,
                    enabled_categories=discovery_cats,
                    custom_queries=self.config.get("custom_discovery_queries", []),
                    posts_per_query=int(self.config.get("posts_per_query", 3))
                )
            elif source_type == FeedSourceType.RECOMMENDATION:
                source = RecommendationFeedSource(
                    feed_page,
                    max_items=max_candidate_scan,
                    stop_event=self.stop_event,
                    pause_event=self.pause_event,
                    run_control=self.run_control,
                )
            else:
                source = DirectUrlSource(direct_urls)

            source.open()

            # 2. Post Processor 준비 (체크포인트 콜백 주입)
            processor = PostProcessor(
                config=self.config,
                like_enabled=like_enabled,
                comment_enabled=comment_enabled,
                comment_template=comment_template,
                secret_comment=secret_comment,
                ai_clipboard_enabled=ai_clipboard_enabled,
                ai_context_max_chars=ai_context_max_chars,
                ai_prompt_style=ai_prompt_style,
                gemini_browser_mode=gemini_browser_mode,
                gemini_web_enabled=gemini_web_enabled,
                gemini_url=gemini_url,
                gemini_page=gemini_page,
                stats_page=stats_page,
                pacing_service=self.pacing,
                command_bridge=self.command_bridge,
                state_manager=self.state_mgr,
                stop_event=self.stop_event,
                pause_event=self.pause_event,
                gemini_extension_bridge=self.gemini_extension_bridge,
                session=self.session,
                on_like_committed=self.history.record_like_checkpoint,
                on_comment_committed=self.history.record_comment_checkpoint,
                skip_event=self.skip_event,
                auto_comment_submit_enabled=auto_comment_submit_enabled,
                auto_comment_chance=auto_comment_chance,
                auto_comment_delay_min=auto_comment_delay_min,
                auto_comment_delay_max=auto_comment_delay_max,
                history_store=self.history,
                run_control=self.run_control,
            )

            mutual_blog_ids: Set[str] = set()
            if source_type == FeedSourceType.NEIGHBOR and neighbor_mutual_only:
                my_b_id = str(self.config.get("my_blog_id", "")).strip().lower()
                relationship_page = self.session.get_detail_page()

                if not my_b_id:
                    try:
                        relationship_page.goto("https://admin.blog.naver.com/BuddyListManage.naver", wait_until="domcontentloaded", timeout=15000)
                        cur_url = relationship_page.url or ""
                        match = re.search(r"[?&]blogId=([A-Za-z0-9_-]+)", cur_url, re.I)
                        if match:
                            my_b_id = match.group(1).lower()
                            self.config["my_blog_id"] = my_b_id
                            logger.log(f"  🔍 [NEIGHBOR_GUARD] 관리 페이지에서 내 blogId 감지: {my_b_id}")
                    except Exception as e:
                        logger.log(f"  ⚠️ [NEIGHBOR_GUARD] 내 blogId 자동 감지 실패: {e}", "WARNING")

                if not my_b_id:
                    logger.log("❌ [NEIGHBOR_GUARD] 서로이웃 목록을 수집할 blogId를 확인할 수 없습니다 (설정 또는 로그인 필요).", "ERROR")
                    self.state_mgr.update(new_state=FeedState.ERROR, message="서로이웃 목록 확인 실패 (blogId 확인 불가)")
                    return

                self.state_mgr.update(message="서로이웃 목록 확인 중 (BuddyListManage)...")
                buddy_result = BuddyListCollector.collect_all_buddies(
                    page=relationship_page,
                    blog_id=my_b_id,
                    stop_event=self.stop_event,
                )

                relationship_resolver = RelationshipResolver(buddy_result)

                blocked, block_reason = relationship_resolver.is_execution_blocked()
                if blocked:
                    logger.log(f"❌ [NEIGHBOR_GUARD] 서로이웃 목록 판독 불완전/실패: reason={block_reason}. 작업을 중단합니다.", "ERROR")
                    self.state_mgr.update(new_state=FeedState.ERROR, message=f"서로이웃 목록 확인 실패 ({block_reason})")
                    return

                mutual_blog_ids = relationship_resolver.get_mutual_blog_ids()
                summary = relationship_resolver.get_summary()
                logger.log(f"✅ [NEIGHBOR_GUARD] 서로이웃 목록 수집 완료: 총 {len(mutual_blog_ids)}명 확보 (total={summary['total']}, mutual={summary['mutual']}, non_mutual={summary['non_mutual']}, unknown={summary['unknown']})")

                if len(mutual_blog_ids) == 0:
                    logger.log("ℹ️ [NEIGHBOR_GUARD] 판독된 서로이웃이 0명입니다 (NO_ELIGIBLE_MUTUAL_NEIGHBORS). 피드 작업을 정상 종료합니다.")
                    self.state_mgr.update(new_state=FeedState.COMPLETED, message="서로이웃 0명 (NO_ELIGIBLE_MUTUAL_NEIGHBORS)")
                    return

            seen_candidate_keys: Set[str] = set()
            attempted_post_keys: Set[str] = set()
            completed_post_keys: Set[str] = set()
            comment_policy = FeedCommentPolicy(self.config.get("comment_blog_limit", 2))
            completion_reason = None
            target_label = "댓글 등록" if comment_enabled else "신규 공감"
            self.like_success_count = 0
            self.comment_submitted_count = 0
            self.skipped_count = 0
            self.failed_count = 0
            self.consecutive_gemini_failures = 0
            scroll_attempts = 0

            neighbor_cards_scanned = 0
            neighbor_non_mutual_skipped = 0
            neighbor_mutual_processed = 0
            neighbor_already_liked = 0
            neighbor_new_likes = 0
            neighbor_unknown_state = 0
            sweep_consecutive_already_liked = 0

            feed_queue = FeedQueue()
            consecutive_identical_error_count = 0
            last_unexpected_error = ""

            logger.log("==================================================")
            logger.log(f"🤖 [ASSISTANT] 피드 작업 시작 (목표: {target_label} {max_items}개 / 후보 탐색 한도 {max_candidate_scan}개)")
            logger.log(f"[COMMENT_POLICY] perBlogLimit={comment_policy.blog_limit} previousCommentBoundary=disabled previousComments=statistics_only target={'comments' if comment_enabled else 'likes'}")

            # 3. 디스커버리 및 순차 큐 처리 루프
            while (
                len(completed_post_keys) < max_items
                and (not feed_queue.is_empty() or len(seen_candidate_keys) < max_candidate_scan)
                and not self.stop_event.is_set()
            ):
                if feed_queue.is_empty():
                    self.run_control.checkpoint("before_feed_discovery")
                    self.state_mgr.update(new_state=FeedState.DISCOVERING, message="피드 목록에서 게시글 탐색 중...")
                    discovered = source.discover_posts()

                    new_posts = [p for p in discovered if p.key not in seen_candidate_keys]
                    new_posts = new_posts[:max_candidate_scan - len(seen_candidate_keys)]

                    if not new_posts:
                        if source.is_exhausted():
                            logger.log("[FEED] 소스 탐색 한도 또는 후보 목록 끝에 도달했습니다.")
                            break
                        if scroll_attempts > stall_limit:
                            completion_reason = "feed_loading_stalled"
                            logger.log(f"[FEED][LOADING_STALLED] 추가 로딩 {scroll_attempts}회 후에도 미탐색 후보 없음. 이전 댓글 {len(comment_policy.previous_comment_keys)}개는 집계만 합니다; 새글 부재로 단정하지 않습니다.", "WARNING")
                            break

                        if feed_queue.can_scroll():
                            self.run_control.checkpoint("before_scroll")
                            self.state_mgr.update(new_state=FeedState.LOADING_MORE, message="피드 스크롤하여 추가 글 로드 중...")
                            loaded = source.load_more()
                            self.run_control.checkpoint("after_scroll")
                            scroll_attempts += 1
                            if not loaded:
                                completion_reason = "feed_load_failed"
                                logger.log("[FEED][LOAD_FAILED] 추가 피드 로딩에 실패했습니다. 새글 부재로 단정하지 않습니다.", "WARNING")
                                break
                            continue
                        else:
                            break

                    scroll_attempts = 0
                    for p in new_posts:
                        seen_candidate_keys.add(p.key)
                        self.state_mgr.update(inc_candidate=True)
                    feed_queue.push(new_posts)

                post = feed_queue.pop()
                if not post:
                    continue

                feed_queue.set_active(post.key)
                try:
                    if len(completed_post_keys) >= max_items or self.stop_event.is_set():
                        break

                    self.run_control.checkpoint("before_post_candidate")

                    # P0-7: 서로이웃이 아니면 상세 글에 들어가기 전에 즉시 스킵
                    if source_type == FeedSourceType.NEIGHBOR and neighbor_mutual_only:
                        neighbor_cards_scanned += 1
                        post_b_id = (getattr(post, "blog_id", "") or "").strip().lower()
                        rel = relationship_resolver.resolve(post_b_id) if 'relationship_resolver' in locals() else None
                        if not rel or rel.rel_type == RelationshipType.UNKNOWN:
                            neighbor_non_mutual_skipped += 1
                            if neighbor_like_sweep_mode:
                                sweep_consecutive_already_liked = 0
                            logger.log(f"  ⏭️ [NEIGHBOR_GUARD][SKIP_UNKNOWN] post={post.key} blog={post_b_id} reason={rel.evidence if rel else 'unresolved'}")
                            continue
                        if rel.rel_type == RelationshipType.NON_MUTUAL:
                            neighbor_non_mutual_skipped += 1
                            # Confirmed NON_MUTUAL: streak unchanged
                            logger.log(f"  ⏭️ [NEIGHBOR_GUARD][SKIP_NON_MUTUAL] blog={post_b_id} post={post.key} reason=not_mutual ({rel.evidence})")
                            continue
                        neighbor_mutual_processed += 1

                    # 컴포넌트 레벨 멱등성 검사 (Like와 Comment 독립 판단)
                    is_local_liked = (self.history.is_liked(post.key) is True)
                    is_local_commented = (self.history.is_comment_submitted(post.key) is True)
                    is_local_unconfirmed = (self.history.is_comment_unconfirmed(post.key) is True) if hasattr(self.history, "is_comment_unconfirmed") else False

                    # 등록 결과 불명(SUBMISSION_UNKNOWN) 상태인 포스트의 재확인 및 복구 절차
                    if source_type != FeedSourceType.RECOMMENDATION and is_local_unconfirmed and comment_enabled:
                        logger.log(f"  🔍 [RECOVERY] 이전 실행 미확정(SUBMISSION_UNKNOWN) 포스트 감지: {post.key}. 본인 댓글 존재 여부를 서버에서 재확인합니다...")
                        try:
                            check_page = self.session.get_detail_page()
                            self.run_control.checkpoint("before_comment_recovery_goto")
                            check_page.goto(post.url, wait_until="domcontentloaded", timeout=15000)
                            self.run_control.checkpoint("before_comment_recovery_open")
                            open_ok, open_reason = CommentInteractionService.open_comment_layer(check_page, self.stop_event)
                            self.run_control.checkpoint("after_comment_recovery_open")
                            if open_ok:
                                editor_context = MobileDOMResolver.get_comment_editor_context(check_page)
                                presence_frame = editor_context["frame"] if editor_context else check_page
                                pres = ServerCommentDuplicateGuard.scan_page_for_my_comment(presence_frame, stop_event=self.stop_event)
                                self.run_control.checkpoint("after_comment_recovery_scan")
                                if pres.state == CommentPresenceState.PRESENT:
                                    logger.log(f"  ✅ [RECOVERY] 서버 목록에서 본인 댓글이 확인되었습니다 -> SUBMITTED로 상태 확정: {post.key}")
                                    self.history.resolve_unconfirmed_post(post.key, CommentSubmitState.SUBMITTED)
                                    is_local_commented = True
                                    is_local_unconfirmed = False
                                elif pres.state == CommentPresenceState.ABSENT and pres.list_complete:
                                    logger.log(f"  ℹ️ [RECOVERY] 서버 목록에 댓글이 확실히 없음이 확인되었습니다 -> 미확정 해제 및 재시도 허용: {post.key}")
                                    self.history.clear_unconfirmed_post(post.key)
                                    is_local_unconfirmed = False
                                else:
                                    logger.log(f"  ⚠️ [RECOVERY] 댓글 상태 판정 불가(UNKNOWN) -> 중복 방지를 위해 미확정 격리를 유지합니다: {post.key}")
                            else:
                                logger.log(f"  ⚠️ [RECOVERY] 댓글 레이어 준비 실패({open_reason}) -> 미확정 격리 유지: {post.key}")
                        except StopRequestedException:
                            raise
                        except Exception as rec_err:
                            logger.log(f"  ⚠️ [RECOVERY] 미확정 상태 재확인 중 예외: {rec_err}", "WARNING")

                    if comment_enabled and is_local_commented:
                        comment_policy.observe_previous(post)
                        logger.log(f"[FEED][PREVIOUS_COMMENT] post={post.key} distinct={len(comment_policy.previous_comment_keys)} action=skip_comment_only")

                    if source_type == FeedSourceType.NEIGHBOR and neighbor_like_sweep_mode:
                        should_like = True
                    else:
                        should_like = like_enabled and not is_local_liked
                    should_comment = comment_enabled and not is_local_commented and not is_local_unconfirmed
                    if should_comment and not comment_policy.can_comment(post):
                        should_comment = False
                        logger.log(f"[COMMENT][BLOG_RUN_LIMIT] blog={comment_policy.blog_id(post)} post={post.key} limit={comment_policy.blog_limit}; 댓글만 제외, 공감은 별도 처리")

                    if not should_like and not should_comment:
                        if is_local_unconfirmed:
                            logger.log(f"  🛑 [IDEMPOTENT] 등록 결과 불명(SUBMISSION_UNKNOWN) 상태의 글이므로 중복 등록 방지를 위해 댓글 작성을 건너뜁니다: {post.key}")
                        else:
                            logger.log(f"  ⏭️ [IDEMPOTENT] 필요한 작업 없음: {post.key} liked={is_local_liked} commented={is_local_commented} blog_comment_limit={not comment_policy.can_comment(post)}")
                        continue

                    # 실제 처리 진입 대상 카운트 등록
                    if source_type != FeedSourceType.RECOMMENDATION:
                        attempted_post_keys.add(post.key)

                    sample_selected = None
                    sample_roll = None
                    if should_comment and auto_comment_submit_enabled:
                        account_id = self.config.get("my_blog_id") or "default_user"
                        sample_selected, sample_roll = self.sampling_manager.get_or_create_sample(
                            campaign_id=self.campaign_id,
                            account_id=account_id,
                            post_key=post.key,
                            chance=auto_comment_chance,
                        )
                        if sample_selected:
                            self.state_mgr.update(inc_sampled_in=True)
                        else:
                            self.state_mgr.update(inc_sampled_out=True)

                    effective_post_comment = should_comment
                    if should_comment and auto_comment_submit_enabled and sample_selected is False:
                        effective_post_comment = False

                    # If neither like nor comment is needed on this post, skip detail page navigation entirely!
                    if not should_like and not effective_post_comment:
                        roll_str = f"{sample_roll:.2f}" if sample_roll is not None else "n/a"
                        logger.log(f"  ⏭️ [SAMPLING] 공감 불필요 및 랜덤 댓글 제외 대상({post.key}, roll={roll_str}) -> 상세 페이지 진입을 건너뜁니다.")
                        skipped_result = PostProcessResult(
                            post=post,
                            like_result=LikeProcessResult(action_taken=False, state_after=LikeState.UNKNOWN),
                            comment_result=CommentProcessResult(status=CommentSubmitState.SKIPPED, error="random_chance_skipped")
                        )
                        self.history.record_result(skipped_result)
                        self._handle_post_result(skipped_result)
                        if self.state_mgr:
                            if processor and post.key not in processor._processed_post_keys:
                                processor._processed_post_keys.add(post.key)
                                self.state_mgr.update(inc_processed=True, inc_skip=True)
                            else:
                                self.state_mgr.update(inc_skip=True)
                        continue

                    recent_comments = self.history.get_recent_submitted_comments(5)
                    applied_preset = self.config.get("comment_style_preset", "community")
                    style_plan = StylePlanService.select_style_plan(
                        post_key=post.key,
                        recent_comments=recent_comments,
                        preset=applied_preset,
                    )
                    logger.log(f"  🎨 [STYLE] 최종 적용 프리셋: {applied_preset} | StylePlan: {style_plan}")

                    action_plan = PostActionPlan(
                        process_like=should_like,
                        process_comment=effective_post_comment,
                        local_like_recorded=is_local_liked,
                        local_comment_recorded=is_local_commented,
                        comment_sample_selected=sample_selected,
                        comment_sample_roll=sample_roll,
                        style_plan=style_plan,
                    )

                    # 매 글 처리마다 살아있는 detail_page 획득
                    try:
                        detail_page = self.session.get_detail_page()
                    except BrowserDisconnectedError as bde:
                        logger.log(f"💥 [CONTROLLER] 세션 종료 감지: {bde}", "ERROR")
                        final_close_reason = "fatal_error"
                        raise

                    # 개별 포스트 오류 격리 (Per-Post Error Boundary) & 단일 페이지 복구 재시도
                    result: Optional[PostProcessResult] = None
                    result_handled = False
                    try:
                        result = processor.process(detail_page, post, action_plan=action_plan)
                        if source_type == FeedSourceType.RECOMMENDATION and result.eligibility and result.eligibility.allowed:
                            attempted_post_keys.add(post.key)
                        consecutive_identical_error_count = 0
                        last_unexpected_error = ""
                        self.history.record_result(result)
                        self._handle_post_result(result)
                        result_handled = True

                        if source_type == FeedSourceType.NEIGHBOR and neighbor_mutual_only:
                            if hasattr(result, "like_result") and result.like_result:
                                if result.like_result.state_before == LikeState.LIKED:
                                    neighbor_already_liked += 1
                                elif result.like_result.action_taken and result.like_result.state_after == LikeState.LIKED:
                                    neighbor_new_likes += 1
                                elif result.like_result.error == "low_confidence_skip" or result.like_result.state_after == LikeState.UNKNOWN:
                                    neighbor_unknown_state += 1

                        if neighbor_like_sweep_mode:
                            state_before = getattr(result.like_result, "state_before", None) if hasattr(result, "like_result") and result.like_result else None
                            if state_before == LikeState.LIKED:
                                sweep_consecutive_already_liked += 1
                                logger.log(f"  ❤️ [SWEEP_STREAK] 연속 기존 공감 확인: {sweep_consecutive_already_liked}/{policy.sweep_stop_consecutive_liked} ({post.key})")
                                if sweep_consecutive_already_liked >= policy.sweep_stop_consecutive_liked:
                                    logger.log(f"  🛑 [SWEEP] {policy.sweep_stop_consecutive_liked}연속 이미 공감 완료된 글 감지 -> 피드 훑기를 즉시 정상 종료합니다. (SWEEP_CONSECUTIVE_ALREADY_LIKED_4)")
                                    final_close_reason = "SWEEP_CONSECUTIVE_ALREADY_LIKED_4"
                                    break
                            elif state_before == LikeState.NOT_LIKED:
                                sweep_consecutive_already_liked = 0
                                logger.log(f"  🤍 [SWEEP_STREAK] 미공감 글 관측 -> 연속 카운트 초기화 (0/{policy.sweep_stop_consecutive_liked})")
                            else:
                                sweep_consecutive_already_liked = 0
                                logger.log(f"  ⚠️ [SWEEP_STREAK] 공감 상태 불명 -> 연속 카운트 초기화 (0/{policy.sweep_stop_consecutive_liked})")

                        self.run_control.checkpoint("after_post_process")
                    except StopRequestedException:
                        final_close_reason = "user_stop"
                        raise
                    except FatalSessionError:
                        final_close_reason = "fatal_error"
                        raise
                    except RecoverablePostError as rpe:
                        if getattr(rpe, "reason", "") == "page_closed":
                            logger.log(f"  🔄 [SESSION] 상세 페이지 재생성 후 1회 재시도 ({post.key})...")
                            try:
                                detail_page = self.session.get_detail_page()
                                result = processor.process(detail_page, post, action_plan=action_plan)
                                if source_type == FeedSourceType.RECOMMENDATION and result.eligibility and result.eligibility.allowed:
                                    attempted_post_keys.add(post.key)
                                consecutive_identical_error_count = 0
                                last_unexpected_error = ""
                                self.history.record_result(result)
                                self._handle_post_result(result)
                                result_handled = True
                                if neighbor_like_sweep_mode:
                                    state_before = getattr(result.like_result, "state_before", None) if hasattr(result, "like_result") and result.like_result else None
                                    if state_before == LikeState.LIKED:
                                        sweep_consecutive_already_liked += 1
                                        if sweep_consecutive_already_liked >= policy.sweep_stop_consecutive_liked:
                                            final_close_reason = "SWEEP_CONSECUTIVE_ALREADY_LIKED_4"
                                            break
                                    elif state_before == LikeState.NOT_LIKED:
                                        sweep_consecutive_already_liked = 0
                                    else:
                                        sweep_consecutive_already_liked = 0
                                self.run_control.checkpoint("after_post_process")
                            except (StopRequestedException, FatalSessionError):
                                raise
                            except Exception as rpe2:
                                stage = getattr(processor, "current_stage", "unknown")
                                post_key = getattr(processor, "current_post_key", post.key)
                                rid = getattr(processor, "current_request_id", "none")
                                logger.log(f"  ⚠️ [POST_RECOVERABLE] 재시도 후 글 처리 오류 격리 stage={stage} post_key={post_key} request_id={rid}: {rpe2}", "WARNING")
                                preserved_like = LikeProcessResult(state_before=LikeState.UNKNOWN, action_taken=False, state_after=LikeState.UNKNOWN, error=str(rpe2))
                                curr_res = getattr(processor, "current_result", None)
                                if curr_res and curr_res.post.key == post.key and getattr(curr_res, "like_result", None):
                                    cand_like = curr_res.like_result
                                    if cand_like.state_before != LikeState.UNKNOWN or cand_like.action_taken or cand_like.state_after != LikeState.UNKNOWN:
                                        preserved_like = cand_like
                                failed_res = PostProcessResult(
                                    post=post,
                                    like_result=preserved_like,
                                    eligibility=getattr(curr_res, "eligibility", None),
                                    comment_result=self._preserve_comment_result(curr_res, post, rpe2)
                                )
                                self.history.record_result(failed_res)
                                self._handle_post_result(failed_res)
                                result_handled = True
                                result = failed_res
                        else:
                            stage = getattr(processor, "current_stage", "unknown")
                            post_key = getattr(processor, "current_post_key", post.key)
                            rid = getattr(processor, "current_request_id", "none")
                            logger.log(f"  ⚠️ [POST_RECOVERABLE] 글 처리 오류 격리 stage={stage} post_key={post_key} request_id={rid}: {rpe}", "WARNING")
                            preserved_like = LikeProcessResult(state_before=LikeState.UNKNOWN, action_taken=False, state_after=LikeState.UNKNOWN, error=str(rpe))
                            curr_res = getattr(processor, "current_result", None)
                            if curr_res and curr_res.post.key == post.key and getattr(curr_res, "like_result", None):
                                cand_like = curr_res.like_result
                                if cand_like.state_before != LikeState.UNKNOWN or cand_like.action_taken or cand_like.state_after != LikeState.UNKNOWN:
                                    preserved_like = cand_like
                            failed_res = PostProcessResult(
                                post=post,
                                like_result=preserved_like,
                                eligibility=getattr(curr_res, "eligibility", None),
                                comment_result=self._preserve_comment_result(curr_res, post, rpe)
                            )
                            self.history.record_result(failed_res)
                            self._handle_post_result(failed_res)
                            result_handled = True
                            result = failed_res

                            # RecoverablePostError 서킷 브레이커:
                            # page_closed 아닌 RPE가 동일 시그니처로 3회 연속 발생하면 루프를 차단합니다.
                            rpe_signature = f"{type(rpe).__name__}:{getattr(rpe, 'reason', '')}:{stage}"
                            if rpe_signature == last_unexpected_error:
                                consecutive_identical_error_count += 1
                            else:
                                last_unexpected_error = rpe_signature
                                consecutive_identical_error_count = 1
                            if consecutive_identical_error_count >= 3:
                                logger.log(
                                    f"  🛑 [CIRCUIT_BREAKER] 동일 RecoverablePostError 3회 연속 발생 ({rpe_signature}) ->"
                                    f" 무한 루프 방지를 위해 피드 처리를 중단합니다.",
                                    "ERROR"
                                )
                                final_close_reason = "consecutive_identical_error_3"
                                break
                            continue
                    except Exception as pe:
                        stage = getattr(processor, "current_stage", "unknown")
                        post_key = getattr(processor, "current_post_key", post.key)
                        rid = getattr(processor, "current_request_id", "none")
                        tb_str = traceback.format_exc()
                        logger.log(
                            f"  ⚠️ [POST_ERROR] 글 처리 예기치 않은 오류 격리 stage={stage} post_key={post_key} request_id={rid}: {pe}\n{tb_str}",
                            "WARNING"
                        )
                        preserved_like = LikeProcessResult(state_before=LikeState.UNKNOWN, action_taken=False, state_after=LikeState.UNKNOWN, error=str(pe))
                        curr_res = getattr(processor, "current_result", None)
                        if curr_res and curr_res.post.key == post.key and getattr(curr_res, "like_result", None):
                            cand_like = curr_res.like_result
                            if cand_like.state_before != LikeState.UNKNOWN or cand_like.action_taken or cand_like.state_after != LikeState.UNKNOWN:
                                preserved_like = cand_like
                        failed_res = PostProcessResult(
                            post=post,
                            like_result=preserved_like,
                            eligibility=getattr(curr_res, "eligibility", None),
                            comment_result=self._preserve_comment_result(curr_res, post, pe)
                        )
                        self.history.record_result(failed_res)
                        self._handle_post_result(failed_res)
                        result_handled = True
                        result = failed_res

                        err_signature = f"{type(pe).__name__}:{stage}:{str(pe).splitlines()[0] if str(pe) else ''}"
                        if err_signature == last_unexpected_error:
                            consecutive_identical_error_count += 1
                        else:
                            last_unexpected_error = err_signature
                            consecutive_identical_error_count = 1

                        if consecutive_identical_error_count >= 3:
                            logger.log(
                                f"  🛑 [CIRCUIT_BREAKER] 동일 예외 3회 연속 발생 ({err_signature}) -> 무한 루프 방지를 위해 피드 처리를 중단합니다.",
                                "ERROR"
                            )
                            final_close_reason = "consecutive_identical_error_3"
                            break
                    finally:
                        completed_result = result or getattr(processor, "current_result", None)
                        current_result = getattr(processor, "current_result", None)
                        if current_result and current_result.post.key == post.key and current_result.comment_result.status == CommentSubmitState.SUBMISSION_UNKNOWN:
                            comment_policy.record_result(current_result)
                        if completed_result and completed_result.post.key == post.key:
                            if not result_handled and (
                                self._is_verified_new_like(completed_result.like_result)
                                or completed_result.comment_result.status in (CommentSubmitState.SUBMITTED, CommentSubmitState.SUBMISSION_UNKNOWN)
                            ):
                                try:
                                    self.history.record_result(completed_result)
                                except Exception as history_error:
                                    logger.log(f"[HISTORY] 중단 직전 확정 결과 기록 실패: {history_error}", "WARNING")
                                self._handle_post_result(completed_result)
                            comment_policy.record_result(completed_result)
                            self._register_effective_action(completed_result, post, completed_post_keys, max_items, comments_only=comment_enabled)
                        if source_type == FeedSourceType.RECOMMENDATION:
                            current_result = getattr(processor, "current_result", None)
                            eligibility = getattr(current_result, "eligibility", None)
                            if current_result and current_result.post.key == post.key and eligibility and eligibility.allowed:
                                attempted_post_keys.add(post.key)

                    if self.stop_event.is_set():
                        final_close_reason = "user_stop"
                        break

                    if final_close_reason in ("SWEEP_CONSECUTIVE_ALREADY_LIKED_4", "consecutive_identical_error_3"):
                        break

                    # 4. 다음 글로 넘어가기 전 Pacing 대기 및 Random Pause
                    comment_res = getattr(result, "comment_result", None) if result else None
                    like_res = getattr(result, "like_result", None) if result else None
                    is_user_skipped = (
                        (self.skip_event and self.skip_event.is_set()) or
                        (getattr(comment_res, "status", None) == CommentSubmitState.SKIPPED and
                         getattr(comment_res, "error", "") in (
                             "user_skipped", "user_skip", "user_skipped_during_gemini_generation",
                             "user_skipped_during_open", "user_skipped_during_settle", "user_skipped_during_like"
                         )) or
                        getattr(like_res, "error", "") == "user_skipped"
                    )

                    if is_user_skipped:
                        logger.log("  ⏭️ [PACING] 사용자 스킵 요청 감지 -> 다음 글 진입 전 대기 및 휴식을 생략하고 즉시 이동합니다.")
                        self.skip_event.clear()
                    else:
                        eligibility = getattr(result, "eligibility", None) if result else None
                        like_acted = bool(getattr(like_res, "action_taken", False))
                        guard_excluded = eligibility and not eligibility.allowed
                        error = str(getattr(comment_res, "error", "") or "")
                        excluded = (
                            (guard_excluded or error.startswith("topic_blocked:"))
                            and not like_acted
                            and getattr(comment_res, "status", None) in (CommentSubmitState.NONE, CommentSubmitState.SKIPPED)
                        )
                        if excluded:
                            p_res = self.pacing.wait_excluded_post()
                            logger.log(
                                f"[PACING][GUARD_EXCLUDED] reason={eligibility.reason if guard_excluded else error} "
                                f"planned={p_res.seconds:.2f}s"
                            )
                        else:
                            p_res = self.pacing.wait_next_post()
                        if p_res.stopped or (self.stop_event and self.stop_event.is_set()):
                            final_close_reason = "user_stop"
                            break
                        if p_res.skipped:
                            logger.log("  ⏭️ [PACING] 사용자가 다음 글 진입 전 대기를 건너뛰었습니다.")
                            self.skip_event.clear()
                        elif not excluded:
                            p_pause = self.pacing.maybe_pause()
                            if p_pause and (p_pause.stopped or (self.stop_event and self.stop_event.is_set())):
                                final_close_reason = "user_stop"
                                break
                            if p_pause and p_pause.skipped:
                                logger.log("  ⏭️ [PACING] 사용자가 휴식 대기를 건너뛰었습니다.")
                                self.skip_event.clear()
                finally:
                    feed_queue.set_active(None)

                if final_close_reason in ("SWEEP_CONSECUTIVE_ALREADY_LIKED_4", "consecutive_identical_error_3"):
                    break

            if (
                source_type == FeedSourceType.RECOMMENDATION
                and hasattr(source, "examined_keys")
            ):
                guard_service = processor.post_eligibility_service
                decisions = list(guard_service.decisions.values())
                logger.log(
                    f"[RECOMMENDATION_GUARD_SUMMARY] blogsQueried={len(guard_service.reader.lookup_blogs)} "
                    f"profileNavigations={guard_service.reader.navigation_count} cacheHits={guard_service.reader.cache_hits} "
                    f"allowed={sum(d.allowed for d in decisions)} excluded={sum(not d.allowed for d in decisions)} "
                    f"candidateScan={len(source.examined_keys)}/{max_candidate_scan}"
                )

            if self.stop_event.is_set():
                self.state_mgr.update(new_state=FeedState.STOPPED, message="사용자에 의해 작업이 중지되었습니다.")
                logger.log("⏹ [ASSISTANT] 사용자 요청으로 작업 중지 완료.", "WARNING")
                final_close_reason = "user_stop"
            elif final_close_reason == "SWEEP_CONSECUTIVE_ALREADY_LIKED_4":
                self.state_mgr.update(
                    new_state=FeedState.COMPLETED,
                    message=f"이웃 공감 훑기 완료: {policy.sweep_stop_consecutive_liked}연속 기존 공감 감지로 정상 종료 (SWEEP_CONSECUTIVE_ALREADY_LIKED_4)"
                )
                logger.log(
                    f"✅ [SWEEP] {policy.sweep_stop_consecutive_liked}연속 기존 공감 글 감지로 공감 훑기 정상 종료!\n"
                    f"  - 처리 포스트: {len(attempted_post_keys)}개\n"
                    f"  - 신규 공감: {neighbor_new_likes}개\n"
                    f"  - 기존 공감: {neighbor_already_liked}개\n"
                )
            elif final_close_reason == "consecutive_identical_error_3":
                self.state_mgr.update(
                    new_state=FeedState.ERROR,
                    message="동일 예외 3회 연속 발생으로 작업 중단 (회로 차단)"
                )
                logger.log("🛑 [ASSISTANT] 동일 예외 3회 연속 발생으로 회로 차단되어 중단되었습니다.", "ERROR")
            else:
                st = self.state_mgr.get_state() if self.state_mgr else None
                sampled_in = st.sampled_in_count if st else 0
                sampled_out = st.sampled_out_count if st else 0
                gen_success = st.generated_success_count if st else 0
                sub_unknown = st.submission_unknown_count if st else 0
                completion_reason = (
                    "target_reached" if len(completed_post_keys) >= max_items else
                    "scan_limit" if len(seen_candidate_keys) >= max_candidate_scan or (
                        hasattr(source, "examined_keys") and len(source.examined_keys) >= max_candidate_scan
                    ) else completion_reason or "candidates_exhausted"
                )
                loading_error = completion_reason in ("feed_loading_stalled", "feed_load_failed")
                target_status = "목표 달성" if len(completed_post_keys) >= max_items else "목표 미달"
                self.state_mgr.update(new_state=FeedState.ERROR if loading_error else FeedState.COMPLETED, message=f"{'추가 로딩 중단' if loading_error else '작업 종료'} ({completion_reason}, {target_status}: {target_label} {len(completed_post_keys)}/{max_items}개, 총 {len(attempted_post_keys)}개 처리)")
                logger.log(
                    ("✅ [ASSISTANT] 전체 피드 작업 완료!\n" if completion_reason == "target_reached" else "[ASSISTANT] 피드 작업 종료\n") +
                    f"  - 처리 포스트: {len(attempted_post_keys)}개\n"
                    f"  - 종료 사유: {completion_reason}\n"
                    f"  - 목표 결과: {target_status} ({target_label} {len(completed_post_keys)}/{max_items})\n"
                    f"  - 공감 성공: {self.like_success_count}개\n"
                    f"  - 랜덤 댓글 표본: 선정 {sampled_in}개 / 제외 {sampled_out}개\n"
                    f"  - Gemini 생성 성공: {gen_success}개\n"
                    f"  - 댓글 등록 완료: {self.comment_submitted_count}개\n"
                    f"  - 이전 댓글 감지: {len(comment_policy.previous_comment_keys)}개 (한 실행 블로그당 댓글 최대 {comment_policy.blog_limit}개)\n"
                    f"  - 건너뜀(스킵): {self.skipped_count}개 (결과불명 격리: {sub_unknown}개)\n"
                    f"  - 실패: {self.failed_count}개"
                )
                if source_type == FeedSourceType.NEIGHBOR and neighbor_mutual_only:
                    logger.log(
                        f"[NEIGHBOR_SWEEP_SUMMARY] scanned={neighbor_cards_scanned} "
                        f"mutual={neighbor_mutual_processed} nonMutualSkipped={neighbor_non_mutual_skipped} "
                        f"alreadyReacted={neighbor_already_liked} newLikes={neighbor_new_likes} "
                        f"unknownState={neighbor_unknown_state}"
                    )
                final_close_reason = completion_reason if loading_error else "completed"

        except StopRequestedException:
            self.state_mgr.update(new_state=FeedState.STOPPED, message="사용자에 의해 작업이 중지되었습니다.")
            logger.log("⏹ [ASSISTANT] 작업 중지 요청 처리 완료.", "WARNING")
            final_close_reason = "user_stop"
        except UserStopRequestedError:
            self.state_mgr.update(new_state=FeedState.STOPPED, message="사용자에 의해 작업이 중지되었습니다.")
            logger.log("⏹ [ASSISTANT] 작업 중지 완료.", "WARNING")
            final_close_reason = "user_stop"
        except FatalSessionError as fse:
            self.state_mgr.update(new_state=FeedState.ERROR, message=f"세션 오류: {fse}")
            logger.log(f"💥 [ASSISTANT] 치명적 세션 오류로 즉시 중단: {fse}", "ERROR")
            final_close_reason = "fatal_error"
        except Exception as e:
            self.state_mgr.update(new_state=FeedState.ERROR, message=f"예기치 않은 오류: {e}")
            logger.log(f"💥 [ASSISTANT] 예기치 않은 오류 발생: {e}\n{traceback.format_exc()}", "ERROR")
            final_close_reason = "fatal_error"
        finally:
            self._display_awake.stop()
            if self.session:
                self.session.close(reason=final_close_reason)
                self.session = None
            self.pacing.reset()


BotController = FeedController
