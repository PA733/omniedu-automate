# OmniEdu 模型测评

Python 命令行项目：从 `.env` 登录测试账号，扫描 `COURSE_ID` 下全部 examination 和 homework，逐项读取题目，使用 **`gpt-6-astra`** 作答，校验答案后提交并回读确认，继续处理下一个项目。

Agent 通过 OpenAI Responses API 流式接收答案，默认启用 `web_search` 与 `code_interpreter`。每题独立上下文，提示词覆盖鸿蒙、ArkTS/ArkUI、Java、Spring 和 MyBatis；模型按题目需要调用已启用的工具。Code Interpreter 是 Python 环境，不能保证具有 Java 或鸿蒙 SDK。

## 启动

```bash
uv sync --extra dev
# 首次配置；如果 .env 已存在，请直接编辑，不要覆盖。
cp -n .env.example .env
chmod 600 .env
```

编辑 `.env`：

```dotenv
OMNIEDU_USERNAME=
OMNIEDU_PASSWORD=你的原始密码
OMNIEDU_PASSWORD_MD5=
OMNIEDU_SUB_ACCOUNT=机构账号
COURSE_ID=课程的instanceId
OPENAI_API_KEY=你的API密钥
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-6-astra
```

机构登录的 `username` 可以为空，账号填写在 `OMNIEDU_SUB_ACCOUNT`。密码配置二选一：原始密码由程序转为 MD5；已有密码摘要则填写 `OMNIEDU_PASSWORD_MD5` 并清空 `OMNIEDU_PASSWORD`。

```bash
uv run omniedu-eval login       # 验证登录及租户
uv run omniedu-eval scan        # 列出全部项目及当前状态，不开始答题
uv run omniedu-eval scan --json
uv run omniedu-eval run         # 自动完成全部当前可作答项目并提交
```

`run` 会实际调用模型并提交平台。限定本轮项目数可用 `run --limit 1`；指定配置文件可用 `omniedu-eval --env /path/to/.env run`。环境变量优先于 `.env`。服务端需要支持流式 Responses API、结构化输出和 Web Search。如果当前 API Key 不支持 Code Interpreter，在 `.env` 中设置 `OPENAI_CODE_INTERPRETER=false` 即可仅启用网页搜索。此时模型无法用 Python 验证计算或代码输出。

## 执行方式

- 扫描课程的考试、作业两个列表，按 `homeworkId` 去重，以截止时间排序。支持当前完整数组响应及带 `records/total` 的分页响应；结构异常会报错。
- 用每项的 `homework-submit-info` 判定状态：`0` 未提交、`3` 补交中、`4` 重做中可进入候选；`1` 已提交直接跳过。还检查作答阶段、剩余次数、截止时间和允许迟到时间。
- 按平台的 `startOrContinue` 开始或继续试卷。项目依次处理，每个项目默认最多同时解答 3 题；设置 `QUESTION_CONCURRENCY=1` 可完全串行。
- 终端使用 `tqdm` 显示题目进度、用时和预计剩余时间；断点续跑时从已缓存的答案数开始计数。输出重定向到文件时改用普通进度日志。
- 支持单选、多选、判断、填空、简答/以文本提交的编程题。模型只看到题干、选项和题目附件；历史答案、平台评分答案和个人信息不进入模型提示。
- 保持 API 原始选项 key，处理 `objectiveSeq`；填空使用平台的 `[{"answer":"…","seq":1}]` JSON 字符串，简答使用 `subjectiveAnswer`。不支持的题型或附件格式会明确失败，避免漏题后交卷。
- 题干 HTML 图片传入模型；附件仅允许 OmniEdu 的资源域名，最多 20 MB，上传到 OpenAI 后尝试清理。附件读取失败时不忽略附件继续作答。
- 每题校验 ID、选项、题型、填空数和非空答案。全部题目有效后才能生成提交内容；提交前再次检查平台状态。
- POST 交卷不自动重试。无论 HTTP 成功或超时，均回读平台状态；确认 `submitStatus=1` 才记为完成。提交结果不确定时保存现场，避免占用另一次提交机会。
- 一项失败后继续其他项目。完成一轮后重新扫描，处理新开放的项目；最终报告保留所有未完成项目及原因，不把“暂时不可作答”算作完成。

`POLL_INTERVAL=0` 表示本轮结束后报告未开始项目并退出；设置为正数会按该秒数等待未开始项目。过期、次数耗尽及未知提交状态不会无限重试。

## 断点及结果

记录保存在 `data/runs/<COURSE_ID>/<账号与租户哈希>/`：

| 文件 | 内容 |
| --- | --- |
| `report.json` | 本轮结果、是否全部完成、未完成项目 |
| `<项目ID>/state.json` | 每题答案、简短依据、来源、模型响应 ID、token 使用量和实际工具调用 |
| `<项目ID>/paper.json` | 可复用的试卷缓存，包含题干、选项、附件及作答上下文 |
| `<项目ID>/submission.json` | 实际提交内容 |
| `<项目ID>/scores.json` | 平台允许读取的成绩记录 |

再次执行 `run` 会复用同一账号、租户、课程、模型配置和试卷组下已通过校验的答案，并直接从缓存试卷继续未完成题目。作答时间、剩余次数或提交阶段变化时重新读取试卷；缓存损坏也会重新获取，已保存的有效答案仍可复用。

使用缓存试卷时，提交前会重新读取服务端试卷核对题目指纹。若题目变更，本轮不提交，刷新题目缓存；下次运行仅重做变更题目。缓存不会跳过服务器状态和截止时间校验。

同一账号课程的进程锁防止并发重复提交。不要在提交状态不明确时删除断点文件：先核实平台结果，已提交的项目会在下次运行中自动确认。

程序不打印密码或 token，不将它们发送给解题 Agent。运行文件按 `0600` 权限写入。

退出码：`0` 成功/全部完成；`1` 配置或执行错误；`2` 本轮结束但仍有未完成项目；`130` 用户中断。

## 验证

```bash
uv run pytest -q
uv run ruff check src tests
```

测试覆盖登录协议、真实接口结构、题型编码、选项顺序、断点恢复、超时提交核对、重复提交防护、新开放项目、分页及模型工具请求；测试使用模拟 HTTP/模型，不消费线上提交次数。

平台可能调整协议，程序遇到未知结构会停止相应操作并报告。

OpenAI 官方文档：[GPT-6 Astra](https://developers.openai.com/api/docs/models/gpt-6-astra)、[Code Interpreter](https://developers.openai.com/api/docs/guides/tools-code-interpreter)、[Web Search](https://developers.openai.com/api/docs/guides/tools-web-search)。
