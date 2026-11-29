import base64
import json

import httpx
import pytest
from openai import OpenAI
from test_questions import answer, question

from omniedu_eval.agent import Solver
from omniedu_eval.config import EvaluationError, Settings


def event_stream(events):
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content="".join(f"data: {json.dumps(event)}\n\n" for event in events),
    )


@pytest.mark.parametrize("code_interpreter", [True, False])
def test_responses_model_tools_and_output_validation(code_interpreter):
    calls = []

    def respond(request):
        assert request.url.path == "/v1/responses"
        calls.append(json.loads(request.content))
        # First invalid choice prompts a bounded repair, then valid structured output.
        result = answer(choice_keys=["Z"] if len(calls) == 1 else ["B"])
        output = [
            {"type": "web_search_call", "id": "search", "status": "completed"},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": result.model_dump_json()}],
            },
        ]
        events = [
            {"type": "response.output_item.done", "output_index": index, "item": item}
            for index, item in enumerate(output)
        ]
        events.append(
            {
                "type": "response.completed",
                "response": {
                    "id": "response",
                    "model": "gpt-6-astra",
                    "status": "completed",
                    "output": output if code_interpreter else [],
                },
            }
        )
        return event_stream(events)

    with OpenAI(
        api_key="test",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        base_url="https://example.test/v1",
    ) as client:
        solver = Solver(
            Settings(openai_api_key="test", code_interpreter=code_interpreter), client=client
        )
        result = solver.solve(question(objectiveAnswer="private-answer"))
    assert len(calls) == 2
    assert all(call["stream"] is True for call in calls)
    assert calls[0]["model"] == "gpt-6-astra"
    expected_tools = {"web_search", "code_interpreter"} if code_interpreter else {"web_search"}
    assert {t["type"] for t in calls[0]["tools"]} == expected_tools
    assert ("code_interpreter_call.outputs" in calls[0]["include"]) == code_interpreter
    assert ("Code Interpreter" in calls[0]["instructions"]) == code_interpreter
    assert calls[0]["text"]["format"]["strict"] is True
    assert "private-answer" not in str(calls)
    assert result["answer"]["choice_keys"] == ["B"]
    assert result["traces"][-1]["tools"][0]["id"] == "search"


@pytest.mark.parametrize("terminal", [None, "response.failed", "response.incomplete", "error"])
def test_stream_requires_completed_event(terminal):
    events = [
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "content": [{"type": "output_text", "text": answer().model_dump_json()}],
            },
        }
    ]
    if terminal:
        events.append({"type": terminal})
    transport = httpx.MockTransport(lambda request: event_stream(events))
    with OpenAI(api_key="test", http_client=httpx.Client(transport=transport)) as client:
        solver = Solver(Settings(openai_api_key="test"), client=client)
        with pytest.raises(EvaluationError, match="未能完成作答|作答失败|响应流提前结束"):
            solver.solve(question())


@pytest.mark.parametrize(
    "status,expiry,expected_expired",
    [(400, 1, True), (401, 1, True), (400, 4102444800, False), (400, None, False)],
)
def test_rejected_request_reports_expired_token(status, expiry, expected_expired):
    key = "opaque-api-key"
    if expiry is not None:
        payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode()
        key = f"eyJhbGciOiJSUzI1NiJ9.{payload.rstrip('=')}.signature"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status, json={"detail": "private provider message"})
    )
    with OpenAI(api_key=key, http_client=httpx.Client(transport=transport)) as client:
        solver = Solver(Settings(openai_api_key=key), client=client)
        with pytest.raises(EvaluationError) as caught:
            solver.solve(question())
    message = str(caught.value)
    assert str(status) in message
    assert ("令牌已过期" in message) == expected_expired
    assert key not in message and "private provider message" not in message
