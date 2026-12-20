"""One local preview using a downloaded MLX model. Never open a feed or submit."""
import argparse
import os
from pathlib import Path

from services.ai_prompt import AIPromptBuilder
from services.comments.community_rhythm import FinalQualityGate, ResponseContaminationGate
from services.comments.grounding_gate import CommentGroundingGate
from services.comments.policy import CommentStylePolicy
from services.reaction_planner import ReactionContextPlanner
from services.user_learning_service import UserLearningService


def preview(title, body, generate_once):
    body = body.strip()
    if not body or len(body) > 1200 or len(title) > 200:
        raise ValueError("제목 200자 이하, 본문 발췌 1~1200자를 입력하세요")
    plan = ReactionContextPlanner.plan(title=title, excerpt=body)
    examples, _, profile = UserLearningService.get_learning_context(
        category=plan.domain, anchors=[plan.primary_anchor])
    policy = CommentStylePolicy.from_context(title=title, excerpt=body, style_profile=profile)
    prompt = AIPromptBuilder.build_v3_5(title=title, excerpt=body, reaction_plan=plan,
                                       style_profile=profile, style_policy=policy, corpus_examples=examples)
    text = generate_once(prompt).strip()
    if not text or len(text.splitlines()) != 1 or "<think" in text or "</think>" in text:
        raise ValueError("단일 댓글을 확인하지 못했습니다")
    if ResponseContaminationGate.validate(text).is_contaminated:
        raise ValueError("응답에 부가 설명이 포함됐습니다")
    quality = FinalQualityGate.validate(text, style_policy=policy, style_profile=profile, excerpt=body)
    if not quality.valid:
        raise ValueError(quality.code)
    grounding = CommentGroundingGate.validate(text, body, domain=plan.domain, reaction_plan=plan)
    if not grounding.valid:
        raise ValueError(grounding.code)
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--excerpt", required=True)
    args = parser.parse_args()
    folder = args.model.expanduser().resolve()
    if not (folder / "config.json").is_file() or not any(folder.glob("*.safetensors")):
        parser.error("다운로드한 MLX 모델 폴더를 지정하세요")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"

    def generate_once(prompt):
        from mlx_lm import generate, load
        model, tokenizer = load(str(folder), tokenizer_config={"trust_remote_code": False})
        tokens = tokenizer.apply_chat_template(
            [{"role": "user", "content": prompt}], tokenize=True,
            add_generation_prompt=True, enable_thinking=False)
        if len(tokens) > 2048:
            raise ValueError("입력 토큰이 많습니다. 발췌를 줄여 주세요")
        return generate(model, tokenizer, prompt=tokens, max_tokens=96, verbose=False)

    try:
        print(preview(args.title, args.excerpt, generate_once))
    except (ValueError, ImportError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
