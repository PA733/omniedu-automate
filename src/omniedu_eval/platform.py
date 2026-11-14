from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any

import httpx

from .config import EvaluationError, Settings


class PlatformError(EvaluationError):
    pass


@dataclass(frozen=True)
class Assessment:
    id: str
    kind: str
    name: str
    resource_id: str | None
    submit_status: int
    end_time: int | None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Availability:
    state: str  # ready, completed, waiting, blocked
    reason: str


def availability(info: dict, kind: str, now_ms: int) -> Availability:
    # homework-submit-info is authoritative; study-record.isFinish is not.
    status = info.get("submitStatus")
    if status == 1:
        return Availability("completed", "已提交")
    if status == 5 or info.get("answerStatus") == 0:
        return Availability("waiting", "未开始")
    if status not in (0, 3, 4):
        return Availability("blocked", f"不可作答的 submitStatus={status}")
    if info.get("answerStatus") != 1:
        return Availability("blocked", "不在作答阶段")
    if info.get("remainingTimes") is not None and info["remainingTimes"] <= 0:
        return Availability("blocked", "没有剩余提交次数")
    if info.get("endTime") and now_ms >= int(info["endTime"]):
        return Availability("blocked", "已到提交截止时间")
    if kind == "examination" and status != 3 and info.get("startOrContinue") == 0:
        late = info.get("allowedLateTime")
        start = info.get("publicTime")
        if late and start and now_ms > int(start) + int(late) * 60000:
            return Availability("blocked", "超过允许进入考试的时间")
    return Availability("ready", "可作答")


class OmniEduClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.user_id = ""
        self._server_time = 0
        self._clock_at = time.monotonic()
        self.http = httpx.Client(
            base_url=settings.api_base_url.rstrip("/"),
            timeout=settings.http_timeout,
            transport=transport,
            follow_redirects=False,
            headers={
                "Accept": "application/json",
                "Origin": "https://www.omniedu.com",
                "Referer": "https://www.omniedu.com/",
                "X-Locale": "zh_CN",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    def close(self) -> None:
        self.http.close()

    def request(
        self, method: str, path: str, *, params=None, json=None, retry_read: bool = True
    ) -> Any:
        attempts = 3 if method == "GET" and retry_read else 1
        for attempt in range(attempts):
            try:
                response = self.http.request(method, path, params=params, json=json)
            except httpx.TransportError:
                if attempt + 1 < attempts:
                    time.sleep(2**attempt)
                    continue
                raise PlatformError(f"{method} {path}: 网络错误，未确认服务端结果") from None
            if response.status_code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                time.sleep(2**attempt)
                continue
            if not response.is_success:
                raise PlatformError(f"{method} {path}: HTTP {response.status_code}")
            try:
                body = response.json()
            except ValueError:
                raise PlatformError(f"{method} {path}: 响应不是 JSON") from None
            if not isinstance(body, dict) or str(body.get("code")) != "1":
                code = body.get("code") if isinstance(body, dict) else "unknown"
                # Do not reflect response text: upstream errors can contain credentials.
                raise PlatformError(f"{method} {path}: 业务错误 code={code}")
            return body.get("data")
        raise AssertionError("unreachable")

    def login(self) -> None:
        data = self.request("POST", "/user/accounts/login", json=self.settings.login_payload())
        if not isinstance(data, dict) or not data.get("token") or not data.get("sessionId"):
            raise PlatformError("登录响应缺少 token/sessionId")
        self.http.headers.update({"zretc-token": data["token"], "zretc-session": data["sessionId"]})
        session = self.request("GET", "/user/accounts/getSessionInfo")
        if str(session.get("tenantId")) != self.settings.tenant_id:
            raise PlatformError("登录后的租户与配置不一致")
        self.user_id = str(session["userBasicInfo"]["userId"])
        self.sync_time()

    def sync_time(self) -> int:
        value = self.request("GET", "/sys/sys/time")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PlatformError("服务器时间响应格式异常")
        self._server_time = int(value)
        self._clock_at = time.monotonic()
        return self._server_time

    def now_ms(self) -> int:
        return self._server_time + int((time.monotonic() - self._clock_at) * 1000)

    def _list(self, suffix: str) -> list[dict]:
        path = f"/instances/instances/{self.settings.course_id}/stu/{suffix}"
        rows: list[dict] = []
        seen_pages: set[str] = set()
        for page in range(1, 1001):
            data = self.request("GET", path, params={"page": page, "size": self.settings.page_size})
            # The inspected frontend receives a complete array (no server pagination).
            if isinstance(data, list):
                return rows + data
            if not isinstance(data, dict) or "records" not in data or "total" not in data:
                raise PlatformError(f"{suffix}: 无法识别列表结构")
            batch = data["records"]
            if not isinstance(batch, list):
                raise PlatformError(f"{suffix}: records 格式异常")
            signature = repr(batch)
            if signature in seen_pages or (not batch and len(rows) < int(data["total"])):
                raise PlatformError(f"{suffix}: 分页没有前进，拒绝漏扫项目")
            seen_pages.add(signature)
            rows.extend(batch)
            if len(rows) >= int(data["total"]):
                return rows
        raise PlatformError(f"{suffix}: 超过分页上限")

    def assessments(self) -> list[Assessment]:
        result: dict[str, Assessment] = {}
        for kind, suffix in (("examination", "exam-list"), ("homework", "homework-list")):
            for row in self._list(suffix):
                item = row.get("resCourseware")
                if not isinstance(item, dict) or not item.get("homeworkId"):
                    raise PlatformError(f"{suffix}: 缺少 resCourseware.homeworkId")
                if str(row.get("instanceId")) != self.settings.course_id:
                    raise PlatformError("列表返回了其他课程的项目")
                assessment = Assessment(
                    id=str(item["homeworkId"]),
                    kind=kind,
                    name=item.get("name") or "未命名",
                    resource_id=str(row["resId"]) if row.get("resId") else None,
                    submit_status=item.get("submitStatus", -1),
                    end_time=item.get("endTime"),
                )
                result[assessment.id] = assessment
        # Earliest deadline first across both categories.
        return sorted(result.values(), key=lambda a: (a.end_time or 2**63, a.id))

    def info(self, assessment_id: str) -> dict:
        data = self.request("GET", f"/homework/homeworks/{assessment_id}/homework-submit-info")
        if not isinstance(data, dict) or str(data.get("homeworkId")) != assessment_id:
            raise PlatformError("项目详情与请求 ID 不一致")
        return data

    def questions(self, assessment_id: str, continue_attempt: bool) -> dict:
        # This GET starts/resumes an attempt; never treat it as a retryable pure read.
        data = self.request(
            "GET",
            f"/homework/homeworks/{assessment_id}/questions",
            params={"startOrContinue": int(continue_attempt)},
            retry_read=False,
        )
        if not isinstance(data, dict) or str(data.get("homeworkId")) != assessment_id:
            raise PlatformError("试卷与请求 ID 不一致")
        if not data.get("hwGroupId") or not data.get("contentQuestions"):
            raise PlatformError("试卷缺少 hwGroupId 或题目")
        if str(data.get("userId")) != self.user_id:
            raise PlatformError("试卷属于其他用户")
        return data

    def submit(self, payload: dict) -> None:
        result = self.request("POST", "/homework/submits", params={"submitType": 1}, json=payload)
        if result is not True:
            raise PlatformError("提交返回了非预期结果，需要回读状态确认")

    def scores(self, assessment_id: str) -> list:
        return self.request("GET", f"/homework/homeworks/{assessment_id}/submit-score")
