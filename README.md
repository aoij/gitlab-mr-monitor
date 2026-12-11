# GitLab MR 任务监控与自动代码审核工作台

一套面向团队日常研发协作的 **Windows 原生轻量级 GitLab MR 监控 + AI 自动代码审查闭环系统**。

它将 **Go 原生托盘桌面监控台**、**Opened MR 智能预筛与复核引擎** 以及 **确定性审查交付流水线** 融为一体，实现从「发现待审 MR → 增量剥离噪音 → AI 审查与历史讨论逐条核验 → 自动行级评论/原线程追问 → 零阻塞自动 Approve → 合并提测/催审提醒」的端到端自动化。

---

## 效果预览（已脱敏）

### 1. Go 原生桌面监控与自动审查控制台
> 纯 GUI 子系统编译（无控制台黑框），常驻系统托盘，按需唤醒独立窗口，关闭窗口自动释放内存。支持切换模型/推理档位、暂停/恢复巡检、勾选指定 MR 人工重审、历史 30 天报告预览及运行日志/异常排查。

![GitLab MR 任务监控控制台](docs/images/console-dashboard.png)

### 2. GitLab 讨论线程自动复核与追问闭环
> 当作者推送新 commit 或在评论下回复“已修复”时，系统自动对照最新代码逐条核验历史讨论：核验通过则写入跨提交防重台账（本系统发起的线程自动回复并 Resolve，他人发起的线程补发修复确认待发起人关闭）；若代码仍存在明确漏洞，则在原线程精准追问，绝不新开重复评论。

![GitLab 讨论线程自动复核追问](docs/images/auto-recheck-thread.png)

---

## 核心后台任务说明（这几个任务分别是干什么的？）

本工作台统一纳管并可视化监控以下 **4 个 Windows 后台定时任务**：

| 任务名称 | 调度标识 | 默认周期 | 它是干什么的？ | 解决什么痛点？ |
| :--- | :--- | :---: | :--- | :--- |
| **MR 自动代码审查** | `Codex-GitLab-MR-AutoReview` | 2~10 分钟 | 自动巡检指派给当前评审人的 Opened MR；剥离合主干/已审旧代码噪音，调用大模型结合历史讨论账本静态核查最新代码；有中高风险时自动发代码行评论/原线程追问并推送钉钉，无阻塞项且零未解决讨论时自动点击 Approve。 | 解放人工初审与反复复核精力，新 commit 推送或作者回复后自动验证是否真的修好，杜绝漏审与重复刷屏。 |
| **合并提测通知** | `Codex-PRMergeNotify-Prefilter` | 2 分钟 | 监听目标分支上最新合入（Merged）的 MR，自动提取关联的任务/缺陷编号，按控制台配置的「提测接收人」自动发送钉钉提测通知，并支持联动禅道自动流转状态。 | 避免代码合完忘记通知测试、手工复制 MR 链接和单号容易遗漏的问题。 |
| **待审核 MR 催审** | `Codex-MRReviewReminder-Script` | 2 分钟 | 定时扫描长时间处于打开状态且无人评审/超时的待审 MR，汇总发送催审提醒。 | 防止紧急修复或常规需求 MR 长时间无人处理、阻塞联调与发版。 |
| **审核通过合并提醒** | `Codex-MRMergeReminder-Script` | 30 分钟 | 定时检查已经审核通过（Approved）但作者尚未点击合并的 MR，提醒作者及时合入。 | 减少已过审 MR 长期挂起导致后续合主干产生大量代码冲突。 |

---

## 自动代码审查与复核闭环架构

```mermaid
flowchart TD
    A["定时巡检 _filter_opened_mrs.py"] --> B{"筛选指派给当前评审人的非 Draft MR"}
    B -->|无候选| Z["结束本轮（不启动大模型）"]
    B -->|已过审且外部讨论刚清零| M["免模型秒批 deliver_review_result.py --auto-approve-only"]
    B -->|首次审查 / 新 commit 推送 / 作者新回复 / 评论全解决| C["启动前实时资格复核 recheck_candidate_eligibility.py"]
    C --> D["快速预采集 mr_fast_context.py<br/>1. 剥离合主干/已审旧文件噪音<br/>2. 保护未解决历史讨论对应文件<br/>3. 打包 review-bundle.md 与讨论账本"]
    D --> E["动态推理档位分流<br/>小体量/增量复核降档提速，大 MR 保持高档"]
    E --> F["大模型只读审查并输出精简 mr-iid-result.json"]
    F --> G["确定性交付 deliver_review_result.py"]
    G --> G1["历史讨论核验 accepted：<br/>本系统线程自动确认并 Resolve；<br/>他人线程补发修复确认（不强关）"]
    G --> G2["历史讨论核验 still_broken：<br/>按 head_sha 去重在原线程追问（上限 3 次防刷屏）"]
    G --> G3["新发现中/高/严重风险：<br/>跨提交防重后发代码行评论 + 去重钉钉通知"]
    G --> G4["无阻塞项且零未解决讨论：<br/>自动校验覆盖矩阵并点击 GitLab Approve"]
```

---

## 核心特性亮点

1. **新 commit 与作者回复双驱动自动复核**
   - 作者推送新 commit（`head_sha` 变化）时，即使旧版本仍留有未解决讨论，也自动进入复核，对照最新代码验证问题是否真正关闭；本版本审完后立即恢复拦截，杜绝同版本空跑。
   - 作者在原讨论下回复（无论是否点击 Resolve）自动触发核验；同一线程连续追问设上限（默认 3 次）并按提交 `head` 隐藏标记去重，防止刷屏。
2. **三重基线收敛与增量裁剪（反扩审、省 Token）**
   - 自动排除合主干（`master/dev`）带入的他人提交、交叉合并旧提交与前序已审未动文件，同时把**所有未解决/待核验历史讨论涉及的文件**加入保护白名单，避免误剔除。
   - 预采集直接生成 `review-bundle.md`（中小 diff ≤48KB 自动内联，头部直出需求预采集状态与人工忽略台账），大幅减少模型工具往返次数。
3. **动态推理档位与确定性收口**
   - 当配置为 `max/xhigh/ultra` 时，对小体量 MR（≤5 文件且 ≤350 行）或增量修复/复核 MR（≤6 文件且 ≤1500 行）自动降一档至 `high`，兼顾速度与超时稳定性；大型或高风险首次变更保持最高档位。
   - 模型只需输出 1 份精简 JSON（`mr-<iid>-result.json`），后续行评论定位吸附、跨提交防重、报告渲染、覆盖率校验、自动 Approve 与状态落盘均由 Python 确定性脚本 2 秒内完成。
4. **Go 原生轻盈桌面端**
   - 纯 Windows GUI 子系统（`-H=windowsgui`），零控制台黑框、后台驻留托盘、按需拉起独立监控窗口，单实例互斥防多开。

---

## 目录结构

```text
gitlab-mr-monitor/
├── README.md                                 # 项目说明与架构文档
├── config.example.ini                        # GitLab / 钉钉 / 禅道配置示例模板
├── docs/images/                              # 脱敏后的界面与自动复核效果截图
├── go-app/                                   # Go 原生 Windows 托盘与桌面主控台源码
│   ├── main.go                               # 入口、单实例保护与托盘事件循环
│   ├── internal/
│   │   ├── autoreview/                       # 自动审查状态聚合、历史报告与手动送审队列
│   │   ├── config/                           # 任务定义、路径与提测通知人配置
│   │   ├── monitor/                          # 计划任务巡检、日志轮转与异常汇总
│   │   ├── scheduler/                        # Windows Task Scheduler COM 交互封装
│   │   ├── server/                           # 本地 HTTP/SSE 控制面 API
│   │   └── winui/                            # 原生托盘图标、菜单与独立窗口管理
│   └── web/                                  # 嵌入式前端页面（index.html / app.js / app.css）
├── auto-review/                              # 自动审查预筛、资格复核与编排执行层
│   ├── _filter_opened_mrs.py                 # Opened MR 筛选、状态判定与复核触发引擎
│   ├── recheck_candidate_eligibility.py      # 启动模型前的实时资格复核（防并发误审）
│   ├── get_pending_mr_review_candidates.py   # 候选 MR 摘要输出入口
│   ├── run-gitlab-mr-auto-review.ps1         # 统一调度 Runner（预算、动态档位、兜底收口）
│   ├── review-prompt.md                      # 精简审查提示词与 JSON Schema 约束
│   └── tests/                                # 离线单元测试套件
└── scripts/                                  # 预采集与确定性交付工具集
    ├── mr_fast_context.py                    # diff 增量收敛、hunk 上下文与讨论账本预采集
    ├── deliver_review_result.py              # 统一确定性交付、追问闭环与免模型秒批
    ├── gitlab_comment.py                     # 行级评论、原线程追问、自动 Resolve 与防重
    ├── gitlab_approve.py                     # 覆盖矩阵校验与零未解决讨论审批门禁
    ├── finalize_review_record.py             # 审查记录与指纹原子写回
    ├── review_coverage.py                    # 结构化覆盖清单与版本身份协议
    ├── review_suppression.py                 # 版本级人工忽略台账
    ├── review_output_store.py                # 产物路径管理与 30 天过期自动清理
    └── dingtalk_notify.py                    # 去重钉钉风险通知
```

---

## 快速开始

### 1. 环境要求
- Windows 10 / 11
- Go 1.22+（用于编译桌面监控端）
- Python 3.10+（依赖 `requests`）
- PowerShell 7（`pwsh`）与 Codex CLI（用于执行自动审查）

### 2. 配置 GitLab 与通知凭据
复制根目录配置模板并填入你自己的 GitLab 地址与 Personal Access Token（切勿提交真实 `config.ini`）：

```powershell
Copy-Item .\config.example.ini .\config.ini
```

同时根据实际环境调整 `go-app/internal/config/config.go` 与 `auto-review/_filter_opened_mrs.py` 中的本地工作路径、项目路径（`group/your-repo`）与目标评审人（`REVIEWER_TARGET`）。

### 3. 编译 Go 原生托盘监控端（无黑框纯 GUI 模式）

```powershell
cd go-app
go build -ldflags="-H=windowsgui -s -w" -o ..\GitLabMRMonitor.exe .
```

静默后台启动（仅驻留系统托盘，不弹出主窗口）：

```powershell
.\GitLabMRMonitor.exe -silent
```

### 4. 运行离线单元测试

```powershell
cd auto-review\tests
python -X utf8 -m unittest test_resolved_recheck.py
```

---

## 安全说明

- 所有真实凭据（GitLab Token、钉钉 Webhook/Secret、禅道凭据等）均通过本地 `config.ini` 或环境变量注入，已被 `.gitignore` 忽略。
- 本仓库代码与截图均已做完整脱敏处理，仅包含通用示例路径与占位配置。

## License

MIT License
