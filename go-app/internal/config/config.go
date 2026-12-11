package config

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// TaskDefinition 描述一条受监控的后台计划任务配置。
type TaskDefinition struct {
	DisplayName          string   `json:"display_name"`
	TaskName             string   `json:"task_name"`
	ScheduledTaskName    string   `json:"scheduled_task_name"`
	DefaultPeriodMinutes int      `json:"default_period_minutes"`
	RuntimeDir           string   `json:"runtime_dir"`
	LogPath              string   `json:"log_path"`
	LogTabIndex          int      `json:"log_tab_index"`
	ErrorPaths           []string `json:"error_paths"`
	AllowScheduleEdit    bool     `json:"allow_schedule_edit"`
	IncludeInRunAll      bool     `json:"include_in_run_all"`
	IsAutoReview         bool     `json:"is_auto_review"`
}

// RecipientOption 表示提测通知人候选项。
type RecipientOption struct {
	Name           string `json:"name"`
	OpenDingTalkID string `json:"open_dingtalk_id"`
	ZentaoAccount  string `json:"zentao_account"`
}

// NotificationSettings 表示提测通知人与禅道自动流转持久化配置。
type NotificationSettings struct {
	Version              int    `json:"version"`
	RecipientName        string `json:"recipient_name"`
	OpenDingTalkID       string `json:"open_dingtalk_id"`
	ZentaoAccount        string `json:"zentao_account"`
	AutoTransitionZentao bool   `json:"auto_transition_zentao"`
}

// Config 集中维护所有受监控路径与业务常量，与原 PowerShell 版本 100% 兼容。
type Config struct {
	AppTitle                         string
	MonitorRoot                      string
	MergeNotifyRoot                  string
	MergeReminderRoot                string
	ReviewReminderRoot               string
	AutoReviewRoot                   string
	AutoReviewAutomationRoot         string
	AutoReviewScheduledTaskName      string
	AutoReviewAutomationConfigPath   string
	AutoReviewSettingsPath           string
	AutoReviewCodexHome              string
	AutoReviewEffortOrder            []string
	AutoReviewBaselineEfforts        []string
	AutoReviewFollowCodexLabel       string
	AutoReviewRunStatusPath          string
	AutoReviewRunnerPath             string
	AutoReviewManualQueueDir         string
	AutoReviewManualQueueDrainerPath string
	AutoReviewStatePath              string
	AutoReviewFilterResultPath       string
	AutoReviewPanelFilterResultPath  string
	AutoReviewRunnerLogPath          string
	StateFile                        string
	NotificationSettingsPath         string
	RecipientsConfigPath             string
	ExceptionHistoryPath             string
	ExceptionStatePath               string
	AutoStartRegistrySubKey          string
	AutoStartValueName               string
	AppIconPath                      string
	MergeReminderBlockedPath         string
	MergeNotifyBlockedPath           string
	ReviewReminderBlockedPath        string
	RunningTaskResultCode            uint32
	AuthBlockedResultCode            uint32
	InstanceRefusedResultCode        uint32
	ScheduledTaskViewCacheSeconds    int
	LogRotateMaxBytes                int64
	LogRotateKeepCount               int
	Tasks                            []TaskDefinition
}

// Load 根据可执行文件所在位置或默认目录构建完整配置。
func Load() *Config {
	monitorRoot := resolveMonitorRoot()
	userProfile := os.Getenv("USERPROFILE")
	if userProfile == "" {
		userProfile = `C:\Users\your-user`
	}
	codexHome := filepath.Join(userProfile, ".codex")
	autoReviewAutoRoot := filepath.Join(codexHome, "automations", "gitlab-mr")

	cfg := &Config{
		AppTitle:                         "GitLab MR 任务监控",
		MonitorRoot:                      monitorRoot,
		MergeNotifyRoot:                  `C:\ai_work\your-repo\merge-test-notify`,
		MergeReminderRoot:                `C:\ai_work\your-repo\mr-merge-reminder`,
		ReviewReminderRoot:               `C:\ai_work\your-repo\mr-review-reminder`,
		AutoReviewRoot:                   `C:\ai_work\your-repo\mr-auto-review`,
		AutoReviewAutomationRoot:         autoReviewAutoRoot,
		AutoReviewScheduledTaskName:      "Codex-GitLab-MR-AutoReview",
		AutoReviewAutomationConfigPath:   filepath.Join(codexHome, "automations", "gitlab-mr-2", "automation.toml"),
		AutoReviewSettingsPath:           filepath.Join(autoReviewAutoRoot, "review-settings.json"),
		AutoReviewCodexHome:              codexHome,
		AutoReviewEffortOrder:            []string{"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"},
		AutoReviewBaselineEfforts:        []string{"low", "medium", "high", "xhigh"},
		AutoReviewFollowCodexLabel:       "跟随 Codex 配置",
		AutoReviewRunStatusPath:          filepath.Join(autoReviewAutoRoot, "run-status.json"),
		AutoReviewRunnerPath:             filepath.Join(autoReviewAutoRoot, "run-gitlab-mr-auto-review.ps1"),
		AutoReviewManualQueueDir:         filepath.Join(autoReviewAutoRoot, "manual-review-queue"),
		AutoReviewManualQueueDrainerPath: filepath.Join(autoReviewAutoRoot, "drain-manual-review-queue.ps1"),
		AutoReviewStatePath:              `C:\ai_work\your-repo\mr-auto-review\reviewed_state.json`,
		AutoReviewFilterResultPath:       `C:\ai_work\your-repo\mr-auto-review\opened_mr_filter_result.json`,
		AutoReviewPanelFilterResultPath:  `C:\ai_work\your-repo\mr-auto-review\opened_mr_filter_result.panel.json`,
		AutoReviewRunnerLogPath:          filepath.Join(autoReviewAutoRoot, "cli-runs", "runner.log"),
		StateFile:                        `C:\ai_work\your-repo\merge-test-notify\merged_mr_watch_state.json`,
		NotificationSettingsPath:         `C:\ai_work\your-repo\merge-test-notify\notification-settings.json`,
		RecipientsConfigPath:             filepath.Join(monitorRoot, "recipients.json"),
		ExceptionHistoryPath:             filepath.Join(monitorRoot, "monitor_exception_history.log"),
		ExceptionStatePath:               filepath.Join(monitorRoot, "monitor_exception_state.json"),
		AutoStartRegistrySubKey:          `Software\Microsoft\Windows\CurrentVersion\Run`,
		AutoStartValueName:               "Codex-MRMergeNotifyStatus",
		AppIconPath:                      filepath.Join(monitorRoot, "assets", "gitlab.ico"),
		MergeReminderBlockedPath:         `C:\ai_work\your-repo\mr-merge-reminder\dws-auth-blocked.json`,
		MergeNotifyBlockedPath:           `C:\ai_work\your-repo\merge-test-notify\dws-auth-blocked.json`,
		ReviewReminderBlockedPath:        `C:\ai_work\your-repo\mr-review-reminder\dws-auth-blocked.json`,
		RunningTaskResultCode:            267009,
		AuthBlockedResultCode:            2,
		InstanceRefusedResultCode:        2147946720,
		ScheduledTaskViewCacheSeconds:    10,
		LogRotateMaxBytes:                2 * 1024 * 1024,
		LogRotateKeepCount:               5,
	}

	cfg.Tasks = []TaskDefinition{
		{
			DisplayName:          "合并提测通知",
			TaskName:             "Codex-PRMergeNotify-Prefilter",
			ScheduledTaskName:    "Codex-PRMergeNotify-Prefilter",
			DefaultPeriodMinutes: 2,
			RuntimeDir:           cfg.MergeNotifyRoot,
			LogPath:              filepath.Join(cfg.MergeNotifyRoot, "prefilter.log"),
			LogTabIndex:          0,
			ErrorPaths: []string{
				filepath.Join(cfg.MergeNotifyRoot, "last_prefilter_error.txt"),
				cfg.MergeNotifyBlockedPath,
			},
			AllowScheduleEdit: true,
			IncludeInRunAll:   true,
			IsAutoReview:      false,
		},
		{
			DisplayName:          "审核通过合并提醒",
			TaskName:             "Codex-MRMergeReminder-Script",
			ScheduledTaskName:    "Codex-MRMergeReminder-Script",
			DefaultPeriodMinutes: 30,
			RuntimeDir:           cfg.MergeReminderRoot,
			LogPath:              filepath.Join(cfg.MergeReminderRoot, "script.log"),
			LogTabIndex:          1,
			ErrorPaths: []string{
				filepath.Join(cfg.MergeReminderRoot, "last_run_error.txt"),
				cfg.MergeReminderBlockedPath,
			},
			AllowScheduleEdit: true,
			IncludeInRunAll:   true,
			IsAutoReview:      false,
		},
		{
			DisplayName:          "待审核 MR 催审",
			TaskName:             "Codex-MRReviewReminder-Script",
			ScheduledTaskName:    "Codex-MRReviewReminder-Script",
			DefaultPeriodMinutes: 2,
			RuntimeDir:           cfg.ReviewReminderRoot,
			LogPath:              filepath.Join(cfg.ReviewReminderRoot, "script.log"),
			LogTabIndex:          2,
			ErrorPaths: []string{
				filepath.Join(cfg.ReviewReminderRoot, "last_run_error.txt"),
				cfg.ReviewReminderBlockedPath,
			},
			AllowScheduleEdit: true,
			IncludeInRunAll:   true,
			IsAutoReview:      false,
		},
		{
			DisplayName:          "MR 自动代码审查",
			TaskName:             "gitlab-mr-2",
			ScheduledTaskName:    cfg.AutoReviewScheduledTaskName,
			DefaultPeriodMinutes: 10,
			RuntimeDir:           cfg.AutoReviewRoot,
			LogPath:              cfg.AutoReviewRunnerLogPath,
			LogTabIndex:          3,
			ErrorPaths:           nil,
			AllowScheduleEdit:    true,
			IncludeInRunAll:      false,
			IsAutoReview:         true,
		},
	}

	return cfg
}

func resolveMonitorRoot() string {
	const defaultRoot = `C:\ai_work\your-repo\merge-notify-status`
	if exe, err := os.Executable(); err == nil {
		dir := filepath.Dir(exe)
		if _, err := os.Stat(filepath.Join(dir, "recipients.json")); err == nil {
			return dir
		}
		parent := filepath.Dir(dir)
		if _, err := os.Stat(filepath.Join(parent, "recipients.json")); err == nil {
			return parent
		}
	}
	return defaultRoot
}

// FindTask 按 TaskName 或 ScheduledTaskName 查找任务定义。
func (c *Config) FindTask(name string) *TaskDefinition {
	for i := range c.Tasks {
		if strings.EqualFold(c.Tasks[i].TaskName, name) || strings.EqualFold(c.Tasks[i].ScheduledTaskName, name) {
			return &c.Tasks[i]
		}
	}
	return nil
}

// GetRecipientOptions 从外置 recipients.json 读取候选提测通知人，异常时回退示例默认名单。
func (c *Config) GetRecipientOptions() []RecipientOption {
	fallback := []RecipientOption{
		{Name: "TesterA", OpenDingTalkID: "YOUR_DINGTALK_OPEN_ID_A", ZentaoAccount: "tester_a"},
		{Name: "TesterB", OpenDingTalkID: "YOUR_DINGTALK_OPEN_ID_B", ZentaoAccount: "tester_b"},
	}
	fallbackZentao := map[string]string{"TesterA": "tester_a", "TesterB": "tester_b"}
	raw, err := os.ReadFile(c.RecipientsConfigPath)
	if err != nil {
		return fallback
	}
	raw = StripUTF8BOM(raw)
	var doc struct {
		Recipients []RecipientOption `json:"recipients"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return fallback
	}
	out := make([]RecipientOption, 0, len(doc.Recipients))
	for _, r := range doc.Recipients {
		name := strings.TrimSpace(r.Name)
		id := strings.TrimSpace(r.OpenDingTalkID)
		zt := strings.TrimSpace(r.ZentaoAccount)
		if zt == "" {
			zt = fallbackZentao[name]
		}
		if name != "" && id != "" {
			out = append(out, RecipientOption{Name: name, OpenDingTalkID: id, ZentaoAccount: zt})
		}
	}
	if len(out) == 0 {
		return fallback
	}
	return out
}

// GetNotificationSettings 读取当前生效的提测通知人与禅道自动流转配置。
func (c *Config) GetNotificationSettings() NotificationSettings {
	opts := c.GetRecipientOptions()
	def := opts[0]
	for _, o := range opts {
		if o.Name == "TesterA" {
			def = o
			break
		}
	}
	autoTransition := true
	matched := def
	raw, err := os.ReadFile(c.NotificationSettingsPath)
	if err == nil {
		var saved struct {
			RecipientName        string `json:"recipient_name"`
			AutoTransitionZentao *bool  `json:"auto_transition_zentao"`
		}
		if json.Unmarshal(StripUTF8BOM(raw), &saved) == nil {
			if saved.AutoTransitionZentao != nil {
				autoTransition = *saved.AutoTransitionZentao
			}
			for _, o := range opts {
				if o.Name == saved.RecipientName {
					matched = o
					break
				}
			}
		}
	}
	return NotificationSettings{
		Version:              1,
		RecipientName:        matched.Name,
		OpenDingTalkID:       matched.OpenDingTalkID,
		ZentaoAccount:        matched.ZentaoAccount,
		AutoTransitionZentao: autoTransition,
	}
}

// SaveNotificationSettings 原子写入提测通知人及禅道自动流转设置并回读校验。
func (c *Config) SaveNotificationSettings(recipientName string, autoTransitionZentao bool) (NotificationSettings, error) {
	opts := c.GetRecipientOptions()
	var matched *RecipientOption
	for i := range opts {
		if opts[i].Name == recipientName {
			matched = &opts[i]
			break
		}
	}
	if matched == nil {
		return NotificationSettings{}, fmt.Errorf("不支持的通知人：%s", recipientName)
	}
	val := NotificationSettings{
		Version:              1,
		RecipientName:        matched.Name,
		OpenDingTalkID:       matched.OpenDingTalkID,
		ZentaoAccount:        matched.ZentaoAccount,
		AutoTransitionZentao: autoTransitionZentao,
	}
	if err := WriteJSONAtomic(c.NotificationSettingsPath, val); err != nil {
		return NotificationSettings{}, err
	}
	saved := c.GetNotificationSettings()
	if saved.RecipientName != matched.Name || saved.OpenDingTalkID != matched.OpenDingTalkID || saved.AutoTransitionZentao != autoTransitionZentao {
		return NotificationSettings{}, fmt.Errorf("通知人设置保存后回读不一致")
	}
	return saved, nil
}

// StripUTF8BOM 去除 UTF-8 文件头的 BOM 字节。
func StripUTF8BOM(b []byte) []byte {
	if len(b) >= 3 && b[0] == 0xEF && b[1] == 0xBB && b[2] == 0xBF {
		return b[3:]
	}
	return b
}

// WriteJSONAtomic 以 UTF-8 无 BOM 原子写入 JSON 文件。
func WriteJSONAtomic(path string, v any) error {
	parent := filepath.Dir(path)
	if parent != "" {
		if err := os.MkdirAll(parent, 0o755); err != nil {
			return err
		}
	}
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	tmpPath := fmt.Sprintf("%s.%d.tmp", path, os.Getpid())
	if err := os.WriteFile(tmpPath, data, 0o644); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, path); err != nil {
		_ = os.Remove(path)
		if err2 := os.Rename(tmpPath, path); err2 != nil {
			_ = os.Remove(tmpPath)
			return err2
		}
	}
	return nil
}
