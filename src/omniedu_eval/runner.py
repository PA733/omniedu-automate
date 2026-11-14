from __future__ import annotations

import logging
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from tqdm.auto import tqdm

from .config import EvaluationError, Settings
from .platform import Assessment, OmniEduClient, availability
from .questions import Answer, build_submission, parse_questions
from .state import StateStore

log = logging.getLogger(__name__)


class Runner:
    def __init__(self, settings: Settings, platform: OmniEduClient, solver, store: StateStore):
        self.settings, self.platform, self.solver, self.store = settings, platform, solver, store

    @staticmethod
    def _paper_context(info: dict) -> dict:
        # Invalidates the cache if timing, allowed attempts or retake status changes.
        return {
            key: info.get(key)
            for key in (
                "homeworkId",
                "resourceCategory",
                "publicTime",
                "endTime",
                "remainingTimes",
                "submitStatus",
            )
        }

    @staticmethod
    def _paper_signature(paper: dict) -> dict:
        return {
            "group_id": str(paper["hwGroupId"]),
            "questions": {q.id: q.fingerprint() for q in parse_questions(paper)},
        }

    def scan(self) -> list[dict]:
        self.platform.sync_time()
        rows = []
        for item in self.platform.assessments():
            info = self.platform.info(item.id)
            status = availability(info, item.kind, self.platform.now_ms())
            rows.append(
                {
                    **item.to_dict(),
                    "state": status.state,
                    "reason": status.reason,
                    "submit_status": info.get("submitStatus"),
                    "end_time": info.get("endTime"),
                    "remaining_times": info.get("remainingTimes"),
                }
            )
        return rows

    def _confirmed(self, item: Assessment, state: dict, info: dict) -> dict:
        state.update(
            status="completed",
            last_error=None,
            final_score=info.get("homeworkDescriptionDto", {}).get("finalScore"),
            confirmed_at=self.platform.now_ms(),
        )
        self.store.save(item.id, state)
        # Score visibility is independent of submission success.
        try:
            scores = self.platform.scores(item.id)
            self.store.artifact(item.id, "scores.json", scores)
        except EvaluationError:
            log.warning("%s 已确认提交；成绩暂时无法读取", item.name)
        return {**item.to_dict(), "state": "completed", "score": state.get("final_score")}

    def process(self, item: Assessment) -> dict:
        state = self.store.load(item.id)
        info = self.platform.info(item.id)
        available = availability(info, item.kind, self.platform.now_ms())
        if available.state == "completed":
            return self._confirmed(item, state, info)
        if state["status"] in ("submitting", "submission_unknown"):
            # A crash/timeout after POST must never spend another attempt implicitly.
            raise EvaluationError("上次提交结果尚未确认；已回读平台，仍不能确定，未重复提交")
        if available.state != "ready":
            return {**item.to_dict(), "state": available.state, "reason": available.reason}
        log.info("开始 %s：%s (%s)", item.kind, item.name, item.id)
        continued = info.get("startOrContinue") == 1 or state.get("status") == "solving"
        context = self._paper_context(info)
        paper = (
            self.store.load_paper(item.id, context) if state.get("status") == "solving" else None
        )
        from_cache = paper is not None and str(paper["hwGroupId"]) == state.get("group_id")
        if not from_cache:
            paper = self.platform.questions(item.id, continued)
        else:
            log.info("%s：使用缓存试卷，提交前会与服务端复核", item.name)
        questions = parse_questions(paper)
        group = str(paper["hwGroupId"])
        if (
            state.get("status") == "completed"
            or state.get("group_id") != group
            or state.get("identity") != self.solver.identity
        ):
            state = {"status": "new", "answers": {}}
        state.update(
            status="solving",
            group_id=group,
            identity=self.solver.identity,
            assessment=item.to_dict(),
            last_error=None,
        )
        state.setdefault("start_time", self.platform.now_ms())
        self.store.cache_paper(item.id, paper, context)
        self.store.save(item.id, state)
        deadline = paper.get("endTime") or info.get("endTime")
        answers = {}
        pending = []
        for question in questions:
            saved = state["answers"].get(question.id)
            if (
                saved
                and saved.get("question_hash") == question.fingerprint()
                and saved.get("identity") == self.solver.identity
            ):
                try:
                    answer = Answer.model_validate(saved["answer"])
                    question.validate_answer(answer)
                    answers[question.id] = answer
                    continue
                except (ValueError, EvaluationError):
                    pass
            pending.append(question)
        log.info("%s：%d 题，已缓存 %d 题", item.name, len(questions), len(answers))
        errors = []
        iterator = iter(pending)
        with (
            tqdm(
                total=len(questions),
                initial=len(answers),
                desc=item.name,
                unit="题",
                dynamic_ncols=True,
                disable=None,
            ) as progress,
            ThreadPoolExecutor(max_workers=self.settings.question_concurrency) as executor,
        ):
            running = {}

            def schedule():
                if deadline and self.platform.now_ms() >= deadline:
                    raise EvaluationError("作答中已到截止时间；保留答案，不提交不完整试卷")
                question = next(iterator, None)
                if question:
                    running[executor.submit(self.solver.solve, question)] = question

            for _ in range(min(len(pending), self.settings.question_concurrency)):
                schedule()
            while running:
                finished, _ = wait(running, timeout=20, return_when=FIRST_COMPLETED)
                if not finished:
                    progress.set_postfix_str(f"等待模型 {len(running)} 题")
                    if progress.disable:
                        log.info(
                            "%s：等待模型，已完成 %d/%d 题", item.name, len(answers), len(questions)
                        )
                    continue
                for future in finished:
                    question = running.pop(future)
                    try:
                        record = future.result()
                        answer = Answer.model_validate(record["answer"])
                        question.validate_answer(answer)
                        state["answers"][question.id] = record
                        answers[question.id] = answer
                        self.store.save(item.id, state)
                        progress.update(1)
                        if progress.disable:
                            log.info("%s：完成 %d/%d 题", item.name, len(answers), len(questions))
                    except EvaluationError as exc:
                        errors.append(str(exc))
                    except Exception as exc:  # noqa: BLE001 - Do not expose provider error bodies.
                        errors.append(
                            f"题目 {question.id}: {type(exc).__name__}（详情未输出以保护凭据）"
                        )
                    if not errors:
                        schedule()
        if errors:
            state["last_error"] = "; ".join(errors)
            self.store.save(item.id, state)
            raise EvaluationError(state["last_error"])
        # Recheck availability and deadline after potentially long model calls.
        self.platform.sync_time()
        info = self.platform.info(item.id)
        available = availability(info, item.kind, self.platform.now_ms())
        if available.state == "completed":
            return self._confirmed(item, state, info)
        if available.state != "ready":
            raise EvaluationError(f"提交前项目状态变化：{available.reason}")
        if from_cache:
            current = self.platform.questions(item.id, True)
            self.store.cache_paper(item.id, current, self._paper_context(info))
            if self._paper_signature(current) != self._paper_signature(paper):
                raise EvaluationError("服务端题目已变更，已刷新缓存；再次运行会重做变更题目")
            paper = current  # Use current submitId, submitAnswerId and objectiveSeq.
        payload = build_submission(paper, answers, state["start_time"])
        self.store.artifact(item.id, "submission.json", payload)
        state["status"] = "submitting"
        self.store.save(item.id, state)
        failure = None
        try:
            self.platform.submit(payload)
        except EvaluationError as exc:
            failure = str(exc)
        # A successful HTTP response alone is insufficient; verify business state.
        for attempt in range(3):
            try:
                info = self.platform.info(item.id)
                if availability(info, item.kind, self.platform.now_ms()).state == "completed":
                    log.info("%s：提交已确认", item.name)
                    return self._confirmed(item, state, info)
            except EvaluationError as exc:
                failure = str(exc)
            if attempt < 2:
                time.sleep(2)
        state.update(status="submission_unknown", last_error=failure or "平台尚未确认提交")
        self.store.save(item.id, state)
        raise EvaluationError("提交结果未确认，已保存提交内容，未自动重复 POST")

    def run(self, limit: int = 0) -> dict:
        outcomes: dict[str, dict] = {}
        attempted = set()
        processed = 0
        with self.store.lock():
            while True:
                round_processed = processed
                self.platform.sync_time()
                items = self.platform.assessments()
                for item in items:
                    if item.id in attempted:
                        continue
                    info = self.platform.info(item.id)
                    status = availability(info, item.kind, self.platform.now_ms())
                    if status.state != "ready":
                        outcomes[item.id] = {
                            **item.to_dict(),
                            "state": status.state,
                            "reason": status.reason,
                        }
                        continue
                    if limit and processed >= limit:
                        outcomes[item.id] = {
                            **item.to_dict(),
                            "state": "pending",
                            "reason": "达到 --limit",
                        }
                        continue
                    attempted.add(item.id)
                    processed += 1
                    try:
                        outcomes[item.id] = self.process(item)
                    except EvaluationError as exc:
                        log.error("%s：%s", item.name, exc)
                        outcomes[item.id] = {
                            **item.to_dict(),
                            "state": "failed",
                            "reason": str(exc),
                        }
                    self.store.report(
                        {"model": self.settings.model, "items": list(outcomes.values())}
                    )
                # Always rescan after work, to include resources unlocked by submissions.
                if processed > round_processed:
                    continue
                if (
                    any(v["state"] == "waiting" for v in outcomes.values())
                    and self.settings.poll_interval
                ):
                    if limit and processed >= limit:
                        break
                    log.info("等待尚未开始的项目，%.0f 秒后重新扫描", self.settings.poll_interval)
                    time.sleep(self.settings.poll_interval)
                    continue
                break
            # Final inventory is authoritative and detects newly unlocked pending items.
            inventory = self.scan()
            for row in inventory:
                if row["state"] == "completed" or row["id"] not in outcomes:
                    prior = outcomes.get(row["id"], {})
                    outcomes[row["id"]] = {**prior, **row}
            unfinished = [r for r in inventory if r["state"] != "completed"]
            report = {
                "model": self.settings.model,
                "course_id": self.settings.course_id,
                "all_completed": not unfinished,
                "processed": processed,
                "items": list(outcomes.values()),
                "remaining": unfinished,
            }
            self.store.report(report)
            return report
