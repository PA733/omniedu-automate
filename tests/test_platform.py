import json
from dataclasses import replace

import httpx
import pytest

from omniedu_eval.config import EvaluationError, Settings
from omniedu_eval.platform import OmniEduClient, PlatformError, availability


def test_login_md5_and_context():
    settings = Settings(password="test-password")
    payload = settings.login_payload()
    assert payload["password"] == "dfb450efddbb5387197c84460623675b"
    assert payload["tenantId"] == "1511628031829999618"
    assert payload["loginType"] == 3
    with pytest.raises(EvaluationError):
        replace(settings, password_md5="0" * 32).login_payload()


@pytest.mark.parametrize(
    "status,expected",
    [
        (0, "ready"),
        (1, "completed"),
        (2, "blocked"),
        (3, "ready"),
        (4, "ready"),
        (5, "waiting"),
        (99, "blocked"),
    ],
)
def test_all_submission_states(status, expected):
    info = {"submitStatus": status, "answerStatus": 1, "remainingTimes": 1, "endTime": 2000}
    assert availability(info, "homework", 1000).state == expected


def test_deadline_attempts_and_late_entry():
    info = {
        "submitStatus": 0,
        "answerStatus": 1,
        "remainingTimes": 1,
        "endTime": 200000,
        "publicTime": 1,
        "allowedLateTime": 1,
        "startOrContinue": 0,
    }
    assert availability(info, "examination", 70000).state == "blocked"
    assert availability({**info, "submitStatus": 3}, "examination", 70000).state == "ready"
    assert availability({**info, "startOrContinue": 1}, "examination", 70000).state == "ready"
    assert availability(info, "homework", 200000).state == "blocked"
    assert availability({**info, "remainingTimes": 0}, "homework", 2000).state == "blocked"


def test_business_errors_are_checked_and_do_not_leak_response():
    client = OmniEduClient(
        Settings(),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"code": "DENIED", "message": "secret-password"})
        ),
    )
    with pytest.raises(PlatformError, match="DENIED") as exc:
        client.request("POST", "/user/accounts/login", json={})
    assert "secret-password" not in str(exc.value)
    client.close()


def test_submission_and_start_requests_are_not_retried():
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx.ReadTimeout("potential secret", request=request)

    client = OmniEduClient(Settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(PlatformError):
        client.submit({"homeworkId": "1"})
    assert len(requests) == 1
    with pytest.raises(PlatformError):
        client.questions("1", False)
    assert len(requests) == 2
    assert requests[0].url.params["submitType"] == "1"
    client.close()


def test_login_headers_and_nested_course_inventory():
    calls = []

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path.endswith("/login"):
            assert json.loads(request.content)["loginType"] == 3
            data = {"token": "test-token", "sessionId": "test-session"}
        elif path.endswith("getSessionInfo"):
            assert request.headers["zretc-token"] == "test-token"
            data = {"tenantId": "1511628031829999618", "userBasicInfo": {"userId": "99"}}
        elif path.endswith("/time"):
            data = 1793350000000
        else:
            data = [
                {
                    "instanceId": "2084112951971033089",
                    "resId": "12",
                    "resCourseware": {"homeworkId": "11", "name": "测试", "submitStatus": 0},
                }
            ]
        return httpx.Response(200, json={"code": "1", "data": data})

    client = OmniEduClient(Settings(password="test"), transport=httpx.MockTransport(handler))
    client.login()
    assert client.user_id == "99"
    assert len(client.assessments()) == 1  # deduplicate the same assessment across tabs
    assert any(r.url.path.endswith("/stu/exam-list") for r in calls)
    assert any(r.url.path.endswith("/stu/homework-list") for r in calls)
    client.close()


def test_total_pagination_and_stuck_page(monkeypatch):
    client = OmniEduClient(Settings(page_size=1))
    monkeypatch.setattr(
        client,
        "request",
        lambda *a, **kw: {"total": 2, "records": [{"page": kw["params"]["page"]}]},
    )
    assert client._list("exam-list") == [{"page": 1}, {"page": 2}]
    monkeypatch.setattr(client, "request", lambda *a, **kw: {"total": 2, "records": [{"id": 1}]})
    with pytest.raises(PlatformError, match="分页没有前进"):
        client._list("exam-list")
    client.close()
