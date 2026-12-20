import json
import unicodedata
import pytest
from scripts.clean_learning import clean_file
from services.user_learning_service import UserLearningService as Learning


def test_cleanup_backup_idempotence_and_exclusions(tmp_path):
    good = dict(origin="human_reviewed", decision_origin="user", decision="adopted",
                final_submitted="창가에서 강이 다 보이네요")
    rows = [good, dict(good, final_submitted=unicodedata.normalize("NFD", "창가에서강이 다 보이네요")),
            dict(good, origin="test", final_submitted="강물 색이 참 예쁘네요"),
            dict(good, origin=None, is_user_edited=True, final_submitted="바다가 가까이 보이네요"),
            dict(good, decision_origin="auto_submit", final_submitted="와 여긴 정말 가깝네요"),
            dict(good, decision="rejected", final_submitted="여기서 보는 노을 좋네요")]
    path = tmp_path / "records.json"
    path.write_text(json.dumps(rows))
    raw = path.read_bytes()
    report = clean_file(path)
    assert report["reviewed_unique"] == 1 and path.read_bytes() == raw
    assert "창가" not in str(report)
    assert clean_file(path, True) == report
    assert json.loads(path.read_bytes()) == Learning.get_cleaned_corpus(rows)
    clean_file(path, True)
    assert [p.read_bytes() for p in tmp_path.glob("*.backup-*.json")] == [raw]


@pytest.mark.parametrize("raw", ["{", "{}", "[null]", '[{"origin":"test"}]'])
def test_invalid_or_empty_result_never_replaces_source(tmp_path, raw):
    path = tmp_path / "records.json"
    path.write_text(raw)
    with pytest.raises(ValueError):
        clean_file(path, True)
    assert path.read_text() == raw
