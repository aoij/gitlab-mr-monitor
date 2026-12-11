package monitor

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"sort"
	"strings"
	"time"

	"golang.org/x/sys/windows/registry"

	"gitlab-mr-monitor/internal/config"
	"gitlab-mr-monitor/internal/scheduler"
)

// TaskHealth 描述单条任务展示给 UI 与托盘的健康状态。
type TaskHealth struct {
	Name              string   `json:"name"`
	TaskName          string   `json:"task_name"`
	ScheduledTaskName string   `json:"scheduled_task_name"`
	Status            string   `json:"status"`
	Message           string   `json:"message"`
	Interval          string   `json:"interval"`
	IntervalMinutes   int      `json:"interval_minutes"`
	LastRun           string   `json:"last_run"`
	NextRun           string   `json:"next_run"`
	NextRunISO        string   `json:"next_run_iso"`
	ResultCode        string   `json:"result_code"`
	LogUpdated        string   `json:"log_updated"`
	TaskState         string   `json:"task_state"`
	LogPath           string   `json:"log_path"`
	RuntimeDir        string   `json:"runtime_dir"`
	ErrorPaths        []string `json:"error_paths"`
	IsAuthBlocked     bool     `json:"is_auth_blocked"`
	IsRunActive       bool     `json:"is_run_active"`
	SchedulePaused    bool     `json:"schedule_paused"`
	IsAutoReview      bool     `json:"is_auto_review"`
}

// ProjectHealth 描述合并提测扫描项目的统计行。
type ProjectHealth struct {
	Project  string `json:"project"`
	LastScan string `json:"last_scan"`
	Watched  string `json:"watched"`
	Notified string `json:"notified"`
}

// AlertItem 表示本轮新触发的异常提醒。
type AlertItem struct {
	TaskName      string `json:"task_name"`
	Name          string `json:"name"`
	Status        string `json:"status"`
	Message       string `json:"message"`
	IsAuthBlocked bool   `json:"is_auth_blocked"`
	Fingerprint   string `json:"fingerprint"`
}

// FormatTime 统一格式化时间为本机可读字符串。
func FormatTime(t *time.Time) string {
	if t == nil || t.IsZero() {
		return "-"
	}
	return t.Local().Format("2006-01-02 15:04:05")
}

// ParseDisplayTime 解析 ISO/RFC3339 或普通时间文本为本机格式。
func ParseDisplayTime(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return "-"
	}
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02T15:04:05.9999999-07:00",
		"2006-01-02 15:04:05",
		"2006-01-02T15:04:05",
	}
	for _, layout := range layouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t.Local().Format("2006-01-02 15:04:05")
		}
	}
	return s
}

// GetLogTail 从大日志文件末尾反向分块读取 N 行，共享只读不锁文件。
func GetLogTail(path string, tailLines int) string {
	if tailLines < 1 {
		tailLines = 50
	}
	if tailLines > 500 {
		tailLines = 500
	}
	f, err := os.Open(path)
	if err != nil {
		if os.IsNotExist(err) {
			return "日志不存在：" + path
		}
		return "读取日志失败：" + err.Error()
	}
	defer f.Close()

	st, err := f.Stat()
	if err != nil {
		return "读取日志失败：" + err.Error()
	}
	length := st.Size()
	if length == 0 {
		return "（日志为空）"
	}

	const chunkSize int64 = 16384
	const maxReadBytes int64 = 512 * 1024
	pos := length
	var totalRead int64
	newlineCount := 0
	chunks := make([][]byte, 0, 8)

	for pos > 0 && newlineCount <= tailLines && totalRead < maxReadBytes {
		toRead := chunkSize
		if pos < toRead {
			toRead = pos
		}
		pos -= toRead
		if _, err := f.Seek(pos, io.SeekStart); err != nil {
			break
		}
		buf := make([]byte, toRead)
		n, err := io.ReadFull(f, buf)
		if err != nil && err != io.ErrUnexpectedEOF {
			break
		}
		buf = buf[:n]
		for i := len(buf) - 1; i >= 0; i-- {
			if buf[i] == '\n' {
				newlineCount++
			}
		}
		chunks = append(chunks, buf)
		totalRead += int64(n)
	}

	combined := make([]byte, 0, totalRead)
	for i := len(chunks) - 1; i >= 0; i-- {
		combined = append(combined, chunks[i]...)
	}
	combined = config.StripUTF8BOM(combined)
	text := strings.ReplaceAll(string(combined), "\r\n", "\n")
	lines := strings.Split(text, "\n")
	for len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	if len(lines) > tailLines {
		lines = lines[len(lines)-tailLines:]
	}
	return strings.Join(lines, "\n")
}

// RotateLogIfNeeded 超过体积阈值时自动滚动轮转旧日志。
func RotateLogIfNeeded(path string, maxBytes int64, keepCount int) {
	info, err := os.Stat(path)
	if err != nil || info.IsDir() || info.Size() < maxBytes {
		return
	}
	oldest := fmt.Sprintf("%s.%d", path, keepCount)
	_ = os.Remove(oldest)
	for i := keepCount - 1; i >= 1; i-- {
		src := fmt.Sprintf("%s.%d", path, i)
		dst := fmt.Sprintf("%s.%d", path, i+1)
		if _, err := os.Stat(src); err == nil {
			_ = os.Rename(src, dst)
		}
	}
	_ = os.Rename(path, path+".1")
}

// GetTaskHealth 判定单条常规通知/催审计划任务的健康状态（逻辑与原 PowerShell 100% 一致）。
func GetTaskHealth(cfg *config.Config, sched *scheduler.Client, def config.TaskDefinition) TaskHealth {
	res := TaskHealth{
		Name:              def.DisplayName,
		TaskName:          def.TaskName,
		ScheduledTaskName: def.ScheduledTaskName,
		Status:            "异常",
		Interval:          "-",
		IntervalMinutes:   def.DefaultPeriodMinutes,
		LastRun:           "-",
		NextRun:           "-",
		ResultCode:        "-",
		LogUpdated:        "-",
		TaskState:         "-",
		LogPath:           def.LogPath,
		RuntimeDir:        def.RuntimeDir,
		ErrorPaths:        []string{},
		IsAutoReview:      def.IsAutoReview,
	}

	view, err := sched.GetTaskView(def.ScheduledTaskName, def.DefaultPeriodMinutes, false)
	if err != nil {
		res.Message = err.Error()
		return res
	}
	if view == nil {
		res.Message = "未找到计划任务：" + def.ScheduledTaskName
		return res
	}

	res.IntervalMinutes = view.IntervalMinutes
	res.Interval = fmt.Sprintf("%d 分钟", view.IntervalMinutes)
	res.LastRun = FormatTime(view.LastRunTime)
	res.NextRun = FormatTime(view.NextRunTime)
	if view.NextRunTime != nil {
		res.NextRunISO = view.NextRunTime.Local().Format("2006-01-02T15:04")
	}
	res.ResultCode = fmt.Sprintf("%d", view.LastTaskResult)
	res.TaskState = view.State
	res.SchedulePaused = (view.State == "Disabled")

	if st, err := os.Stat(def.LogPath); err == nil {
		t := st.ModTime()
		res.LogUpdated = FormatTime(&t)
	}

	existingErrors := make([]string, 0)
	for _, ep := range def.ErrorPaths {
		if _, err := os.Stat(ep); err == nil {
			existingErrors = append(existingErrors, ep)
		}
	}
	res.ErrorPaths = existingErrors

	if view.State == "Disabled" {
		res.Status = "注意"
		res.Message = "计划任务已禁用"
		return res
	}
	if view.State != "Ready" && view.State != "Running" {
		res.Message = "计划任务状态：" + view.State
		return res
	}

	maxWindow := float64(view.IntervalMinutes*3 + 1)
	minutesSinceLast := 0.0
	if view.LastRunTime != nil {
		minutesSinceLast = time.Since(*view.LastRunTime).Minutes()
	}

	if view.State == "Running" && view.LastTaskResult == cfg.RunningTaskResultCode {
		res.IsRunActive = true
		if minutesSinceLast > maxWindow {
			res.Message = fmt.Sprintf("任务持续运行超过 %d 分钟", int(maxWindow))
			return res
		}
		if len(existingErrors) > 0 {
			res.Status = "注意"
			res.Message = "任务正在执行，但存在通知阻塞或运行错误文件"
			return res
		}
		res.Status = "正常"
		res.Message = "任务正在执行"
		return res
	}

	if view.State == "Ready" && view.LastTaskResult == cfg.RunningTaskResultCode {
		if minutesSinceLast <= maxWindow {
			if len(existingErrors) > 0 {
				res.Status = "注意"
				res.Message = "任务刚结束，计划器结果更新中，但存在通知阻塞或运行错误文件"
				return res
			}
			res.Status = "正常"
			res.Message = "任务刚结束，计划器结果更新中"
			return res
		}
		res.Message = fmt.Sprintf("任务结果长时间未收敛：%d", cfg.RunningTaskResultCode)
		return res
	}

	if view.LastTaskResult == cfg.InstanceRefusedResultCode {
		res.ResultCode = "-"
		if view.State == "Running" {
			res.IsRunActive = true
			if minutesSinceLast > maxWindow {
				res.Message = fmt.Sprintf("任务持续运行超过 %d 分钟（本轮触发已被跳过）", int(maxWindow))
				return res
			}
			if len(existingErrors) > 0 {
				res.Status = "注意"
				res.Message = "上一轮仍在执行，本轮触发被跳过；但存在通知阻塞或运行错误文件"
				return res
			}
			res.Status = "正常"
			res.Message = "上一轮仍在执行，本轮触发被跳过"
			return res
		}
	} else if view.LastTaskResult != 0 {
		if view.LastTaskResult == cfg.AuthBlockedResultCode {
			blockedPath := ""
			switch def.TaskName {
			case "Codex-MRMergeReminder-Script":
				blockedPath = cfg.MergeReminderBlockedPath
			case "Codex-PRMergeNotify-Prefilter":
				blockedPath = cfg.MergeNotifyBlockedPath
			case "Codex-MRReviewReminder-Script":
				blockedPath = cfg.ReviewReminderBlockedPath
			}
			if blockedPath != "" {
				if _, err := os.Stat(blockedPath); err == nil {
					res.Status = "注意"
					res.IsAuthBlocked = true
					res.Message = "DWS 登录态阻塞：已下发设备授权码，等待人工授权完成"
					return res
				}
			}
		}
		res.Message = fmt.Sprintf("最近退出码：%d", view.LastTaskResult)
		return res
	}

	if len(existingErrors) > 0 {
		res.Status = "注意"
		for _, ep := range existingErrors {
			if ep == cfg.MergeNotifyBlockedPath || ep == cfg.MergeReminderBlockedPath || ep == cfg.ReviewReminderBlockedPath {
				res.IsAuthBlocked = true
				res.Message = "DWS 登录态阻塞：存在授权阻塞文件，请完成授权"
				return res
			}
		}
		res.Message = "检测到通知阻塞或运行错误文件"
		return res
	}

	if view.LastRunTime != nil && minutesSinceLast > maxWindow {
		res.Status = "注意"
		res.Message = fmt.Sprintf("超过 %d 分钟未完成新周期", int(maxWindow))
		return res
	}

	res.Status = "正常"
	res.Message = "计划任务与运行产物均正常"
	return res
}

// GetProjectHealth 读取合并提测项目扫描与去重统计。
func GetProjectHealth(cfg *config.Config) []ProjectHealth {
	raw, err := os.ReadFile(cfg.StateFile)
	if err != nil {
		if os.IsNotExist(err) {
			return []ProjectHealth{{Project: "状态文件缺失", LastScan: "-", Watched: "-", Notified: "-"}}
		}
		return []ProjectHealth{{Project: "状态文件读取失败", LastScan: err.Error(), Watched: "-", Notified: "-"}}
	}
	var doc struct {
		Projects map[string]struct {
			LastScanAt   string `json:"last_scan_at"`
			WatchedIids  []any  `json:"watched_iids"`
			NotifiedIids []any  `json:"notified_iids"`
		} `json:"projects"`
	}
	if err := json.Unmarshal(config.StripUTF8BOM(raw), &doc); err != nil {
		return []ProjectHealth{{Project: "状态文件解析失败", LastScan: err.Error(), Watched: "-", Notified: "-"}}
	}
	names := make([]string, 0, len(doc.Projects))
	for name := range doc.Projects {
		names = append(names, name)
	}
	sort.Strings(names)
	out := make([]ProjectHealth, 0, len(names))
	for _, name := range names {
		p := doc.Projects[name]
		out = append(out, ProjectHealth{
			Project:  name,
			LastScan: ParseDisplayTime(p.LastScanAt),
			Watched:  fmt.Sprintf("%d", len(p.WatchedIids)),
			Notified: fmt.Sprintf("%d", len(p.NotifiedIids)),
		})
	}
	return out
}

type exceptionStateFile struct {
	Version int `json:"version"`
	Active  map[string]struct {
		Fingerprint string `json:"fingerprint"`
		DisplayName string `json:"displayName"`
	} `json:"active"`
}

func taskFingerprint(t TaskHealth) string {
	src := strings.Join([]string{
		t.TaskName,
		t.Status,
		t.TaskState,
		t.ResultCode,
		t.Message,
		strings.Join(t.ErrorPaths, "|"),
	}, "\n")
	sum := sha256.Sum256([]byte(src))
	return hex.EncodeToString(sum[:])
}

// UpdateExceptionHistory 将新增异常与恢复事件按指纹去重写入台账，并返回本轮新触发的提醒。
func UpdateExceptionHistory(cfg *config.Config, tasks []TaskHealth) []AlertItem {
	alerts := make([]AlertItem, 0)
	state := exceptionStateFile{
		Version: 1,
		Active: make(map[string]struct {
			Fingerprint string `json:"fingerprint"`
			DisplayName string `json:"displayName"`
		}),
	}
	if raw, err := os.ReadFile(cfg.ExceptionStatePath); err == nil {
		_ = json.Unmarshal(config.StripUTF8BOM(raw), &state)
		if state.Active == nil {
			state.Active = make(map[string]struct {
				Fingerprint string `json:"fingerprint"`
				DisplayName string `json:"displayName"`
			})
		}
	}

	currentAbnormal := make(map[string]bool)
	changed := false
	nowStr := time.Now().Format("2006-01-02 15:04:05")

	for _, t := range tasks {
		if t.Status == "正常" {
			continue
		}
		currentAbnormal[t.TaskName] = true
		fp := taskFingerprint(t)
		if prev, ok := state.Active[t.TaskName]; ok && prev.Fingerprint == fp {
			continue
		}
		var b strings.Builder
		fmt.Fprintf(&b, "[%s] [异常] %s\r\n任务：%s\r\n任务状态：%s\r\n退出码：%s\r\n说明：%s\r\n最近执行：%s\r\n下次执行：%s\r\n",
			nowStr, t.Name, t.TaskName, t.TaskState, t.ResultCode, t.Message, t.LastRun, t.NextRun)
		for _, ep := range t.ErrorPaths {
			fmt.Fprintf(&b, "[错误文件] %s\r\n%s\r\n", ep, GetLogTail(ep, 12))
		}
		fmt.Fprintf(&b, "[运行日志] %s\r\n%s\r\n%s\r\n\r\n", t.LogPath, GetLogTail(t.LogPath, 12), strings.Repeat("=", 72))
		appendExceptionEntry(cfg, b.String())

		state.Active[t.TaskName] = struct {
			Fingerprint string `json:"fingerprint"`
			DisplayName string `json:"displayName"`
		}{Fingerprint: fp, DisplayName: t.Name}
		alerts = append(alerts, AlertItem{
			TaskName:      t.TaskName,
			Name:          t.Name,
			Status:        t.Status,
			Message:       t.Message,
			IsAuthBlocked: t.IsAuthBlocked,
			Fingerprint:   fp,
		})
		changed = true
	}

	for taskName, prev := range state.Active {
		if currentAbnormal[taskName] {
			continue
		}
		display := prev.DisplayName
		if strings.TrimSpace(display) == "" {
			display = taskName
		}
		entry := fmt.Sprintf("[%s] [恢复] %s\r\n任务：%s\r\n说明：任务状态已恢复正常。\r\n%s\r\n\r\n",
			nowStr, display, taskName, strings.Repeat("=", 72))
		appendExceptionEntry(cfg, entry)
		delete(state.Active, taskName)
		changed = true
	}

	if changed {
		_ = config.WriteJSONAtomic(cfg.ExceptionStatePath, state)
	}
	return alerts
}

func appendExceptionEntry(cfg *config.Config, text string) {
	RotateLogIfNeeded(cfg.ExceptionHistoryPath, cfg.LogRotateMaxBytes, cfg.LogRotateKeepCount)
	f, err := os.OpenFile(cfg.ExceptionHistoryPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = f.WriteString(text)
}

// GetExceptionHistoryTail 读取监控异常台账尾部。
func GetExceptionHistoryTail(cfg *config.Config, tailLines int) string {
	if _, err := os.Stat(cfg.ExceptionHistoryPath); os.IsNotExist(err) {
		return "尚未记录到监控异常。"
	}
	if tailLines < 80 {
		tailLines = 80
	}
	return GetLogTail(cfg.ExceptionHistoryPath, tailLines)
}

// TestAutoStartEnabled 检测当前可执行文件是否已配置开机静默自动启动。
func TestAutoStartEnabled(cfg *config.Config) bool {
	exe, err := os.Executable()
	if err != nil {
		return false
	}
	expectedSilent := fmt.Sprintf(`"%s" -silent`, exe)
	expectedPlain := fmt.Sprintf(`"%s"`, exe)
	k, err := registry.OpenKey(registry.CURRENT_USER, cfg.AutoStartRegistrySubKey, registry.QUERY_VALUE)
	if err != nil {
		return false
	}
	defer k.Close()
	val, _, err := k.GetStringValue(cfg.AutoStartValueName)
	if err != nil {
		return false
	}
	trimmed := strings.TrimSpace(val)
	return strings.EqualFold(trimmed, expectedSilent) || strings.EqualFold(trimmed, expectedPlain)
}

// SetAutoStartEnabled 开关开机静默自动启动（带 -silent 参数无感驻留托盘，彻底告别 VBS/pwsh）。
func SetAutoStartEnabled(cfg *config.Config, enabled bool) (bool, error) {
	exe, err := os.Executable()
	if err != nil {
		return false, err
	}
	k, _, err := registry.CreateKey(registry.CURRENT_USER, cfg.AutoStartRegistrySubKey, registry.SET_VALUE|registry.QUERY_VALUE)
	if err != nil {
		return false, err
	}
	defer k.Close()

	if enabled {
		if err := k.SetStringValue(cfg.AutoStartValueName, fmt.Sprintf(`"%s" -silent`, exe)); err != nil {
			return false, err
		}
	} else {
		_ = k.DeleteValue(cfg.AutoStartValueName)
	}
	actual := TestAutoStartEnabled(cfg)
	if actual != enabled {
		return actual, fmt.Errorf("开机自动启动回读校验不一致")
	}
	return actual, nil
}
