# 多 agent 与并行：官方项目怎么做

调研日期：2026-12-01。

## 为什么查

RepoAegis 现在只有一个 agent。它的循环照 mini-swe-agent 的写法：调模型、执行工具、把结果交回模型，直到交卷。用户想知道能不能引入子 agent 并行，并特别关心两种做法的区别：

- **A 类：调度程序规划。** 由一段写死的程序（脚本或固定流程）事先决定开几个子 agent、各干什么、怎么并行、怎么汇总。
- **B 类：agent 自己派生。** 由 agent 在运行中自己决定要不要开子 agent、开几个、什么时候并发。

## 方法和出处

由一个子 agent 读一手来源：原文博客、官方文档、论文原文、仓库源码。源码快照的版本如下：

- `OpenHands/software-agent-sdk` 48454394
- `OpenHands/OpenHands` 标签 0.59.0
- `SWE-agent/SWE-agent` 3ea751c0
- `SWE-agent/mini-swe-agent` 04d809ce
- `openai/codex` 6984bcc0

标注规则沿用调研报告的惯例：【一手】（附 URL 或"仓库路径:行号"）、【推断】、【待验证】。网页是用抓取工具读的，工具会先压缩再返回，所以引文是短引文，没有逐字核对整页。出处由子 agent 本次打开并记录，主 agent 没有逐条复核。**下面所有效果数字都是厂商或论文作者自报，没有找到第三方复现。**

## 一、Anthropic：先分清"程序拿着计划"还是"模型拿着计划"

Anthropic 的《Building effective agents》（2024-12）把系统分成两种：

- **workflow**：LLM 和工具"按预先写好的代码路径编排"，原文 "orchestrated through predefined code paths"，对应 A 类；
- **agent**：LLM "自己决定流程和工具用法"，原文 "dynamically direct their own processes"，对应 B 类。

按这个定义，RepoAegis 里面的单 agent 循环属于 agent；外面"打标签 → 跑一次 → 开 PR"这层壳是写死的，属于 workflow。

文中和并行有关的几种模式：

- **parallelization**：子任务事先定好，分片同时跑或投票。代码方面的例子是"几个不同的提示词各自审查代码"。属于 A 类。
- **orchestrator-workers**：子任务由编排者看了输入之后才决定。原文的适用例子正是改多个文件的编程产品。属于 B 类。
- **evaluator-optimizer**：一个模型生成，另一个评估并给反馈，循环往复。前提是评估标准清楚。

总原则是先用最简单的方案，需要时才加复杂度（原文 "only increasing complexity when needed"）。

《How we built our multi-agent research system》（2025-06）是 B 类的代表：

- 主 agent 定策略，一次并行开 3–5 个子 agent，同步等它们都结束。
- 【厂商自报】token 约为聊天的 15 倍；效果差异的 80% 可以单用 token 用量解释，也就是说多 agent 的收益很大一部分来自"花了更多 token"。
- 原文点名编程不太合适："most coding tasks involve fewer truly parallelizable tasks than research"。
- 已知失败：简单查询也开 50 个子 agent、重复查同一件事、无休止地找根本不存在的来源。

Claude Code 官方文档：

- 子 agent 有独立的上下文，只交回摘要；可以并行、可以在后台跑、最多嵌套三层。
- 动态工作流把计划写进脚本，原文 "A workflow moves the plan into code"，属于 A 类。
- agent 团队（多个会话共享任务列表）不适合改同一文件，原文 "Two teammates editing the same file leads to overwrites"。
- 后台命令只是 Bash 工具加 `run_in_background`，是一个 agent 同时等一个进程，不是多 agent。

## 二、Cognition（Devin）：写代码保持单线程

《Don't Build Multi-Agents》（2025-06）反对让多个子 agent 分头并行写代码，两条理由：

- 各 agent 要共享完整的运行轨迹，而不只是单条消息；
- 每个行动里都藏着决定，原文 "Actions carry implicit decisions"，决定互相冲突，结果就坏。

文中的例子是拆开做 Flappy Bird：一个子 agent 做了马里奥风格的背景，另一个做的小鸟风格对不上。作者推荐单线程的 agent，任务太长时再加一个压缩历史的模型。

后续文章《Multi-Agents: What's Actually Working》（2026-04）更新了结论：

- 写操作保持单线程时，多 agent 效果最好（原文 "work best today when writes stay single-threaded"）。
- 现实中有效的是两种：只读的子 agent，和**事先不共享任何上下文的审查 agent**。
- 【厂商自报】Devin Review 平均每个 PR 抓到 2 个 bug，约 58% 是严重 bug。
- 并行写代码的"agent 群"至今没人真正用起来。

## 三、修 issue 的开源项目

- **mini-swe-agent**：只有单 agent。README 写明原文 "completely linear history"。并行只发生在跑基准测试时同时跑不同的题目（`run/benchmarks/swebench.py:209,257`）。
- **SWE-agent**：干活的也是单 agent，外面多一层 `RetryAgent`（`agents.py:257`）。它串行跑几次，每次前重置环境（`:321-326`），再由评审模型打分，或由挑选模型（Chooser）从几份结果里选一个（`reviewer.py:292,499,559`）。属于 A 类。【待验证】官方是否用它刷过榜。
- **OpenHands**：有委派机制，换过两代。
  - 旧版每次只能有一个下级，父 agent 暂停等它（标签 0.59.0，`agent_controller.py:109,447-472`）。
  - 新版是 SDK 里的 Task 工具（`openhands-tools/openhands/tools/task/definition.py:181`）：模型在同一轮发出多个 Task 调用，就能并发执行。属于 B 类。
  - 子 agent 和父 agent 共用同一个工作目录（`task/manager.py:331`），【推断】没有写隔离。
  - 工具说明里写了什么时候不要用：一条 grep 就能回答时，或者要改文件时。

## 四、商业产品

- **Codex 云端**：同一个任务可以跑 1–4 份，命令行参数 `--attempts`，注释原文 "Number of assistant attempts (best-of-N)"（`codex-rs/cloud-tasks/src/cli.rs:39-59`）。由用户用 `--attempt N` 选一份应用到本地。【推断】挑选由人做，客户端源码里没有自动挑选的逻辑。【待验证】云端是否先自动排序。
- **Copilot**：一个任务一个会话、一个 PR，原文 "one branch at a time and can open one pull request per task"。文档没提子 agent。

## 五、"同一个 issue 跑几次，再挑一个"

这叫测试时扩展：模型训练好以后，在使用时多花算力换效果。修 issue 场景里的公开做法：

- **Anthropic 公布 SWE-bench 成绩时的"high compute"**，分三步：并行采样多次；丢掉让可见回归测试失败的补丁；用内部评分模型挑一个。【厂商自报】Sonnet 4 从 72.7% 提到 80.2%。【待验证】采样次数和评分模型是什么，原文没写。
- **Agentless**（arXiv 2407.01489）：每个 bug 生成约 40 个候选补丁，用回归测试加自己生成的复现测试过滤，再多数投票，完全不用模型评审。【论文自报】每题约 0.70 美元。
- **OpenHands critic**：一个专门训练的打分模型做 N 选一。【厂商自报】5 次挑一，从 60.6% 提到 66.4%。2026-03 已进入 SDK，也可以分数过线就提前停，平均只跑 1.35 次。
- **R2E-Gym**（arXiv 2504.07164）：跑测试的挑选器区分度低，靠模型判断的挑选器偏向看代码风格，两者混用最好。

这些都属于 A 类：跑几份、怎么挑，全由程序事先定好。各家共同的瓶颈是挑选器：要么靠测试，要么靠另一个模型，单靠哪一种都有短板。

## 六、两类做法的对比

**A 类（调度程序规划）。**

- 优点：可预期、可重跑，中间结果不进 agent 的上下文；质量步骤可以写死，比如审查、测试过滤；适合无人值守的 CI。
- 代价：跑 N 份就是大约 N 倍花费，简单题也付 N 倍。
- 已知失败：挑选器不可靠；仓库没有测试、或测试覆盖不到这次修改时，测试过滤就失效。

**B 类（agent 自己派生）。**

- 优点：拆法能随输入变化；子 agent 隔离上下文，主 agent 的上下文更干净。
- 代价：token 约为聊天的 15 倍，延迟更高。
- 已知失败：乱开子 agent、重复劳动、隐含决定冲突、改同一文件互相覆盖。Anthropic 用 16 个 agent 写 C 编译器的实验里，所有 agent 一度卡在同一个 bug 上互相覆盖，后来把文件分给不同的 agent 才解决。

## 七、借鉴什么，不借鉴什么

- **Cognition 2026 的"干净上下文审查"**：借鉴。成本只是多一次调用，正好回答"你怎么知道它没改坏"。
- **Anthropic 的 evaluator-optimizer**：借鉴它的形式，即审查结果能打回去再改。前提是定好最多几轮。
- **测试时扩展（Agentless、Anthropic high compute、OpenHands critic）**：留作以后的选项。RepoAegis 面对的小仓库常常没有测试，挑选信号不可靠。
- **OpenHands 的 Task 工具、Anthropic 的研究系统（B 类）**：不借鉴。小 issue 拆不出能并行的部分，乱开子 agent 的成本又不可预期。
- **agent 团队、平级自领任务**：不借鉴。那是为几百个文件、几周规模、有参照答案的工作设计的。
- **Bash 后台命令**：不借鉴。小 issue 的测试通常不长，给前台命令设超时就够了（已实现）。

## 八、据此的建议

1. **写代码只用一个 agent。** 各家结论一致，小 issue 也拆不出能并行写的部分。
2. **交卷后由流程固定加一步审查（A 类）。** 审查模型只看 issue 和补丁，看不到写代码 agent 的过程。要定的是：审查只出意见、写进 PR 描述，还是可以打回去改；打回去的话最多几轮。这一步最好在真实运行中比较"有审查"和"无审查"的差别。
3. **"跑几份挑一份"以后再考虑。** 等真实运行显示单次成功率不稳定、而且目标仓库有测试可用时再说。用 Actions 的 matrix 就能并行跑几份。
4. **上下文压力先用截断、压缩工具输出来解决，不用子 agent。** 等真实运行中看到上下文确实被撑满再说。这和"上下文窗口"那个话题一起讨论。

## 九、尚未查清的

- Anthropic high compute 的采样次数和评分模型是什么。
- Codex 云端的几份是否各自一个沙箱、云端是否先自动排序。
- Copilot 内部有没有子 agent；同一个 issue 能不能同时交给多个 agent。
- DeepSeek 接口对并发请求的速率限制。
- Agentless 论文里作者对自身局限的原文表述（只读到摘要和方法部分）。
