# Model Quality Checks

AI Switch's quality check is a small, deterministic diagnostic suite for comparing configured endpoints under the same conditions. It is not a leaderboard benchmark and does not establish general model quality, provider identity, or production safety.

## Modes and score

- **Community** sends 8 automatically graded Chinese community prompts. The prompt library's **社区热门测试** collection contains 20 prompts total; the other 12 are visual or proof tasks for chat and manual review. The community score averages only its populated dimensions (instruction, reasoning, math), and is not comparable to the six-dimension standard score.

- **Quick** sends 12 requests: two tasks in each of instruction following, reasoning, math, structured output, context grounding, and code understanding.
- **Standard** contains 44 Chinese tasks: 4 instruction, 14 reasoning, 12 math, 6 structured output, 6 grounding and 4 code tasks. Requests may stop early or include upstream retries.
- **Two rounds** repeats the selected suite once and reports consistency. This doubles the requests.
- The 0–100 score is the macro-average of the six category accuracies. A failed request stays in the denominator, so outages cannot inflate accuracy. Incomplete/truncated responses are not scored as correct.
- The first-round 95% Wilson interval describes only this tiny fixed sample. Its width is a warning about sample size, not a confidence guarantee for real-world performance.
- Latency uses successful HTTP responses only and includes wall-clock time for retries. P50/P95 use nearest-rank observations, not interpolated percentiles. No streaming/TTFT or concurrent load test is performed.
- Repeat consistency compares pass/fail outcomes only for tasks with two complete, non-truncated responses. It can be 100% when both answers are wrong; it measures grading stability, not correctness or identical answer text. The report includes the comparable task count.

## Protocol and safety

The evaluator uses the verified chat, Responses, or Anthropic Messages endpoint; temperature is zero where supported; output limit is 1,024 tokens. Model responses are non-streaming JSON, read incrementally with a 60-second sample budget shared by the optional agentic retry and a 2 MiB body limit. It sends tasks serially per model to preserve latency comparability. The optional agentic retry may send the same prompt a second time when the upstream explicitly requires tool declarations; reports include both task count and actual HTTP attempts. The UI confirmation estimates test tasks, not billable tokens or retries.

The UI starts background jobs and polls per-sample progress every second. At most two jobs run at once, and identical active jobs are reused. Cancel stops subsequent requests; the current HTTP call may still finish. Cancellation does not overwrite the previous report. Closing the browser stops future samples after a 120-second polling lease. A stalled job becomes a visible failure after 150 seconds without sample progress, and continues occupying its worker slot until the outstanding call exits. Server restarts invalidate in-memory job IDs and the UI displays an error rather than waiting forever.

HTTP 401/403/429 stops the rest of the suite immediately; three consecutive request errors also stop it. Remaining cases are recorded as `skipped` with zero HTTP attempts and remain in the score/reliability denominator. Existing completed sample evidence is retained. Incorrect but successfully returned answers do not trigger this stop condition.

Prompts, expected values and clipped outputs are retained locally in the existing model-quality record for inspection. API keys, vendor headers, and upstream error bodies are not recorded. The report endpoint returns one report on demand; the model catalog returns summary data only. Retention follows the existing configuration-data storage and backup policy. These prompts contain synthetic examples and ask the model not to run code; no supplied code is executed by AI Switch.

Estimated USD cost is shown only if all tasks completed, every response reports input and output token usage, no fallback retry occurred, and the local model price is known. Otherwise cost is unavailable, not zero. This estimate uses reference prices, not the provider's actual billing or group multiplier. The returned model name is an unverified metadata signal and never contributes to the score.

## Public project references

### 社区热门题（2026-11-22 核对）

`core/community_quality.py` 收录20道中文社区测试，模板库筛选「社区热门测试」或对话模板同名分组可选；质量检测模式「社区热门」执行其中8道确定性评分题。原44道诊断题保留。

自动题：可选形状糖果（21及保证取法）、不能选形状糖果（29）、另一组数量糖果（20）、9.11/9.9、负数比较、strawberry、strawberrrry、50米洗车。糖果规则显式写清；对可选形状题检查JSON总数与所有可行最优取法，拒绝只包含21或错误分配的回答。离线穷举六类糖果各自可能取出的数量，独立验证21、29、20及判定函数。

人工题：鹈鹕SVG、鹈鹕动画、鹈鹕/孙悟空/秦始皇/糖果融合、企鹅骑车变体、四杯相邻交换、封口无底杯、旋转六边形弹球、旋转立方体、10点10分时钟、Flappy Bird、俄罗斯方块、太阳系。详情展示来源与观察要点，答案/观察要点不进入发送题面。水杯来源声称最优8次，本地未独立证明，明确人工审核。作品不自动计入正确率；SVG能解析或出现指定数字都不等于作品正确。

主要出处：

- [Simon Willison 的鹈鹕原题](https://github.com/simonw/pelican-bicycle)及[持续更新的演示](https://simonwillison.net/tags/pelican-riding-a-bicycle/)。
- [糖果规则歧义讨论](https://linux.do/t/topic/2951183)、[糖果CLI实现](https://github.com/haowang02/codex-candy-eval)、[另一组数量](https://aiallyouneed.com/learn/jiangzhi-test.html)。本项目不采用来源脚本“包含21即通过”的判法。
- [2026年11月社区融合提示词](https://www.nodeseek.com/post-1045038-1)、[水杯题](https://linux.do/t/topic/2797049)、[草莓拼写变体实测](https://linux.do/t/topic/2880701)。
- [OpenRouter测试入口](https://openrouter.ai/zh-CN/chat)、[HumanBench](https://humanbench.xiaoke.ai/)、[Flavio Adamo旋转六边形](https://x.com/flavioAd/status/1885449107436679394)、[AI Test Museum](https://aitestmuseum.com/tests)。

条目注明中文翻译/整理/变体；该集合包含近期仍在传播的经典梗及新变体，并非20道都在2026年首次出现。单题表现不证明模型身份或“降智”。

对话的SVG/HTML代码可展开作品预览与下载：预览采用仅允许脚本的sandbox（不允许same-origin）、CSP和移除外部资源，支持HTML内联JavaScript、Canvas、交互及CSS/SVG动画；外部脚本、联网资源不可用。预览位于源码前，点击后滚动到预览位置，再次点击重新运行。支持多个代码块、反引号或波浪线围栏及XML格式SVG。每个作品下载保留原始代码；回复操作区新增HTML下载，含HTML作品时下载第一个HTML作品原文，普通回答导出独立HTML文档。隔离Chrome验证Canvas像素、动画、真实按钮交互/重启、主页面不可访问、多作品及HTML/SVG/DOCX/PDF下载；未调用真实供应商创作。

### 中文题库 v4（2026-11-22）

原有 24 道题面及名称已中文化，另新增 20 道公开基准的中文翻译／改编题，合计 44 道。代码语法、JSON 字段名和特定输出标记保留技术原文。快速模式仍取每类前两道，共 12 道；标准模式覆盖全部 44 道，两轮为 88 道。六个维度仍等权，题量不同不改变维度权重。版本号和 suite_id 已更新，历史报告原样保留，比较时应选择同版本、同套件。

- [GSM8K](https://github.com/openai/grade-school-math/tree/3101c7d5072418e28b9008a6636bde82a006892c)：test.jsonl 第 1–6 题，涵盖卖鸭蛋、布料、翻修房屋、冲刺距离、鸡饲料、第二件折扣。
- [BIG-Bench Hard](https://github.com/suzgunmirac/BIG-Bench-Hard/tree/9ee07bd481feebf959a6b59d61ea57bdcf30964d)：boolean_expressions、date_understanding、dyck_languages、multistep_arithmetic_two、object_counting 各前两题；tracking_shuffled_objects_three_objects、logical_deduction_three_objects、web_of_lies、navigate 各第一题，共 14 道。

每道新增题在 `core/quality_benchmarks.py` 留存固定提交来源链接、零基 source_index、中文标题及改编标记。调整包括中文人名、中文判断答案、日期格式、将选择题改为短答案以及补充严格输出格式。来源许可见 [LICENSES.txt](quality-sources/LICENSES.txt)。题库模板仅插入题面，评分答案由检测器独立使用。

这些是常用公开基准的少量选题；本地中文改编及严格评分结果不能当作官方 GSM8K/BBH 跑分，也不代表这些公开题未被模型训练使用。此次验证使用隔离模拟响应及回环服务，没有执行付费模型评测。

Research was recorded from official GitHub READMEs and source files (SHA pinned in `memory/quality-research-2026-11-12/sources.json`; that directory is local-only):

- [EleutherAI/lm-evaluation-harness](https://github.com/EleutherAI/lm-evaluation-harness): task configs, deterministic generation, explicit exact-match filters and aggregate metrics. The implementation uses the idea of versioned task definitions and explicit normalization, not its datasets.
- [promptfoo/promptfoo](https://github.com/promptfoo/promptfoo): per-case assertions, pass/fail reasons and visible test inputs. We borrow explicit assertions and case evidence, not its provider/runtime framework.
- [confident-ai/deepeval](https://github.com/confident-ai/deepeval): strict structured-output validation and per-metric score/reason. This suite uses deterministic JSON parsing rather than an extra judge model.
- [UKGovernmentBEIS/inspect_ai](https://github.com/UKGovernmentBEIS/inspect_ai): correctness aggregation, no-answer handling and composable metrics. Here request errors are separately reported and remain misses in the macro score.
- [modelscope/evalscope](https://github.com/modelscope/evalscope): category/subset summaries and scoped result analysis. Here categories have equal weight and no LLM-generated narrative.
- [huggingface/lighteval](https://github.com/huggingface/lighteval): normalization utilities, repeat-aware experiment tracking and saved sample details. Here repeat consistency and local report evidence are lightweight equivalents.

These projects offer much broader datasets and evaluation coverage. AI Switch intentionally adopts their reporting and scoring patterns while keeping this online endpoint check short, self-contained and dependency-free.

Pinned scoring/reporting sources used in the comparison:

| Project | Source inspected | Applied in AI Switch |
| --- | --- | --- |
| lm-evaluation-harness | [gsm8k.yaml](https://github.com/EleutherAI/lm-evaluation-harness/blob/d6de81643928d653435c431bae19945d41d32520/lm_eval/tasks/gsm8k/gsm8k.yaml) | Versioned cases and explicit per-task scorers |
| Promptfoo | [json.ts](https://github.com/promptfoo/promptfoo/blob/e4ecd0e48b08aedebe186b2ee868b0f31c62e3fe/src/assertions/json.ts) | JSON assertions and failure reasons |
| DeepEval | [json_correctness.py](https://github.com/confident-ai/deepeval/blob/debe7955c0029add96f8340e38932ae62a77907c/deepeval/metrics/json_correctness/json_correctness.py) | Strict structured-output checks and reasons |
| Inspect AI | [accuracy.py](https://github.com/UKGovernmentBEIS/inspect_ai/blob/88eef6a234f8522dd7c0e5745c6a0e4f2486227e/src/inspect_ai/scorer/_metrics/accuracy.py) | Sample correctness aggregation and missing-answer handling |
| EvalScope | [report.py](https://github.com/modelscope/evalscope/blob/6f1fde76b2f17b146a12fcde0ea560dbe5d5b206/evalscope/report/report.py) | Category summaries and report metadata |
| LightEval | [evaluation_tracker.py](https://github.com/huggingface/lighteval/blob/b97a6533bec22c4184b88526366fdf5d73d502c9/src/lighteval/logging/evaluation_tracker.py) | Saved sample evidence and experiment identifiers |
