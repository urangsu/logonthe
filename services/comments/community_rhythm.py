"""Shared final comment quality policy for the V13.1 community rhythm.

This module validates the text that is about to be submitted, regardless of
whether it came from Gemini, the local composer, a template, or the clipboard.
It deliberately does not clean, truncate, or otherwise rewrite candidate text.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Any, ClassVar, Dict, List, Optional, Tuple, Union
from services.food_comment_focus import FoodCommentFocus


class CommunityRhythmPreset(str, Enum):
    COMMUNITY = "community"
    CALM = "calm"
    THOUGHTFUL = "thoughtful"


@dataclass(frozen=True)
class CommentLengthPolicy:
    """Length limits and scoring band for one comment style preset."""

    minimum: int
    target_max: int
    preferred_min: int
    preferred_max: int
    maximum: int

    @property
    def min_length(self) -> int:
        return self.minimum

    @property
    def max_length(self) -> int:
        return self.maximum

    @property
    def preferred_range(self) -> Tuple[int, int]:
        return self.preferred_min, self.preferred_max

    def score(self, length: int) -> float:
        """Return a small, deterministic length score in the range 0..1."""
        if length < self.minimum or length > self.maximum:
            return 0.0
        if self.preferred_min <= length <= self.preferred_max:
            return 1.0
        if length < self.preferred_min:
            span = self.preferred_min - self.minimum
            return 0.0 if span == 0 else (length - self.minimum) / span
        if length > self.target_max:
            return 0.0
        span = self.target_max - self.preferred_max
        return 0.0 if span == 0 else (self.target_max - length) / span

    def band(self, length: int) -> str:
        if length < self.minimum:
            return "below_minimum"
        if length > self.maximum:
            return "above_maximum"
        if self.preferred_min <= length <= self.preferred_max:
            return "preferred"
        if length > self.target_max:
            return "long"
        return "acceptable"


COMMENT_POLICIES: Dict[Union[CommunityRhythmPreset, str], CommentLengthPolicy] = {
    CommunityRhythmPreset.COMMUNITY: CommentLengthPolicy(
        minimum=16, target_max=48, preferred_min=18, preferred_max=45, maximum=100
    ),
    CommunityRhythmPreset.CALM: CommentLengthPolicy(
        minimum=20, target_max=65, preferred_min=20, preferred_max=65, maximum=100
    ),
    CommunityRhythmPreset.THOUGHTFUL: CommentLengthPolicy(
        minimum=25, target_max=100, preferred_min=30, preferred_max=80, maximum=160
    ),
}

# A profile used only by the compatibility adapter in PositiveSafetyValidator.
# It keeps that public API's historic 12-character and period behavior while
# retaining the old validator's safety checks. New final text must use one of
# the public community rhythm presets above.
LEGACY_COMMENT_POLICY = CommentLengthPolicy(
    minimum=12, target_max=75, preferred_min=12, preferred_max=75, maximum=100
)


# ---------------------------------------------------------------------------
# 검증 실패 코드 분류 테이블
# 사실 위반(fact_violation): 본문에 없는 사실·경험을 지어내거나 본문과 모순됨. Hard-fail.
# 스타일 위반(style_penalty): 표현·형식·어조 문제. auto_repair 또는 재작성으로 복구 가능.
# 형식 오류(format_error): 텍스트 자체 구조 문제 (빈 문자열, 길이 초과 등).
# ---------------------------------------------------------------------------
_CODE_CATEGORIES: dict = {
    # fact_violation — 절대 등록 불가
    "unverified_service_fact": "fact_violation",
    "unsupported_content_claim": "fact_violation",
    "fabricated_texture": "fact_violation",
    "unsupported_texture": "fact_violation",
    "invented_causality": "fact_violation",
    "negation_inversion": "fact_violation",
    "mismatched_attribute_target": "fact_violation",
    "fake_experience": "fact_violation",
    "implied_shared_experience": "fact_violation",
    "food_focus_miss": "fact_violation",
    "semantic_mismatch": "fact_violation",
    # style_penalty — auto_repair/재작성으로 복구 시도 후 실패 시 FAILED
    "unnatural_food_expression": "style_penalty",
    "unnatural_eating_fun": "style_penalty",
    "laughter_or_emoticon": "style_penalty",
    "emoji": "style_penalty",
    "excessive_tilde": "style_penalty",
    "excessive_slang": "style_penalty",
    "excessive_decorations": "style_penalty",
    "banned_macro": "style_penalty",
    "formal_register": "style_penalty",
    "absolute_or_pressure": "style_penalty",
    "rude_slang": "style_penalty",
    "forbidden_period": "style_penalty",
    # format_error — 구조 문제
    "invalid_text": "format_error",
    "empty_text": "format_error",
    "too_short": "format_error",
    "length_exceeded": "format_error",
    "length_below_minimum": "format_error",
    "need_more_context": "format_error",
    "response_meta_contamination": "format_error",
    "response_multiline": "format_error",
    "response_wrapper": "format_error",
    "stale_season_reference": "style_penalty",
    "overused_phrase": "style_penalty",
}


@dataclass(frozen=True)
class FinalQualityResult:
    """Structured, UI-friendly outcome of final text validation."""

    valid: bool
    code: str
    reason: str
    text: str
    normalized_text: str
    preset: str
    source: Optional[str]
    length: int
    quality_band: str
    length_score: float
    matched: Optional[str] = None
    anchor_evidence: Optional[str] = None
    semantic_compatibility: Optional[bool] = None
    repetition_family: Optional[str] = None
    tone_score: float = 0.0

    @property
    def ok(self) -> bool:
        return self.valid

    @property
    def is_valid(self) -> bool:
        return self.valid

    @property
    def accepted(self) -> bool:
        return self.valid

    @property
    def rejection_code(self) -> Optional[str]:
        return None if self.valid else self.code

    @property
    def failure_code(self) -> Optional[str]:
        return self.rejection_code

    @property
    def reason_code(self) -> str:
        return self.code

    @property
    def violation_category(self) -> Optional[str]:
        """실패 코드의 카테고리: 'fact_violation' | 'style_penalty' | 'format_error' | None(통과)"""
        if self.valid:
            return None
        return _CODE_CATEGORIES.get(self.code, "unknown")


@dataclass(frozen=True)
class ContaminationResult:
    """Outcome of model response contamination analysis."""

    is_contaminated: bool
    code: str
    matched_pattern: Optional[str] = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return not self.is_contaminated

    @property
    def valid(self) -> bool:
        return not self.is_contaminated


class ResponseContaminationGate:
    """Pre-gate to inspect model response text for UI chrome, thinking, or status contamination."""

    VERSION = "2026-10-20-meta-v4"

    META_PATTERNS: ClassVar[Tuple[re.Pattern, ...]] = (
        re.compile(r"(?:이|이런|지금)\s*(?:느낌|톤|말투|댓글|문구|버전|방향).{0,24}(?:괜찮으신가요|괜찮으세요|마음에\s*드시나요|어떠신가요)"),
        re.compile(r"(?:이대로|(?:이|이런)\s*(?:댓글|문구|초안|답글|버전).{0,20}그대로).{0,35}(?:사용|올리|쓰|등록).{0,25}(?:괜찮|될까요)"),
        re.compile(r"(?:포인트|초점|톤|말투|스타일|버전)(?:을|를|은|는)?\s*(?:바꿔|바꾸어|변경해)\s*볼까요"),
        re.compile(r"(?:다른|추가)\s*(?:톤|말투|스타일|버전|포인트).{0,160}(?:확인해\s*보시겠|다듬어\s*드릴|바꿔\s*볼까요)"),
        re.compile(r"(?:다른|원하시는|원하는|추가|더)\s*(?:톤|말투|스타일|버전|포인트|표현|댓글|분위기|느낌|어조)[^\n]{0,180}(?:필요하(?:시면|신가요|세요)|원하시(?:면|나요)|말씀(?:해)?\s*주(?:세요|시면)|알려\s*주(?:세요|시면)|(?:써|적어|작성해|만들어|수정해|바꿔|추천해|다듬어)\s*드릴)"),
        re.compile(r"(?:댓글|문구|초안|버전)[^\n]{0,120}필요하(?:신가요|세요|시면)"),
        re.compile(r"(?:원하시면|필요하시면)[^\n]{0,100}(?:댓글|답글|초안|문구)[^\n]{0,80}(?:작성|생성|수정|만들|써)[^\n]{0,30}드릴"),
        re.compile(r"(?:댓글|답글|초안|문구)[^\n]{0,100}(?:작성|생성|수정|다듬|고쳐|만들|써)[^\n]{0,30}드릴(?:까요|게요|\s*수)"),
        re.compile(r"원하시면[^\n]{0,60}(?:말씀|알려|바꿔|수정|다듬|짧게|길게|더\s*\S+게)"),
        re.compile(r"(?:언제든|필요하(?:시)?면|원하시면|수정이?\s*필요)[^\n]{0,40}(?:말씀|알려)\s*주세요"),
        re.compile(r"(?:바꿔|다듬어|수정해|써|작성해|만들어)\s*드릴게요"),
        re.compile(r"(?:이런|이)\s*(?:느낌|톤|스타일|문구|댓글)\S*\s*어떠(?:세요|신가요|실까요|까요)"),
    )

    # 어시스턴트 래퍼(머리말/꼬리 괄호 설명) 패턴. strict 검증에서만 사용한다.
    WRAPPER_PATTERNS: ClassVar[Tuple[re.Pattern, ...]] = (
        re.compile(r"^\s*(?:here\s+(?:is|are)|sure|certainly|of\s+course)\b", re.IGNORECASE),
        re.compile(r"^\s*(?:물론이죠|물론입니다|네[,!]\s*(?:알겠|그럼|여기))"),
        re.compile(r"\((?:[^()\n]{0,40})(?:톤으로|버전|작성했|설명|참고|초안)(?:[^()\n]{0,30})\)\s*$"),
    )

    CONTAMINATION_PATTERNS: ClassVar[Tuple[re.Pattern, ...]] = (
        re.compile(r"initiating\s*the\s*analysis", re.IGNORECASE),
        re.compile(r"gemini의\s*응답", re.IGNORECASE),
        re.compile(r"gemini\s*response", re.IGNORECASE),
        re.compile(r"thinking\.\.\.", re.IGNORECASE),
        re.compile(r"thought\s*process", re.IGNORECASE),
        re.compile(r"analyzing\.\.\.", re.IGNORECASE),
        re.compile(r"generating\s*response", re.IGNORECASE),
        re.compile(r"show\s*thinking", re.IGNORECASE),
        re.compile(r"hide\s*thinking", re.IGNORECASE),
        re.compile(r"생각\s*중\.\.\.", re.IGNORECASE),
        re.compile(r"생각\s*과정\s*(?:숨기기|보기|더보기)?", re.IGNORECASE),
        re.compile(r"분석\s*중\.\.\.", re.IGNORECASE),
        re.compile(r"다른\s*답안\s*보기", re.IGNORECASE),
        re.compile(r"view\s*other\s*drafts", re.IGNORECASE),
        re.compile(r"model\s*response", re.IGNORECASE),
    )

    CONTAMINATION_EXACT_SUBSTRINGS: ClassVar[Tuple[str, ...]] = (
        "Initiating the Analysis",
        "Gemini의 응답",
        "Gemini response",
        "Show thinking",
        "Hide thinking",
        "생각 과정",
        "다른 답안 보기",
    )

    @classmethod
    def validate(cls, text: str, strict: bool = False) -> ContaminationResult:
        """strict=True: 모델 원시 응답용. 여러 줄 응답과 어시스턴트 래퍼도 오염으로 본다."""
        if not text:
            return ContaminationResult(
                is_contaminated=False,
                code="empty_text",
                reason="Text is empty"
            )

        norm = re.sub(r"[\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]", "", text).strip()
        meta_text = re.sub(r"\s+", " ", norm)
        for pattern in cls.META_PATTERNS:
            match = pattern.search(meta_text)
            if match:
                return ContaminationResult(
                    is_contaminated=True, code="response_meta_contamination",
                    matched_pattern=match.group(0),
                    reason="Model follow-up offer is not a blog comment",
                )
        if strict:
            lines = [ln for ln in norm.splitlines() if ln.strip()]
            if len(lines) >= 2:
                return ContaminationResult(
                    is_contaminated=True, code="response_multiline",
                    matched_pattern=lines[1][:40],
                    reason="Comment must be a single line",
                )
            for pattern in cls.WRAPPER_PATTERNS:
                match = pattern.search(norm)
                if match:
                    return ContaminationResult(
                        is_contaminated=True, code="response_wrapper",
                        matched_pattern=match.group(0),
                        reason="Assistant wrapper text around the comment",
                    )
        for sub in cls.CONTAMINATION_EXACT_SUBSTRINGS:
            if sub in norm:
                return ContaminationResult(
                    is_contaminated=True,
                    code="response_ui_contamination",
                    matched_pattern=sub,
                    reason=f"UI chrome or status substring detected: '{sub}'"
                )

        for pat in cls.CONTAMINATION_PATTERNS:
            m = pat.search(norm)
            if m:
                return ContaminationResult(
                    is_contaminated=True,
                    code="response_ui_contamination",
                    matched_pattern=m.group(0),
                    reason=f"UI chrome or thinking pattern detected: '{m.group(0)}'"
                )

        return ContaminationResult(
            is_contaminated=False,
            code="clean",
            reason="No UI contamination detected"
        )


PresetLike = Union[CommunityRhythmPreset, str]


class FinalQualityGate:
    """One policy gate for every final comment text source."""

    HARD_MAX_LENGTH: ClassVar[int] = 160
    MAX_LENGTH: ClassVar[int] = HARD_MAX_LENGTH
    LEGACY_PRESET: ClassVar[str] = "legacy"
    FINAL_TEXT_SOURCES: ClassVar[Tuple[str, ...]] = (
        "gemini",
        "local",
        "template",
        "clipboard",
    )

    FORMAL_SUBSTRINGS: ClassVar[Tuple[str, ...]] = (
        "합니다",
        "입니다",
        "됩니다",
        "보입니다",
        "느껴집니다",
        "생각됩니다",
        "판단됩니다",
        "추천드립니다",
        "추천드려요",
        "인상적입니다",
        "인상적이네요",
        "유용합니다",
        "도움이 됩니다",
        "좋을 것 같습니다",
        "방문하고 싶습니다",
        "먹어보고 싶습니다",
        "같습니다",
        "싶습니다",
        "습니다",
        "있습니다",
        "없습니다",
        "드립니다",
    )

    # Hard banned macros: blatant macro / opening boilerplate / hype words
    HARD_BANNED_MACROS: ClassVar[Tuple[str, ...]] = (
        "전반적으로",
        "전체적으로",
        "무엇보다",
        "라는 점",
        "라는 부분",
        "다는 점",
        "다는 부분",
        "알찬 정보",
        "알찬",
        "유익한 정보",
        "유익한",
        "유용한 정보",
        "좋은 정보",
        "구성이 돋보",
        "돋보",
        "정리가 잘 되어",
        "깔끔하게 잘 정리",
        "깔끔하게 정리",
        "잘 정리",
        "참고하기 좋",
        "좋은 포스팅",
        "포스팅 잘 봤어요",
        "포스팅 잘 읽었습니다",
        "오늘도 좋은 하루",
        "제 블로그에도",
        "소통해요",
        "서이추",
        "답방",
        "놀러 와주세요",
        "완성도가",
        "잘 보고 갑니다",
        "작성자님",
        "도움이 되었습니다",
        "관점이",
        "그중에서도",
        "정성 가득",
        "취향저격",
        "취저",
        "못 참죠",
        "강추",
        "방문각",
        "구매각",
    )

    # Soft conversational phrases: permissible standalone, forbidden when stacked (>= 2)
    SOFT_AI_PHRASES: ClassVar[Tuple[str, ...]] = (
        "특히",
        "한눈에",
        "사진 보니까",
        "글 보니까",
        "포스팅 보니까",
        "매력적",
        "인상적",
        "눈길을 끄",
        "구성이",
        "구성도",
        "조화가",
    )

    AI_SUMMARY_MACRO_PHRASES: ClassVar[Tuple[str, ...]] = HARD_BANNED_MACROS

    FAKE_EXPERIENCE_PHRASES: ClassVar[Tuple[str, ...]] = (
        "저도 가봤",
        "저도 먹어봤",
        "저도 써봤",
        "저도 구매했",
        "저도 이용해봤",
        "저도 예전에",
        "저희 아이도",
        "우리 강아지도",
        "우리 고양이도",
        "저희 집도",
        "저희 가족도",
        "가봤어요",
        "먹어봤어요",
        "써봤어요",
        "사용해봤",
        "구매해봤",
        "이용해봤",
        "주문해봤",
        "다녀왔어요",
        "방문했어요",
        "다녀왔",
        "방문했",
    )

    IMPLIED_SHARED_EXPERIENCE_PHRASES: ClassVar[Tuple[str, ...]] = (
        "공감돼요",
        "공감되네요",
        "완전 공감",
        "너무 공감",
        "저도 그래요",
        "저도 그래",
        "저도 같은 생각",
        "그 느낌 알 것 같아요",
        "그 느낌 알죠",
        "그 맛 알죠",
        "그 맛 알 것 같아요",
        "그 맛 알겠",
        "저도 이런 거 좋아해요",
        "저도 이런 스타일 좋아해요",
        "저도 좋아해요",
        "저도 좋아하는데",
    )

    _IMPLIED_SHARED_EXPERIENCE_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:공감\s*(?:돼|되|합|하|해|가|간|됩|갈|뿜|폭발|만땅)|완전\s*공감|너무\s*공감|적극\s*공감|폭풍\s*공감|무한\s*공감|"
        r"(?:그\s*(?:맛|느낌|기분|감정|마음)|저도)\s*(?:[가-힣\s]{0,15}?)(?:잘\s*)?(?:알\s*(?:죠|아요|것\s*같|겠)|압니다)|"
        r"저도\s*(?:[가-힣\s]{0,15}?)(?:그래|그렇|같은\s*생각|이런\s*(?:거|스타일)|좋아|사랑|애정|먹어봤|가봤|다녀왔|자주\s*먹|자주\s*가|호불호|잊지\s*못|취향저격)|"
        r"호불호\s*(?:가\s*)?갈리더|자주\s*(?:먹어|먹고|먹는|가요|가고|가는|사먹)|잊지\s*못해|잊지\s*못하)"
    )

    ABSOLUTE_OR_PRESSURE_PHRASES: ClassVar[Tuple[str, ...]] = (
        "반드시",
        "무조건",
        "꼭 사세요",
        "꼭 사셔야",
        "꼭 사시길",
        "꼭 가보세요",
        "꼭 가보셔야",
        "꼭 가보시길",
        "꼭 방문해보세요",
        "꼭 써보세요",
        "꼭 드셔보세요",
        "꼭 해보세요",
    )

    _ABSOLUTE_PRESSURE_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:반드시|무조건|꼭\s*(?:한\s*번\s*)?(?:사세|사야|사시|가세|가셔|가시|(?:방문해|들러|가|사|써|먹어|드셔)(?:보세|세요|셔야|시길|하십시오)))"
    )

    RUDE_SLANG_PHRASES: ClassVar[Tuple[str, ...]] = (
        "씨발",
        "시발",
        "ㅅㅂ",
        "병신",
        "ㅂㅅ",
        "븅신",
        "개새끼",
        "지랄",
        "꺼져",
        "닥쳐",
        "좆",
        "존나",
        "ㅈㄴ",
        "개같",
        "개쩐다",
        "미친놈",
        "미친년",
        "등신",
        "찐따",
        "fuck",
        "shit",
        "asshole",
    )

    EMOTICON_PHRASES: ClassVar[Tuple[str, ...]] = (
        ":)",
        ":-)",
        ":D",
        ":-D",
        ":P",
        ":p",
        ":-P",
        ":-p",
        ";)",
        ";-)",
        ";P",
        ";p",
        ";-P",
        ";-p",
        "^^",
        "^_^",
        "ㅎㅎ",
        "ㅋㅋ",
        "ㅠㅠ",
        "ㅜㅜ",
    )

    _LAUGHTER_RE: ClassVar[re.Pattern[str]] = re.compile(r"[ㅋㅎㅠㅜ]{1,}")
    _JAMO_EMOTICON_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?<![가-힣ㄱ-ㅎㅏ-ㅣ])[ㄱ-ㅎㅏ-ㅣ]{2,}(?![가-힣ㄱ-ㅎㅏ-ㅣ])"
    )
    _EMOJI_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:\u2764\ufe0f|"
        r"[\U0001F1E6-\U0001F1FF]{2}|"
        r"[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF]"
        r"(?:[\U0001F3FB-\U0001F3FF])?"
        r"(?:\u200D[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF](?:[\U0001F3FB-\U0001F3FF])?)*|"
        r"[\u2600-\u27BF]|"
        r"[\u3297\u3299][\ufe00-\ufe0f]?"
        r")"
    )
    _FAKE_EXPERIENCE_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:(?:저도|저는|제가|저희|우리)\s*(?:어제|지난번에?|지난|전에?|예전에?|직접|이미|한번|최근에?)?\s*"
        r"(?:가봤|먹어봤|써봤|구매했|구매해봤|이용해봤|주문해봤|다녀왔|방문했|사용해봤))|"
        r"(?:(?<![가-힣])(?:먹|가|써|사먹|다녀|주문해|시켜|구매해|방문해|이용해|사용해)(?:어|아)?(?:보니까|보니|봤는데|봤더니|본\s*(?:결과|경험)|봤어요|봤습니다))|"
        r"(?:(?<![가-힣])(?:직접\s*)?(?:갔더니|먹었더니|써봤더니|다녀왔더니))|"
        r"(?:(?:먹|쓰|사용하|집)다\s*보(?:니|면)[^.!?\n]{0,50}더(?:라구요|라고요|군요|라))|"
        r"(?:(?:가격|금액|계산|총액)[^.!?\n]{0,25}(?:나오|나가|들|붙|비싸|비싸지)더(?:라구요|라고요|군요|라))"
    )

    # P0-9 ~ P0-11: "먹다 + 재미" 기계적 결합 금지 패턴
    _EATING_FUN_CLICHE_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:먹|먹어|먹는|먹을|골라\s*먹|찍어\s*먹|섞어\s*먹|곁들여\s*먹|하나씩\s*먹|맛보는|맛볼|맛봐|씹는|씹을|씹어)[가-힣\s]{0,12}재미"
    )

    # P0-15 ~ P0-17: 전각 마침표(。) 및 소수점을 제외한 일반 마침표(.) 감지 패턴
    # 소수점((?<=\d)\.(?=\d))은 매칭하지 않음 (1.5kg, 3.5mm 보존)
    _FORBIDDEN_PERIOD_RE: ClassVar[re.Pattern[str]] = re.compile(r"。|(?<!\d)\.|\.(?!\d)")

    # Descriptive aliases make the policy easy to consume from UI and tests
    # without coupling callers to the internal naming of the lists above.
    BANNED_FORMAL_SUBSTRINGS: ClassVar[Tuple[str, ...]] = FORMAL_SUBSTRINGS
    BANNED_AI_SUMMARY_MACROS: ClassVar[Tuple[str, ...]] = AI_SUMMARY_MACRO_PHRASES
    BANNED_FAKE_EXPERIENCES: ClassVar[Tuple[str, ...]] = FAKE_EXPERIENCE_PHRASES
    BANNED_ABSOLUTE_PHRASES: ClassVar[Tuple[str, ...]] = ABSOLUTE_OR_PRESSURE_PHRASES
    BANNED_RUDE_SLANG: ClassVar[Tuple[str, ...]] = RUDE_SLANG_PHRASES

    @classmethod
    def policy_for(cls, preset: PresetLike = CommunityRhythmPreset.COMMUNITY) -> CommentLengthPolicy:
        if isinstance(preset, CommunityRhythmPreset):
            key = preset
        else:
            try:
                key = CommunityRhythmPreset(str(preset).lower())
            except ValueError as exc:
                raise ValueError(f"Unknown comment preset: {preset!r}") from exc
        return COMMENT_POLICIES[key]

    @classmethod
    def normalize(cls, text: str) -> str:
        return unicodedata.normalize("NFC", text)

    NON_EMOJI_SYMBOLS: ClassVar[frozenset[str]] = frozenset({
        "℃", "℉", "㎏", "㎎", "㎞", "㎝", "㎜", "㏄", "㎖", "ℓ", "㎡", "㎦",
        "©", "™", "®", "℗", "℠", "№", "℡", "§", "¶", "†", "‡", "※", "°",
    })

    @classmethod
    def _extract_emojis(cls, text: str) -> List[str]:
        if not text:
            return []
        matches = [m.group() for m in cls._EMOJI_RE.finditer(text)]
        return [em for em in matches if em not in cls.NON_EMOJI_SYMBOLS]

    @classmethod
    def validate(
        cls,
        text: str,
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
        allow_period: bool = False,
        legacy: bool = False,
        anchor_evidence: Optional[str] = None,
        semantic_compatibility: Optional[bool] = None,
        repetition_family: Optional[str] = None,
        style_profile: Optional[Any] = None,
        style_policy: Optional[Any] = None,
        excerpt: Optional[str] = None,
    ) -> FinalQualityResult:
        original = text if isinstance(text, str) else ""
        normalized = cls.normalize(original)
        effective_preset = cls.LEGACY_PRESET if legacy else str(preset.value if isinstance(preset, CommunityRhythmPreset) else preset).lower()
        policy = LEGACY_COMMENT_POLICY if legacy else cls.policy_for(preset)
        length = len(normalized)

        def result(
            valid: bool,
            code: str,
            reason: str,
            *,
            matched: Optional[str] = None,
            band: Optional[str] = None,
            score: Optional[float] = None,
        ) -> FinalQualityResult:
            return FinalQualityResult(
                valid=valid,
                code=code,
                reason=reason,
                text=original,
                normalized_text=normalized,
                preset=effective_preset,
                source=source,
                length=length,
                quality_band=policy.band(length) if band is None else band,
                length_score=policy.score(length) if score is None else score,
                matched=matched,
                anchor_evidence=anchor_evidence,
                semantic_compatibility=semantic_compatibility,
                repetition_family=repetition_family,
                tone_score=round((policy.score(length) * 0.8) + (0.2 if normalized.endswith("~") else 0.1), 2),
            )

        is_thoughtful = (effective_preset == CommunityRhythmPreset.THOUGHTFUL.value)
        is_user_source = source in ("user_edit", "user", "manual", "user_override")
        effective_allow_period = (
            allow_period
            or is_thoughtful
            or is_user_source
            or bool(style_policy and getattr(style_policy, "allow_period", False))
        )
        if not isinstance(text, str):
            return result(False, "invalid_text", "comment text must be a string")
        contamination = ResponseContaminationGate.validate(normalized)
        if contamination.code == "response_meta_contamination":
            return result(False, contamination.code, contamination.reason, matched=contamination.matched_pattern)
        period_match = cls._FORBIDDEN_PERIOD_RE.search(normalized)
        if not effective_allow_period and not legacy and period_match:
            matched = period_match.group(0)
            return result(False, "forbidden_period", f"period is forbidden: {matched}", matched=matched)
        if not legacy and not is_user_source and normalized.count("~") > (2 if is_thoughtful else 1):
            max_tilde = 2 if is_thoughtful else 1
            return result(False, "excessive_tilde", f"at most {max_tilde} tildes allowed", matched="~")
        strong_slang = re.findall(r"(?:^|[\s!?.,~])(헐|와|세상에|대박)(?=[\s!?.,~]|$)|미쳤|맛도리", normalized)
        if not legacy and not is_user_source and len(strong_slang) > (2 if is_thoughtful else 1):
            return result(False, "excessive_slang", "at most one strong slang expression is allowed")
        if semantic_compatibility is False:
            return result(False, "semantic_mismatch", "reaction is incompatible with its anchor")
        if length > policy.maximum:
            return result(False, "length_exceeded", f"comment exceeds {policy.maximum} characters", band="above_maximum", score=0.0)

        # 사용자 직접 편집본은 AI 초안용 문체 강제 규칙(격식체/매크로/이모지/가짜경험/최소길이)을 면제함
        if not is_user_source:
            # 1. 사실 및 경험 위반 우선 검사 (fact_violation)
            for phrase in cls.FAKE_EXPERIENCE_PHRASES:
                if phrase in normalized:
                    return result(False, "fake_experience", f"unverified past experience is forbidden: {phrase}", matched=phrase)
            fake_experience = cls._FAKE_EXPERIENCE_RE.search(normalized)
            if fake_experience:
                return result(
                    False,
                    "fake_experience",
                    f"unverified past experience is forbidden: {fake_experience.group()}",
                    matched=fake_experience.group(),
                )
            for phrase in cls.IMPLIED_SHARED_EXPERIENCE_PHRASES:
                if phrase in normalized:
                    return result(False, "implied_shared_experience", f"implied shared experience is forbidden: {phrase}", matched=phrase)
            implied_match = cls._IMPLIED_SHARED_EXPERIENCE_RE.search(normalized)
            if implied_match:
                matched_im = implied_match.group()
                return result(False, "implied_shared_experience", f"implied shared experience is forbidden: {matched_im}", matched=matched_im)
            if "공감" in normalized:
                return result(False, "implied_shared_experience", "the word '공감' is forbidden in AI generated comments", matched="공감")

            # 2. 문체 및 형식 위반 검사 (style_penalty)
            fun_match = cls._EATING_FUN_CLICHE_RE.search(normalized)
            if fun_match:
                return result(
                    False,
                    "unnatural_food_expression",
                    f"eating fun cliche is forbidden: {fun_match.group(0)}",
                    matched=fun_match.group(0),
                )

            for phrase in cls.FORMAL_SUBSTRINGS:
                if phrase in normalized:
                    return result(False, "formal_register", f"formal register is forbidden: {phrase}", matched=phrase)
            if not legacy:
                for phrase in cls.HARD_BANNED_MACROS:
                    if phrase in normalized:
                        return result(False, "banned_macro", f"summary or macro phrase is forbidden: {phrase}", matched=phrase)

                matched_soft = [p for p in cls.SOFT_AI_PHRASES if p in normalized]
                if len(matched_soft) >= 2:
                    return result(False, "banned_macro", f"multiple soft AI phrases: {', '.join(matched_soft)}", matched=matched_soft[0])
            for phrase in cls.ABSOLUTE_OR_PRESSURE_PHRASES:
                if phrase in normalized:
                    return result(False, "absolute_or_pressure", f"absolute or pressure wording is forbidden: {phrase}", matched=phrase)
            pressure_match = cls._ABSOLUTE_PRESSURE_RE.search(normalized)
            if pressure_match:
                matched_p = pressure_match.group()
                return result(False, "absolute_or_pressure", f"absolute or pressure wording is forbidden: {matched_p}", matched=matched_p)

            # 소프트 장식(웃음/이모지) 정책 판정
            allow_soft_laughter = False
            allow_soft_emoji = False
            max_decorations = 0

            if style_policy:
                allow_soft_laughter = getattr(style_policy, "allow_soft_laughter", False)
                allow_soft_emoji = getattr(style_policy, "allow_soft_emoji", False)
                max_decorations = getattr(style_policy, "max_combined_decorations", 1 if (allow_soft_laughter or allow_soft_emoji) else 0)
            elif style_profile:
                total_samples = getattr(style_profile, "total_samples", 0)
                allow_soft_laughter = bool((total_samples == 0 or total_samples >= 5) and getattr(style_profile, "laughter_ratio", 0.0) >= 0.05)
                allow_soft_emoji = bool((total_samples == 0 or total_samples >= 5) and getattr(style_profile, "emoji_ratio", 0.0) >= 0.03)
                max_decorations = 1 if (allow_soft_laughter or allow_soft_emoji) else 0

            laughter_matches = cls._LAUGHTER_RE.findall(normalized)
            emoji_matches = cls._extract_emojis(normalized)
            combined_decorations = len(laughter_matches) + len(emoji_matches)

            if combined_decorations > max_decorations:
                if emoji_matches and not allow_soft_emoji:
                    return result(False, "emoji", f"emoji is forbidden: {emoji_matches[0]}", matched=emoji_matches[0])
                if laughter_matches and not allow_soft_laughter:
                    return result(False, "laughter_or_emoticon", f"laughter marker is forbidden: {laughter_matches[0]}", matched=laughter_matches[0])
                return result(False, "excessive_decorations", f"at most {max_decorations} combined laughter or emoji allowed", matched=normalized)

            for phrase in cls.EMOTICON_PHRASES:
                if phrase in normalized:
                    if not (allow_soft_laughter and phrase in ("ㅎㅎ", "ㅋㅋ", "^^", "ㅠㅠ", "ㅜㅜ") and combined_decorations <= max_decorations):
                        return result(False, "laughter_or_emoticon", f"laughter or emoticon is forbidden: {phrase}", matched=phrase)
            if laughter_matches:
                if not (allow_soft_laughter and len(laughter_matches) <= max_decorations and all(len(m) <= 2 for m in laughter_matches)):
                    return result(False, "laughter_or_emoticon", f"laughter marker is forbidden: {laughter_matches[0]}", matched=laughter_matches[0])
            if emoji_matches:
                if not (allow_soft_emoji and len(emoji_matches) <= max_decorations):
                    return result(False, "emoji", f"emoji or symbol is forbidden: {emoji_matches[0]}", matched=emoji_matches[0])

        # 객관적 사실(무료 제공/리필/주차/영업시간/가격 수치 등) 주장 시 본문 근거 및 모순/부정 검증
        if not is_user_source and excerpt:
            excerpt_norm = cls.normalize(excerpt)

            # 1. 무료/리필 제공 주장 검증
            refill_claim = re.search(r"(?:리필(?:도|이)?\s*(?:되|가능|무료)|무료(?:로)?\s*리필|무한\s*리필|리필이라니)", normalized)
            free_claim = re.search(r"(?:무료(?:로)?\s*(?:주|제공|나오|되)|서비스로\s*(?:주|제공|나오))", normalized)

            if refill_claim:
                matched_claim = refill_claim.group()
                # 모순 검사: 본문에 리필 불가/안 됨/유료/없음이 명시된 경우
                if re.search(r"리필(?:은|이|도)?\s*(?:불가|안\s*됨|안\s*되|없|불가능|유료|추가금)", excerpt_norm):
                    return result(False, "unverified_service_fact", f"contradicts excerpt (refill forbidden): {matched_claim}", matched=matched_claim)
                # 근거 검사: 본문에 실제로 리필 또는 무한 관련 키워드가 있어야 함
                if not any(k in excerpt_norm for k in ("리필", "무한")):
                    return result(False, "unverified_service_fact", f"objective refill fact requires excerpt evidence: {matched_claim}", matched=matched_claim)

            if free_claim:
                matched_claim = free_claim.group()
                # 모순 검사: 서비스 없음/유료
                if re.search(r"(?:유료\s*(?:제공|결제)|서비스\s*(?:없|불가))", excerpt_norm):
                    return result(False, "unverified_service_fact", f"contradicts excerpt (free service not offered): {matched_claim}", matched=matched_claim)
                if not any(k in excerpt_norm for k in ("무료", "서비스", "공짜", "기본 제공", "기본제공")):
                    return result(False, "unverified_service_fact", f"objective free service fact requires excerpt evidence: {matched_claim}", matched=matched_claim)

            # 2. 영업시간/심야 주장 검증
            h24_claim = re.search(r"(?:24시간|24시\s*운영|올나잇)", normalized)
            late_claim = re.search(r"(?:밤\s*늦게까지|늦게까지\s*열|새벽까지)", normalized)

            if h24_claim:
                matched_claim = h24_claim.group()
                if re.search(r"(?:24시간|24시\s*운영|올나잇)(?:\s*영업)?\s*(?:이\s*)?(?:아니|아닙|아님|안\s*해|하지\s*않)", excerpt_norm):
                    return result(False, "unverified_service_fact", "contradicts excerpt (not open 24 hours)", matched=matched_claim)
                # 24시간 주장은 본문에 실제로 24시간/24시/올나잇이 명시되어 있어야 함
                if not any(k in excerpt_norm for k in ("24시", "24시간", "올나잇")):
                    return result(False, "unverified_service_fact", f"24-hour claim requires 24h evidence in excerpt: {matched_claim}", matched=matched_claim)
                # 모순 검사: 본문에 마감시간이 있는 경우 (24시간이 아님)
                if re.search(r"(?:마감\s*(?:시간|은)?\s*\d+시|\d+시(?:에)?\s*마감|영업\s*종료)", excerpt_norm) and not any(k in excerpt_norm for k in ("24시간", "24시")):
                    return result(False, "unverified_service_fact", f"contradicts excerpt closing time: {matched_claim}", matched=matched_claim)

            elif late_claim:
                matched_claim = late_claim.group()
                # 모순 검사: 이른 마감 (오후 5시~8시 또는 일찍 마감)
                if re.search(r"(?:오후\s*[5678]시|1[78]시|20시|일찍)\s*(?:에)?\s*마감", excerpt_norm):
                    return result(False, "unverified_service_fact", f"contradicts excerpt early closing: {matched_claim}", matched=matched_claim)
                if not any(k in excerpt_norm for k in ("늦게", "새벽", "심야", "야간", "24시", "23시", "24시간", "밤")):
                    return result(False, "unverified_service_fact", f"objective operating hours fact requires excerpt evidence: {matched_claim}", matched=matched_claim)

            # 3. 주차 제공 주장 검증
            parking_claim = re.search(r"(?:무료\s*주차|주차(?:도|가)?\s*(?:무료|되|가능|편하|있))", normalized)
            if parking_claim:
                matched_claim = parking_claim.group()
                # 모순 검사: 본문에 주차 불가/어려움/유료(무료 주장 시) 명시
                if re.search(r"주차(?:는|가|도)?\s*(?:불가|어렵|안\s*됨|안\s*되|힘들|불가능|없|지원\s*안)", excerpt_norm) or re.search(r"주차장(?:이|은)?\s*(?:없|협소)", excerpt_norm):
                    return result(False, "unverified_service_fact", f"contradicts excerpt parking limitation: {matched_claim}", matched=matched_claim)
                # 근거 검사: 주차 관련 키워드 존재
                if not any(k in excerpt_norm for k in ("주차", "발렛", "파킹", "주차장")):
                    return result(False, "unverified_service_fact", f"objective parking fact requires excerpt evidence: {matched_claim}", matched=matched_claim)
                # 무료 주장을 했는데 본문에 무료/지원/주차권 근거가 없는 경우
                if "무료" in matched_claim:
                    free_parking = re.search(r"무료\s*주차|주차(?:장)?(?:은|는|이|가|도)?\s*(?:\d+\s*시간\s*)?무료", excerpt_norm)
                    paid_parking = re.search(r"주차(?:장)?(?:은|는|이|가|도)?\s*유료|무료\s*주차(?:가|는)?\s*(?:아니|불가)", excerpt_norm)
                    if not free_parking or paid_parking:
                        return result(False, "unverified_service_fact", f"free parking claim requires free parking evidence: {matched_claim}", matched=matched_claim)

            # 4. 가격/할인 수치 날조 검증 (원문 가격 언급 없이 구체적 가격 단정)
            price_claim = re.search(r"\b(\d+[\d,]*\s*원|\d+\s*만\s*원)", normalized)
            if price_claim:
                matched_claim = price_claim.group()
                if matched_claim.replace(" ", "") not in excerpt_norm.replace(" ", ""):
                    return result(False, "unverified_service_fact", f"objective price claim requires excerpt evidence: {matched_claim}", matched=matched_claim)

        # 욕설(RUDE_SLANG)은 항상 금지
        for phrase in cls.RUDE_SLANG_PHRASES:
            if phrase in normalized.lower():
                return result(False, "rude_slang", f"rude slang is forbidden: {phrase}", matched=phrase)

        if not is_user_source:
            if length < policy.minimum:
                return result(False, "length_below_minimum", f"comment is shorter than {policy.minimum} characters", band="below_minimum", score=0.0)

        return result(True, "ok", "comment passed final quality policy")

    @classmethod
    def validate_final_text(
        cls,
        final_text: str,
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
        anchor_evidence: Optional[str] = None,
        semantic_compatibility: Optional[bool] = None,
        repetition_family: Optional[str] = None,
        style_profile: Optional[Any] = None,
        style_policy: Optional[Any] = None,
        excerpt: Optional[str] = None,
    ) -> FinalQualityResult:
        return cls.validate(
            final_text, preset=preset, source=source,
            anchor_evidence=anchor_evidence,
            semantic_compatibility=semantic_compatibility,
            repetition_family=repetition_family,
            style_profile=style_profile,
            style_policy=style_policy,
            excerpt=excerpt,
        )

    @classmethod
    def validate_text(
        cls,
        text: str,
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
    ) -> FinalQualityResult:
        return cls.validate_final_text(text, preset=preset, source=source)

    @classmethod
    def validate_final(
        cls,
        text: str,
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
    ) -> FinalQualityResult:
        return cls.validate_final_text(text, preset=preset, source=source)

    @classmethod
    def validate_combined_text(
        cls,
        body: str,
        suffix: str,
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
    ) -> FinalQualityResult:
        from services.comments.draft_service import DraftService
        combined = DraftService.compose_body_and_suffix(body, suffix)
        return cls.validate_final_text(combined, preset=preset, source=source)

    @classmethod
    def is_valid(
        cls,
        final_text: str,
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
    ) -> bool:
        return cls.validate_final_text(final_text, preset=preset, source=source).valid

    @classmethod
    def validate_candidate_text(cls, text: str, *, legacy: bool = False) -> FinalQualityResult:
        return cls.validate(text, legacy=legacy, allow_period=legacy)

    # Auto-repair codes: problems in Gemini output that can be mechanically fixed
    # without changing the semantic content of the comment.
    AUTO_REPAIRABLE_CODES: ClassVar[Tuple[str, ...]] = (
        "laughter_or_emoticon",
        "excessive_tilde",
        "excessive_slang",
        "emoji",
        "forbidden_period",
    )

    @classmethod
    def auto_repair(
        cls,
        text: str,
        gate_result: "FinalQualityResult",
        preset: PresetLike = CommunityRhythmPreset.COMMUNITY,
        *,
        source: Optional[str] = None,
        style_profile: Optional[Any] = None,
        style_policy: Optional[Any] = None,
        excerpt: Optional[str] = None,
    ) -> "tuple[Optional[str], FinalQualityResult]":
        """
        1-time mechanical repair for AUTO_REPAIRABLE_CODES violations.

        Returns:
            (repaired_text, new_gate_result) if repair succeeded and new result is valid.
            (None, original gate_result) if the code is not repairable or repair did not resolve the issue.

        This is intentionally conservative:
        - Only strips the exact matched offender, preserving all other text.
        - Does NOT rephrase or rewrite the comment.
        - If the repaired text still fails validation, we do NOT retry further.
        """
        if gate_result.valid or gate_result.code not in cls.AUTO_REPAIRABLE_CODES:
            return None, gate_result

        repaired = text

        if gate_result.code == "laughter_or_emoticon":
            # Remove all emoticon phrases.
            for phrase in cls.EMOTICON_PHRASES:
                repaired = repaired.replace(phrase, "")
            # ㅎㅅㅎ, ㄷㄷ, ㅇㅇ 같은 standalone 자모 토큰은 일부 글자만 남기지 말고 통째로 제거한다.
            repaired = cls._JAMO_EMOTICON_RE.sub("", repaired)
            # Remove remaining laughter markers (ㅋ, ㅎ, ㅠ, ㅜ sequences).
            repaired = cls._LAUGHTER_RE.sub("", repaired)
            repaired = repaired.strip()

        elif gate_result.code == "excessive_tilde":
            # Collapse runs of ~~~ down to a single ~
            repaired = re.sub(r"~{2,}", "~", repaired).strip()

        elif gate_result.code == "excessive_slang":
            # Remove matched slang expression (matched field holds the offender)
            if gate_result.matched:
                repaired = repaired.replace(gate_result.matched, "", 1).strip()

        elif gate_result.code == "emoji":
            # Remove emojis while preserving non-emoji symbols
            repaired = cls._EMOJI_RE.sub(
                lambda m: m.group() if m.group() in cls.NON_EMOJI_SYMBOLS else "",
                repaired,
            ).strip()

        elif gate_result.code == "forbidden_period":
            from services.draft import normalize_comment_punctuation
            repaired = normalize_comment_punctuation(repaired)

        if not repaired or repaired == text.strip():
            # Nothing changed or empty result after repair — not useful
            return None, gate_result

        new_result = cls.validate_final_text(
            repaired,
            preset=preset,
            source=source,
            style_profile=style_profile,
            style_policy=style_policy,
            excerpt=excerpt,
        )
        if new_result.valid:
            return repaired, new_result
        return None, gate_result



@dataclass(frozen=True)
class DraftInspectionResult:
    """5단계 초안 품질 검사 결과"""
    passed: bool
    stage: int  # 0: 통과, 1~5: 불합격 단계
    code: str
    feedback: str
    matched: Optional[str] = None

    @property
    def violation_category(self) -> Optional[str]:
        """실패 코드의 카테고리: 'fact_violation' | 'style_penalty' | 'format_error' | None(통과)"""
        if self.passed:
            return None
        return _CODE_CATEGORIES.get(self.code, "unknown")

    @property
    def is_fact_violation(self) -> bool:
        return self.violation_category == "fact_violation"

    @property
    def is_style_penalty(self) -> bool:
        return self.violation_category == "style_penalty"


class CommentDraftInspector:
    """
    실제 사람의 말투 반영 여부를 검증하는 5단계 초안 검사기 및 1회 재작성 피드백 생성기:
    1. 현재 글/요청에 해당하는 응답인가? (NEED_MORE_CONTEXT, 최소 길이)
    2. 본문에 없는 사실이나 경험을 지어냈는가? (거짓 방문/사용 경험)
    3. 상투적인 요약·평가·중복 마무리가 있는가? (설명조, 습관적 덧붙임)
    4. 최근 댓글과 지나치게 비슷한가? (어미/구조 반복)
    5. 실제 사용자 문체에서 벗어나는가? (격식체, 매크로 문구)
    """

    EXPLANATORY_PHRASES: ClassVar[Tuple[str, ...]] = (
        "부분을 이렇게 풀어주",
        "부분을 풀어주",
        "설명이 구체적이라",
        "설명이 자세해서",
        "구성이 돋보",
        "정리가 잘 되어",
        "깔끔하게 정리",
        "소개해주셔서",
        "한눈에 들어오네요",
        "이해하기 편하네요",
    )

    REPETITIVE_TAILS: ClassVar[Tuple[str, ...]] = (
        "참고해야겠",
        "참고할게요",
        "기억해둬야겠",
        "기억해둘게요",
        "한번 가봐야겠",
        "가봐야겠",
        "방문해봐야겠",
        "도움이 될 것 같",
        "도움이 되겠",
        "가보고 싶네요",
        "들러봐야겠",
        "좋겠어요",
    )

    UNVERIFIED_TEXTURE_WORDS: ClassVar[Tuple[str, ...]] = (
        "꼬독꼬독",
        "바삭바삭",
        "야들야들",
        "포슬포슬",
        "탱글탱글",
        "꾸덕",
        "쫄깃",
        "쫀득",
        "촉촉",
        "바삭",
    )

    UNVERIFIED_TASTE_WORDS: ClassVar[Tuple[str, ...]] = (
        "달달",
        "달콤",
        "매콤",
        "얼큰",
        "칼칼",
        "알싸",
        "단짠",
        "짭조름",
        "짭짤",
    )

    INVENTED_CAUSALITY_PATTERNS: ClassVar[Tuple[re.Pattern[str], ...]] = (
        re.compile(r"(?:구워서|튀겨서|삶아서|볶아서|쪄서|숙성해서|끓여서|훈제해서)\s*(?:더\s*)?(?:통통|촉촉|쫀득|쫄깃|부드럽|탱글|꼬독|고소|바삭|담백|맛있)"),
        re.compile(r"(?:조합이라|조합이라서)\s*(?:더\s*)?(?:꼬독|쫀득|바삭|고소|촉촉|담백)"),
    )

    @classmethod
    def inspect(
        cls,
        text: str,
        recent_comments: Optional[List[str]] = None,
        preset: PresetLike = CommunityRhythmPreset.THOUGHTFUL,
        excerpt: Optional[str] = None,
        source: Optional[str] = None,
        style_policy: Optional[Any] = None,
    ) -> DraftInspectionResult:
        if not text or not isinstance(text, str):
            return DraftInspectionResult(
                passed=False, stage=1, code="empty_text",
                feedback="댓글 텍스트가 비어 있습니다. 본문의 구체적 내용에 반응해주세요."
            )

        raw = text.strip()
        if raw == "NEED_MORE_CONTEXT":
            return DraftInspectionResult(
                passed=False, stage=1, code="need_more_context",
                feedback="NEED_MORE_CONTEXT"
            )

        # 사용자 직접 수정본(user_edit)은 AI 문체 제약(어미 중복, 과도한 부호, 사족 등) 면제
        is_user_edit = source in ("user_edit", "user", "manual", "user_override")

        normalized = FinalQualityGate.normalize(raw)
        norm_excerpt = FinalQualityGate.normalize(excerpt) if excerpt else ""

        # 1단계: 현재 글/요청 적합성 및 최소 길이
        if not is_user_edit and len(normalized) < 10:
            return DraftInspectionResult(
                passed=False, stage=1, code="too_short",
                feedback="댓글 길이가 너무 짧습니다. 본문의 구체적인 내용 하나를 언급하며 자연스럽게 작성해주세요."
            )

        # 2단계: 사실성 검사 (거짓 방문/사용 경험, 본문에 없는 식감 추측, 가짜 인과관계, 대상-속성 왜곡, 부정 왜곡)
        for phrase in FinalQualityGate.FAKE_EXPERIENCE_PHRASES:
            if phrase in normalized:
                return DraftInspectionResult(
                    passed=False, stage=2, code="fake_experience",
                    matched=phrase,
                    feedback=f"실제로 가봤거나 먹어봤다는 거짓 경험 표현('{phrase}')이 포함되어 있습니다. 방문/구매/사용 경험을 지어내지 말고, 본문 내용을 본 제3자의 시선에서 구체적 디테일에만 반응해주세요."
                )
        fake_match = FinalQualityGate._FAKE_EXPERIENCE_RE.search(normalized)
        if fake_match:
            matched_text = fake_match.group()
            return DraftInspectionResult(
                passed=False, stage=2, code="fake_experience",
                matched=matched_text,
                feedback=f"거짓 경험 표현('{matched_text}')이 포함되어 있습니다. 본문에 명시된 사실에 대해서만 반응해주세요."
            )

        # 2-1. 본문에 없는 식감 추측 검사
        if norm_excerpt:
            taste_guarantee = re.search(r"(?:국물|육수|맛|식감|풍미)[^.!?\n]{0,12}보장", normalized)
            if not is_user_edit and taste_guarantee and taste_guarantee.group() not in norm_excerpt:
                return DraftInspectionResult(
                    passed=False, stage=2, code="unsupported_taste",
                    matched=taste_guarantee.group(),
                    feedback="손님 수나 메뉴만 보고 맛을 보장하지 말고, 글에 드러난 선택이나 장면에 반응해 주세요.",
                )
            # Orthographic variants are evidence, not invented sensory details.
            texture_excerpt = norm_excerpt.replace("바사삭", "바삭")
            for tex_word in cls.UNVERIFIED_TEXTURE_WORDS:
                if tex_word in normalized and tex_word not in texture_excerpt:
                    return DraftInspectionResult(
                        passed=False, stage=2, code="unsupported_texture",
                        matched=tex_word,
                        feedback=f"본문에 언급되지 않은 식감 추측 표현('{tex_word}')이 포함되어 있습니다. 본문에 없는 식감이나 맛을 추측하지 말고 본문의 실제 내용에만 반응해주세요."
                    )

            # 2-1-B. 본문에 근거 없는 맛/풍미 단정 검사
            # P1: 한 글자 substring 오탐 방지.
            # "매" → 매장 때문에 매콤 근거로 오인 금지
            # "달" → 이번달 때문에 달달 근거로 오인 금지
            # "파" → 파스타 때문에 알싸 근거로 오인 금지
            # 모든 roots는 최소 2글자 이상의 실질적 phrase로 구성.
            taste_roots = {
                "달달": ("달달", "달콤", "단맛", "시럽", "설탕", "꿀", "스위트", "단 맛"),
                "달콤": ("달콤", "달달", "단맛", "시럽", "설탕", "꿀", "스위트", "단 맛"),
                "매콤": ("매콤", "맵다", "맵게", "고추", "청양", "양념", "핫소스", "마라", "얼큰"),
                "얼큰": ("얼큰", "칼칼", "국물", "해장", "찌개", "탕", "매운 국물"),
                "칼칼": ("칼칼", "얼큰", "국물", "고추", "청양"),
                # P1: "파" → "파스타"/"파운드케이크" 등 오탐 방지 → 2글자 이상 구체어만 허용
                "알싸": ("알싸", "마늘", "와사비", "겨자", "쪽파", "실파", "대파", "파채", "파절임", "파기름", "생강"),
                "단짠": ("단짠", "달콤", "짭짤", "간장", "달콤짭짤"),
                # P1: "짭" 단독은 너무 넓음 → "짭조름", "짭짤"처럼 2글자 이상 복합어만
                "짭조름": ("짭조름", "짭짤", "소금", "간장", "간이"),
                "짭짤": ("짭짤", "짭조름", "소금", "간장", "간이"),
            }
            for taste_word, roots in taste_roots.items():
                if taste_word in normalized:
                    if not any(r in norm_excerpt for r in roots):
                        return DraftInspectionResult(
                            passed=False, stage=2, code="unsupported_taste",
                            matched=taste_word,
                            feedback=f"본문에 언급되지 않은 맛 추측 표현('{taste_word}')이 포함되어 있습니다. 본문에 없는 맛이나 특징을 지어내지 말고 본문의 실제 사실에만 반응해주세요."
                        )

            # 2-2. 임의의 인과관계 왜곡 검사 (예: 구워서 더 촉촉)
            for pat in cls.INVENTED_CAUSALITY_PATTERNS:
                c_match = pat.search(normalized)
                if c_match and c_match.group() not in norm_excerpt:
                    return DraftInspectionResult(
                        passed=False, stage=2, code="invented_causality",
                        matched=c_match.group(),
                        feedback=f"본문에 없는 인과관계 표현('{c_match.group()}')이 포함되어 있습니다. 두 특징을 원인과 결과로 연결하지 말고 본문의 구체적 사실에만 반응해주세요."
                    )

            # 2-3. 반찬/부속 속성을 메인 메뉴 속성으로 왜곡 검사
            side_dish_words = ("반찬", "밑반찬", "김치", "깍두기", "피클", "단무지", "파절이", "양파절임", "샐러드", "무생채", "겉절이")
            side_attributes = ("아삭", "바삭", "매콤", "새콤", "정갈", "깔끔", "시원", "짭조름", "달콤")
            for side_kw in side_dish_words:
                if side_kw in norm_excerpt:
                    for attr in side_attributes:
                        if re.search(rf"(?:{side_kw})[^\.\n]{{0,25}}{attr}|{attr}[^\.\n]{{0,25}}(?:{side_kw})", norm_excerpt):
                            if attr in normalized and side_kw not in normalized:
                                # Match the attribute's adjacent subject/object,
                                # not an arbitrary adverb earlier in the sentence.
                                targets = list(re.finditer(
                                    rf"([가-힣]{{2,10}}?)(?:이|가|은|는)\s*(?:정말\s*|아주\s*)?{attr}", normalized,
                                )) + list(re.finditer(
                                    rf"{attr}(?:한|하게)?\s+([가-힣]{{2,10}})", normalized,
                                ))
                                for main_transfer in targets:
                                    raw_noun = main_transfer.group(1)
                                    target_noun = re.sub(r"(?:이라니|라니|에서|에게|으로|로|이|가|은|는|을|를|도|의)$", "", raw_noun) if raw_noun else ""
                                    target_is_side = any(side in target_noun for side in side_dish_words) if target_noun else False
                                    target_is_food = bool(target_noun and target_noun.endswith(
                                        tuple(FoodCommentFocus.RESTAURANT_DISHES + FoodCommentFocus.CAFE_DISHES)
                                        + ("고기", "탕", "국", "면", "밥"),
                                    ))
                                    target_has_attribute = bool(target_noun and re.search(
                                        rf"(?:{re.escape(target_noun)})(?:이|가|은|는|도)?\s*(?:정말\s*|아주\s*)?{attr}|{attr}(?:한|하게)?\s*(?:볶은\s*)?(?:{re.escape(target_noun)})",
                                        norm_excerpt,
                                    ))
                                    if (len(target_noun or "") >= 2
                                            and raw_noun not in ("바로", "너무", "정말", "진짜", "살짝", "완전")
                                            and target_is_food and not target_is_side and not target_has_attribute
                                            and target_noun in norm_excerpt):
                                        return DraftInspectionResult(
                                            passed=False, stage=2, code="mismatched_attribute_target",
                                            matched=f"{target_noun}+{attr}",
                                            feedback=f"본문에서 반찬({side_kw})의 특징으로 언급된 '{attr}'을(를) 다른 메뉴('{target_noun}')의 속성으로 잘못 연결했습니다. 본문의 정확한 대상에 반응해주세요."
                                        )

            # 2-4. 본문의 부정을 긍정으로 왜곡 검사 (예: 바삭하지 않다 -> 바삭하다)
            eval_attrs = ("바삭", "촉촉", "맵", "달콤", "부드럽", "신선", "짜", "기름지", "쫄깃", "뜨겁", "따뜻", "비리", "질기", "느끼")
            for attr in eval_attrs:
                neg_in_excerpt = re.search(rf"{attr}(?:하지\s*않|지\s*않|지\s*못|하진\s*않|진\s*않|은\s*아니|는\s*아니|지\s*않았|하지\s*않았)", norm_excerpt)
                if neg_in_excerpt:
                    aff_in_comment = re.search(rf"{attr}(?:하(?:고|며|여|서|면|네요|군요|ㅂ니다|요|아|어)|한\b|해|합)", normalized)
                    neg_in_comment = re.search(rf"{attr}[가-힣\s]{{0,10}}(?:않|못|아니)", normalized)
                    if aff_in_comment and not neg_in_comment:
                        return DraftInspectionResult(
                            passed=False, stage=2, code="negation_inversion",
                            matched=f"{attr} (본문: 부정 -> 초안: 긍정)",
                            feedback=f"본문에서 부정적으로 서술된 속성('{attr}')을 긍정으로 왜곡했습니다. 본문의 실제 서술을 있는 그대로 반영해주세요."
                        )

        # 사용자 직접 수정본은 AI 문체 제약(3, 4, 5단계) 면제
        if is_user_edit:
            return DraftInspectionResult(passed=True, stage=0, code="ok", feedback="", matched=None)

        # 3단계: 상투적인 요약·평가·중복 마무리 및 부자연스러운 댓글 표현
        fun_match = FinalQualityGate._EATING_FUN_CLICHE_RE.search(normalized)
        if fun_match:
            return DraftInspectionResult(
                passed=False,
                stage=3,
                code="unnatural_food_expression",
                matched=fun_match.group(0),
                feedback="음식을 '먹는 재미'라고 표현하지 말고 메뉴의 다양성, 선택지, 구성처럼 실제 댓글에서 자연스러운 표현으로 다시 써 주세요",
            )

        if any(rc and FinalQualityGate.normalize(rc.strip()) == normalized for rc in (recent_comments or [])[-5:]):
            return DraftInspectionResult(
                passed=False, stage=4, code="exact_duplicate",
                matched=normalized, feedback="최근 댓글과 완전히 같습니다. 현재 글의 다른 부분에 반응해주세요."
            )
        for phrase in cls.EXPLANATORY_PHRASES:
            if phrase in normalized:
                return DraftInspectionResult(
                    passed=False, stage=3, code="explanatory_tone",
                    matched=phrase,
                    feedback=f"글을 설명하거나 평가하는 문구('{phrase}')가 포함되어 있습니다. 설명조를 빼고 본문의 구체적인 디테일(메뉴, 비주얼, 사물 등)에 대한 짧은 반응 1문장으로 작성해주세요."
                )

        # 습관적 중복 마무리 ('좋겠어요'가 단문 반응일 때는 허용, 앞선 감탄에 사족으로 덧붙여진 경우만 차단)
        sentences = [s.strip() for s in re.split(r'[\n\.\?!~]+', normalized) if s.strip()]
        for tail in cls.REPETITIVE_TAILS:
            if tail in normalized:
                is_appended = False
                if tail == "좋겠어요":
                    if len(sentences) >= 2 and len(sentences[0]) >= 5:
                        is_appended = True
                    else:
                        prior_excl = re.search(
                            r"(?:[네구]요|[네구]염|대박|최고|예술|끝내주|완전|짱|미쳤|맛있(?:겠|어|네)|멋지|예쁘)[\s,~!]+.*좋겠어요",
                            normalized
                        )
                        is_appended = bool(prior_excl)
                else:
                    is_appended = (len(sentences) >= 2) or (normalized.find(tail) > (len(normalized) * 0.3))

                if is_appended:
                    return DraftInspectionResult(
                        passed=False, stage=3, code="repetitive_tail",
                        matched=tail,
                        feedback=f"마지막 문장에 습관적인 중복 마무리('{tail}')가 붙어 있습니다. 뒤의 군더더기를 삭제하고 본문의 구체적인 내용에 대한 1문장 반응만 남겨주세요."
                    )

        # 4단계: 최근 댓글과 반복 검사 (전체 일치 차단, 구조 클론 차단, 단순 어미 일치는 허용)
        if recent_comments:
            # 4-1. 문장 전체 동일
            for rc in recent_comments[-5:]:
                if rc and FinalQualityGate.normalize(rc.strip()) == normalized:
                    return DraftInspectionResult(
                        passed=False, stage=4, code="exact_duplicate",
                        matched=normalized,
                        feedback="최근 작성된 댓글과 완전히 동일한 문장입니다. 본문의 다른 내용에 반응해주세요."
                    )

            # 4-2. 구조적 템플릿 클론 ("... 진짜/너무/특히 ... 보여요" 템플릿 2회 이상 반복 시)
            clone_match = re.search(r"(?:진짜|너무|특히|더)\s*(?:맛있어|고소해|촉촉해|좋아|달콤해|예뻐)\s*(?:보여요|보이네요)", normalized)
            if clone_match:
                clone_count = 0
                for rc in recent_comments[-3:]:
                    if rc and re.search(r"(?:진짜|너무|특히|더)\s*(?:맛있어|고소해|촉촉해|좋아|달콤해|예뻐)\s*(?:보여요|보이네요)", FinalQualityGate.normalize(rc)):
                        clone_count += 1
                if clone_count >= 2:
                    return DraftInspectionResult(
                        passed=False, stage=4, code="structural_clone_detected",
                        matched=clone_match.group(),
                        feedback="최근 댓글과 동일한 감상 묘사 문장 구조('... 진짜/특히 ... 보여요')가 반복되고 있습니다. 설명형 문장 대신 본문의 다른 구체적인 사실(주문, 크기, 대기, 비교 등)에 반응해주세요."
                    )

            # 4-3. 동일한 어미/어구 반복 검사
            # 앞 댓글들과 같은 어미가 나왔다고 해서 무조건 반려하지 않고, 내용과 문장 구조까지 유사한 복제만 반려
            ending_tokens = ("네요", "겠어요", "겠네요", "보여요", "보이네요", "좋네요", "같아요", "있어요", "합니다", "입니다", "습니다", "듭니다")
            cand_clean = re.sub(r'[^가-힣]', '', normalized)
            cand_ending = next((tok for tok in ending_tokens if cand_clean.endswith(tok)), (cand_clean[-2:] if len(cand_clean) >= 2 else ""))
            if cand_ending:
                rep_count = 0
                matching_recent = []
                for rc in recent_comments[-3:]:
                    rc_clean = re.sub(r'[^가-힣]', '', rc.strip())
                    if rc_clean.endswith(cand_ending):
                        rep_count += 1
                        matching_recent.append(rc.strip())
                if rep_count >= 2:
                    is_clone = False
                    for mr in matching_recent:
                        # 1) 특정 감상/평가형 어구 동일 반복
                        if cand_ending in ("좋네요", "보여요", "보이네요", "같아요", "맛있네요", "최고네요"):
                            is_clone = True
                            break
                        # 2) 동일한 수식어 구조 복제
                        if re.search(r"(?:진짜|너무|특히|더)\s*[가-힣]+", normalized) and re.search(r"(?:진짜|너무|특히|더)\s*[가-힣]+", mr):
                            is_clone = True
                            break
                        # 3) 핵심 단어 2개 이상 공유
                        from services.comments.entities import extract_entity_tokens
                        cand_tokens = set(extract_entity_tokens(normalized))
                        mr_tokens = set(extract_entity_tokens(mr))
                        if len(cand_tokens & mr_tokens) >= 2:
                            is_clone = True
                            break

                    if is_clone:
                        return DraftInspectionResult(
                            passed=False, stage=4, code="repetition_detected",
                            matched=cand_ending,
                            feedback=f"최근 작성된 댓글과 동일한 어미/어구('{cand_ending}')가 반복되고 있습니다. 다른 자연스러운 어미나 새로운 시각의 반응을 선택해주세요."
                        )

        # 5단계: 실제 사용자 문체 이탈 (격식체/매크로 문구)
        formal_endings = FinalQualityGate.FORMAL_SUBSTRINGS + ("듭니다", "습니다", "있습니다", "없습니다", "드립니다")
        for phrase in FinalQualityGate.HARD_BANNED_MACROS:
            if phrase in normalized:
                return DraftInspectionResult(
                    passed=False, stage=5, code="banned_macro",
                    matched=phrase,
                    feedback=f"기계적인 블로그 매크로 문구('{phrase}')가 포함되어 있습니다. 매크로 표현을 지우고 본문 속 구체적인 내용에 편안한 일상체로 반응해주세요."
                )
        for phrase in formal_endings:
            if phrase in normalized:
                return DraftInspectionResult(
                    passed=False, stage=5, code="formal_register",
                    matched=phrase,
                    feedback=f"딱딱한 격식체 어미('{phrase}')가 사용되었습니다. 친근하고 편안한 일상 구어체 존댓말(~요, ~네요 등)로 바꿔주세요."
                )

        return DraftInspectionResult(
            passed=True, stage=0, code="ok", feedback="", matched=None
        )


__all__ = [
    "COMMENT_POLICIES",
    "CommentLengthPolicy",
    "CommunityRhythmPreset",
    "ContaminationResult",
    "ResponseContaminationGate",
    "FinalQualityGate",
    "FinalQualityResult",
    "DraftInspectionResult",
    "CommentDraftInspector",
]
