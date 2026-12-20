import os
import sys
import re
import threading
import queue
from datetime import datetime, timedelta
import webbrowser
import tkinter as tk
from tkinter import messagebox
from typing import Any, Optional
import customtkinter as ctk

from app.models import FeedSourceType, UserAction
from app.state import StateManager, BotRuntimeState, FeedState
from app.controller import FeedController
from app.run_control import RunControl, RunControlState
from app.policy import enter_sweep_mode, exit_sweep_mode, ensure_comment_mode_consistency
from naver.auth_guard import NaverAuthGuard
from services.config import ConfigService
from services.run_schedule import RunSchedule, KST
from services.display_awake import DisplayAwakeGuard
from services.screen_session import screen_block_reason
from app.run_control import StopRequestedException
from services.history import HistoryStore
from services.draft import DraftService
from services.contextual_draft import ContextualDraftEngine
from services.clipboard_bridge import ClipboardCommandBridge
from services.gemini_extension_bridge import GeminiExtensionBridge, GeminiBridgeHTTPServer
from browser.session import ProfileLockManager, BrowserSession, USER_DATA_DIR
from src.logger import logger

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")


def add_mac_clipboard_support(widget, root):
    """Mac 환경에서 Command+V, Command+C, Command+A 단축키 지원"""
    def paste_event(e=None):
        try:
            clipboard_text = root.clipboard_get()
            if isinstance(widget, ctk.CTkTextbox):
                widget.insert("insert", clipboard_text)
            elif isinstance(widget, ctk.CTkEntry):
                widget.insert("insert", clipboard_text)
        except Exception:
            pass
        return "break"

    def copy_event(e=None):
        try:
            if isinstance(widget, ctk.CTkTextbox):
                sel = widget.get("sel.first", "sel.last")
            elif isinstance(widget, ctk.CTkEntry):
                sel = widget.selection_get()
            root.clipboard_clear()
            root.clipboard_append(sel)
        except Exception:
            pass
        return "break"

    def select_all_event(e=None):
        try:
            if isinstance(widget, ctk.CTkTextbox):
                widget.tag_add("sel", "1.0", "end")
            elif isinstance(widget, ctk.CTkEntry):
                widget.select_range(0, "end")
        except Exception:
            pass
        return "break"

    widget.bind("<Command-v>", paste_event)
    widget.bind("<Command-V>", paste_event)
    widget.bind("<Command-c>", copy_event)
    widget.bind("<Command-C>", copy_event)
    widget.bind("<Command-a>", select_all_event)
    widget.bind("<Command-A>", select_all_event)
    widget.bind("<Control-v>", paste_event)
    widget.bind("<Control-c>", copy_event)
    widget.bind("<Control-a>", select_all_event)


class MainWindow(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("네이버 피드 어시스턴트 (Naver Feed Assistant)")
        self.geometry("940x640+20+20")
        self.minsize(860, 560)

        self.config_service = ConfigService()
        self.skip_on_comment_failure_var = ctk.BooleanVar(
            value=self.config_service.get("skip_on_comment_failure", True)
        )
        self.gemini_extension_bridge = GeminiExtensionBridge()
        self.gemini_bridge_server = GeminiBridgeHTTPServer(
            self.gemini_extension_bridge,
            port=int(self.config_service.get("gemini_bridge_port", 43127)),
        )
        try:
            self.gemini_bridge_server.start()
        except OSError as exc:
            logger.log(f"[GEMINI/EXTENSION] 로컬 브리지 시작 실패: {exc}", "ERROR")
        self.history_store = HistoryStore()
        self.state_mgr = StateManager()
        self._ui_notifications = queue.SimpleQueue()
        self._ui_notifications_closed = False
        self._ui_notifications_timer = None
        self.command_bridge = ClipboardCommandBridge()
        self._prepare_feed_run_control()
        ensure_comment_mode_consistency(self.config_service)
        self.worker_thread: Optional[threading.Thread] = None
        self.audit_thread: Optional[threading.Thread] = None
        self.audit_stop_event = threading.Event()
        self.run_schedule = RunSchedule(self.config_service)
        self._schedule_awake = DisplayAwakeGuard()
        self._schedule_closing = False
        self._schedule_after_id = None
        self.reply_session: Optional[BrowserSession] = None
        self.reply_page: Optional[Any] = None

        from services.runtime_contract import get_runtime_versions_summary
        cfg_dict = self.config_service.config.data if hasattr(self.config_service, "config") else {}
        self.runtime_versions = get_runtime_versions_summary(cfg_dict)
        self.title(f"네이버 피드 어시스턴트 [Git: {self.runtime_versions['python_commit']} | Ext: {self.runtime_versions['extension_build']} | Cfg: v{self.runtime_versions['config_version']}]")

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # State 및 Logger 리스너 등록
        self.state_mgr.register_listener(lambda s: self._post_ui(self._update_ui_state, s))
        logger.register_gui_callback(lambda msg: self._post_ui(self._append_log, msg))
        self._drain_ui_notifications()

        logger.log("네이버 피드 어시스턴트(Feed Assistant) 준비 완료.")
        self._schedule_after_id = self.after(1000, self._schedule_tick)

    def _post_ui(self, callback, *args):
        if not self._ui_notifications_closed:
            self._ui_notifications.put((callback, args))

    def _drain_ui_notifications(self):
        if self._ui_notifications_closed:
            return
        for _ in range(100):
            try:
                callback, args = self._ui_notifications.get_nowait()
            except queue.Empty:
                break
            try:
                callback(*args)
            except Exception as exc:
                logger.log(f"[UI][NOTIFICATION_ERROR] {type(exc).__name__}", "WARNING")
        self._ui_notifications_timer = self.after(50, self._drain_ui_notifications)

    def _build_ui(self):
        # 1. Header Frame (Compact)
        header = ctk.CTkFrame(self)
        header.pack(fill="x", padx=12, pady=(4, 2))

        title_lbl = ctk.CTkLabel(
            header,
            text="📱 NAVER FEED ASSISTANT",
            font=ctk.CTkFont(size=16, weight="bold")
        )
        title_lbl.pack(side="left", padx=8, pady=3)

        subtitle_lbl = ctk.CTkLabel(
            header,
            text="Human-in-the-loop 피드 순회 · 인기 가드 · 커뮤니티 리듬 댓글 · Enter 승인",
            font=ctk.CTkFont(size=11),
            text_color="#81C784"
        )
        subtitle_lbl.pack(side="left", padx=4, pady=3)

        version_lbl = ctk.CTkLabel(
            header,
            text=f"Git: {self.runtime_versions['python_commit']} · Ext: {self.runtime_versions['extension_build']} · Cfg: v{self.runtime_versions['config_version']}",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#90CAF9"
        )
        version_lbl.pack(side="right", padx=8, pady=3)

        # 2. Main Tabview (피드 작업 vs 세부 옵션 분리)
        self.tabview = ctk.CTkTabview(self, height=270)
        self.tabview.pack(fill="x", padx=12, pady=(0, 2))

        tab_feed = self.tabview.add("⚡ 피드 작업")
        tab_settings = self.tabview.add("⚙️ 세부 옵션")
        tab_replies = self.tabview.add("💬 내 글 답글 도우미")
        self._build_schedule_ui(self.tabview.add("예약 실행"))

        # ==================== [탭 1: 피드 작업] ====================
        # Source Selection
        src_frame = ctk.CTkFrame(tab_feed, fg_color="transparent")
        src_frame.pack(fill="x", padx=4, pady=(2, 2))

        ctk.CTkLabel(src_frame, text="피드 대상:", font=ctk.CTkFont(weight="bold", size=11)).grid(row=0, column=0, padx=4, pady=1, sticky="w")
        self.source_var = ctk.StringVar(value=self.config_service.get("feed_source", FeedSourceType.TARGETED_SEARCH.value))
        self.recommendation_neighbor_count_max_var = ctk.StringVar(
            value=str(self.config_service.get("recommendation_neighbor_count_max", 0))
        )

        ctk.CTkRadioButton(
            src_frame, text="이웃 새글", font=ctk.CTkFont(size=11),
            variable=self.source_var, value=FeedSourceType.NEIGHBOR.value, command=self._on_source_change
        ).grid(row=0, column=1, padx=4, pady=1)

        ctk.CTkRadioButton(
            src_frame, text="🎯 관심주제 검색", font=ctk.CTkFont(size=11),
            variable=self.source_var, value=FeedSourceType.TARGETED_SEARCH.value, command=self._on_source_change
        ).grid(row=0, column=2, padx=4, pady=1)

        ctk.CTkRadioButton(
            src_frame, text="추천 피드 (보조)", font=ctk.CTkFont(size=11),
            variable=self.source_var, value=FeedSourceType.RECOMMENDATION.value, command=self._on_source_change
        ).grid(row=0, column=3, padx=4, pady=1)

        ctk.CTkRadioButton(
            src_frame, text="URL 직접 입력", font=ctk.CTkFont(size=11),
            variable=self.source_var, value=FeedSourceType.DIRECT.value, command=self._on_source_change
        ).grid(row=0, column=4, padx=4, pady=1)

        ctk.CTkRadioButton(
            src_frame, text="미확정 복구", font=ctk.CTkFont(size=11),
            variable=self.source_var, value=FeedSourceType.RECOVERY.value, command=self._on_source_change
        ).grid(row=0, column=5, padx=4, pady=1)

        # 🎯 관심주제 탐색 프레임
        self.discovery_frame = ctk.CTkFrame(tab_feed, fg_color="#1E293B", corner_radius=6)

        disc_head = ctk.CTkFrame(self.discovery_frame, fg_color="transparent")
        disc_head.pack(fill="x", padx=6, pady=(2, 1))
        ctk.CTkLabel(disc_head, text="주제 선택:", font=ctk.CTkFont(weight="bold", size=11), text_color="#38BDF8").pack(side="left")

        saved_cats = self.config_service.get("discovery_categories", ["FOOD", "CAFE", "PARENTING", "LIVING", "TRAVEL", "LIFESTYLE"])
        self.cat_vars = {
            "FOOD": ctk.BooleanVar(value="FOOD" in saved_cats),
            "CAFE": ctk.BooleanVar(value="CAFE" in saved_cats),
            "PARENTING": ctk.BooleanVar(value="PARENTING" in saved_cats),
            "LIVING": ctk.BooleanVar(value="LIVING" in saved_cats),
            "TRAVEL": ctk.BooleanVar(value="TRAVEL" in saved_cats),
            "LIFESTYLE": ctk.BooleanVar(value="LIFESTYLE" in saved_cats)
        }
        for cat_key, cat_name in [("FOOD", "맛집"), ("CAFE", "카페"), ("PARENTING", "육아"), ("LIVING", "리빙"), ("TRAVEL", "여행"), ("LIFESTYLE", "일상")]:
            ctk.CTkCheckBox(disc_head, text=cat_name, font=ctk.CTkFont(size=11), variable=self.cat_vars[cat_key]).pack(side="left", padx=3)

        custom_q_row = ctk.CTkFrame(self.discovery_frame, fg_color="transparent")
        custom_q_row.pack(fill="x", padx=6, pady=(1, 3))
        ctk.CTkLabel(custom_q_row, text="내 검색어(쉼표 구분):", font=ctk.CTkFont(size=10)).pack(side="left", padx=(0, 2))
        self.custom_discovery_entry = ctk.CTkEntry(custom_q_row, placeholder_text="예: 강남 찐맛집, 제주 맛집 추천", height=22, font=ctk.CTkFont(size=11))
        self.custom_discovery_entry.pack(side="left", fill="x", expand=True, padx=2)
        saved_custom = ", ".join(self.config_service.get("custom_discovery_queries", []))
        if saved_custom:
            self.custom_discovery_entry.insert(0, saved_custom)
        add_mac_clipboard_support(self.custom_discovery_entry, self)

        # Direct URLs Box
        self.direct_url_frame = ctk.CTkFrame(tab_feed)
        ctk.CTkLabel(self.direct_url_frame, text="대상 URL 목록:", font=ctk.CTkFont(weight="bold", size=11)).pack(anchor="w", padx=6, pady=(1, 0))
        self.direct_url_textbox = ctk.CTkTextbox(self.direct_url_frame, height=36, font=ctk.CTkFont(size=11))
        self.direct_url_textbox.pack(fill="x", padx=6, pady=1)
        add_mac_clipboard_support(self.direct_url_textbox, self)

        # 이웃 새글 전용 옵션 프레임 (항상 노출, 다른 소스에서는 비활성화 회색 상태)
        self.neighbor_options_frame = ctk.CTkFrame(tab_feed, fg_color="#1E293B", corner_radius=6)
        n_opt_row = ctk.CTkFrame(self.neighbor_options_frame, fg_color="transparent")
        n_opt_row.pack(fill="x", padx=6, pady=2)
        self.lbl_neighbor_opt_title = ctk.CTkLabel(n_opt_row, text="이웃 옵션:", font=ctk.CTkFont(weight="bold", size=11), text_color="#38BDF8")
        self.lbl_neighbor_opt_title.pack(side="left", padx=(0, 4))

        self.neighbor_mutual_only_var = ctk.BooleanVar(value=self.config_service.get("neighbor_mutual_only", True))
        self.chk_neighbor_mutual = ctk.CTkCheckBox(n_opt_row, text="서로이웃만 처리", font=ctk.CTkFont(size=11), variable=self.neighbor_mutual_only_var)
        self.chk_neighbor_mutual.pack(side="left", padx=4)

        self.neighbor_like_sweep_mode_var = ctk.BooleanVar(value=self.config_service.get("neighbor_like_sweep_mode", False))
        self.chk_neighbor_sweep = ctk.CTkCheckBox(
            n_opt_row, text="공감 훑기 모드 (댓글 미작성)", font=ctk.CTkFont(size=11),
            variable=self.neighbor_like_sweep_mode_var,
            command=self._on_neighbor_sweep_toggle
        )
        self.chk_neighbor_sweep.pack(side="left", padx=4)

        self.lbl_neighbor_sweep_hint = ctk.CTkLabel(
            self.neighbor_options_frame,
            text="💡 서로이웃만 확인하여 미공감 새글에 공감하고 바로 다음 글로 이동합니다. 일반 이웃·관계 확인 불가 글은 즉시 건너뜁니다.",
            font=ctk.CTkFont(size=10), text_color="#94A3B8"
        )
        self.lbl_neighbor_sweep_hint.pack(anchor="w", padx=8, pady=(0, 2))

        # 초기 뷰 상태 적용
        if self.source_var.get() == FeedSourceType.TARGETED_SEARCH.value:
            self.discovery_frame.pack(fill="x", padx=4, pady=2)
        elif self.source_var.get() == FeedSourceType.DIRECT.value:
            self.direct_url_frame.pack(fill="x", padx=4, pady=2)

        self.neighbor_options_frame.pack(fill="x", padx=4, pady=2)

        # 작업 옵션 행 (공감, 댓글, 비밀댓글, 실패 시 자동 스킵, 최대 글 수)
        opt_frame = ctk.CTkFrame(tab_feed, fg_color="transparent")
        opt_frame.pack(fill="x", padx=4, pady=1)

        self.like_enabled_var = ctk.BooleanVar(value=self.config_service.get("like_enabled", True))
        ctk.CTkCheckBox(opt_frame, text="공감(하트)", font=ctk.CTkFont(size=11), variable=self.like_enabled_var).pack(side="left", padx=4)

        self.comment_enabled_var = ctk.BooleanVar(value=self.config_service.get("comment_enabled", True))
        self.auto_comment_submit_var = ctk.BooleanVar(value=self.config_service.get("auto_comment_submit_enabled", False))

        # 댓글 모드 명확화: 사용 안 함 / 초안 검토 / 자동 등록
        init_mode = "사용 안 함"
        if self.comment_enabled_var.get():
            init_mode = "자동 등록" if self.auto_comment_submit_var.get() else "초안 검토"
        self.comment_mode_var = ctk.StringVar(value=init_mode)

        def _on_comment_mode_change(mode: str):
            if mode == "사용 안 함":
                self.comment_enabled_var.set(False)
                self.auto_comment_submit_var.set(False)
            elif mode == "초안 검토":
                self.comment_enabled_var.set(True)
                self.auto_comment_submit_var.set(False)
            elif mode == "자동 등록":
                self.comment_enabled_var.set(True)
                self.auto_comment_submit_var.set(True)

        ctk.CTkLabel(opt_frame, text="댓글 모드:", font=ctk.CTkFont(size=11, weight="bold")).pack(side="left", padx=(6, 2))
        self.comment_mode_seg = ctk.CTkSegmentedButton(
            opt_frame,
            values=["사용 안 함", "초안 검토", "자동 등록"],
            variable=self.comment_mode_var,
            command=_on_comment_mode_change,
            font=ctk.CTkFont(size=11),
            height=24,
        )
        self.comment_mode_seg.pack(side="left", padx=2)

        self.secret_comment_var = ctk.BooleanVar(value=self.config_service.get("secret_comment", False))
        ctk.CTkCheckBox(opt_frame, text="비밀댓글", font=ctk.CTkFont(size=11), variable=self.secret_comment_var).pack(side="left", padx=4)

        ctk.CTkLabel(opt_frame, text="표본 확률:", font=ctk.CTkFont(size=11)).pack(side="left", padx=(4, 1))
        self.auto_comment_chance_entry = ctk.CTkEntry(opt_frame, width=36, height=22, font=ctk.CTkFont(size=11))
        self.auto_comment_chance_entry.pack(side="left", padx=1)
        self.auto_comment_chance_entry.insert(0, str(int(float(self.config_service.get("auto_comment_chance", 0.60)) * 100)))
        add_mac_clipboard_support(self.auto_comment_chance_entry, self)
        ctk.CTkLabel(opt_frame, text="%", font=ctk.CTkFont(size=11)).pack(side="left", padx=(1, 2))
        ctk.CTkLabel(opt_frame, text="(선택 확률, 등록 보장 아님)", font=ctk.CTkFont(size=10), text_color="#94A3B8").pack(side="left", padx=(0, 6))

        ctk.CTkCheckBox(
            opt_frame, text="댓글 실패 시 자동 스킵", font=ctk.CTkFont(size=11, weight="bold"),
            variable=self.skip_on_comment_failure_var, text_color="#38BDF8"
        ).pack(side="left", padx=4)

        limits_row = ctk.CTkFrame(tab_feed, fg_color="transparent")
        limits_row.pack(fill="x", padx=4, pady=(2, 3))
        self.target_count_label = ctk.CTkLabel(limits_row, text="목표 댓글 수:" if self.comment_enabled_var.get() else "목표 공감 수:", font=ctk.CTkFont(size=11))
        self.target_count_label.pack(side="left", padx=(4, 2))
        self.comment_enabled_var.trace_add("write", lambda *_: self.target_count_label.configure(text="목표 댓글 수:" if self.comment_enabled_var.get() else "목표 공감 수:"))
        self.max_items_entry = ctk.CTkEntry(limits_row, width=48, height=24, font=ctk.CTkFont(size=11))
        self.max_items_entry.pack(side="left", padx=1)
        self.max_items_entry.insert(0, str(self.config_service.get("max_feed_items", 20)))
        add_mac_clipboard_support(self.max_items_entry, self)

        ctk.CTkLabel(limits_row, text="한 실행 · 블로그당 댓글 한도:", font=ctk.CTkFont(size=11)).pack(side="left", padx=(16, 3))
        self.comment_blog_limit_entry = ctk.CTkEntry(limits_row, width=48, height=24, font=ctk.CTkFont(size=11))
        self.comment_blog_limit_entry.pack(side="left", padx=1)
        self.comment_blog_limit_entry.insert(0, str(self.config_service.get("comment_blog_limit", 2)))
        add_mac_clipboard_support(self.comment_blog_limit_entry, self)
        ctk.CTkLabel(limits_row, text="개", font=ctk.CTkFont(size=11)).pack(side="left", padx=2)

        # Gemini & Composer Card
        ai_card = ctk.CTkFrame(tab_feed, border_width=1, border_color="#334155")
        ai_card.pack(fill="x", padx=4, pady=(1, 2))

        ai_head = ctk.CTkFrame(ai_card, fg_color="transparent")
        ai_head.pack(fill="x", padx=6, pady=(1, 1))

        self.gemini_web_enabled_var = ctk.BooleanVar(value=self.config_service.get("gemini_web_enabled", True))
        ctk.CTkCheckBox(
            ai_head, text="Gemini 연동",
            variable=self.gemini_web_enabled_var, font=ctk.CTkFont(weight="bold", size=11), text_color="#38BDF8"
        ).pack(side="left", padx=2)

        self.gemini_browser_mode_var = ctk.StringVar(value="extension_existing_chrome")
        ctk.CTkLabel(ai_head, text="(Chrome 확장 연동)", font=ctk.CTkFont(size=10), text_color="#94A3B8").pack(side="left", padx=4)

        ctk.CTkButton(
            ai_head, text="확장 연결 테스트", height=20, font=ctk.CTkFont(size=10),
            fg_color="#334155", hover_color="#475569", command=self._test_chrome_connection
        ).pack(side="left", padx=6)

        self.gemini_live_label = ctk.CTkLabel(ai_head, text="", font=ctk.CTkFont(size=11))
        self.gemini_live_label.pack(side="left", padx=5)
        self._refresh_gemini_status()

        # Live Context Box (Compact)
        ai_preview_box = ctk.CTkFrame(ai_card, fg_color="#0F172A")
        ai_preview_box.pack(fill="x", padx=6, pady=1)

        self.ai_post_title_lbl = ctk.CTkLabel(
            ai_preview_box, text="현재 글: (작업 시작 시 자동 추출)",
            font=ctk.CTkFont(size=11, weight="bold"), anchor="w", text_color="#E2E8F0"
        )
        self.ai_post_title_lbl.pack(fill="x", padx=6, pady=1)

        self.ai_post_excerpt_lbl = ctk.CTkLabel(
            ai_preview_box, text="본문 요약: (작업 시작 시 자동 추출)",
            font=ctk.CTkFont(size=10), anchor="w", text_color="#94A3B8"
        )
        self.ai_post_excerpt_lbl.pack(fill="x", padx=6, pady=(0, 1))

        # Action Buttons Bar (Compact)
        ai_btn_bar = ctk.CTkFrame(ai_card, fg_color="transparent")
        ai_btn_bar.pack(fill="x", padx=6, pady=(1, 2))

        self.btn_copy_prompt = ctk.CTkButton(
            ai_btn_bar, text="📋 AI 프롬프트", height=22, font=ctk.CTkFont(size=10), fg_color="#0284C7", hover_color="#0369A1",
            command=self._copy_ai_prompt
        )
        self.btn_copy_prompt.pack(side="left", padx=1)

        ctk.CTkButton(
            ai_btn_bar, text="🌐 Gemini 열기", height=22, font=ctk.CTkFont(size=10), fg_color="#4F46E5", hover_color="#4338CA",
            command=lambda: webbrowser.open("https://gemini.google.com/")
        ).pack(side="left", padx=1)

        self.btn_apply_clipboard = ctk.CTkButton(
            ai_btn_bar, text="📥 클립보드 댓글", height=22, font=ctk.CTkFont(size=10), fg_color="#0D9488", hover_color="#0F766E",
            command=self._apply_clipboard_comment
        )
        self.btn_apply_clipboard.pack(side="left", padx=1)

        self.btn_gemini_retry = ctk.CTkButton(
            ai_btn_bar, text="재시도", height=22, width=65, font=ctk.CTkFont(size=10),
            fg_color="#2563EB", hover_color="#1D4ED8",
            command=self._retry_gemini, state="disabled"
        )
        self.btn_gemini_retry.pack(side="left", padx=1)

        self.btn_gemini_local = ctk.CTkButton(
            ai_btn_bar, text="로컬초안", height=22, width=65, font=ctk.CTkFont(size=10),
            fg_color="#475569", hover_color="#334155",
            command=self._use_local_once, state="disabled"
        )
        self.btn_gemini_local.pack(side="left", padx=1)

        self.btn_gemini_skip = ctk.CTkButton(
            ai_btn_bar, text="현재글 스킵", height=22, width=75, font=ctk.CTkFont(size=10),
            fg_color="#7C2D12", hover_color="#9A3412",
            command=self._skip_gemini_post, state="disabled"
        )
        self.btn_gemini_skip.pack(side="left", padx=1)

        ctk.CTkButton(
            ai_btn_bar, text="🎲 다른댓글", height=22, width=65, font=ctk.CTkFont(size=10), fg_color="#475569", hover_color="#334155",
            command=lambda: self._refine_current_comment(mode="alternate")
        ).pack(side="left", padx=1)

        ctk.CTkButton(
            ai_btn_bar, text="🌟 칭찬더하기", height=22, width=75, font=ctk.CTkFont(size=10), fg_color="#D97706", hover_color="#B45309",
            command=lambda: self._refine_current_comment(mode="praise")
        ).pack(side="left", padx=1)

        ctk.CTkButton(
            ai_btn_bar, text="✂️ 더짧게", height=22, width=55, font=ctk.CTkFont(size=10), fg_color="#64748B", hover_color="#475569",
            command=lambda: self._refine_current_comment(mode="short")
        ).pack(side="left", padx=1)

        # ==================== [탭 2: 세부 옵션] ====================
        # 1. Guard options (공감 / 방문자 / 추천피드 이웃수) — 정렬된 그리드 카드
        guard_frame = ctk.CTkFrame(tab_settings, border_width=1, border_color="#334155")
        guard_frame.pack(fill="x", padx=4, pady=(2, 2))

        ctk.CTkLabel(
            guard_frame, text="제외 기준 (가드)", font=ctk.CTkFont(size=11, weight="bold"), anchor="w"
        ).pack(fill="x", padx=10, pady=(4, 0))

        g_grid = ctk.CTkFrame(guard_frame, fg_color="transparent")
        g_grid.pack(fill="x", padx=10, pady=(2, 4))
        g_grid.grid_columnconfigure(0, minsize=250)
        g_grid.grid_columnconfigure(2, weight=1)
        hint_font = ctk.CTkFont(size=11)
        row_font = ctk.CTkFont(size=11, weight="bold")

        # Row 0: 공감수
        self.like_guard_chk_var = ctk.BooleanVar(value=self.config_service.get("like_popularity_guard_enabled", True))
        ctk.CTkCheckBox(
            g_grid, text="공감수 높은 글 제외", font=row_font,
            variable=self.like_guard_chk_var, text_color="#F472B6"
        ).grid(row=0, column=0, sticky="w", pady=2)
        self.like_thresh_entry = ctk.CTkEntry(g_grid, width=64, height=22, font=hint_font, justify="right")
        self.like_thresh_entry.grid(row=0, column=1, padx=6, pady=2)
        self.like_thresh_entry.insert(0, str(self.config_service.get("like_count_skip_threshold", 999)))
        add_mac_clipboard_support(self.like_thresh_entry, self)
        ctk.CTkLabel(g_grid, text="개 이상이면 스킵", font=hint_font, anchor="w").grid(row=0, column=2, sticky="w")

        # Row 1: 일 방문자
        self.visitor_guard_chk_var = ctk.BooleanVar(value=self.config_service.get("daily_visitor_guard_enabled", True))
        ctk.CTkCheckBox(
            g_grid, text="일 방문자 많은 블로그 제외", font=row_font,
            variable=self.visitor_guard_chk_var, text_color="#F472B6"
        ).grid(row=1, column=0, sticky="w", pady=2)
        self.visitor_thresh_entry = ctk.CTkEntry(g_grid, width=64, height=22, font=hint_font, justify="right")
        self.visitor_thresh_entry.grid(row=1, column=1, padx=6, pady=2)
        self.visitor_thresh_entry.insert(0, str(self.config_service.get("daily_visitor_skip_threshold", 10000)))
        add_mac_clipboard_support(self.visitor_thresh_entry, self)
        ctk.CTkLabel(g_grid, text="명 초과 시 스킵", font=hint_font, anchor="w").grid(row=1, column=2, sticky="w")

        # Row 2: 추천피드 작성자 이웃수 (추천피드 전용 / 0 = 제한 없음)
        ctk.CTkLabel(
            g_grid, text="추천피드 작성자 이웃 수 상한", font=row_font, text_color="#F472B6", anchor="w"
        ).grid(row=2, column=0, sticky="w", pady=2, padx=(26, 0))
        self.settings_rec_neighbor_max_entry = ctk.CTkEntry(
            g_grid, width=64, height=22, font=hint_font, justify="right",
            textvariable=self.recommendation_neighbor_count_max_var
        )
        self.settings_rec_neighbor_max_entry.grid(row=2, column=1, padx=6, pady=2)
        add_mac_clipboard_support(self.settings_rec_neighbor_max_entry, self)
        ctk.CTkLabel(
            g_grid, text="명 초과 시 스킵  (0 = 제한 없음 · 추천피드에만 적용)", font=hint_font, anchor="w"
        ).grid(row=2, column=2, sticky="w")

        # Row 3: 방문자 확인 불가 정책
        ctk.CTkLabel(
            g_grid, text="방문자 확인 불가 시", font=ctk.CTkFont(size=11), anchor="w"
        ).grid(row=3, column=0, sticky="w", pady=(4, 0), padx=(26, 0))
        g_sub = ctk.CTkFrame(g_grid, fg_color="transparent")
        g_sub.grid(row=3, column=1, columnspan=2, sticky="w", padx=6, pady=(4, 0))
        self.unknown_policy_var = ctk.StringVar(value=self.config_service.get("daily_visitor_unknown_policy", "skip_like"))
        ctk.CTkRadioButton(g_sub, text="공감 안 함 (권장)", variable=self.unknown_policy_var, value="skip_like", font=ctk.CTkFont(size=10)).pack(side="left", padx=(0, 10))
        ctk.CTkRadioButton(g_sub, text="공감 진행", variable=self.unknown_policy_var, value="continue", font=ctk.CTkFont(size=10)).pack(side="left")

        # 2. Template & Suffixes
        tmpl_frame = ctk.CTkFrame(tab_settings)
        tmpl_frame.pack(fill="x", padx=4, pady=2)

        tmpl_row1 = ctk.CTkFrame(tmpl_frame, fg_color="transparent")
        tmpl_row1.pack(fill="x", padx=6, pady=(2, 0))
        ctk.CTkLabel(tmpl_row1, text="댓글 기본 문구 (Spintax {A|B}):", font=ctk.CTkFont(weight="bold", size=11)).pack(side="left")
        ctk.CTkLabel(tmpl_row1, text="말투:", font=ctk.CTkFont(size=11, weight="bold")).pack(side="left", padx=(15, 2))
        self.comment_style_preset_var = ctk.StringVar(value=self.config_service.get("comment_style_preset", "thoughtful"))
        ctk.CTkRadioButton(tmpl_row1, text="20대 커뮤니티", variable=self.comment_style_preset_var, value="community", font=ctk.CTkFont(size=11)).pack(side="left", padx=3)
        ctk.CTkRadioButton(tmpl_row1, text="조금 더 얌전하게", variable=self.comment_style_preset_var, value="calm", font=ctk.CTkFont(size=11)).pack(side="left", padx=3)
        ctk.CTkRadioButton(tmpl_row1, text="✨ 정성 소통형 (풍부한 길이)", variable=self.comment_style_preset_var, value="thoughtful", font=ctk.CTkFont(size=11)).pack(side="left", padx=3)

        self.tmpl_textbox = ctk.CTkTextbox(tmpl_frame, height=26, font=ctk.CTkFont(size=11))
        self.tmpl_textbox.pack(fill="x", padx=6, pady=1)
        self.tmpl_textbox.insert("1.0", self.config_service.get("comment_template", "{비쥬얼이 참 좋네요|너무 좋아 보여요|보기만 해도 기분 좋아지는 글이네요}~"))
        add_mac_clipboard_support(self.tmpl_textbox, self)

        suffix_box = ctk.CTkFrame(tmpl_frame, fg_color="transparent")
        suffix_box.pack(fill="x", padx=6, pady=(1, 2))

        ctk.CTkLabel(suffix_box, text="꼬리말:", font=ctk.CTkFont(size=11)).pack(side="left", padx=(0, 2))
        self.general_suffix_entry = ctk.CTkEntry(suffix_box, font=ctk.CTkFont(size=11), width=350, height=20)
        self.general_suffix_entry.pack(side="left", padx=2)
        self.general_suffix_entry.insert(0, self.config_service.get("general_suffix", self.config_service.get("fixed_suffix", "")))
        add_mac_clipboard_support(self.general_suffix_entry, self)

        # 3. Pacing Settings
        pacing_frame = ctk.CTkFrame(tab_settings)
        pacing_frame.pack(fill="x", padx=4, pady=2)

        p_head = ctk.CTkFrame(pacing_frame, fg_color="transparent")
        p_head.pack(fill="x", padx=6, pady=(1, 1))

        self.pacing_enabled_var = ctk.BooleanVar(value=self.config_service.get("pacing_enabled", True))
        ctk.CTkCheckBox(p_head, text="⏱️ 간격 조절(Pacing)", font=ctk.CTkFont(weight="bold", size=11), variable=self.pacing_enabled_var).pack(side="left", padx=2)

        self.random_pause_var = ctk.BooleanVar(value=self.config_service.get("random_pause_enabled", True))
        ctk.CTkCheckBox(p_head, text="☕ 랜덤 휴지(Pause)", font=ctk.CTkFont(weight="bold", size=11), variable=self.random_pause_var).pack(side="left", padx=8)

        ctk.CTkLabel(p_head, text="동작 대기:", font=ctk.CTkFont(size=10)).pack(side="left", padx=1)
        self.action_min_entry = ctk.CTkEntry(p_head, width=32, height=18, font=ctk.CTkFont(size=10)); self.action_min_entry.pack(side="left", padx=1); self.action_min_entry.insert(0, str(self.config_service.get("action_delay_min", 1.0)))
        ctk.CTkLabel(p_head, text="~", font=ctk.CTkFont(size=10)).pack(side="left")
        self.action_max_entry = ctk.CTkEntry(p_head, width=32, height=18, font=ctk.CTkFont(size=10)); self.action_max_entry.pack(side="left", padx=1); self.action_max_entry.insert(0, str(self.config_service.get("action_delay_max", 2.5)))
        ctk.CTkLabel(p_head, text="초", font=ctk.CTkFont(size=10)).pack(side="left", padx=(1, 6))

        ctk.CTkLabel(p_head, text="다음 글:", font=ctk.CTkFont(size=10)).pack(side="left", padx=1)
        self.next_min_entry = ctk.CTkEntry(p_head, width=32, height=18, font=ctk.CTkFont(size=10)); self.next_min_entry.pack(side="left", padx=1); self.next_min_entry.insert(0, str(self.config_service.get("next_post_delay_min", 2.0)))
        ctk.CTkLabel(p_head, text="~", font=ctk.CTkFont(size=10)).pack(side="left")
        self.next_max_entry = ctk.CTkEntry(p_head, width=32, height=18, font=ctk.CTkFont(size=10)); self.next_max_entry.pack(side="left", padx=1); self.next_max_entry.insert(0, str(self.config_service.get("next_post_delay_max", 5.0)))
        ctk.CTkLabel(p_head, text="초", font=ctk.CTkFont(size=10)).pack(side="left", padx=(1, 6))

        ctk.CTkLabel(p_head, text="Pause:", font=ctk.CTkFont(size=10)).pack(side="left", padx=1)
        self.pause_chance_entry = ctk.CTkEntry(p_head, width=28, height=18, font=ctk.CTkFont(size=10)); self.pause_chance_entry.pack(side="left", padx=1); self.pause_chance_entry.insert(0, str(int(float(self.config_service.get("random_pause_chance", 0.10)) * 100)))
        ctk.CTkLabel(p_head, text="%", font=ctk.CTkFont(size=10)).pack(side="left")
        self.pause_min_entry = ctk.CTkEntry(p_head, width=28, height=18, font=ctk.CTkFont(size=10)); self.pause_min_entry.pack(side="left", padx=1); self.pause_min_entry.insert(0, str(self.config_service.get("random_pause_min", 8.0)))
        ctk.CTkLabel(p_head, text="~", font=ctk.CTkFont(size=10)).pack(side="left")
        self.pause_max_entry = ctk.CTkEntry(p_head, width=28, height=18, font=ctk.CTkFont(size=10)); self.pause_max_entry.pack(side="left", padx=1); self.pause_max_entry.insert(0, str(self.config_service.get("random_pause_max", 20.0)))
        ctk.CTkLabel(p_head, text="초", font=ctk.CTkFont(size=10)).pack(side="left")

        p_detail = ctk.CTkFrame(pacing_frame, fg_color="transparent")
        p_detail.pack(fill="x", padx=6, pady=(0, 2))
        def add_range(parent, label, min_attr, max_attr, min_key, max_key, dmin, dmax):
            ctk.CTkLabel(parent, text=label, font=ctk.CTkFont(size=10)).pack(side="left", padx=(2, 1))
            mn = ctk.CTkEntry(parent, width=32, height=18, font=ctk.CTkFont(size=10)); mn.pack(side="left", padx=1); mn.insert(0, str(self.config_service.get(min_key, dmin)))
            ctk.CTkLabel(parent, text="~", font=ctk.CTkFont(size=10)).pack(side="left")
            mx = ctk.CTkEntry(parent, width=32, height=18, font=ctk.CTkFont(size=10)); mx.pack(side="left", padx=1); mx.insert(0, str(self.config_service.get(max_key, dmax)))
            ctk.CTkLabel(parent, text="초", font=ctk.CTkFont(size=10)).pack(side="left", padx=(1, 8))
            setattr(self, min_attr, mn); setattr(self, max_attr, mx)
        add_range(p_detail, "안정화:", "settle_min_entry", "settle_max_entry", "page_settle_min", "page_settle_max", 1.0, 2.0)
        add_range(p_detail, "본문→공감:", "pre_like_min_entry", "pre_like_max_entry", "pre_like_delay_min", "pre_like_delay_max", 5.0, 10.0)
        add_range(p_detail, "공감→댓글:", "post_like_min_entry", "post_like_max_entry", "post_like_delay_min", "post_like_delay_max", 2.0, 5.0)
        add_range(p_detail, "자동 등록 대기:", "auto_comment_delay_min_entry", "auto_comment_delay_max_entry", "auto_comment_delay_min", "auto_comment_delay_max", 3.0, 6.0)

        add_range(p_detail, "제외 글→다음", "excluded_min_entry", "excluded_max_entry",
                  "excluded_post_delay_min", "excluded_post_delay_max", 0.3, 0.8)

        # 4. 개인화 학습 코퍼스 및 문체 기준
        learning_frame = ctk.CTkFrame(tab_settings, border_width=1, border_color="#334155")
        learning_frame.pack(fill="x", padx=4, pady=2)

        l_head = ctk.CTkFrame(learning_frame, fg_color="transparent")
        l_head.pack(fill="x", padx=6, pady=(2, 1))
        ctk.CTkLabel(l_head, text="📚 개인화 학습 및 문체 기준 연동", font=ctk.CTkFont(weight="bold", size=11), text_color="#38BDF8").pack(side="left")

        l_desc = ctk.CTkFrame(learning_frame, fg_color="transparent")
        l_desc.pack(fill="x", padx=6, pady=(1, 2))
        ctk.CTkLabel(
            l_desc,
            text="• 수정본 저장: 사용자가 초안을 직접 수정한 댓글을 영구 코퍼스에 기록 (auto_submit 자동 등록은 배제)\n"
                 "• 문체 기준 갱신: 정제된 코퍼스로부터 평균 길이, 선호 종결어미, 수정 경향(단축/수식어 절제) 산출\n"
                 "• 이번 생성에 참고: 현재 글의 카테고리/앵커와 일치하는 검증된 예시 2~3개를 동적으로 프롬프트에 제공",
            font=ctk.CTkFont(size=10),
            justify="left",
            text_color="#94A3B8"
        ).pack(side="left", padx=2)

        l_stats = ctk.CTkFrame(learning_frame, fg_color="transparent")
        l_stats.pack(fill="x", padx=6, pady=(1, 2))
        self.learning_stats_lbl = ctk.CTkLabel(
            l_stats,
            text=self._get_learning_stats_text(),
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#34D399"
        )
        self.learning_stats_lbl.pack(side="left", padx=2)

        ctk.CTkButton(
            l_stats, text="🔄 문체 기준 및 통계 새로고침", width=140, height=20,
            font=ctk.CTkFont(size=10), fg_color="#334155", hover_color="#475569",
            command=self._refresh_learning_stats
        ).pack(side="right", padx=2)

        # ==================== [탭 3: 💬 내 글 답글 도우미] ====================
        replies_split = ctk.CTkFrame(tab_replies, fg_color="transparent")
        replies_split.pack(fill="both", expand=True, padx=4, pady=2)

        # 좌측 패널 (최근 글 목록)
        reply_left = ctk.CTkFrame(replies_split, width=280)
        reply_left.pack(side="left", fill="both", padx=(0, 4), pady=1)
        reply_left.pack_propagate(False)

        left_top = ctk.CTkFrame(reply_left, fg_color="transparent")
        left_top.pack(fill="x", padx=4, pady=2)
        ctk.CTkLabel(left_top, text="블로그ID:", font=ctk.CTkFont(size=11, weight="bold")).pack(side="left", padx=1)
        self.reply_blog_id_entry = ctk.CTkEntry(left_top, placeholder_text="아이디", font=ctk.CTkFont(size=11), width=90, height=22)
        self.reply_blog_id_entry.pack(side="left", padx=2)
        saved_bid = self.config_service.get("my_blog_id", "")
        if saved_bid:
            self.reply_blog_id_entry.insert(0, saved_bid)

        self.btn_load_recent_posts = ctk.CTkButton(
            left_top, text="글 목록", width=65, height=22, font=ctk.CTkFont(size=11),
            command=self._load_my_recent_posts
        )
        self.btn_load_recent_posts.pack(side="left", padx=1)

        self.btn_reply_workbook = ctk.CTkButton(
            left_top, text="엑셀 3개", width=65, height=22, font=ctk.CTkFont(size=11, weight="bold"),
            fg_color="#059669", hover_color="#047857",
            command=self._generate_reply_workbook
        )
        self.btn_reply_workbook.pack(side="left", padx=1)

        self.reply_posts_scroll = ctk.CTkScrollableFrame(reply_left, label_text="최근 글 (클릭 시 댓글 로드)")
        self.reply_posts_scroll.pack(fill="both", expand=True, padx=2, pady=2)

        # 우측 패널 (댓글 스레드 및 추천 답글)
        reply_right = ctk.CTkFrame(replies_split, fg_color="transparent")
        reply_right.pack(side="right", fill="both", expand=True, padx=(4, 0), pady=1)

        right_top = ctk.CTkFrame(reply_right, fg_color="transparent")
        right_top.pack(fill="x", padx=4, pady=2)
        self.reply_post_info_lbl = ctk.CTkLabel(
            right_top, text="좌측에서 글을 선택해 주세요", font=ctk.CTkFont(size=11, weight="bold"), anchor="w"
        )
        self.reply_post_info_lbl.pack(side="left", fill="x", expand=True, padx=2)

        self.reply_audit_status_lbl = ctk.CTkLabel(
            right_top, text="", font=ctk.CTkFont(size=11)
        )
        self.reply_audit_status_lbl.pack(side="right", padx=4)

        self.btn_batch_generate_replies = ctk.CTkButton(
            right_top, text="🤖 미답글 추천 생성", width=125, height=24,
            fg_color="#059669", hover_color="#047857", font=ctk.CTkFont(size=11, weight="bold"),
            command=self._batch_generate_replies
        )
        self.btn_batch_generate_replies.pack(side="right", padx=2)

        self.reply_threads_scroll = ctk.CTkScrollableFrame(reply_right, label_text="댓글 스레드 및 추천 답글")
        self.reply_threads_scroll.pack(fill="both", expand=True, padx=2, pady=2)

        # ==================== [하단 고정 영역] ====================
        # UX Shortcut Guide (Compact)
        guide_box = ctk.CTkFrame(self, fg_color="#1E293B", corner_radius=5)
        guide_box.pack(fill="x", padx=12, pady=(1, 2))
        guide_text = "⌨️ [댓글 승인] Enter = 최종 등록  |  Shift+Enter = 줄바꿈  |  Cmd+V = 붙여넣기  |  Esc = 이번 글 건너뛰기"
        ctk.CTkLabel(guide_box, text=guide_text, font=ctk.CTkFont(size=11, weight="bold"), text_color="#FBBF24").pack(pady=2)

        # Status Dashboard
        dash_frame = ctk.CTkFrame(self)
        dash_frame.pack(fill="x", padx=12, pady=1)

        self.status_msg_lbl = ctk.CTkLabel(dash_frame, text="대기 중", font=ctk.CTkFont(size=12, weight="bold"), text_color="#FBBF24")
        self.status_msg_lbl.pack(side="left", padx=8, pady=2)

        self.badge_lbl = ctk.CTkLabel(
            dash_frame,
            text="처리: 0/0 | ❤️ 공감: 0 | 💬 댓글: 0 | ⏭️ 건너뜀: 0",
            font=ctk.CTkFont(size=11)
        )
        self.badge_lbl.pack(side="right", padx=8, pady=2)

        # Action Buttons Bar
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", padx=12, pady=2)

        self.btn_start = ctk.CTkButton(
            btn_frame, text="▶ 피드 작업 시작", fg_color="#16A34A", hover_color="#15803D", height=32,
            font=ctk.CTkFont(size=13, weight="bold"), command=self._start_task
        )
        self.btn_start.pack(side="left", expand=True, fill="x", padx=2)

        self.btn_pause = ctk.CTkButton(
            btn_frame, text="⏸️ 일시정지", fg_color="#D97706", hover_color="#B45309", height=32,
            font=ctk.CTkFont(size=13, weight="bold"), command=self._toggle_pause, state="disabled"
        )
        self.btn_pause.pack(side="left", expand=True, fill="x", padx=2)

        self.btn_skip_post = ctk.CTkButton(
            btn_frame, text="⏭️ 다음 글 스킵", fg_color="#4F46E5", hover_color="#4338CA", height=32,
            font=ctk.CTkFont(size=13, weight="bold"), command=self._skip_to_next_post, state="disabled"
        )
        self.btn_skip_post.pack(side="left", expand=True, fill="x", padx=2)

        self.btn_stop = ctk.CTkButton(
            btn_frame, text="⏹ 작업 중지", fg_color="#DC2626", hover_color="#B91C1C", height=32,
            font=ctk.CTkFont(size=13, weight="bold"), command=self._stop_task, state="disabled"
        )
        self.btn_stop.pack(side="left", expand=True, fill="x", padx=2)

        ctk.CTkButton(
            btn_frame, text="🌐 로그인 창", width=95, height=32, font=ctk.CTkFont(size=11),
            command=self._open_login_window
        ).pack(side="left", padx=2)

        self.btn_engagement_audit = ctk.CTkButton(
            btn_frame, text="📊 반응 CSV", width=105, height=32,
            fg_color="#7C3AED", hover_color="#6D28D9",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=self._run_engagement_audit
        )
        self.btn_engagement_audit.pack(side="left", padx=2)

        ctk.CTkButton(
            btn_frame, text="🔓 락 초기화", width=75, height=32, font=ctk.CTkFont(size=11),
            fg_color="#475569", hover_color="#334155",
            command=self._reset_lock
        ).pack(side="left", padx=2)

        # Log Console (Compact & Scrollable)
        log_frame = ctk.CTkFrame(self)
        log_frame.pack(fill="both", expand=True, padx=12, pady=(1, 4))

        log_head = ctk.CTkFrame(log_frame, fg_color="transparent")
        log_head.pack(fill="x", padx=6, pady=(1, 0))
        ctk.CTkLabel(log_head, text="📋 실시간 작업 로그", font=ctk.CTkFont(size=11, weight="bold")).pack(side="left")
        ctk.CTkButton(log_head, text="로그 지우기", width=65, height=18, font=ctk.CTkFont(size=10), command=self._clear_log).pack(side="right")

        self.log_textbox = ctk.CTkTextbox(log_frame, font=ctk.CTkFont(family="Courier", size=11))
        self.log_textbox.pack(fill="both", expand=True, padx=6, pady=(1, 3))
        add_mac_clipboard_support(self.log_textbox, self)

        # Apply dependent state only after all controls have been constructed.
        self._update_neighbor_options_state(self.source_var.get() == FeedSourceType.NEIGHBOR.value)

    def _refine_current_comment(self, mode: str = "alternate"):
        """현재 글의 맥락을 기반으로 다른 스타일/길이의 댓글을 즉시 생성하여 에디터에 적용"""
        snapshot = self.state_mgr.get_snapshot()
        title = snapshot.current_post_title
        excerpt = snapshot.current_post_excerpt

        if not title:
            messagebox.showinfo("알림", "현재 처리 중인 게시글이 없습니다. 피드 작업 시작 후 글에 진입했을 때 클릭해 주세요.")
            return

        praise_b = (mode == "praise")
        short_b = (mode == "short")
        preset = self.comment_style_preset_var.get() if hasattr(self, "comment_style_preset_var") else "community"

        res = ContextualDraftEngine.generate(title, excerpt, praise_boost=praise_b, short_boost=short_b, preset=preset)
        if not res or not res.body:
            messagebox.showwarning("생성 불가", "본문에서 구체적인 앵커를 찾지 못해 변형 댓글을 생성하지 못했습니다.")
            return

        source_type = FeedSourceType(self.source_var.get())
        suffix = DraftService.resolve_suffix(source_type, self.config_service)
        final_comment = DraftService.compose_body_and_suffix(res.body, suffix)

        from services.comments.community_rhythm import FinalQualityGate
        gate_res = FinalQualityGate.validate_final_text(final_comment, preset=preset, source="local")
        if not gate_res.valid:
            messagebox.showwarning("품질 게이트 실패", f"생성된 댓글이 품질 기준을 통과하지 못했습니다:\n\n- 사유: {gate_res.reason}\n- 위반: {gate_res.matched or gate_res.code}")
            return

        self.clipboard_clear()
        self.clipboard_append(final_comment)
        self.update()

        self.command_bridge.send_apply_clipboard_comment(final_comment)
        logger.log(f"🔄 [REFINE] 댓글 변형 적용 ({mode}): \"{res.body}\"")

    def _bridge_port_conflict_message(self, diag: dict) -> str:
        kind = str((diag or {}).get("kind", "unknown_listener"))
        owner = (diag or {}).get("owner") or {}
        existing = (diag or {}).get("existing") or {}
        pid = owner.get("pid", "")
        command = owner.get("command", "")
        owner_text = f"\n소유 프로세스: {command or 'unknown'}" + (f" (PID {pid})" if pid else "")
        if kind == "existing_nfa_bridge":
            active = existing.get("activeRequestId") or "없음"
            build = existing.get("contentBuild") or "unknown"
            status = existing.get("status") or "unknown"
            return (
                "43127 포트를 다른 Naver Feed Assistant 브리지가 사용 중입니다.\n"
                "다른 실행 중인 앱/백그라운드 인스턴스를 종료한 뒤 이 창에서 [확장 연결 테스트]를 다시 누르세요."
                f"{owner_text}\n기존 브리지: status={status}, activeRequest={active}, build={build}"
            )
        if kind == "foreign_process":
            return (
                "43127 포트를 다른 프로그램이 사용 중이라 Gemini 브리지를 시작할 수 없습니다.\n"
                "해당 프로그램을 종료하거나 43127 사용 프로세스를 확인한 뒤 [확장 연결 테스트]를 다시 누르세요."
                f"{owner_text}"
            )
        return (
            "43127 포트가 사용 중이지만 소유 프로세스를 식별하지 못했습니다.\n"
            "터미널에서 lsof -nP -iTCP:43127 -sTCP:LISTEN 으로 확인한 뒤 점유 프로세스를 종료하고 "
            "[확장 연결 테스트]를 다시 누르세요."
        )

    def _ensure_local_bridge_server(self, show_dialog: bool = False) -> bool:
        if self.gemini_extension_bridge.bridge_server_started:
            return True
        try:
            self.gemini_bridge_server.start()
            logger.log(
                f"[GEMINI][BRIDGE_RECOVERED] 로컬 브리지 재기동 성공: "
                f"127.0.0.1:{self.gemini_bridge_server.port}"
            )
            return True
        except OSError:
            diag = self.gemini_bridge_server.diagnose_port_conflict()
            msg = self._bridge_port_conflict_message(diag)
            logger.log(
                f"[GEMINI][BRIDGE_RECOVERY_BLOCKED] kind={diag.get('kind')} "
                f"owner={diag.get('owner')} existing={diag.get('existing')}",
                "ERROR",
            )
            if show_dialog:
                messagebox.showwarning("Gemini 로컬 브리지 포트 충돌", msg)
            return False

    def _refresh_gemini_status(self):
        """Read the local heartbeat only. Never open a tab or restart the bridge."""
        if self._ui_notifications_closed:
            return
        if not self.gemini_web_enabled_var.get():
            label = "연동 꺼짐"
        else:
            diag = self.gemini_extension_bridge.preflight()
            label = {
                "ready": "연결됨",
                "heartbeat_never_received": "확장 응답 대기 · 연결 테스트 확인",
                "heartbeat_stale": "응답 끊김 · Gemini 탭 확인",
                "bridge_port_in_use": "포트 충돌 · 중복 실행 확인",
                "bridge_server_unavailable": "로컬 연결 불가",
                "extension_version_mismatch": "버전 불일치 · 확장 새로고침",
                "extension_identity_mismatch": "빌드 불일치 · 확장과 탭 새로고침",
                "auth_required": "Gemini 로그인 필요",
                "captcha": "Gemini 본인 확인 필요",
                "dom_unsupported": "Gemini 입력창 확인 필요",
                "busy_active_command": "답변 생성 중",
                "busy": "처리 중",
                "settling": "다음 요청 준비 중",
                "busy_orphaned": "이전 요청 잔류 · Gemini 탭 확인",
                "busy_stale_deadline": "생성 시간 초과",
            }.get(diag.status, diag.status)
            if diag.ready:
                label = "답변 대기 중" if diag.active_request_id else "연결됨"
                label += f" · {diag.extension_version} · {diag.heartbeat_age_ms / 1000:.1f}초 전 응답"
        if self.gemini_live_label.cget("text") != label:
            self.gemini_live_label.configure(text=label)
        self._gemini_status_timer = self.after(1000, self._refresh_gemini_status)

    def _test_chrome_connection(self):
        if not self._ensure_local_bridge_server(show_dialog=True):
            return
        diag = self.gemini_extension_bridge.preflight()
        identity = (
            f"앱이 요구하는 빌드  {self.runtime_versions['extension_build']}\n"
            f"Chrome 응답  {diag.extension_version or '미확인'} / {diag.content_build or '미확인'}"
        )
        if diag.ready:
            msg = f"일반 Chrome Gemini 확장 연결 성공\n\n{identity}\n마지막 응답 {diag.heartbeat_age_ms}ms 전"
            messagebox.showinfo("Gemini 연결 성공", msg)
            logger.log(f"[GEMINI/EXTENSION] 연결 성공 build={diag.content_build} ageMs={diag.heartbeat_age_ms}")
        else:
            detail = f"\n\n상세: {diag.message}" if diag.message else ""
            msg = (
                f"Gemini 확장 연결 실패: {diag.status}{detail}\n\n"
                f"{identity}\n로그인된 Gemini 탭과 확장 연결을 확인하세요."
            )
            messagebox.showwarning("Gemini 연결 실패", msg)
            logger.log(f"[GEMINI/EXTENSION] 연결 실패: {diag.message}", "WARNING")

    def _apply_neighbor_sweep_ui(self, is_sweep: bool):
        cfg_svc = getattr(self, "config_service", None)
        if is_sweep:
            if cfg_svc:
                enter_sweep_mode(cfg_svc)
            if not hasattr(self, "_saved_comment_mode"):
                self._saved_comment_mode = self.comment_mode_var.get()
            self.comment_mode_var.set("사용 안 함")
            self.comment_enabled_var.set(False)
            self.auto_comment_submit_var.set(False)
            if hasattr(self, "comment_mode_seg"):
                self.comment_mode_seg.configure(state="disabled")

            # 서로이웃만 처리 강제 및 잠금
            if not hasattr(self, "_saved_mutual_only"):
                self._saved_mutual_only = bool(self.neighbor_mutual_only_var.get())
            self.neighbor_mutual_only_var.set(True)
            if hasattr(self, "chk_neighbor_mutual"):
                self.chk_neighbor_mutual.configure(state="disabled")
        else:
            if cfg_svc:
                exit_sweep_mode(cfg_svc)
                if hasattr(self, "_saved_comment_mode"):
                    mode = self._saved_comment_mode
                    del self._saved_comment_mode
                    self.comment_mode_var.set(mode)
                    self.comment_enabled_var.set(mode != "사용 안 함")
                    self.auto_comment_submit_var.set(mode == "자동 등록")
                else:
                    cmt_en = bool(cfg_svc.get("comment_enabled", True))
                    auto_en = bool(cfg_svc.get("auto_comment_submit_enabled", False))
                    self.comment_enabled_var.set(cmt_en)
                    self.auto_comment_submit_var.set(auto_en)
                    if not cmt_en:
                        mode = "사용 안 함"
                    elif auto_en:
                        mode = "자동 등록"
                    else:
                        mode = "초안 검토"
                    self.comment_mode_var.set(mode)
            elif hasattr(self, "_saved_comment_mode"):
                mode = self._saved_comment_mode
                del self._saved_comment_mode
                self.comment_mode_var.set(mode)
                self.comment_enabled_var.set(mode != "사용 안 함")
                self.auto_comment_submit_var.set(mode == "자동 등록")

            if hasattr(self, "comment_mode_seg"):
                self.comment_mode_seg.configure(state="normal")

            # 서로이웃 잠금 해제 및 이전 설정 복원
            if hasattr(self, "_saved_mutual_only"):
                self.neighbor_mutual_only_var.set(self._saved_mutual_only)
                del self._saved_mutual_only
            if hasattr(self, "chk_neighbor_mutual"):
                self.chk_neighbor_mutual.configure(state="normal")

    def _on_neighbor_sweep_toggle(self):
        is_sweep = bool(self.neighbor_like_sweep_mode_var.get())
        self._apply_neighbor_sweep_ui(is_sweep)

    def _update_neighbor_options_state(self, is_neighbor: bool):
        if not hasattr(self, "neighbor_options_frame"):
            return
        if is_neighbor:
            if hasattr(self, "lbl_neighbor_opt_title"):
                self.lbl_neighbor_opt_title.configure(text_color="#38BDF8")
            if hasattr(self, "chk_neighbor_sweep"):
                self.chk_neighbor_sweep.configure(state="normal")
            if hasattr(self, "lbl_neighbor_sweep_hint"):
                self.lbl_neighbor_sweep_hint.configure(text_color="#94A3B8")
            if hasattr(self, "chk_neighbor_mutual"):
                is_sweep = bool(self.neighbor_like_sweep_mode_var.get()) if hasattr(self, "neighbor_like_sweep_mode_var") else False
                if is_sweep:
                    self.chk_neighbor_mutual.configure(state="disabled")
                else:
                    self.chk_neighbor_mutual.configure(state="normal")
            if bool(self.neighbor_like_sweep_mode_var.get()) if hasattr(self, "neighbor_like_sweep_mode_var") else False:
                self._apply_neighbor_sweep_ui(True)
        else:
            self._apply_neighbor_sweep_ui(False)
            if hasattr(self, "lbl_neighbor_opt_title"):
                self.lbl_neighbor_opt_title.configure(text_color="#64748B")
            if hasattr(self, "chk_neighbor_mutual"):
                self.chk_neighbor_mutual.configure(state="disabled")
            if hasattr(self, "chk_neighbor_sweep"):
                self.chk_neighbor_sweep.configure(state="disabled")
            if hasattr(self, "lbl_neighbor_sweep_hint"):
                self.lbl_neighbor_sweep_hint.configure(text_color="#475569")

    def _on_source_change(self):
        val = self.source_var.get()
        is_neighbor = (val == FeedSourceType.NEIGHBOR.value)
        self._update_neighbor_options_state(is_neighbor)

        if val == FeedSourceType.TARGETED_SEARCH.value:
            if hasattr(self, "neighbor_options_frame"):
                self.discovery_frame.pack(fill="x", padx=4, pady=2, before=self.neighbor_options_frame)
            else:
                self.discovery_frame.pack(fill="x", padx=4, pady=2)
            self.direct_url_frame.pack_forget()
        elif val == FeedSourceType.DIRECT.value:
            self.discovery_frame.pack_forget()
            if hasattr(self, "neighbor_options_frame"):
                self.direct_url_frame.pack(fill="x", padx=4, pady=2, before=self.neighbor_options_frame)
            else:
                self.direct_url_frame.pack(fill="x", padx=4, pady=2)
        else:
            self.discovery_frame.pack_forget()
            self.direct_url_frame.pack_forget()

    def _get_learning_stats_text(self) -> str:
        try:
            from services.user_learning_service import UserLearningService
            _, stats, profile = UserLearningService.get_learning_context()
            return f"코퍼스 현황: 전체 {stats['total_raw']}개 | 정제 {stats['cleaned']}개 | 사용자 수정본 {stats['user_edits']}개 | 프로필: {profile.version} (평균 {int(profile.avg_length)}자)"
        except Exception:
            return "코퍼스 현황: 로드 대기 중"

    def _refresh_learning_stats(self):
        if hasattr(self, "learning_stats_lbl"):
            self.learning_stats_lbl.configure(text=self._get_learning_stats_text())
        logger.log("  📚 [LEARNING] 개인화 문체 기준 및 코퍼스 통계를 새로고침했습니다.")

    def _update_ui_state(self, state: BotRuntimeState):
        is_paused = (state.current_state == FeedState.PAUSED)
        pause_reason = getattr(state, "pause_reason", "") or ""

        is_gemini_pause = is_paused and (
            pause_reason in ("gemini_circuit_breaker", "gemini_quality_gate", "gemini_generation_failure")
            or "Gemini" in (state.message or "")
        )

        if is_gemini_pause:
            if pause_reason == "gemini_circuit_breaker":
                self.status_msg_lbl.configure(
                    text="🚨 서킷 브레이커 작동: Gemini 3회 연속 실패 (확장 또는 브라우저 확인 필요)\n"
                         "▶ 재개 방법: 브라우저 확인 후 아래 [재시도] 또는 [로컬초안] 버튼을 클릭하세요.",
                    text_color="#F87171"
                )
            elif pause_reason == "gemini_quality_gate":
                self.status_msg_lbl.configure(
                    text=f"⚠️ Gemini 품질 기준 미달: {state.message}\n"
                         "▶ 재개 방법: 아래 [재시도], [로컬초안], [스킵] 또는 [▶️ 작업 재개] 버튼을 클릭하세요.",
                    text_color="#FBBF24"
                )
            else:
                self.status_msg_lbl.configure(
                    text=f"⚠️ Gemini 생성 실패: {state.message}\n"
                         "▶ 재개 방법: 브라우저 확인 후 아래 [재시도], [로컬초안] 또는 [스킵] 버튼을 클릭하세요.",
                    text_color="#F87171"
                )
        elif is_paused:
            self.status_msg_lbl.configure(
                text=f"⏸️ {state.message or '작업 일시정지됨'}\n"
                     "▶ 재개 방법: [▶️ 작업 재개] 버튼을 클릭하면 이어서 진행합니다.",
                text_color="#FBBF24"
            )
        else:
            self.status_msg_lbl.configure(text=f"상태: {state.message}", text_color="#E2E8F0")

        # Sync btn_pause text & color if active
        if hasattr(self, "btn_pause"):
            r_ctrl = getattr(self, "run_control", None)
            if r_ctrl:
                if r_ctrl.state == RunControlState.PAUSE_REQUESTED:
                    self.btn_pause.configure(state="disabled", text="⏳ 일시정지 요청 중...", fg_color="#D97706", hover_color="#B45309")
                elif is_paused or r_ctrl.state == RunControlState.PAUSED:
                    self.btn_pause.configure(state="normal", text="▶️ 작업 재개", fg_color="#2563EB", hover_color="#1D4ED8")
                elif r_ctrl.state == RunControlState.RUNNING:
                    self.btn_pause.configure(state="normal", text="⏸️ 일시정지", fg_color="#D97706", hover_color="#B45309")
            else:
                p_evt = getattr(self, "pause_event", None)
                if is_paused or (p_evt and p_evt.is_set()):
                    self.btn_pause.configure(text="▶️ 작업 재개", fg_color="#2563EB", hover_color="#1D4ED8")
                else:
                    self.btn_pause.configure(text="⏸️ 일시정지", fg_color="#D97706", hover_color="#B45309")

        unknown_text = f" | ⚠️ 미확정: {state.submission_unknown_count}" if state.submission_unknown_count > 0 else ""
        sampled_text = f"선정 {state.sampled_in_count}·등록 {state.comments_count}" if state.sampled_in_count > 0 else f"{state.comments_count}"
        progress_text = (
            f"방문 {state.visited_count} | 제한 통과 {state.guard_allowed_count}/{state.total_target_count} | 제한 제외 {state.guard_excluded_count}"
            if state.guard_allowed_count or state.guard_excluded_count
            else f"처리: {state.processed_count}/{state.total_target_count}"
        )
        progress_separator = "\n" if state.guard_allowed_count or state.guard_excluded_count else " | "
        self.badge_lbl.configure(
            text=f"{progress_text}{progress_separator}❤️ 공감: {state.likes_count} | 💬 댓글: {sampled_text} | ⏭️ 건너뜀: {state.skipped_count}{unknown_text}"
        )
        if state.current_post_title:
            self.ai_post_title_lbl.configure(text=f"현재 글: {state.current_post_title[:45]}")
        else:
            self.ai_post_title_lbl.configure(text="현재 글: -")

        if state.current_post_excerpt:
            self.ai_post_excerpt_lbl.configure(text=f"본문 요약: {state.current_post_excerpt[:70]}...")
        else:
            self.ai_post_excerpt_lbl.configure(text="본문 요약: -")

        button_state = "normal" if is_gemini_pause else "disabled"
        for button_name in ("btn_gemini_retry", "btn_gemini_local", "btn_gemini_skip"):
            button = getattr(self, button_name, None)
            if button:
                button.configure(state=button_state)

    def _retry_gemini(self):
        self.command_bridge.send_gemini_retry()

    def _use_local_once(self):
        self.command_bridge.send_gemini_use_local_once()

    def _skip_gemini_post(self):
        self._skip_to_next_post()

    def _copy_ai_prompt(self):
        prompt = self.state_mgr.get_snapshot().current_ai_prompt
        if not prompt:
            messagebox.showinfo("알림", "현재 준비된 AI 프롬프트가 없습니다. 피드 작업 시작 후 글에 진입하면 자동으로 생성됩니다.")
            return

        self.clipboard_clear()
        self.clipboard_append(prompt)
        self.update()
        logger.log("📋 [AI] Gemini 댓글 생성용 프롬프트가 클립보드에 복사되었습니다.")
        messagebox.showinfo("복사 완료", "AI 프롬프트가 클립보드에 복사되었습니다!\nGemini에 붙여넣어 댓글을 생성하세요.")

    def _apply_clipboard_comment(self):
        try:
            text = self.clipboard_get().strip()
        except Exception:
            text = ""

        if not text:
            messagebox.showwarning("경고", "클립보드에 댓글 텍스트가 없습니다. Gemini에서 생성된 댓글을 먼저 복사해 주세요.")
            return

        preset = self.comment_style_preset_var.get() if hasattr(self, "comment_style_preset_var") else "community"
        from services.comments.community_rhythm import FinalQualityGate
        gate_res = FinalQualityGate.validate_final_text(text, preset=preset, source="clipboard")
        if not gate_res.valid:
            logger.log(f"⚠️ [AI] 클립보드 댓글이 품질 게이트를 통과하지 못했습니다: [{gate_res.code}] {gate_res.reason} (매칭: {gate_res.matched})", "WARNING")
            messagebox.showwarning("품질 게이트 실패", f"클립보드 댓글이 품질 기준을 통과하지 못했습니다.\n\n- 사유: {gate_res.reason}\n- 위반 항목: {gate_res.matched or gate_res.code}")
            return

        self.command_bridge.send_apply_clipboard_comment(text)
        logger.log("📥 [AI] 클립보드의 댓글 텍스트를 현재 글 에디터에 적용 요청했습니다.")

    def _append_log(self, msg: str):
        try:
            # 1500행 초과 시 오래된 로그 트리밍하여 UI 버벅임 방지
            line_count = int(float(self.log_textbox.index("end-1c")))
            if line_count > 1500:
                self.log_textbox.delete("1.0", "200.0")

            # 사용자가 상단으로 스크롤하여 로그를 읽고 있는 중이면 자동 스크롤 보류
            should_scroll = True
            if hasattr(self.log_textbox, "_textbox"):
                yview = self.log_textbox._textbox.yview()
                should_scroll = (len(yview) >= 2 and yview[1] >= 0.95)

            self.log_textbox.insert("end", msg + "\n")
            if should_scroll:
                self.log_textbox.see("end")
        except Exception:
            try:
                self.log_textbox.insert("end", msg + "\n")
                self.log_textbox.see("end")
            except Exception:
                pass

    def _clear_log(self):
        self.log_textbox.delete("1.0", "end")

    def _reset_lock(self):
        status = ProfileLockManager.inspect(USER_DATA_DIR)
        if status.live_app_pid:
            messagebox.showwarning("초기화 불가", f"현재 앱 작업(PID {status.live_app_pid})이 실행 중입니다.\n작업을 먼저 중지해 주세요.")
            return
        if status.live_chromium_pid:
            messagebox.showwarning("초기화 불가", f"프로필을 사용하는 Chromium 브라우저(PID {status.live_chromium_pid})가 아직 실행 중입니다.\n브라우저 창을 먼저 닫아주세요.")
            return

        cleaned = ProfileLockManager.cleanup_stale_locks(USER_DATA_DIR)
        if cleaned:
            logger.log("🔓 남아있던 잔여 락 파일(SingletonLock 등)이 안전하게 초기화되었습니다.")
            messagebox.showinfo("초기화 완료", "잔여 락이 안전하게 초기화되었습니다.\n이제 작업을 시작하실 수 있습니다.")
        else:
            logger.log("🔓 프로필이 이미 정상 상태입니다.")
            messagebox.showinfo("알림", "정리할 잔여 락이 없습니다.")

    def _open_login_window(self):
        if ProfileLockManager.is_locked(USER_DATA_DIR):
            messagebox.showwarning("알림", "프로필이 이미 사용 중입니다. 락 상태를 확인하거나 기존 브라우저를 닫아주세요.")
            return

        self.btn_start.configure(state="disabled")

        def task():
            logger.log("==================================================")
            logger.log("🌐 [LOGIN] 네이버 로그인용 브라우저를 시작합니다...")
            logger.log("💡 브라우저 창에서 네이버 로그인을 완료하시면 자동으로 감지하여 저장합니다.")
            session = BrowserSession(headless=False)
            try:
                ctx = session.start()
                page = ctx.new_page()
                page.goto("https://nid.naver.com/nidlogin.login")

                login_detected = False
                while True:
                    try:
                        if not ctx.pages or all(p.is_closed() for p in ctx.pages):
                            break
                    except Exception:
                        break

                    # 0.5초마다 로그인 쿠키 성공 감지
                    is_logged_in, _ = NaverAuthGuard.check_login_cookies(ctx)
                    if is_logged_in:
                        login_detected = True
                        logger.log("✅ [LOGIN] 네이버 로그인 성공 감지! 세션이 영구 저장되었습니다.")
                        self.after(0, lambda: messagebox.showinfo("로그인 완료", "✅ 네이버 로그인이 성공적으로 완료 및 저장되었습니다!\n이제 [피드 작업 시작] 버튼을 눌러 작업을 진행하세요."))
                        break

                    import time
                    time.sleep(0.5)

                if not login_detected:
                    logger.log("ℹ️ [LOGIN] 로그인 브라우저가 종료되었습니다.")
            except Exception as e:
                logger.log(f"로그인 브라우저 오류: {e}", "ERROR")
            finally:
                session.close()
                self.after(0, lambda: self.btn_start.configure(state="normal"))

        threading.Thread(target=task, daemon=True).start()

    def _run_engagement_audit(self):
        """기존 이웃과 신청자를 한 번의 댓글 수집으로 함께 집계한다."""
        from tkinter import simpledialog
        from services.engagement_audit_service import EngagementAuditService
        import subprocess

        if ((self.worker_thread and self.worker_thread.is_alive())
                or (self.audit_thread and self.audit_thread.is_alive())):
            messagebox.showwarning("작업 중", "현재 작업이 끝난 뒤 반응 조회를 실행해 주세요.")
            return
        target_scope = "all"

        saved_id = self.config_service.get("my_blog_id", "")
        blog_id = simpledialog.askstring(
            "내 블로그 ID 입력",
            "반응자를 수집할 네이버 블로그 ID를 입력하세요 (예: iwbbt):",
            initialvalue=saved_id or "",
            parent=self
        )
        if not blog_id or not blog_id.strip():
            return

        blog_id = blog_id.strip()
        self.config_service.set("my_blog_id", blog_id)

        if ProfileLockManager.is_locked(USER_DATA_DIR):
            messagebox.showwarning("알림", "프로필이 사용 중입니다. 실행 중인 브라우저나 작업을 먼저 중지해 주세요.")
            return

        self.audit_stop_event = threading.Event()
        self.btn_engagement_audit.configure(state="disabled")
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")

        logger.log(f"👥 [AUDIT] '{blog_id}' 블로그 최근 글 반응자 수집을 시작합니다...")

        def task():
            session = BrowserSession(headless=True)
            try:
                ctx = session.start()
                page = ctx.new_page()
                res = EngagementAuditService.run_audit(
                    page=page,
                    my_blog_id=blog_id,
                    recent_post_count=int(self.config_service.get("engagement_audit_recent_posts", 5)),
                    target_scope=target_scope,
                    stop_event=self.audit_stop_event,
                )

                if res.get("success"):
                    rep = res["report"]
                    summary_csv = res.get("summary_csv_path", "")
                    summary_paths = res.get("summary_csv_paths", [summary_csv])
                    audit_st = rep.get("audit_state", "complete").upper()
                    xlsx_paths = res.get("summary_xlsx_paths", [])
                    workbook_path = res.get("workbook_path")
                    open_paths = [workbook_path] if workbook_path else xlsx_paths or summary_paths
                    msg = (
                        f"[이웃·신청자 공감/댓글 조회 완료 (상태: {audit_st})]\n\n"
                        f"• 기존 이웃: {rep.get('existing_buddies_count', 0)}명\n"
                        f"• 서로이웃 신청자: {rep.get('total_applicants_count', 0)}명\n"
                        f"• 기존 이웃 명단 수집: {rep.get('existing_collection_state', '확인 불가')}\n"
                        f"• 신청자 명단 수집: {rep.get('request_collection_state', '확인 불가')}\n"
                        f"• 신청자 댓글 수집: {rep.get('applicant_comment_state', '확인 불가')}\n"
                        f"• 조회 범위: 최근 내 글 {rep['recent_post_count']}개\n\n"
                        "그룹 기준 색상: 파랑 = 일반 그룹에서 공감 5회 이상 또는 댓글 3개 이상, "
                        "빨강 = 좋아요 그룹에서 공감 5회 이하 (사기꾼 그룹 제외, 수집이 완전할 때만 빨강).\n"
                        "일부 수집된 수는 확인된 최소 수입니다.\n\n"
                        + "\n".join(open_paths)
                        + "\n\n통합 엑셀의 '기존 이웃' / '서로이웃 신청자' 시트를 여시겠습니까?"
                    )

                    def show_dialog():
                        ans = messagebox.askyesno("감사 완료", msg)
                        if ans:
                            try:
                                subprocess.run(["open", *open_paths])
                            except Exception:
                                pass

                    self.after(0, show_dialog)
                else:
                    err_msg = res.get('error', 'unknown')
                    self.after(0, lambda msg=err_msg: messagebox.showwarning("수집 실패", f"조회 실패: {msg}"))
            except Exception as e:
                err_text = str(e)
                logger.log(f"❌ [AUDIT] 수집 중 오류: {err_text}", "ERROR")
                self.after(0, lambda msg=err_text: messagebox.showerror("오류", f"수집 중 오류 발생: {msg}"))
            finally:
                session.close()
                self.after(0, self._on_audit_finished)

        self.audit_thread = threading.Thread(target=task, daemon=True)
        self.audit_thread.start()

    def _on_audit_finished(self):
        self.btn_engagement_audit.configure(state="normal")
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    def _prepare_feed_run_control(self):
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.skip_event = threading.Event()
        self.run_control = RunControl(
            stop_event=self.stop_event,
            pause_event=self.pause_event,
            skip_event=self.skip_event,
            state_manager=self.state_mgr,
            execution_guard=screen_block_reason,
        )
        self.run_control.on_state_change = lambda st, reason: self._post_ui(self._sync_run_control_ui, st, reason)

    def _build_schedule_ui(self, tab):
        saved = self.run_schedule.current
        default_due = datetime.now(KST) + timedelta(hours=1)
        try:
            due = datetime.fromisoformat(saved.get("due_at", "")).astimezone(KST)
        except (ValueError, TypeError):
            due = default_due
        inputs = ctk.CTkFrame(tab, fg_color="transparent")
        inputs.pack(fill="x", padx=8, pady=(12, 4))
        self.schedule_date_entry = ctk.CTkEntry(inputs, width=130)
        self.schedule_time_entry = ctk.CTkEntry(inputs, width=90)
        self.schedule_count_entry = ctk.CTkEntry(inputs, width=75)
        for col, (label, entry, value) in enumerate((
            ("날짜", self.schedule_date_entry, due.strftime("%Y-%m-%d")),
            ("시간 (한국)", self.schedule_time_entry, due.strftime("%H:%M")),
            ("목표 개수", self.schedule_count_entry, str(saved.get("target_count", self.config_service.get("max_feed_items", 20))))
        )):
            ctk.CTkLabel(inputs, text=label).grid(row=0, column=col, sticky="w", padx=6)
            entry.grid(row=1, column=col, sticky="w", padx=6, pady=4)
            entry.insert(0, value)
            add_mac_clipboard_support(entry, self)
        actions = ctk.CTkFrame(tab, fg_color="transparent")
        actions.pack(fill="x", padx=14, pady=4)
        ctk.CTkButton(actions, text="예약 등록 / 변경", width=145, command=self._register_schedule).pack(side="left", padx=(0, 8))
        ctk.CTkButton(actions, text="예약 취소", width=100, command=self._cancel_schedule).pack(side="left")
        self.schedule_status_label = ctk.CTkLabel(tab, text="", anchor="w", justify="left", wraplength=740)
        self.schedule_status_label.pack(fill="x", padx=14, pady=8)
        ctk.CTkLabel(tab, text="1회 실행 · 앱 실행 필요 · 등록 시 피드 설정 저장 · 5분 초과 지연 시 만료", text_color="#94A3B8").pack(anchor="w", padx=14)
        self._render_schedule_status()

    def _schedule_is_busy(self):
        return bool(
            (self.worker_thread and self.worker_thread.is_alive())
            or (self.audit_thread and self.audit_thread.is_alive())
            or (hasattr(self, "btn_batch_generate_replies") and str(self.btn_batch_generate_replies.cget("text")) == "생성 중...")
            or getattr(self, "reply_session", None)
        )

    def _register_schedule(self):
        if self._schedule_is_busy():
            messagebox.showwarning("작업 중", "현재 작업이 끝난 뒤 예약을 등록해 주세요.")
            return
        try:
            settings = self._save_feed_settings()
            if settings is None:
                return
            self.run_schedule.register(
                self.schedule_date_entry.get(), self.schedule_time_entry.get(),
                self.schedule_count_entry.get(), settings,
            )
            logger.log(f"[SCHEDULE][ARMED] due={self.run_schedule.current['due_at']} target={self.run_schedule.current['target_count']}")
            self._sync_schedule_awake()
        except (ValueError, OSError) as exc:
            messagebox.showwarning("예약 등록 실패", str(exc))
        self._render_schedule_status()

    def _cancel_schedule(self):
        try:
            self.run_schedule.cancel()
            logger.log("[SCHEDULE][CANCELLED] 예약 취소")
            self._sync_schedule_awake()
        except OSError as exc:
            messagebox.showerror("예약 취소 실패", str(exc))
        self._render_schedule_status()

    def _render_schedule_status(self):
        reservation = self.run_schedule.current
        state = reservation.get("state")
        names = {
            "armed": "예약 대기", "dispatching": "시작 준비", "started": "예약 실행 시작됨",
            "cancelled": "예약 취소됨", "blocked": "다른 작업 실행 중으로 미실행",
            "expired": "5분 초과 지연으로 만료", "failed": "시작 실패 · 다시 예약 필요",
            "invalid": "예약 정보 오류", "interrupted": "이전 시작 중 앱 종료 · 다시 예약 필요",
        }
        text = names.get(state, "등록된 예약 없음")
        if reservation.get("due_at"):
            text += f"\n{reservation['due_at']} · 목표 {reservation.get('target_count', '?')}개"
        self.schedule_status_label.configure(text=text)

    def _sync_schedule_awake(self):
        active_worker = self.worker_thread and self.worker_thread.is_alive()
        if self.run_schedule.current.get("state") == "armed" or active_worker:
            self._schedule_awake.start()
        else:
            self._schedule_awake.stop()

    def _schedule_tick(self):
        if self._schedule_closing:
            return
        try:
            before = self.run_schedule.current.get("state")
            reservation = self.run_schedule.claim(busy=self._schedule_is_busy())
            if reservation:
                settings = reservation["settings"]
                requires_gemini = settings.get("gemini_web_enabled") and (settings.get("comment_enabled") or settings.get("auto_comment_submit_enabled"))
                if requires_gemini and not self._ensure_local_bridge_server(show_dialog=False):
                    self.run_schedule.finish("failed")
                else:
                    self.config_service.update_many(settings)
                    started = self._launch_feed_task()
                    self.run_schedule.finish("started" if started else "failed")
            if before != self.run_schedule.current.get("state"):
                logger.log(f"[SCHEDULE][STATE] state={self.run_schedule.current.get('state')}")
            self._render_schedule_status()
        except Exception as exc:
            logger.log(f"[SCHEDULE][ERROR] {exc}", "ERROR")
            # Never replay a claimed dispatch after an uncertain start.
            if self.run_schedule.current.get("state") == "dispatching":
                self.run_schedule.current = {**self.run_schedule.current, "state": "failed"}
                try:
                    self.run_schedule.finish("failed")
                except OSError:
                    pass
            self._render_schedule_status()
        finally:
            if not self._schedule_closing:
                if hasattr(self, "_schedule_awake"):
                    self._sync_schedule_awake()
                self._schedule_after_id = self.after(1000, self._schedule_tick)

    def _start_task(self):
        if getattr(self, "audit_thread", None) and self.audit_thread.is_alive():
            messagebox.showwarning("작업 중", "반응 조회가 끝난 뒤 피드 작업을 시작해 주세요.")
            return
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showwarning("경고", "이미 작업이 실행 중입니다.")
            return

        gemini_required = bool(
            self.gemini_web_enabled_var.get()
            and (self.comment_enabled_var.get() or self.auto_comment_submit_var.get())
        )
        if gemini_required and not self._ensure_local_bridge_server(show_dialog=True):
            return

        if self._save_feed_settings() is not None:
            self._launch_feed_task()

    def _save_feed_settings(self):

        # 1. 숫자 입력 검증
        try:
            max_items = int(self.max_items_entry.get().strip())
            comment_blog_limit = int(self.comment_blog_limit_entry.get().strip())
            act_min = float(self.action_min_entry.get().strip())
            act_max = float(self.action_max_entry.get().strip())
            excluded_min = float(self.excluded_min_entry.get().strip())
            excluded_max = float(self.excluded_max_entry.get().strip())
            if not 0 <= excluded_min <= excluded_max <= 300:
                raise ValueError("제외 글 대기는 0~300초 범위에서 최소값부터 입력하세요.")
            nxt_min = float(self.next_min_entry.get().strip())
            nxt_max = float(self.next_max_entry.get().strip())
            p_chance = float(self.pause_chance_entry.get().strip()) / 100.0
            p_min = float(self.pause_min_entry.get().strip())
            p_max = float(self.pause_max_entry.get().strip())
            settle_min = float(self.settle_min_entry.get().strip())
            settle_max = float(self.settle_max_entry.get().strip())
            pre_like_min = float(self.pre_like_min_entry.get().strip())
            pre_like_max = float(self.pre_like_max_entry.get().strip())
            post_like_min = float(self.post_like_min_entry.get().strip())
            post_like_max = float(self.post_like_max_entry.get().strip())
            auto_chance = float(self.auto_comment_chance_entry.get().strip()) / 100.0
            auto_cmt_min = float(self.auto_comment_delay_min_entry.get().strip())
            auto_cmt_max = float(self.auto_comment_delay_max_entry.get().strip())

            like_thresh = int(self.like_thresh_entry.get().strip())
            visitor_thresh = int(self.visitor_thresh_entry.get().strip())
            raw_rec_neighbor_max = self.recommendation_neighbor_count_max_var.get().strip() if hasattr(self, "recommendation_neighbor_count_max_var") else "0"
            try:
                rec_neighbor_max = int(raw_rec_neighbor_max) if raw_rec_neighbor_max else 0
                if rec_neighbor_max < 0:
                    rec_neighbor_max = 0
            except ValueError:
                rec_neighbor_max = 0

            if not (1 <= max_items <= 500):
                raise ValueError("목표 댓글/공감 수는 1~500 사이여야 합니다.")
            if not (1 <= comment_blog_limit <= 100):
                raise ValueError("블로그당 댓글 한도는 1~100 사이여야 합니다.")
            if not (0 <= act_min <= act_max <= 300) or not (0 <= nxt_min <= nxt_max <= 300):
                raise ValueError("동작 간격 및 다음 글 대기 시간 범위가 올바르지 않습니다.")
            if not (0 <= p_chance <= 1.0) or not (0 <= p_min <= p_max <= 3600):
                raise ValueError("Pause 확률(0~100%) 및 시간 범위가 올바르지 않습니다.")
            if not all((0 <= lo <= hi <= 300) for lo, hi in ((settle_min, settle_max), (pre_like_min, pre_like_max), (post_like_min, post_like_max), (auto_cmt_min, auto_cmt_max))):
                raise ValueError("세부 작업 간격 범위가 올바르지 않습니다.")
            if not (0.01 <= auto_chance <= 1.0):
                raise ValueError("댓글 작성 확률은 1~100% 사이여야 합니다.")
            if like_thresh < 1 or visitor_thresh < 1:
                raise ValueError("공감수 및 일 방문자 수 기준값은 1 이상이어야 합니다.")
        except ValueError as ve:
            messagebox.showwarning("입력 오류", str(ve) or "숫자 입력값을 확인해 주세요.")
            return

        source_val = self.source_var.get()
        direct_urls = []
        if source_val == FeedSourceType.DIRECT.value:
            raw_text = self.direct_url_textbox.get("1.0", "end-1c").strip()
            direct_urls = [u.strip() for u in raw_text.splitlines() if u.strip()]
            if not direct_urls:
                messagebox.showwarning("입력 오류", "URL 직접 입력 목록을 1개 이상 입력해 주세요.")
                return

        # 관심주제 설정 추출
        enabled_discovery_cats = [cat for cat, v in self.cat_vars.items() if v.get()]
        if not enabled_discovery_cats:
            enabled_discovery_cats = ["FOOD", "CAFE", "PARENTING", "LIVING", "TRAVEL", "LIFESTYLE"]

        raw_custom_q = self.custom_discovery_entry.get().strip()
        custom_queries_list = [q.strip() for q in raw_custom_q.split(",") if q.strip()]

        # Config 단조 업데이트 및 원자적 저장 (update_many 사용)
        auto_submit_val = bool(self.auto_comment_submit_var.get())
        comment_val = bool(self.comment_enabled_var.get()) or auto_submit_val
        cfg_data = {
            "feed_source": source_val,
            "discovery_categories": enabled_discovery_cats,
            "custom_discovery_queries": custom_queries_list,
            "max_feed_items": max_items,
            "comment_blog_limit": comment_blog_limit,
            "like_enabled": self.like_enabled_var.get(),
            "comment_enabled": comment_val,
            "auto_comment_submit_enabled": auto_submit_val,
            "auto_comment_chance": auto_chance,
            "auto_comment_delay_min": auto_cmt_min,
            "auto_comment_delay_max": auto_cmt_max,
            "comment_template": self.tmpl_textbox.get("1.0", "end-1c").strip(),
            "general_suffix": self.general_suffix_entry.get().strip(),
            "fixed_suffix": self.general_suffix_entry.get().strip(),
            "comment_style_preset": self.comment_style_preset_var.get(),
            "secret_comment": self.secret_comment_var.get(),
            "skip_on_comment_failure": self.skip_on_comment_failure_var.get(),
            "direct_urls": direct_urls,
            "neighbor_mutual_only": (True if (bool(self.neighbor_like_sweep_mode_var.get()) if hasattr(self, "neighbor_like_sweep_mode_var") else False) else (bool(self.neighbor_mutual_only_var.get()) if hasattr(self, "neighbor_mutual_only_var") else True)),
            "neighbor_like_sweep_mode": bool(self.neighbor_like_sweep_mode_var.get()) if hasattr(self, "neighbor_like_sweep_mode_var") else False,

            "pacing_enabled": self.pacing_enabled_var.get(),
            "action_delay_min": act_min,
            "action_delay_max": act_max,
            "excluded_post_delay_min": excluded_min,
            "excluded_post_delay_max": excluded_max,
            "next_post_delay_min": nxt_min,
            "next_post_delay_max": nxt_max,
            "random_pause_enabled": self.random_pause_var.get(),
            "random_pause_chance": p_chance,
            "random_pause_min": p_min,
            "random_pause_max": p_max,
            "page_settle_min": settle_min,
            "page_settle_max": settle_max,
            "pre_like_delay_min": pre_like_min,
            "pre_like_delay_max": pre_like_max,
            "post_like_delay_min": post_like_min,
            "post_like_delay_max": post_like_max,

            "like_popularity_guard_enabled": self.like_guard_chk_var.get(),
            "like_count_skip_threshold": like_thresh,
            "daily_visitor_guard_enabled": self.visitor_guard_chk_var.get(),
            "daily_visitor_skip_threshold": visitor_thresh,
            "daily_visitor_unknown_policy": self.unknown_policy_var.get(),
            "recommendation_neighbor_count_max": rec_neighbor_max,

            "ai_clipboard_enabled": True,
            "ai_context_max_chars": 700,
            "ai_prompt_style": "warm_short",

            "gemini_browser_mode": self.gemini_browser_mode_var.get(),
            "gemini_web_enabled": self.gemini_web_enabled_var.get()
        }
        self.config_service.update_many(cfg_data)
        logger.log(f"[CONFIG] 공감수 제외 기준: {like_thresh}개 | 추천피드 이웃수 상한: {rec_neighbor_max}명 (source=data/config.json)")
        return cfg_data

    def _launch_feed_task(self):
        # P0-10: 답글 생성 중 피드 시작 방지
        if hasattr(self, "btn_batch_generate_replies") and str(self.btn_batch_generate_replies.cget("text")) == "생성 중...":
            messagebox.showwarning("작업 진행 중", "내 글 답글 생성이 진행 중입니다. 답글 생성이 완료된 후 피드 작업을 시작해 주세요.")
            return

        self.btn_start.configure(state="disabled")
        if hasattr(self, "btn_batch_generate_replies"):
            self.btn_batch_generate_replies.configure(state="disabled")
        self.btn_pause.configure(state="normal", text="⏸️ 일시정지", fg_color="#D97706", hover_color="#B45309")
        self.btn_skip_post.configure(state="normal")
        self.btn_stop.configure(state="normal")
        self._prepare_feed_run_control()
        self.command_bridge.clear()

        controller = FeedController(
            config=self.config_service,
            history=self.history_store,
            state_mgr=self.state_mgr,
            stop_event=self.stop_event,
            command_bridge=self.command_bridge,
            pause_event=self.pause_event,
            gemini_extension_bridge=self.gemini_extension_bridge,
            skip_event=self.skip_event,
            run_control=self.run_control,
        )
        self.current_controller = controller

        def worker():
            try:
                self.run_control.checkpoint("before_feed_start")
                DisplayAwakeGuard.wake_display()
                self.run_control.checkpoint("after_display_wake")
                controller.run()
            except StopRequestedException:
                logger.log("[SESSION_GUARD] 잠금 대기 중 작업 중지됨")
            finally:
                self.after(0, self._on_task_finished)

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()
        return True

    def _sync_run_control_ui(self, state: RunControlState, reason: str = ""):
        if not hasattr(self, "btn_pause") or not self.worker_thread or not self.worker_thread.is_alive():
            return
        if state == RunControlState.PAUSE_REQUESTED:
            self.btn_pause.configure(state="disabled", text="⏳ 일시정지 요청 중...", fg_color="#D97706", hover_color="#B45309")
        elif state == RunControlState.PAUSED:
            self.btn_pause.configure(state="normal", text="▶️ 작업 재개", fg_color="#2563EB", hover_color="#1D4ED8")
        elif state == RunControlState.RUNNING:
            self.btn_pause.configure(state="normal", text="⏸️ 일시정지", fg_color="#D97706", hover_color="#B45309")

    def _toggle_pause(self):
        if not self.worker_thread or not self.worker_thread.is_alive():
            return
        if self.run_control.state in (RunControlState.PAUSED, RunControlState.PAUSE_REQUESTED):
            self.run_control.request_resume()
            logger.log("▶️ 작업을 다시 재개합니다.")
        else:
            self.run_control.request_pause("user_manual_pause")
            logger.log("⏸️ 일시정지 요청됨 (외부 호출 직전 정지 대기)...", "WARNING")

    def _skip_to_next_post(self):
        """현재 글 처리를 즉시 건너뛰고 다음 글로 바로 이동"""
        if not self.worker_thread or not self.worker_thread.is_alive():
            return
        logger.log("⏭️ [USER] 다음 글로 바로 넘어가기 버튼 클릭됨 (현재 글 스킵)")
        self.run_control.request_skip()
        if hasattr(self, "current_controller") and self.current_controller:
            self.current_controller.request_skip_current_post()
        else:
            self.command_bridge.send_skip_post()

    def _stop_task(self):
        if self.audit_thread and self.audit_thread.is_alive():
            self.audit_stop_event.set()
            logger.log("[AUDIT] 반응 조회 중지 요청됨")
        if self.worker_thread and self.worker_thread.is_alive():
            self.run_control.request_stop("user_stop")
            logger.log("⏹ 작업 중지 신호 전송됨: 현재 단계 완료 즉시 안전하게 종료합니다...", "WARNING")

    def _on_task_finished(self):
        self.btn_start.configure(state="normal")
        self.btn_pause.configure(state="disabled", text="⏸️ 일시정지", fg_color="#D97706", hover_color="#B45309")
        self.btn_skip_post.configure(state="disabled")
        self.btn_stop.configure(state="disabled")
        self.run_control.request_resume()
        self.current_controller = None
        if hasattr(self, "btn_batch_generate_replies"):
            eligible = [n for n in getattr(self, "_current_reply_nodes", []) if n.is_eligible_for_auto_reply]
            if eligible and getattr(self, "_reply_collection_status", "") == "complete":
                self.btn_batch_generate_replies.configure(state="normal")

    # ==================== [내 글 답글 도우미 핸들러] ====================
    def _load_my_recent_posts(self):
        blog_id = self.reply_blog_id_entry.get().strip()
        if not blog_id:
            messagebox.showwarning("입력 필요", "블로그 ID를 입력해 주세요.")
            return

        self.btn_load_recent_posts.configure(state="disabled", text="로딩 중...")
        for widget in self.reply_posts_scroll.winfo_children():
            widget.destroy()

        def worker():
            from services.my_blog_recent_posts import MyBlogRecentPostService
            posts = MyBlogRecentPostService.fetch_recent_posts_api(blog_id, max_count=25)

            def update_ui():
                self.btn_load_recent_posts.configure(state="normal", text="글 목록")
                if not posts:
                    ctk.CTkLabel(self.reply_posts_scroll, text="글을 불러오지 못했습니다.", font=ctk.CTkFont(size=11)).pack(pady=10)
                    return

                for p in posts:
                    p_card = ctk.CTkFrame(self.reply_posts_scroll, fg_color="#1E293B", corner_radius=6)
                    p_card.pack(fill="x", padx=2, pady=2)

                    row1 = ctk.CTkFrame(p_card, fg_color="transparent")
                    row1.pack(fill="x", padx=6, pady=(3, 0))
                    ctk.CTkLabel(row1, text=f"📅 {p['date']}", font=ctk.CTkFont(size=10), text_color="#94A3B8").pack(side="left")
                    ctk.CTkLabel(row1, text=f"💬 {p['comment_count']}개", font=ctk.CTkFont(size=10, weight="bold"), text_color="#38BDF8").pack(side="right")

                    title_btn = ctk.CTkButton(
                        p_card, text=p['title'][:35], font=ctk.CTkFont(size=11),
                        fg_color="transparent", hover_color="#334155", anchor="w",
                        command=lambda post_item=p: self._on_select_reply_post(post_item)
                    )
                    title_btn.pack(fill="x", padx=4, pady=(0, 3))

            self.after(0, update_ui)

        threading.Thread(target=worker, daemon=True).start()

    def _on_select_reply_post(self, post_item: dict):
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showwarning("작업 진행 중", "피드 작업이 실행 중입니다. 피드 작업을 중지하거나 완료한 후 답글 도우미를 사용해 주세요.")
            return

        self._current_selected_reply_post = post_item
        blog_id = self.reply_blog_id_entry.get().strip()
        log_no = post_item.get("log_no")

        self.reply_post_info_lbl.configure(text=f"📌 {post_item.get('title')[:35]}")
        self.reply_audit_status_lbl.configure(text="댓글 로드 중...", text_color="#FBBF24")
        self.btn_batch_generate_replies.configure(state="disabled")

        for widget in self.reply_threads_scroll.winfo_children():
            widget.destroy()

        loading_lbl = ctk.CTkLabel(self.reply_threads_scroll, text="인증 세션을 통해 본문 및 댓글 스레드를 전수 수집 중입니다...", font=ctk.CTkFont(size=11))
        loading_lbl.pack(pady=20)

        def worker():
            from services.my_blog_comment_thread_collector import MyBlogCommentThreadCollector
            from browser.session import BrowserSession

            result = None
            post_excerpt = ""
            post_excerpt_expanded = ""

            try:
                if self.reply_session is None or getattr(self.reply_session, "_closed_fully", False) or not getattr(self.reply_session, "context", None):
                    self.reply_session = BrowserSession(
                        headless=False,
                        viewport_width=430,
                        viewport_height=900,
                        stop_event=self.stop_event
                    )
                    self.reply_session.start()

                if not self.reply_page or getattr(self.reply_page, "is_closed", lambda: True)():
                    if self.reply_session.context and self.reply_session.context.pages:
                        self.reply_page = self.reply_session.context.pages[0]
                    elif self.reply_session.context:
                        self.reply_page = self.reply_session.context.new_page()

                page = self.reply_page
                if not page:
                    raise RuntimeError("답글 브라우저 페이지를 열 수 없습니다.")

                # P0-8: 실제 글 본문 수집 (1500자 기본 / 3000자 확장)
                post_url = f"https://m.blog.naver.com/{blog_id}/{log_no}"
                page.goto(post_url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1000)

                try:
                    raw_body = page.evaluate("""() => {
                        const ct = document.querySelector(".se-main-container, #postViewArea, .post_ct, .se_component_wrap");
                        return ct ? ct.innerText : document.body.innerText;
                    }""")
                    clean_body = re.sub(r"\s+", " ", raw_body or "").strip()
                    post_excerpt = clean_body[:1600]
                    post_excerpt_expanded = clean_body[:3200]
                except Exception as e:
                    logger.log(f"[REPLY_UI] 본문 추출 참고: {e}", "INFO")

                # 댓글 스레드 수집
                result = MyBlogCommentThreadCollector.collect_threads(
                    page, blog_id, log_no,
                    stop_event=self.stop_event,
                    expected_comment_count=post_item.get("comment_count")
                )
            except Exception as e:
                logger.log(f"[REPLY_UI] 댓글 스레드 수집 실패: {e}", "ERROR")

            def update_threads_ui():
                loading_lbl.destroy()
                if not result:
                    self.reply_audit_status_lbl.configure(text="❌ 로드 실패", text_color="#EF4444")
                    self.btn_batch_generate_replies.configure(state="disabled")
                    return

                self._current_reply_nodes = result.roots
                self._current_reply_post_excerpt = post_excerpt
                self._current_reply_post_excerpt_expanded = post_excerpt_expanded
                self._reply_collection_status = result.status
                self._reply_widget_map = {}

                nodes = result.roots
                eligible = [n for n in nodes if n.is_eligible_for_auto_reply]

                # P0-7 & P1-6: 상태 판정 및 통계 상세 표시
                if result.status == "complete":
                    self.reply_audit_status_lbl.configure(
                        text=f"✅ 전체 로드 완료 (원댓글 {len(nodes)} / 전체 노드 {result.loaded_total} / 표시 댓글수 {result.expected_total or result.loaded_total}) | 미답글 {len(eligible)}개",
                        text_color="#4ADE80"
                    )
                    # P0-7: COMPLETE일 때만 생성 버튼 활성화
                    self.btn_batch_generate_replies.configure(state="normal" if eligible else "disabled")
                elif result.status == "partial":
                    self.reply_audit_status_lbl.configure(
                        text=f"⚠️ 일부만 로드됨 ({result.loaded_total}/{result.expected_total or '?'}) - 전체 로드 필요",
                        text_color="#F87171"
                    )
                    self.btn_batch_generate_replies.configure(state="disabled")
                else:
                    self.reply_audit_status_lbl.configure(
                        text=f"❌ 로드 실패 ({result.failure_reason or '미확인'})",
                        text_color="#EF4444"
                    )
                    self.btn_batch_generate_replies.configure(state="disabled")

                if not nodes:
                    ctk.CTkLabel(self.reply_threads_scroll, text="댓글이 없거나 불러오지 못했습니다.", font=ctk.CTkFont(size=11)).pack(pady=15)
                    return

                for node in nodes:
                    card = ctk.CTkFrame(self.reply_threads_scroll, fg_color="#1E293B", corner_radius=6)
                    card.pack(fill="x", padx=4, pady=3)

                    # Top meta
                    top_r = ctk.CTkFrame(card, fg_color="transparent")
                    top_r.pack(fill="x", padx=6, pady=(3, 1))

                    nick_txt = f"👤 {node.nickname or '익명'}"
                    ctk.CTkLabel(top_r, text=nick_txt, font=ctk.CTkFont(size=11, weight="bold"), text_color="#E2E8F0").pack(side="left")
                    ctk.CTkLabel(top_r, text=node.date, font=ctk.CTkFont(size=10), text_color="#94A3B8").pack(side="left", padx=6)

                    # Tag
                    if node.is_secret:
                        tag_txt, tag_clr = "🔒 비밀댓글", "#64748B"
                    elif node.is_deleted:
                        tag_txt, tag_clr = "🗑️ 삭제됨", "#64748B"
                    elif node.existing_author_reply:
                        tag_txt, tag_clr = "✅ 답글완료", "#10B981"
                    elif not node.identity_valid:
                        tag_txt, tag_clr = "⚠️ 식별불가", "#64748B"
                    else:
                        tag_txt, tag_clr = "⚡ 미답글", "#F59E0B"
                    ctk.CTkLabel(top_r, text=tag_txt, font=ctk.CTkFont(size=10, weight="bold"), text_color=tag_clr).pack(side="right")

                    # Comment text
                    c_text_lbl = ctk.CTkLabel(card, text=node.text, font=ctk.CTkFont(size=11), wraplength=480, justify="left", anchor="w")
                    c_text_lbl.pack(fill="x", padx=6, pady=2)

                    # Existing reply (if any)
                    if node.existing_author_reply:
                        ex_frame = ctk.CTkFrame(card, fg_color="#0F172A", corner_radius=4)
                        ex_frame.pack(fill="x", padx=6, pady=2)
                        ctk.CTkLabel(ex_frame, text=f"↳ 내 답글: {node.existing_author_reply}", font=ctk.CTkFont(size=10), text_color="#38BDF8", wraplength=460, justify="left").pack(padx=4, pady=2, anchor="w")

                    # Reply editor area
                    reply_box = ctk.CTkFrame(card, fg_color="transparent")
                    reply_box.pack(fill="x", padx=6, pady=(2, 4))

                    reply_entry = ctk.CTkEntry(reply_box, placeholder_text="추천 답글이 여기에 표시됩니다...", font=ctk.CTkFont(size=11))
                    reply_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
                    self._reply_widget_map[node.comment_no] = reply_entry

                    # P1-6: 대상 노드가 아닌 경우 조작 버튼 disabled
                    btn_state = "normal" if node.is_eligible_for_auto_reply else "disabled"

                    btn_regen = ctk.CTkButton(
                        reply_box, text="🔄 재생성", width=55, height=22, font=ctk.CTkFont(size=10),
                        fg_color="#3B82F6", hover_color="#2563EB", state=btn_state,
                        command=lambda c_no=node.comment_no, nick=node.nickname, txt=node.text: self._regenerate_single_reply(c_no, nick, txt)
                    )
                    btn_regen.pack(side="left", padx=2)

                    ctk.CTkButton(
                        reply_box, text="📋 복사", width=45, height=22, font=ctk.CTkFont(size=10),
                        fg_color="#64748B", hover_color="#475569",
                        command=lambda ent=reply_entry: self._copy_reply_to_clipboard(ent)
                    ).pack(side="left", padx=2)

                    btn_insert = ctk.CTkButton(
                        reply_box, text="✍️ 답글창", width=55, height=22, font=ctk.CTkFont(size=10),
                        fg_color="#8B5CF6", hover_color="#7C3AED", state=btn_state,
                        command=lambda c_no=node.comment_no, ent=reply_entry: self._insert_reply_to_browser(c_no, ent)
                    )
                    btn_insert.pack(side="left", padx=2)

            self.after(0, update_threads_ui)

        threading.Thread(target=worker, daemon=True).start()

    def _generate_reply_workbook(self):
        """최근 글 3개의 본문·댓글을 모아 Gemini 추천 답글을 글당 1시트 엑셀로 만든다."""
        import subprocess

        if ((self.worker_thread and self.worker_thread.is_alive())
                or (self.audit_thread and self.audit_thread.is_alive())):
            messagebox.showwarning("작업 중", "현재 작업이 끝난 뒤 엑셀 생성을 실행해 주세요.")
            return
        blog_id = self.reply_blog_id_entry.get().strip()
        if not blog_id:
            messagebox.showwarning("입력 필요", "블로그 ID를 입력해 주세요.")
            return
        # 답글 탭이 열어 둔 창이 같은 프로필을 잡고 있으면 먼저 닫는다.
        if self.reply_session is not None:
            try:
                self.reply_session.close()
            except Exception:
                pass
            self.reply_session = None
            self.reply_page = None
        if ProfileLockManager.is_locked(USER_DATA_DIR):
            messagebox.showwarning("알림", "프로필이 사용 중입니다. 실행 중인 브라우저나 작업을 먼저 중지해 주세요.")
            return

        self.config_service.set("my_blog_id", blog_id)
        self.audit_stop_event = threading.Event()
        self.btn_reply_workbook.configure(state="disabled", text="생성 중...")
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.reply_audit_status_lbl.configure(text="엑셀 생성 준비 중...", text_color="#FBBF24")

        def set_progress(message: str):
            self.after(0, lambda m=message: self.reply_audit_status_lbl.configure(text=m, text_color="#FBBF24"))

        def task():
            from services.reply_workbook_service import ReplyWorkbookService
            session = None
            result = None
            error = ""
            try:
                session = BrowserSession(headless=True, stop_event=self.audit_stop_event)
                ctx = session.start()
                page = ctx.new_page()
                result = ReplyWorkbookService.run(
                    page=page,
                    bridge=self.gemini_extension_bridge,
                    blog_id=blog_id,
                    stop_event=self.audit_stop_event,
                    progress=set_progress,
                )
            except Exception as exc:
                error = str(exc)
                logger.log(f"[REPLY_BOOK] 실패: {exc}", "ERROR")
            finally:
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass

            def finish():
                self.btn_reply_workbook.configure(state="normal", text="엑셀 3개")
                self.btn_start.configure(state="normal")
                self.btn_stop.configure(state="disabled")
                if not result or not result.get("success"):
                    reason = error or (result or {}).get("error", "unknown")
                    self.reply_audit_status_lbl.configure(text=f"엑셀 생성 실패 ({reason})", text_color="#EF4444")
                    messagebox.showwarning("엑셀 생성 실패", f"엑셀을 만들지 못했습니다: {reason}")
                    return
                lines = []
                for s in result["sheets"]:
                    mark = "완료" if s["collection_status"] == "complete" else "일부" if s["collection_status"] == "partial" else "실패"
                    lines.append(f"- {s['title'][:28]}: 댓글 {s['loaded']}/{s['expected'] if s['expected'] is not None else '?'} ({mark}), 추천 답글 {s['generated']}/{s['eligible']}")
                color = "#4ADE80" if result["collection_state"] == "complete" else "#F87171"
                self.reply_audit_status_lbl.configure(text="엑셀 생성 완료", text_color=color)
                msg = "[답글 추천 엑셀 생성 완료]\n\n" + "\n".join(lines) + f"\n\n{result['path']}\n\n파일을 바로 여시겠습니까?"
                if messagebox.askyesno("엑셀 생성 완료", msg):
                    try:
                        subprocess.run(["open", result["path"]])
                    except Exception:
                        pass

            self.after(0, finish)

        self.audit_thread = threading.Thread(target=task, daemon=True)
        self.audit_thread.start()

    def _batch_generate_replies(self):
        # P0-10: Feed Gemini와 Reply Gemini 상호 배제 (Mutex)
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showwarning("작업 진행 중", "피드 작업이 실행 중입니다. 피드 작업을 중지하거나 완료한 후 답글을 생성해 주세요.")
            return

        if not getattr(self, "_current_reply_nodes", None):
            messagebox.showinfo("알림", "로드된 댓글이 없습니다.")
            return

        eligible = [n for n in self._current_reply_nodes if n.is_eligible_for_auto_reply]
        if not eligible:
            messagebox.showinfo("알림", "답글 생성이 필요한 미답글이 없습니다.")
            return

        p_info = getattr(self, "_current_selected_reply_post", {})
        post_title = p_info.get("title", "")
        post_excerpt = getattr(self, "_current_reply_post_excerpt", "")
        post_excerpt_expanded = getattr(self, "_current_reply_post_excerpt_expanded", "")

        self.btn_batch_generate_replies.configure(state="disabled", text="생성 중...")
        self.btn_start.configure(state="disabled")  # Feed 시작 방지

        def worker():
            from services.my_blog_reply_service import MyBlogReplyService

            targets = [{"comment_no": n.comment_no, "nickname": n.nickname, "text": n.text} for n in eligible]
            replies = MyBlogReplyService.generate_replies(
                self.gemini_extension_bridge,
                post_title=post_title,
                post_excerpt=post_excerpt,
                target_comments=targets,
                stop_event=self.stop_event,
                expanded_post_excerpt=post_excerpt_expanded,
            )

            def apply_replies():
                self.btn_batch_generate_replies.configure(state="normal", text="🤖 미답글 추천 생성")
                self.btn_start.configure(state="normal")  # Mutex 해제
                applied_count = 0
                for c_no, res_data in replies.items():
                    widget = self._reply_widget_map.get(c_no)
                    if widget and res_data.get("status") == "REPLY":
                        widget.delete(0, "end")
                        widget.insert(0, res_data.get("reply", ""))
                        applied_count += 1
                logger.log(f"[REPLY_UI] 추천 답글 {applied_count}개 적용 완료")
                messagebox.showinfo("완료", f"{applied_count}개의 댓글에 대한 추천 답글 생성이 완료되었습니다.")

            self.after(0, apply_replies)

        threading.Thread(target=worker, daemon=True).start()

    def _regenerate_single_reply(self, comment_no: str, nickname: str, text: str):
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showwarning("작업 진행 중", "피드 작업이 실행 중입니다. 피드 작업을 중지하거나 완료한 후 재생성해 주세요.")
            return

        widget = self._reply_widget_map.get(comment_no)
        if not widget:
            return

        p_info = getattr(self, "_current_selected_reply_post", {})
        post_title = p_info.get("title", "")
        post_excerpt = getattr(self, "_current_reply_post_excerpt", "")
        post_excerpt_expanded = getattr(self, "_current_reply_post_excerpt_expanded", "")

        widget.delete(0, "end")
        widget.insert(0, "생성 중...")
        self.btn_start.configure(state="disabled")

        def worker():
            from services.my_blog_reply_service import MyBlogReplyService
            res = MyBlogReplyService.generate_replies(
                self.gemini_extension_bridge,
                post_title=post_title,
                post_excerpt=post_excerpt,
                target_comments=[{"comment_no": comment_no, "nickname": nickname, "text": text}],
                stop_event=self.stop_event,
                expanded_post_excerpt=post_excerpt_expanded,
            )
            reply_item = res.get(comment_no, {})

            def update():
                self.btn_start.configure(state="normal")
                widget.delete(0, "end")
                if reply_item.get("status") == "REPLY":
                    widget.insert(0, reply_item.get("reply", ""))
                else:
                    widget.insert(0, "추천 답글 생성 실패")

            self.after(0, update)

        threading.Thread(target=worker, daemon=True).start()

    def _copy_reply_to_clipboard(self, entry_widget):
        text = entry_widget.get().strip()
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        messagebox.showinfo("복사 완료", "추천 답글이 클립보드에 복사되었습니다!\n네이버 블로그 댓글창에 바로 붙여넣기(Cmd+V)하세요.")

    def _insert_reply_to_browser(self, comment_no: str, entry_widget):
        text = entry_widget.get().strip()
        if not text:
            messagebox.showwarning("내용 없음", "추천 답글 내용이 없습니다.")
            return

        self.clipboard_clear()
        self.clipboard_append(text)

        # P0-9: 활성 인증 페이지에서 exact-readback 주입 (등록 버튼은 클릭하지 않음)
        injected = False
        if hasattr(self, "current_controller") and self.current_controller:
            sess = getattr(self.current_controller, "session", None)
            page = getattr(sess, "page", None) if sess else None
            if page:
                try:
                    reply_btn = page.locator(f"li[data-info*='{comment_no}'] a.u_cbox_btn_reply, #comment_{comment_no} a.u_cbox_btn_reply, li[data-info*='{comment_no}'] button.u_cbox_btn_reply").first
                    if reply_btn.count() > 0 and reply_btn.is_visible():
                        reply_btn.click(timeout=1500)
                        page.wait_for_timeout(300)

                    editor = page.locator("div.u_cbox_reply_area textarea, div.u_cbox_reply_area [contenteditable='true'], #naverComment__write_textarea").first
                    if editor.count() > 0:
                        editor.focus()
                        editor.fill(text)
                        tag_name = editor.evaluate("el => el.tagName")
                        readback = editor.input_value() if tag_name == "TEXTAREA" else editor.inner_text()
                        if readback.strip() == text.strip():
                            injected = True
                            logger.log(f"[REPLY_UI] 답글창 exact-readback 주입 성공 (comment_no={comment_no}, len={len(text)})")
                except Exception as e:
                    logger.log(f"[REPLY_UI] 브라우저 직접 주입 시도 중 참고(클립보드로 진행): {e}", "INFO")

        if injected:
            messagebox.showinfo(
                "답글 주입 완료",
                f"✅ 브라우저 답글 입력창에 정확히 입력되었습니다!\n\n[{text}]\n\n* 자동 등록되지 않았습니다. 내용을 확인하신 후 직접 [등록] 버튼을 누르세요."
            )
        else:
            logger.log(f"[REPLY_UI] 답글 텍스트 클립보드 복사 완료 (comment_no={comment_no}): {text}")
            messagebox.showinfo(
                "답글 복사 완료",
                f"📋 답글이 클립보드에 복사되었습니다!\n\n[{text}]\n\n우측 블로그 화면의 해당 댓글 [답글] 버튼을 누른 후 붙여넣기(Cmd+V)하세요.\n* 확인 후 직접 등록하시면 됩니다."
            )

    def _on_close(self):
        self._ui_notifications_closed = True
        if getattr(self, "_gemini_status_timer", None):
            self.after_cancel(self._gemini_status_timer)
        if self._ui_notifications_timer:
            self.after_cancel(self._ui_notifications_timer)
        self._schedule_closing = True
        if getattr(self, "_schedule_after_id", None):
            self.after_cancel(self._schedule_after_id)
        self._schedule_awake.stop()
        self.stop_event.set()
        self.audit_stop_event.set()
        if getattr(self, "reply_session", None):
            try:
                self.reply_session.stop()
            except Exception:
                pass
        try:
            self.gemini_bridge_server.stop()
        finally:
            self.destroy()


if __name__ == "__main__":
    from ui.log_clipboard_support import install_log_clipboard_support
    app = MainWindow()
    install_log_clipboard_support(app)
    app.mainloop()
