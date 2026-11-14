from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .config import EvaluationError


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".writing-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class StateStore:
    def __init__(self, root: Path, tenant_id: str, course_id: str, user_id: str):
        scope = hashlib.sha256(f"{tenant_id}:{user_id}".encode()).hexdigest()[:20]
        self.root = root / course_id / scope
        self.root.mkdir(parents=True, exist_ok=True)

    def directory(self, assessment_id: str) -> Path:
        if not re.fullmatch(r"\d+", assessment_id):
            raise EvaluationError("非法项目 ID")
        return self.root / assessment_id

    def load(self, assessment_id: str) -> dict:
        path = self.directory(assessment_id) / "state.json"
        if not path.exists():
            return {"status": "new", "answers": {}}
        try:
            data = json.loads(path.read_text())
        except (ValueError, OSError):
            raise EvaluationError(f"项目 {assessment_id} 的断点文件损坏，拒绝覆盖") from None
        if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
            raise EvaluationError("断点文件结构异常")
        return data

    def save(self, assessment_id: str, data: dict):
        atomic_json(self.directory(assessment_id) / "state.json", data)

    def artifact(self, assessment_id: str, name: str, data):
        atomic_json(self.directory(assessment_id) / name, data)

    def cache_paper(self, assessment_id: str, paper: dict, context: dict) -> None:
        # Do not retain personal information or session credentials in the question cache.
        clean = {
            key: paper.get(key)
            for key in (
                "homeworkId",
                "hwGroupId",
                "submitId",
                "random",
                "endTime",
                "contentQuestions",
                "totalScore",
            )
        }
        self.artifact(
            assessment_id,
            "paper.json",
            {
                "cache_version": 1,
                "context": context,
                "paper": clean,
            },
        )

    def load_paper(self, assessment_id: str, context: dict) -> dict | None:
        path = self.directory(assessment_id) / "paper.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text())
        except (ValueError, OSError):
            # Answers are held separately; an unreadable question cache can be refreshed.
            return None
        if (
            not isinstance(value, dict)
            or value.get("cache_version") != 1
            or value.get("context") != context
        ):
            return None
        paper = value.get("paper")
        if (
            not isinstance(paper, dict)
            or str(paper.get("homeworkId")) != assessment_id
            or not paper.get("hwGroupId")
            or not paper.get("contentQuestions")
        ):
            return None
        return paper

    def report(self, data):
        atomic_json(self.root / "report.json", data)

    @contextmanager
    def lock(self):
        with open(self.root / ".run.lock", "a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EvaluationError("此账号和课程已有运行中的任务，不能重复运行") from None
            try:
                yield
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)
