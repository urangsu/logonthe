import os
import json
import tempfile
import shutil
from typing import Dict, Any, Optional
from app.models import FeedSourceType
from src.logger import logger

WORKSPACE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RUNTIME_CONFIG_PATH = os.path.join(WORKSPACE_DIR, "data", "config.json")
ROOT_CONFIG_PATH = os.path.join(WORKSPACE_DIR, "config.json")

DEFAULT_CONFIG_V2: Dict[str, Any] = {
    "schema_version": 3,
    "feed_source": FeedSourceType.TARGETED_SEARCH.value,
    "topic_filter_enabled": True,
    "discovery_categories": ["FOOD", "CAFE", "PARENTING", "LIVING", "TRAVEL", "LIFESTYLE"],
    "max_feed_items": 20,
    "comment_blog_limit": 2,
    "like_enabled": True,
    "comment_enabled": True,
    "auto_comment_submit_enabled": False,
    "auto_comment_chance": 0.60,
    "auto_comment_delay_min": 3.0,
    "auto_comment_delay_max": 6.0,
    "comment_template": "{비쥬얼이 참 좋네요|너무 좋아 보여요|보기만 해도 기분 좋아지는 글이네요}~",
    "general_suffix": "",
    "fixed_suffix": "",
    "recommendation_suffix_enabled": False,
    "recommendation_suffix": "",
    "recommendation_neighbor_count_max": 0,  # 추천피드 작성자 이웃 수 상한 (0: 제한 없음)
    "comment_style_preset": "community",
    "secret_comment": False,
    "browser_mode": "persistent",
    "direct_urls": [],

    # Pacing (작업 간격 및 랜덤 휴지)
    "pacing_enabled": True,
    "action_delay_min": 1.0,
    "action_delay_max": 2.5,
    "page_settle_min": 1.0,
    "page_settle_max": 2.0,
    "pre_like_delay_min": 5.0,
    "pre_like_delay_max": 10.0,
    "post_like_delay_min": 2.0,
    "post_like_delay_max": 5.0,
    "next_post_delay_min": 2.0,
    "next_post_delay_max": 5.0,
    "excluded_post_delay_min": 0.3,
    "excluded_post_delay_max": 0.8,
    "random_pause_enabled": True,
    "random_pause_chance": 0.10,
    "random_pause_min": 8.0,
    "random_pause_max": 20.0,

    # Like Popularity Guard (공감수 999+ 및 일방문자 1만+ 가드)
    "like_popularity_guard_enabled": True,
    "like_count_skip_threshold": 999,
    "daily_visitor_guard_enabled": True,
    "daily_visitor_skip_threshold": 10000,
    "daily_visitor_unknown_policy": "skip_like",

    # AI Gemini & Human-Like Composer Assistant
    "ai_clipboard_enabled": True,
    "ai_context_max_chars": 700,
    "ai_prompt_style": "warm_short",
    "ai_prompt_version": "3.5.0-reaction-planned",
    "allow_soft_laughter": True,
    "allow_soft_emoji": True,
    "append_fixed_suffix_to_ai": False,

    # Gemini Browser Mode: 기본은 일반 Chrome 확장 브리지,
    # Apple Events/Playwright 방식은 고급 진단용으로만 유지한다.
    "gemini_browser_mode": "extension_existing_chrome",
    "gemini_web_enabled": True,
    "gemini_bridge_port": 43127,
    "gemini_extension_version": "13.2.9",
    "gemini_response_timeout": 55.0,
    "allow_local_draft_on_gemini_failure": False,
    "gemini_mode": "new",
    "gemini_custom_url": "https://gemini.google.com/app/0a1545681329aa0a?hl=ko",
    "skip_on_comment_failure": True,

    # User Learning & Engagement Audit (v7.0)
    "user_learning_record_enabled": True,
    "auto_prompt_learning_enabled": False,
    "auto_style_apply_enabled": False,
    "my_blog_id": "",
    # V1.2 keeps the main automated workflow as the default.  The manual
    # helper is an explicit opt-in and never silently replaces the baseline.
    "workflow_mode": "assisted_auto",
    "neighbor_mutual_only": True,
    "neighbor_like_sweep_mode": False
}


def migrate_workflow_mode(data: Dict[str, Any]) -> Dict[str, Any]:
    """Map the retired assistant_mode flag without changing action settings."""
    migrated = dict(data)
    if migrated.get("workflow_mode") not in {"assisted_auto", "manual_helper"}:
        if "assistant_mode" in migrated:
            migrated["workflow_mode"] = "manual_helper" if bool(migrated["assistant_mode"]) else "assisted_auto"
        else:
            migrated["workflow_mode"] = "assisted_auto"
    return migrated


def migrate_engagement_audit_recent_posts(data: Dict[str, Any]) -> Dict[str, Any]:
    """기존 기본값 5개를 새 감사 기준 10개로 한 번 승격한다."""
    migrated = dict(data)
    try:
        current = int(migrated.get("engagement_audit_recent_posts", 10) or 10)
    except (TypeError, ValueError):
        current = 10
    if current == 5:
        current = 10
    migrated["engagement_audit_recent_posts"] = max(1, current)
    return migrated


def migrate_comment_style_preset(data: Dict[str, Any]) -> Dict[str, Any]:
    """프리셋이 미설정되거나 비어있는 경우에만 기본 프리셋('community')으로 설정하고 사용자 명시 선택은 보존"""
    migrated = dict(data)
    preset = str(migrated.get("comment_style_preset") or "").strip()
    if not preset:
        migrated["comment_style_preset"] = "community"
    return migrated


def migrate_ai_prompt_version(data: Dict[str, Any]) -> Dict[str, Any]:
    """이전 기본 프롬프트를 v3.5 ReactionPlan 기본값으로 승격한다."""
    migrated = dict(data)
    ver = str(migrated.get("ai_prompt_version") or "").strip()
    if not ver or ver in (
        "3.0",
        "3.1",
        "3.2",
        "3.3",
        "3.4",
        "3.0.0-grounded-human",
        "3.1.0-grounded-human",
        "3.2.0-grounded-human",
        "3.3.0-context-lean",
        "3.4.0-youthful-mobile",
    ):
        migrated["ai_prompt_version"] = "3.5.0-reaction-planned"
    return migrated


def normalize_auto_comment_config(data: Dict[str, Any]) -> Dict[str, Any]:
    """Clamp and fail-closed validation for auto comment submission parameters."""
    normalized = dict(data)
    try:
        chance = float(normalized.get("auto_comment_chance", 0.60))
        if chance != chance or chance < 0.0:  # NaN or negative
            chance = 0.0
        elif chance > 1.0:
            chance = 1.0
    except (TypeError, ValueError):
        chance = 0.60
    normalized["auto_comment_chance"] = chance

    try:
        d_min = float(normalized.get("auto_comment_delay_min", 3.0))
        if d_min != d_min:  # NaN
            d_min = 3.0
        else:
            d_min = max(0.0, d_min)
    except (TypeError, ValueError):
        d_min = 3.0

    try:
        d_max = float(normalized.get("auto_comment_delay_max", 6.0))
        if d_max != d_max:
            d_max = max(d_min, 6.0)
        else:
            d_max = max(d_min, max(0.0, d_max))
    except (TypeError, ValueError):
        d_max = max(d_min, 6.0)

    normalized["auto_comment_delay_min"] = d_min
    normalized["auto_comment_delay_max"] = d_max
    return normalized


from dataclasses import dataclass
from enum import Enum


class CommentWorkflowMode(str, Enum):
    NONE = "none"
    DRAFT_REVIEW = "draft_review"
    AUTO_SUBMIT = "auto_submit"


@dataclass(frozen=True)
class CommentWorkflowConfig:
    mode: CommentWorkflowMode
    effective_comment_enabled: bool
    effective_auto_submit_enabled: bool
    chance: float
    raw_comment_enabled: bool
    raw_auto_comment_submit_enabled: bool


def resolve_comment_workflow(data: Dict[str, Any]) -> CommentWorkflowConfig:
    """
    단일 유효 설정 해석 함수:
    | 댓글 초안 | 랜덤 자동 등록 | 기대 동작 |
    | OFF | OFF | NONE: 댓글 작업 없음 |
    | ON | OFF | DRAFT_REVIEW: 초안 생성 후 사용자 확인 대기 |
    | OFF | ON | AUTO_SUBMIT: 랜덤 선정 글 초안 생성 및 자동 등록 |
    | ON | ON | AUTO_SUBMIT: 랜덤 선정 글 초안 생성 및 자동 등록 |
    """
    raw_comment = bool(data.get("comment_enabled", False))
    raw_auto = bool(data.get("auto_comment_submit_enabled", False))
    norm = normalize_auto_comment_config(data)
    chance = float(norm.get("auto_comment_chance", 0.60))

    if raw_auto:
        mode = CommentWorkflowMode.AUTO_SUBMIT
        eff_comment = True
        eff_auto = True
    elif raw_comment:
        mode = CommentWorkflowMode.DRAFT_REVIEW
        eff_comment = True
        eff_auto = False
    else:
        mode = CommentWorkflowMode.NONE
        eff_comment = False
        eff_auto = False

    return CommentWorkflowConfig(
        mode=mode,
        effective_comment_enabled=eff_comment,
        effective_auto_submit_enabled=eff_auto,
        chance=chance,
        raw_comment_enabled=raw_comment,
        raw_auto_comment_submit_enabled=raw_auto,
    )


def migrate_config_v1_to_v2(old_data: Dict[str, Any]) -> Dict[str, Any]:
    """기존 config 구조를 v2 schema로 안전하게 변환"""
    cfg = DEFAULT_CONFIG_V2.copy()

    for k, v in old_data.items():
        if k in cfg:
            cfg[k] = v

    if "max_pages" in old_data:
        try:
            cfg["max_feed_items"] = max(5, int(old_data["max_pages"]) * 10)
        except Exception:
            cfg["max_feed_items"] = 20

    if "fixed_suffix" in old_data and "general_suffix" not in old_data:
        cfg["general_suffix"] = old_data["fixed_suffix"]

    cfg = migrate_workflow_mode(cfg)
    cfg = migrate_engagement_audit_recent_posts(cfg)
    cfg = migrate_ai_prompt_version(cfg)
    cfg["schema_version"] = 2
    # Keep this historical converter truthful. ConfigService.load immediately
    # applies the separate v2 -> v3 migration to the extension bridge.
    cfg["gemini_browser_mode"] = "existing_chrome_mac"
    return cfg


class ConfigService:
    def __init__(self, config_path: Optional[str] = None):
        if config_path:
            self.config_path = config_path
        elif os.path.exists(RUNTIME_CONFIG_PATH):
            self.config_path = RUNTIME_CONFIG_PATH
        elif os.path.exists(ROOT_CONFIG_PATH):
            self.config_path = ROOT_CONFIG_PATH
        else:
            self.config_path = RUNTIME_CONFIG_PATH

        self.data: Dict[str, Any] = self.load()

    def _atomic_save(self, data: Dict[str, Any]):
        """원자적(Atomic) 파일 저장 (임시 파일 생성 후 os.replace 교체)"""
        target_dir = os.path.dirname(self.config_path)
        os.makedirs(target_dir, exist_ok=True)

        temp_fd, temp_path = tempfile.mkstemp(dir=target_dir, prefix="config_", suffix=".tmp")
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp_path, self.config_path)
        except Exception as e:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            logger.log(f"[CONFIG] 설정 원자적 저장 실패: {e}", "WARNING")
            raise

    def load(self) -> Dict[str, Any]:
        if not os.path.exists(self.config_path):
            self._atomic_save(DEFAULT_CONFIG_V2)
            return DEFAULT_CONFIG_V2.copy()

        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)

            original_version = int(loaded.get("schema_version", 1) or 1)
            if original_version < 3:
                backup_path = self.config_path + f".v{original_version}.bak"
                if not os.path.exists(backup_path):
                    shutil.copy2(self.config_path, backup_path)

            if loaded.get("schema_version", 1) < 2:
                migrated = migrate_config_v1_to_v2(loaded)
                self._atomic_save(migrated)
                loaded = migrated

            if loaded.get("schema_version", 1) < 3:
                loaded = dict(loaded)
                loaded["schema_version"] = 3
                loaded["gemini_browser_mode"] = "extension_existing_chrome"
                loaded.setdefault("allow_local_draft_on_gemini_failure", False)
                self._atomic_save(loaded)

            merged = DEFAULT_CONFIG_V2.copy()
            merged.update(loaded)
            merged = migrate_workflow_mode(merged)
            merged = normalize_auto_comment_config(merged)
            merged = migrate_comment_style_preset(merged)
            merged = migrate_ai_prompt_version(merged)
            migrated_audit = migrate_engagement_audit_recent_posts(merged)
            if migrated_audit != merged:
                self._atomic_save(migrated_audit)
            return migrated_audit
        except Exception as e:
            logger.log(f"[CONFIG] 설정 로드 중 예외, 기본값 적용: {e}", "WARNING")
            return DEFAULT_CONFIG_V2.copy()

    def save(self, data: Dict[str, Any]):
        merged = DEFAULT_CONFIG_V2.copy()
        merged.update(self.data)
        merged.update(data)
        merged = migrate_workflow_mode(merged)
        merged = normalize_auto_comment_config(merged)
        merged = migrate_ai_prompt_version(merged)
        merged = migrate_engagement_audit_recent_posts(merged)
        merged["schema_version"] = 3
        self._atomic_save(merged)
        self.data = merged

    def update_many(self, values: Dict[str, Any]) -> Dict[str, Any]:
        """부분 딕셔너리 안전 병합 및 원자적 저장"""
        merged = DEFAULT_CONFIG_V2.copy()
        merged.update(self.data)
        merged.update(values)
        merged = migrate_workflow_mode(merged)
        merged = normalize_auto_comment_config(merged)
        merged = migrate_ai_prompt_version(merged)
        merged = migrate_engagement_audit_recent_posts(merged)
        merged["schema_version"] = 3
        self._atomic_save(merged)
        self.data = merged
        return self.data

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any):
        self.data[key] = value
        self.update_many({key: value})
