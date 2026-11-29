from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values


class EvaluationError(RuntimeError):
    """A user-facing error which must not contain credentials."""


@dataclass(frozen=True)
class Settings:
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    password_md5: str = field(default="", repr=False)
    tenant_id: str = "1511628031829999618"
    sub_account: str = field(default="230162702051", repr=False)
    login_type: int = 3
    course_id: str = "2084112951971033089"
    api_base_url: str = "https://api.omniedu.com"
    openai_api_key: str = field(default="", repr=False)
    openai_base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-6-astra"
    reasoning_effort: str = "high"
    code_interpreter: bool = True
    max_output_tokens: int = 16000
    openai_timeout: float = 600
    agent_max_attempts: int = 3
    question_concurrency: int = 3
    run_dir: Path = Path("data/runs")
    http_timeout: float = 30
    page_size: int = 100
    poll_interval: float = 0

    @classmethod
    def load(cls, path: Path = Path(".env")) -> Settings:
        values = {**dotenv_values(path), **os.environ}
        names = {
            "username": "OMNIEDU_USERNAME",
            "password": "OMNIEDU_PASSWORD",
            "password_md5": "OMNIEDU_PASSWORD_MD5",
            "tenant_id": "OMNIEDU_TENANT_ID",
            "sub_account": "OMNIEDU_SUB_ACCOUNT",
            "login_type": "OMNIEDU_LOGIN_TYPE",
            "course_id": "COURSE_ID",
            "api_base_url": "OMNIEDU_API_BASE_URL",
            "openai_api_key": "OPENAI_API_KEY",
            "openai_base_url": "OPENAI_BASE_URL",
            "model": "OPENAI_MODEL",
            "reasoning_effort": "OPENAI_REASONING_EFFORT",
            "code_interpreter": "OPENAI_CODE_INTERPRETER",
            "max_output_tokens": "OPENAI_MAX_OUTPUT_TOKENS",
            "openai_timeout": "OPENAI_TIMEOUT",
            "agent_max_attempts": "AGENT_MAX_ATTEMPTS",
            "run_dir": "RUN_DIR",
            "question_concurrency": "QUESTION_CONCURRENCY",
            "http_timeout": "HTTP_TIMEOUT",
            "page_size": "PAGE_SIZE",
            "poll_interval": "POLL_INTERVAL",
        }
        defaults = cls()
        result = {}
        for name, env in names.items():
            value = values.get(env)
            if value is None:
                continue
            if name == "code_interpreter":
                if value.lower() not in ("true", "false"):
                    raise EvaluationError("OPENAI_CODE_INTERPRETER 必须为 true 或 false")
                result[name] = value.lower() == "true"
                continue
            try:
                result[name] = type(getattr(defaults, name))(value)
            except (ValueError, TypeError):
                raise EvaluationError(f"{env} 配置格式不正确") from None
        settings = cls(**result)
        if not re.fullmatch(r"\d+", settings.course_id):
            raise EvaluationError("COURSE_ID 必须是课程 instanceId（数字）")
        if min(settings.agent_max_attempts, settings.page_size, settings.question_concurrency) < 1:
            raise EvaluationError(
                "AGENT_MAX_ATTEMPTS、PAGE_SIZE、QUESTION_CONCURRENCY 必须为正整数"
            )
        if min(settings.http_timeout, settings.openai_timeout, settings.max_output_tokens) <= 0:
            raise EvaluationError("超时和 token 上限必须为正数")
        if settings.poll_interval < 0:
            raise EvaluationError("POLL_INTERVAL 不能为负数")
        return settings

    def login_payload(self) -> dict:
        if self.login_type == 3 and not self.sub_account:
            raise EvaluationError("机构登录需要 OMNIEDU_SUB_ACCOUNT")
        if self.login_type != 3 and not self.username:
            raise EvaluationError("需要 OMNIEDU_USERNAME")
        if self.password and self.password_md5:
            raise EvaluationError("OMNIEDU_PASSWORD 与 OMNIEDU_PASSWORD_MD5 只能设置一个")
        digest = self.password_md5
        if self.password:
            digest = hashlib.md5(self.password.encode("utf-8")).hexdigest()
        if not re.fullmatch(r"[a-fA-F0-9]{32}", digest):
            raise EvaluationError("请设置 OMNIEDU_PASSWORD 或有效的 OMNIEDU_PASSWORD_MD5")
        return {
            "username": self.username,
            "password": digest.lower(),
            "tenantId": self.tenant_id,
            "subAccount": self.sub_account,
            "loginType": self.login_type,
        }

    def require_openai(self) -> None:
        if not self.openai_api_key:
            raise EvaluationError("请在 .env 中填写 OPENAI_API_KEY 后运行 run")
