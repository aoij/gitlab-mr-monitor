<##
.SYNOPSIS
Runs the GitLab MR review workflow without the Desktop heartbeat transport.

.DESCRIPTION
The Desktop heartbeat currently cannot resume function-call output through the
configured CCH HTTP Responses endpoint. This runner invokes the same configured
Codex CLI directly, preserving the existing prompt, review state, and reports.
##>

param(
    # 面板手动审核时传入逗号分隔的 IID；此时跳过预筛直接进模型。
    # 自动任务不传时先用纯脚本调 GitLab 接口预筛，无候选立即结束、不启动模型。
    [string]$SelectedIids = '',
    # 面板手动审核传入：等待当前自动轮次结束后优先取得 runner 互斥体。
    [switch]$ManualPriority,
    # 仅用于验证硬超时兜底：把硬预算临时压缩到指定分钟数（0 表示用默认值）。
    # 生产计划任务不传该参数，始终走 14 分钟硬预算。
    [int]$HardTimeoutMinutesOverride = 0
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Keep all runner artifacts beside the existing automation configuration.
$automationRoot = Split-Path -Parent $PSCommandPath
$promptPath = Join-Path $automationRoot 'review-prompt.md'
$settingsPath = Join-Path $automationRoot 'review-settings.json'
$runStatusPath = Join-Path $automationRoot 'run-status.json'
$logDirectory = Join-Path $automationRoot 'cli-runs'
$lastMessagePath = Join-Path $automationRoot 'cli-last-message.md'

# The review helper is intentionally outside a Git worktree, so Codex must skip
# its normal repository preflight and let the helper select MR worktrees itself.
# 模型清单来源：与监控面板保持一致，都按当前 Codex 配置读取。
$codexHome = Join-Path $env:USERPROFILE '.codex'
# 推理档位的固定顺序，仅用于规范化校验结果。
$effortOrder = @('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
# 所有模型都可用的基础推理档位；目录声明的额外档位（max/ultra）按声明追加。
$baselineEfforts = @('low', 'medium', 'high', 'xhigh')

$reviewRoot = 'C:\ai_work\your-repo\mr-auto-review'
$reviewedStatePath = Join-Path $reviewRoot 'reviewed_state.json'
# 本轮「交付缺口」MR：报告显示存在严重/高/中风险、但没写出 comments.json，说明行评论可能一条都没交付。
# 由 Invoke-ReviewDeliveryFallback 逐轮累计，收尾写进 run-status.json 供面板提示。
# 只写 runner.log 的话没人会主动去翻 cli-runs，等于告警没有出口（2026-10-14 补）。
$reviewDeliveryGapIids = [System.Collections.Generic.List[int]]::new()

function Get-CarriedDeliveryGapIids {
    <#
    .SYNOPSIS
        读取上一轮 run-status.json 里的交付缺口清单，用于未重算轮次的续传。
    .DESCRIPTION
        交付缺口是「需要人工确认」的告警，必须跨轮存活：跑模型的轮次按本轮实际情况重算，
        不跑模型的轮次（非活跃时段 / 无候选 / 复查为空）和失败轮次则沿用上一轮清单，
        否则一次「无候选」轮就会把 run-status.json 整体覆盖、告警自己消失。
    #>
    param([Parameter(Mandatory)] [string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return @() }
    try {
        $previous = Get-Content -LiteralPath $Path -Raw -Encoding utf8 | ConvertFrom-Json -Depth 20
        return @(@($previous.delivery_gap_iids) | Where-Object { $null -ne $_ -and ([string]$_).Trim() -match '^\d+$' } | ForEach-Object { [int]$_ } | Select-Object -Unique)
    } catch {
        # 上一轮状态损坏时按无缺口处理，不阻断本轮巡检。
        return @()
    }
}
$filterResultPath = Join-Path $reviewRoot 'opened_mr_filter_result.json'
# 预采集产物根目录（mr_fast_context.py 的落盘位置，与审查报告目录不同）。
$mrReviewOutputRoot = 'C:\ai_work\your-repo\mr-review'
# 预采集脚本：启动模型前由 runner 先跑一次，把 diff / head 快照路径直接注入 prompt。
$mrFastContextScriptPath = 'C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\mr_fast_context.py'
# 审查基准仓（只读）：模型需要看 diff 之外的调用方 / Mapper SQL / 常量定义时，
# 只能在这个仓执行 git grep / git show。实测 MR !41324 因为预采集块没给这个路径，
# 模型在产物目录里满世界找仓库，还误用了旧 worktree 快照，白跑 8~10 次往返。
$reviewBaseRepo = 'C:\workspace\your-repo'
# 单轮端到端硬预算：从本轮开始时刻起算，超过后强制结束模型进程并落兜底报告。
# 取 14 分钟，给报告落盘、状态写入和面板刷新留出约 1 分钟，保证 15 分钟内一定有结论。
$reviewHardTimeoutMinutes = if ($HardTimeoutMinutesOverride -gt 0) { $HardTimeoutMinutesOverride } else { 10 }
# 正常回合结束后若没有报告，允许一次短时收尾；大幅缩短避免无意义卡锁。
$incompleteRecoveryTimeoutSeconds = 60
# 模型工具调用预算，写进 prompt 供模型自查；超过后必须用已有证据收尾。
# 该值按实测单次往返耗时从时间硬预算推导，不再写死 12。实测两次单轮（同模型同档位）：
#   2026-10-08 17:13 成功轮 36 次调用 / 569 秒（约 16 秒/次）
#   2026-10-08 16:21 超时轮 34 次调用 / 838 秒（约 25 秒/次）
# 往返耗时会漂且 2026-10-12 起明显变慢：成功轮 8~16 秒/次，近期普遍 26~34 秒/次（2026-10-13 实测 838 秒 / 25 次 = 33.5 秒/次）。
# 预算必须按最坏值算：取 33 秒，14 分钟硬预算推导出约 20 次调用。
$reviewRoundTripSeconds = 33
# 预留固定开销：报告落盘、行评论、钉钉通知、状态写回。
$reviewFixedOverheadSeconds = 180
$reviewToolBudget = [Math]::Max(8, [int][Math]::Floor(($reviewHardTimeoutMinutes * 60 - $reviewFixedOverheadSeconds) / $reviewRoundTripSeconds))
# 预采集单 MR 超时；正常 2~5 秒完成，卡住时不拖垮本轮 15 分钟预算。
$prefetchTimeoutSeconds = 180
# runner.log 原先无限增长（实测 39MB），且每轮把完整 CLI stdout 追加进来。
# 这里改为按大小轮转，完整 stdout 保留在独立 run-*.stdout.log 中。
$runnerLogName = 'runner.log'
$runnerLogMaxBytes = 5MB
$runnerLogKeepFiles = 5
# 单轮 CLI 日志（run-*.stdout.log / run-*.stderr.log）的保留天数。
# 比报告目录的 30 天短：这些是排查单轮问题的诊断产物，体积大且时效性强。
$cliRunLogRetentionDays = 14
# 从 CLI 输出尾部提取的失败原因上限，避免大段输出写进状态文件。
$failureSummaryMaxChars = 300
# 自动巡检的活跃时段（含起始、不含结束）。实测 00:33-09:13 连续 27 轮全部无候选，
# 夜间每轮仍要发数十次 GitLab 请求，纯属空跑；时段外直接跳过预筛。
# 面板手动发起的“立即执行 / 审核选中”不受该限制，人工随时可审。
$activeHourStart = 8
$activeHourEnd = 22
# 纯脚本预筛入口：直接调 GitLab 接口判断本轮是否存在可审查 MR，无候选时不启动 Codex。
$candidateScriptPath = Join-Path $reviewRoot 'get_pending_mr_review_candidates.py'
# 启动前实时资格复核脚本（A1）：与预筛同一判定口径，命中跳过条件即不启动模型。
$eligibilityRecheckScriptPath = Join-Path $reviewRoot 'recheck_candidate_eligibility.py'
# 预筛解释器优先用 conda 的 python，缺失时回退到 PATH，保持与监控面板刷新逻辑一致。
$pythonExePath = 'C:\ProgramData\anaconda3\python.exe'
if (-not (Test-Path -LiteralPath $pythonExePath -PathType Leaf)) {
    $pythonCommand = Get-Command 'python.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
    $pythonExePath = if ($null -ne $pythonCommand) { [string]$pythonCommand.Source } else { '' }
}
# 交付兜底用到的固定路径：模型写出 comments.json 却被硬预算强杀时，由 runner 直接补发评论，
# 不再依赖模型在收尾阶段自己调用脚本（实测 MR !41530 2026-10-13 三轮都卡在这一步）。
$gitlabCommentScriptPath = 'C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\gitlab_comment.py'
$checkReviewedHeadScriptPath = 'C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\check_reviewed_head.py'
$deliverResultScriptPath = 'C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\deliver_review_result.py'
$gitlabReviewConfigPath = 'C:\Users\your-user\.codex\skills\gitlab-mr-review\config.ini'

function Write-JsonUtf8NoBom {
    <# 原子写入 JSON，避免监控窗口读到半截状态。 #>
    param(
        [Parameter(Mandatory)] [string]$Path,
        [Parameter(Mandatory)] [object]$Value
    )

    $temporaryPath = "$Path.$PID.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        $json = $Value | ConvertTo-Json -Depth 100
        [System.IO.File]::WriteAllText($temporaryPath, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $temporaryPath -Destination $Path -Force
    } finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue
        }
    }
}

function Get-CliRunProgress {
    <#
    .SYNOPSIS
        增量解析本轮 Codex CLI 的 JSONL 输出，统计工具调用次数与最近动作。
    .DESCRIPTION
        面板要显示“第几次工具调用 / 当前在做什么”，但单轮 stdout 可达数 MB，
        每 5 秒整份重读既慢又浪费。这里按字节偏移只读新增部分，边读边累计；
        末尾未写完的半行缓存到 Pending，下轮拼回，避免把半截 JSON 当坏数据丢掉。
    .PARAMETER Path
        本轮 run-*.stdout.log 路径。
    .PARAMETER State
        跨轮次复用的累计状态（Offset / Pending / ToolCalls / ReasoningChars / LastAction）。
    #>
    param(
        [Parameter(Mandatory)] [string]$Path,
        [Parameter(Mandatory)] [hashtable]$State
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $State
    }

    $chunk = ''
    $stream = $null
    $reader = $null
    try {
        $stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        # 文件被轮转/重建时会变短，此时从头重新解析，避免偏移越界后一直读不到内容。
        if ($State.Offset -gt $stream.Length) {
            $State.Offset = 0
            $State.Pending = ''
        }
        [void]$stream.Seek([long]$State.Offset, [System.IO.SeekOrigin]::Begin)
        $reader = [System.IO.StreamReader]::new($stream, [System.Text.UTF8Encoding]::new($false))
        $chunk = $reader.ReadToEnd()
        $State.Offset = $stream.Length
    } catch {
        return $State
    } finally {
        if ($null -ne $reader) { $reader.Dispose() }
        elseif ($null -ne $stream) { $stream.Dispose() }
    }

    $buffer = [string]$State.Pending + $chunk
    if ($buffer.Length -eq 0) {
        return $State
    }
    # 安全上限：单行 JSONL 正常几十 KB，若出现异常巨行就直接丢弃未完成的尾部，
    # 避免面板进程把内存拖爆。丢失的只是一条计数，不影响状态写回。
    if ($buffer.Length -gt 4194304) {
        $State.Pending = ''
        return $State
    }
    # 安全上限：单行 JSONL 正常几十 KB，若出现异常巨行就直接丢弃未完成的尾部，
    # 避免面板进程把内存拖爆。丢失的只是一条计数，不影响状态写回。
    if ($buffer.Length -gt 4194304) {
        $State.Pending = ''
        return $State
    }
    # 安全上限：单行 JSONL 正常几十 KB，若出现异常巨行就直接丢弃未完成的尾部，
    # 避免面板进程把内存拖爆。丢失的只是一条计数，不影响状态写回。
    if ($buffer.Length -gt 4194304) {
        $State.Pending = ''
        return $State
    }
    # 安全上限：单行 JSONL 正常几十 KB，若出现异常巨行就直接丢弃未完成的尾部，
    # 避免面板进程把内存拖爆。丢失的只是一条计数，不影响状态写回。
    if ($buffer.Length -gt 4194304) {
        $State.Pending = ''
        return $State
    }
    $endsWithNewline = $buffer.EndsWith("`n")
    $lines = $buffer -split "`n"
    if ($endsWithNewline) {
        $State.Pending = ''
    } else {
        # 最后一段可能是正在写入的半行，留到下一轮再解析。
        $State.Pending = $lines[$lines.Length - 1]
        if ($lines.Length -gt 1) {
            $lines = $lines[0..($lines.Length - 2)]
        } else {
            $lines = @()
        }
    }

    foreach ($line in $lines) {
        $text = $line.Trim()
        if ($text.Length -eq 0) { continue }
        try {
            $event = $text | ConvertFrom-Json -Depth 20
        } catch {
            continue
        }
        # 捕获本轮会话 id：硬超时强杀后要用 `codex exec resume <thread_id>` 注入收尾提醒。
        # 实测：首轮带 --ephemeral 时会话不落盘、无法 resume；去掉 --ephemeral 后，被强杀的会话可以续跑。
        if ([string]$event.type -eq 'thread.started') {
            $startedThreadId = [string]$event.thread_id
            if (-not [string]::IsNullOrWhiteSpace($startedThreadId)) { $State.ThreadId = $startedThreadId }
            continue
        }
        if ([string]$event.type -ne 'item.completed') { continue }
        $item = $event.item
        if ($null -eq $item) { continue }
        $itemType = [string]$item.type
        if ($itemType -eq 'reasoning') {
            $State.ReasoningChars = [int]$State.ReasoningChars + ([string]$item.text).Length
            continue
        }
        if ($itemType -eq 'command_execution') {
            $State.ToolCalls = [int]$State.ToolCalls + 1
            $State.LastAction = ConvertTo-ReviewActionLabel -Command ([string]$item.command)
            continue
        }
        if ($itemType -eq 'agent_message') {
            # 模型的阶段性说明对用户最直观，用它覆盖“最近动作”比命令原文更可读。
            $message = ([string]$item.text).Trim()
            if ($message.Length -gt 0) {
                if ($message.Length -gt 60) { $message = $message.Substring(0, 60) + '…' }
                $State.LastAction = $message
            }
        }
    }

    return $State
}

function ConvertTo-ReviewActionLabel {
    <# 把冗长的 pwsh -Command 原文压成一句可读动作，供面板显示。 #>
    param([AllowEmptyString()] [string]$Command)

    if ([string]::IsNullOrWhiteSpace($Command)) {
        return '执行命令'
    }
    $rules = @(
        @{ Pattern = 'signal.diff|part-\d+\.diff|signal-index|signal-summary'; Label = '读取 diff' },
        @{ Pattern = 'mr_fast_context'; Label = '预采集上下文' },
        @{ Pattern = 'zentao'; Label = '读取禅道需求' },
        @{ Pattern = 'gitlab_comment|gitlab_approve'; Label = '提交 GitLab 评论' },
        @{ Pattern = 'dingtalk'; Label = '发送钉钉通知' },
        @{ Pattern = 'reviewed_state'; Label = '更新审查状态' },
        @{ Pattern = '\bgrep\b'; Label = '核对调用链' },
        @{ Pattern = '\bgit show\b'; Label = '读取历史版本' },
        @{ Pattern = 'mr-\d+-review|review\.md|report\.md'; Label = '写审查报告' },
        @{ Pattern = '\\head\\'; Label = '读取源码快照' },
        @{ Pattern = 'full\.diff'; Label = '回读完整 diff' },
        @{ Pattern = '\brg\b'; Label = '检索代码' },
        @{ Pattern = '\bGet-Content\b'; Label = '读取文件' }
    )
    foreach ($rule in $rules) {
        if ($Command -match $rule.Pattern) {
            return [string]$rule.Label
        }
    }
    return '执行命令'
}

function Invoke-RunnerLogRotation {
    <#
    .SYNOPSIS
        按大小轮转 runner.log，避免单个日志文件无限增长。
    .DESCRIPTION
        原实现只按 30 天清理 cli-runs 目录，而 runner.log 每轮都被写入、
        最后修改时间永远新鲜，因此永远不会被删除（实测已达 39MB）。
        这里在每轮开始时检查大小，超过阈值就重命名为带时间戳的历史文件，
        并只保留最近若干个历史文件。
    #>
    param(
        [Parameter(Mandatory)] [string]$LogPath,
        [Parameter(Mandatory)] [int]$MaxBytes,
        [Parameter(Mandatory)] [int]$KeepFiles
    )

    if (-not (Test-Path -LiteralPath $LogPath -PathType Leaf)) {
        return
    }
    $item = Get-Item -LiteralPath $LogPath
    if ($item.Length -lt $MaxBytes) {
        return
    }

    $directory = Split-Path -Parent $LogPath
    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($LogPath)
    $stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
    $rotatedPath = Join-Path $directory "$baseName.$stamp.log"
    try {
        Move-Item -LiteralPath $LogPath -Destination $rotatedPath -Force
    } catch {
        # 轮转失败不能阻断本轮巡检，继续沿用原日志文件追加即可。
        return
    }

    # 只保留最近 N 个历史文件，更早的直接删除。
    Get-ChildItem -LiteralPath $directory -File -Filter "$baseName.*.log" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip $KeepFiles |
        Remove-Item -Force -ErrorAction SilentlyContinue
}

function Get-CodexFailureSummary {
    <#
    .SYNOPSIS
        从 CLI 输出文件中提取可直接展示的失败原因。
    .DESCRIPTION
        CLI 失败时 run-status.json 只记录“退出码 1”，真实原因（上游 503、参数无效、
        模型不存在等）埋在 stdout/stderr 里，面板看不到、必须手工翻日志。
        这里扫描输出尾部，优先取 turn.failed / error 事件里的 message 字段。
    .PARAMETER Paths
        候选输出文件路径，按优先级排列。
    .PARAMETER MaxChars
        摘要最大长度，超出时截断，避免大段输出写进状态文件。
    #>
    param(
        [Parameter(Mandatory)] [string[]]$Paths,
        [int]$MaxChars = 300
    )

    foreach ($path in $Paths) {
        if ([string]::IsNullOrWhiteSpace($path) -or -not (Test-Path -LiteralPath $path -PathType Leaf)) {
            continue
        }
        # 只读文件尾部：CLI 输出可达数 MB，失败原因总在最后几条事件里。
        $tail = @(Get-Content -LiteralPath $path -Tail 40 -ErrorAction SilentlyContinue)
        if ($tail.Count -eq 0) {
            continue
        }
        for ($index = $tail.Count - 1; $index -ge 0; $index--) {
            $line = [string]$tail[$index]
            if ($line -notmatch 'turn\.failed' -and $line -notmatch '"error"') {
                continue
            }
            $message = ''
            try {
                $payload = $line | ConvertFrom-Json -Depth 20 -ErrorAction Stop
                if ($null -ne $payload.error) {
                    $message = [string]$payload.error.message
                }
                if ([string]::IsNullOrWhiteSpace($message) -and $null -ne $payload.item) {
                    $message = [string]$payload.item.message
                }
            } catch {
                $message = ''
            }
            if ([string]::IsNullOrWhiteSpace($message)) {
                # 非 JSON 行（例如 stderr 的 Rust 错误行）直接截断使用。
                $message = $line
            }
            $message = ($message -replace '\s+', ' ').Trim()
            if ([string]::IsNullOrWhiteSpace($message)) {
                continue
            }
            # CLI 会把配置告警也输出成 error 事件（例如“Codex is ignoring 7 unrecognized
            # configuration settings”）。这类内容不含失败语义，但倒序扫描时会先命中它，
            # 把真正的失败原因顶掉，面板就会显示成“审查失败：配置项被忽略”。
            if ($message -match 'unrecognized configuration settings' -or $message -match 'is ignored\.') {
                continue
            }
            if ($message.Length -gt $MaxChars) {
                $message = $message.Substring(0, $MaxChars) + '...'
            }
            return $message
        }
    }
    return ''
}

function Test-ReviewAttemptMatch {
    param([AllowNull()] [object]$Attempt, [int]$Iid, [string]$VersionKey, [string]$HeadSha)

    if ([int](Get-PrefetchField -Item $Attempt -Name 'iid') -ne $Iid) { return $false }
    $project = [string](Get-PrefetchField -Item $Attempt -Name 'project')
    if ($project -and $project -ne 'group/your-repo') { return $false }

    $attemptKey = [string](Get-PrefetchField -Item $Attempt -Name 'review_version_key')
    if (-not $attemptKey) {
        $identity = Get-PrefetchField -Item $Attempt -Name 'review_identity'
        $attemptKey = [string](Get-PrefetchField -Item $identity -Name 'version_key')
    }
    if ($VersionKey) { return $attemptKey -eq $VersionKey }
    # 没有版本键时只匹配同 HEAD 的旧记录，不覆盖完整版本的退避记录。
    return (-not $attemptKey -and [string](Get-PrefetchField -Item $Attempt -Name 'head_sha') -eq $HeadSha)
}

function Update-ReviewAttemptState {
    <#
    .SYNOPSIS
        记录本轮审查失败的 MR，供下一轮预筛做重试退避。
    .DESCRIPTION
        原先审查失败不写任何状态，reviewed_state.json 里没有该 MR，
        下一轮预筛仍把它当新候选，于是每 10 分钟重复拉 diff、重复启动模型空跑
        （实测 MR 41019 被连续捞起 5 次，其中一轮空跑 32 分钟）。
        这里按完整审查版本累计失败次数与最后失败时间，旧记录只按同 MR、同 HEAD 匹配，写入
        reviewed_state.json 的 attempts 数组；预筛据此在连续失败达到上限后冷却。
        审查成功时不写 attempts（由 CLI 侧写 records），因此不影响正常去重。
    .PARAMETER Iids
        本轮未成功审查的 MR IID。
    .PARAMETER RunId
        本轮运行标识。
    .PARAMETER ErrorSummary
        失败原因摘要。
    .PARAMETER ErrorKind
        失败类型。默认 "review"（真实的审查失败，参与退避累计）；
        传 "runner_timeout" 表示“本轮被计划任务执行上限强杀”，
        属于 runner 自身资源限制而非 MR 有问题，不参与退避累计。
    #>
    param(
        # AllowEmptyCollection 必需：调用方可能传入空 IID 列表（例如本轮没有候选、或
        # CLI 已成功但没有产出新记录）。不加这个属性时 PowerShell 会抛
        # “Cannot bind argument to parameter 'Iids' because it is an empty array.”，
        # 导致 CLI 明明成功、runner 却在收尾阶段失败并写入 failed 状态。
        [Parameter(Mandatory)] [AllowEmptyCollection()] [int[]]$Iids,
        [Parameter(Mandatory)] [string]$RunId,
        [string]$ErrorSummary = '',
        [ValidateSet('review', 'runner_timeout')] [string]$ErrorKind = 'review'
    )

    $effectiveIids = @($Iids | Where-Object { $_ -gt 0 } | Select-Object -Unique)
    if ($effectiveIids.Count -eq 0) {
        return
    }

    $state = [ordered]@{ records = @(); attempts = @() }
    if (Test-Path -LiteralPath $reviewedStatePath -PathType Leaf) {
        try {
            $loaded = Get-Content -LiteralPath $reviewedStatePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
            if ($null -ne $loaded) {
                $loadedRecords = Get-PrefetchField -Item $loaded -Name 'records'
                $loadedAttempts = Get-PrefetchField -Item $loaded -Name 'attempts'
                if ($null -ne $loadedRecords) { $state.records = @($loadedRecords) }
                if ($null -ne $loadedAttempts) { $state.attempts = @($loadedAttempts) }
                # last_run 等预筛写入的字段必须原样保留，否则面板与记忆会丢失本轮巡检摘要。
                foreach ($extra in $loaded.PSObject.Properties) {
                    if ($extra.Name -in @('records', 'attempts')) { continue }
                    if ($state.Contains($extra.Name)) { continue }
                    $state[$extra.Name] = $extra.Value
                }
            }
        } catch {
            # 状态文件损坏时不阻断本轮：以空 attempts 继续累计，避免把失败记录丢掉。
        }
    }

    $nowText = (Get-Date).ToString('o')
    $headShaByIid = @{}
    $reviewIdentityByIid = @{}
    if (Test-Path -LiteralPath $filterResultPath -PathType Leaf) {
        try {
            $filterResult = Get-Content -LiteralPath $filterResultPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
            foreach ($mr in @($filterResult.mrs)) {
                if ($null -ne $mr.iid) {
                    $headShaByIid[[string][int]$mr.iid] = [string](Get-PrefetchField -Item $mr -Name 'head_sha')
                    $reviewIdentityByIid[[string][int]$mr.iid] = Get-PrefetchField -Item $mr -Name 'review_identity'
                }
            }
        } catch {
            # head_sha 取不到时用空串记录，与预筛判重键保持一致，不阻断失败累计。
        }
    }

    foreach ($iid in $effectiveIids) {
        $iidKey = [string]$iid
        $headSha = if ($headShaByIid.ContainsKey($iidKey)) { $headShaByIid[$iidKey] } else { '' }
        $reviewIdentity = if ($reviewIdentityByIid.ContainsKey($iidKey)) { $reviewIdentityByIid[$iidKey] } else { $null }
        $reviewVersionKey = [string](Get-PrefetchField -Item $reviewIdentity -Name 'version_key')

        $failCount = 1
        $timeoutCount = 0
        $existing = @($state.attempts | Where-Object {
            Test-ReviewAttemptMatch -Attempt $_ -Iid $iid -VersionKey $reviewVersionKey -HeadSha $headSha
            } | Select-Object -First 1)
        if ($existing.Count -gt 0) {
            try { $failCount = [int]$existing[0].fail_count + 1 } catch { $failCount = 1 }
            # timeout_count 是本轮新增字段：老记录没有该字段，但它既然标着 runner_timeout，
            # 就说明至少已超时过一次。播种为 1，避免同一条记录再从 0 重新累计、多烧一轮。
            $existingTimeoutCount = 0
            $hasTimeoutField = $false
            try {
                if ($null -ne $existing[0].timeout_count) {
                    $existingTimeoutCount = [int]$existing[0].timeout_count
                    $hasTimeoutField = $true
                }
            } catch { $hasTimeoutField = $false }
            if (-not $hasTimeoutField) {
                $existingKind = ''
                try { $existingKind = [string]$existing[0].error_kind } catch { $existingKind = '' }
                if ($existingKind -eq 'runner_timeout') { $existingTimeoutCount = 1 }
            }
            $timeoutCount = $existingTimeoutCount
        }
        # runner 超时是自身资源限制（计划任务执行上限强杀），不是 MR 审查失败，
        # 因此不累加真实失败计数：否则“真实失败 2 次 + 超时 1 次”会凑到上限，把 MR 误伤进冷却。
        # 但必须单独累计 timeout_count：实测 MR !41460 因超时不计数被每 10 分钟重捞 15 次、
        # 每轮烧满 14 分钟硬预算却始终拿不到结论。预筛用 timeout_count 走独立的短冷却，
        # 既止损（不再每 10 分钟重捞）又不永久放弃（冷却结束自动重试）。
        if ($ErrorKind -eq 'runner_timeout') {
            $failCount = if ($existing.Count -gt 0) {
                try { [int]$existing[0].fail_count } catch { 0 }
            } else {
                0
            }
            $timeoutCount = $timeoutCount + 1
        }

        $state.attempts = @($state.attempts | Where-Object {
            -not (Test-ReviewAttemptMatch -Attempt $_ -Iid $iid -VersionKey $reviewVersionKey -HeadSha $headSha)
            })
        $state.attempts += [ordered]@{
            project = 'group/your-repo'
            iid = $iid
            head_sha = $headSha
            base_sha = [string](Get-PrefetchField -Item $reviewIdentity -Name 'base_sha')
            start_sha = [string](Get-PrefetchField -Item $reviewIdentity -Name 'start_sha')
            review_identity = $reviewIdentity
            review_version_key = $reviewVersionKey
            fail_count = $failCount
            # runner 超时专用计数；预筛据此走独立的短冷却（不占用 fail_count 的 6 小时冷却）。
            timeout_count = $timeoutCount
            last_fail_at = $nowText
            run_id = $RunId
            error = $ErrorSummary
            # 预筛按该字段区分“真实审查失败”和“runner 超时”，两者用不同冷却口径。
            error_kind = $ErrorKind
        }
    }

    $temporaryPath = "$reviewedStatePath.$PID.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        $json = $state | ConvertTo-Json -Depth 100
        [System.IO.File]::WriteAllText($temporaryPath, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $temporaryPath -Destination $reviewedStatePath -Force
    } finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue
        }
    }
}

function Clear-ReviewAttemptState {
    <#
    .SYNOPSIS
        清除已成功审查 MR 的失败计数。
    .DESCRIPTION
        失败计数按完整审查版本累计，用于重试退避。若审查成功后不清理，
        同一版本后续一旦失败会从旧计数继续累加，可能在首次失败时就误判为
        “达到退避上限”而被跳过。因此本轮成功落盘的 MR 必须在同轮清掉计数。
    .PARAMETER Iids
        本轮成功写入 reviewed_state.json 的 MR IID。
    #>
    # AllowEmptyCollection 必需：CLI 成功但没有新增审查记录时 $reviewedIids 为空，
    # 不加该属性会让本轮在收尾阶段抛绑定异常（实测 2026-09-23 10:13 轮即为此原因）。
    param([Parameter(Mandatory)] [AllowEmptyCollection()] [int[]]$Iids)

    $effectiveIids = @($Iids | Where-Object { $_ -gt 0 } | Select-Object -Unique)
    if ($effectiveIids.Count -eq 0) {
        return
    }
    if (-not (Test-Path -LiteralPath $reviewedStatePath -PathType Leaf)) {
        return
    }

    $currentMrByIid = @{}
    if (Test-Path -LiteralPath $filterResultPath -PathType Leaf) {
        try {
            $filterResultForClear = Get-Content -LiteralPath $filterResultPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
            foreach ($mr in @($filterResultForClear.mrs)) {
                if ($null -ne $mr.iid) {
                    $currentMrByIid[[string][int]$mr.iid] = $mr
                }
            }
        } catch {
            $currentMrByIid = @{}
        }
    }

    try {
        $state = Get-Content -LiteralPath $reviewedStatePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
    } catch {
        return
    }
    $attempts = Get-PrefetchField -Item $state -Name 'attempts'
    if ($null -eq $attempts) {
        return
    }

    $remaining = @($attempts | Where-Object {
        $attemptIid = [int](Get-PrefetchField -Item $_ -Name 'iid')
        if ($attemptIid -notin $effectiveIids) {
            return $true
        }
        $currentMr = $currentMrByIid[[string]$attemptIid]
        $currentIdentity = Get-PrefetchField -Item $currentMr -Name 'review_identity'
        $currentKey = [string](Get-PrefetchField -Item $currentIdentity -Name 'version_key')
        $currentHead = [string](Get-PrefetchField -Item $currentMr -Name 'head_sha')
        if (-not ($currentKey -or $currentHead)) { return $true }
        return -not (Test-ReviewAttemptMatch -Attempt $_ -Iid $attemptIid -VersionKey $currentKey -HeadSha $currentHead)
    })
    if ($remaining.Count -eq @($attempts).Count) {
        return
    }
    $state.attempts = $remaining

    $temporaryPath = "$reviewedStatePath.$PID.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        $json = $state | ConvertTo-Json -Depth 100
        [System.IO.File]::WriteAllText($temporaryPath, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $temporaryPath -Destination $reviewedStatePath -Force
    } finally {
        if (Test-Path -LiteralPath $temporaryPath) {
            Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue
        }
    }
}

function Test-ActiveReviewHour {
    <#
    .SYNOPSIS
        判断当前是否处于自动巡检的活跃时段。
    .DESCRIPTION
        夜间（默认 22:00-08:00）几乎没有新 MR，但每 10 分钟一轮的巡检仍会发起
        数十次 GitLab 请求（实测 00:33-09:13 连续 27 轮全部无候选）。
        时段外跳过预筛，白天恢复；该限制只作用于自动轮次，面板手动审核不受影响。
    .PARAMETER Hour
        待判断的小时数，便于测试注入；省略时取当前小时。
    #>
    param([int]$Hour = -1)

    if ($Hour -lt 0) {
        $Hour = (Get-Date).Hour
    }
    return $Hour -ge $activeHourStart -and $Hour -lt $activeHourEnd
}

function Get-StaleReviewRun {
    # 拿到互斥锁后再读同一份状态，用于补记中断和清理残留会话。
    param([Parameter(Mandatory)] [string]$RunStatusPath)

    if (-not (Test-Path -LiteralPath $RunStatusPath -PathType Leaf)) { return $null }
    try {
        $status = Get-Content -LiteralPath $RunStatusPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 20
    } catch {
        return $null
    }
    if ((Get-PrefetchField -Item $status -Name 'status') -ne 'running') { return $null }

    $runnerId = Get-PrefetchField -Item $status -Name 'runner_process_id'
    $ownerId = $runnerId ?? (Get-PrefetchField -Item $status -Name 'process_id')
    $processId = 0
    if (-not [int]::TryParse([string]$ownerId, [ref]$processId) -or $processId -le 0) { return $null }
    $owner = Get-Process -Id $processId -ErrorAction SilentlyContinue
    if ($null -ne $owner) {
        $startTicks = Get-PrefetchField -Item $status -Name 'runner_process_start_utc_ticks'
        if ($null -eq $runnerId -or $null -eq $startTicks) { return $null }
        try {
            if ($owner.StartTime.ToUniversalTime().Ticks -eq $startTicks) { return $null }
        } catch {
            if ($null -ne (Get-Process -Id $processId -ErrorAction SilentlyContinue)) { return $null }
        }
    }
    return $status
}

function Get-ModelCatalog {





    <#
    .SYNOPSIS
        读取当前 Codex 生效的模型目录与默认模型。
    .DESCRIPTION
        模型清单以 config.toml 的 model / model_catalog_json 为唯一来源，避免切换供应商后
        自动审查仍使用已不可用的旧模型（CLI 会报 unknown provider 并退出码 1）。
        配置文件缺失或解析失败时返回 $null，由调用方回退到内置清单。
    #>
    $configPath = Join-Path $codexHome 'config.toml'
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        return $null
    }
    try {
        $configText = Get-Content -LiteralPath $configPath -Raw -Encoding utf8
        # 只匹配行首的顶层键，避免误命中 model_provider / model_reasoning_effort 等键。
        $defaultModel = [string][regex]::Match($configText, '(?m)^\s*model\s*=\s*["'']([^"'']+)["'']').Groups[1].Value
        $defaultEffort = [string][regex]::Match($configText, '(?m)^\s*model_reasoning_effort\s*=\s*["'']([^"'']+)["'']').Groups[1].Value
        $catalogName = [string][regex]::Match($configText, '(?m)^\s*model_catalog_json\s*=\s*["'']([^"'']+)["'']').Groups[1].Value

        $models = [ordered]@{}
        $serviceTiers = [ordered]@{}
        if (-not [string]::IsNullOrWhiteSpace($catalogName)) {
            # Codex 可能写相对文件名，也可能写绝对路径；绝对路径不能再拼 Codex Home。
            $catalogPath = if ([System.IO.Path]::IsPathRooted($catalogName)) { $catalogName } else { Join-Path $codexHome $catalogName }
            if (Test-Path -LiteralPath $catalogPath -PathType Leaf) {
                $catalog = Get-Content -LiteralPath $catalogPath -Raw -Encoding utf8 | ConvertFrom-Json
                foreach ($item in @($catalog.models)) {
                    $slug = [string]$item.slug
                    if ([string]::IsNullOrWhiteSpace($slug)) {
                        continue
                    }
                    $levels = @(
                        @($item.supported_reasoning_levels) |
                            ForEach-Object { [string]$_.effort } |
                            Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
                    )
                    $models[$slug] = $levels
                    # 目录里声明的 service tier（如 priority/ultrafast）只有部分模型支持。
                    # config.toml 的全局 service_tier 会被应用到所有模型，遇到不支持的模型时
                    # CLI 每轮都会打印一条告警并忽略该档位，因此这里记录声明值供调用方判断。
                    $tiers = @(
                        @($item.service_tiers) |
                            ForEach-Object { [string]$_.id } |
                            Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
                    )
                    $serviceTiers[$slug] = $tiers
                }
            }
        }

        if ($models.Count -eq 0) {
            return $null
        }
        return [pscustomobject]@{
            models = $models
            service_tiers = $serviceTiers
            default_model = $defaultModel
            default_effort = $defaultEffort
        }
    } catch {
        return $null
    }
}

function Get-SupportedEffortsByModel {
    <#
    .SYNOPSIS
        返回可用模型及其推理档位，供设置校验使用。
    .DESCRIPTION
        优先使用本机生效的模型目录，并把 config.toml 中已配置的推理档位视为可用，
        避免目录声明不全时导致当前设置被误判为非法。目录不可用时回退到当前 Codex 模型。
    #>
    # 目录不可用时只保留当前 Codex 模型，避免校验逻辑继续接受历史硬编码模型。
    $runtime = Get-CodexRuntimeInfo
    $fallbackModels = [ordered]@{}
    if (-not [string]::IsNullOrWhiteSpace($runtime.model)) {
        $runtimeLevels = @($baselineEfforts)
        if (-not [string]::IsNullOrWhiteSpace($runtime.effort)) {
            $runtimeLevels = @($runtimeLevels + $runtime.effort | Select-Object -Unique)
        }
        $orderedRuntimeLevels = @($effortOrder | Where-Object { $_ -in $runtimeLevels })
        if ($orderedRuntimeLevels.Count -eq 0) {
            $orderedRuntimeLevels = @($runtimeLevels)
        }
        $fallbackModels[$runtime.model] = $orderedRuntimeLevels
    }

    $catalog = Get-ModelCatalog
    if ($null -eq $catalog) {
        return $fallbackModels
    }

    $effortsByModel = [ordered]@{}
    foreach ($slug in $catalog.models.Keys) {
        # 目录只声明部分档位（实测同一模型仍接受 xhigh/low），因此与标准档位取并集，
        # 避免当前设置被误判为非法；max/ultra 仍只在目录声明时才出现。
        $levels = @(@($catalog.models[$slug]) + $baselineEfforts | Select-Object -Unique)
        if ($slug -eq $catalog.default_model -and -not [string]::IsNullOrWhiteSpace($catalog.default_effort)) {
            $levels = @($levels + $catalog.default_effort | Select-Object -Unique)
        }
        # 按固定档位顺序输出，避免目录里的声明顺序影响校验结果展示。
        $orderedLevels = @($effortOrder | Where-Object { $_ -in $levels })
        if ($orderedLevels.Count -eq 0) {
            $orderedLevels = @($levels)
        }
        $effortsByModel[$slug] = $orderedLevels
    }
    return $effortsByModel
}

function Resolve-AdaptiveReasoningEffort {
    <#
    .SYNOPSIS
        按 MR 变更体量与复核类型，对超重推理档位（max/xhigh/ultra）做自适应降档到 high，压缩耗时与超时率。
    .DESCRIPTION
        - 仅在配置为 max / xhigh / ultra 且目标模型支持 high 时触发，绝不降低 high/medium/low；
        - 小体量变更（所有 MR 有效文件 <= 5 且增删总行 <= 350）或增量修复/作者回复复核（有前序已审基线或复核标记，且有效文件 <= 6、增删总行 <= 1500）降为 high；
        - 首次大变更或存在 diff 缺失/高体量改动时保持原档位不动。
    #>
    param(
        [Parameter(Mandatory)] [string]$ConfiguredEffort,
        [Parameter(Mandatory)] [string]$Model,
        [Parameter(Mandatory)] $Prefetch,
        $SupportedEffortsByModel = $null
    )
    $effortLower = $ConfiguredEffort.Trim().ToLowerInvariant()
    $result = [ordered]@{
        effort = $ConfiguredEffort
        adjusted = $false
        reason = ''
        total_files = 0
        total_lines = 0
    }
    if ($effortLower -notin @('max', 'xhigh', 'ultra')) {
        return $result
    }
    if ($null -ne $SupportedEffortsByModel -and -not [string]::IsNullOrWhiteSpace($Model)) {
        $supported = $null
        if ($SupportedEffortsByModel -is [System.Collections.IDictionary] -and $SupportedEffortsByModel.Contains($Model)) {
            $supported = @($SupportedEffortsByModel[$Model])
        }
        if ($null -ne $supported -and $supported.Count -gt 0 -and ('high' -notin $supported)) {
            return $result
        }
    }
    if ($null -eq $Prefetch) { return $result }
    $items = @()
    if ($Prefetch -is [System.Collections.IDictionary]) {
        foreach ($k in $Prefetch.Keys) { $items += $Prefetch[$k] }
    } else {
        $items = @($Prefetch)
    }
    if ($items.Count -eq 0) { return $result }

    $totalFiles = 0
    $totalLines = 0
    $allIncrementalOrRecheck = $true
    foreach ($it in $items) {
        if (-not [bool](Get-PrefetchField -Item $it -Name 'prefetch_ok')) {
            return $result
        }
        $unavail = @(Get-PrefetchField -Item $it -Name 'diff_unavailable_files')
        if ($unavail.Count -gt 0) {
            return $result
        }
        $filesCount = [int](Get-PrefetchField -Item $it -Name 'files')
        $addedCount = [int](Get-PrefetchField -Item $it -Name 'added')
        $removedCount = [int](Get-PrefetchField -Item $it -Name 'removed')
        $totalFiles += $filesCount
        $totalLines += ($addedCount + $removedCount)
        $isRecheck = [bool](Get-PrefetchField -Item $it -Name 'author_reply_followup') -or
            [bool](Get-PrefetchField -Item $it -Name 'followup_after_comments_resolved') -or
            [bool](Get-PrefetchField -Item $it -Name 'recheck_after_discussions_resolved') -or
            (-not [string]::IsNullOrWhiteSpace([string](Get-PrefetchField -Item $it -Name 'master_sync_prev_head')))
        if (-not $isRecheck) {
            $allIncrementalOrRecheck = $false
        }
    }
    $result.total_files = $totalFiles
    $result.total_lines = $totalLines

    if ($totalFiles -le 5 -and $totalLines -le 350) {
        $result.effort = 'high'
        $result.adjusted = $true
        $result.reason = "小体量 MR（$totalFiles 文件 / $totalLines 行）"
    } elseif ($allIncrementalOrRecheck -and $totalFiles -le 6 -and $totalLines -le 1500) {
        $result.effort = 'high'
        $result.adjusted = $true
        $result.reason = "增量修复/复核 MR（$totalFiles 文件 / $totalLines 行）"
    }
    return $result
}

function Get-ServiceTierOverrideArgs {
    <#
    .SYNOPSIS
        按模型是否声明 service tier，决定是否覆盖 config.toml 的全局 service_tier。
    .DESCRIPTION
        config.toml 里的 service_tier（例如 "fast"）会应用到所有模型，但模型目录中只有部分
        模型声明了对应档位（如 gpt-5.6-sol 声明 priority，deepseek 系列声明为空）。遇到未声明的
        模型时 CLI 每轮都会打印 “Configured service tier ... is not advertised as supported”
        告警并忽略该档位，属于纯噪音。这里在模型未声明该档位时显式覆盖为 "default"，
        仅作用于本自动化的 CLI 子进程，不修改用户全局配置。
        目录读取失败时返回空数组，保持原有行为，不冒险改变用户配置。
    .PARAMETER Model
        本轮实际生效的模型名（跟随模式下取自 config.toml 的 model）。
    .RETURN
        需要覆盖时返回 @('-c', 'service_tier="default"')，否则返回空数组。
    #>
    param([Parameter(Mandatory)] [AllowEmptyString()] [string]$Model)

    if ([string]::IsNullOrWhiteSpace($Model)) {
        return @()
    }
    $catalog = Get-ModelCatalog
    if ($null -eq $catalog) {
        return @()
    }
    $tierMap = $catalog.PSObject.Properties['service_tiers']
    if ($null -eq $tierMap) {
        return @()
    }
    $tiers = $tierMap.Value
    if ($null -eq $tiers -or -not $tiers.Contains($Model)) {
        # 模型不在目录中时无法判断支持情况，保持 CLI 默认行为。
        return @()
    }
    $declared = @($tiers[$Model])
    if ($declared.Count -gt 0) {
        return @()
    }
    return @('-c', 'service_tier="default"')
}
function Get-CodexRuntimeInfo {
    <#
    .SYNOPSIS
        读取当前 Codex 生效的模型、推理档位与供应商信息。
    .DESCRIPTION
        代码审查默认跟随 Codex 应用配置：模型、推理档位、供应商全部取自同一份
        config.toml（model / model_reasoning_effort / model_provider /
        model_providers.<provider>.base_url），不再依赖面板历史快照，
        避免在 App 里切换模型或供应商后审查仍走旧配置。
        配置文件缺失或解析失败时返回空值，由调用方回退。
    #>
    $configPath = Join-Path $codexHome 'config.toml'
    $info = [ordered]@{
        model = ''
        effort = ''
        provider = ''
        base_url = ''
    }
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        return [pscustomobject]$info
    }
    try {
        $configText = Get-Content -LiteralPath $configPath -Raw -Encoding utf8
        # 只匹配行首的顶层键，避免误命中 model_provider / model_reasoning_effort 等键。
        $info.model = [string][regex]::Match($configText, '(?m)^\s*model\s*=\s*["'']([^"'']+)["'']').Groups[1].Value
        $info.effort = [string][regex]::Match($configText, '(?m)^\s*model_reasoning_effort\s*=\s*["'']([^"'']+)["'']').Groups[1].Value
        $providerName = [string][regex]::Match($configText, '(?m)^\s*model_provider\s*=\s*["'']([^"'']+)["'']').Groups[1].Value
        $info.provider = $providerName
        if (-not [string]::IsNullOrWhiteSpace($providerName)) {
            # 供应商段落形如 [model_providers.custom]，base_url 只在该段内匹配，
            # 避免误取其他供应商段落里的地址。
            $sectionPattern = '(?ms)^\s*\[model_providers\.' + [regex]::Escape($providerName) + '\]\s*(.*?)(?=^\s*\[|\z)'
            $providerSection = [regex]::Match($configText, $sectionPattern).Groups[1].Value
            $info.base_url = [string][regex]::Match($providerSection, '(?m)^\s*base_url\s*=\s*["'']([^"'']+)["'']').Groups[1].Value
        }
    } catch {
        return [pscustomobject]$info
    }
    return [pscustomobject]$info
}

function Get-DefaultReviewSettings {
    <#
    .SYNOPSIS
        生成默认审查设置。
    .DESCRIPTION
        默认“跟随 Codex 配置”：模型与推理档位直接取 config.toml 的
        model / model_reasoning_effort，供应商由 CLI 从同一份配置读取，
        保证审查与 Codex 应用当前配置完全一致；读取不到时回退到内置默认，
        避免继续使用已不可用的历史快照模型（例如 gpt-5.6-terra）。
    #>
    $runtime = Get-CodexRuntimeInfo
    $model = if ([string]::IsNullOrWhiteSpace($runtime.model)) { 'deepseek-v4.1-flash' } else { $runtime.model }
    $effort = if ([string]::IsNullOrWhiteSpace($runtime.effort)) { 'high' } else { $runtime.effort }
    return [pscustomobject]@{
        version = 1
        follow_codex_config = $true
        model = $model
        reasoning_effort = $effort
    }
}

function Get-ReviewSettings {
    <#
    .SYNOPSIS
        读取本轮审查设置。
    .DESCRIPTION
        follow_codex_config=true（默认）时模型、推理档位、供应商全部跟随当前 Codex 配置，
        直接返回按 config.toml 解析出的默认设置；显式指定具体模型时才校验并沿用面板配置。
        旧版配置文件没有该字段，按“跟随 Codex 配置”处理，避免继续沿用历史快照模型。
    #>
    $defaultSettings = Get-DefaultReviewSettings
    if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
        return $defaultSettings
    }

    try {
        $settings = Get-Content -LiteralPath $settingsPath -Raw -Encoding utf8 | ConvertFrom-Json
        # StrictMode 下访问不存在的属性会抛错，因此先探测字段是否存在。
        $followProperty = $settings.PSObject.Properties['follow_codex_config']
        $followCodexConfig = if ($null -eq $followProperty) { $true } else { [bool]$followProperty.Value }
        if ($followCodexConfig) {
            return $defaultSettings
        }
        $supportedEffortsByModel = Get-SupportedEffortsByModel
        $model = [string]$settings.model
        $reasoningEffort = [string]$settings.reasoning_effort
        if (-not $supportedEffortsByModel.Contains($model) -or $reasoningEffort -notin $supportedEffortsByModel[$model]) {
            throw '审查模型配置不受支持。'
        }
        return [pscustomobject]@{
            version = 1
            follow_codex_config = $false
            model = $model
            reasoning_effort = $reasoningEffort
        }
    } catch {
        return $defaultSettings
    }
}

function Resolve-CodexExecutable {
    <# 优先使用当前 Codex 安装目录中最新的 CLI，避免应用更新后哈希目录失效。 #>
    $binRoot = 'C:\Users\your-user\AppData\Local\OpenAI\Codex\bin'
    $candidate = Get-ChildItem -LiteralPath $binRoot -Recurse -Filter 'codex.exe' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if ($null -eq $candidate) {
        throw "Codex CLI not found under: $binRoot"
    }
    return $candidate.FullName
}

function Invoke-CandidatePrefilter {
    <#
    .SYNOPSIS
        调用纯脚本预筛，通过 GitLab 接口判断本轮是否存在可审查 MR。
    .DESCRIPTION
        预筛全程只走确定性脚本，不启动模型、不发通知；只有返回非空候选时调用方才会
        启动 Codex，避免每轮心跳都空跑一次模型。输出按 UTF-8 读取，避免 Windows
        默认代码页破坏中文 MR 标题。
    .PARAMETER PythonExe
        Python 解释器绝对路径。
    .PARAMETER ScriptPath
        候选筛选入口脚本（get_pending_mr_review_candidates.py）。
    .PARAMETER WorkingDirectory
        预筛进程的工作目录；脚本内部使用绝对路径，这里只是保持与面板刷新行为一致。
    .PARAMETER TimeoutSeconds
        单轮预筛最长执行时间；超时按失败处理，避免卡住的 GitLab 请求长期占用互斥锁。
    #>
    param(
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$ScriptPath,
        [string]$WorkingDirectory = '',
        [int]$TimeoutSeconds = 600
    )

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $PythonExe
    if (-not [string]::IsNullOrWhiteSpace($WorkingDirectory)) {
        $startInfo.WorkingDirectory = $WorkingDirectory
    }
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    foreach ($argument in @('-X', 'utf8', $ScriptPath, '--json')) {
        [void]$startInfo.ArgumentList.Add($argument)
    }
    # 预筛必须是全量扫描：清掉可能残留的手动勾选变量，避免上一轮人工范围影响本轮候选。
    [void]$startInfo.Environment.Remove('CODEX_SELECTED_MRS')

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) {
            throw "无法启动 MR 预筛进程：$PythonExe"
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            # 超时直接结束进程树，让本轮走失败分支而不是一直挂着。
            try { $process.Kill($true) } catch { }
            return [pscustomobject]@{
                ExitCode = -1
                Stdout = ''
                Stderr = "预筛超过 $TimeoutSeconds 秒未结束，已强制结束进程。"
                TimedOut = $true
                TimeoutSeconds = $TimeoutSeconds
            }
        }
        return [pscustomobject]@{
            ExitCode = $process.ExitCode
            Stdout = $stdoutTask.GetAwaiter().GetResult()
            Stderr = $stderrTask.GetAwaiter().GetResult()
            TimedOut = $false
            TimeoutSeconds = $TimeoutSeconds
        }
    } finally {
        $process.Dispose()
    }
}

function Get-CandidateIidsFromJson {
    <#
    .SYNOPSIS
        从预筛 JSON 中提取候选 MR 的 IID 列表。
    .DESCRIPTION
        候选脚本以 JSON 输出 candidate_iids，这里只做结构化读取，不解析文本日志。
        字段缺失或 JSON 非法时抛错，由调用方按失败处理，避免静默漏审。
    #>
    param([Parameter(Mandatory)] [AllowEmptyString()] [string]$JsonText)

    if ([string]::IsNullOrWhiteSpace($JsonText)) {
        throw 'MR 预筛没有返回任何内容。'
    }
    try {
        $payload = $JsonText | ConvertFrom-Json -Depth 100
    } catch {
        throw "MR 预筛输出不是合法 JSON：$($_.Exception.Message)"
    }

    # StrictMode 下访问不存在的属性会抛错，因此先探测属性是否存在。
    $property = $payload.PSObject.Properties['candidate_iids']
    if ($null -eq $property) {
        throw 'MR 预筛输出缺少 candidate_iids 字段。'
    }

    $iids = [System.Collections.Generic.List[int]]::new()
    foreach ($item in @($property.Value)) {
        $parsedIid = 0
        if ([int]::TryParse([string]$item, [ref]$parsedIid) -and $parsedIid -gt 0) {
            $iids.Add($parsedIid)
        }
    }
    return @($iids | Select-Object -Unique)
}

function Get-AutoApproveReadyIidsFromJson {
    <# 从预筛 JSON 中提取“已通过本系统审查且全部讨论已清零、可免模型直接秒批”的 MR IID 列表。 #>
    param([Parameter(Mandatory)] [AllowEmptyString()] [string]$JsonText)

    if ([string]::IsNullOrWhiteSpace($JsonText)) { return @() }
    try {
        $payload = $JsonText | ConvertFrom-Json -Depth 100
    } catch {
        return @()
    }
    $property = $payload.PSObject.Properties['auto_approve_ready_iids']
    if ($null -eq $property -or $null -eq $property.Value) { return @() }
    $iids = [System.Collections.Generic.List[int]]::new()
    foreach ($item in @($property.Value)) {
        $parsedIid = 0
        if ([int]::TryParse([string]$item, [ref]$parsedIid) -and $parsedIid -gt 0) {
            $iids.Add($parsedIid)
        }
    }
    return @($iids | Select-Object -Unique)
}

function Invoke-AutoApproveReadyMrs {
    <# 对已无中高风险且所有未解决讨论刚刚清零的 MR 执行免模型自动秒批。 #>
    param(
        [AllowEmptyCollection()] [int[]]$Iids = @(),
        [Parameter(Mandatory)] [object]$UrlIndex,
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$DeliverScriptPath,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [string]$ConfigPath = '',
        [string]$StatePath = '',
        [string]$LogPath = ''
    )

    $approvedIids = [System.Collections.Generic.List[int]]::new()
    if (@($Iids).Count -eq 0) { return @() }
    if ([string]::IsNullOrWhiteSpace($PythonExe) -or -not (Test-Path -LiteralPath $DeliverScriptPath -PathType Leaf)) {
        return @()
    }
    foreach ($iid in @($Iids)) {
        if ($iid -le 0) { continue }
        $key = [string]$iid
        $entry = if ($UrlIndex.Index.ContainsKey($key)) { $UrlIndex.Index[$key] } else { $null }
        $mrUrl = if ($null -ne $entry -and -not [string]::IsNullOrWhiteSpace([string]$entry.web_url)) {
            [string]$entry.web_url
        } else {
            ('{0}/{1}/-/merge_requests/{2}' -f $UrlIndex.BaseUrl, $UrlIndex.Project, $iid)
        }
        $mrDir = Join-Path $ReviewRoot ("mr-{0}" -f $iid)
        $args = @('-X', 'utf8', $DeliverScriptPath, '--auto-approve-only', '--mr-url', $mrUrl, '--review-dir', $mrDir)
        if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) { $args += @('--config', $ConfigPath) }
        if (-not [string]::IsNullOrWhiteSpace($StatePath)) { $args += @('--state-file', $StatePath) }
        try {
            $res = Invoke-PythonCapture -PythonExe $PythonExe -Arguments $args -TimeoutSeconds 45
            if ($res.ExitCode -eq 0) {
                $approvedIids.Add($iid)
                if ($LogPath) {
                    "[$((Get-Date).ToString('o'))] MR !$iid 全部未解决讨论已清零，免模型自动审核通过完成。" | Add-Content -LiteralPath $LogPath -Encoding utf8
                }
            } elseif ($LogPath) {
                $detail = ([string]$res.Stdout + ' ' + [string]$res.Stderr).Trim()
                if ($detail.Length -gt 240) { $detail = $detail.Substring(0, 240) }
                "[$((Get-Date).ToString('o'))] MR !$iid 免模型自动补批未生效（exit=$($res.ExitCode)）：$detail" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        } catch {
            if ($LogPath) {
                "[$((Get-Date).ToString('o'))] MR !$iid 免模型自动补批异常：$($_.Exception.Message)" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        }
    }
    return @($approvedIids.ToArray())
}

function Invoke-StructuredResultDelivery {
    <# 检测到模型产出的精简结构化结论 mr-<iid>-result.json 后，由 runner 一次性确定性完成全部交付与自动审批。 #>
    param(
        [Parameter(Mandatory)] [object]$Prefetch,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [Parameter(Mandatory)] [datetime]$StartedAt,
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$DeliverScriptPath,
        [string]$ConfigPath = '',
        [string]$StatePath = '',
        [AllowEmptyString()] [string]$ReviewModel = '',
        [string]$LogPath = ''
    )

    $deliveredIids = [System.Collections.Generic.List[int]]::new()
    if ([string]::IsNullOrWhiteSpace($PythonExe) -or -not (Test-Path -LiteralPath $DeliverScriptPath -PathType Leaf)) {
        return @()
    }
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        $iid = [int]$item.iid
        if ($iid -le 0) { continue }
        $mrDir = Join-Path $ReviewRoot ("mr-{0}" -f $iid)
        $resultPath = Join-Path $mrDir ("mr-{0}-result.json" -f $iid)
        if (-not (Test-Path -LiteralPath $resultPath -PathType Leaf)) { continue }
        $resultFile = Get-Item -LiteralPath $resultPath
        if ($resultFile.LastWriteTime -lt $StartedAt) { continue }
        $quickContextPath = [string]$item.quick_context_path
        if ([string]::IsNullOrWhiteSpace($quickContextPath) -or -not (Test-Path -LiteralPath $quickContextPath -PathType Leaf)) { continue }

        $args = @(
            '-X', 'utf8', $DeliverScriptPath,
            '--quick-context', $quickContextPath,
            '--result-file', $resultPath,
            '--review-dir', $mrDir,
            '--review-client', 'Codex'
        )
        if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) { $args += @('--config', $ConfigPath) }
        if (-not [string]::IsNullOrWhiteSpace($StatePath)) { $args += @('--state-file', $StatePath) }
        if (-not [string]::IsNullOrWhiteSpace($ReviewModel)) { $args += @('--review-model', $ReviewModel) }
        try {
            $res = Invoke-PythonCapture -PythonExe $PythonExe -Arguments $args -TimeoutSeconds 90
            if ($res.ExitCode -eq 0) {
                $deliveredIids.Add($iid)
                if ($LogPath) {
                    $summaryNote = ''
                    try {
                        $parsed = $res.Stdout | ConvertFrom-Json -Depth 20
                        $summaryNote = "outcome=$($parsed.outcome), approved=$($parsed.approved), verdicts=$($parsed.verdict_actions_count), comments_added=$($parsed.line_comments_added), skipped=$($parsed.line_comments_skipped), dingtalk=$($parsed.dingtalk_notified)"
                    } catch {
                        $summaryNote = '交付完成'
                    }
                    "[$((Get-Date).ToString('o'))] MR !$iid 结构化确定性交付完成（$summaryNote）。" | Add-Content -LiteralPath $LogPath -Encoding utf8
                }
            } elseif ($LogPath) {
                $errDetail = ([string]$res.Stdout + ' ' + [string]$res.Stderr).Trim()
                if ($errDetail.Length -gt 300) { $errDetail = $errDetail.Substring(0, 300) }
                "[$((Get-Date).ToString('o'))] MR !$iid 结构化确定性交付失败（exit=$($res.ExitCode)）：$errDetail" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        } catch {
            if ($LogPath) {
                "[$((Get-Date).ToString('o'))] MR !$iid 结构化确定性交付异常：$($_.Exception.Message)" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        }
    }
    return @($deliveredIids.ToArray())
}

function Invoke-CandidateEligibilityRecheck {
    <#
    .SYNOPSIS
        启动模型前对候选 MR 做实时资格复核，命中跳过条件的候选直接从本轮剔除。
    .DESCRIPTION
        预筛与模型启动之间存在时间差：预筛判定为候选的 MR，可能在模型启动前被审批
        通过、或被补上未解决讨论。实测 2026-10-09 14:26 轮 MR !41356 就属于该竞态，
        模型醒来后白跑 30 次工具调用 / 457 秒才判定跳过。这里用与预筛完全相同的
        判定口径（已审批 / 存在未解决可解决讨论主题）复核一次，命中即剔除。
        复核进程异常（超时 / 非零退出 / JSON 非法）时保守放行全部候选，交由模型自己
        判断，避免因临时网络抖动把本该审查的 MR 整轮丢掉。
    .PARAMETER PythonExe
        Python 解释器绝对路径。
    .PARAMETER ScriptPath
        实时资格复核脚本路径（recheck_candidate_eligibility.py）。
    .PARAMETER Iids
        待复核的候选 MR IID 列表。
    .PARAMETER WorkingDirectory
        复核进程工作目录；脚本内部使用绝对路径，这里只保持与预筛一致的调用方式。
    .PARAMETER TimeoutSeconds
        复核最长执行时间；实测 2 个 MR 约 0.7 秒，120 秒足够。
    #>
    param(
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$ScriptPath,
        # 允许空集合：调用方已做 Count 守卫，这里再兜一层，避免空数组直接抛参数绑定异常。
        [Parameter(Mandatory)] [AllowEmptyCollection()] [int[]]$Iids,
        [string]$WorkingDirectory = '',
        [int]$TimeoutSeconds = 120
    )

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $PythonExe
    if (-not [string]::IsNullOrWhiteSpace($WorkingDirectory)) {
        $startInfo.WorkingDirectory = $WorkingDirectory
    }
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    foreach ($argument in @('-X', 'utf8', $ScriptPath, '--iids', (@($Iids) -join ','))) {
        [void]$startInfo.ArgumentList.Add($argument)
    }

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) {
            throw "无法启动实时资格复核进程：$PythonExe"
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            # 超时直接结束进程树，让调用方走保守放行分支而不是一直挂着。
            try { $process.Kill($true) } catch { }
            return [pscustomobject]@{
                ExitCode = -1
                Stdout = ''
                Stderr = "实时资格复核超过 $TimeoutSeconds 秒未结束，已强制结束进程。"
                TimedOut = $true
            }
        }
        return [pscustomobject]@{
            ExitCode = $process.ExitCode
            Stdout = $stdoutTask.GetAwaiter().GetResult()
            Stderr = $stderrTask.GetAwaiter().GetResult()
            TimedOut = $false
        }
    } finally {
        $process.Dispose()
    }
}

function Write-EligibilitySkipReport {
    <#
    .SYNOPSIS
        候选 MR 在模型启动前被实时资格复核剔除时，落一份「跳过」报告。
    .DESCRIPTION
        跳过虽然不产生审查结论，但面板按 mr-<iid>/mr-<iid>-review.md 建索引；
        落一份带 `- head_sha:` / `- MR：` 两行的报告，面板能直接看到「本轮跳过 + 原因」，
        避免出现「预筛说有候选、结果什么都没产出」的空档。跳过不写 reviewed_state
        records（那不是一次审查），也不发钉钉、不 approve、不评论。
    .PARAMETER Iid
        MR IID。
    .PARAMETER Title
        MR 标题。
    .PARAMETER HeadSha
        MR 当前 head_sha。
    .PARAMETER WebUrl
        MR 链接。
    .PARAMETER Reasons
        跳过原因列表（already_approved / unresolved_discussions）。
    .PARAMETER Details
        复核明细（审批与讨论摘要），用于报告正文留证。
    .PARAMETER ReviewRoot
        报告根目录（mr-auto-review）。
    #>
    param(
        [Parameter(Mandatory)] [int]$Iid,
        [string]$Title = '',
        [string]$HeadSha = '',
        [string]$WebUrl = '',
        [string[]]$Reasons = @(),
        [object]$Details = $null,
        [Parameter(Mandatory)] [string]$ReviewRoot
    )

    $reportDirectory = Join-Path $ReviewRoot ("mr-{0}" -f $Iid)
    New-Item -ItemType Directory -Path $reportDirectory -Force | Out-Null
    $reportPath = Join-Path $reportDirectory ("mr-{0}-review.md" -f $Iid)

    $titleText = if ([string]::IsNullOrWhiteSpace($Title)) { '（标题未采集到）' } else { $Title }
    $headShaText = if ([string]::IsNullOrWhiteSpace($HeadSha)) { '未知' } else { $HeadSha }
    $reasonText = (@($Reasons) -join '、')

    $builder = [System.Text.StringBuilder]::new()
    [void]$builder.AppendLine("# MR !$Iid 自动代码审核（本轮跳过）")
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('- MR：' + $titleText)
    [void]$builder.AppendLine("- head_sha: $headShaText")
    [void]$builder.AppendLine("- MR 链接: $WebUrl")
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## outcome')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine("skipped（runner 启动前实时资格复核命中跳过条件：$reasonText；未审查、未评论、未通知、未写 reviewed_state 记录）")
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## 跳过原因（GitLab 实时接口）')
    [void]$builder.AppendLine()
    if (@($Reasons) -contains 'already_approved') {
        [void]$builder.AppendLine('- approvals 已处于审核通过状态（approved_by 非空，或 approvals_required>0 且 approvals_left=0）-> 跳过。')
    }
    if (@($Reasons) -contains 'unresolved_discussions') {
        [void]$builder.AppendLine('- 存在未解决的可解决讨论主题（resolvable=true 且 resolved=false）-> 跳过，待主题全部解决后重新审查。')
    }
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## 复核明细')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('```json')
    if ($null -ne $Details) {
        [void]$builder.AppendLine(($Details | ConvertTo-Json -Depth 8 -Compress))
    } else {
        [void]$builder.AppendLine('{}')
    }
    [void]$builder.AppendLine('```')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## next step')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('- 待审批状态变化或未解决讨论全部解决后，下一轮预筛会自动重新纳入候选并完整审查。')

    [System.IO.File]::WriteAllText($reportPath, $builder.ToString(), [System.Text.UTF8Encoding]::new($false))
    return $reportPath
}
function Get-MrUrlIndex {
    <#
    .SYNOPSIS
        从预筛产物中建立 iid -> web_url / title / head_sha 索引。
    .DESCRIPTION
        预采集需要完整的 MR URL（mr_fast_context.py 的 --mr-url 只接受 URL，不接受裸 IID）。
        这里从 opened_mr_filter_result.json 与 pending_review_candidates.json 读取，
        两者都缺该 IID 时（例如面板手动指定）按项目默认地址拼一个 URL，不阻断本轮。
    .PARAMETER FilterResultPath
        opened_mr_filter_result.json 路径。
    .PARAMETER PendingCandidatesPath
        pending_review_candidates.json 路径。
    .PARAMETER ProjectPath
        GitLab 项目路径，用于兜底拼接 URL。
    .PARAMETER GitLabUrl
        GitLab 站点地址，用于兜底拼接 URL。
    #>
    param(
        [string]$FilterResultPath = '',
        [string]$PendingCandidatesPath = '',
        [string]$ProjectPath = 'group/your-repo',
        [string]$GitLabUrl = 'https://gitlab.example.com'
    )

    $index = @{}
    foreach ($path in @($FilterResultPath, $PendingCandidatesPath)) {
        if ([string]::IsNullOrWhiteSpace($path) -or -not (Test-Path -LiteralPath $path -PathType Leaf)) {
            continue
        }
        try {
            $payload = Get-Content -LiteralPath $path -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
        } catch {
            continue
        }
        # 两个文件分别用 mrs / candidates 承载列表，字段名一致，统一处理。
        foreach ($collectionName in @('mrs', 'candidates')) {
            $property = $payload.PSObject.Properties[$collectionName]
            if ($null -eq $property) { continue }
            foreach ($mr in @($property.Value)) {
                if ($null -eq $mr -or $null -eq $mr.iid) { continue }
                $iidKey = [string][int]$mr.iid
                $entry = if ($index.ContainsKey($iidKey)) { $index[$iidKey] } else { [ordered]@{ iid = [int]$mr.iid; web_url = ''; title = ''; head_sha = '' } }
                if (-not [string]::IsNullOrWhiteSpace([string]$mr.web_url)) { $entry.web_url = [string]$mr.web_url }
                if (-not [string]::IsNullOrWhiteSpace([string]$mr.title)) { $entry.title = [string]$mr.title }
                if (-not [string]::IsNullOrWhiteSpace([string]$mr.head_sha)) { $entry.head_sha = [string]$mr.head_sha }
                $index[$iidKey] = $entry
            }
        }
    }

    # 兜底：两个产物都没有该 IID 时按项目默认地址拼 URL，保证预采集仍可执行。
    $baseUrl = $GitLabUrl.TrimEnd('/')
    $project = $ProjectPath.Trim('/')
    return [pscustomobject]@{
        Index = $index
        BaseUrl = $baseUrl
        Project = $project
    }
}

function Invoke-MrContextPrefetch {
    <#
    .SYNOPSIS
        启动模型前先跑一次 mr_fast_context.py，把 diff / head 快照一次采集到位。
    .DESCRIPTION
        实测单轮 148 次工具调用里，114 次是模型自己在审查仓里反复读文件；
        其中 36 次重复读同一个 signal.diff、18 次读 SKILL.md 全文。
        这里由 runner 先把上下文采集好并把路径注入 prompt，模型零采集起步。
        预采集失败不阻断本轮：返回的条目缺少路径，模型回退到 prompt 里的原始流程。
    .PARAMETER Iids
        本轮待审查 MR 的 IID 列表。
    .PARAMETER UrlIndex
        Get-MrUrlIndex 返回的索引对象。
    .PARAMETER PythonExe
        Python 解释器绝对路径。
    .PARAMETER ScriptPath
        mr_fast_context.py 绝对路径。
    .PARAMETER OutputRoot
        预采集产物根目录（mr-review）。
    .PARAMETER TimeoutSeconds
        单个 MR 预采集超时；超时按失败处理，不影响其它 MR。
    .PARAMETER LogPath
        runner.log 路径；预采集结果只写摘要行，不写完整 stdout。
    #>
    param(
        # 允许空集合：调用方已做 Count 守卫，这里再兜一层，避免空数组直接抛参数绑定异常。
        [Parameter(Mandatory)] [AllowEmptyCollection()] [int[]]$Iids,
        [Parameter(Mandatory)] [object]$UrlIndex,
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$ScriptPath,
        [Parameter(Mandatory)] [string]$OutputRoot,
        [int]$TimeoutSeconds = 180,
        # 预采集整体预算：多个候选串行时不能把 15 分钟总预算吃光。
        # 默认 180 秒，与单 MR 超时同量级；超出后剩余 MR 直接跳过，交由模型按原始流程处理。
        [int]$TotalBudgetSeconds = 180,
        [string]$LogPath = ''
    )

    $results = [ordered]@{}
    # 预采集整体计时起点，用于 TotalBudgetSeconds 预算控制。
    $prefetchStartedAt = Get-Date
    if (-not (Test-Path -LiteralPath $ScriptPath -PathType Leaf)) {
        return $results
    }
    if ([string]::IsNullOrWhiteSpace($PythonExe) -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
        return $results
    }

    foreach ($iid in $Iids) {
        # 预采集整体预算检查：剩余时间不足时不再串行等待，避免挤占模型审查时间。
        if (((Get-Date) - $prefetchStartedAt).TotalSeconds -ge $TotalBudgetSeconds) {
            $remainingText = "预采集整体超过 $TotalBudgetSeconds 秒预算，跳过剩余 MR 预采集"
            $skippedInfo = [ordered]@{
                iid = $iid
                web_url = ''
                title = ''
                head_sha = ''
                base_sha = ''
        quick_context_path = [string]$entry.quick_context_path
                signal_diff_path = ''
                signal_diff_lines = 0
                full_diff_path = ''
                head_dir = ''
                head_file_map = @()
                files = 0
                added = 0
                removed = 0
                high_risk = @()
                prefetch_ok = $false
                prefetch_error = $remainingText
            }
            $results[[string]$iid] = $skippedInfo
            continue
        }
        $iidKey = [string]$iid
        $entry = if ($UrlIndex.Index.ContainsKey($iidKey)) { $UrlIndex.Index[$iidKey] } else { $null }
        $mrUrl = if ($null -ne $entry -and -not [string]::IsNullOrWhiteSpace([string]$entry.web_url)) {
            [string]$entry.web_url
        } else {
            "$($UrlIndex.BaseUrl)/$($UrlIndex.Project)/-/merge_requests/$iid"
        }
        $quickContextPath = Join-Path (Join-Path $OutputRoot ("mr-{0}" -f $iid)) ("mr-{0}-quick-context.json" -f $iid)

        $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
        $startInfo.FileName = $PythonExe
        $startInfo.UseShellExecute = $false
        $startInfo.CreateNoWindow = $true
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
        foreach ($argument in @('-X', 'utf8', $ScriptPath, '--mr-url', $mrUrl)) {
            [void]$startInfo.ArgumentList.Add($argument)
        }

        $prefetchProcess = [System.Diagnostics.Process]::new()
        $prefetchProcess.StartInfo = $startInfo
        $succeeded = $false
        $failureText = ''
        try {
            if (-not $prefetchProcess.Start()) {
                $failureText = '无法启动预采集进程'
            } else {
                # 必须先 Start 再异步读走 stdout/stderr：否则子进程输出填满管道缓冲区会永久阻塞。
                $stdoutTask = $prefetchProcess.StandardOutput.ReadToEndAsync()
                $stderrTask = $prefetchProcess.StandardError.ReadToEndAsync()
                if (-not $prefetchProcess.WaitForExit($TimeoutSeconds * 1000)) {
                    try { $prefetchProcess.Kill($true) } catch { }
                    $failureText = "预采集超过 $TimeoutSeconds 秒未结束，已强制结束"
                } elseif ($prefetchProcess.ExitCode -ne 0) {
                    $failureText = "预采集退出码 $($prefetchProcess.ExitCode)：$($stderrTask.GetAwaiter().GetResult().Trim())"
                } else {
                    [void]$stdoutTask.GetAwaiter().GetResult()
                    $succeeded = $true
                }
            }
        } catch {
            $failureText = "预采集异常：$($_.Exception.Message)"
        } finally {
            $prefetchProcess.Dispose()
        }

        $info = [ordered]@{
            iid = $iid
            web_url = $mrUrl
            title = if ($null -ne $entry) { [string]$entry.title } else { '' }
            head_sha = if ($null -ne $entry) { [string]$entry.head_sha } else { '' }
            # 审查基准仓在该 base_sha 上的源码，供调用链核对（git show / git grep）。
            base_sha = ''
            quick_context_path = $quickContextPath
            signal_diff_path = ''
            signal_diff_lines = 0
            signal_diff_bytes = 0
            signal_read_limit_bytes = 8000
            signal_one_read_ok = $true
            signal_index_path = ''
            signal_summary_path = ''
            signal_aux_dir = ''
    raw_diff_path = ''
    raw_diff_dir = ''
            full_diff_path = ''
            head_dir = ''
            # hunk 上下文片段目录：把每个改动点前后各 N 行拼好，避免模型回读源文件补上下文。
            hunk_context_dir = ''
            hunk_context_files = 0
            hunk_context_bytes = 0
            hunk_context_pad_lines = 0
            hunk_context_map = @()
            files = 0
            added = 0
            removed = 0
            high_risk = @()
            # head 快照扁平文件名映射：模型按目录结构拼路径会直接读不到（实测 MR !41324
            # 因此白跑一次失败读取 + 一次 rg --files 探测）。这里直接算好给模型。
            head_file_map = @()
            # 预采集完整性：空 diff 不算 0 行变更，必须显式进入 prompt 和审批门禁。
            prefetch_integrity_ok = $false
            diff_recovered_files = @()
            diff_unavailable_files = @()
    coverage_manifest_fingerprint = ''
    review_identity = $null
    snapshot_fingerprint = ''
    coverage_required_units = 0
    coverage_requirement_items = 0
    coverage_auto_approve_blockers = @()
    semantic_risk_files = @()
            prefetch_ok = $false
            prefetch_error = $failureText
            followup_after_comments_resolved = $false
            author_reply_followup = $false
            recheck_after_discussions_resolved = $false
            recheck_reason = ''
            resolved_comment_fingerprint = ''
            discussion_activity_fingerprint = ''
            resolved_comment_count = 0
            auto_review_comment_count = 0
            discussions_digest_path = ''
            discussions_digest_md_path = ''
            discussions_total = 0
            discussions_unresolved = 0
            discussions_replied = 0
            discussions_needs_verification = 0
            review_bundle_path = ''
            review_bundle_bytes = 0
            review_bundle_inline_diff = $false
    coverage_resume = $false
    reviewed_unit_ids = @()
    remaining_unit_ids = @()
    findings_delivered = $null
        }

        if ($succeeded -and (Test-Path -LiteralPath $quickContextPath -PathType Leaf)) {
            try {
                $context = Get-Content -LiteralPath $quickContextPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
                $info.title = [string]$context.mr.title
                $info.web_url = [string]$context.mr.web_url
                $info.head_sha = [string]$context.mr.diff_refs.head_sha
                $info.base_sha = [string]$context.mr.diff_refs.base_sha
                $info.signal_diff_path = [string]$context.signal_diff.path
                $info.signal_diff_lines = [int]$context.signal_diff.lines
                $info.signal_diff_bytes = [int]$context.signal_diff.bytes
                # 单次工具读取硬上限（预采集脚本实测值，默认 8000 bytes）。
                # 超过后输出封装会保留头尾、丢弃中间，必须改读分片。
                $info.signal_read_limit_bytes = [int]$context.signal_diff.read_limit_bytes
                $info.signal_one_read_ok = [bool]$context.signal_diff.one_read_ok
                $info.signal_index_path = [string]$context.signal_diff.index_path
                $info.signal_summary_path = [string]$context.signal_diff.summary_path
                $info.signal_aux_dir = [string]$context.signal_diff.aux_dir
    $info.raw_diff_path = [string]$context.signal_diff.raw_path
    $info.raw_diff_dir = [string]$context.signal_diff.raw_dir
                $info.full_diff_path = [string]$context.full_diff.path
                $info.head_dir = [string]$context.head_files.dir
                # hunk 上下文（2026-10-13 新增）：把「每个改动点前后各 12 行」的片段直接给模型，
                # 免去它去 4000 行级源文件里按区段补上下文（实测那是单轮 17/32 次调用的去向）。
                $hunkContext = Get-PrefetchField -Item $context -Name 'hunk_context'
                if ($null -ne $hunkContext) {
                    $info.hunk_context_dir = [string](Get-PrefetchField -Item $hunkContext -Name 'dir')
                    $info.hunk_context_bytes = [int](Get-PrefetchField -Item $hunkContext -Name 'bytes')
                    $info.hunk_context_pad_lines = [int](Get-PrefetchField -Item $hunkContext -Name 'pad_lines')
                    $hunkMap = [System.Collections.Generic.List[object]]::new()
                    foreach ($hunkFile in @(Get-PrefetchField -Item $hunkContext -Name 'files')) {
                        if ($null -eq $hunkFile) { continue }
                        $hunkPath = [string](Get-PrefetchField -Item $hunkFile -Name 'path')
                        if ([string]::IsNullOrWhiteSpace($hunkPath)) { continue }
                        $shardList = [System.Collections.Generic.List[string]]::new()
                        foreach ($shard in @(Get-PrefetchField -Item $hunkFile -Name 'shards')) {
                            if ($null -eq $shard) { continue }
                            $shardPath = [string](Get-PrefetchField -Item $shard -Name 'path')
                            if (-not [string]::IsNullOrWhiteSpace($shardPath)) { $shardList.Add($shardPath) }
                        }
                        $hunkMap.Add([pscustomobject]@{
                            path = $hunkPath
                            risk_score = [int](Get-PrefetchField -Item $hunkFile -Name 'risk_score')
                            ranges = [int](Get-PrefetchField -Item $hunkFile -Name 'ranges')
                            shard_paths = @($shardList.ToArray())
                        })
                    }
                    $info.hunk_context_map = @($hunkMap.ToArray())
                    $info.hunk_context_files = $hunkMap.Count
                }
                $info.files = [int]$context.totals.files
                $info.added = [int]$context.totals.added
                $info.removed = [int]$context.totals.removed
                $discDigest = Get-PrefetchField -Item $context -Name 'discussions_digest'
                if ($null -ne $discDigest) {
                    $info.discussions_digest_path = [string](Get-PrefetchField -Item $discDigest -Name 'path')
                    $info.discussions_digest_md_path = [string](Get-PrefetchField -Item $discDigest -Name 'md_path')
                    $info.discussions_total = [int](Get-PrefetchField -Item $discDigest -Name 'total')
                    $info.discussions_unresolved = [int](Get-PrefetchField -Item $discDigest -Name 'unresolved_count')
                    $info.discussions_replied = [int](Get-PrefetchField -Item $discDigest -Name 'replied_count')
                    $info.discussions_needs_verification = [int](Get-PrefetchField -Item $discDigest -Name 'needs_verification_count')
                }
                $revBundle = Get-PrefetchField -Item $context -Name 'review_bundle'
                if ($null -ne $revBundle) {
                    $info.review_bundle_path = [string](Get-PrefetchField -Item $revBundle -Name 'path')
                    $info.review_bundle_bytes = [int](Get-PrefetchField -Item $revBundle -Name 'bytes')
                    $info.review_bundle_inline_diff = [bool](Get-PrefetchField -Item $revBundle -Name 'inline_diff_included')
                }
                $masterSyncFilter = Get-PrefetchField -Item $context -Name 'master_sync_filter'
                if ($null -ne $masterSyncFilter) {
                    $info.master_sync_active = [bool](Get-PrefetchField -Item $masterSyncFilter -Name 'active')
                    $info.master_sync_excluded_count = [int](Get-PrefetchField -Item $masterSyncFilter -Name 'excluded_file_count')
                    $info.master_sync_trimmed_count = [int](Get-PrefetchField -Item $masterSyncFilter -Name 'patch_trimmed_file_count')
                    $info.master_sync_raw_files = [int](Get-PrefetchField -Item $masterSyncFilter -Name 'raw_file_count')
                    $info.master_sync_prev_head = [string](Get-PrefetchField -Item $masterSyncFilter -Name 'prev_reviewed_head_sha')
                } else {
                    $info.master_sync_active = $false
                    $info.master_sync_excluded_count = 0
                    $info.master_sync_trimmed_count = 0
                    $info.master_sync_raw_files = [int]$context.totals.files
                    $info.master_sync_prev_head = ''
                }
                $prefetchIntegrity = Get-PrefetchField -Item $context -Name 'prefetch_integrity'
                if ($null -ne $prefetchIntegrity) {
                    $info.prefetch_integrity_ok = [bool](Get-PrefetchField -Item $prefetchIntegrity -Name 'ok')
                    $info.diff_recovered_files = @(Get-PrefetchField -Item $prefetchIntegrity -Name 'diff_recovered_files')
                    $info.diff_unavailable_files = @(Get-PrefetchField -Item $prefetchIntegrity -Name 'diff_unavailable_files')
                }
    $coverageManifest = Get-PrefetchField -Item $context -Name 'coverage_manifest'
    if ($null -ne $coverageManifest) {
        $info.coverage_manifest_fingerprint = [string](Get-PrefetchField -Item $coverageManifest -Name 'fingerprint')
        $info.coverage_required_units = @(Get-PrefetchField -Item $coverageManifest -Name 'required_units').Count
        $info.coverage_requirement_items = @(Get-PrefetchField -Item $coverageManifest -Name 'required_requirement_items').Count
        $info.coverage_auto_approve_blockers = @(Get-PrefetchField -Item $coverageManifest -Name 'auto_approve_blockers')
    }
    $info.review_identity = Get-PrefetchField -Item $context -Name 'review_identity'
    $snapshotContext = Get-PrefetchField -Item $context -Name 'snapshot'
    if ($null -ne $snapshotContext) {
        $info.snapshot_fingerprint = [string](Get-PrefetchField -Item $snapshotContext -Name 'snapshot_fingerprint')
    }
    $semanticFiles = [System.Collections.Generic.List[object]]::new()
    foreach ($changed in @($context.changed_files)) {
        if ($null -eq $changed) { continue }
        $semanticChecks = @(Get-PrefetchField -Item $changed -Name 'semantic_checks')
        if ($semanticChecks.Count -eq 0) { continue }
        $semanticFiles.Add([pscustomobject]@{
            path = [string]$changed.path
            checks = @($semanticChecks | ForEach-Object { [string]$_.check_id })
        })
    }
    $info.semantic_risk_files = @($semanticFiles.ToArray())
                $riskList = [System.Collections.Generic.List[object]]::new()
                foreach ($item in @($context.high_risk_files)) {
                    if ($null -eq $item) { continue }
                    $riskList.Add([pscustomobject]@{
                        path = [string]$item.path
                        risk_score = [int]$item.risk_score
                        added = [int]$item.added
                        removed = [int]$item.removed
                        labels = @($item.risk_labels) -join '/'
                    })
                }
                $info.high_risk = @($riskList.ToArray())
                $headMap = [System.Collections.Generic.List[object]]::new()
                foreach ($changed in @($context.changed_files)) {
                    if ($null -eq $changed) { continue }
                    $changedPath = [string]$changed.path
                    if ([string]::IsNullOrWhiteSpace($changedPath)) { continue }
                    # 删除的文件在 head 版本不存在，导出时已跳过，不列入映射。
                    if ($changed.deleted_file) { continue }
                    $headMap.Add([pscustomobject]@{
                        path = $changedPath
                        head_name = ($changedPath -replace '[\\/]', '__')
                    })
                }
                $info.head_file_map = @($headMap.ToArray())
                # 测试代码清单（2026-10-13 新增）：新增测试类动辄 +100~+335 行，与业务代码同权重逐行审会把
                # 单轮预算吃光（实测 MR !41492：6 文件 +565 里 79% 是测试代码，模型仍逐行审，26 次调用被强杀）。
                # 这里把路径含 src/test/ 或文件名以 Test/Tests/IT 结尾的改动单独列出，供 prompt 走「轻量审」。
                $testList = [System.Collections.Generic.List[object]]::new()
                foreach ($changed in @($context.changed_files)) {
                    if ($null -eq $changed) { continue }
                    $changedPath = [string]$changed.path
                    if ([string]::IsNullOrWhiteSpace($changedPath)) { continue }
                    $normalizedPath = $changedPath -replace '\\', '/'
                    $fileName = [System.IO.Path]::GetFileName($normalizedPath)
                    $isTestFile = ($normalizedPath -match '(?i)/src/test/') -or ($fileName -match '(?i)(Tests?|IT)\.java$')
                    if (-not $isTestFile) { continue }
                    $testList.Add([pscustomobject]@{
                        path = $changedPath
                        added = [int]$changed.added
                        removed = [int]$changed.removed
                    })
                }
                $info.test_files = @($testList.ToArray())

                # 把筛选器识别到的“已解决评论待复查”状态显式传给模型。
                # 只按评论数量判断时，这类 MR 会被误当成“本版本已审过”而跳过。
                if (Test-Path -LiteralPath $filterResultPath -PathType Leaf) {
                    try {
                        $filterPayload = Get-Content -LiteralPath $filterResultPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
                        foreach ($filterMr in @($filterPayload.mrs)) {
                            if ($null -eq $filterMr.iid -or [int]$filterMr.iid -ne $iid) { continue }
                            $filterVersion = [string](Get-PrefetchField -Item $filterMr -Name 'review_version_key')
                            if ($filterVersion -and $null -ne $info.review_identity -and $filterVersion -ceq [string]$info.review_identity.version_key) {
                                $info.followup_after_comments_resolved = [bool](Get-PrefetchField -Item $filterMr -Name 'followup_after_comments_resolved')
                                $info.author_reply_followup = [bool](Get-PrefetchField -Item $filterMr -Name 'author_reply_followup')
                                $info.recheck_after_discussions_resolved = [bool](Get-PrefetchField -Item $filterMr -Name 'recheck_after_discussions_resolved')
                                $info.resolved_comment_fingerprint = [string](Get-PrefetchField -Item $filterMr -Name 'resolved_comment_fingerprint')
                                $info.discussion_activity_fingerprint = [string](Get-PrefetchField -Item $filterMr -Name 'discussion_activity_fingerprint')
                                $info.resolved_comment_count = [int](Get-PrefetchField -Item $filterMr -Name 'resolved_auto_review_comment_count')
                            }
        $info.coverage_resume = [bool](Get-PrefetchField -Item $filterMr -Name 'coverage_resume')
        $info.reviewed_unit_ids = @(Get-PrefetchField -Item $filterMr -Name 'reviewed_unit_ids')
        $info.remaining_unit_ids = @(Get-PrefetchField -Item $filterMr -Name 'remaining_unit_ids')
        $info.findings_delivered = Get-PrefetchField -Item $filterMr -Name 'findings_delivered'
                            $info.recheck_reason = [string](Get-PrefetchField -Item $filterMr -Name 'recheck_reason')
                            $info.auto_review_comment_count = [int](Get-PrefetchField -Item $filterMr -Name 'auto_review_comment_count')
                            break
                        }
                    } catch {
                        # 预筛快照读取失败只影响复查提示，不阻断正常预采集。
                        $info.followup_after_comments_resolved = $false
                        $info.recheck_after_discussions_resolved = $false
                        $info.resolved_comment_fingerprint = ''
                        $info.resolved_comment_count = 0
                        $info.auto_review_comment_count = 0
                    }
                }
                $info.prefetch_ok = $true
                $info.prefetch_error = ''
            } catch {
                $info.prefetch_error = "预采集产物解析失败：$($_.Exception.Message)"
            }
        }

        $results[$iidKey] = $info
        if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
            if ($info.prefetch_ok) {
                $hunkLog = if ($info.hunk_context_files -gt 0) { "，hunk-context $($info.hunk_context_files) 文件 / $([Math]::Round($info.hunk_context_bytes / 1KB, 1)) KB" } else { '' }
                $syncLog = if ([bool](Get-PrefetchField -Item $info -Name 'master_sync_active')) { "（已剥离 $([int]$info.master_sync_excluded_count) 个非本次改动文件、增量裁剪 $([int](Get-PrefetchField -Item $info -Name 'master_sync_trimmed_count')) 个文件）" } else { '' }
                "[$((Get-Date).ToString('o'))] 预采集完成 MR !$iid：$($info.files) 文件$syncLog / +$($info.added)-$($info.removed)，signal.diff $($info.signal_diff_lines) 行$hunkLog。" |
                    Add-Content -LiteralPath $LogPath -Encoding utf8
            } else {
                "[$((Get-Date).ToString('o'))] 预采集失败 MR !$iid：$($info.prefetch_error)" |
                    Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        }
    }

    return $results
}

function Get-PrefetchField {
    <#
    .SYNOPSIS
        从预采集条目里安全取字段，兼容 OrderedDictionary 与 PSCustomObject。
    .DESCRIPTION
        Invoke-MrContextPrefetch 返回的是 [ordered] 字典，取值时不能用
        PSObject.Properties（它只暴露字典自身属性，拿不到业务键），直接点访问又会在
        Set-StrictMode 下因缺字段抛异常。这里统一按类型取值，缺字段返回 $null。
    .PARAMETER Item
        预采集条目。
    .PARAMETER Name
        字段名。
    #>
    param(
        [Parameter(Mandatory)] [AllowNull()] [object]$Item,
        [Parameter(Mandatory)] [string]$Name
    )

    if ($null -eq $Item) { return $null }
    if ($Item -is [System.Collections.IDictionary]) {
        if ($Item.Contains($Name)) { return $Item[$Name] }
        return $null
    }
    $property = $Item.PSObject.Properties[$Name]
    if ($null -eq $property) { return $null }
    return $property.Value
}

function New-ReviewPromptWithPrefetch {
    <#
    .SYNOPSIS
        在原始 review-prompt.md 之后追加本轮预采集路径块，作为 CLI 的 stdin。
    .DESCRIPTION
        原始 prompt 让模型自己跑 mr_fast_context.py；预采集已由 runner 完成，
        这里把 signal.diff / full.diff / head 目录 / quick-context 的绝对路径直接给出，
        并明确禁止重复采集，从根上砍掉重复读 diff 与读 SKILL.md 全文的往返。
    .PARAMETER PromptPath
        原始 prompt 文件路径。
    .PARAMETER Prefetch
        Invoke-MrContextPrefetch 的返回结果。
    .PARAMETER ToolBudget
        工具调用预算，写入 prompt 供模型自查。
    .PARAMETER HardTimeoutMinutes
        端到端硬预算分钟数，写入 prompt。
    .PARAMETER OutputPath
        生成的增强 prompt 落盘路径。
    .PARAMETER ReviewBaseRepo
        审查基准仓绝对路径，写进预采集块供模型做调用链核对。
    #>
    param(
        [Parameter(Mandatory)] [string]$PromptPath,
        [Parameter(Mandatory)] [object]$Prefetch,
        [Parameter(Mandatory)] [int]$ToolBudget,
        [Parameter(Mandatory)] [int]$HardTimeoutMinutes,
        [Parameter(Mandatory)] [string]$OutputPath,
        # 审查基准仓绝对路径，写进 prompt 供模型做调用链核对。
        [string]$ReviewBaseRepo = '',
        # B：runner 资格复核结论，写进 prompt 让模型跳过重复自校验。
        [string]$EligibilityNote = ''
    )

    $builder = [System.Text.StringBuilder]::new()
    [void]$builder.Append((Get-Content -LiteralPath $PromptPath -Raw -Encoding utf8))
    [void]$builder.AppendLine()
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('---')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## 本轮 runner 预采集结果（已落盘，直接读，禁止重复采集）')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('**时间硬预算：本轮必须在 ' + $HardTimeoutMinutes + ' 分钟内出报告。runner 到点会强制结束模型进程并落兜底报告，超时等于本轮白跑。**')
    [void]$builder.AppendLine()
    if (-not [string]::IsNullOrWhiteSpace($EligibilityNote)) {
        [void]$builder.AppendLine('**资格校验状态：' + $EligibilityNote + '**')
        [void]$builder.AppendLine()
    }
    [void]$builder.AppendLine('**工具调用硬预算：全轮不超过 ' + $ToolBudget + ' 次。**每多一次调用就多一轮模型往返（实测约 17~34 秒）；达到预算后立即停止扩面、马上开始写报告，未查清的点写进 verification 的未看/限制，不得为了“更扎实”继续补取证。')
    [void]$builder.AppendLine('**需求预采集硬规则：先读 quick-context.json 的 requirement_prefetch；required=true 时必须读取 path 指向的需求文件，并在报告增加“## 需求验收矩阵”；ok=false、路径缺失或读取失败时不得批准。测试断言不能替代禅道需求口径。**')
    [void]$builder.AppendLine('**结构化覆盖硬规则：自动批准必须写 `mr-<iid>-coverage.json`，按 quick-context.review_identity / snapshot 和 coverage_manifest 的 required_units / required_hunk_ids / required_requirement_items 逐项登记 status=confirmed 和 evidence。只写 Markdown 标题、只写“已审”、漏任何一个必审单位或需求项，审批脚本都会拒绝。结构化登记只能证明覆盖项被显式登记，不能证明模型真的读过，因此 evidence 仍必须写实际 diff/hunk/调用链依据。**')
    [void]$builder.AppendLine('**完整审查身份：版本必须是 project+iid+head+base+start；快照绑定协议、文件/patch 指纹和需求指纹。旧协议、缺 refs、缺产物或旧快照记录只展示，不得视为当前版本已审或可批准。**')
    [void]$builder.AppendLine('**审查完成与允许批准分开：覆盖完整且中高风险发现已妥善记录/交付时，即使 outcome=needs_fix，也写 review_state=completed、coverage_complete=true；审批脚本会另行拒绝自动批准，不得把拒批倒灌成覆盖不完整。**')
    [void]$builder.AppendLine('**证据分层：静态代码/SQL 能证明的影响按实际影响定级并标 static；依赖数据库、缓存、外部接口、配置或运行态的行为写 verification_required/blocking_condition，不能因为未实测就一律降级，也不能把静态推断写成已实测。**')
    [void]$builder.AppendLine()
    # 小 diff 快速通道：小改动本身几分钟就能审完，慢在模型自己反复取证。
    # 这里按预采集规模直接给出更紧的调用上限，避免 20 行改动也跑到 25 次调用 / 10 分钟。
    $tinyDiffIids = @()
    $smallDiffIids = @()
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        if (-not $item.prefetch_ok) { continue }
        $fileCount = [int](Get-PrefetchField -Item $item -Name 'files')
        $changedBytes = [int](Get-PrefetchField -Item $item -Name 'signal_diff_bytes')
        $highRiskCount = @(Get-PrefetchField -Item $item -Name 'high_risk').Count
        if ($fileCount -gt 0 -and $changedBytes -gt 0 -and $fileCount -le 2 -and $changedBytes -le 2000 -and $highRiskCount -eq 0 -and @($item.semantic_risk_files).Count -eq 0) {
            $tinyDiffIids += ('!{0}' -f $item.iid)
        } elseif ($fileCount -gt 0 -and $changedBytes -gt 0 -and $fileCount -le 9 -and $changedBytes -le 11000 -and $highRiskCount -le 2) {
            $smallDiffIids += ('!{0}' -f $item.iid)
        }
    }
    if ($tinyDiffIids.Count -gt 0) {
        [void]$builder.AppendLine('**极小改动极速通道（本轮命中 ' + ($tinyDiffIids -join '、') + '）：有效改动 ≤ 2 文件、signal.diff ≤ 2000 字节且无高危信号，工具调用上限收紧到 6 次、目标 2 分钟内收口。**无需写「进行中」中间版报告：首轮合并读取 signal-index + signal.diff + review_suppression，确认无中高风险后直接一次性落终版报告 + coverage.json + comments.json([])，随即调用 gitlab_approve.py 与 finalize_review_record.py 结束。')
        [void]$builder.AppendLine()
    }
    if ($smallDiffIids.Count -gt 0) {
        [void]$builder.AppendLine('**小 diff 快速通道（本轮命中 ' + ($smallDiffIids -join '、') + '）：改动 ≤ 9 文件且 signal.diff ≤ 11000 字节，工具调用上限收紧到 12 次、目标 5 分钟内出报告。**这类改动读完 diff + 必要调用链即可定论，禁止把预算用在第三方库 API 验证、jar 解压、历史提交考古上；低风险且无严重/高/中问题时直接 approve 收尾。')
        [void]$builder.AppendLine()
    }
    # 大 MR 分级审查（2026-10-14 新增）：单轮 14 分钟硬预算审不完 15 文件 / +824 行的大改动
    # （实测 MR !41530 连超两轮）。不采用「跨轮续审」：自动审查的行评论会变成未解决讨论，
    # 预筛把该 MR 挡在候选之外，拿不到第二轮。改为单轮内按风险排序 + 高优发现立即交付 +
    # 如实声明本轮未覆盖文件，让作者第一轮就拿到最高风险结论。
    $largeDiffIids = @()
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        if (-not $item.prefetch_ok) { continue }
        $fileCount = [int](Get-PrefetchField -Item $item -Name 'files')
        $changedBytes = [int](Get-PrefetchField -Item $item -Name 'signal_diff_bytes')
        if ($fileCount -ge 10 -or $changedBytes -ge 40000) {
            $largeDiffIids += ('!{0}（{1} 文件 / signal.diff {2} 字节）' -f $item.iid, $fileCount, $changedBytes)
        }
    }
    if ($largeDiffIids.Count -gt 0) {
        [void]$builder.AppendLine('**大 MR 分级审查（本轮命中 ' + ($largeDiffIids -join '、') + '）：文件数 ≥ 10 或 signal.diff ≥ 40000 字节。**按以下三条执行，禁止平均用力：')
        [void]$builder.AppendLine('    1. **按风险降序审**：先审「高风险文件」清单里 score 最高的文件，低风险 DTO/常量/文案最后看。')
        [void]$builder.AppendLine('    2. **高优发现必须立即交付**：确认 1 条以上严重/高/中风险后，先写报告 + 发行评论 + 发钉钉 + 写 records，再考虑看剩余文件。')
        [void]$builder.AppendLine('    3. **超大 MR 主动优雅分段（required_units > 25）**：先审完前 15~20 个高风险单元，在耗尽时间前主动落盘 `coverage.json`（含 `reviewed_unit_ids` + `remaining_unit_ids`、`coverage_complete=false`）、报告「本轮未覆盖文件」与 `records`（`outcome=blocked`、`review_state=incomplete`），交由下一轮接力续审；不要硬扛到超时强杀。')
        [void]$builder.AppendLine()
    }
    # 多 MR 轮次按 MR 数分配工具预算：预算是全轮共享的，避免全花在第一个 MR 上。
    $prefetchOkIids = @($Prefetch.Keys | Where-Object { $Prefetch[$_].prefetch_ok })
    if ($prefetchOkIids.Count -gt 1) {
        $perMrBudget = [Math]::Max(6, [int][Math]::Floor($ToolBudget / $prefetchOkIids.Count))
        [void]$builder.AppendLine('**本轮 ' + $prefetchOkIids.Count + ' 个 MR 共享工具预算 ' + $ToolBudget + ' 次，按每个 MR 约 ' + $perMrBudget + ' 次分配**；单个 MR 用完份额立刻收尾。')
        [void]$builder.AppendLine()
    }
    [void]$builder.AppendLine('速度与命令纪律（精简速查，细则见上方主规约）：')
    [void]$builder.AppendLine('1. 禁读 SKILL.md 全文、禁读 MEMORY.md 与其他 MR 历史文件、禁读 gitlab_comment.py 等脚本源码、禁传 bash/wsl shell、禁重跑 mr_fast_context.py、禁解压 jar/`javap`/翻 `~/.m2`。')
    [void]$builder.AppendLine('2. 先读 `signal-index.txt`；`signal.diff <= 8KB` 一次读完，`> 8KB` 改读 `signal\part-NN.diff`（总字节 `<= 7.5KB` 的多个分片必须合并一条命令一次读完）；优先用 `hunk-context` 查上下文，同一文件/区段全轮最多读 1 次。')
    [void]$builder.AppendLine('3. 调用链核对只在审查基准仓用 `git -C <基准仓> show/grep`（合计 ≤ 6 次），禁在 `C:\ai_work\your-repo` 找源码或用 `mr-*-wt` 历史快照。')
    [void]$builder.AppendLine('4. 检索统一用 `rg -n`（禁 `rg -r`、禁中文 grep md），排除 `*.min.js / node_modules / target / static/components` 并加 `| Select-Object -First 30`。')
    [void]$builder.AppendLine('5. 收尾严禁手写超长单行命令改 `reviewed_state.json`，统一调 `finalize_review_record.py` 原子写入；仅真实成功调用 `gitlab_approve.py` 才允许写 `outcome=mergeable`。')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('| MR | 标题 | 规模 | 预采集产物 |')
    [void]$builder.AppendLine('|---|---|---|---|')
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        if (-not $item.prefetch_ok) {
            [void]$builder.AppendLine("| !$($item.iid) | $($item.title) | - | 预采集失败：$($item.prefetch_error)（按上面原始流程自行采集，只跑一次 mr_fast_context.py） |")
            continue
        }
        [void]$builder.AppendLine("| !$($item.iid) | $($item.title) | $($item.files) 文件 / +$($item.added)-$($item.removed) | 见下 |")
    }
    [void]$builder.AppendLine()
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        if (-not $item.prefetch_ok) { continue }
        [void]$builder.AppendLine("### MR !$($item.iid) $($item.title)")
        [void]$builder.AppendLine()
        [void]$builder.AppendLine("- web_url: $($item.web_url)")
        [void]$builder.AppendLine("- head_sha: $($item.head_sha)")
        [void]$builder.AppendLine("- prefetch_integrity: ok=$($item.prefetch_integrity_ok), recovered=$(@($item.diff_recovered_files).Count), unavailable=$(@($item.diff_unavailable_files).Count)")
        if ([bool](Get-PrefetchField -Item $item -Name 'master_sync_active')) {
            $prevHeadNote = if (-not [string]::IsNullOrWhiteSpace([string](Get-PrefetchField -Item $item -Name 'master_sync_prev_head'))) { "；同 MR 前序已审基线 $([string]$item.master_sync_prev_head.Substring(0, [Math]::Min(11, $item.master_sync_prev_head.Length)))" } else { '' }
            [void]$builder.AppendLine("- **有效变更收敛过滤（已生效）**：预采集已自动剔除 $([int]$item.master_sync_excluded_count) 个非本次改动文件（上游同步/已合入/前序已审未动文件），并对 $([int](Get-PrefetchField -Item $item -Name 'master_sync_trimmed_count')) 个文件做了增量 Patch 裁剪（原始 GitLab diff $([int]$item.master_sync_raw_files) 文件 -> 当前有效审查 $($item.files) 文件$prevHeadNote）。**严禁翻审已剔除文件、未改动代码行或非本次补丁关联的子需求**。")
        }
        if ([bool](Get-PrefetchField -Item $item -Name 'author_reply_followup')) {
            [void]$builder.AppendLine("- **作者已回复核验触发（最高优先级）：作者在既有审查评论下发出了新回复（即使尚未点 Resolve）。你必须先对照下方「历史讨论与作者回复账本」逐条核查当前最新代码：作者解释/修复与代码事实一致则判 `accepted`（脚本将自动关闭本系统讨论并跨提交永久防重）；若代码仍存在明确漏洞则判 `still_broken` 并写清代码反例（脚本将直接在原讨论线程追问，严禁新开重复讨论）。**")
        } elseif ($item.followup_after_comments_resolved -or $item.recheck_after_discussions_resolved) {
            [void]$builder.AppendLine("- **复查硬约束：本版本 $($item.resolved_comment_count) 条自动审查评论已全部解决，尚未针对这组解决状态复查。必须结合下方「历史讨论与作者回复账本」逐条核对最新代码；已核验成立的问题判 `accepted`，不得再重复贴出。**")
        }
        $bundlePath = [string](Get-PrefetchField -Item $item -Name 'review_bundle_path')
        if (-not [string]::IsNullOrWhiteSpace($bundlePath) -and (Test-Path -LiteralPath $bundlePath -PathType Leaf)) {
            $bundleInlineNote = if ([bool](Get-PrefetchField -Item $item -Name 'review_bundle_inline_diff')) { '已打包索引 + 历史讨论 + 禅道需求 + 完整 signal.diff，首轮一条命令读完即可开始判断' } else { '已打包索引 + 历史讨论 + 禅道需求摘要' }
            [void]$builder.AppendLine("- **首选一键上下文包（review-bundle.md）**: $bundlePath [$bundleInlineNote]")
        }
        $discMdPath = [string](Get-PrefetchField -Item $item -Name 'discussions_digest_md_path')
        $discJsonPath = [string](Get-PrefetchField -Item $item -Name 'discussions_digest_path')
        if (-not [string]::IsNullOrWhiteSpace($discJsonPath)) {
            [void]$builder.AppendLine("- 历史讨论与作者回复账本 JSON: $discJsonPath（总计 $([int](Get-PrefetchField -Item $item -Name 'discussions_total')) 条，未解决 $([int](Get-PrefetchField -Item $item -Name 'discussions_unresolved')) 条，含作者回复 $([int](Get-PrefetchField -Item $item -Name 'discussions_replied')) 条）")
        }
        if (-not [string]::IsNullOrWhiteSpace($discMdPath) -and (Test-Path -LiteralPath $discMdPath -PathType Leaf)) {
            try {
                $discMdText = (Get-Content -LiteralPath $discMdPath -Raw -Encoding utf8).Trim()
                if ($discMdText.Length -gt 8000) {
                    $discMdText = $discMdText.Substring(0, 8000) + "`n...（已截断，完整内容见 discussions-digest.json）"
                }
                [void]$builder.AppendLine()
                [void]$builder.AppendLine("#### 本 MR 历史讨论与作者回复账本（已预采集，必读）")
                [void]$builder.AppendLine($discMdText)
                [void]$builder.AppendLine()
            } catch { }
        }
        [void]$builder.AppendLine("- **极速确定性收口路径（强烈推荐，1 次写文件即完成全交付）**：")
        [void]$builder.AppendLine("    - 审查与作者回复核验完成后，直接写出精简 JSON 到 `C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-result.json`（含 `iid / head_sha / summary / chain_check / discussion_verdicts / findings / low_risk_notes / unverified_limits`）即可立即结束！**无需再手动写 review.md / coverage.json / comments.json 或分别调用 4~5 个交付脚本**，runner 将在 2 秒内确定性执行 `deliver_review_result.py` 完成：历史讨论自动关闭或原线程追问、跨提交防重行评论、报告与覆盖文件生成、无中高风险且零未解决讨论时直接自动审核通过、有中高风险发去重钉钉与写回状态。")
    if ($item.coverage_resume) {
        [void]$builder.AppendLine("- **同 HEAD 覆盖补审：上一轮已完成/部分交付但 coverage_complete=false。优先补 remaining_unit_ids，保留已确认的 reviewed_unit_ids，不得因评论已解决或未解决讨论跳过；已有评论和同版本钉钉通知会自动去重（禁止使用 --no-skip-existing）。**")
        if (@($item.remaining_unit_ids).Count -gt 0) {
            [void]$builder.AppendLine(" - remaining_unit_ids: $(@($item.remaining_unit_ids) -join ', ')")
        }
    }
        if (-not $item.prefetch_integrity_ok -or @($item.diff_unavailable_files).Count -gt 0) {
            [void]$builder.AppendLine('  - **完整性硬门禁：diff 未恢复文件存在，禁止给 mergeable 或自动批准；先恢复，仍缺失则按 blocked 收尾。**')
            foreach ($missingPath in @($item.diff_unavailable_files | Select-Object -First 20)) {
                [void]$builder.AppendLine("  - diff_unavailable: $missingPath")
            }
        }
        # 预采集条目是 OrderedDictionary，统一用 Get-PrefetchField 安全取值（缺字段降级为空）。
        $baseShaValue = [string](Get-PrefetchField -Item $item -Name 'base_sha')
        if (-not [string]::IsNullOrWhiteSpace($ReviewBaseRepo)) {
            [void]$builder.AppendLine("- 审查基准仓（只读，git show / git grep 只能在这里执行）: $ReviewBaseRepo")
            [void]$builder.AppendLine("- base_sha: $baseShaValue")
        }
        $signalLimitText = if ($item.signal_read_limit_bytes -gt 0) { $item.signal_read_limit_bytes } else { 8000 }
        $signalReadHint = if ($item.signal_one_read_ok) { '可一次读完' } else { "超过 $signalLimitText 字节上限，必须改读分片" }
        [void]$builder.AppendLine("- signal.diff: $($item.signal_diff_path) [$($item.signal_diff_lines) 行 / $($item.signal_diff_bytes) 字节；$signalReadHint]")
        [void]$builder.AppendLine("- signal-index（首读，先看本文件再决定读哪些分片）: $($item.signal_index_path)")
        [void]$builder.AppendLine("- signal-summary（一次读完的紧缩版）: $($item.signal_summary_path)")
        $signalPartDir = if (-not [string]::IsNullOrWhiteSpace([string]$item.signal_aux_dir)) { [string]$item.signal_aux_dir } else { Join-Path (Split-Path -Parent $item.signal_diff_path) 'signal' }
        # 改动文件清单 + base 版本取法：模型要做「改动前 vs 改动后」对照时不必再猜路径，
        # 也不必去产物目录找源码（实测 MR !41324 因此白跑 8~10 次调用）。
        if (-not [string]::IsNullOrWhiteSpace($baseShaValue) -and -not [string]::IsNullOrWhiteSpace($ReviewBaseRepo)) {
            # 纯字符串拼接：反引号 + 引号在行尾会被解析成转义引号，导致字符串不闭合。
            $baseHintText = "- 改动文件的 base 版本取法（改动前对照用，在基准仓执行）: git -C " + $ReviewBaseRepo + " show " + $baseShaValue + ":<仓库相对路径>"
            [void]$builder.AppendLine($baseHintText)
        }
        [void]$builder.AppendLine("- signal 分片目录（part-NN.diff 与单文件分片）: $signalPartDir")
    [void]$builder.AppendLine("- raw.diff（原始完整 diff，包含 import/括号/删除行和上下文）: $($item.raw_diff_path)")
    [void]$builder.AppendLine("- raw 分片目录（<=8KB 原始 diff 分片）: $($item.raw_diff_dir)")
        [void]$builder.AppendLine("- full.diff（仅在需要确认上下文时按区段回读）: $($item.full_diff_path)")
        [void]$builder.AppendLine("- head 快照目录（需要完整文件时直接读，不要 git show）: $($item.head_dir)")
        # 不要用 if 表达式直接产出数组：空数组在赋值时会被展开成 $null，StrictMode 下
        # 再取 .Count 会抛异常。先赋空数组、再按需覆盖。
        $headEntries = @()
        $headMapValue = Get-PrefetchField -Item $item -Name 'head_file_map'
        if ($null -ne $headMapValue) { $headEntries = @($headMapValue) }
        if ($headEntries.Count -gt 0) {
            # 快照文件名是把仓库相对路径的 / 换成 __ 的扁平名，按目录结构拼路径必然读不到。
            foreach ($headEntry in @($headEntries | Select-Object -First 8)) {
                [void]$builder.AppendLine("    - " + $headEntry.path + "  ->  " + (Join-Path $item.head_dir $headEntry.head_name))
            }
            if ($headEntries.Count -gt 8) {
                [void]$builder.AppendLine("    - 其余 " + ($headEntries.Count - 8) + " 个文件同理；需要全部路径时对 head 快照目录执行 rg --files。")
            }
        }
        # 测试代码清单：明确告诉模型这些文件走「轻量审」，避免把新增测试类当业务代码逐行审（见 prompt F 条）。
        $testFiles = @(Get-PrefetchField -Item $item -Name 'test_files')
        if ($testFiles.Count -gt 0) {
            $testLines = @($testFiles | ForEach-Object { "$($_.path) (+$($_.added)-$($_.removed))" })
            [void]$builder.AppendLine("- 测试代码清单（**轻量审**：只看是否有有效断言 / 是否覆盖新增分支 / 有无空转或永真断言 / 有无调试残留，不做逐行业务逻辑审查）: " + ($testLines -join ' | '))
        }
        [void]$builder.AppendLine("- quick-context（含可评论行 commentable_lines 和需求预采集 requirement_prefetch）: $($item.quick_context_path)")
    [void]$builder.AppendLine("- coverage manifest 指纹: $($item.coverage_manifest_fingerprint)；必审文件数: $($item.coverage_required_units)；必审需求项: $($item.coverage_requirement_items)")
    [void]$builder.AppendLine("- review_identity: $([string]$item.review_identity.version_key)；snapshot: $($item.snapshot_fingerprint)；protocol: $([string]$item.review_identity.protocol_version)")
        # 交付速查：实测模型写出最终报告后，会把剩余时间花在「摸清 comments.json 格式 / 找脚本路径 /
        # 探 quick-context 字段」上，还没发出评论就被硬预算强杀（MR !41530 2026-10-13 18:13 轮 call20~22）。
        # 这里把交付所需的全部固定信息一次给全，交付应能在 1~2 次调用内完成。
        [void]$builder.AppendLine("- 交付速查（写出最终结论后立刻照做，不要再取证）:")
        [void]$builder.AppendLine("    - 行评论脚本: C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\gitlab_comment.py")
        [void]$builder.AppendLine("    - 可评论行位置: quick-context.json 的 changed_files[].commentable_lines（数组，元素是行号）；changed_files[].path 是文件路径")
        [void]$builder.AppendLine("    - 评论候选文件格式（每条含 file/line/level/title/current_logic/trigger_condition/incorrect_result/suggestion，缺 current_logic/trigger_condition/incorrect_result/suggestion 会被 --require-detail 判失败）: C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-comments.json")
        [void]$builder.AppendLine("    - 发评论命令: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\gitlab_comment.py --mr-url $($item.web_url) --comments-file <上面的 comments.json> --require-detail")
        [void]$builder.AppendLine("    - 结构化覆盖结果: C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-coverage.json")
        [void]$builder.AppendLine("    - 自动批准命令（脚本会校验当前 head、diff、结构化覆盖、需求预采集和评论门禁）: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\gitlab_approve.py --mr-url $($item.web_url) --quick-context $($item.quick_context_path) --comments-file C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-comments.json --coverage-file C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-coverage.json --report C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-review.md --require-review-coverage")
        # gitlab_comment.py 的总结评论只有 --summary（直接把正文当参数），没有 --summary-file；
        # 正文较长时先写进临时 md，再用 $(Get-Content -Raw) 传入，避免命令行超长。
        [void]$builder.AppendLine("    - 总结评论命令: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\gitlab_comment.py --mr-url $($item.web_url) --summary <正文文本>")
        [void]$builder.AppendLine("    - 报告发现筛选（先执行，只读）: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\review_suppression.py --coverage C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-coverage.json")
        [void]$builder.AppendLine("    - 审查前读取本版本的忽略项及 issue_key（只读）: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\review_suppression.py --quick-context $($item.quick_context_path)")
        [void]$builder.AppendLine("    - 钉钉通知（脚本按当前快照重新筛选，只能用此结构化入口）: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\dingtalk_notify.py --quick-context $($item.quick_context_path) --review-coverage C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-coverage.json")
        [void]$builder.AppendLine("    - 一键更新 reviewed_state.json（收尾必调，禁手拼长命令）: python -X utf8 C:\Users\your-user\.codex\skills\gitlab-mr-review\scripts\finalize_review_record.py --quick-context $($item.quick_context_path) --coverage C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-coverage.json --report C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-review.md --comments C:\ai_work\your-repo\mr-auto-review\mr-$($item.iid)\mr-$($item.iid)-comments.json --outcome <枚举值>")
        # hunk 上下文片段：每个改动点前后各 N 行已拼好，模型读这里就不必再回读源文件补上下文。
        $hunkMapValue = Get-PrefetchField -Item $item -Name 'hunk_context_map'
        $hunkEntries = @()
        if ($null -ne $hunkMapValue) { $hunkEntries = @($hunkMapValue) }
        if ($hunkEntries.Count -gt 0) {
            $hunkPad = [int](Get-PrefetchField -Item $item -Name 'hunk_context_pad_lines')
            if ($hunkPad -le 0) { $hunkPad = 12 }
            [void]$builder.AppendLine("- hunk 上下文片段（**优先读这里，每处改动前后各 $hunkPad 行，行号已标注**）: $($item.hunk_context_dir)")
            foreach ($hunkEntry in @($hunkEntries | Select-Object -First 10)) {
                $shardText = (@($hunkEntry.shard_paths) -join ' | ')
                [void]$builder.AppendLine("    - " + $hunkEntry.path + "  [" + $hunkEntry.ranges + " 段]  ->  " + $shardText)
            }
            if ($hunkEntries.Count -gt 10) {
                [void]$builder.AppendLine("    - 其余 " + ($hunkEntries.Count - 10) + " 个文件同理；需要全部路径时对 hunk-context 目录执行 rg --files。")
            }
        }
        [void]$builder.AppendLine()
        if (@($item.high_risk).Count -gt 0) {
            [void]$builder.AppendLine('高风险文件（按风险分降序，优先看前 5 个）：')
            [void]$builder.AppendLine()
            foreach ($risk in @($item.high_risk | Select-Object -First 10)) {
                [void]$builder.AppendLine("- score=$($risk.risk_score) +$($risk.added)-$($risk.removed) $($risk.path) [$($risk.labels)]")
            }
            [void]$builder.AppendLine()
        }
    }
    [void]$builder.AppendLine('报告必须包含 `- head_sha: <sha>` 与 `- MR：<标题>` 两行（面板按这两行建立报告索引）。')

    $content = $builder.ToString()
    [System.IO.File]::WriteAllText($OutputPath, $content, [System.Text.UTF8Encoding]::new($false))
    return $OutputPath
}

function Test-FreshReviewOutputPresent {
    <#
    .SYNOPSIS
        检测本轮审查是否已经落盘结构化结果（mr-<iid>-result.json）或旧版 Markdown 报告。
    #>
    param(
        [Parameter(Mandatory)] [int]$Iid,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [Parameter(Mandatory)] [datetime]$StartedAt
    )
    $resultJsonPath = Join-Path (Join-Path $ReviewRoot ("mr-{0}" -f $Iid)) ("mr-{0}-result.json" -f $Iid)
    if (Test-Path -LiteralPath $resultJsonPath -PathType Leaf) {
        try {
            $item = Get-Item -LiteralPath $resultJsonPath -ErrorAction Stop
            if ($item.Length -gt 2 -and $item.LastWriteTime -ge $StartedAt) {
                return $true
            }
        } catch {
        }
    }
    $legacyReport = Resolve-FreshReviewReport -Iid $Iid -ReviewRoot $ReviewRoot -StartedAt $StartedAt
    return ($null -ne $legacyReport)
}

function Resolve-FreshReviewReport {
    <#
    .SYNOPSIS
        在 MR 报告目录中找出本轮新写入的真实报告（按内容识别，不依赖文件名）。
    .DESCRIPTION
        实测模型产出的报告文件名有 report.md / -review.md / -review-report.md 三种，
        面板只扫 *review*.md，因此 report.md 这类会直接漏掉。这里按正文是否含
        `- head_sha:` 与 `- MR：` 两行来识别，命中后可复制成面板约定名。
    .PARAMETER Iid
        待查 MR 的 IID。
    .PARAMETER ReviewRoot
        报告根目录（mr-auto-review）。
    .PARAMETER StartedAt
        本轮开始时刻；只认该时刻之后写入的文件，避免把旧报告当成本轮产物。
    .PARAMETER Normalize
        命中且文件名不符合面板约定时，复制一份 mr-<iid>-review.md。
    .RETURN
        命中报告的文件对象；没有本轮新报告时返回 $null。
    #>
    param(
        [Parameter(Mandatory)] [int]$Iid,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [Parameter(Mandatory)] [datetime]$StartedAt,
        [switch]$Normalize
    )

    $reportDirectory = Join-Path $ReviewRoot ("mr-{0}" -f $Iid)
    if (-not (Test-Path -LiteralPath $reportDirectory -PathType Container)) {
        return $null
    }
    # 辅助产物（钉钉正文 / 通知）也会带 `- head_sha:` 与 `- MR：` 两行，按内容识别会被误当成报告；
    # 一旦它们比真实报告更晚写入，旧实现会用它覆盖 mr-<iid>-review.md（实测 MR !41316 / !41492 报告被钉钉正文覆盖，
    # findings / verification / chain_check 全部丢失）。这里按文件名排除辅助产物，并优先返回面板约定的报告名。
    $panelReportPath = Join-Path $reportDirectory ("mr-{0}-review.md" -f $Iid)
    $auxiliaryNamePattern = '(?i)dingtalk|notification'
    $candidates = @(Get-ChildItem -LiteralPath $reportDirectory -File -Filter '*.md' -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notmatch $auxiliaryNamePattern } |
        Sort-Object @{ Expression = { if ($_.FullName -eq $panelReportPath) { 0 } else { 1 } } }, @{ Expression = { $_.LastWriteTime }; Descending = $true })
    foreach ($candidateReport in $candidates) {
        if ($candidateReport.LastWriteTime -lt $StartedAt) { continue }
        try {
            $candidateText = Get-Content -LiteralPath $candidateReport.FullName -Raw -Encoding utf8
        } catch {
            continue
        }
        # 报告头两行写法并不统一：head_sha 可能是 `- head_sha:` 或 `**head_sha**：`；
        # 第二行可能是 `- MR：`、`- 标题：` 或 `- 链接：`。旧实现只认 `- head_sha:` + `- MR：`，
        # 会把用「标题/链接」写头的真实报告判为「不是报告」而漏进面板（实测 MR !41086 / !40805）。
        # 辅助产物（钉钉/通知）已在上面的文件名过滤里排除，放宽这里不会把它们重新认成报告。
        if ($candidateText -notmatch '(?im)^\s*[-*]*\s*\*{0,2}\s*head_sha\s*\*{0,2}\s*[:：]') { continue }
        if ($candidateText -notmatch '(?im)^\s*[-*]*\s*\*{0,2}\s*(?:MR|标题|链接)\s*\*{0,2}\s*[:：]') { continue }
        if ($Normalize -and $candidateReport.FullName -ne $panelReportPath) {
            try {
                Copy-Item -LiteralPath $candidateReport.FullName -Destination $panelReportPath -Force
            } catch {
                # 规范化失败不能丢掉已识别到的真实报告，继续按原文件返回。
            }
        }
        return $candidateReport
    }
    return $null
}

function Test-ReviewReportIsFinal {
    <#
    .SYNOPSIS
        判断已落盘报告是「最终结论」还是「进行中」中间版本。
    .DESCRIPTION
        模型按增量落盘要求会先写 outcome 标注「未完成，进行中」的中间版本，收尾时改成最终结论。
        硬预算强杀时不能一律当作中断版本：若 outcome 已不含「进行中/未完成」，说明审查已完成，
        只是模型没来得及做评论/记录/通知等交付步骤（实测 MR !41530 2026-10-13 18:13 轮）。
        这里按 outcome 内容判定，避免把完整报告误标成半成品。
    .PARAMETER ReportPath
        报告路径。
    .RETURN
        $true = 最终结论；$false = 中间版本或无法判定（读取失败/无 outcome）。
    #>
    param([Parameter(Mandatory)] [string]$ReportPath)

    if (-not (Test-Path -LiteralPath $ReportPath -PathType Leaf)) { return $false }
    try {
        $text = Get-Content -LiteralPath $ReportPath -Raw -Encoding utf8
    } catch {
        return $false
    }
    # 结论落盘有多种格式：`- outcome: xxx` 行内式、`**outcome：xxx**` 加粗式（实测 MR !41316）、
    # `### outcome` 标题式（实测 MR !41405）、中文 `- 结论：xxx` / `## 结论` 式（实测 MR !40482 / !41236）。
    # 行内式优先；未命中再按标题式取其后的正文（到下一个标题为止）。
    $outcomeMatch = [regex]::Match($text, '(?im)^\s*[-*]*\s*\*{0,2}\s*(?:outcome|结论)\s*\*{0,2}\s*[:：]\s*(.+?)\s*\*{0,2}\s*$')
    if ($outcomeMatch.Success) {
        $outcomeText = $outcomeMatch.Groups[1].Value
    } else {
        $headingMatch = [regex]::Match($text, '(?im)^\s*#{1,6}\s*(?:outcome|结论)\s*$')
        if (-not $headingMatch.Success) { return $false }
        $afterHeading = $text.Substring($headingMatch.Index + $headingMatch.Length)
        $nextHeading = [regex]::Match($afterHeading, '(?m)^\s*#{1,6}\s*\S')
        $outcomeText = if ($nextHeading.Success) { $afterHeading.Substring(0, $nextHeading.Index) } else { $afterHeading }
    }
    # 中间版本固定带「进行中/未完成」；命中即视为未完成，交由截断标记处理。
    if ($outcomeText -match '进行中|未完成') { return $false }
    return $true
}

function Add-ReviewTimeoutTruncationMark {
    <#
    .SYNOPSIS
        给硬预算强杀前已落盘的报告补显式「被截断」标记。
    .DESCRIPTION
        模型被硬预算强杀时，若已按增量落盘要求写出报告，该报告只是中断版本。
        这里在正文末尾追加截断说明，并把 outcome 行改写为「审查未完成」，
        避免半成品被面板与后续复查当成最终结论。重复调用只补一次。
    .PARAMETER ReportPath
        已落盘的报告路径。
    .PARAMETER MirrorPath
        面板约定的报告副本路径；为空或与 ReportPath 相同时只改原文。
    .PARAMETER HardTimeoutMinutes
        本轮硬预算分钟数，写入说明。
    .PARAMETER LogPath
        runner 日志路径，供标记失败时记录。
    .RETURN
        报告路径（标记写入失败时原样返回，不阻断兜底流程）。
    #>
    param(
        [Parameter(Mandatory)] [string]$ReportPath,
        # 面板按 mr-<iid>-review.md 建索引；Resolve-FreshReviewReport -Normalize 可能已把
        # 报告复制成该名字，标记必须同时落到副本上，否则面板读到的仍是无标记版本。
        [string]$MirrorPath = '',
        [Parameter(Mandatory)] [int]$HardTimeoutMinutes,
        [string]$Reason = '',
        [string]$LogPath = ''
    )

    if (-not (Test-Path -LiteralPath $ReportPath -PathType Leaf)) {
        return $ReportPath
    }
    $stopReason = if ([string]::IsNullOrWhiteSpace($Reason)) {
        "本轮被 $HardTimeoutMinutes 分钟硬预算强制结束"
    } else {
        $Reason
    }
    $marker = "> $stopReason，以下内容为中断时的进行中版本，未经完整审查，不得作为最终结论。"
    try {
        $content = Get-Content -LiteralPath $ReportPath -Raw -Encoding utf8
        if ($content -match [regex]::Escape($marker)) {
            if (-not [string]::IsNullOrWhiteSpace($MirrorPath) -and $MirrorPath -ne $ReportPath) {
                [System.IO.File]::WriteAllText($MirrorPath, $content, [System.Text.UTF8Encoding]::new($false))
            }
            return $ReportPath
        }
        # outcome / 结论 行改写为未完成，保持面板与报告自述一致。
        # 兼容 `- outcome:`、`**outcome：**`（实测 !41316）、`- 结论：`（实测 !40482）三种写法，加粗结尾 `**` 原样保留。
        $unfinishedText = '审查未完成（' + $stopReason + '，报告为中断版本）'
        $content = [regex]::Replace($content, '(?im)^(\s*[-*]*\s*\*{0,2}\s*outcome\s*\*{0,2}\s*[:：])(.*?)(\*{0,2})\s*$', ('$1 ' + $unfinishedText + '$3'))
        $content = [regex]::Replace($content, '(?im)^(\s*[-*]*\s*\*{0,2}\s*结论\s*\*{0,2}\s*[:：])(.*?)(\*{0,2})\s*$', ('$1 ' + $unfinishedText + '$3'))
        $content = $content.TrimEnd() + "`r`n`r`n" + $marker + "`r`n"
        [System.IO.File]::WriteAllText($ReportPath, $content, [System.Text.UTF8Encoding]::new($false))
        if (-not [string]::IsNullOrWhiteSpace($MirrorPath) -and $MirrorPath -ne $ReportPath) {
            [System.IO.File]::WriteAllText($MirrorPath, $content, [System.Text.UTF8Encoding]::new($false))
        }
    } catch {
        if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
            try {
                "[$((Get-Date).ToString('o'))] 报告截断标记写入失败：$($_.Exception.Message)" |
                    Add-Content -LiteralPath $LogPath -Encoding utf8
            } catch {
                # 标记失败不能覆盖兜底流程。
            }
        }
    }
    return $ReportPath
}

function Write-ReviewTimeoutFallbackReport {
    <#
    .SYNOPSIS
        模型被硬预算强制结束、或未产出报告时，用预采集产物落一份兜底报告。
    .DESCRIPTION
        兜底报告保证面板 15 分钟内一定有可见结论，并显式标注“未完成人工级验证”，
        避免把未审完的结果伪装成审核通过。报告字段与正常报告对齐，面板可直接索引。
    .PARAMETER PrefetchItem
        Invoke-MrContextPrefetch 返回的单 MR 条目。
    .PARAMETER ReviewRoot
        报告根目录（mr-auto-review）。
    .PARAMETER ElapsedMinutes
        本轮已耗时分钟数，写进报告便于事后核对。
    .PARAMETER Reason
        兜底原因文案。
    #>
    param(
        [Parameter(Mandatory)] [object]$PrefetchItem,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [Parameter(Mandatory)] [int]$ElapsedMinutes,
        [Parameter(Mandatory)] [string]$Reason
    )

    $iid = [int]$PrefetchItem.iid
    $reportDirectory = Join-Path $ReviewRoot ("mr-{0}" -f $iid)
    New-Item -ItemType Directory -Path $reportDirectory -Force | Out-Null
    $reportPath = Join-Path $reportDirectory ("mr-{0}-review.md" -f $iid)

    $title = if ([string]::IsNullOrWhiteSpace([string]$PrefetchItem.title)) { '（标题未采集到）' } else { [string]$PrefetchItem.title }
    $headSha = if ([string]::IsNullOrWhiteSpace([string]$PrefetchItem.head_sha)) { '未知' } else { [string]$PrefetchItem.head_sha }

    $builder = [System.Text.StringBuilder]::new()
    # 正常退出但未产出报告时不是“超时”，标题和正文都应如实说明，避免面板误读。
    $fallbackKind = if ($Reason -match '超时|硬预算') { '超时兜底' } else { '未完成兜底' }
    [void]$builder.AppendLine("# MR !$iid 代码审查报告（$fallbackKind）")
    [void]$builder.AppendLine()
    [void]$builder.AppendLine("- outcome: 审查未完成（$Reason）")
    [void]$builder.AppendLine("- scope: MR !$iid / $title / $($PrefetchItem.files) 文件 +$($PrefetchItem.added)-$($PrefetchItem.removed)")
    [void]$builder.AppendLine("- MR：$title")
    [void]$builder.AppendLine("- head_sha: $headSha")
    [void]$builder.AppendLine('- author: 见 MR 页面')
    [void]$builder.AppendLine("- MR 链接: $($PrefetchItem.web_url)")
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## findings')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('本轮未完成人工级验证，以下是预采集阶段识别出的高风险文件，需要下一轮重新审查或人工复核：')
    [void]$builder.AppendLine()
    if (@($PrefetchItem.high_risk).Count -gt 0) {
        foreach ($risk in @($PrefetchItem.high_risk | Select-Object -First 10)) {
            [void]$builder.AppendLine("- [待确认] $($risk.path) 风险分 $($risk.risk_score)（+$($risk.added)-$($risk.removed)）[$($risk.labels)]")
        }
    } else {
        [void]$builder.AppendLine('- 预采集未产出高风险文件清单。')
    }
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## verification')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('- 审查基准: C:\workspace\your-repo（只读；未跑构建；未动 worktree）')
    [void]$builder.AppendLine("- 已看: runner 预采集产物（signal.diff $($PrefetchItem.signal_diff_lines) 行、full.diff、head 快照）")
    [void]$builder.AppendLine("- 未看/限制: 本轮耗时 $ElapsedMinutes 分钟触发 $Reason，模型未完成审查；未读禅道、未做调用链证明、未编译。")
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## chain_check')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('未证明（本轮超时）。')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('## next step')
    [void]$builder.AppendLine()
    [void]$builder.AppendLine('- 下一轮巡检会自动重新捞起该 MR（超时不计入退避）；如持续超时请人工审查。')

    [System.IO.File]::WriteAllText($reportPath, $builder.ToString(), [System.Text.UTF8Encoding]::new($false))
    return $reportPath
}

function Ensure-ReviewRecordForIid {
    <#
    .SYNOPSIS
        模型漏写 reviewed_state.json 的 records 时，由 runner 补一条最小记录。
    .DESCRIPTION
        records 由模型在收尾时写入（见 prompt 规则 12），预筛用它判断「该 head_sha 是否
        审过」，从而把本轮识别成「问题解决后复查」而不是「首次审查」。实测 MR !41324 模型
        误以为 runner 会写，整轮成功但 records 没落盘：复查会丢掉上一份报告与已有评论的核对，
        面板报告列表也缺这条记录。
        这里只在「本轮确有新报告、且该 iid+head_sha 不在 records」时补最小记录，
        不覆盖模型已写的完整记录；状态文件不可读时直接跳过，不新建。
    .PARAMETER Prefetch
        Invoke-MrContextPrefetch 的返回结果。
    .PARAMETER ReviewRoot
        报告根目录（mr-auto-review）。
    .PARAMETER StartedAt
        本轮开始时刻，用于判断报告是否为本轮产物。
    .PARAMETER LogPath
        runner 日志路径。
    .PARAMETER OnlyFinal
        只给「已写出最终结论」的报告补记录。硬超时分支必须启用：报告仍是「进行中」时补记录会让
        下一轮预筛把该 head_sha 当成已审、配合旧评论造成假跳过，把没审完的版本永久漏掉。
        正常退出分支不启用（沿用既有语义，只要求有本轮报告）。
    .PARAMETER ForceIids
        强制补记录的 iid 列表：这些 MR 的「进行中」报告不满足 OnlyFinal，但 runner 交付兜底已把行评论
        真正发出去，产出已交付，必须补记录，否则下一轮预筛因 records 缺失把同一 head_sha 再捞一次
        （实测 MR !41530 2026-10-13 兜底补发 6 条评论后 records 仍为空）。
    #>
    param(
        [Parameter(Mandatory)] [object]$Prefetch,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [Parameter(Mandatory)] [datetime]$StartedAt,
        [string]$LogPath = '',
        [switch]$OnlyFinal,
        [int[]]$ForceIids = @()
    )

    $missing = [System.Collections.Generic.List[object]]::new()
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        if (-not $item.prefetch_ok) { continue }
        $iid = [int]$item.iid
        $headSha = [string]$item.head_sha
        if ($iid -le 0 -or [string]::IsNullOrWhiteSpace($headSha)) { continue }
        $report = Resolve-FreshReviewReport -Iid $iid -ReviewRoot $ReviewRoot -StartedAt $StartedAt
        if ($null -eq $report) { continue }
        # 硬超时分支只给最终结论报告补记录，避免把「进行中」半成品标成已审（见 OnlyFinal 说明）。
        # 例外：runner 交付兜底已把该 head_sha 的行评论真正发出去时（$ForceIids 命中），审查产出已交付，
        # 必须补记录，否则下一轮预筛因 records 缺失把同一 head_sha 再捞一次（实测 MR !41530 2026-10-13）。
        $forced = ($ForceIids -contains $iid)
        $isFinalReport = Test-ReviewReportIsFinal -ReportPath $report.FullName
        if ($OnlyFinal -and -not $forced -and -not $isFinalReport) { continue }
    $mrDir = Join-Path $ReviewRoot ("mr-{0}" -f $iid)
    $coveragePath = Join-Path $mrDir ("mr-{0}-coverage.json" -f $iid)
    $coverageComplete = $false
    $coverageFingerprint = ''
        $coverageIdentity = $item.review_identity
        $coverageSnapshotFingerprint = [string]$item.snapshot_fingerprint
    $reviewedUnitIds = @()
    $remainingUnitIds = @()
    if (Test-Path -LiteralPath $coveragePath -PathType Leaf) {
        try {
            $coveragePayload = Get-Content -LiteralPath $coveragePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
            $coverageHead = [string](Get-PrefetchField -Item $coveragePayload -Name 'head_sha')
            $coverageIid = [string](Get-PrefetchField -Item $coveragePayload -Name 'iid')
            $coverageComplete = [bool](Get-PrefetchField -Item $coveragePayload -Name 'coverage_complete') -and $coverageHead -eq $headSha -and $coverageIid -eq [string]$iid
            $coverageFingerprint = [string](Get-PrefetchField -Item $coveragePayload -Name 'prefetch_fingerprint')
                if ($null -eq $coverageIdentity) {
                    $coverageIdentity = Get-PrefetchField -Item $coveragePayload -Name 'review_identity'
                }
                if ([string]::IsNullOrWhiteSpace($coverageSnapshotFingerprint)) {
                    $coverageSnapshotFingerprint = [string](Get-PrefetchField -Item $coveragePayload -Name 'snapshot_fingerprint')
                }
            $reviewedUnitIds = @(Get-PrefetchField -Item $coveragePayload -Name 'reviewed_unit_ids')
            $remainingUnitIds = @(Get-PrefetchField -Item $coveragePayload -Name 'remaining_unit_ids')
        } catch {
            $coverageComplete = $false
        }
    }
        $missing.Add([pscustomobject]@{
            iid = $iid
            head_sha = $headSha
            title = [string]$item.title
            report_path = $report.FullName
            forced = $forced
            is_final = [bool]$isFinalReport
        coverage_path = $coveragePath
        coverage_complete = [bool]$coverageComplete
        coverage_manifest_fingerprint = $coverageFingerprint
            review_identity = $coverageIdentity
            snapshot_fingerprint = $coverageSnapshotFingerprint
        quick_context_path = [string]$item.quick_context_path
        reviewed_unit_ids = @($reviewedUnitIds)
        remaining_unit_ids = @($remainingUnitIds)
        findings_delivered = if ($forced) { $true } else { $null }
        })
    }
    if ($missing.Count -eq 0) { return @() }

    $state = $null
    if (Test-Path -LiteralPath $reviewedStatePath -PathType Leaf) {
        try {
            $state = Get-Content -LiteralPath $reviewedStatePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
        } catch {
            $state = $null
        }
    }
    if ($null -eq $state) {
        # 状态文件缺失/损坏时不新建：宁可下轮重审，也不覆盖预筛与模型写入的其它字段。
        if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
            "[$((Get-Date).ToString('o'))] 跳过 records 兜底补写：reviewed_state.json 不可读。" | Add-Content -LiteralPath $LogPath -Encoding utf8
        }
        return @()
    }
    # Set-StrictMode 下访问不存在的属性会抛异常；records 可能是数组、也可能是缺失字段。
    $existingRecords = Get-PrefetchField -Item $state -Name 'records'
    if ($null -eq $existingRecords) {
        $state | Add-Member -NotePropertyName records -NotePropertyValue @() -Force
        $existingRecords = @()
    }
    $existing = @{}
    $prevIncompleteRounds = @{}
    foreach ($record in @($existingRecords)) {
        if ($null -eq $record) { continue }
        $recordIid = Get-PrefetchField -Item $record -Name 'iid'
        $recordHead = Get-PrefetchField -Item $record -Name 'head_sha'
        $recordIdentity = Get-PrefetchField -Item $record -Name 'review_identity'
        $recordVersionKey = if ($null -ne $recordIdentity) { [string]$recordIdentity.version_key } else { '' }
        if ($null -eq $recordIid -or $null -eq $recordHead) { continue }
        if (-not [string]::IsNullOrWhiteSpace($recordVersionKey)) {
            $roundsVal = 0
            try { $roundsVal = [int](Get-PrefetchField -Item $record -Name 'incomplete_recovery_rounds') } catch { $roundsVal = 0 }
            if (-not $prevIncompleteRounds.ContainsKey($recordVersionKey) -or $roundsVal -gt $prevIncompleteRounds[$recordVersionKey]) {
                $prevIncompleteRounds[$recordVersionKey] = $roundsVal
            }
        }
        # 仅完整审查记录参与去重；已有 runner 兜底/未完成记录时必须允许补成完整结论。
        $recordOutcome = [string](Get-PrefetchField -Item $record -Name 'outcome')
        $reviewState = [string](Get-PrefetchField -Item $record -Name 'review_state')
        $isRunnerFallback = ([bool](Get-PrefetchField -Item $record -Name 'runner_fallback')) -or
            ($recordOutcome -in @('record_missing_runner_fallback', 'review_timeout_comments_delivered_runner_fallback'))
        $isFreshModelIncomplete = $false
        if ($reviewState -eq 'incomplete' -and -not $isRunnerFallback) {
            try {
                $recAt = [DateTimeOffset]::Parse([string](Get-PrefetchField -Item $record -Name 'reviewed_at'))
                $startOffset = [DateTimeOffset]::new($StartedAt).AddMinutes(-1)
                if ($recAt -ge $startOffset) { $isFreshModelIncomplete = $true }
            } catch { }
        }
        $isIncomplete = ([bool](Get-PrefetchField -Item $record -Name 'review_incomplete')) -or
            $reviewState -eq 'incomplete' -or
            ([bool](Get-PrefetchField -Item $record -Name 'coverage_required') -and -not [bool](Get-PrefetchField -Item $record -Name 'coverage_complete')) -or
            ($reviewState -ne 'completed' -and (
                $recordOutcome -in @('record_missing_runner_fallback', 'review_timeout_comments_delivered_runner_fallback') -or
                $recordOutcome.StartsWith('review_timeout')
            ))
        # 本轮模型刚通过 finalize_review_record.py 写入的未完成分段记录，绝不能被兜底覆盖成空壳 fallback。
        if (-not $isIncomplete -or $isFreshModelIncomplete) {
            if (-not [string]::IsNullOrWhiteSpace($recordVersionKey)) {
                $existing[$recordVersionKey] = $true
            }
        }
    }
    $addedIids = [System.Collections.Generic.List[int]]::new()
    foreach ($entry in $missing) {
        $entryVersionKey = if ($null -ne $entry.review_identity) { [string]$entry.review_identity.version_key } else { '' }
        if (-not [string]::IsNullOrWhiteSpace($entryVersionKey) -and $existing.ContainsKey($entryVersionKey)) { continue }
        # 兜底记录只用于面板可见与追溯，不参与“已审过/已有评论不再审”的去重：
        # 模型未完成审查时写入 review_incomplete=true，预筛会把同一 head 重新捞起。
        # 交付兜底已发评论的 iid 用单独 outcome，便于区分「审完但没交付」与「兜底交付」。
        $recordOutcome = if ($entry.forced) { 'review_timeout_comments_delivered_runner_fallback' } else { 'record_missing_runner_fallback' }
        # 同一 iid+head 的旧“未完成”记录必须移除：否则新完整记录追加后，下一轮仍会
        # 因为历史 incomplete 记录把该 head 当成未审完，和本次结果语义冲突。
        $state.records = @($existingRecords | Where-Object {
            $recordIid = Get-PrefetchField -Item $_ -Name 'iid'
            $recordHead = Get-PrefetchField -Item $_ -Name 'head_sha'
            $existingIdentity = Get-PrefetchField -Item $_ -Name 'review_identity'
            $existingVersionKey = if ($null -ne $existingIdentity) { [string]$existingIdentity.version_key } else { '' }
            -not (
                $null -ne $recordIid -and $null -ne $recordHead -and
                [int]$recordIid -eq [int]$entry.iid -and
                [string]$existingVersionKey -eq $entryVersionKey -and -not [string]::IsNullOrWhiteSpace($entryVersionKey) -and
                (
                    [bool](Get-PrefetchField -Item $_ -Name 'review_incomplete') -or
                    [string](Get-PrefetchField -Item $_ -Name 'review_state') -eq 'incomplete' -or
                    (
                        [string](Get-PrefetchField -Item $_ -Name 'review_state') -ne 'completed' -and (
                            [string](Get-PrefetchField -Item $_ -Name 'outcome') -in @('record_missing_runner_fallback', 'review_timeout_comments_delivered_runner_fallback') -or
                            [string](Get-PrefetchField -Item $_ -Name 'outcome').StartsWith('review_timeout')
                        )
                    )
                )
            )
        }) + [pscustomobject]@{
            project = 'group/your-repo'
            iid = [int]$entry.iid
            head_sha = [string]$entry.head_sha
            reviewed_at = [DateTimeOffset]::Now.ToString('o')
            outcome = $recordOutcome
            comments_delivered_by_runner = [bool]$entry.forced
            severity = [pscustomobject]@{ critical = 0; high = 0; medium = 0; low = 0 }
            line_comments_added = 0
            line_comments_skipped = 0
            line_comments_failed = 0
            uncommentable_findings = 0
            summary_comments_added = 0
            approved = $false
            dingtalk_notified = $false
            compiled = $false
            tests_run = $false
            report_path = [string]$entry.report_path
            quick_context_path = ''
            approval_action_invoked = $false
            title = [string]$entry.title
            runner_fallback = $true
        coverage_required = $true
        coverage_complete = [bool]$entry.coverage_complete
        coverage_path = [string]$entry.coverage_path
        coverage_manifest_fingerprint = [string]$entry.coverage_manifest_fingerprint
        review_identity = $entry.review_identity
        snapshot_fingerprint = [string]$entry.snapshot_fingerprint
        reviewed_unit_ids = @($entry.reviewed_unit_ids)
        remaining_unit_ids = @($entry.remaining_unit_ids)
        findings_delivered = $entry.findings_delivered
            # 完整报告优先；只有报告仍是“进行中/未完成”时才标记 incomplete，
            # 避免把模型漏写 records 的完整审查误当成下一轮可重审。
        review_state = if ($entry.is_final -and $entry.coverage_complete) { 'completed' } else { 'incomplete' }
        review_incomplete = -not ([bool]$entry.is_final -and [bool]$entry.coverage_complete)
        incomplete_recovery_rounds = if ($entry.is_final -and $entry.coverage_complete) { 0 } elseif ($prevIncompleteRounds.ContainsKey($entryVersionKey)) { [int]$prevIncompleteRounds[$entryVersionKey] + 1 } else { 1 }
        }
        $addedIids.Add([int]$entry.iid)
    }
    if ($addedIids.Count -eq 0) { return @() }
    Write-JsonUtf8NoBom -Path $reviewedStatePath -Value $state
    if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
        "[$((Get-Date).ToString('o'))] 模型未写 records，runner 已补最小记录：$($addedIids.ToArray() -join ',')" | Add-Content -LiteralPath $LogPath -Encoding utf8
    }
    return @($addedIids.ToArray())
}

function Invoke-PythonCapture {
    <#
    .SYNOPSIS
        同步执行一次 python 调用并回收 stdout/stderr/退出码（供交付兜底复用）。
    .DESCRIPTION
        与 Invoke-CandidateEligibilityRecheck 同一套 ProcessStartInfo 用法：必须用
        ArgumentList 传参（避免路径含空格/中文被拆开），异步读走 stdout/stderr 防止管道阻塞，
        超时直接杀进程树并返回 ExitCode=-1，绝不把 runner 挂死。
    .PARAMETER PythonExe
        Python 解释器绝对路径。
    .PARAMETER Arguments
        传给 python 的完整参数数组（不含解释器本身）。
    .PARAMETER TimeoutSeconds
        最长执行时间。
    #>
    param(
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]]$Arguments,
        [int]$TimeoutSeconds = 120
    )

    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $PythonExe
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $startInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    foreach ($argument in @($Arguments)) { [void]$startInfo.ArgumentList.Add([string]$argument) }

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) { throw "无法启动 python：$PythonExe" }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            try { $process.Kill($true) } catch { }
            return [pscustomobject]@{ ExitCode = -1; Stdout = ''; Stderr = "python 调用超过 $TimeoutSeconds 秒未结束，已强制结束"; TimedOut = $true }
        }
        return [pscustomobject]@{
            ExitCode = $process.ExitCode
            Stdout = $stdoutTask.GetAwaiter().GetResult()
            Stderr = $stderrTask.GetAwaiter().GetResult()
            TimedOut = $false
        }
    } finally {
        $process.Dispose()
    }
}

function Invoke-ReviewFinalCallResume {
    <#
    .SYNOPSIS
        硬超时强杀后，用 `codex exec resume <thread_id>` 追加一次收尾轮，把「立即交付」真正送达模型。
    .DESCRIPTION
        原先 runner 在剩余 150 秒只往自己的日志写一条收尾提醒；模型由 Start-Process 一次性喂 prompt，
        运行中收不到任何注入（实测 2026-10-13 20:33 轮 !41530：报告未定稿被强杀，提醒形同虚设）。
        实测结论：首轮去掉 --ephemeral 后会话会落盘，被强杀的会话可以 `codex exec resume` 续跑，
        且续跑会继承首轮的沙箱与工作目录、保留全部已取证上下文。
        因此这里在强杀后追加一轮「只收尾、不再取证」的短会话，让模型带着已有证据写最终结论并交付。
        续跑失败或超时不阻断主流程：外层仍会走兜底报告 / 交付兜底 / records 兜底。
    .PARAMETER ThreadId
        首轮会话 id（从 CLI 的 thread.started 事件捕获）。
    .PARAMETER CodexExe
        Codex CLI 绝对路径。
    .PARAMETER WorkingDirectory
        续跑工作目录（与首轮一致）。
    .PARAMETER PromptText
        收尾指令正文；由本函数写入临时文件后重定向给 CLI。
    .PARAMETER PromptPath
        收尾指令落盘路径。
    .PARAMETER OutputPath
        续跑 stdout（JSONL）落盘路径，便于事后排查。
    .PARAMETER ErrorPath
        续跑 stderr 落盘路径。
    .PARAMETER LastMessagePath
        续跑最终消息落盘路径。
    .PARAMETER ExtraArgs
        额外的 CLI 参数（模型 / 推理档位覆盖，与首轮保持一致）。
    .PARAMETER TimeoutSeconds
        续跑最长执行时间；到点杀进程并返回失败，绝不拖垮整轮。
    .PARAMETER LogPath
        runner 日志路径。
    .RETURN
        $true = 续跑正常结束（exit=0）；$false = 未执行 / 超时 / 失败。
    #>
    param(
        [Parameter(Mandatory)] [string]$ThreadId,
        [Parameter(Mandatory)] [string]$CodexExe,
        [Parameter(Mandatory)] [string]$WorkingDirectory,
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$PromptText,
        [Parameter(Mandatory)] [string]$PromptPath,
        [Parameter(Mandatory)] [string]$OutputPath,
        [Parameter(Mandatory)] [string]$ErrorPath,
        [Parameter(Mandatory)] [string]$LastMessagePath,
        [AllowEmptyCollection()] [string[]]$ExtraArgs = @(),
        [int]$TimeoutSeconds = 300,
        [string]$LogPath = ''
    )

    if ([string]::IsNullOrWhiteSpace($ThreadId)) { return $false }
    # 收尾指令写文件后重定向，与首轮一致：避免命令行超长、避免中文被拆开。
    [System.IO.File]::WriteAllText($PromptPath, $PromptText, [System.Text.UTF8Encoding]::new($false))
    # resume 子命令不接受 --sandbox（实测报错），只能用 --dangerously-bypass-approvals-and-sandbox；
    # 实测续跑会继承首轮的 danger-full-access 与工作目录，能继续写报告目录与执行 git。
    $arguments = @(
        'exec', 'resume',
        '--skip-git-repo-check',
        '--dangerously-bypass-approvals-and-sandbox',
        '-c', 'memories.generate_memories=false',
        '--json',
        '--output-last-message', $LastMessagePath
    ) + @($ExtraArgs) + @($ThreadId, '-')

    $process = $null
    try {
        $process = Start-Process -FilePath $CodexExe -ArgumentList $arguments `
            -RedirectStandardInput $PromptPath -RedirectStandardOutput $OutputPath -RedirectStandardError $ErrorPath `
            -WorkingDirectory $WorkingDirectory -NoNewWindow -PassThru
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            try { $process.Kill($true) } catch { }
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] 收尾续跑超过 $TimeoutSeconds 秒未结束，已强制结束（thread $ThreadId）。" |
                    Add-Content -LiteralPath $LogPath -Encoding utf8
            }
            return $false
        }
        return ($process.ExitCode -eq 0)
    } catch {
        if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
            "[$((Get-Date).ToString('o'))] 收尾续跑失败：$($_.Exception.Message)" |
                Add-Content -LiteralPath $LogPath -Encoding utf8
        }
        return $false
    } finally {
        if ($null -ne $process) { $process.Dispose() }
    }
}

function Clear-AutoReviewSession {
    <#
    .SYNOPSIS
        删除本轮自动审查留下的 Codex 会话文件，避免污染用户侧栏与会话历史。
    .DESCRIPTION
        去掉 --ephemeral 是为了让硬超时后能 resume 续跑，副作用是会话会落到
        $CODEX_HOME/sessions 并出现在用户历史里。这里在整轮结束（finally）按 id 删除，
        兼顾「可续跑」与「不留残留」；删除失败只记日志，不影响审查结果。
    .PARAMETER ThreadIds
        待删除的会话 id 列表。
    .PARAMETER CodexExe
        Codex CLI 绝对路径。
    .PARAMETER LogPath
        runner 日志路径（可空）。
    #>
    param(
        [AllowEmptyCollection()] [string[]]$ThreadIds = @(),
        [string]$CodexExe = '',
        [string]$LogPath = ''
    )

    if ([string]::IsNullOrWhiteSpace($CodexExe)) { return }
    foreach ($threadId in @($ThreadIds)) {
        if ([string]::IsNullOrWhiteSpace($threadId)) { continue }
        try {
            # --force：非交互环境下必须显式确认，且参数必须是 UUID（本处即会话 id）。
            # 最多尝试 2 次：CLI 退出后会话文件偶有延迟落盘，第一次删除后仍存在时再删一次。
            $sessionsRoot = Join-Path (Join-Path $env:USERPROFILE '.codex') 'sessions'
            $deleteExit = $null
            for ($attempt = 1; $attempt -le 2; $attempt++) {
                $deleteProcess = Start-Process -FilePath $CodexExe -ArgumentList @('delete', '--force', $threadId) -NoNewWindow -PassThru -Wait
                $deleteExit = $deleteProcess.ExitCode
                $remaining = @()
                if (Test-Path -LiteralPath $sessionsRoot -PathType Container) {
                    try { $remaining = @([System.IO.Directory]::GetFiles($sessionsRoot, "*$threadId*", [System.IO.SearchOption]::AllDirectories)) } catch { $remaining = @() }
                }
                if ($remaining.Count -eq 0) { break }
            }
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                $remainingText = if ($remaining.Count -gt 0) { "，仍有 $($remaining.Count) 个残留文件" } else { '' }
                "[$((Get-Date).ToString('o'))] 已清理自动审查会话 $threadId（exit=$deleteExit$remainingText）。" |
                    Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        } catch {
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] 清理自动审查会话 $threadId 失败：$($_.Exception.Message)" |
                    Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        }
    }
}

function Update-ReviewReportSuppression {
    param($Prefetch, [string]$ReviewRoot, [datetime]$StartedAt, [string]$PythonExe, [string]$ScriptPath, [string]$LogPath)

    foreach ($item in $Prefetch.Values) {
        try {
            $iid = [int](Get-PrefetchField -Item $item -Name 'iid')
            $identity = Get-PrefetchField -Item $item -Name 'review_identity'
            $version = [string](Get-PrefetchField -Item $identity -Name 'version_key')
            $snapshot = [string](Get-PrefetchField -Item $item -Name 'snapshot_fingerprint')
            if (-not ($version -and $snapshot)) { continue }
            $coverage = Join-Path $ReviewRoot "mr-$iid/mr-$iid-coverage.json"
            if (-not (Test-Path -LiteralPath $coverage -PathType Leaf)) { continue }
            $report = Resolve-FreshReviewReport -Iid $iid -ReviewRoot $ReviewRoot -StartedAt $StartedAt -Normalize
            if ($null -eq $report -or -not (Test-ReviewReportIsFinal -ReportPath $report.FullName)) { continue }
            $result = Invoke-PythonCapture -PythonExe $PythonExe -Arguments @('-X', 'utf8', $ScriptPath, '--coverage', $coverage, '--report', $report.FullName,
                '--expected-version-key', $version, '--expected-snapshot-fingerprint', $snapshot, '--started-at', $StartedAt.ToString('o')) -TimeoutSeconds 15
            if ($result.ExitCode -ne 0) { throw "忽略筛选未执行（exit=$($result.ExitCode)）" }
        } catch {
            "[$((Get-Date).ToString('o'))] MR 报告忽略筛选未完成：$($_.Exception.Message)" | Add-Content -LiteralPath $LogPath -Encoding utf8
        }
    }
}

function Invoke-ReviewDeliveryFallback {
    <#
    .SYNOPSIS
        模型已写出 comments.json 却没交付时，由 runner 补发代码行评论。
    .DESCRIPTION
        实测 MR !41530（2026-10-13 三轮超时）：模型已把完整 findings 写进 mr-<iid>-comments.json
        （字段齐全、行号都落在 commentable_lines 内），却因 14 分钟硬预算被强杀，一条评论没发；
        下一轮预筛因「无自动评论」把同一 head_sha 反复重审，作者始终拿不到反馈。
        这里在模型退出后兜底补发，只做「代码行评论」这一项：
          - 只认本轮（StartedAt 之后）新写的 comments.json，避免把上一轮候选当本轮交付；
          - 只比较本次运行前后的自动评论增量：已解决复查允许旧评论存在，但不能重复贴本轮评论；
          - 复用模型自己写的 comments.json（--require-detail 已保证四要素齐全）。
        钉钉通知与总结评论仍由模型负责，runner 不代发，避免外部消息重复。
    .PARAMETER Prefetch
        预采集结果。
    .PARAMETER ReviewRoot
        报告根目录（mr-auto-review）。
    .PARAMETER StartedAt
        本轮开始时刻，只认本轮新写的 comments.json。
    .PARAMETER PythonExe
        Python 解释器绝对路径。
    .PARAMETER CommentScriptPath
        gitlab_comment.py 路径。
    .PARAMETER CheckScriptPath
        check_reviewed_head.py 路径（只读统计 MR 已有自动评论）。
    .PARAMETER ConfigPath
        gitlab-mr-review 的 config.ini。
    .PARAMETER TimeoutSeconds
        单次 python 调用超时。
    .PARAMETER LogPath
        runner 日志路径。
    .RETURN
        实际补发成功的 iid 列表。
    #>
    param(
        [Parameter(Mandatory)] [object]$Prefetch,
        [Parameter(Mandatory)] [string]$ReviewRoot,
        [Parameter(Mandatory)] [datetime]$StartedAt,
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$CommentScriptPath,
        [Parameter(Mandatory)] [string]$CheckScriptPath,
        [string]$RecheckScriptPath = '',
        [string]$ConfigPath = '',
        [int]$TimeoutSeconds = 120,
        [string]$LogPath = ''
    )

    $deliveredIids = [System.Collections.Generic.List[int]]::new()
    if ([string]::IsNullOrWhiteSpace($PythonExe) -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { return @() }
    if (-not (Test-Path -LiteralPath $CommentScriptPath -PathType Leaf)) { return @() }

    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        $iid = [int]$item.iid
        if ($iid -le 0) { continue }
        $mrUrl = [string]$item.web_url
        if ([string]::IsNullOrWhiteSpace($mrUrl)) { continue }
        # 目录与文件名分两步拼，避免 Join-Path 嵌套写错导致拼出的路径不存在（实测本轮因此漏判）。
        $mrDir = Join-Path $ReviewRoot ("mr-{0}" -f $iid)
        $commentsPath = Join-Path $mrDir ("mr-{0}-comments.json" -f $iid)
        if (-not (Test-Path -LiteralPath $commentsPath -PathType Leaf)) {
            # 2026-10-14 增强：缺失 comments.json 有两种情况，必须区分并告警，不能静默跳过。
            # 实测 MR !41578（16:02 轮）走了 pass，runner 只写「未找到本轮 comments.json，跳过」，
            # 事后无法判断「模型认为无需评论」还是「模型漏写产出物」。
            # 判定口径：报告 outcome 若显示存在严重/高/中风险（即应当有行评论），却缺 comments.json，
            # 视为交付缺口，日志打「交付缺口」并计入本轮告警；纯低风险 / pass 才允许按「无评论」跳过。
            $reportPathForWarn = Join-Path $mrDir ("mr-{0}-review.md" -f $iid)
                $coveragePathForWarn = Join-Path $mrDir ("mr-{0}-coverage.json" -f $iid)
                $coverageBlockingFindings = @()
                $coverageCommentableBlocking = @()
                if (Test-Path -LiteralPath $coveragePathForWarn -PathType Leaf) {
                    try {
                        $coverageForWarn = Get-Content -LiteralPath $coveragePathForWarn -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
                        $coverageBlockingFindings = @($coverageForWarn.findings | Where-Object { $_.level -in @('critical', 'high', 'medium') })
                        $coverageCommentableBlocking = @($coverageBlockingFindings | Where-Object { $_.commentable -ne $false })
                    } catch { }
                }
                $coverageOnlyUncommentable = $coverageBlockingFindings.Count -gt 0 -and $coverageCommentableBlocking.Count -eq 0
            $reportSaysCommentsExpected = $false
            if (Test-Path -LiteralPath $reportPathForWarn -PathType Leaf) {
                try {
                    $reportTextForWarn = [System.IO.File]::ReadAllText($reportPathForWarn)
                    # 口径：先剔除「无/未发现/没有 …风险」的否定片段，再匹配「中风险/高风险/严重 + 条数(>=1)」。
                    # 否则「未发现严重/高/中风险，仅 4 条低风险提示」会被误判成应有行评论（实测 MR !41578）。
                    # 2026-10-14 放宽：实测报告会用「中风险 1 个」「需要修复 1 个中风险项」两种写法，
                    # 只认「N 条」会漏判真缺口（!41316 / !41405 即此写法）；量词放宽到「条/个」，
                    # 并补一条「N 条/个 … 中风险」的镜像写法。两条都在剔除否定片段之后匹配，不引入误报。
                    $scrubbedReportText = $reportTextForWarn -replace '(无|未发现|没有|不存在)[^。\r\n]{0,12}?风险', ''
                    $reportSaysCommentsExpected = ($scrubbedReportText -match '(中风险|高风险|严重)[^0-9\r\n]{0,4}[1-9][0-9]*\s*[条个]') -or ($scrubbedReportText -match '[1-9][0-9]*\s*[条个]\s*[:：]?\s*(中风险|高风险|严重)')
                } catch { $reportSaysCommentsExpected = $false }
            }
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                if ($reportSaysCommentsExpected -and -not $coverageOnlyUncommentable) {
                    # 同时登记进本轮缺口清单，收尾写 run-status.json，面板才能提示（只写日志没人翻）。
                    if (-not $reviewDeliveryGapIids.Contains($iid)) { [void]$reviewDeliveryGapIids.Add($iid) }
                    "[$((Get-Date).ToString('o'))] MR !$iid 交付缺口：报告显示存在严重/高/中风险，但本轮没有 comments.json（$commentsPath），行评论可能未交付；若模型已自行发行评论可忽略，否则需人工补发。" | Add-Content -LiteralPath $LogPath -Encoding utf8
                } elseif ($coverageOnlyUncommentable) {
                    "[$((Get-Date).ToString('o'))] MR !$iid 发现已保留但不可行评论：结构化覆盖记录 $($coverageBlockingFindings.Count) 条中高风险，均无可评论新增行；不伪造评论、不计交付缺口。" | Add-Content -LiteralPath $LogPath -Encoding utf8
                } else {
                    "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底：未找到本轮 comments.json（$commentsPath），报告无中高风险，按无需评论处理。" | Add-Content -LiteralPath $LogPath -Encoding utf8
                }
            }
            continue
        }
        $commentsFile = Get-Item -LiteralPath $commentsPath
        if ($commentsFile.LastWriteTime -lt $StartedAt) { continue }
        try {
            $candidateComments = Get-Content -LiteralPath $commentsPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 50
        } catch {
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底：comments.json 解析失败，跳过（$($_.Exception.Message)）" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
            continue
        }
        # 模型产出的 comments.json 有两种形状：数组（正常）和 {"comments": [...]}（无意见时为 {"comments": []}）。
        # ConvertFrom-Json 对对象返回 PSCustomObject（不是 IDictionary），必须按属性存在性判断并
        # 归一成数组，否则 StrictMode 下对没有 level 属性的对象取 .level 会直接抛
        # 「The property 'level' cannot be found on this object」，把整轮交付兜底打断
        # （实测 2026-10-14 14:14:53 MR !41552 就是这样失败的）。
        $candidateList = @($candidateComments)
        if ($candidateList.Count -eq 1 -and $null -ne $candidateList[0].PSObject.Properties['comments']) {
            $candidateList = @($candidateList[0].comments)
        }
        $commentList = @($candidateList | Where-Object { $null -ne $_ -and $null -ne $_.PSObject.Properties['level'] })
        $commentCount = $commentList.Count
        if ($commentCount -le 0) { continue }
        # 只交付严重/高/中风险（2026-10-14 新增）：prompt 明确「仅低风险时不评论、直接 approve」，
        # 但模型自己写的 comments.json 有时把低风险也放进去（实测 MR !41530 的 6 条里含 1 条 low）。
        # 兜底补发时按级别过滤，避免 runner 绕过 prompt 规则把低风险也贴成行评论。
        $deliverLevels = @('critical', 'high', 'medium')
        $deliverComments = @($commentList | Where-Object { $deliverLevels -contains ([string]$_.level).ToLowerInvariant() })
        $postCommentsPath = $commentsPath
        if ($deliverComments.Count -eq 0) {
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底：$commentCount 条评论全部为低风险，按规则不评论、跳过补发。" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
            continue
        }
        if ($deliverComments.Count -lt $commentCount) {
            # 过滤后仍有可交付项：写一份过滤后的临时 comments 文件，原文件保持模型原样便于追溯。
            $postCommentsPath = Join-Path $mrDir ("mr-{0}-comments.deliver.json" -f $iid)
            try {
                $filteredJson = $deliverComments | ConvertTo-Json -Depth 50
                if ($deliverComments.Count -eq 1) { $filteredJson = '[' + $filteredJson + ']' }
                [System.IO.File]::WriteAllText($postCommentsPath, $filteredJson, [System.Text.UTF8Encoding]::new($false))
            } catch {
                # 写过滤文件失败时退回原文件，宁可多贴低风险也不漏交付。
                $postCommentsPath = $commentsPath
            }
        }

        # 若模型运行期间人工已在 GitLab 点击审查通过，不再强行补发评论到已批准的 MR 上。
        if (-not [string]::IsNullOrWhiteSpace($RecheckScriptPath) -and (Test-Path -LiteralPath $RecheckScriptPath -PathType Leaf)) {
            try {
                $recheckRes = Invoke-PythonCapture -PythonExe $PythonExe -Arguments @('-X', 'utf8', $RecheckScriptPath, '--iids', [string]$iid) -TimeoutSeconds $TimeoutSeconds
                if ($recheckRes.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($recheckRes.Stdout)) {
                    $recheckJson = $recheckRes.Stdout | ConvertFrom-Json -Depth 20
                    $skippedMatch = @($recheckJson.skipped | Where-Object { [int]$_.iid -eq $iid -and @($_.reasons) -contains 'current_version_reviewer_approved' })
                    if ($skippedMatch.Count -gt 0) {
                        if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                            "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底：审查期间当前版本已在 GitLab 点击审查通过，跳过补发评论。" | Add-Content -LiteralPath $LogPath -Encoding utf8
                        }
                        $deliveredIids.Add($iid)
                        continue
                    }
                }
            } catch {
                # 复核异常不阻断兜底路径
            }
        }

        # 幂等：只以本次运行前的自动评论数为基线，避免已解决复查被旧评论误判为已交付。
        $preReviewAutoCommentCount = [int](Get-PrefetchField -Item $item -Name 'auto_review_comment_count')
        $existingAutoCommentCount = -1
        try {
            $checkArgs = @('-X', 'utf8', $CheckScriptPath, '--mr-url', $mrUrl)
            if (-not [string]::IsNullOrWhiteSpace($ConfigPath) -and (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) { $checkArgs += @('--config', $ConfigPath) }
            $checkResult = Invoke-PythonCapture -PythonExe $PythonExe -Arguments $checkArgs -TimeoutSeconds $TimeoutSeconds
            if ($checkResult.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($checkResult.Stdout)) {
                $checkJson = $checkResult.Stdout | ConvertFrom-Json -Depth 20
                $existingAutoCommentCount = [int]$checkJson.auto_review_comment_count
            }
        } catch {
            # 读取失败按「未知」处理：下面仍会调用 gitlab_comment.py，其 --skip-existing 会兜一层。
        }
        if ($existingAutoCommentCount -gt $preReviewAutoCommentCount) {
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底：运行前 $preReviewAutoCommentCount 条、当前 $existingAutoCommentCount 条自动评论，检测到本轮已交付，跳过补发。" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
            continue
        }

        try {
            $postArgs = @('-X', 'utf8', $CommentScriptPath, '--mr-url', $mrUrl, '--comments-file', $postCommentsPath, '--require-detail')
            $postResult = Invoke-PythonCapture -PythonExe $PythonExe -Arguments $postArgs -TimeoutSeconds $TimeoutSeconds
            $tail = (@($postResult.Stdout -split "`r?`n") | Where-Object { $_.Trim() } | Select-Object -Last 2) -join ' | '
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底：补发 $($deliverComments.Count) 条评论（原 $commentCount 条），exit=$($postResult.ExitCode)，$tail" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
            if ($postResult.ExitCode -eq 0) { $deliveredIids.Add($iid) }
        } catch {
            if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                "[$((Get-Date).ToString('o'))] MR !$iid 交付兜底异常：$($_.Exception.Message)" | Add-Content -LiteralPath $LogPath -Encoding utf8
            }
        }
    }
    return @($deliveredIids.ToArray())
}

function Update-ReviewStateModelMetadata {
    <# 将本轮真实使用的模型和 GitLab 标题回写到新增审查记录，供报告列表回溯。 #>
    param(
        [Parameter(Mandatory)] [DateTimeOffset]$StartedAt,
        [Parameter(Mandatory)] [string]$RunId,
        [Parameter(Mandatory)] [string]$Model,
        [Parameter(Mandatory)] [string]$ReasoningEffort
    )

    $updatedIids = [System.Collections.Generic.List[int]]::new()
    if (-not (Test-Path -LiteralPath $reviewedStatePath -PathType Leaf)) {
        return $updatedIids.ToArray()
    }

    $state = Get-Content -LiteralPath $reviewedStatePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
    $titleByIid = @{}
    if (Test-Path -LiteralPath $filterResultPath -PathType Leaf) {
        try {
            $filterResult = Get-Content -LiteralPath $filterResultPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
            foreach ($mr in @($filterResult.mrs)) {
                if ($null -ne $mr.iid -and -not [string]::IsNullOrWhiteSpace([string]$mr.title)) {
                    $titleByIid[[string]$mr.iid] = [string]$mr.title
                }
            }
        } catch {
            # 标题仅用于报告展示，读取失败不能阻断审核状态落盘。
        }
    }
    $changed = $false
    foreach ($record in @($state.records)) {
        try {
            $reviewedAt = [DateTimeOffset]::Parse([string]$record.reviewed_at)
        } catch {
            continue
        }
        if ($reviewedAt -lt $StartedAt.AddMinutes(-1)) {
            continue
        }
        $record | Add-Member -NotePropertyName model -NotePropertyValue $Model -Force
        $record | Add-Member -NotePropertyName reasoning_effort -NotePropertyValue $ReasoningEffort -Force
        $record | Add-Member -NotePropertyName run_id -NotePropertyValue $RunId -Force
        if ($null -ne $record.iid) {
            $iidKey = [string]$record.iid
            if ($titleByIid.ContainsKey($iidKey)) {
                $record | Add-Member -NotePropertyName title -NotePropertyValue $titleByIid[$iidKey] -Force
            }
            $updatedIids.Add([int]$record.iid)
        }
        $changed = $true
    }
    if ($changed) {
        Write-JsonUtf8NoBom -Path $reviewedStatePath -Value $state
    }
    return @($updatedIids | Select-Object -Unique)
}

function Update-ReviewFingerprintFromPrefetch {
    <#
    .SYNOPSIS
        把本轮复查消费的“已解决评论指纹”写进对应 records。
    .DESCRIPTION
        预筛把同一组已解决自动评论识别为待复查，但模型自己写 records 时不会携带
        GitLab discussion 指纹。只为本轮同版本、同快照且覆盖验证通过的记录补字段，
        不让尚未完成的复查或其他版本消费指纹。
    #>
    param(
        [Parameter(Mandatory)] [object]$Prefetch,
        [Parameter(Mandatory)] [DateTimeOffset]$StartedAt,
        [Parameter(Mandatory)] [string]$RunId,
        [Parameter(Mandatory)] [string]$PythonExe,
        [Parameter(Mandatory)] [string]$CoverageScriptPath,
        [string]$LogPath = ''
    )

    $updatedIids = [System.Collections.Generic.List[int]]::new()
    if (-not (Test-Path -LiteralPath $reviewedStatePath -PathType Leaf)) {
        return @()
    }
    $state = Get-Content -LiteralPath $reviewedStatePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
    $runStartSecond = $StartedAt.AddTicks(-($StartedAt.Ticks % [TimeSpan]::TicksPerSecond))
    $changed = $false
    foreach ($key in $Prefetch.Keys) {
        $item = $Prefetch[$key]
        if (-not $item.prefetch_ok -or -not ((Get-PrefetchField -Item $item -Name 'followup_after_comments_resolved') -or (Get-PrefetchField -Item $item -Name 'recheck_after_discussions_resolved'))) { continue }
        $fingerprint = [string](Get-PrefetchField -Item $item -Name 'resolved_comment_fingerprint')
        if ([string]::IsNullOrWhiteSpace($fingerprint)) { continue }
        $identity = Get-PrefetchField -Item $item -Name 'review_identity'
        if ($null -eq $identity) { continue }
        $version = [string](Get-PrefetchField -Item $identity -Name 'version_key')
        $snapshot = [string](Get-PrefetchField -Item $item -Name 'snapshot_fingerprint')
        if (-not $version -or -not $snapshot) { continue }
        $iid = [int]$item.iid
        $headSha = [string]$item.head_sha
        for ($index = $state.records.Count - 1; $index -ge 0; $index--) {
            $record = $state.records[$index]
            if ($null -eq $record) { continue }
            if ([int](Get-PrefetchField -Item $record -Name 'iid') -ne $iid) { continue }
            if ([string](Get-PrefetchField -Item $record -Name 'head_sha') -ne $headSha) { continue }
            if ([string](Get-PrefetchField -Item $record -Name 'run_id') -cne $RunId) { continue }
            $recordIdentity = Get-PrefetchField -Item $record -Name 'review_identity'
            if ($null -eq $recordIdentity -or [string](Get-PrefetchField -Item $recordIdentity -Name 'version_key') -cne $version) { continue }
            if ([string](Get-PrefetchField -Item $record -Name 'snapshot_fingerprint') -cne $snapshot) { continue }
            if ((Get-PrefetchField -Item $record -Name 'review_incomplete') -eq $true -or
                (Get-PrefetchField -Item $record -Name 'review_state') -ne 'completed' -or
                (Get-PrefetchField -Item $record -Name 'coverage_required') -ne $true -or
                (Get-PrefetchField -Item $record -Name 'coverage_complete') -ne $true) { continue }
            $reviewedAtRaw = [string](Get-PrefetchField -Item $record -Name 'reviewed_at')
            try {
                $reviewedAt = [DateTimeOffset]::Parse($reviewedAtRaw)
            } catch {
                continue
            }
            if ($reviewedAt -lt $runStartSecond) { continue }
            $reportPath = [string](Get-PrefetchField -Item $record -Name 'report_path')
            if (-not $reportPath -or -not (Test-ReviewReportIsFinal -ReportPath $reportPath)) { continue }
            $quickContextPath = [string](Get-PrefetchField -Item $record -Name 'quick_context_path')
            $coveragePath = [string](Get-PrefetchField -Item $record -Name 'coverage_path')
            if (-not $quickContextPath -or -not $coveragePath) { continue }
            $check = Invoke-PythonCapture -PythonExe $PythonExe -Arguments @(
                '-B', '-X', 'utf8', $CoverageScriptPath, '--for-completion',
                '--quick-context', $quickContextPath, '--coverage', $coveragePath, '--mr-head-sha', $headSha,
                '--expected-version-key', $version, '--expected-snapshot-fingerprint', $snapshot
            ) -TimeoutSeconds 15
            if ($check.ExitCode -ne 0) {
                if ($LogPath) {
                    "[$((Get-Date).ToString('o'))] MR !$iid 审查覆盖校验未通过，未消费复查指纹。" |
                        Add-Content -LiteralPath $LogPath -Encoding utf8
                }
                continue
            }
            if ([string](Get-PrefetchField -Item $record -Name 'reviewed_resolved_comment_fingerprint') -ceq $fingerprint) { break }
            $record | Add-Member -NotePropertyName reviewed_resolved_comment_fingerprint -NotePropertyValue $fingerprint -Force
            $record | Add-Member -NotePropertyName reviewed_resolved_comment_count -NotePropertyValue ([int](Get-PrefetchField -Item $item -Name 'resolved_comment_count')) -Force
            $changed = $true
            $updatedIids.Add($iid)
            break
        }
    }
    if ($changed) {
        Write-JsonUtf8NoBom -Path $reviewedStatePath -Value $state
        if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
            "[$((Get-Date).ToString('o'))] 已回写复查评论指纹：$($updatedIids.ToArray() -join ',')" |
                Add-Content -LiteralPath $LogPath -Encoding utf8
        }
    }
    return @($updatedIids.ToArray() | Select-Object -Unique)
}

function Test-DingtalkNotifySucceeded {
    <#
    .SYNOPSIS
        判断本轮 CLI 输出里是否存在「真正发送成功」的钉钉通知调用。
    .DESCRIPTION
        CLI 输出是 JSONL 事件流。只有 command_execution 事件同时满足
        ①命令里含 dingtalk_notify.py ②该事件输出里含 Status: Success 与 "errcode": 0
        才算真正发送成功。只看命令字符串会把「列目录 / rg 搜索提到该脚本」误判成已发送，
        所以必须同时要求成功输出；只看输出又会把模型推理文本里的引用误判，所以要求事件类型是
        command_execution（推理文本里的引号是转义的，不会命中未转义的 "type":"command_execution"）。
    .PARAMETER CliOutputPaths
        本轮 CLI 输出文件（run-*.stdout.log，以及末班车 finalcall-*.stdout.log）。
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyCollection()] [AllowEmptyString()] [string[]]$CliOutputPaths
    )

    foreach ($path in @($CliOutputPaths)) {
        if ([string]::IsNullOrWhiteSpace($path) -or -not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        foreach ($line in [System.IO.File]::ReadLines($path)) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $trimmed = $line.Trim()
            if (-not $trimmed.StartsWith('{')) { continue }
            if ($trimmed -notmatch 'dingtalk_notify\.py') { continue }
            if ($trimmed -notmatch '"type"\s*:\s*"command_execution"') { continue }
            # JSONL 里聚合输出是 JSON 字符串值，内部引号会被转义成 \" ，所以引号前的反斜杠要允许出现。
            if (($trimmed -match 'Status:\s*Success') -and ($trimmed -match '\\?"errcode\\?"\s*:\s*0')) {
                return $true
            }
            if ($trimmed -match '本版本同组中高风险问题已通知过钉钉') {
                return $true
            }
        }
    }
    return $false
}

function Test-ApproveScriptInvoked {
    <# 判断本轮 CLI 输出里是否真实调用过 gitlab_approve.py 并成功返回。 #>
    param(
        [Parameter(Mandatory)] [AllowEmptyCollection()] [AllowEmptyString()] [string[]]$CliOutputPaths
    )
    foreach ($path in @($CliOutputPaths)) {
        if ([string]::IsNullOrWhiteSpace($path) -or -not (Test-Path -LiteralPath $path -PathType Leaf)) { continue }
        foreach ($line in [System.IO.File]::ReadLines($path)) {
            if ([string]::IsNullOrWhiteSpace($line)) { continue }
            $trimmed = $line.Trim()
            if (-not $trimmed.StartsWith('{')) { continue }
            if ($trimmed -notmatch 'gitlab_approve\.py') { continue }
            if ($trimmed -notmatch '"type"\s*:\s*"command_execution"') { continue }
            if ($trimmed -match '"exit_code"\s*:\s*0' -or $trimmed -match 'already_approved|approved\\?"\s*:\s*true') {
                return $true
            }
        }
    }
    return $false
}

function Repair-ReviewRecordDeliveryFlags {
    <#
    .SYNOPSIS
        用本轮 CLI 输出的真实调用记录校正 records 里的 dingtalk_notified 与 mergeable 未调审批兜底。
    #>
    param(
        [Parameter(Mandatory)] [DateTimeOffset]$StartedAt,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [AllowEmptyString()] [string[]]$CliOutputPaths,
        [AllowEmptyCollection()] [int[]]$RunnerDeliveredIids = @(),
        [string]$LogPath = ''
    )

    $correctedIids = [System.Collections.Generic.List[int]]::new()
    if (-not (Test-Path -LiteralPath $reviewedStatePath -PathType Leaf)) {
        return $correctedIids.ToArray()
    }

    $dingtalkSent = Test-DingtalkNotifySucceeded -CliOutputPaths $CliOutputPaths
    $approveInvokedOk = Test-ApproveScriptInvoked -CliOutputPaths $CliOutputPaths

    $state = Get-Content -LiteralPath $reviewedStatePath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 100
    $changed = $false
    foreach ($record in @($state.records)) {
        if ($null -ne $record.iid -and @($RunnerDeliveredIids) -contains [int]$record.iid) {
            continue
        }
        try {
            $reviewedAt = [DateTimeOffset]::Parse([string]$record.reviewed_at)
        } catch {
            continue
        }
        if ($reviewedAt -lt $StartedAt.AddMinutes(-1)) {
            continue
        }
        $reportedValue = Get-PrefetchField -Item $record -Name 'dingtalk_notified'
        $reportedBool = ($reportedValue -eq $true)
        if ($reportedBool -ne $dingtalkSent) {
            $record | Add-Member -NotePropertyName dingtalk_notified -NotePropertyValue $dingtalkSent -Force
            $record | Add-Member -NotePropertyName dingtalk_notified_corrected -NotePropertyValue $true -Force
            $changed = $true
            if ($null -ne $record.iid) {
                $correctedIids.Add([int]$record.iid)
                if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                    "[$((Get-Date).ToString('o'))] MR !$($record.iid) records 校正：dingtalk_notified 自报 $reportedBool，本轮 CLI 输出证据=$dingtalkSent，已改为 $dingtalkSent。" |
                        Add-Content -LiteralPath $LogPath -Encoding utf8
                }
            }
        }
        # 防漏批兜底：模型自报 outcome=mergeable 但实际未批准且未成功调 gitlab_approve.py，校正为 blocked 并告警。
        $outcomeVal = [string](Get-PrefetchField -Item $record -Name 'outcome')
        $approvedBool = ((Get-PrefetchField -Item $record -Name 'approved') -eq $true)
        $invokedBool = ((Get-PrefetchField -Item $record -Name 'approval_action_invoked') -eq $true)
        if ($outcomeVal -eq 'mergeable' -and -not $approvedBool -and -not $invokedBool -and -not $approveInvokedOk) {
            $record | Add-Member -NotePropertyName outcome -NotePropertyValue 'blocked' -Force
            $record | Add-Member -NotePropertyName mergeable_unapproved_corrected -NotePropertyValue $true -Force
            $changed = $true
            if ($null -ne $record.iid) {
                if (-not $correctedIids.Contains([int]$record.iid)) { $correctedIids.Add([int]$record.iid) }
                if (-not [string]::IsNullOrWhiteSpace($LogPath)) {
                    "[$((Get-Date).ToString('o'))] MR !$($record.iid) records 校正：自报 outcome=mergeable 但未调用 gitlab_approve.py 且 approved=false，已校正为 blocked。" |
                        Add-Content -LiteralPath $LogPath -Encoding utf8
                }
            }
        }
    }
    if ($changed) {
        Write-JsonUtf8NoBom -Path $reviewedStatePath -Value $state
    }
    return @($correctedIids.ToArray())
}

function Test-CodexUpstreamModelFailure {
    <#
    .SYNOPSIS
        判断 Codex CLI 异常退出是否属于上游供应商或模型不可用错误，决定是否触发模型降级重试。
    .DESCRIPTION
        仅匹配上游 HTTP 402/403/422/429/5xx、无可用渠道、额度/订阅过期、未知模型、熔断等通道故障；
        本地脚本异常、权限问题或普通业务逻辑问题不盲目切换模型重试。
    #>
    param(
        [AllowEmptyString()] [string]$Summary = '',
        [AllowEmptyCollection()] [string[]]$LogPaths = @()
    )

    $pattern = '(?i)(?:unexpected status\s+(?:402|403|422|429|500|502|503|504)\b|upstream_status\D*(?:402|403|422|429|500|502|503|504)\b|no_available_providers|no available providers|service_unavailable_error|rate_limit_exceeded|circuit_open|unknown provider|model_error|model_not_allowed|AgentPlan subscription|CC Switch local proxy failed|未知模型|quota|daily_quota)'
    if (-not [string]::IsNullOrWhiteSpace($Summary) -and $Summary -match $pattern) {
        return $true
    }
    foreach ($path in @($LogPaths)) {
        if ([string]::IsNullOrWhiteSpace($path) -or -not (Test-Path -LiteralPath $path -PathType Leaf)) {
            continue
        }
        try {
            $tail = @(Get-Content -LiteralPath $path -Tail 30 -ErrorAction SilentlyContinue)
            foreach ($line in $tail) {
                if ([string]$line -match $pattern) {
                    return $true
                }
            }
        } catch {
            continue
        }
    }
    return $false
}

function Get-FallbackReviewModels {
    <#
    .SYNOPSIS
        根据当前失败模型、Codex 运行时配置与模型目录，生成去重且按优先级排序的备用模型列表。
    .DESCRIPTION
        排序优先级：
        1. 若失败模型带 ccs-<provider>/ 前缀，优先尝试去掉前缀后的同名裸模型（走当前激活默认供应商）；
        2. Codex config.toml 当前配置的默认模型（若不同于失败模型）；
        3. 目录中名称包含 deepseek 的其余模型；
        4. 目录中其余非 hy3/Hy4 主流模型及剩余模型（保持原有目录优先级）。
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$PrimaryModel,
        [AllowNull()] [object]$SupportedEffortsByModel = $null,
        [AllowNull()] [object]$CodexRuntime = $null,
        [AllowEmptyCollection()] [string[]]$ExcludeModels = @()
    )

    $excluded = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    if (-not [string]::IsNullOrWhiteSpace($PrimaryModel)) {
        [void]$excluded.Add($PrimaryModel.Trim())
    }
    foreach ($m in @($ExcludeModels)) {
        if (-not [string]::IsNullOrWhiteSpace($m)) {
            [void]$excluded.Add($m.Trim())
        }
    }

    $catalogKeys = @()
    if ($null -ne $SupportedEffortsByModel) {
        $catalogKeys = @($SupportedEffortsByModel.Keys | ForEach-Object { [string]$_ } | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    }

    $ordered = [System.Collections.Generic.List[string]]::new()
    $added = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $addIfCandidate = {
        param([string]$Candidate)
        if ([string]::IsNullOrWhiteSpace($Candidate)) { return }
        $trimmed = $Candidate.Trim()
        if ($excluded.Contains($trimmed) -or $added.Contains($trimmed)) { return }
        if ($catalogKeys.Count -gt 0 -and ($trimmed -notin $catalogKeys)) { return }
        [void]$added.Add($trimmed)
        [void]$ordered.Add($trimmed)
    }

    # 1. 带 ccs-<provider>/ 前缀时优先去掉前缀，切回当前默认路由同名模型。
    if ($PrimaryModel -match '^ccs-[^/]+/(.+)$') {
        & $addIfCandidate $Matches[1]
    }
    # 2. 若 config.toml 指向了不同的默认模型，作为次高优先级尝试。
    if ($null -ne $CodexRuntime) {
        $runtimeModel = [string](Get-PrefetchField -Item $CodexRuntime -Name 'model')
        & $addIfCandidate $runtimeModel
    }
    # 3. 其余 deepseek 系列模型优先。
    foreach ($slug in $catalogKeys) {
        if ($slug -match '(?i)deepseek') {
            & $addIfCandidate $slug
        }
    }
    # 4. 其余常规模型（grok / glm / kimi / gpt 等）。
    foreach ($slug in $catalogKeys) {
        if ($slug -notmatch '^(?i)hy[34]$') {
            & $addIfCandidate $slug
        }
    }
    foreach ($slug in $catalogKeys) {
        & $addIfCandidate $slug
    }

    return @($ordered.ToArray())
}

function Resolve-ModelCompatibleReasoningEffort {
    <#
    .SYNOPSIS
        把期望推理档位适配到目标模型真实支持的档位，避免切换备用模型后因档位不兼容报错。
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$Model,
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$DesiredEffort,
        [AllowNull()] [object]$SupportedEffortsByModel = $null
    )

    if ($null -eq $SupportedEffortsByModel -or -not $SupportedEffortsByModel.Contains($Model)) {
        return $DesiredEffort
    }
    $allowed = @($SupportedEffortsByModel[$Model])
    if ($allowed.Count -eq 0 -or ($DesiredEffort -in $allowed)) {
        return $DesiredEffort
    }
    $fallbackOrder = @('xhigh', 'high', 'medium', 'max', 'ultra', 'low', 'minimal', 'none')
    foreach ($lvl in $fallbackOrder) {
        if ($lvl -in $allowed) {
            return $lvl
        }
    }
    return [string]$allowed[0]
}

function Test-LocalProxyModelEndpoint {
    <#
    .SYNOPSIS
        对本机 CC Switch 代理的 /responses 端点做轻量只读探活（10 秒超时、max_output_tokens=16）。
    .DESCRIPTION
        仅在 BaseUrl 为本机回环地址时使用 PROXY_MANAGED 占位凭据做最小请求探测，
        避免逐个拉起完整 codex exec 撞 5 次重连白耗数分钟。
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$BaseUrl,
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$Model,
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$PythonExe
    )

    if ([string]::IsNullOrWhiteSpace($BaseUrl) -or [string]::IsNullOrWhiteSpace($PythonExe) -or -not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
        return [pscustomobject]@{ ok = $true; skipped = $true; status = 0; detail = '跳过探活（缺少本机代理或 Python）' }
    }
    if ($BaseUrl -notmatch '^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?(?:/|$)') {
        return [pscustomobject]@{ ok = $true; skipped = $true; status = 0; detail = '非本机代理地址，跳过探活' }
    }

    $probeEndpoint = $BaseUrl.TrimEnd('/') + '/responses'
    $probeScript = @'
import json, sys, urllib.error, urllib.request
endpoint, model = sys.argv[1], sys.argv[2]
payload = json.dumps({
    "model": model,
    "input": "ok",
    "max_output_tokens": 16,
    "stream": False,
}).encode("utf-8")
req = urllib.request.Request(
    endpoint,
    data=payload,
    headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer PROXY_MANAGED",
    },
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        print(json.dumps({"ok": 200 <= resp.status < 300, "skipped": False, "status": resp.status, "detail": "ok"}, ensure_ascii=False))
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace").replace("\r", " ").replace("\n", " ")[:180]
    print(json.dumps({"ok": False, "skipped": False, "status": exc.code, "detail": body}, ensure_ascii=False))
except Exception as exc:
    print(json.dumps({"ok": False, "skipped": False, "status": 0, "detail": str(exc)[:180]}, ensure_ascii=False))
'@
    try {
        $probeScriptPath = Join-Path ([System.IO.Path]::GetTempPath()) ("codex-mr-probe-{0}.py" -f [Guid]::NewGuid().ToString('N'))
        [System.IO.File]::WriteAllText($probeScriptPath, $probeScript, [System.Text.UTF8Encoding]::new($false))
        try {
            $res = Invoke-PythonCapture -PythonExe $PythonExe -Arguments @('-X', 'utf8', $probeScriptPath, $probeEndpoint, $Model) -TimeoutSeconds 15
            if ($res.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($res.Stdout)) {
                $parsed = $res.Stdout.Trim() | ConvertFrom-Json -Depth 10
                return $parsed
            }
        } finally {
            Remove-Item -LiteralPath $probeScriptPath -Force -ErrorAction SilentlyContinue
        }
    } catch {
        return [pscustomobject]@{ ok = $true; skipped = $true; status = 0; detail = "探活执行异常：$($_.Exception.Message)" }
    }
    return [pscustomobject]@{ ok = $true; skipped = $true; status = 0; detail = '探活无输出，保守放行' }
}

function Select-AvailableFallbackModel {
    <#
    .SYNOPSIS
        从候选备用模型中选出第一个经本机代理探活可用（或无需探活可尝试）的模型。
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string]$PrimaryModel,
        [AllowEmptyCollection()] [string[]]$ExcludeModels = @(),
        [AllowNull()] [object]$SupportedEffortsByModel = $null,
        [AllowNull()] [object]$CodexRuntime = $null,
        [AllowEmptyString()] [string]$PythonExe = ''
    )

    $candidates = @(Get-FallbackReviewModels -PrimaryModel $PrimaryModel -SupportedEffortsByModel $SupportedEffortsByModel -CodexRuntime $CodexRuntime -ExcludeModels $ExcludeModels)
    $baseUrl = if ($null -ne $CodexRuntime) { [string](Get-PrefetchField -Item $CodexRuntime -Name 'base_url') } else { '' }
    $probeFailures = [System.Collections.Generic.List[string]]::new()

    foreach ($candidate in $candidates) {
        $probe = Test-LocalProxyModelEndpoint -BaseUrl $baseUrl -Model $candidate -PythonExe $PythonExe
        if ([bool]$probe.ok) {
            return [pscustomobject]@{
                found = $true
                model = $candidate
                probe = $probe
                rejected = @($probeFailures.ToArray())
            }
        }
        $probeFailures.Add("$candidate(HTTP $($probe.status))")
    }

    return [pscustomobject]@{
        found = $false
        model = ''
        probe = $null
        rejected = @($probeFailures.ToArray())
    }
}

$codexExe = Resolve-CodexExecutable
$settings = Get-ReviewSettings
# 跟随模式（默认）：模型、推理档位、供应商都由 config.toml 决定，CLI 不再接收覆盖参数。
$followCodexConfig = [bool]$settings.follow_codex_config
# 供应商信息仅用于运行状态留痕，方便核对审查与 Codex 应用走同一供应商。
$codexRuntime = Get-CodexRuntimeInfo
$selectedModel = [string]$settings.model
$selectedReasoningEffort = [string]$settings.reasoning_effort
if ($followCodexConfig) {
    if (-not [string]::IsNullOrWhiteSpace($codexRuntime.model)) {
        $selectedModel = $codexRuntime.model
    }
    if (-not [string]::IsNullOrWhiteSpace($codexRuntime.effort)) {
        $selectedReasoningEffort = $codexRuntime.effort
    }
}
$selectedIidList = @(
    $SelectedIids -split ',' |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ -match '^\d+$' } |
        Select-Object -Unique
)
$runId = [Guid]::NewGuid().ToString('N')
# 本轮实际交给模型的 MR 范围：自动轮次由预筛结果决定，人工指定时等于面板勾选值。
$effectiveIidList = @($selectedIidList)

if (-not (Test-Path -LiteralPath $codexExe)) {
    throw "Codex CLI not found: $codexExe"
}

if (-not (Test-Path -LiteralPath $reviewRoot)) {
    throw "MR review helper directory not found: $reviewRoot"
}

if (-not (Test-Path -LiteralPath $promptPath)) {
    throw "Review prompt not found: $promptPath"
}

# A local mutex is a second line of defense if Task Scheduler or a manual launch overlaps.
# 手动请求已在面板优先队列中：不抢占正在处理的 MR，但会排队等待并优先于后续自动巡检取得互斥体。
$mutex = [System.Threading.Mutex]::new($false, 'Local\CodexGitLabMrAutoReview')
$mutexWaitMilliseconds = if ($ManualPriority) { 6 * 60 * 60 * 1000 } else { 0 }
try {
    $hasMutex = $mutex.WaitOne($mutexWaitMilliseconds)
} catch [System.Threading.AbandonedMutexException] {
    # 上一轮被强杀且还有等待者时，WaitOne 抛异常，但当前线程已经拿到锁。
    $hasMutex = $true
}
if (-not $hasMutex) {
    $mutex.Dispose()
    exit 0
}

# 手动优先队列只要还有请求，自动轮次就主动让行；当前正在处理的 MR 不会被中断。
if (-not $ManualPriority) {
    $manualQueueRoot = Join-Path $automationRoot 'manual-review-queue'
    $pendingManualCount = @(
        Get-ChildItem -LiteralPath $manualQueueRoot -File -Filter '*.json' -ErrorAction SilentlyContinue
    ).Count
    if ($pendingManualCount -gt 0) {
        $mutex.ReleaseMutex()
        $mutex.Dispose()
        exit 0
    }
}

$previousStructuredNotice = $env:MR_REVIEW_STRUCTURED_NOTICE
try {
    $env:MR_REVIEW_STRUCTURED_NOTICE = '1'
    $staleRun = Get-StaleReviewRun -RunStatusPath $runStatusPath
    if ($null -ne $staleRun) {
        $staleThreadId = [string](Get-PrefetchField -Item $staleRun -Name 'thread_id')
        if ($staleThreadId) {
            try { Clear-AutoReviewSession -ThreadIds @($staleThreadId) -CodexExe $codexExe -LogPath '' } catch { }
        }
        try {
            $staleRunIids = @(Get-PrefetchField -Item $staleRun -Name 'selected_iids' | ForEach-Object { [int]$_ })
            # 中断单独累计 timeout_count，不占 MR 自身的失败次数。
            Update-ReviewAttemptState -Iids $staleRunIids -RunId $runId -ErrorSummary '上一轮 runner 已退出，未写入最终状态。' -ErrorKind 'runner_timeout'
        } catch { }
    }

    New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
    # CLI 运行日志与审查报告保持相同的 30 天可追溯窗口。
    Get-ChildItem -LiteralPath $logDirectory -File -ErrorAction SilentlyContinue |
        Where-Object LastWriteTime -lt (Get-Date).AddDays(-30) |
        Remove-Item -Force -ErrorAction SilentlyContinue
    # 单轮 CLI 输出可达 3~4MB（含 diff 与推理文本），按 30 天保留时目录会涨到 100MB 以上。
    # 这里对 run-*.stdout.log / run-*.stderr.log 单独用更短的窗口：它们是排查单轮问题的
    # 诊断产物，实测当天排查就够用，而审查报告（mr-* 目录）仍保留 30 天。
    # runner.log 及其轮转文件不在此列，仍由上面的 30 天规则与轮转策略管理。
    Get-ChildItem -LiteralPath $logDirectory -File -Filter 'run-*.log' -ErrorAction SilentlyContinue |
        Where-Object LastWriteTime -lt (Get-Date).AddDays(-$cliRunLogRetentionDays) |
        Remove-Item -Force -ErrorAction SilentlyContinue
    $logPath = Join-Path $logDirectory $runnerLogName
    # 先按大小轮转历史日志，避免 runner.log 无限增长（原实现只按 30 天清理、永不命中）。
    Invoke-RunnerLogRotation -LogPath $logPath -MaxBytes $runnerLogMaxBytes -KeepFiles $runnerLogKeepFiles
    $startedAt = Get-Date
    $startedAtOffset = [DateTimeOffset]$startedAt
    $runnerStartTicks = (Get-Process -Id $PID).StartTime.ToUniversalTime().Ticks
    "[$startedAt] 自动审查任务开始" | Tee-Object -FilePath $logPath -Append | Out-Null

    # 时段外跳过预筛（仅自动轮次）：夜间无新 MR 时每轮仍会发数十次 GitLab 请求。
    # 手动指定 IID 的轮次必须继续执行，人工审核不受时段限制。
    if ($selectedIidList.Count -eq 0 -and -not (Test-ActiveReviewHour)) {
        $skippedAt = [DateTimeOffset]::Now
        $skipStage = "非活跃时段（$($skippedAt.ToString('HH:mm'))），本轮跳过预筛"
        "[$($skippedAt.ToString('o'))] $skipStage。" | Tee-Object -FilePath $logPath -Append | Out-Null
        # 未跑模型 / 失败轮：沿用上一轮的交付缺口（必须在哈希表字面量之前取值，
        # 哈希表内部不能写赋值语句，实测会抛「变量未设置」）。
        $carriedGapIids = @(Get-CarriedDeliveryGapIids -Path $runStatusPath)
        Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
            version = 1
            run_id = $runId
            status = 'completed'
            stage = $skipStage
            started_at = $startedAtOffset.ToString('o')
            updated_at = $skippedAt.ToString('o')
            completed_at = $skippedAt.ToString('o')
            model = $selectedModel
            reasoning_effort = $selectedReasoningEffort
            follow_codex_config = $followCodexConfig
            model_provider = $($codexRuntime.provider)
            provider_base_url = $($codexRuntime.base_url)
            selected_iids = @()
            process_id = $null
            exit_code = 0
            stdout_path = $null
            stderr_path = $null
            last_message_path = $lastMessagePath
            reviewed_iids = @()
            elapsed_seconds = [int](($skippedAt - $startedAtOffset).TotalSeconds)
            error = $null
            delivery_gap_iids = @($carriedGapIids)
            delivery_gap_count = $carriedGapIids.Count
        })
        exit 0
    }

    # 自动轮次先用纯脚本预筛：GitLab 接口没有可审查 MR 时立即结束，不启动 Codex。
    # 面板手动指定 IID 时必须跳过预筛，否则会拦掉人工指定但当前非候选的 MR。
    if ($selectedIidList.Count -gt 0) {
        "[$((Get-Date).ToString('o'))] 人工指定 $($selectedIidList.Count) 个 MR，跳过预筛。" |
            Tee-Object -FilePath $logPath -Append | Out-Null
    } else {
        if (-not (Test-Path -LiteralPath $candidateScriptPath -PathType Leaf)) {
            throw "MR 候选筛选脚本不存在：$candidateScriptPath"
        }
        if ([string]::IsNullOrWhiteSpace($pythonExePath) -or -not (Test-Path -LiteralPath $pythonExePath -PathType Leaf)) {
            throw '未找到 Python 解释器，无法执行 MR 预筛。'
        }

        $prefilter = Invoke-CandidatePrefilter -PythonExe $pythonExePath -ScriptPath $candidateScriptPath -WorkingDirectory $reviewRoot
        if ($prefilter.TimedOut) {
            throw "MR 预筛超时：$($prefilter.Stderr)"
        }
        if ($prefilter.ExitCode -ne 0) {
            throw "MR 预筛失败，退出码 $($prefilter.ExitCode)：$($prefilter.Stderr.Trim())"
        }

        $autoApproveReadyIids = @(Get-AutoApproveReadyIidsFromJson -JsonText $prefilter.Stdout)
        $autoApprovedNow = @()
        if ($autoApproveReadyIids.Count -gt 0) {
            $autoApproveUrlIndex = Get-MrUrlIndex -FilterResultPath $filterResultPath -PendingCandidatesPath (Join-Path $reviewRoot 'pending_review_candidates.json')
            $autoApprovedNow = @(Invoke-AutoApproveReadyMrs -Iids $autoApproveReadyIids -UrlIndex $autoApproveUrlIndex -PythonExe $pythonExePath -DeliverScriptPath $deliverResultScriptPath -ReviewRoot $reviewRoot -ConfigPath $gitlabReviewConfigPath -StatePath $reviewedStatePath -LogPath $logPath)
        }

        $candidateIids = @(Get-CandidateIidsFromJson -JsonText $prefilter.Stdout)
        if ($candidateIids.Count -eq 0) {
            $noCandidateAt = [DateTimeOffset]::Now
            $emptyNote = if ($autoApprovedNow.Count -gt 0) { "预筛完成：免模型自动补批 MR !$($autoApprovedNow -join ',!')，本轮无其他待审查 MR，未启动模型。" } else { '预筛完成：无候选 MR，未启动模型。' }
            "[$($noCandidateAt.ToString('o'))] $emptyNote" |
                Tee-Object -FilePath $logPath -Append | Out-Null
            # 无候选同样写 completed，面板据此显示“正常”，且不残留 running 状态。
            # 未跑模型 / 失败轮：沿用上一轮的交付缺口（必须在哈希表字面量之前取值，
            # 哈希表内部不能写赋值语句，实测会抛「变量未设置」）。
            $carriedGapIids = @(Get-CarriedDeliveryGapIids -Path $runStatusPath)
            Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
                version = 1
                run_id = $runId
                status = 'completed'
                stage = $(if ($autoApprovedNow.Count -gt 0) { "已自动审核通过 MR !$($autoApprovedNow -join ',!')，无其他待审 MR" } else { '本轮无待审查 MR，未启动模型' })
                started_at = $startedAtOffset.ToString('o')
                updated_at = $noCandidateAt.ToString('o')
                completed_at = $noCandidateAt.ToString('o')
                model = $selectedModel
                reasoning_effort = $selectedReasoningEffort
                follow_codex_config = $followCodexConfig
                model_provider = $($codexRuntime.provider)
                provider_base_url = $($codexRuntime.base_url)
                selected_iids = @()
                process_id = $null
                exit_code = 0
                stdout_path = $null
                stderr_path = $null
                last_message_path = $lastMessagePath
                reviewed_iids = @($autoApprovedNow)
                elapsed_seconds = [int](($noCandidateAt - $startedAtOffset).TotalSeconds)
                error = $null
                delivery_gap_iids = @($carriedGapIids)
                delivery_gap_count = $carriedGapIids.Count
            })
            exit 0
        }

        # 自动轮次严格单会话只审 1 个最高优先级 MR（已按作者回复复核/短作业优先排序），
        # 避免把小 MR 与大 MR 打包进同一会话共享硬超时预算互相拖死；剩余候选由下个 2 分钟轮次无缝接力。
        if ($candidateIids.Count -gt 1) {
            $effectiveIidList = @($candidateIids[0])
            $deferredIids = @($candidateIids | Select-Object -Skip 1)
            "[$((Get-Date).ToString('o'))] 预筛发现 $($candidateIids.Count) 个候选 MR（$($candidateIids -join ',')）；单会话优先处理 MR !$($effectiveIidList[0])，其余（$($deferredIids -join ',')）由下轮 2 分钟调度无缝接力。" |
                Tee-Object -FilePath $logPath -Append | Out-Null
        } else {
            $effectiveIidList = @($candidateIids)
            "[$((Get-Date).ToString('o'))] 预筛发现候选 MR：$($effectiveIidList -join ',')。" |
                Tee-Object -FilePath $logPath -Append | Out-Null
        }
    }

    # A1：启动模型前对候选做一次实时资格复核，掐掉预筛与模型启动之间的状态竞态。
    # 实测 2026-10-09 14:26 轮 MR !41356：预筛时 approved_by=[]、无未解决讨论，
    # 14:29:59 补了未解决行评论、14:32:00 审批通过；模型醒来后白跑 30 次工具调用、
    # 457 秒才判定「跳过」。这里复核一次（实测 2 个 MR 约 0.7 秒），命中即不启动模型。
    # 人工指定 IID 的轮次是强制重审，必须绕过复核，否则会拦掉人工要审的 MR。
    # B：记录 runner 是否真的完成了资格复核；只有确认完成才允许在 prompt 里声明「已通过」。
    $eligibilityRecheckConfirmed = $false
    if ($selectedIidList.Count -eq 0 -and $effectiveIidList.Count -gt 0) {
        $recheckNote = '实时资格复核'
        if (-not (Test-Path -LiteralPath $eligibilityRecheckScriptPath -PathType Leaf)) {
            # 脚本缺失属于部署问题，保守放行全部候选并留日志，不因新增优化阻断原有审查。
            "[$((Get-Date).ToString('o'))] $recheckNote 脚本不存在，跳过复核并继续原有流程：$eligibilityRecheckScriptPath" |
                Add-Content -LiteralPath $logPath -Encoding utf8
        } elseif ([string]::IsNullOrWhiteSpace($pythonExePath) -or -not (Test-Path -LiteralPath $pythonExePath -PathType Leaf)) {
            "[$((Get-Date).ToString('o'))] 未找到 Python 解释器，跳过 $recheckNote 并继续原有流程。" |
                Add-Content -LiteralPath $logPath -Encoding utf8
        } else {
            $recheck = Invoke-CandidateEligibilityRecheck -PythonExe $pythonExePath -ScriptPath $eligibilityRecheckScriptPath -Iids @($effectiveIidList) -WorkingDirectory $reviewRoot
            $recheckEligible = $null
            if ($recheck.TimedOut) {
                "[$((Get-Date).ToString('o'))] $recheckNote 超时，保守放行全部候选：$($recheck.Stderr)" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            } elseif ($recheck.ExitCode -ne 0) {
                "[$((Get-Date).ToString('o'))] $recheckNote 退出码 $($recheck.ExitCode)，保守放行全部候选：$($recheck.Stderr.Trim())" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            } else {
                try {
                    $recheckPayload = $recheck.Stdout | ConvertFrom-Json -Depth 50
                    $recheckEligible = $recheckPayload
                    $eligibilityRecheckConfirmed = $true
                } catch {
                    "[$((Get-Date).ToString('o'))] $recheckNote 输出不是合法 JSON，保守放行全部候选：$($_.Exception.Message)" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            }

            if ($null -ne $recheckEligible) {
                # StrictMode 下访问缺失属性会抛错；复核脚本字段缺失时按“无剔除”保守处理。
                # 注意不要用 if 表达式直接产出数组：空数组会被展开成 $null，StrictMode 下取 .Count 抛异常。
                $skippedEntries = @()
                $skippedProperty = $recheckEligible.PSObject.Properties['skipped']
                if ($null -ne $skippedProperty -and $null -ne $skippedProperty.Value) {
                    $skippedEntries = @($skippedProperty.Value)
                }
                if ($skippedEntries.Count -gt 0) {
                    # 用预筛产物补标题 / head_sha / 链接，跳过报告也能被面板正确索引。
                    $recheckUrlIndex = Get-MrUrlIndex -FilterResultPath $filterResultPath -PendingCandidatesPath (Join-Path $reviewRoot 'pending_review_candidates.json')
                    foreach ($skippedEntry in $skippedEntries) {
                        $skippedIid = [int]$skippedEntry.iid
                        $skippedReasons = @($skippedEntry.reasons)
                        $indexEntry = $null
                        $indexKey = [string]$skippedIid
                        if ($recheckUrlIndex.Index.ContainsKey($indexKey)) { $indexEntry = $recheckUrlIndex.Index[$indexKey] }
                        $skippedTitle = if ($null -ne $indexEntry) { [string]$indexEntry.title } else { '' }
                        $skippedHeadSha = if ($null -ne $indexEntry) { [string]$indexEntry.head_sha } else { '' }
                        $skippedWebUrl = if ($null -ne $indexEntry -and -not [string]::IsNullOrWhiteSpace([string]$indexEntry.web_url)) {
                            [string]$indexEntry.web_url
                        } else {
                            ('{0}/{1}/-/merge_requests/{2}' -f $recheckUrlIndex.BaseUrl, $recheckUrlIndex.Project, $skippedIid)
                        }
                        try {
                            $skipReportPath = Write-EligibilitySkipReport -Iid $skippedIid -Title $skippedTitle -HeadSha $skippedHeadSha -WebUrl $skippedWebUrl -Reasons $skippedReasons -Details $skippedEntry -ReviewRoot $reviewRoot
                            "[$((Get-Date).ToString('o'))] $recheckNote 剔除 MR !$skippedIid（$($skippedReasons -join '、')），跳过报告：$skipReportPath" |
                                Add-Content -LiteralPath $logPath -Encoding utf8
                        } catch {
                            "[$((Get-Date).ToString('o'))] MR !$skippedIid 跳过报告写入失败：$($_.Exception.Message)" |
                                Add-Content -LiteralPath $logPath -Encoding utf8
                        }
                    }
                    # eligible_iids 缺失时保守保留原候选范围，避免因字段异常丢掉整轮审查。
                    # 同样先赋数组再按需覆盖，避免空数组经 if 表达式被展开成 $null。
                    $eligibleProperty = $recheckEligible.PSObject.Properties['eligible_iids']
                    if ($null -ne $eligibleProperty -and $null -ne $eligibleProperty.Value) {
                        $eligibleIids = @()
                        foreach ($eligibleIid in @($eligibleProperty.Value)) {
                            $parsedEligibleIid = 0
                            if ([int]::TryParse([string]$eligibleIid, [ref]$parsedEligibleIid)) {
                                $eligibleIids += $parsedEligibleIid
                            }
                        }
                        $effectiveIidList = @($eligibleIids)
                    }
                    "[$((Get-Date).ToString('o'))] $recheckNote 完成：保留 $($effectiveIidList.Count) 个候选，剔除 $($skippedEntries.Count) 个。" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            }
        }
    }

    # B：把 runner 的资格复核结果写进 prompt，模型不再重复调用 approvals/discussions。
    # 实测模型自校验要花 8~10 次调用、约 2.5 分钟，占掉三分之一工具预算。
    $eligibilityNote = ''
    if ($selectedIidList.Count -gt 0) {
        $eligibilityNote = '本轮为面板手动指定 IID 的强制重审，人工优先级最高；即使存在未解决评论、当前 head 已审过或自动退避，也直接进入 diff 审查。禁止调用 approvals/discussions 资格校验，禁止因评论状态跳过。'
    } elseif ($eligibilityRecheckConfirmed) {
        $eligibilityNote = '本轮资格校验已由 runner 在启动前用 recheck_candidate_eligibility.py 完成并确认可审（当前 head 未完整审查、无未解决讨论），禁止再调用 GitLab approvals/discussions 接口重复校验，直接进入 diff 审查。'
    } else {
        $eligibilityNote = '本轮 runner 资格复核未执行或结果不可用，需按第 0 步自行做一次实时资格校验（合计不超过 2 次调用）。'
    }

    # 复核后候选为空：与预筛无候选同样处理，不启动模型、不残留 running 状态。
    if ($effectiveIidList.Count -eq 0) {
        $recheckEmptyAt = [DateTimeOffset]::Now
        $emptyStage = '实时资格复核后无待审查 MR，未启动模型'
        "[$($recheckEmptyAt.ToString('o'))] $emptyStage。" |
            Tee-Object -FilePath $logPath -Append | Out-Null
        # 未跑模型 / 失败轮：沿用上一轮的交付缺口（必须在哈希表字面量之前取值，
        # 哈希表内部不能写赋值语句，实测会抛「变量未设置」）。
        $carriedGapIids = @(Get-CarriedDeliveryGapIids -Path $runStatusPath)
        Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
            version = 1
            run_id = $runId
            status = 'completed'
            stage = $emptyStage
            started_at = $startedAtOffset.ToString('o')
            updated_at = $recheckEmptyAt.ToString('o')
            completed_at = $recheckEmptyAt.ToString('o')
            model = $selectedModel
            reasoning_effort = $selectedReasoningEffort
            follow_codex_config = $followCodexConfig
            model_provider = $($codexRuntime.provider)
            provider_base_url = $($codexRuntime.base_url)
            selected_iids = @()
            process_id = $null
            exit_code = 0
            stdout_path = $null
            stderr_path = $null
            last_message_path = $lastMessagePath
            reviewed_iids = @()
            elapsed_seconds = [int](($recheckEmptyAt - $startedAtOffset).TotalSeconds)
            error = $null
            delivery_gap_iids = @($carriedGapIids)
            delivery_gap_count = $carriedGapIids.Count
        })
        exit 0
    }
    # 只有确认存在候选时才创建本轮 CLI 日志文件，便于区分“未启动模型”和“启动失败”。
    $runLogPath = Join-Path $logDirectory ("run-{0}.stdout.log" -f $startedAt.ToString('yyyyMMdd-HHmmss'))
    $errorLogPath = Join-Path $logDirectory ("run-{0}.stderr.log" -f $startedAt.ToString('yyyyMMdd-HHmmss'))

    # 启动模型前先由 runner 预采集一次 MR 上下文：实测模型自采集会产生 148 次工具调用，
    # 其中 114 次是重复读同一批文件（36 次重复读 signal.diff、18 次读 SKILL.md 全文）。
    # 预采集把 signal.diff / full.diff / head 快照一次落盘并把路径注入 prompt，模型零采集起步。
    $mrUrlIndex = Get-MrUrlIndex -FilterResultPath $filterResultPath -PendingCandidatesPath (Join-Path $reviewRoot 'pending_review_candidates.json')
    $prefetch = Invoke-MrContextPrefetch -Iids @($effectiveIidList) -UrlIndex $mrUrlIndex -PythonExe $pythonExePath -ScriptPath $mrFastContextScriptPath -OutputRoot $mrReviewOutputRoot -TimeoutSeconds $prefetchTimeoutSeconds -LogPath $logPath
    # 按本次有效文件数动态收敛单 MR 硬超时（未显式传 HardTimeoutMinutesOverride 时）：
    # 小中 MR（≤ 8 文件）收紧到 8 分钟，大 MR 保持 10 分钟，避免长超时长期占锁阻塞 2 分钟巡检。
    if ($HardTimeoutMinutesOverride -le 0) {
        $totalPrefetchFiles = 0
        foreach ($pk in $prefetch.Keys) {
            if ($prefetch[$pk].prefetch_ok) { $totalPrefetchFiles += [int]$prefetch[$pk].files }
        }
        if ($totalPrefetchFiles -gt 0 -and $totalPrefetchFiles -le 8) {
            $reviewHardTimeoutMinutes = 8
        } else {
            $reviewHardTimeoutMinutes = 10
        }
        $reviewToolBudget = [Math]::Max(8, [int][Math]::Floor(($reviewHardTimeoutMinutes * 60 - 90) / 30))
    }

    # 增强 prompt 落盘到 automation 目录（不进仓库），每轮文件名带时间戳避免并发覆盖。
    $effectivePromptPath = Join-Path $logDirectory ("review-prompt.prefetch-{0}.md" -f $startedAt.ToString('yyyyMMdd-HHmmss'))
    [void](New-ReviewPromptWithPrefetch -PromptPath $promptPath -Prefetch $prefetch -ToolBudget $reviewToolBudget -HardTimeoutMinutes $reviewHardTimeoutMinutes -OutputPath $effectivePromptPath -ReviewBaseRepo $reviewBaseRepo -EligibilityNote $eligibilityNote)
    $prefetchOkCount = @($prefetch.Keys | Where-Object { $prefetch[$_].prefetch_ok }).Count
    "[$((Get-Date).ToString('o'))] 预采集完成 $prefetchOkCount/$($effectiveIidList.Count) 个 MR，硬预算 $reviewHardTimeoutMinutes 分钟，增强 prompt：$([System.IO.Path]::GetFileName($effectivePromptPath))。" |
        Add-Content -LiteralPath $logPath -Encoding utf8

    $supportedEffortsByModel = Get-SupportedEffortsByModel
    $configuredReasoningEffort = $selectedReasoningEffort
    $adaptiveEffort = Resolve-AdaptiveReasoningEffort `
        -ConfiguredEffort $configuredReasoningEffort `
        -Model $selectedModel `
        -Prefetch $prefetch `
        -SupportedEffortsByModel $supportedEffortsByModel
    if ($adaptiveEffort.adjusted) {
        "[$((Get-Date).ToString('o'))] 动态推理档位：$($adaptiveEffort.reason)，推理档位从 $configuredReasoningEffort 自适应调整为 $($adaptiveEffort.effort)（大 MR 仍保持 $configuredReasoningEffort）。" |
            Add-Content -LiteralPath $logPath -Encoding utf8
    }

    $activeModel = $selectedModel
    $activeReasoningEffort = [string]$adaptiveEffort.effort
    $useCliModelOverride = (-not $followCodexConfig)
    $attemptRecordedInTry = $false
    $executedThreadIds = [System.Collections.Generic.List[string]]::new()
    $failedModels = [System.Collections.Generic.List[string]]::new()
    $maxModelAttempts = 3
    $attemptIndex = 0
    # 端到端硬预算：从首轮启动前起算，全部降级重试共享同一份 14 分钟总硬预算。
    $hardDeadline = $startedAt.AddMinutes($reviewHardTimeoutMinutes)
    $hardTimedOut = $false
    $toolRunawayKillCalls = [Math]::Max(60, [int]($reviewToolBudget * 3))
    $toolBudgetGraceSeconds = 120
    $finalCallWarnSeconds = 150
    # 新架构要求模型完成阅读与核验后一次性写出 mr-<iid>-result.json，避免在正常阅读阶段（前 15 次调用）误报「未落盘」。
    $reportFirstWriteCheckCalls = 16
    $abortReason = ''
    $progressState = @{
        Offset = [long]0
        Pending = ''
        ToolCalls = 0
        ReasoningChars = 0
        LastAction = ''
        ThreadId = ''
    }
    $process = $null

    while ($true) {
        $attemptIndex++
        if ($attemptIndex -gt 1) {
            $runLogPath = Join-Path $logDirectory ("run-{0}.fallback-{1}.stdout.log" -f $startedAt.ToString('yyyyMMdd-HHmmss'), $attemptIndex)
            $errorLogPath = Join-Path $logDirectory ("run-{0}.fallback-{1}.stderr.log" -f $startedAt.ToString('yyyyMMdd-HHmmss'), $attemptIndex)
        }

        # 跟随模式不传 --model，让 CLI 直接使用 config.toml 的模型与供应商；
        # 但若本轮自适应下调了推理档位，或已触发备用模型降级，则显式注入模型与推理档位。
        $serviceTierArgs = @(Get-ServiceTierOverrideArgs -Model $activeModel)
        $adaptiveEffortOverrideArgs = @(if (-not $useCliModelOverride -and $activeReasoningEffort -ne $configuredReasoningEffort) { @('-c', "model_reasoning_effort='$activeReasoningEffort'") } else { @() })
        $arguments = @(
            'exec',
            '--skip-git-repo-check',
            '--sandbox', 'danger-full-access',
            '-c', 'memories.generate_memories=false',
            '--json',
            '-C', $reviewRoot,
            '--output-last-message', $lastMessagePath
        ) + $adaptiveEffortOverrideArgs + $serviceTierArgs + @('-')
        if ($useCliModelOverride) {
            $arguments = @(
                'exec',
                '--skip-git-repo-check',
                '--sandbox', 'danger-full-access',
                '--model', $activeModel,
                '--config', "model_reasoning_effort='$activeReasoningEffort'",
                '-c', 'memories.generate_memories=false',
                '--json',
                '-C', $reviewRoot,
                '--output-last-message', $lastMessagePath
            ) + $serviceTierArgs + @('-')
        }

        $previousSelectedMrs = $env:CODEX_SELECTED_MRS
        $env:CODEX_SELECTED_MRS = $effectiveIidList -join ','
        $previousReviewModel = $env:MR_REVIEW_MODEL
        $env:MR_REVIEW_MODEL = $activeModel
        try {
            $process = Start-Process `
                -FilePath $codexExe `
                -ArgumentList $arguments `
                -RedirectStandardInput $effectivePromptPath `
                -RedirectStandardOutput $runLogPath `
                -RedirectStandardError $errorLogPath `
                -NoNewWindow `
                -PassThru
        } finally {
            if ($null -eq $previousSelectedMrs) {
                Remove-Item Env:CODEX_SELECTED_MRS -ErrorAction SilentlyContinue
            } else {
                $env:CODEX_SELECTED_MRS = $previousSelectedMrs
            }
            if ($null -eq $previousReviewModel) {
                Remove-Item Env:MR_REVIEW_MODEL -ErrorAction SilentlyContinue
            } else {
                $env:MR_REVIEW_MODEL = $previousReviewModel
            }
        }

        $attemptStage = if ($attemptIndex -eq 1) {
            '正在执行 Codex MR 审查'
        } else {
            "正在执行 Codex MR 审查（备用模型 $activeModel 第 $attemptIndex 次尝试）"
        }
        Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
            version = 1
            run_id = $runId
            status = 'running'
            stage = $attemptStage
            started_at = $startedAtOffset.ToString('o')
            updated_at = [DateTimeOffset]::Now.ToString('o')
            completed_at = $null
            model = $activeModel
            reasoning_effort = $activeReasoningEffort
            follow_codex_config = (-not $useCliModelOverride)
            model_provider = $($codexRuntime.provider)
            provider_base_url = $($codexRuntime.base_url)
            selected_iids = @($effectiveIidList)
            runner_process_id = $PID
            runner_process_start_utc_ticks = $runnerStartTicks
            process_id = $process.Id
            exit_code = $null
            stdout_path = $runLogPath
            stderr_path = $errorLogPath
            last_message_path = $lastMessagePath
            reviewed_iids = @()
            elapsed_seconds = [int]((Get-Date) - $startedAt).TotalSeconds
            error = $null
        })

        $progressState = @{
            Offset = [long]0
            Pending = ''
            ToolCalls = 0
            ReasoningChars = 0
            LastAction = ''
            ThreadId = ''
        }
        $lastStatusWriteAt = Get-Date
        $hardTimedOut = $false
        $toolBudgetExceededAt = $null
        $finalCallWarned = $false
        $reportMissingWarned = $false
        $abortReason = ''
        while (-not $process.WaitForExit(2000)) {
            if ((Get-Date) -ge $hardDeadline) {
                $hardTimedOut = $true
                $abortReason = "超过 $reviewHardTimeoutMinutes 分钟硬预算，模型进程已强制结束。"
                "[$((Get-Date).ToString('o'))] 已运行 $reviewHardTimeoutMinutes 分钟触发硬预算，强制结束模型进程（PID $($process.Id)）。" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
                try { $process.Kill($true) } catch { }
                try { [void]$process.WaitForExit(10000) } catch { }
                break
            }
            if (((Get-Date) - $lastStatusWriteAt).TotalSeconds -lt 5) {
                continue
            }
            $elapsedSeconds = [int]((Get-Date) - $startedAt).TotalSeconds
            $progressState = Get-CliRunProgress -Path $runLogPath -State $progressState
            $progressAction = [string]$progressState.LastAction
            $progressToolCalls = [int]$progressState.ToolCalls
            if (-not $reportMissingWarned -and $progressToolCalls -ge $reportFirstWriteCheckCalls) {
                $freshOutputDetected = $false
                try {
                    foreach ($probeKey in $prefetch.Keys) {
                        $probeItem = $prefetch[$probeKey]
                        if (Test-FreshReviewOutputPresent -Iid ([int]$probeItem.iid) -ReviewRoot $reviewRoot -StartedAt $startedAt) {
                            $freshOutputDetected = $true
                            break
                        }
                    }
                } catch {
                }
                if (-not $freshOutputDetected) {
                    $reportMissingWarned = $true
                    "[$((Get-Date).ToString('o'))] 增量落盘检查：已 $progressToolCalls 次工具调用仍无本轮 result.json 或报告文件，已标记「未落盘」（持续关注是否超时）。" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            }
            if (-not $finalCallWarned) {
                $remainingSeconds = [int]($hardDeadline - (Get-Date)).TotalSeconds
                if ($remainingSeconds -le $finalCallWarnSeconds) {
                    $finalCallWarned = $true
                    "[$((Get-Date).ToString('o'))] 进入收尾窗口（剩余 $remainingSeconds 秒），提醒模型立即落盘已有结论。" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            }
            if ($progressToolCalls -ge $toolRunawayKillCalls) {
                if ($null -eq $toolBudgetExceededAt) {
                    $toolBudgetExceededAt = Get-Date
                    "[$((Get-Date).ToString('o'))] 工具调用已达失控阈值 $toolRunawayKillCalls 次，进入 $toolBudgetGraceSeconds 秒收尾窗口。" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                } elseif (((Get-Date) - $toolBudgetExceededAt).TotalSeconds -ge $toolBudgetGraceSeconds) {
                    $hardTimedOut = $true
                    $abortReason = "工具调用达失控阈值 $toolRunawayKillCalls 次后 $toolBudgetGraceSeconds 秒仍未收尾，已强制结束。"
                    "[$((Get-Date).ToString('o'))] $abortReason（PID $($process.Id)）" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                    try { $process.Kill($true) } catch { }
                    try { [void]$process.WaitForExit(10000) } catch { }
                    break
                }
            }
            $progressStage = "正在执行 Codex MR 审查（已运行 $([Math]::Floor($elapsedSeconds / 60)) 分 $($elapsedSeconds % 60) 秒）"
            Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
                version = 1
                run_id = $runId
                status = 'running'
                stage = $progressStage
                started_at = $startedAtOffset.ToString('o')
                updated_at = [DateTimeOffset]::Now.ToString('o')
                completed_at = $null
                model = $activeModel
                reasoning_effort = $activeReasoningEffort
                follow_codex_config = (-not $useCliModelOverride)
                model_provider = $($codexRuntime.provider)
                provider_base_url = $($codexRuntime.base_url)
                selected_iids = @($effectiveIidList)
                runner_process_id = $PID
                runner_process_start_utc_ticks = $runnerStartTicks
                process_id = $process.Id
                thread_id = [string]$progressState.ThreadId
                exit_code = $null
                stdout_path = $runLogPath
                stderr_path = $errorLogPath
                last_message_path = $lastMessagePath
                reviewed_iids = @()
                elapsed_seconds = $elapsedSeconds
                progress = [ordered]@{
                    tool_calls = $progressToolCalls
                    tool_budget = $reviewToolBudget
                    current_action = $progressAction
                    reasoning_chars = [int]$progressState.ReasoningChars
                    report_written = (-not $reportMissingWarned)
                    final_call_warning = $finalCallWarned
                }
                error = $null
            })
            $lastStatusWriteAt = Get-Date
        }

        if (-not $hardTimedOut) {
            $process.WaitForExit()
        }
        $progressState = Get-CliRunProgress -Path $runLogPath -State $progressState
        if (-not [string]::IsNullOrWhiteSpace([string]$progressState.ThreadId)) {
            [void]$executedThreadIds.Add([string]$progressState.ThreadId)
        }

        if ($hardTimedOut -or $process.ExitCode -eq 0) {
            break
        }

        # 模型异常退出：判断是否属于上游 503/限流/渠道不可用，命中时自动探活切换备用模型原地重试。
        $attemptFailureSummary = Get-CodexFailureSummary -Paths @($runLogPath, $errorLogPath) -MaxChars $failureSummaryMaxChars
        [void]$failedModels.Add($activeModel)
        $remainingBudgetSeconds = [int]($hardDeadline - (Get-Date)).TotalSeconds
        $canFallback = ($attemptIndex -lt $maxModelAttempts) -and ($remainingBudgetSeconds -ge 180) -and (Test-CodexUpstreamModelFailure -Summary $attemptFailureSummary -LogPaths @($runLogPath, $errorLogPath))
        if ($canFallback) {
            $fallbackPick = Select-AvailableFallbackModel -PrimaryModel $selectedModel -ExcludeModels @($failedModels.ToArray()) -SupportedEffortsByModel $supportedEffortsByModel -CodexRuntime $codexRuntime -PythonExe $pythonExePath
            if ([bool]$fallbackPick.found -and -not [string]::IsNullOrWhiteSpace([string]$fallbackPick.model)) {
                $nextModel = [string]$fallbackPick.model
                $nextEffort = Resolve-ModelCompatibleReasoningEffort -Model $nextModel -DesiredEffort $selectedReasoningEffort -SupportedEffortsByModel $supportedEffortsByModel
                $probeNote = if (@($fallbackPick.rejected).Count -gt 0) { "（已跳过不可用候选：$(@($fallbackPick.rejected) -join '、')）" } else { '' }
                "[$((Get-Date).ToString('o'))] 模型 $activeModel 上游不可用（$attemptFailureSummary），自动降级切换为 $nextModel（推理档位 $nextEffort）继续审查$probeNote。" |
                    Tee-Object -FilePath $logPath -Append | Out-Null
                $activeModel = $nextModel
                $activeReasoningEffort = $nextEffort
                $useCliModelOverride = $true
                continue
            }
            if (@($fallbackPick.rejected).Count -gt 0) {
                "[$((Get-Date).ToString('o'))] 模型 $activeModel 上游不可用，且所有备用模型探活均失败：$(@($fallbackPick.rejected) -join '、')。" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            }
        }

        $attemptRecordedInTry = $true
        Update-ReviewAttemptState -Iids @($effectiveIidList) -RunId $runId -ErrorSummary $attemptFailureSummary
        if (-not [string]::IsNullOrWhiteSpace($attemptFailureSummary)) {
            "[$((Get-Date).ToString('o'))] 失败原因：$attemptFailureSummary" | Add-Content -LiteralPath $logPath -Encoding utf8
        }
        throw "Codex 命令异常退出，退出码 $($process.ExitCode)"
    }

    # 同步实际完成审查的模型与档位，供后续末班车续跑、元数据回填与 run-status.json 留痕使用。
    $selectedModel = $activeModel
    $selectedReasoningEffort = $activeReasoningEffort
    $followCodexConfig = (-not $useCliModelOverride)
    $serviceTierArgs = @(Get-ServiceTierOverrideArgs -Model $selectedModel)
    try {
        $finishingStatus = Get-Content -LiteralPath $runStatusPath -Raw -Encoding utf8 | ConvertFrom-Json -Depth 50
        $finishingStatus.stage = 'Codex 主进程已退出，runner 正在收尾（检查报告与交付结果）'
        $finishingStatus.updated_at = [DateTimeOffset]::Now.ToString('o')
        $finishingStatus.elapsed_seconds = [int]((Get-Date) - $startedAt).TotalSeconds
        $finishingStatus | Add-Member -NotePropertyName thread_id -NotePropertyValue ([string]$progressState.ThreadId) -Force
        Write-JsonUtf8NoBom -Path $runStatusPath -Value $finishingStatus
    } catch {
        # 面板状态刷新失败不影响实际收尾。
    }

    # 完整 CLI 输出保留在 run-*.stdout.log / stderr.log 中，不再整份追加进 runner.log：
    # 单轮输出可达数 MB（含 diff 与推理文本），追加会让日志文件迅速膨胀且难以检索。
    $cliOutputSize = 0
    foreach ($outputPath in @($runLogPath, $errorLogPath)) {
        if (Test-Path -LiteralPath $outputPath) {
            $cliOutputSize += (Get-Item -LiteralPath $outputPath).Length
        }
    }
    "[$((Get-Date).ToString('o'))] Codex 输出已写入 $([System.IO.Path]::GetFileName($runLogPath))（$([Math]::Round($cliOutputSize / 1KB, 1)) KB）。" |
        Add-Content -LiteralPath $logPath -Encoding utf8

    if ($hardTimedOut) {
        # 先检查模型在触发硬超时前是否已经落盘 mr-<iid>-result.json：若已落盘，直接由确定性交付脚本 2 秒收口，
        # 不再浪费 180 秒做无意义续跑；未落盘时直接进入快速兜底收口，快速释放锁让后续 2 分钟轮次推进。
        $timeoutEngineDeliveredIids = @(Invoke-StructuredResultDelivery -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -PythonExe $pythonExePath -DeliverScriptPath $deliverResultScriptPath -ConfigPath $gitlabReviewConfigPath -StatePath $reviewedStatePath -ReviewModel $selectedModel -LogPath $logPath)
        $elapsedMinutes = [int][Math]::Ceiling(((Get-Date) - $startedAt).TotalMinutes)
        $fallbackReports = [System.Collections.Generic.List[string]]::new()
        $finalReportIids = [System.Collections.Generic.List[int]]::new()
        foreach ($key in $prefetch.Keys) {
            $item = $prefetch[$key]
            $iidInt = [int]$item.iid
            if ($timeoutEngineDeliveredIids -contains $iidInt) {
                $finalReportIids.Add($iidInt)
                $fallbackReports.Add((Join-Path (Join-Path $reviewRoot ("mr-{0}" -f $iidInt)) ("mr-{0}-review.md" -f $iidInt)))
                continue
            }
            # 强杀前模型可能已写出真实报告：统一按内容识别，命中就不再覆盖。
            $existingReport = Resolve-FreshReviewReport -Iid ([int]$item.iid) -ReviewRoot $reviewRoot -StartedAt $startedAt -Normalize
            if ($null -ne $existingReport) {
                if (Test-ReviewReportIsFinal -ReportPath $existingReport.FullName) {
                    # 报告已是最终结论：模型只是在评论/记录/通知等交付步骤上超时结束。
                    # 不能改写 outcome，也不能补「中断版本」标记，否则会把完整审查误标成半成品
                    # （实测 MR !41530 2026-10-13 18:13 轮：报告已写最终结论，被旧逻辑改写成未完成）。
                    $finalReportIids.Add([int]$item.iid)
                    $fallbackReports.Add($existingReport.FullName)
                    "[$((Get-Date).ToString('o'))] MR !$($item.iid) 硬预算结束前报告已是最终结论，保留原文不改写 outcome、不加中断标记（交付步骤可能未完成）。" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                    continue
                }
                # 走到这里说明报告仍是「进行中」中间版本：补显式截断标记，
                # 否则半成品会被面板当成最终审查结论。
                $panelReportPath = Join-Path (Split-Path -Parent $existingReport.FullName) ("mr-{0}-review.md" -f [int]$item.iid)
                $existingReport = Add-ReviewTimeoutTruncationMark -ReportPath $existingReport.FullName -MirrorPath $panelReportPath -HardTimeoutMinutes $reviewHardTimeoutMinutes -LogPath $logPath
                $fallbackReports.Add($existingReport)
                continue
            }
            try {
                $fallbackReports.Add((Write-ReviewTimeoutFallbackReport -PrefetchItem $item -ReviewRoot $reviewRoot -ElapsedMinutes $elapsedMinutes -Reason "超过 $reviewHardTimeoutMinutes 分钟硬预算"))
            } catch {
                "[$((Get-Date).ToString('o'))] MR !$($item.iid) 兜底报告写入失败：$($_.Exception.Message)" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            }
        }
        # 交付兜底：模型已写出 comments.json 却被强杀时，runner 直接补发代码行评论。
        # 不补这一步，作者拿不到任何反馈，下一轮预筛还会因「无自动评论」把同一 head_sha 反复重审
        # （实测 MR !41530 2026-10-13 三轮：每轮都写全报告与 comments.json，但一条评论没发）。
        # 必须先于 records 兜底执行：已发评论的 iid 要通过 -ForceIids 补记录，否则下一轮仍被重捞。
        $deliveredIids = @($timeoutEngineDeliveredIids)
        if ($timeoutEngineDeliveredIids.Count -lt $prefetch.Count) {
            Update-ReviewReportSuppression -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -PythonExe $pythonExePath -ScriptPath (Join-Path (Split-Path -Parent $gitlabCommentScriptPath) 'review_suppression.py') -LogPath $logPath
            try {
                $legacyDelivered = @(Invoke-ReviewDeliveryFallback -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -PythonExe $pythonExePath -CommentScriptPath $gitlabCommentScriptPath -CheckScriptPath $checkReviewedHeadScriptPath -RecheckScriptPath $eligibilityRecheckScriptPath -ConfigPath $gitlabReviewConfigPath -LogPath $logPath)
                if ($legacyDelivered.Count -gt 0) {
                    $deliveredIids = @(@($deliveredIids) + @($legacyDelivered) | Select-Object -Unique)
                    "[$((Get-Date).ToString('o'))] 交付兜底已补发行评论：$($legacyDelivered -join ',')" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            } catch {
                "[$((Get-Date).ToString('o'))] 交付兜底失败：$($_.Exception.Message)" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            }
        }
        # 硬超时同样要补 records：正常退出分支已做（见 Ensure-ReviewRecordForIid），超时分支原先漏了。
        # 漏掉会让下一轮预筛把该 head_sha 当成「首次审查」而不是「问题解决后复查」，
        # 复核时不去核对上一份报告与已有评论，面板报告列表也缺这条记录（实测 MR !41530 2026-10-13 超时轮）。
        # -ForceIids：交付兜底已发评论的 iid 即使报告仍是「进行中」也补记录（产出已交付，见 Ensure-ReviewRecordForIid）。
        try {
            $timeoutFallbackRecordIids = @(Ensure-ReviewRecordForIid -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -LogPath $logPath -OnlyFinal -ForceIids $deliveredIids)
            if ($timeoutFallbackRecordIids.Count -gt 0) {
                "[$((Get-Date).ToString('o'))] 超时分支已补 records：$($timeoutFallbackRecordIids -join ',')" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            }
        } catch {
            # records 兜底失败不能覆盖兜底报告；下轮预筛最多把该 MR 再捞一次。
            "[$((Get-Date).ToString('o'))] 超时分支 records 兜底失败：$($_.Exception.Message)" |
                Add-Content -LiteralPath $logPath -Encoding utf8
        }
        try {
            # 文案统一用 $abortReason：区分“时间硬预算”与“工具预算超限”两种强杀原因。
            $finalAbortReason = if ([string]::IsNullOrWhiteSpace($abortReason)) { "超过 $reviewHardTimeoutMinutes 分钟硬预算，模型进程已强制结束。" } else { $abortReason }
            Update-ReviewAttemptState -Iids @($effectiveIidList) -RunId $runId -ErrorSummary $finalAbortReason -ErrorKind 'runner_timeout'
        } catch {
            # 退避记录失败不能覆盖兜底报告；下轮预筛最多把该 MR 再捞一次。
        }
        # 交付兜底已发评论的 iid 不记超时退避：该 head_sha 的产出（行评论 + records）已经交付，
        # 再挂 timeout_count 只会让面板一直显示「退避中」并放大冷却（实测 MR !41530 交付后 timeout_count=3）。
        # 放在 Update-ReviewAttemptState 之后清理，避免被刚写入的超时记录覆盖。
        if ($deliveredIids.Count -gt 0) {
            try { Clear-ReviewAttemptState -Iids @($deliveredIids) } catch { }
        }
        Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
            version = 1
            run_id = $runId
            status = 'completed'
            stage = $(if ($finalReportIids.Count -gt 0 -and $finalReportIids.Count -ge $prefetch.Count) { "审查已出最终报告（模型交付步骤超时结束）" } else { "审查超时（$reviewHardTimeoutMinutes 分钟硬预算），已生成兜底报告" })
            started_at = $startedAtOffset.ToString('o')
            updated_at = [DateTimeOffset]::Now.ToString('o')
            completed_at = [DateTimeOffset]::Now.ToString('o')
            model = $selectedModel
            reasoning_effort = $selectedReasoningEffort
            follow_codex_config = $followCodexConfig
            model_provider = $($codexRuntime.provider)
            provider_base_url = $($codexRuntime.base_url)
            selected_iids = @($effectiveIidList)
            process_id = $process.Id
            exit_code = $null
            stdout_path = $runLogPath
            stderr_path = $errorLogPath
            last_message_path = $lastMessagePath
            reviewed_iids = @()
            elapsed_seconds = [int]((Get-Date) - $startedAt).TotalSeconds
            error = if ([string]::IsNullOrWhiteSpace($abortReason)) { "超过 $reviewHardTimeoutMinutes 分钟硬预算" } else { $abortReason }
            fallback_reports = @($fallbackReports.ToArray())
            # 本轮交付缺口（有中高风险报告却没 comments.json）：面板据此提示人工补发。
            delivery_gap_iids = @($reviewDeliveryGapIids.ToArray())
            delivery_gap_count = $reviewDeliveryGapIids.Count
        })
        # 校正 records 的 dingtalk_notified（超时轮模型可能已自报 true 却没发，见 Repair-ReviewRecordDeliveryFlags）。
        try {
            $dingtalkEvidencePaths = @($runLogPath)
            $finalCallOutVar = Get-Variable -Name finalCallOutPath -ErrorAction SilentlyContinue
            if ($null -ne $finalCallOutVar -and -not [string]::IsNullOrWhiteSpace([string]$finalCallOutVar.Value)) {
                $dingtalkEvidencePaths += [string]$finalCallOutVar.Value
            }
            [void](Repair-ReviewRecordDeliveryFlags -StartedAt $startedAtOffset -CliOutputPaths $dingtalkEvidencePaths -RunnerDeliveredIids $timeoutEngineDeliveredIids -LogPath $logPath)
        } catch {
            "[$((Get-Date).ToString('o'))] records 交付字段校正失败：$($_.Exception.Message)" | Add-Content -LiteralPath $logPath -Encoding utf8
        }
        "[$((Get-Date).ToString('o'))] 硬预算兜底完成，报告：$($fallbackReports.ToArray() -join '; ')" |
            Tee-Object -FilePath $logPath -Append | Out-Null
        exit 0
    }

    if ($process.ExitCode -ne 0) {
        # 失败时把真实原因（上游 503 / 参数无效等）提取出来，写入日志与状态文件，
        # 便于面板直接展示、无需再手工翻 CLI 输出。
        $failureSummary = Get-CodexFailureSummary -Paths @($runLogPath, $errorLogPath) -MaxChars $failureSummaryMaxChars
        Update-ReviewAttemptState -Iids @($effectiveIidList) -RunId $runId -ErrorSummary $failureSummary
        if (-not [string]::IsNullOrWhiteSpace($failureSummary)) {
            "[$((Get-Date).ToString('o'))] 失败原因：$failureSummary" | Add-Content -LiteralPath $logPath -Encoding utf8
        }
        throw "Codex 命令异常退出，退出码 $($process.ExitCode)"
    }

    # 优先走新架构确定性交付：只要模型写出了本轮 mr-<iid>-result.json，由 runner 在 2 秒内统一完成
    # 历史讨论自动关闭/原线程追问、跨提交防重评论、报告/覆盖生成、自动审核通过（零未解决讨论）与状态写入。
    $engineDeliveredIids = @(Invoke-StructuredResultDelivery -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -PythonExe $pythonExePath -DeliverScriptPath $deliverResultScriptPath -ConfigPath $gitlabReviewConfigPath -StatePath $reviewedStatePath -ReviewModel $selectedModel -LogPath $logPath)

    # 模型正常退出但某个 MR 没有落盘报告（且未走结构化交付）时，
    # 同样补一份兜底报告，避免面板出现“审查完成但没有报告”的空档。
    $missingReportIids = [System.Collections.Generic.List[int]]::new()
    foreach ($key in $prefetch.Keys) {
        $item = $prefetch[$key]
        if ($engineDeliveredIids -contains [int]$item.iid) { continue }
        # 模型产出的报告文件名不固定（实测有 report.md / -review.md / -review-report.md 三种），
        # 统一按内容识别，并在命中时补一份面板约定名 mr-<iid>-review.md。
        $freshReport = Resolve-FreshReviewReport -Iid ([int]$item.iid) -ReviewRoot $reviewRoot -StartedAt $startedAt -Normalize
        if ($null -ne $freshReport) {
            # 模型被要求预算过半先落盘「进行中」版本、收尾时改回最终结论。
            # 正常退出却仍留着进行中标记，说明它没做最后一步改写：报告本身可见该标记，
            # 这里额外记一条日志，便于事后区分「审查完整」与「收尾漏改」。
            try {
                $freshText = Get-Content -LiteralPath $freshReport.FullName -Raw -Encoding utf8
                if ($freshText -match '未完成，进行中') {
                    "[$((Get-Date).ToString('o'))] MR !$($item.iid) 报告仍带「进行中」标记：模型正常退出但未改写为最终结论，请人工确认。" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            } catch {
                # 仅诊断信息，读取失败不影响审查结果落盘。
            }
        }
        if ($null -eq $freshReport) {
            # 本轮确实没有报告：先尝试用同一会话续跑一次收尾，避免“正常退出但半途停止”
            # 直接落空报告并把该 head 标成已审。续跑只做交付，不允许任何新取证。
            $recoveryThreadId = [string]$progressState.ThreadId
            if (-not [string]::IsNullOrWhiteSpace($recoveryThreadId)) {
                $recoveryPromptPath = Join-Path $logDirectory ("incomplete-recovery-prompt-{0}-{1}.md" -f $startedAt.ToString('yyyyMMdd-HHmmss'), [int]$item.iid)
                $recoveryOutPath = Join-Path $logDirectory ("incomplete-recovery-{0}-{1}.stdout.log" -f $startedAt.ToString('yyyyMMdd-HHmmss'), [int]$item.iid)
                $recoveryErrPath = Join-Path $logDirectory ("incomplete-recovery-{0}-{1}.stderr.log" -f $startedAt.ToString('yyyyMMdd-HHmmss'), [int]$item.iid)
                $recoveryLastPath = Join-Path $automationRoot ("cli-incomplete-last-message-{0}.md" -f [int]$item.iid)
                $recoveryModelArgs = @(if (-not $followCodexConfig) { @('--model', $selectedModel, '-c', "model_reasoning_effort='medium'") } else { @('-c', "model_reasoning_effort='medium'") }) + @($serviceTierArgs)
                $recoveryPrompt = @"
首轮审查在正常回合结束后仍未产出报告。现在只做收尾，禁止任何新的取证
（不再读 diff / head 快照 / 源码 / mapper，不再跑 git grep / git show）。

按顺序做完立即结束，不要解释过程：
1. 根据你已经确认的内容，写最终报告到 C:/ai_work/your-repo/mr-auto-review/mr-$([int]$item.iid)/mr-$([int]$item.iid)-review.md；
   outcome 行不得含「进行中/未完成」，没有足够证据的结论写进 verification 未看/限制。
2. 有严重/高/中风险时，按本项目现有评论脚本补代码行评论；
   同主轮规则：先用 review_suppression.py 筛选报告发现，钉钉只走 --review-coverage 结构化入口。
   仅低风险且无中高风险时，按现有审批脚本处理。
3. 调 finalize_review_record.py 原子写入 reviewed_state.json 的 records。

如果无法形成最终报告，明确写出未完成和缺失证据，不要伪造结论。
"@
                try {
                    $recoveryOk = Invoke-ReviewFinalCallResume -ThreadId $recoveryThreadId -CodexExe $codexExe -WorkingDirectory $reviewRoot `
                        -PromptText $recoveryPrompt -PromptPath $recoveryPromptPath -OutputPath $recoveryOutPath `
                        -ErrorPath $recoveryErrPath -LastMessagePath $recoveryLastPath -ExtraArgs $recoveryModelArgs `
                        -TimeoutSeconds $incompleteRecoveryTimeoutSeconds -LogPath $logPath
                    "[$((Get-Date).ToString('o'))] MR !$([int]$item.iid) 半途结束续跑：exit_ok=$recoveryOk" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                } catch {
                    "[$((Get-Date).ToString('o'))] MR !$([int]$item.iid) 半途结束续跑失败：$($_.Exception.Message)" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
                # 续跑可能已写出报告，重新解析一次；仍缺失才落兜底报告。
                $freshReport = Resolve-FreshReviewReport -Iid ([int]$item.iid) -ReviewRoot $reviewRoot -StartedAt $startedAt -Normalize
            }
            if ($null -eq $freshReport) {
                # 本轮确实没有报告：落兜底报告，保证面板可见。
                try {
                    [void](Write-ReviewTimeoutFallbackReport -PrefetchItem $item -ReviewRoot $reviewRoot -ElapsedMinutes ([int][Math]::Ceiling(((Get-Date) - $startedAt).TotalMinutes)) -Reason '模型正常退出但未产出报告')
                    $missingReportIids.Add([int]$item.iid)
                } catch {
                    "[$((Get-Date).ToString('o'))] MR !$($item.iid) 补写兜底报告失败：$($_.Exception.Message)" |
                        Add-Content -LiteralPath $logPath -Encoding utf8
                }
            }
        }
    }
    if ($missingReportIids.Count -gt 0) {
        "[$((Get-Date).ToString('o'))] 以下 MR 模型未产出报告，已补兜底报告：$($missingReportIids.ToArray() -join ',')" |
            Add-Content -LiteralPath $logPath -Encoding utf8
    }

    # 仅对未走结构化确定性交付的 MR 执行旧版兼容交付兜底与记录补写。
    $normalDeliveredIids = @($engineDeliveredIids)
    $remainingLegacyCount = @($prefetch.Values | Where-Object { $engineDeliveredIids -notcontains [int]$_.iid }).Count
    if ($remainingLegacyCount -gt 0) {
        Update-ReviewReportSuppression -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -PythonExe $pythonExePath -ScriptPath (Join-Path (Split-Path -Parent $gitlabCommentScriptPath) 'review_suppression.py') -LogPath $logPath
        try {
            $legacyNormalDelivered = @(Invoke-ReviewDeliveryFallback -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -PythonExe $pythonExePath -CommentScriptPath $gitlabCommentScriptPath -CheckScriptPath $checkReviewedHeadScriptPath -RecheckScriptPath $eligibilityRecheckScriptPath -ConfigPath $gitlabReviewConfigPath -LogPath $logPath)
            if ($legacyNormalDelivered.Count -gt 0) {
                $normalDeliveredIids = @(@($normalDeliveredIids) + @($legacyNormalDelivered) | Select-Object -Unique)
                "[$((Get-Date).ToString('o'))] 正常退出交付兜底已补发行评论：$($legacyNormalDelivered -join ',')" |
                    Add-Content -LiteralPath $logPath -Encoding utf8
            }
        } catch {
            "[$((Get-Date).ToString('o'))] 正常退出交付兜底失败：$($_.Exception.Message)" |
                Add-Content -LiteralPath $logPath -Encoding utf8
        }
    }
    $fallbackRecordIids = @()
    if ($remainingLegacyCount -gt 0) {
        try {
            $fallbackRecordIids = @(Ensure-ReviewRecordForIid -Prefetch $prefetch -ReviewRoot $reviewRoot -StartedAt $startedAt -LogPath $logPath -ForceIids $normalDeliveredIids)
        } catch {
            "[$((Get-Date).ToString('o'))] records 兜底补写失败：$($_.Exception.Message)" | Add-Content -LiteralPath $logPath -Encoding utf8
        }
    }
    $reviewedIids = Update-ReviewStateModelMetadata -StartedAt $startedAtOffset -RunId $runId -Model $selectedModel -ReasoningEffort $selectedReasoningEffort
    if ($engineDeliveredIids.Count -gt 0) {
        $reviewedIids = @(@($reviewedIids) + @($engineDeliveredIids) | Where-Object { [int]$_ -gt 0 } | Select-Object -Unique)
    }
    # 若本轮是“已解决评论复查”，把消费的 discussion 指纹写回 records。
    # 这样同一组已解决评论只会自动复查一次；新的评论/新的 resolve 会产生新指纹。
    try {
        $coverageScriptPath = Join-Path (Split-Path -Parent $mrFastContextScriptPath) 'review_coverage.py'
        [void](Update-ReviewFingerprintFromPrefetch -Prefetch $prefetch -StartedAt $startedAtOffset -RunId $runId -PythonExe $pythonExePath -CoverageScriptPath $coverageScriptPath -LogPath $logPath)
    } catch {
        "[$((Get-Date).ToString('o'))] 复查评论指纹回写失败：$($_.Exception.Message)" | Add-Content -LiteralPath $logPath -Encoding utf8
    }
    # 校正 records 的 dingtalk_notified：模型自报值不可信，以本轮 CLI 输出为准
    # （见 Repair-ReviewRecordDeliveryFlags；实测 MR !41530 2026-10-14 11:35 轮自报 true 实际没发）。
    try {
        $dingtalkEvidencePaths = @($runLogPath)
        $finalCallOutVar = Get-Variable -Name finalCallOutPath -ErrorAction SilentlyContinue
        if ($null -ne $finalCallOutVar -and -not [string]::IsNullOrWhiteSpace([string]$finalCallOutVar.Value)) {
            $dingtalkEvidencePaths += [string]$finalCallOutVar.Value
        }
        [void](Repair-ReviewRecordDeliveryFlags -StartedAt $startedAtOffset -CliOutputPaths $dingtalkEvidencePaths -RunnerDeliveredIids $engineDeliveredIids -LogPath $logPath)
    } catch {
        # 校正失败不能影响审查结果落盘；下轮最多再校一次。
        "[$((Get-Date).ToString('o'))] records 交付字段校正失败：$($_.Exception.Message)" | Add-Content -LiteralPath $logPath -Encoding utf8
    }
    # 兜底补写的 iid 也要参与失败计数清理，否则该 head_sha 的旧失败计数会残留。
    $reviewedIids = @(@($reviewedIids) + @($fallbackRecordIids) | Where-Object { [int]$_ -gt 0 } | Select-Object -Unique)
    # 本轮成功落盘的 MR 要清掉历史失败计数，否则该 head_sha 后续一旦失败会从旧计数继续累加，
    # 可能在首次失败时就误判为“达到退避上限”。
    Clear-ReviewAttemptState -Iids @($reviewedIids)
    Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
        version = 1
        run_id = $runId
        status = 'completed'
        stage = '审查已完成'
        started_at = $startedAtOffset.ToString('o')
        updated_at = [DateTimeOffset]::Now.ToString('o')
        completed_at = [DateTimeOffset]::Now.ToString('o')
        model = $selectedModel
        reasoning_effort = $selectedReasoningEffort
        follow_codex_config = $followCodexConfig
        model_provider = $($codexRuntime.provider)
        provider_base_url = $($codexRuntime.base_url)
        selected_iids = @($effectiveIidList)
        process_id = $process.Id
        exit_code = $process.ExitCode
        stdout_path = $runLogPath
        stderr_path = $errorLogPath
        last_message_path = $lastMessagePath
        reviewed_iids = @($reviewedIids)
        # 本轮交付缺口（有中高风险报告却没 comments.json）：面板据此提示人工补发。
        delivery_gap_iids = @($reviewDeliveryGapIids.ToArray())
        delivery_gap_count = $reviewDeliveryGapIids.Count
        elapsed_seconds = [int]((Get-Date) - $startedAt).TotalSeconds
        error = $null
    })
    "[$((Get-Date).ToString('o'))] 自动审查任务完成" | Tee-Object -FilePath $logPath -Append | Out-Null
} catch {
    $failedAt = [DateTimeOffset]::Now
    # 统一在此处补记失败原因与退避记录：无论是预筛失败、CLI 非零退出还是脚本异常，
    # 都要让下一轮预筛知道该 MR 本轮未成功，避免每 10 分钟重复空跑。
    # 优先读本轮 CLI 输出（失败原因最完整），缺失时回退到 runner 日志。
    #
    # 失败必须落 runner.log：原实现只在 try 块内写日志，catch 仅写 run-status.json，
    # 而 run-status.json 每轮被整体覆盖。结果是失败轮次在 runner.log 里只剩「任务开始」
    # 一行，事后无法判断那轮到底发生了什么（2026-09-23 09:53 轮即为该缺口）。
    # 这里写日志属于诊断信息，失败也不能阻断后续状态落盘，因此单独包一层 try。
    try {
        # $logPath 在 try 块内才赋值，异常可能发生在此之前；StrictMode Latest 下
        # 直接读取未定义变量会再抛一次，因此统一用 Get-Variable 安全取值。
        $catchLogVariable = Get-Variable -Name logPath -ErrorAction SilentlyContinue
        $catchLogPath = if ($null -ne $catchLogVariable -and -not [string]::IsNullOrWhiteSpace([string]$catchLogVariable.Value)) {
            [string]$catchLogVariable.Value
        } else {
            Join-Path $logDirectory $runnerLogName
        }
        "[$($failedAt.ToString('o'))] 自动审查任务失败：$($_.Exception.Message)" |
            Add-Content -LiteralPath $catchLogPath -Encoding utf8
    } catch {
        # 日志写入失败不能覆盖原始异常。
    }
    $catchCandidatePaths = @()
    foreach ($variableName in @('runLogPath', 'errorLogPath')) {
        $value = Get-Variable -Name $variableName -ErrorAction SilentlyContinue
        if ($null -ne $value -and -not [string]::IsNullOrWhiteSpace([string]$value.Value)) {
            $catchCandidatePaths += [string]$value.Value
        }
    }
    $catchCandidatePaths += (Join-Path $logDirectory $runnerLogName)
    $catchFailureSummary = Get-CodexFailureSummary -Paths $catchCandidatePaths -MaxChars $failureSummaryMaxChars
    $alreadyRecordedInTry = $false
    $recordedFlagVar = Get-Variable -Name attemptRecordedInTry -Scope Local -ErrorAction SilentlyContinue
    if ($null -ne $recordedFlagVar) {
        $alreadyRecordedInTry = [bool]$recordedFlagVar.Value
    }
    if (-not [string]::IsNullOrWhiteSpace($catchFailureSummary)) {
        if (-not $alreadyRecordedInTry) {
            try {
                Update-ReviewAttemptState -Iids @($effectiveIidList) -RunId $runId -ErrorSummary $catchFailureSummary
            } catch {
                # 退避记录失败不能覆盖原始异常，继续走后续状态落盘。
            }
        }
        # 失败原因同时落 runner.log，便于事后按日志排查（run-status.json 只保留最近一轮）。
        try {
            $catchLogVariableForReason = Get-Variable -Name logPath -ErrorAction SilentlyContinue
            $catchLogPathForReason = if ($null -ne $catchLogVariableForReason -and -not [string]::IsNullOrWhiteSpace([string]$catchLogVariableForReason.Value)) {
                [string]$catchLogVariableForReason.Value
            } else {
                Join-Path $logDirectory $runnerLogName
            }
            "[$($failedAt.ToString('o'))] 失败原因：$catchFailureSummary" |
                Add-Content -LiteralPath $catchLogPathForReason -Encoding utf8
        } catch {
            # 日志写入失败不能覆盖原始异常。
        }
    }
    $processId = if ($null -ne (Get-Variable process -ErrorAction SilentlyContinue) -and $null -ne $process) { $process.Id } else { $null }
    $processExitCode = if ($null -ne (Get-Variable process -ErrorAction SilentlyContinue) -and $null -ne $process -and $process.HasExited) { $process.ExitCode } else { 1 }
    # 未跑模型 / 失败轮：沿用上一轮的交付缺口（必须在哈希表字面量之前取值，
    # 哈希表内部不能写赋值语句，实测会抛「变量未设置」）。
    $carriedGapIids = @(Get-CarriedDeliveryGapIids -Path $runStatusPath)
    Write-JsonUtf8NoBom -Path $runStatusPath -Value ([ordered]@{
        version = 1
        run_id = $runId
        status = 'failed'
        stage = '审查执行失败'
        started_at = if ($null -ne (Get-Variable startedAtOffset -ErrorAction SilentlyContinue)) { $startedAtOffset.ToString('o') } else { $failedAt.ToString('o') }
        updated_at = $failedAt.ToString('o')
        completed_at = $failedAt.ToString('o')
        model = $selectedModel
        reasoning_effort = $selectedReasoningEffort
        follow_codex_config = $followCodexConfig
        model_provider = $($codexRuntime.provider)
        provider_base_url = $($codexRuntime.base_url)
        selected_iids = @($effectiveIidList)
        process_id = $processId
        exit_code = $processExitCode
        stdout_path = if ($null -ne (Get-Variable runLogPath -ErrorAction SilentlyContinue)) { $runLogPath } else { $null }
        stderr_path = if ($null -ne (Get-Variable errorLogPath -ErrorAction SilentlyContinue)) { $errorLogPath } else { $null }
        last_message_path = $lastMessagePath
        reviewed_iids = @()
        elapsed_seconds = if ($null -ne (Get-Variable startedAt -ErrorAction SilentlyContinue)) { [int]((Get-Date) - $startedAt).TotalSeconds } else { 0 }
        delivery_gap_iids = @($carriedGapIids)
        delivery_gap_count = $carriedGapIids.Count
        # 优先展示真实失败原因（上游 503、参数无效等），拿不到时回退到异常消息，
        # 避免面板只显示“退出码 1”而必须手工翻 CLI 输出。
        error = if (-not [string]::IsNullOrWhiteSpace($catchFailureSummary)) { $catchFailureSummary } else { $_.Exception.Message }
    })
    throw
}
finally {
    $env:MR_REVIEW_STRUCTURED_NOTICE = $previousStructuredNotice
    # 删除本轮自动审查留下的 Codex 会话（去掉 --ephemeral 的副作用），避免污染用户侧栏与历史。
    try {
        $autoReviewThreadIds = @()
        if ($null -ne (Get-Variable executedThreadIds -Scope Local -ErrorAction SilentlyContinue) -and $null -ne $executedThreadIds) {
            $autoReviewThreadIds += @($executedThreadIds.ToArray())
        }
        if ($null -ne (Get-Variable progressState -Scope Local -ErrorAction SilentlyContinue)) {
            $autoReviewThreadIds += [string]$progressState.ThreadId
        }
        if ($null -ne (Get-Variable finalCallThreadId -Scope Local -ErrorAction SilentlyContinue)) {
            $autoReviewThreadIds += [string]$finalCallThreadId
        }
        $autoReviewThreadIds = @($autoReviewThreadIds | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique)
        if ($autoReviewThreadIds.Count -gt 0) {
            $cleanupCodexExe = if ($null -ne (Get-Variable codexExe -Scope Local -ErrorAction SilentlyContinue)) { $codexExe } else { '' }
            $cleanupLogPath = if ($null -ne (Get-Variable logPath -Scope Local -ErrorAction SilentlyContinue)) { $logPath } else { '' }
            Clear-AutoReviewSession -ThreadIds $autoReviewThreadIds -CodexExe $cleanupCodexExe -LogPath $cleanupLogPath
        }
    } catch {
        # 会话清理失败不能覆盖原始结果。
    }
    if ($hasMutex) {
        $mutex.ReleaseMutex()
    }
    $mutex.Dispose()
}
