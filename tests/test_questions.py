import json

import pytest

from omniedu_eval.config import EvaluationError
from omniedu_eval.questions import Answer, Question, build_submission, parse_questions


def question(kind=1, **extra):
    raw = {
        "id": "900",
        "queId": "100",
        "queType": kind,
        "content": "题目",
        "questionOptions": [{"optKey": "A", "content": "错误"}, {"optKey": "B", "content": "正确"}],
        "numSpace": 2,
    }
    return Question({**raw, **extra})


def answer(**extra):
    return Answer.model_validate(
        {
            "question_id": "100",
            "choice_keys": ["B"],
            "blank_answers": [],
            "text_answer": "",
            "confidence": 0.9,
            "explanation": "依据",
            "sources": [],
            **extra,
        }
    )


def test_original_option_keys_are_not_shuffled_twice():
    q = question(objectiveSeq="BA", submitAnswerId="555")
    payload = q.submission(answer())
    assert payload["objectiveAnswer"] == "B"
    assert payload["objectiveSeq"] == "BA"
    assert payload["queId"] == "100"  # not the content row id 900
    assert payload["id"] == "555"


def test_checkbox_and_judge_encoding():
    assert question(2).submission(answer(choice_keys=["B", "A"]))["objectiveAnswer"] == "AB"
    assert question(3).submission(answer())["objectiveAnswer"] == "B"


def test_fill_blanks_matches_frontend_json_format():
    payload = question(4).submission(answer(choice_keys=[], blank_answers=["Java", "鸿蒙"]))
    assert json.loads(payload["objectiveAnswer"]) == [
        {"answer": "Java", "seq": 1},
        {"answer": "鸿蒙", "seq": 2},
    ]


def test_subjective_preserves_code():
    code = "class Main {\n  public static void main(String[] args) {}\n}"
    payload = question(5).submission(answer(choice_keys=[], text_answer=code))
    assert payload["subjectiveAnswer"] == code
    assert "objectiveAnswer" not in payload


@pytest.mark.parametrize(
    "kind,changes",
    [
        (1, {"choice_keys": ["A", "B"]}),
        (1, {"choice_keys": []}),
        (2, {"choice_keys": ["Z"]}),
        (2, {"choice_keys": ["A", "A"]}),
        (3, {"text_answer": "正确"}),
        (4, {"choice_keys": [], "blank_answers": ["a"]}),
        (4, {"choice_keys": [], "blank_answers": ["a", ""]}),
        (5, {"choice_keys": []}),
        (1, {"question_id": "wrong"}),
    ],
)
def test_invalid_answers_fail_closed(kind, changes):
    with pytest.raises(EvaluationError):
        question(kind).validate_answer(answer(**changes))


def test_model_input_does_not_include_answers_or_personal_data():
    q = question(objectiveAnswer="A", subjectiveAnswer="secret", userId="private")
    prompt = json.dumps(q.prompt_data())
    assert "objectiveAnswer" not in prompt and "secret" not in prompt and "private" not in prompt
    assert q.fingerprint() == question(objectiveAnswer="B").fingerprint()
    assert q.fingerprint() != question(content="改题").fingerprint()


def test_media_preserves_images_and_rejects_foreign_hosts():
    q = question(content='<p>看图</p><img src="/questions/q.png">')
    assert q.media()[0] == ["https://resource.omniedu.com/questions/q.png"]
    with pytest.raises(EvaluationError):
        question(content='<img src="http://127.0.0.1/secret">').media()


def test_incomplete_and_duplicate_papers_are_not_submitted():
    paper = {"homeworkId": "10", "hwGroupId": "20", "contentQuestions": [question().raw]}
    with pytest.raises(EvaluationError):
        build_submission(paper, {}, 123)
    payload = build_submission(paper, {"100": answer()}, 123)
    assert payload["startTime"] == 123 and payload["hwGroupId"] == "20"
    paper["contentQuestions"] *= 2
    with pytest.raises(EvaluationError):
        parse_questions(paper)
