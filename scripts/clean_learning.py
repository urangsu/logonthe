"""Offline maintenance. Stop the assistant before applying changes."""
import argparse
import json
import os
import tempfile
from collections import Counter
from pathlib import Path

from services.user_learning_service import USER_LEARNING_FILE, UserLearningService


def clean_file(path, apply=False):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Refusing a symlink")
    original = path.read_bytes()
    rows = json.loads(original)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Expected an array of learning records")
    clean = UserLearningService.get_cleaned_corpus(rows)
    profile = UserLearningService.compute_style_profile(clean)
    report = {
        "original": len(rows), "reviewed_unique": len(clean),
        "excluded": len(rows) - len(clean),
        "decisions_kept": dict(Counter(row["decision"] for row in clean)),
        "with_anchor_in_both": sum(bool(row.get("anchor")) and
            row["anchor"] in (row.get("evidence_span") or "") and
            row["anchor"] in row["final_submitted"] for row in clean),
        "mean_length": profile.avg_length if clean else None,
        "question_ratio": profile.question_ratio if clean else None,
        "tilde_ratio": profile.tilde_ratio if clean else None,
    }
    if not apply or rows == clean:
        return report
    if not clean:
        raise ValueError("Refusing to replace a nonempty file with zero examples")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="user_learning_corpus.backup-",
                                     suffix=".json", delete=False) as handle:
        handle.write(original)
        handle.flush()
        os.fsync(handle.fileno())
        backup = Path(handle.name)
    if backup.read_bytes() != original:
        raise OSError("Backup verification failed")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
    try:
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        if json.loads(tmp.read_bytes()) != clean or path.read_bytes() != original:
            raise RuntimeError("File changed, aborting")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Back up and replace local corpus")
    args = parser.parse_args()
    if not Path(USER_LEARNING_FILE).is_file():
        parser.error("학습 자료가 없습니다. 개인용 묶음의 data 폴더를 확인하세요")
    print(json.dumps(clean_file(USER_LEARNING_FILE, args.apply), indent=2))
