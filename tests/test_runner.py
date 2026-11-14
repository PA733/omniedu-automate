from dataclasses import replace
from typing import ClassVar

import pytest
from test_questions import answer, question

from omniedu_eval.config import EvaluationError, Settings
from omniedu_eval.platform import Assessment
from omniedu_eval.runner import Runner
from omniedu_eval.state import StateStore


class FakePlatform:
    def __init__(self):
        self.done = set()
        self.submissions = []
        self.paper_reads = []
        self.items = [
            Assessment("10", "examination", "考试", "20", 0, 100000),
            Assessment("11", "homework", "作业", "21", 0, 100000),
        ]

    def sync_time(self):
        return 1000

    def now_ms(self):
        return 1000

    def assessments(self):
        return self.items

    def info(self, aid):
        return {
            "homeworkId": aid,
            "submitStatus": 1 if aid in self.done else 0,
            "answerStatus": 1,
            "remainingTimes": 1,
            "endTime": 100000,
            "homeworkDescriptionDto": {"finalScore": 100 if aid in self.done else None},
        }

    def questions(self, aid, continued):
        self.paper_reads.append((aid, continued))
        return {
            "homeworkId": aid,
            "hwGroupId": "30",
            "endTime": 100000,
            "contentQuestions": [question().raw, question(queId="101").raw],
        }

    def submit(self, payload):
        self.submissions.append(payload)
        self.done.add(payload["homeworkId"])

    def scores(self, aid):
        return [{"score": 100}]


class FakeSolver:
    identity: ClassVar[dict] = {"model": "gpt-6-astra"}

    def __init__(self):
        self.calls = []
        self.fail_id = None

    def solve(self, q):
        self.calls.append(q.id)
        if q.id == self.fail_id:
            raise EvaluationError("模拟模型失败")
        return {
            "answer": answer(question_id=q.id).model_dump(),
            "traces": [],
            "identity": self.identity,
            "question_hash": q.fingerprint(),
        }


def setup(tmp_path):
    settings = replace(Settings(), run_dir=tmp_path, question_concurrency=1)
    platform, solver = FakePlatform(), FakeSolver()
    store = StateStore(tmp_path, "1", settings.course_id, "1")
    return Runner(settings, platform, solver, store), platform, solver, store


def test_complete_multiple_assessments_then_skip_on_rerun(tmp_path):
    runner, platform, solver, store = setup(tmp_path)
    report = runner.run()
    assert report["all_completed"] and len(platform.submissions) == 2
    assert len(solver.calls) == 4
    assert store.load("10")["status"] == "completed"
    runner.run()
    assert len(platform.submissions) == 2 and len(solver.calls) == 4


def test_failed_question_resumes_without_repeating_cached_answer(tmp_path):
    runner, platform, solver, _store = setup(tmp_path)
    platform.items = platform.items[:1]
    solver.fail_id = "101"
    assert not runner.run()["all_completed"]
    assert not platform.submissions
    solver.fail_id = None
    assert runner.run()["all_completed"]
    assert solver.calls.count("100") == 1
    assert solver.calls.count("101") == 2


def test_timeout_after_successful_submit_is_reconciled(tmp_path):
    runner, platform, _solver, _store = setup(tmp_path)
    original = platform.submit

    def timeout(payload):
        original(payload)
        raise EvaluationError("响应丢失")

    platform.submit = timeout
    assert runner.run()["all_completed"]
    assert len(platform.submissions) == 2


def test_uncertain_submission_is_not_replayed_on_restart(tmp_path, monkeypatch):
    runner, platform, solver, store = setup(tmp_path)
    store.save("10", {"status": "submitting", "answers": {}})
    with pytest.raises(EvaluationError, match="未重复提交"):
        runner.process(platform.items[0])
    assert not platform.submissions and not solver.calls


def test_newly_unlocked_existing_item_is_processed(tmp_path):
    runner, platform, _solver, _store = setup(tmp_path)
    original = platform.info

    def info(aid):
        result = original(aid)
        if aid == "10" and "11" not in platform.done:
            result.update(submitStatus=5, answerStatus=0)
        return result

    platform.info = info
    assert runner.run()["all_completed"]
    assert [p["homeworkId"] for p in platform.submissions] == ["11", "10"]


def test_limit_reports_remaining_and_does_not_claim_completion(tmp_path):
    runner, platform, _solver, _store = setup(tmp_path)
    report = runner.run(limit=1)
    assert not report["all_completed"]
    assert len(platform.submissions) == 1
    assert len(report["remaining"]) == 1


def test_state_lock_and_atomic_permissions(tmp_path):
    _runner, _platform, _solver, store = setup(tmp_path)
    with store.lock(), pytest.raises(EvaluationError, match="运行中的任务"), store.lock():
        pass
    store.save("10", {"status": "new", "answers": {}})
    assert (store.directory("10") / "state.json").stat().st_mode & 0o777 == 0o600


def test_paper_cache_resume_defers_network_read_until_submit(tmp_path):
    runner, platform, solver, store = setup(tmp_path)
    platform.items = platform.items[:1]
    solver.fail_id = "101"
    runner.run()
    assert len(platform.paper_reads) == 1
    cached = store.load_paper("10", runner._paper_context(platform.info("10")))
    assert cached["hwGroupId"] == "30"
    runner.run()  # Still failing: cached questions need no new attempt-start request.
    assert len(platform.paper_reads) == 1
    solver.fail_id = None
    assert runner.run()["all_completed"]
    assert platform.paper_reads == [("10", False), ("10", True)]
    assert solver.calls.count("100") == 1


def test_cached_paper_changes_are_not_submitted(tmp_path):
    runner, platform, solver, _store = setup(tmp_path)
    platform.items = platform.items[:1]
    solver.fail_id = "101"
    runner.run()
    solver.fail_id = None
    original = platform.questions

    def questions(aid, continued):
        paper = original(aid, continued)
        paper["contentQuestions"][0]["content"] = "改过的题干"
        return paper

    platform.questions = questions
    assert not runner.run()["all_completed"]
    assert not platform.submissions
    assert runner.run()["all_completed"]
    assert solver.calls.count("100") == 2
    assert solver.calls.count("101") == 2  # One failure, one success, then cached.


def test_paper_context_change_invalidates_cache(tmp_path):
    runner, platform, _solver, store = setup(tmp_path)
    context = runner._paper_context(platform.info("10"))
    paper = platform.questions("10", False)
    store.cache_paper("10", {**paper, "userName": "private"}, context)
    assert "private" not in (store.directory("10") / "paper.json").read_text()
    assert store.load_paper("10", {**context, "remainingTimes": 2}) is None
    (store.directory("10") / "paper.json").write_text("broken")
    assert store.load_paper("10", context) is None


def test_progress_starts_from_cached_answers(tmp_path, monkeypatch):
    runner, platform, solver, _store = setup(tmp_path)
    platform.items = platform.items[:1]
    solver.fail_id = "101"
    runner.run()
    bars = []

    class Progress:
        disable = True

        def __init__(self, **kwargs):
            self.options = kwargs
            self.updates = 0
            bars.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def update(self, count):
            self.updates += count

    monkeypatch.setattr("omniedu_eval.runner.tqdm", Progress)
    solver.fail_id = None
    assert runner.run()["all_completed"]
    assert bars[0].options["total"] == 2
    assert bars[0].options["initial"] == 1
    assert bars[0].updates == 1
