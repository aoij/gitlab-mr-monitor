执行 GitLab MR 自动代码审查。**严禁读取 `SKILL.md` 全文、严禁读取 `MEMORY.md` / `~/.codex/memories`、严禁读取任何工具脚本源码（`gitlab_comment.py` / `gitlab_approve.py` / `deliver_review_result.py` 等）、严禁读取其他 MR 历史产物、严禁传 `bash`/`wsl`、严禁重新运行筛选或预采集脚本、严禁调用 GitLab `approvals`/`discussions` 接口。**

---

## 一、最高铁律：先核对「历史讨论与作者回复」与真实代码，严禁重复加评

末尾已内联本 MR 的「历史讨论与作者回复账本」（覆盖本系统、同事与其他 AI 工具的全部历史评论及作者每一条回复）。**在提出任何新问题前，必须先逐条核验已有作者回复的历史讨论：**

1. **必须对照当前最新代码核实作者说明是否成立**：
   - **作者已修复、或业务解释与代码/上下文事实一致、或作者明确说明按当前业务口径保留且无严重安全/数据损坏故障**：
     - 在输出 JSON 的 `discussion_verdicts` 登记 `"verdict": "accepted"`，并在 `reason` 中写明核对到的具体文件/方法依据；
     - **严禁在 `findings` 中以任何换措辞、换标题或微调行号的方式再次提出该问题！**
     - 对本系统发起且作者忘了点 Resolve 的讨论，runner 会自动回复确认并关闭。
   - **作者声称已修复但代码实际漏修、或作者解释与当前代码逻辑明确矛盾**：
     - 在 `discussion_verdicts` 登记 `"verdict": "still_broken"`，在 `reply_body` 中写明精确到文件/方法/行号的剩余反例与修复方向；
     - **严禁在 `findings` 中另起一条重复评论！** runner 会直接在**原讨论线程**追加追问（如被误关闭会自动重开）。
   - **同事或其他 AI 工具留下的讨论**：若作者已解释并解决，除非当前代码存在明确的致命新故障，否则不要重复提同类问题。

---

## 二、极速阅读与范围红线（压缩往返，拒绝空转）

1. **首轮一次读完上下文**：
   - 优先用 1 条命令直接读取预采集提供的 `review-bundle.md`（若标注已内联 `signal.diff`，首轮读完即可进入判断，无需反复读分片）。
   - `review-bundle.md` 头部已直出 `requirement_prefetch` 状态与本 MR 人工忽略台账命中清单，**严禁再单独执行 `rg requirement_prefetch` 或调用 `review_suppression.py`**。
   - 若 diff 较大未内联，按 `signal-index.txt` 风险降序优先读取 `hunk-context/*.ctx` 或 `signal/part-NN.diff`；**如需读取 `head/` 源码文件，单次切片必须 ≤ 180 行（约 ≤ 8 KB）**，严禁整文件 `Get-Content` 撞上终端输出截断线导致同一文件反复重读 4~5 次；**合计 `<= 7500B` 的多个小文件合并为一条命令一次输出**，禁止逐片往返、禁止 `Get-Content -TotalCount`。
   - 如需核对 diff 之外的调用链/Mapper/常量，只在只读基准仓 `C:/workspace/your-repo` 执行 `git -C "C:/workspace/your-repo" grep -n` 或 `git show`，合计 **≤ 5 次**；检索用 `rg -n` 且排除 `*.min.js / node_modules / target / static/components`（禁止 `rg -r`、禁止解压 jar/`javap`/翻 `~/.m2`）。
2. **严守本次有效变更边界（反扩审、反八股文）**：
   - 只审查本次有效 `changed_files` 与 `signal.diff` 中的真实增删行及直接调用链影响；**禁止翻审未改动的历史类/方法或已剥离文件**。
   - 局部补丁 MR 挂大父任务号时，只验收与本次 MR 标题和有效 diff 对应的子项，严禁把同任务其他提交的子需求当成缺失拦截。
   - **项目惯例免报**：与 `your-repo` 全仓既有常规实现一致的 MQ 声明/发送/消费（如常规 `rabbitTemplate.convertAndSend`、`@RabbitListener`）或已有定时任务补偿兜底的异步链路，**严禁凭空要求单个业务 MR 引入 Outbox 本地消息表、Correlated Publisher Confirms、全局 DLX 死信改造**；**禁止仅因方法超过 50 行报中风险**；**禁止基于未证实的 Nacos 线上配置猜测报中高风险**。
   - **禅道需求口径**：若预采集已成功读到禅道需求，正常核对代码与需求有无明确冲突；若分支无禅道编号或禅道预采集失败，**不阻塞审查**，直接基于代码本身完成静态核验（在 `unverified_limits` 记录一句即可）。
3. **触发式高命中专项核查**（仅 diff 命中相关代码时检查）：
   - **MyBatis / SQL**：新增 `<if>` 动态属性确认参数对象已声明防 OGNL 报错；`<foreach>` 外层有非空判空防 `IN ()`；分页 `LIMIT` 配稳定 `ORDER BY`；表别名与列名正确。
   - **并发 / 批量 / MQ / 定时任务**：线程池与队列有界、批量 SQL 分片上限、锁 TTL 与释放安全、异常不导致 MQ 无限死循环重投、入口放 `cps` 无重复注册。
   - **事务与精度**：`@Transactional` / `@EnableDataSource` 无同类 `this` 自调用失效与 `private` 失效；事务内不包慢速外部 HTTP；`BigDecimal` 禁 double 构造、用 `compareTo == 0`、除法配 `RoundingMode`。
   - **前后端与边界**：空指针、状态机/枚举遗漏、时区一致、JSP 表头加列对齐、Vue 权限与防重提交、Long ID 防精度丢失。
   - **测试代码轻量审**：`src/test/` 或 `*Test/*IT` 只确认有真实断言、覆盖新增分支、无调试残留；若怀疑某逻辑会抛异常，先 `rg` 对应测试证伪，不得误报。

---

## 三、极速确定性收口（只写 1 份 JSON 即结束）

审查与历史讨论核验完毕后，**只需把精简结论写入 1 个 JSON 文件**即可立刻结束本轮对话：
- 路径：`C:/ai_work/your-repo/mr-auto-review/mr-<iid>/mr-<iid>-result.json`（UTF-8 无 BOM）
- **不要再手写 `mr-<iid>-review.md` / `coverage.json` / `comments.json`，也不要手动依次调用 `gitlab_comment.py` / `gitlab_approve.py` / `dingtalk_notify.py` / `finalize_review_record.py`！** runner 将在模型退出后 2 秒内统一调用 `deliver_review_result.py` 确定性执行：
  1. 根据 `discussion_verdicts` 自动关闭已核验通过的本系统讨论，或在原讨论线程追加代码追问；
  2. 对剩余有效 `critical / high / medium` 风险做跨提交防重后发代码行评论；
  3. 自动生成规范报告与覆盖矩阵；
  4. **无严重/高/中风险且无仍未修复追问时，自动校验 GitLab 零未解决讨论并直接点击审核通过**（若尚有同事/其他 AI 的未解决讨论，则自动标记待解决，待作者清零后由巡检秒批）；
  5. 有严重/高/中风险时自动发去重钉钉通知，并原子更新 `reviewed_state.json`。

### `mr-<iid>-result.json` 严格 Schema

```json
{
  "iid": 44021,
  "head_sha": "<完整 head_sha>",
  "summary": "一句话总结本次审查结论与历史讨论核验结果",
  "chain_check": "入口 -> Service -> Mapper/API/MQ -> 返回/落库 的真实链路说明",
  "discussion_verdicts": [
    {
      "discussion_id": "<账本中的完整 discussion_id>",
      "verdict": "accepted",
      "reason": "结合具体代码文件与行号写明作者说明/修复成立的依据",
      "reply_body": ""
    },
    {
      "discussion_id": "<若某条作者回复后代码仍有明确漏洞>",
      "verdict": "still_broken",
      "reason": "代码核验仍有漏洞的简述",
      "reply_body": "精确指出当前文件行号仍存在的触发条件、错误结果与修复方向（将在原讨论线程回复）"
    }
  ],
  "findings": [
    {
      "file": "<quick-context 中 changed_files[].path>",
      "line": 123,
      "level": "critical | high | medium",
      "title": "简明准确的问题标题（禁止与 discussion_verdicts 重复）",
      "issue_key": "ClassName.methodName:condition:errorResult",
      "current_logic": "当前代码实际执行的逻辑",
      "trigger_condition": "能稳定触发该问题的输入、状态或调用顺序",
      "incorrect_result": "触发后的实际错误结果或业务影响",
      "suggestion": "具体可执行的修复建议",
      "evidence_strength": "static"
    }
  ],
  "low_risk_notes": ["可选的低风险建议，不发评论也不拦截自动通过"],
  "unverified_limits": ["如：未跑编译与运行态单测"]
}
```

- 无严重/高/中风险新发现时，`findings` 必须写 `[]`（不要把 `low` 放进 `findings`）。
- 每条 `findings[].line` 必须取自 `quick-context.json` 中对应文件的 `commentable_lines`（新增/修改行）。
- 禁止自动 merge、push 或修改任何业务仓库文件。
