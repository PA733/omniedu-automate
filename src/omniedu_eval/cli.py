from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from tqdm.contrib.logging import logging_redirect_tqdm

from .agent import Solver
from .config import EvaluationError, Settings
from .platform import OmniEduClient
from .runner import Runner
from .state import StateStore


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="OmniEdu 鸿蒙/Java 模型测评")
    parser.add_argument("--env", type=Path, default=Path(".env"), help="配置文件路径")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="验证账号登录，不显示会话凭据")
    scan = sub.add_parser("scan", help="扫描所有 examination/homework；不开始答题")
    scan.add_argument("--json", action="store_true")
    run = sub.add_parser("run", help="自动逐题作答、提交并处理下一个项目；自动恢复断点")
    run.add_argument("--limit", type=int, default=0, help="本轮最多处理项目数，0 表示全部")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)
    client = solver = None
    try:
        settings = Settings.load(args.env)
        if args.command == "run":
            settings.require_openai()
            if args.limit < 0:
                raise EvaluationError("--limit 不能为负数")
        client = OmniEduClient(settings)
        client.login()
        if args.command == "login":
            print("登录成功，租户及用户会话已验证。")
            return 0
        store = StateStore(settings.run_dir, settings.tenant_id, settings.course_id, client.user_id)
        if args.command == "run":
            solver = Solver(settings)
        runner = Runner(settings, client, solver, store)
        if args.command == "scan":
            rows = runner.scan()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for row in rows:
                    print(
                        f"{row['kind']:12} {row['id']} {row['state']:10} {row['name']}：{row['reason']}"
                    )
                print(f"共 {len(rows)} 项，可作答 {sum(r['state'] == 'ready' for r in rows)} 项")
            return 0
        with logging_redirect_tqdm():
            report = runner.run(limit=args.limit)
        print(f"报告：{store.root / 'report.json'}")
        if report["all_completed"]:
            print("全部测评项目均已确认提交。")
            return 0
        print(f"本轮处理 {report['processed']} 项，仍有 {len(report['remaining'])} 项未完成。")
        return 2
    except EvaluationError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("运行已中断；下次 run 将从已保存答案继续。", file=sys.stderr)
        return 130
    finally:
        if solver:
            solver.close()
        if client:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
