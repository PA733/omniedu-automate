from types import SimpleNamespace

from test_questions import answer, question

from omniedu_eval.agent import Solver
from omniedu_eval.config import Settings


def test_responses_model_tools_and_output_validation():
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        # First invalid choice prompts a bounded repair, then valid structured output.
        result = answer(choice_keys=["Z"] if len(calls) == 1 else ["B"])
        return SimpleNamespace(
            id="response",
            model="gpt-6-astra",
            status="completed",
            output_text=result.model_dump_json(),
            output=[],
            usage=None,
        )

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    solver = Solver(Settings(openai_api_key="test"), client=client)
    result = solver.solve(question(objectiveAnswer="private-answer"))
    assert len(calls) == 2
    assert calls[0]["model"] == "gpt-6-astra"
    assert {t["type"] for t in calls[0]["tools"]} == {"web_search", "code_interpreter"}
    assert calls[0]["text"]["format"]["strict"] is True
    assert "private-answer" not in str(calls)
    assert result["answer"]["choice_keys"] == ["B"]
