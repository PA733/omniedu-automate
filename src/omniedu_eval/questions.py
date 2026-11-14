from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from .config import EvaluationError

TYPE_NAMES = {1: "单选题", 2: "多选题", 3: "判断题", 4: "填空题", 5: "简答/编程题"}


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question_id: str
    choice_keys: list[str]
    blank_answers: list[str]
    text_answer: str
    confidence: float = Field(ge=0, le=1)
    explanation: str
    sources: list[str]


class _Images(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "img":
            src = dict(attrs).get("src")
            if src:
                self.urls.append(src)


def resource_url(url: str) -> str:
    value = urljoin("https://resource.omniedu.com/", url)
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname
        not in {
            "resource.omniedu.com",
            "www.omniedu.com",
        }
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise EvaluationError("题目媒体地址不属于允许的 OmniEdu 资源域名")
    return value


@dataclass
class Question:
    raw: dict

    @property
    def id(self) -> str:
        return str(self.raw["queId"])

    @property
    def kind(self) -> int:
        return self.raw["queType"]

    def prompt_data(self) -> dict:
        if self.kind not in TYPE_NAMES:
            raise EvaluationError(f"题目 {self.id}: 暂不支持 queType={self.kind}")
        # Deliberate allowlist: no user info, previous answers, grading keys or credentials.
        return {
            "question_id": self.id,
            "question_type": TYPE_NAMES[self.kind],
            "content": self.raw.get("content", ""),
            "content_format": "plain_text" if self.raw.get("createWay") == 2 else "html",
            "options": [
                {"key": o["optKey"], "content": o.get("content", "")}
                for o in self.raw.get("questionOptions") or []
            ],
            "blank_count": self.raw.get("numSpace") or 0,
        }

    def fingerprint(self) -> str:
        data = {**self.prompt_data(), "attachments": self.raw.get("appendixContent")}
        return hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def media(self) -> tuple[list[str], list[dict]]:
        parser = _Images()
        # Imported text is literal code, not HTML: do not interpret e.g. Java generics.
        if self.raw.get("createWay") != 2:
            parser.feed(self.raw.get("content") or "")
            for option in self.raw.get("questionOptions") or []:
                parser.feed(option.get("content") or "")
        images = list(dict.fromkeys(resource_url(x) for x in parser.urls))
        attachments = self.raw.get("appendixContent")
        if not attachments:
            return images, []
        if isinstance(attachments, str):
            try:
                attachments = json.loads(attachments)
            except ValueError:
                raise EvaluationError(f"题目 {self.id}: 无法解析附件") from None
        if not isinstance(attachments, list):
            raise EvaluationError(f"题目 {self.id}: 附件列表格式异常")
        files = []
        for item in attachments:
            if not isinstance(item, dict) or not item.get("url"):
                raise EvaluationError(f"题目 {self.id}: 附件缺少 url")
            files.append({"url": resource_url(item["url"]), "name": item.get("name")})
        return images, files

    def validate_answer(self, answer: Answer) -> None:
        if answer.question_id != self.id:
            raise EvaluationError("返回的 question_id 不匹配")
        if self.kind in (1, 2, 3):
            valid = [o["optKey"] for o in self.raw.get("questionOptions") or []]
            selected = answer.choice_keys
            if (
                not selected
                or len(set(selected)) != len(selected)
                or not set(selected) <= set(valid)
            ):
                raise EvaluationError("选择答案必须是题目提供的、不重复的原始选项 key")
            if self.kind in (1, 3) and len(selected) != 1:
                raise EvaluationError("单选/判断题必须选择且只选择一个选项")
            if answer.blank_answers or answer.text_answer:
                raise EvaluationError("选择题不能混入填空或主观答案")
        elif self.kind == 4:
            count = self.raw.get("numSpace")
            if not isinstance(count, int) or count <= 0 or len(answer.blank_answers) != count:
                raise EvaluationError("填空答案数量与 numSpace 不一致")
            if any(not x.strip() or len(x) > 200 for x in answer.blank_answers):
                raise EvaluationError("每个空必须有答案且不超过平台的 200 字限制")
            if answer.choice_keys or answer.text_answer:
                raise EvaluationError("填空题不能混入其他答案字段")
        elif self.kind == 5:
            if not answer.text_answer.strip() or answer.choice_keys or answer.blank_answers:
                raise EvaluationError("简答/编程题必须仅填写 text_answer")
        else:
            raise EvaluationError(f"未知题型 {self.kind}")

    def submission(self, answer: Answer) -> dict:
        self.validate_answer(answer)
        result = {
            "id": self.raw.get("submitAnswerId"),
            "queId": self.id,
            "queType": self.kind,
            "appendix": None,
        }
        if self.kind in (1, 2, 3):
            keys = [o["optKey"] for o in self.raw["questionOptions"]]
            # API accepts original keys. UI only shuffles presentation, then maps back.
            # Preserve an existing presentation sequence, otherwise use identity order.
            seq = self.raw.get("objectiveSeq") or "".join(keys)
            if len(set(keys)) != len(keys) or any(len(k) != 1 for k in keys):
                raise EvaluationError("平台选择题选项 key 格式异常")
            if len(seq) != len(keys) or set(seq) != set(keys):
                raise EvaluationError("objectiveSeq 不是选项 key 的有效排列")
            result.update(
                objectiveAnswer="".join(k for k in keys if k in answer.choice_keys),
                objectiveSeq=seq,
            )
        elif self.kind == 4:
            result["objectiveAnswer"] = json.dumps(
                [{"answer": value, "seq": i + 1} for i, value in enumerate(answer.blank_answers)],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        else:
            result["subjectiveAnswer"] = answer.text_answer
        return result


def parse_questions(paper: dict) -> list[Question]:
    raw = paper.get("contentQuestions")
    if not isinstance(raw, list) or not raw:
        raise EvaluationError("试卷没有题目")
    questions = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("queId") or not item.get("content"):
            raise EvaluationError("题目缺少 queId/content")
        question = Question(item)
        question.prompt_data()
        if question.kind in (1, 2, 3) and not item.get("questionOptions"):
            raise EvaluationError(f"题目 {question.id}: 缺少选项")
        questions.append(question)
    if len({q.id for q in questions}) != len(questions):
        raise EvaluationError("试卷出现重复 queId，拒绝覆盖答案")
    return questions


def build_submission(paper: dict, answers: dict[str, Answer], start_time: int) -> dict:
    questions = parse_questions(paper)
    if set(answers) != {q.id for q in questions}:
        raise EvaluationError("答案集合与试卷不一致，禁止提交不完整试卷")
    payload = {
        "homeworkId": str(paper["homeworkId"]),
        "hwGroupId": str(paper["hwGroupId"]),
        "submitAnswers": [q.submission(answers[q.id]) for q in questions],
        "startTime": start_time,
    }
    if paper.get("submitId"):
        payload["id"] = paper["submitId"]
    return payload
