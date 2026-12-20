from unittest.mock import Mock, patch
import pytest
from scripts.local_draft import preview, UserLearningService


@patch.object(UserLearningService, "load_corpus", return_value=[])
def test_preview_uses_one_request_and_no_retry(_):
    answer = "창가에서 바다가 바로 보이는 게 좋네요"
    generate = Mock(return_value=answer)
    body = "창가에서 바다가 바로 보여요"
    assert preview("바닷가 카페", body, generate) == answer
    generate.assert_called_once()
    assert body in generate.call_args.args[0]
    for invalid in ["", "첫 줄\n둘째 줄", "<think>생각</think>", "짧음"]:
        generate.reset_mock()
        generate.return_value = invalid
        with pytest.raises(ValueError):
            preview("바닷가 카페", body, generate)
        generate.assert_called_once()


def test_missing_context_prevents_inference():
    generate = Mock()
    with pytest.raises(ValueError):
        preview("본문 없음", "  ", generate)
    generate.assert_not_called()
