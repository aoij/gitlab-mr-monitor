package autoreview

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"

	"gitlab-mr-monitor/internal/config"
	"gitlab-mr-monitor/internal/monitor"
	"gitlab-mr-monitor/internal/scheduler"
)

// AutoReviewSettings 对应 review-settings.json。
type AutoReviewSettings struct {
	Version           int    `json:"version"`
	FollowCodexConfig bool   `json:"follow_codex_config"`
	Model             string `json:"model"`
	ReasoningEffort   string `json:"reasoning_effort"`
}

// RuntimeInfo 描述当前 Codex config.toml 生效模型信息。
type RuntimeInfo struct {
	Model    string `json:"model"`
	Effort   string `json:"effort"`
	Provider string `json:"provider"`
	BaseURL  string `json:"base_url"`
}

// ReportItem 描述一份近 30 天的 MR 审核报告摘要。
type ReportItem struct {
	ReviewedAt      time.Time `json:"-"`
	ReviewedAtText  string    `json:"reviewed_at"`
	Iid             int       `json:"iid"`
	Title           string    `json:"title"`
	HeadSha         string    `json:"head_sha"`
	Outcome         string    `json:"outcome"`
	Risk            string    `json:"risk"`
	Model           string    `json:"model"`
	ReasoningEffort string    `json:"reasoning_effort"`
	ReportPath      string    `json:"report_path"`
}

// PendingMR 描述待审队列中的单条 MR 状态。
type PendingMR struct {
	ProjectPath      string      `json:"project_path"`
	Iid              int         `json:"iid"`
	Title            string      `json:"title"`
	Author           string      `json:"author"`
	Branch           string      `json:"branch"`
	HeadSha          string      `json:"head_sha"`
	ReviewedHeadSha  string      `json:"reviewed_head_sha"`
	HeadReviewStatus string      `json:"head_review_status"`
	StaleApproval    bool        `json:"stale_approval"`
	UpdatedAt        string      `json:"updated_at"`
	CurrentState     string      `json:"current_state"`
	Reviewable       bool        `json:"reviewable"`
	NeedsAttention   bool        `json:"needs_attention"`
	IsReviewing      bool        `json:"is_reviewing"`
	WebURL           string      `json:"web_url"`
	Report           *ReportItem `json:"report"`
}

// LiveProgress 描述正在进行中的自动审查可视化进度条信息。
type LiveProgress struct {
	Active        bool   `json:"active"`
	ToolCalls     int    `json:"tool_calls"`
	ToolBudget    int    `json:"tool_budget"`
	Percent       int    `json:"percent"`
	CurrentAction string `json:"current_action"`
	ElapsedText   string `json:"elapsed_text"`
	Stage         string `json:"stage"`
}

// DetailSnapshot 供自动审查控制台页面一次性拉取。
type DetailSnapshot struct {
	Health           monitor.TaskHealth  `json:"health"`
	Pending          []PendingMR         `json:"pending"`
	ProgressText     string              `json:"progress_text"`
	LiveLines        []string            `json:"live_lines"`
	LiveProgress     LiveProgress        `json:"live_progress"`
	Settings         AutoReviewSettings  `json:"settings"`
	Runtime          RuntimeInfo         `json:"runtime"`
	EffortsByModel   map[string][]string `json:"efforts_by_model"`
	ModelOrder       []string            `json:"model_order"`
	FollowLabel      string              `json:"follow_label"`
	FilterRefreshing bool                `json:"filter_refreshing"`
	LastFilterError  string              `json:"last_filter_error"`
}

// SubmitSelectionResult 返回手动插队提交结果。
type SubmitSelectionResult struct {
	AddedIids           []int `json:"added_iids"`
	SkippedIids         []int `json:"skipped_iids"`
	RejectedIids        []int `json:"rejected_iids"`
	PendingRequestCount int   `json:"pending_request_count"`
	QueuedIidCount      int   `json:"queued_iid_count"`
}

// Service 封装全部自动审查业务逻辑与内存缓存。
type Service struct {
	cfg   *config.Config
	sched *scheduler.Client

	mu                 sync.Mutex
	diskCache          map[string]diskCacheEntry
	reportIndexCache   *reportIndexBundle
	warnCountCache     map[string]warnCacheEntry
	filterRefreshing   bool
	lastFilterError    string
	filterCancel       context.CancelFunc
}

type diskCacheEntry struct {
	sig    string
	report ReportItem
}

type reportIndexBundle struct {
	sig       string
	checkedAt time.Time
	reports   []ReportItem
}

type warnCacheEntry struct {
	sig   string
	count int
}

var (
	rxTomlModel      = regexp.MustCompile(`(?m)^\s*model\s*=\s*["']([^"']+)["']`)
	rxTomlEffort     = regexp.MustCompile(`(?m)^\s*model_reasoning_effort\s*=\s*["']([^"']+)["']`)
	rxTomlCatalog    = regexp.MustCompile(`(?m)^\s*model_catalog_json\s*=\s*["']([^"']+)["']`)
	rxTomlProvider   = regexp.MustCompile(`(?m)^\s*model_provider\s*=\s*["']([^"']+)["']`)
	rxTomlBaseURL    = regexp.MustCompile(`(?m)^\s*base_url\s*=\s*["']([^"']+)["']`)
	rxTomlStatus     = regexp.MustCompile(`(?m)^status\s*=\s*"([^"]+)"`)
	rxMrDir          = regexp.MustCompile(`^mr-(\d+)$`)
	rxFileHeadSha    = regexp.MustCompile(`review-head-([0-9a-f]+)`)
	rxHeadSha        = regexp.MustCompile(`(?im)^\s*-\s*head_sha\s*[:：]\s*` + "`?" + `([0-9a-f]{7,64})`)
	rxMrTitle        = regexp.MustCompile(`(?im)^\s*-\s*MR[：:]\s*(.+)$`)
	rxSevCrit        = regexp.MustCompile(`(?im)^\s*-\s*严重\s*[:：]\s*(\d+)`)
	rxSevHigh        = regexp.MustCompile(`(?im)^\s*-\s*高\s*[:：]\s*(\d+)`)
	rxSevMed         = regexp.MustCompile(`(?im)^\s*-\s*中\s*[:：]\s*(\d+)`)
	rxSevLow         = regexp.MustCompile(`(?im)^\s*-\s*低\s*[:：]\s*(\d+)`)
	rxOutTimeout     = regexp.MustCompile(`(?im)^\s*(?:-\s*outcome\s*[:：]\s*)?审查未完成`)
	rxOutFix         = regexp.MustCompile(`(?im)^\s*(?:-\s*outcome\s*[:：]\s*)?需要修复`)
	rxOutPass        = regexp.MustCompile(`(?im)^\s*(?:-\s*outcome\s*[:：]\s*)?(审核通过|建议合并)`)
	rxWarnWord       = regexp.MustCompile(`\bWARN\b`)
	rxCodexExit      = regexp.MustCompile(`Codex (?:CLI exited with code|命令异常退出，退出码)\s*(-?\d+)`)
	rxUpstreamErr    = regexp.MustCompile(`unexpected status|上游请求参数无效|model_not_found|所有供应商已熔断|stream disconnected|Service Unavailable|手动停止`)
)

// NewService 创建自动审查服务实例。
func NewService(cfg *config.Config, sched *scheduler.Client) *Service {
	return &Service{
		cfg:            cfg,
		sched:          sched,
		diskCache:      make(map[string]diskCacheEntry),
		warnCountCache: make(map[string]warnCacheEntry),
	}
}

func readJSONMap(path string) map[string]any {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var m map[string]any
	if json.Unmarshal(config.StripUTF8BOM(raw), &m) != nil {
		return nil
	}
	return m
}

func mapStr(m map[string]any, key, def string) string {
	if m == nil {
		return def
	}
	v, ok := m[key]
	if !ok || v == nil {
		return def
	}
	switch t := v.(type) {
	case string:
		return t
	case float64:
		if t == float64(int64(t)) {
			return strconv.FormatInt(int64(t), 10)
		}
		return strconv.FormatFloat(t, 'f', -1, 64)
	case bool:
		return strconv.FormatBool(t)
	default:
		return fmt.Sprint(t)
	}
}

func mapInt(m map[string]any, key string, def int) int {
	if m == nil {
		return def
	}
	v, ok := m[key]
	if !ok || v == nil {
		return def
	}
	switch t := v.(type) {
	case float64:
		return int(t)
	case int:
		return t
	case int64:
		return int(t)
	case string:
		if n, err := strconv.Atoi(strings.TrimSpace(t)); err == nil {
			return n
		}
	}
	return def
}

func mapInt64(m map[string]any, key string) (int64, bool) {
	if m == nil {
		return 0, false
	}
	v, ok := m[key]
	if !ok || v == nil {
		return 0, false
	}
	switch t := v.(type) {
	case float64:
		return int64(t), true
	case int64:
		return t, true
	case string:
		if n, err := strconv.ParseInt(strings.TrimSpace(t), 10, 64); err == nil {
			return n, true
		}
	}
	return 0, false
}

func mapBool(m map[string]any, key string, def bool) bool {
	if m == nil {
		return def
	}
	v, ok := m[key]
	if !ok || v == nil {
		return def
	}
	if b, ok := v.(bool); ok {
		return b
	}
	return def
}

func mapObj(m map[string]any, key string) map[string]any {
	if m == nil {
		return nil
	}
	if sub, ok := m[key].(map[string]any); ok {
		return sub
	}
	return nil
}

func mapSlice(m map[string]any, key string) []any {
	if m == nil {
		return nil
	}
	if arr, ok := m[key].([]any); ok {
		return arr
	}
	return nil
}

func getProcessStartDotNetTicks(pid uint32) (int64, bool) {
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, pid)
	if err != nil {
		return 0, false
	}
	defer windows.CloseHandle(h)
	var exitCode uint32
	if err := windows.GetExitCodeProcess(h, &exitCode); err == nil && exitCode != 259 { // STILL_ACTIVE = 259
		return 0, false
	}
	var creation, exit, kernel, user windows.Filetime
	if err := windows.GetProcessTimes(h, &creation, &exit, &kernel, &user); err != nil {
		return 0, true
	}
	// Windows FILETIME (1601-01-01 起 100ns) 转 .NET DateTime UTC Ticks (0001-01-01 起 100ns)
	ft := (int64(creation.HighDateTime) << 32) | int64(creation.LowDateTime)
	const fileTimeToDotNetTicksOffset int64 = 504911232000000000
	return ft + fileTimeToDotNetTicksOffset, true
}

func isProcessAlive(pid uint32) bool {
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, pid)
	if err != nil {
		return false
	}
	defer windows.CloseHandle(h)
	var exitCode uint32
	if err := windows.GetExitCodeProcess(h, &exitCode); err == nil {
		return exitCode == 259
	}
	return true
}

// TestRunActive 带 PID 与启动时间双重校验，判断自动审查是否真实运行中。
func (s *Service) TestRunActive(runStatus map[string]any) bool {
	if mapStr(runStatus, "status", "") != "running" {
		return false
	}
	runnerID := mapInt(runStatus, "runner_process_id", 0)
	ownerID := runnerID
	if ownerID <= 0 {
		ownerID = mapInt(runStatus, "process_id", 0)
	}
	if ownerID <= 0 {
		return false
	}
	ticks, alive := getProcessStartDotNetTicks(uint32(ownerID))
	if !alive {
		return false
	}
	expectedTicks, hasTicks := mapInt64(runStatus, "runner_process_start_utc_ticks")
	if runnerID <= 0 || !hasTicks || ticks == 0 {
		return true
	}
	// 允许 1 秒以内的计时舍入误差
	diff := ticks - expectedTicks
	if diff < 0 {
		diff = -diff
	}
	return diff <= 10_000_000
}

// StopRun 安全强制终止正在运行的自动审查进程，并回写 run-status.json。
func (s *Service) StopRun() ([]int, error) {
	runStatus := readJSONMap(s.cfg.AutoReviewRunStatusPath)
	if !s.TestRunActive(runStatus) {
		return nil, fmt.Errorf("当前没有正在运行的自动审查进程")
	}
	candidates := []int{
		mapInt(runStatus, "process_id", 0),
		mapInt(runStatus, "runner_process_id", 0),
	}
	killed := make([]int, 0, 2)
	seen := make(map[int]bool)
	for _, pid := range candidates {
		if pid <= 0 || seen[pid] {
			continue
		}
		seen[pid] = true
		if !isProcessAlive(uint32(pid)) {
			continue
		}
		if h, err := windows.OpenProcess(windows.PROCESS_TERMINATE, false, uint32(pid)); err == nil {
			errTerm := windows.TerminateProcess(h, 1)
			_ = windows.CloseHandle(h)
			if errTerm == nil {
				killed = append(killed, pid)
			}
		}
	}
	if len(killed) == 0 {
		return nil, fmt.Errorf("未能终止自动审查进程，请确认进程是否已自行结束")
	}
	nowISO := time.Now().Format(time.RFC3339)
	runStatus["status"] = "failed"
	runStatus["stage"] = "已由监控面板手动中止"
	runStatus["error"] = "用户通过监控面板手动停止本轮自动审查。"
	runStatus["updated_at"] = nowISO
	runStatus["completed_at"] = nowISO
	_ = config.WriteJSONAtomic(s.cfg.AutoReviewRunStatusPath, runStatus)
	return killed, nil
}

// EffectiveFilterResultPath 取共享扫描结果与面板独立快照中较新的一份。
func (s *Service) EffectiveFilterResultPath() string {
	sharedInfo, errS := os.Stat(s.cfg.AutoReviewFilterResultPath)
	panelInfo, errP := os.Stat(s.cfg.AutoReviewPanelFilterResultPath)
	if errP == nil && (errS != nil || panelInfo.ModTime().After(sharedInfo.ModTime())) {
		return s.cfg.AutoReviewPanelFilterResultPath
	}
	return s.cfg.AutoReviewFilterResultPath
}

// GetRuntimeInfo 读取当前 Codex config.toml 的默认模型与供应商。
func (s *Service) GetRuntimeInfo() RuntimeInfo {
	info := RuntimeInfo{}
	raw, err := os.ReadFile(filepath.Join(s.cfg.AutoReviewCodexHome, "config.toml"))
	if err != nil {
		return info
	}
	text := string(config.StripUTF8BOM(raw))
	if m := rxTomlModel.FindStringSubmatch(text); len(m) > 1 {
		info.Model = m[1]
	}
	if m := rxTomlEffort.FindStringSubmatch(text); len(m) > 1 {
		info.Effort = m[1]
	}
	if m := rxTomlProvider.FindStringSubmatch(text); len(m) > 1 {
		info.Provider = m[1]
		secRx := regexp.MustCompile(`(?ms)^\s*\[model_providers\.` + regexp.QuoteMeta(info.Provider) + `\]\s*(.*?)(?:^\s*\[|\z)`)
		if sm := secRx.FindStringSubmatch(text); len(sm) > 1 {
			if bm := rxTomlBaseURL.FindStringSubmatch(sm[1]); len(bm) > 1 {
				info.BaseURL = bm[1]
			}
		}
	}
	return info
}

// GetEffortsByModel 返回可选模型顺序及各模型支持的推理档位。
func (s *Service) GetEffortsByModel() (map[string][]string, []string) {
	runtime := s.GetRuntimeInfo()
	efforts := make(map[string][]string)
	order := []string{s.cfg.AutoReviewFollowCodexLabel}
	efforts[s.cfg.AutoReviewFollowCodexLabel] = []string{}

	orderLevels := func(raw []string) []string {
		set := make(map[string]bool)
		for _, v := range raw {
			if v != "" {
				set[v] = true
			}
		}
		for _, base := range s.cfg.AutoReviewBaselineEfforts {
			set[base] = true
		}
		res := make([]string, 0, len(set))
		for _, k := range s.cfg.AutoReviewEffortOrder {
			if set[k] {
				res = append(res, k)
			}
		}
		if len(res) == 0 {
			for k := range set {
				res = append(res, k)
			}
		}
		return res
	}

	rawToml, err := os.ReadFile(filepath.Join(s.cfg.AutoReviewCodexHome, "config.toml"))
	if err == nil {
		text := string(config.StripUTF8BOM(rawToml))
		if cm := rxTomlCatalog.FindStringSubmatch(text); len(cm) > 1 {
			catPath := cm[1]
			if !filepath.IsAbs(catPath) {
				catPath = filepath.Join(s.cfg.AutoReviewCodexHome, catPath)
			}
			if cat := readJSONMap(catPath); cat != nil {
				modelsMap := make(map[string][]string)
				slugs := make([]string, 0)
				for _, item := range mapSlice(cat, "models") {
					mo, ok := item.(map[string]any)
					if !ok {
						continue
					}
					slug := strings.TrimSpace(mapStr(mo, "slug", ""))
					if slug == "" {
						continue
					}
					lvls := make([]string, 0)
					for _, lv := range mapSlice(mo, "supported_reasoning_levels") {
						if lo, ok := lv.(map[string]any); ok {
							if ef := strings.TrimSpace(mapStr(lo, "effort", "")); ef != "" {
								lvls = append(lvls, ef)
							}
						}
					}
					modelsMap[slug] = lvls
					slugs = append(slugs, slug)
				}
				if len(modelsMap) > 0 {
					orderedSlugs := make([]string, 0, len(slugs))
					if runtime.Model != "" {
						if _, ok := modelsMap[runtime.Model]; ok {
							orderedSlugs = append(orderedSlugs, runtime.Model)
						}
					}
					for _, sl := range slugs {
						if sl != runtime.Model {
							orderedSlugs = append(orderedSlugs, sl)
						}
					}
					for _, sl := range orderedSlugs {
						lv := append([]string{}, modelsMap[sl]...)
						if sl == runtime.Model && runtime.Effort != "" {
							lv = append(lv, runtime.Effort)
						}
						efforts[sl] = orderLevels(lv)
						order = append(order, sl)
					}
					return efforts, order
				}
			}
		}
	}

	if runtime.Model != "" {
		efforts[runtime.Model] = orderLevels([]string{runtime.Effort})
		order = append(order, runtime.Model)
	}
	return efforts, order
}

// GetSettings 读取当前生效的审查模型配置。
func (s *Service) GetSettings() AutoReviewSettings {
	rt := s.GetRuntimeInfo()
	defModel := rt.Model
	if defModel == "" {
		defModel = "deepseek-v4.1-flash"
	}
	defEffort := rt.Effort
	if defEffort == "" {
		defEffort = "xhigh"
	}
	def := AutoReviewSettings{
		Version:           1,
		FollowCodexConfig: true,
		Model:             defModel,
		ReasoningEffort:   defEffort,
	}
	m := readJSONMap(s.cfg.AutoReviewSettingsPath)
	if m == nil || mapBool(m, "follow_codex_config", true) {
		return def
	}
	model := mapStr(m, "model", "")
	effort := mapStr(m, "reasoning_effort", "")
	efforts, _ := s.GetEffortsByModel()
	allowed, ok := efforts[model]
	if !ok {
		return def
	}
	validEffort := false
	for _, e := range allowed {
		if e == effort {
			validEffort = true
			break
		}
	}
	if !validEffort {
		return def
	}
	return AutoReviewSettings{
		Version:           1,
		FollowCodexConfig: false,
		Model:             model,
		ReasoningEffort:   effort,
	}
}

// SaveSettings 保存模型与推理档位设置并回读确认。
func (s *Service) SaveSettings(model, effort string) (AutoReviewSettings, error) {
	follow := (model == s.cfg.AutoReviewFollowCodexLabel)
	if follow {
		rt := s.GetRuntimeInfo()
		if rt.Model != "" {
			model = rt.Model
		} else {
			model = "deepseek-v4.1-flash"
		}
		if rt.Effort != "" {
			effort = rt.Effort
		} else {
			effort = "xhigh"
		}
	} else {
		efforts, _ := s.GetEffortsByModel()
		allowed, ok := efforts[model]
		valid := false
		if ok {
			for _, e := range allowed {
				if e == effort {
					valid = true
					break
				}
			}
		}
		if !valid {
			return AutoReviewSettings{}, fmt.Errorf("模型 %s 不支持能力档位 %s", model, effort)
		}
	}
	val := AutoReviewSettings{
		Version:           1,
		FollowCodexConfig: follow,
		Model:             model,
		ReasoningEffort:   effort,
	}
	if err := config.WriteJSONAtomic(s.cfg.AutoReviewSettingsPath, val); err != nil {
		return AutoReviewSettings{}, err
	}
	saved := s.GetSettings()
	if saved.Model != model || saved.ReasoningEffort != effort {
		return AutoReviewSettings{}, fmt.Errorf("模型设置保存后回读不一致")
	}
	return saved, nil
}

// FormatModelText 格式化模型与推理档位说明。
func FormatModelText(model, effort string, follow bool, provider string) string {
	if strings.TrimSpace(model) == "" {
		model = "未知"
	}
	effText := map[string]string{
		"none": "关闭", "minimal": "极低", "low": "低", "medium": "中",
		"high": "高", "xhigh": "极高", "max": "最高", "ultra": "超高",
	}[effort]
	if effText == "" {
		if effort == "" {
			effText = "未知"
		} else {
			effText = effort
		}
	}
	if !follow {
		return fmt.Sprintf("%s / %s", model, effText)
	}
	if strings.TrimSpace(provider) == "" {
		provider = "随 Codex 配置"
	}
	return fmt.Sprintf("跟随 Codex 配置（%s / %s；供应商 %s）", model, effText, provider)
}

func convertRunStatusText(st string) string {
	switch st {
	case "running":
		return "运行中"
	case "completed":
		return "已完成"
	case "failed":
		return "失败"
	case "interrupted":
		return "已中断"
	default:
		if st == "" {
			return "未知"
		}
		return st
	}
}

func (s *Service) getAutomationStatus() string {
	if view, err := s.sched.GetTaskView(s.cfg.AutoReviewScheduledTaskName, 10, false); err == nil && view != nil {
		if view.State == "Disabled" {
			return "PAUSED"
		}
		return "ACTIVE"
	}
	raw, err := os.ReadFile(s.cfg.AutoReviewAutomationConfigPath)
	if err != nil {
		return "MISSING"
	}
	if m := rxTomlStatus.FindStringSubmatch(string(raw)); len(m) > 1 {
		return m[1]
	}
	return "UNKNOWN"
}

// GetPendingCountFast 轻量统计匹配ReviewerA的 opened MR 数量，不扫报告，供托盘心跳零延迟使用。
func (s *Service) GetPendingCountFast() int {
	fr := readJSONMap(s.EffectiveFilterResultPath())
	if fr == nil {
		return 0
	}
	count := 0
	for _, item := range mapSlice(fr, "mrs") {
		if mo, ok := item.(map[string]any); ok {
			if len(mapSlice(mo, "matched_reviewers")) > 0 {
				count++
			}
		}
	}
	return count
}

func (s *Service) buildReportSignature() string {
	parts := make([]string, 0, 128)
	parts = append(parts, "date="+time.Now().Format("2006-01-02"))
	for _, p := range []string{s.cfg.AutoReviewStatePath, s.EffectiveFilterResultPath()} {
		if st, err := os.Stat(p); err == nil {
			parts = append(parts, fmt.Sprintf("file=%s|%d|%d", p, st.Size(), st.ModTime().UnixNano()))
		} else {
			parts = append(parts, "file="+p+"|missing")
		}
	}
	entries, err := os.ReadDir(s.cfg.AutoReviewRoot)
	if err == nil {
		for _, e := range entries {
			if !e.IsDir() || !rxMrDir.MatchString(e.Name()) {
				continue
			}
			dir := filepath.Join(s.cfg.AutoReviewRoot, e.Name())
			files, err := os.ReadDir(dir)
			if err != nil {
				continue
			}
			for _, f := range files {
				if f.IsDir() || !strings.HasSuffix(strings.ToLower(f.Name()), ".md") || !strings.Contains(strings.ToLower(f.Name()), "review") {
					continue
				}
				if info, err := f.Info(); err == nil {
					parts = append(parts, fmt.Sprintf("rep=%s|%d|%d", filepath.Join(dir, f.Name()), info.Size(), info.ModTime().UnixNano()))
				}
			}
		}
	}
	sort.Strings(parts)
	return strings.Join(parts, "\n")
}

// GetReports 获取近 30 天全部审核报告列表（带 5 秒防抖 + 签名索引缓存，毫秒级返回）。
func (s *Service) GetReports() []ReportItem {
	s.mu.Lock()
	if s.reportIndexCache != nil && time.Since(s.reportIndexCache.checkedAt) < 5*time.Second {
		cp := append([]ReportItem(nil), s.reportIndexCache.reports...)
		s.mu.Unlock()
		return cp
	}
	s.mu.Unlock()

	sig := s.buildReportSignature()
	s.mu.Lock()
	if s.reportIndexCache != nil && s.reportIndexCache.sig == sig {
		s.reportIndexCache.checkedAt = time.Now()
		cp := append([]ReportItem(nil), s.reportIndexCache.reports...)
		s.mu.Unlock()
		return cp
	}
	s.mu.Unlock()

	cutoff := time.Now().AddDate(0, 0, -30)
	reports := make([]ReportItem, 0, 128)
	knownKeys := make(map[string]bool)

	if state := readJSONMap(s.cfg.AutoReviewStatePath); state != nil {
		for _, item := range mapSlice(state, "records") {
			rec, ok := item.(map[string]any)
			if !ok {
				continue
			}
			t, err := parseAnyTime(mapStr(rec, "reviewed_at", ""))
			if err != nil || t.Before(cutoff) {
				continue
			}
			rp := mapStr(rec, "report_path", "")
			if rp == "" {
				continue
			}
			if _, err := os.Stat(rp); err != nil {
				continue
			}
			sev := mapObj(rec, "severity")
			crit := mapInt(sev, "critical", 0)
			high := mapInt(sev, "high", 0)
			med := mapInt(sev, "medium", 0)
			low := mapInt(sev, "low", 0)
			approved := mapBool(rec, "approved", false)
			outcome := normalizeOutcome(mapStr(rec, "outcome", ""), approved)

			title := strings.TrimSpace(mapStr(rec, "title", ""))
			if title == "" {
				if qcp := mapStr(rec, "quick_context_path", ""); qcp != "" {
					if qc := readJSONMap(qcp); qc != nil {
						title = strings.TrimSpace(mapStr(mapObj(qc, "mr"), "title", ""))
					}
				}
			}
			if title == "" {
				title = "-"
			}
			iid := mapInt(rec, "iid", 0)
			headSha := mapStr(rec, "head_sha", "")
			rep := ReportItem{
				ReviewedAt:      t,
				ReviewedAtText:  t.Local().Format("2006-01-02 15:04:05"),
				Iid:             iid,
				Title:           title,
				HeadSha:         headSha,
				Outcome:         outcome,
				Risk:            fmt.Sprintf("严重 %d / 高 %d / 中 %d / 低 %d", crit, high, med, low),
				Model:           mapStr(rec, "model", "-"),
				ReasoningEffort: mapStr(rec, "reasoning_effort", "-"),
				ReportPath:      rp,
			}
			reports = append(reports, rep)
			knownKeys[fmt.Sprintf("%d|%s", iid, headSha)] = true
		}
	}

	for _, dr := range s.scanDiskReports(cutoff) {
		key := fmt.Sprintf("%d|%s", dr.Iid, dr.HeadSha)
		if !knownKeys[key] {
			knownKeys[key] = true
			reports = append(reports, dr)
		}
	}

	sort.Slice(reports, func(i, j int) bool {
		return reports[i].ReviewedAt.After(reports[j].ReviewedAt)
	})

	s.mu.Lock()
	s.reportIndexCache = &reportIndexBundle{
		sig:       sig,
		checkedAt: time.Now(),
		reports:   reports,
	}
	s.mu.Unlock()
	return append([]ReportItem(nil), reports...)
}

func (s *Service) scanDiskReports(cutoff time.Time) []ReportItem {
	entries, err := os.ReadDir(s.cfg.AutoReviewRoot)
	if err != nil {
		return nil
	}
	out := make([]ReportItem, 0, 64)
	live := make(map[string]bool)

	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		m := rxMrDir.FindStringSubmatch(e.Name())
		if len(m) < 2 {
			continue
		}
		iid, _ := strconv.Atoi(m[1])
		dir := filepath.Join(s.cfg.AutoReviewRoot, e.Name())
		files, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, f := range files {
			if f.IsDir() {
				continue
			}
			lower := strings.ToLower(f.Name())
			if !strings.HasSuffix(lower, ".md") || !strings.Contains(lower, "review") {
				continue
			}
			info, err := f.Info()
			if err != nil || info.ModTime().Before(cutoff) {
				continue
			}
			fullPath := filepath.Join(dir, f.Name())
			sig := fmt.Sprintf("%d|%d", info.Size(), info.ModTime().UnixNano())
			live[strings.ToLower(fullPath)] = true

			s.mu.Lock()
			ent, ok := s.diskCache[strings.ToLower(fullPath)]
			s.mu.Unlock()
			if ok && ent.sig == sig {
				out = append(out, ent.report)
				continue
			}

			raw, err := os.ReadFile(fullPath)
			if err != nil {
				continue
			}
			content := string(config.StripUTF8BOM(raw))
			headSha := ""
			if hm := rxHeadSha.FindStringSubmatch(content); len(hm) > 1 {
				headSha = hm[1]
			} else if fm := rxFileHeadSha.FindStringSubmatch(f.Name()); len(fm) > 1 {
				headSha = fm[1]
			}
			if headSha == "" {
				continue
			}
			title := "-"
			if tm := rxMrTitle.FindStringSubmatch(content); len(tm) > 1 {
				title = strings.Trim(strings.TrimSpace(tm[1]), "`")
			}
			extractNum := func(rx *regexp.Regexp) int {
				if nm := rx.FindStringSubmatch(content); len(nm) > 1 {
					v, _ := strconv.Atoi(nm[1])
					return v
				}
				return 0
			}
			crit, high, med, low := extractNum(rxSevCrit), extractNum(rxSevHigh), extractNum(rxSevMed), extractNum(rxSevLow)
			outcome := "已审查"
			if rxOutTimeout.MatchString(content) {
				outcome = "审查超时"
			} else if rxOutFix.MatchString(content) {
				outcome = "需要修复"
			} else if rxOutPass.MatchString(content) {
				outcome = "审核通过"
			}
			rep := ReportItem{
				ReviewedAt:      info.ModTime(),
				ReviewedAtText:  info.ModTime().Local().Format("2006-01-02 15:04:05"),
				Iid:             iid,
				Title:           title,
				HeadSha:         headSha,
				Outcome:         outcome,
				Risk:            fmt.Sprintf("严重 %d / 高 %d / 中 %d / 低 %d", crit, high, med, low),
				Model:           "-",
				ReasoningEffort: "-",
				ReportPath:      fullPath,
			}
			s.mu.Lock()
			s.diskCache[strings.ToLower(fullPath)] = diskCacheEntry{sig: sig, report: rep}
			s.mu.Unlock()
			out = append(out, rep)
		}
	}

	s.mu.Lock()
	for k := range s.diskCache {
		if !live[k] {
			delete(s.diskCache, k)
		}
	}
	s.mu.Unlock()
	return out
}

func normalizeOutcome(raw string, approved bool) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		if approved {
			return "已批准"
		}
		return "已审查"
	}
	switch strings.ToLower(s) {
	case "mergeable":
		return "审核通过"
	case "needs_fix":
		return "需要修复"
	case "blocked":
		return "审核阻塞"
	case "skipped":
		return "已跳过"
	case "record_missing_runner_fallback":
		return "记录缺失（runner 兜底）"
	case "review_timeout_comments_delivered_runner_fallback":
		return "超时兜底（已补发行评论）"
	case "passed_no_high_risk_approve_blocked_401":
		return "通过（未自动批准：401，需确认）"
	case "passed_no_high_risk_already_approved", "pass":
		return "通过（已批准）"
	case "approved":
		return "已批准"
	default:
		return s
	}
}

func parseAnyTime(s string) (time.Time, error) {
	s = strings.TrimSpace(s)
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02T15:04:05.9999999-07:00",
		"2006-01-02 15:04:05",
		"2006-01-02T15:04:05",
	}
	for _, l := range layouts {
		if t, err := time.Parse(l, s); err == nil {
			return t, nil
		}
	}
	return time.Time{}, fmt.Errorf("无法解析时间: %s", s)
}

func (s *Service) getWarningCount(path string) int {
	if strings.TrimSpace(path) == "" {
		return 0
	}
	st, err := os.Stat(path)
	if err != nil || st.IsDir() {
		return 0
	}
	sig := fmt.Sprintf("%d|%d", st.Size(), st.ModTime().UnixNano())
	s.mu.Lock()
	if ent, ok := s.warnCountCache[path]; ok && ent.sig == sig {
		s.mu.Unlock()
		return ent.count
	}
	s.mu.Unlock()

	f, err := os.Open(path)
	if err != nil {
		return 0
	}
	defer f.Close()
	count := 0
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64*1024), 1024*1024)
	for sc.Scan() {
		if rxWarnWord.MatchString(sc.Text()) {
			count++
		}
	}
	s.mu.Lock()
	s.warnCountCache[path] = warnCacheEntry{sig: sig, count: count}
	s.mu.Unlock()
	return count
}

// GetLiveProgressLines 返回正在审查中的实时工具调用与动作进度。
func (s *Service) GetLiveProgressLines(runStatus map[string]any) []string {
	lines := make([]string, 0)
	if !s.TestRunActive(runStatus) {
		return lines
	}
	prog := mapObj(runStatus, "progress")
	calls := mapInt(prog, "tool_calls", 0)
	budget := mapInt(prog, "tool_budget", 0)
	action := strings.TrimSpace(mapStr(prog, "current_action", ""))
	parts := make([]string, 0, 2)
	if calls > 0 {
		if budget > 0 {
			pct := (100 * calls) / budget
			if pct > 100 {
				pct = 100
			}
			parts = append(parts, fmt.Sprintf("工具调用 %d/%d 次（%d%%）", calls, budget, pct))
		} else {
			parts = append(parts, fmt.Sprintf("工具调用 %d 次", calls))
		}
	}
	if action != "" {
		parts = append(parts, "最近动作："+action)
	}
	if len(parts) > 0 {
		lines = append(lines, strings.Join(parts, "；"))
	}
	return lines
}

// GetPendingMergeRequests 构建完整的待审 MR 队列列表。
func (s *Service) GetPendingMergeRequests() []PendingMR {
	fr := readJSONMap(s.EffectiveFilterResultPath())
	if fr == nil {
		return []PendingMR{}
	}
	reports := s.GetReports()
	reportByKey := make(map[string]*ReportItem, len(reports))
	for i := range reports {
		key := fmt.Sprintf("%d|%s", reports[i].Iid, reports[i].HeadSha)
		if _, exists := reportByKey[key]; !exists {
			reportByKey[key] = &reports[i]
		}
	}

	reviewingIids := make(map[int]bool)
	reviewingElapsed := ""
	if rs := readJSONMap(s.cfg.AutoReviewRunStatusPath); rs != nil && s.TestRunActive(rs) {
		for _, v := range mapSlice(rs, "selected_iids") {
			if id, err := strconv.Atoi(strings.TrimSpace(fmt.Sprint(v))); err == nil && id > 0 {
				reviewingIids[id] = true
			}
		}
		sec := mapInt(rs, "elapsed_seconds", 0)
		reviewingElapsed = fmt.Sprintf("%d 分 %d 秒", sec/60, sec%60)
		if calls := mapInt(mapObj(rs, "progress"), "tool_calls", 0); calls > 0 {
			reviewingElapsed += fmt.Sprintf("，工具 %d 次", calls)
		}
	}

	projPath := mapStr(fr, "project", "group/your-repo")
	out := make([]PendingMR, 0)
	for _, rawMr := range mapSlice(fr, "mrs") {
		mr, ok := rawMr.(map[string]any)
		if !ok {
			continue
		}
		if len(mapSlice(mr, "matched_reviewers")) == 0 {
			continue
		}
		approval := mapObj(mr, "approval")
		alreadyApproved := mapBool(approval, "already_approved", false)
		isDraft := mapBool(mr, "draft", false)
		iid := mapInt(mr, "iid", 0)
		headSha := mapStr(mr, "head_sha", "")
		reviewedHeadSha := mapStr(mr, "reviewed_head_sha", "")
		headReviewStatus := mapStr(mr, "head_review_status", "unreviewed")
		staleApproval := mapBool(mr, "stale_approval", false)
		unresolved := mapInt(mapObj(mr, "discussion_state"), "unresolved_discussion_count", 0)
		alreadyReviewed := mapBool(mr, "already_reviewed_same_head_sha", false)
		alreadyCommented := mapBool(mr, "already_commented_same_head_sha", false)
		followupResolved := mapBool(mr, "followup_after_comments_resolved", false)
		recheckResolved := mapBool(mr, "recheck_after_discussions_resolved", false)
		autoCommentCount := mapInt(mr, "auto_review_comment_count", 0)
		resolvedAutoCount := mapInt(mr, "resolved_auto_review_comment_count", autoCommentCount)
		isCandidate := mapBool(mr, "candidate", false)
		incompleteRec := mapBool(mr, "incomplete_review_recovery", false)
		humanDisp := mapStr(mr, "human_disposition", "")
		approvedForCurrentHead := mapBool(approval, "approved_for_current_head", false)
		reviewerApproved := humanDisp == "current_version_reviewer_approved" || approvedForCurrentHead
		isBackedOff := mapBool(mr, "retry_backoff", false)
		retryObj := mapObj(mr, "retry_attempt")
		failCount := mapInt(retryObj, "fail_count", 0)
		timeoutCount := mapInt(retryObj, "timeout_count", 0)
		lastErrKind := mapStr(retryObj, "error_kind", "")

		var state string
		switch {
		case isDraft:
			state = "草稿，暂不可审查"
		case humanDisp == "current_version_reviewer_approved":
			state = "本版本你已批准，不重复自动审查"
		case humanDisp == "manual_requirement_check":
			state = "代码审查已完成，需求待人工核对"
		case unresolved > 0:
			if isCandidate {
				state = fmt.Sprintf("新提交待复核（%d 个未解决讨论）", unresolved)
			} else if incompleteRec {
				state = fmt.Sprintf("首轮未审完 · %d 条评论待处理；可手动重审", unresolved)
			} else {
				state = fmt.Sprintf("有 %d 个未解决讨论；可手动重审", unresolved)
			}
		case followupResolved || recheckResolved:
			state = fmt.Sprintf("本版本 %d 条评论已解决，待复查", resolvedAutoCount)
		case staleApproval:
			if reviewedHeadSha == "" {
				state = "审批未绑定当前 head；当前 head 待审核"
			} else {
				short := reviewedHeadSha
				if len(short) > 8 {
					short = short[:8]
				}
				state = fmt.Sprintf("审批停留在旧 head；当前 head 待审核（上次审查 %s）", short)
			}
		case alreadyApproved:
			state = "已审核通过"
		case isBackedOff:
			if lastErrKind == "runner_timeout" {
				state = fmt.Sprintf("超时退避（连续超时 %d 次）", timeoutCount)
			} else {
				state = fmt.Sprintf("重试退避（已失败 %d 次）", failCount)
			}
		case alreadyCommented:
			state = fmt.Sprintf("本版本已有 %d 条审查评论，不重复审查", autoCommentCount)
		case alreadyReviewed:
			state = "已审查，待重新审核"
		case isCandidate:
			state = "待审核"
		default:
			state = "审核阻塞"
		}

		isReviewing := reviewingIids[iid]
		if reviewerApproved && !isReviewing {
			// 当前版本已经由本人审批通过，不再出现在待审队列，也不能再次手动送审。
			continue
		}
		if isReviewing {
			if reviewingElapsed == "" {
				state = "审查中…"
			} else {
				state = fmt.Sprintf("审查中…（已 %s）", reviewingElapsed)
			}
		}

		reviewable := !isReviewing && !isDraft && !reviewerApproved
		needsAttention := isReviewing || isCandidate || staleApproval || unresolved > 0 || followupResolved || recheckResolved || isBackedOff
		srcBranch := mapStr(mr, "source_branch", "-")
		dstBranch := mapStr(mr, "target_branch", "-")

		out = append(out, PendingMR{
			ProjectPath:      projPath,
			Iid:              iid,
			Title:            mapStr(mr, "title", "-"),
			Author:           mapStr(mr, "author", "-"),
			Branch:           srcBranch + " -> " + dstBranch,
			HeadSha:          headSha,
			ReviewedHeadSha:  reviewedHeadSha,
			HeadReviewStatus: headReviewStatus,
			StaleApproval:    staleApproval,
			UpdatedAt:        monitor.ParseDisplayTime(mapStr(mr, "updated_at", "")),
			CurrentState:     state,
			Reviewable:       reviewable,
			NeedsAttention:   needsAttention,
			IsReviewing:      isReviewing,
			WebURL:           mapStr(mr, "web_url", ""),
			Report:           reportByKey[fmt.Sprintf("%d|%s", iid, headSha)],
		})
	}
	return out
}

// GetHealth 计算自动审查任务在主控台上的健康状态。
func (s *Service) GetHealth() monitor.TaskHealth {
	def := s.cfg.FindTask("gitlab-mr-2")
	settings := s.GetSettings()
	autoStatus := s.getAutomationStatus()
	schedView, _ := s.sched.GetTaskView(s.cfg.AutoReviewScheduledTaskName, 10, false)

	intervalMin := 10
	nextRun := "计划任务未注册"
	nextRunISO := ""
	if schedView != nil {
		intervalMin = schedView.IntervalMinutes
		nextRun = monitor.FormatTime(schedView.NextRunTime)
		if schedView.NextRunTime != nil {
			nextRunISO = schedView.NextRunTime.Local().Format("2006-01-02T15:04")
		}
	}

	res := monitor.TaskHealth{
		Name:              def.DisplayName,
		TaskName:          def.TaskName,
		ScheduledTaskName: def.ScheduledTaskName,
		Status:            "异常",
		Interval:          fmt.Sprintf("%d 分钟", intervalMin),
		IntervalMinutes:   intervalMin,
		LastRun:           "-",
		NextRun:           nextRun,
		NextRunISO:        nextRunISO,
		ResultCode:        "-",
		LogUpdated:        "-",
		TaskState:         autoStatus,
		LogPath:           def.LogPath,
		RuntimeDir:        def.RuntimeDir,
		ErrorPaths:        []string{},
		SchedulePaused:    autoStatus == "PAUSED",
		IsAutoReview:      true,
	}

	if autoStatus == "PAUSED" {
		if rs := readJSONMap(s.cfg.AutoReviewRunStatusPath); rs != nil && s.TestRunActive(rs) {
			res.Status = "正常"
			res.IsRunActive = true
			res.LastRun = monitor.ParseDisplayTime(mapStr(rs, "started_at", ""))
			res.TaskState = "PAUSED / running"
			stage := mapStr(rs, "stage", "正在执行 MR 审查")
			res.Message = stage + "；自动调度已暂停"
			return res
		}
		res.Status = "注意"
		res.Message = "自动审查计划任务已禁用；仍可手动立即执行"
		return res
	}
	if autoStatus != "ACTIVE" {
		if autoStatus == "MISSING" {
			res.Message = "未找到自动审查计划任务：" + s.cfg.AutoReviewScheduledTaskName
		} else {
			res.Message = "自动审查调度状态：" + autoStatus
		}
		return res
	}

	if st, err := os.Stat(def.LogPath); err == nil {
		t := st.ModTime()
		res.LogUpdated = monitor.FormatTime(&t)
	}
	rs := readJSONMap(s.cfg.AutoReviewRunStatusPath)
	if rs == nil {
		res.Status = "注意"
		res.Message = "等待统一 runner 首次执行；当前 " + FormatModelText(settings.Model, settings.ReasoningEffort, settings.FollowCodexConfig, s.GetRuntimeInfo().Provider)
		return res
	}

	status := mapStr(rs, "status", "unknown")
	res.LastRun = monitor.ParseDisplayTime(mapStr(rs, "started_at", ""))
	res.TaskState = autoStatus + " / " + status
	if ec, ok := rs["exit_code"]; ok && ec != nil {
		res.ResultCode = mapStr(rs, "exit_code", "-")
	}

	if status == "running" {
		if !s.TestRunActive(rs) {
			res.Message = "runner 状态为运行中，但对应进程不存在"
			return res
		}
		res.Status = "正常"
		res.IsRunActive = true
		res.Message = mapStr(rs, "stage", "正在执行 MR 审查")
		return res
	}
	if status == "failed" {
		res.Message = "最近审查失败：" + mapStr(rs, "error", "未知错误")
		return res
	}
	if status != "completed" {
		res.Status = "注意"
		res.Message = "未知 runner 状态：" + status
		return res
	}
	if updatedAt, err := parseAnyTime(mapStr(rs, "updated_at", "")); err == nil {
		if time.Since(updatedAt).Minutes() > 61 {
			res.Status = "注意"
			res.Message = "超过 61 分钟未完成新一轮审查"
			return res
		}
	}

	modelText := FormatModelText(
		mapStr(rs, "model", settings.Model),
		mapStr(rs, "reasoning_effort", settings.ReasoningEffort),
		mapBool(rs, "follow_codex_config", false),
		mapStr(rs, "model_provider", ""),
	)
	stage := mapStr(rs, "stage", "")
	gaps := make([]string, 0)
	for _, g := range mapSlice(rs, "delivery_gap_iids") {
		if g != nil {
			gaps = append(gaps, fmt.Sprint(g))
		}
	}
	if len(gaps) > 0 {
		res.Status = "注意"
	} else {
		res.Status = "正常"
	}
	gapSuffix := ""
	if len(gaps) > 0 {
		gapSuffix = fmt.Sprintf("；交付缺口 %d 个（MR %s 有中高风险但未发行评论，需人工确认）", len(gaps), strings.Join(gaps, "、"))
	}
	if stage == "" {
		res.Message = "最近审查完成；" + modelText + gapSuffix
	} else {
		res.Message = fmt.Sprintf("最近一轮：%s；%s%s", stage, modelText, gapSuffix)
	}
	return res
}

// GetDisplayLog 返回“运行日志 -> 自动审查”页签的中文状态摘要与 runner.log 尾部。
func (s *Service) GetDisplayLog(tailLines int) string {
	rs := readJSONMap(s.cfg.AutoReviewRunStatusPath)
	if rs == nil {
		return "尚无自动审查运行记录。"
	}
	status := mapStr(rs, "status", "")
	if status == "running" && !s.TestRunActive(rs) {
		status = "interrupted"
	}
	iids := make([]string, 0)
	for _, v := range mapSlice(rs, "reviewed_iids") {
		iids = append(iids, fmt.Sprint(v))
	}
	reviewedStr := "无"
	if len(iids) > 0 {
		reviewedStr = strings.Join(iids, "、")
	}
	modelText := FormatModelText(
		mapStr(rs, "model", "-"),
		mapStr(rs, "reasoning_effort", ""),
		mapBool(rs, "follow_codex_config", false),
		mapStr(rs, "model_provider", ""),
	)
	lines := []string{
		fmt.Sprintf("运行状态：%s；当前阶段：%s", convertRunStatusText(status), mapStr(rs, "stage", "-")),
		fmt.Sprintf("开始时间：%s；完成时间：%s", monitor.ParseDisplayTime(mapStr(rs, "started_at", "")), monitor.ParseDisplayTime(mapStr(rs, "completed_at", ""))),
		fmt.Sprintf("使用模型：%s；本轮完成 MR：%s", modelText, reviewedStr),
	}
	if ec, ok := rs["exit_code"]; ok && ec != nil {
		lines = append(lines, "退出码："+mapStr(rs, "exit_code", "-"))
	}
	if errText := strings.TrimSpace(mapStr(rs, "error", "")); errText != "" {
		if m := rxCodexExit.FindStringSubmatch(errText); len(m) > 1 {
			lines = append(lines, "执行错误：Codex 命令异常退出，退出码 "+m[1]+"。")
		}
		if rxUpstreamErr.MatchString(errText) {
			r := []rune(errText)
			if len(r) > 200 {
				errText = string(r[:200]) + "…"
			}
			lines = append(lines, "失败原因："+errText)
		} else if !rxCodexExit.MatchString(errText) {
			lines = append(lines, "执行错误：任务执行失败，详细原因已保存在本轮错误日志中。")
		}
	}
	if wc := s.getWarningCount(mapStr(rs, "stderr_path", "")); wc > 0 {
		note := "请结合任务状态确认是否影响审查"
		if status == "completed" && mapInt(rs, "exit_code", -1) == 0 {
			note = "均为非阻塞告警，未影响本轮审查结果"
		}
		lines = append(lines, fmt.Sprintf("运行提示：检测到 %d 条 Codex 组件告警；%s。", wc, note))
	}
	if gaps := mapSlice(rs, "delivery_gap_iids"); len(gaps) > 0 {
		gs := make([]string, 0, len(gaps))
		for _, g := range gaps {
			gs = append(gs, fmt.Sprint(g))
		}
		lines = append(lines, fmt.Sprintf("交付缺口：MR %s 的报告显示存在中高风险，但本轮没有 comments.json，行评论可能未交付；需人工确认。", strings.Join(gs, "、")))
	}
	if tailLines < 20 {
		tailLines = 20
	}
	if runnerTail := monitor.GetLogTail(s.cfg.AutoReviewRunnerLogPath, tailLines); runnerTail != "" {
		lines = append(lines, "", "--- 最近 runner.log ---", runnerTail)
	}
	return strings.Join(lines, "\n")
}

// GetProgressText 生成“本轮运行概况与过滤漏斗”全文。
func (s *Service) GetProgressText() string {
	lines := []string{"【运行概况】"}
	rs := readJSONMap(s.cfg.AutoReviewRunStatusPath)
	fr := readJSONMap(s.EffectiveFilterResultPath())

	if rs == nil {
		lines = append(lines, "尚无自动审查运行记录。")
	} else {
		rawStatus := mapStr(rs, "status", "")
		if rawStatus == "running" && !s.TestRunActive(rs) {
			rawStatus = "interrupted"
		}
		sec := mapInt(rs, "elapsed_seconds", 0)
		ecText := "-"
		if ec, ok := rs["exit_code"]; ok && ec != nil {
			ecText = mapStr(rs, "exit_code", "-")
		} else if rawStatus == "running" {
			ecText = "执行中"
		}
		lines = append(lines,
			fmt.Sprintf("状态：%s；阶段：%s；退出码：%s", convertRunStatusText(rawStatus), mapStr(rs, "stage", "-"), ecText),
			fmt.Sprintf("时间：%s 开始，%s 更新；耗时：%d 分 %d 秒",
				monitor.ParseDisplayTime(mapStr(rs, "started_at", "")),
				monitor.ParseDisplayTime(mapStr(rs, "updated_at", "")),
				sec/60, sec%60),
		)
		lines = append(lines, s.GetLiveProgressLines(rs)...)
		lines = append(lines, "配置："+FormatModelText(
			mapStr(rs, "model", "-"),
			mapStr(rs, "reasoning_effort", ""),
			mapBool(rs, "follow_codex_config", false),
			mapStr(rs, "model_provider", ""),
		))
		if errText := strings.TrimSpace(mapStr(rs, "error", "")); errText != "" {
			if m := rxCodexExit.FindStringSubmatch(errText); len(m) > 1 {
				lines = append(lines, "失败原因：Codex 命令异常退出，退出码 "+m[1]+"。")
			} else {
				lines = append(lines, "失败原因："+errText)
			}
		}
	}

	lines = append(lines, "", "【扫描结果】")
	if fr == nil {
		lines = append(lines, "尚无 MR 扫描结果。")
	} else {
		sum := mapObj(fr, "summary")
		opened := mapInt(fr, "opened_count", 0)
		candCount := mapInt(sum, "candidate_count", 0)
		candIids := make([]string, 0)
		for _, v := range mapSlice(sum, "candidate_iids") {
			candIids = append(candIids, fmt.Sprint(v))
		}
		if candCount == 0 {
			lines = append(lines, "结论：扫描完成，本轮没有需要审核的 MR。")
		} else {
			lines = append(lines, fmt.Sprintf("结论：发现 %d 个待审核 MR：%s", candCount, strings.Join(candIids, "、")))
		}
		lines = append(lines,
			fmt.Sprintf("扫描时间：%s；已打开 MR：%d；待审核：%d", monitor.ParseDisplayTime(mapStr(fr, "generated_at", "")), opened, candCount),
			fmt.Sprintf("主要过滤：草稿/未就绪 %d 个；审核人不匹配 %d 个；已审批 %d 个；未解决讨论 %d 个；本版本已有审查评论 %d 个；同一版本已审核 %d 个",
				mapInt(sum, "draft_or_wip_count", 0),
				mapInt(sum, "reviewer_not_match_count", 0),
				mapInt(sum, "already_approved_count", 0),
				mapInt(sum, "unresolved_discussion_mr_count", 0),
				mapInt(sum, "already_commented_same_head_sha_count", 0),
				mapInt(sum, "already_reviewed_same_head_sha_count", 0),
			),
		)
		if recheck := mapInt(sum, "reviewer_match_recheck_after_discussions_resolved_count", 0); recheck > 0 {
			lines = append(lines, fmt.Sprintf("复查：其中 %d 个 MR 是问题解决后的复查，会对照上一份报告逐条确认。", recheck))
		}
		lines = append(lines, "说明：同一个 MR 可能同时符合多个过滤条件，因此各项数量可能重叠。")
	}

	if rs != nil {
		rawStatus := mapStr(rs, "status", "")
		wc := s.getWarningCount(mapStr(rs, "stderr_path", ""))
		gaps := mapSlice(rs, "delivery_gap_iids")
		if wc > 0 || len(gaps) > 0 {
			lines = append(lines, "", "【运行提示】")
			if wc > 0 {
				if rawStatus == "completed" && mapInt(rs, "exit_code", -1) == 0 {
					lines = append(lines, fmt.Sprintf("后台记录了 %d 条组件告警，均未影响本轮审查，可忽略。", wc))
				} else {
					lines = append(lines, fmt.Sprintf("后台记录了 %d 条组件告警，请结合运行状态判断是否需要排查。", wc))
				}
			}
			if len(gaps) > 0 {
				gs := make([]string, 0, len(gaps))
				for _, g := range gaps {
					gs = append(gs, fmt.Sprint(g))
				}
				lines = append(lines, fmt.Sprintf("交付缺口：MR %s 的报告显示存在中高风险，但本轮没有 comments.json，行评论可能未交付；需人工确认是否需要补发。", strings.Join(gs, "、")))
			}
		}
	}
	return strings.Join(lines, "\n")
}

// GetLiveProgress 返回结构化的实时进度信息（供前端进度条渲染）。
func (s *Service) GetLiveProgress(runStatus map[string]any) LiveProgress {
	if !s.TestRunActive(runStatus) {
		return LiveProgress{}
	}
	prog := mapObj(runStatus, "progress")
	calls := mapInt(prog, "tool_calls", 0)
	budget := mapInt(prog, "tool_budget", 0)
	pct := 0
	if calls > 0 && budget > 0 {
		pct = (100 * calls) / budget
		if pct > 100 {
			pct = 100
		}
	}
	sec := mapInt(runStatus, "elapsed_seconds", 0)
	return LiveProgress{
		Active:        true,
		ToolCalls:     calls,
		ToolBudget:    budget,
		Percent:       pct,
		CurrentAction: strings.TrimSpace(mapStr(prog, "current_action", "")),
		ElapsedText:   fmt.Sprintf("%d 分 %d 秒", sec/60, sec%60),
		Stage:         strings.TrimSpace(mapStr(runStatus, "stage", "正在执行 MR 审查")),
	}
}

// GetDetailSnapshot 返回自动审查控制台的完整数据视图。
func (s *Service) GetDetailSnapshot() DetailSnapshot {
	efforts, order := s.GetEffortsByModel()
	rs := readJSONMap(s.cfg.AutoReviewRunStatusPath)
	s.mu.Lock()
	refreshing := s.filterRefreshing
	lastErr := s.lastFilterError
	s.mu.Unlock()
	return DetailSnapshot{
		Health:           s.GetHealth(),
		Pending:          s.GetPendingMergeRequests(),
		ProgressText:     s.GetProgressText(),
		LiveLines:        s.GetLiveProgressLines(rs),
		LiveProgress:     s.GetLiveProgress(rs),
		Settings:         s.GetSettings(),
		Runtime:          s.GetRuntimeInfo(),
		EffortsByModel:   efforts,
		ModelOrder:       order,
		FollowLabel:      s.cfg.AutoReviewFollowCodexLabel,
		FilterRefreshing: refreshing,
		LastFilterError:  lastErr,
	}
}

// InvokeNow 无窗立即触发自动审查脚本。
func (s *Service) InvokeNow(selectedIids []int) error {
	if _, err := os.Stat(s.cfg.AutoReviewRunnerPath); err != nil {
		return fmt.Errorf("未找到自动审查 runner：%s", s.cfg.AutoReviewRunnerPath)
	}
	if rs := readJSONMap(s.cfg.AutoReviewRunStatusPath); rs != nil && s.TestRunActive(rs) {
		return fmt.Errorf("MR 自动代码审查正在执行，本次未重复启动")
	}
	args := []string{"-NoProfile", "-ExecutionPolicy", "Bypass", "-File", s.cfg.AutoReviewRunnerPath}
	uniq := uniquePositiveInts(selectedIids)
	if len(uniq) > 0 {
		strs := make([]string, len(uniq))
		for i, v := range uniq {
			strs[i] = strconv.Itoa(v)
		}
		args = append(args, "-SelectedIids", strings.Join(strs, ","))
	}
	cmd := exec.Command("pwsh.exe", args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd.Start()
}

// SubmitSelection 以与原脚本完全一致的全局命名互斥锁将手动选中 MR 写入最高优插队目录，并启动 drainer。
func (s *Service) SubmitSelection(selectedIids []int) (SubmitSelectionResult, error) {
	effective := uniquePositiveInts(selectedIids)
	if len(effective) == 0 {
		return SubmitSelectionResult{AddedIids: []int{}, SkippedIids: []int{}}, nil
	}
	if _, err := os.Stat(s.cfg.AutoReviewManualQueueDrainerPath); err != nil {
		return SubmitSelectionResult{}, fmt.Errorf("未找到手动审核队列 drainer：%s", s.cfg.AutoReviewManualQueueDrainerPath)
	}
	if err := os.MkdirAll(s.cfg.AutoReviewManualQueueDir, 0o755); err != nil {
		return SubmitSelectionResult{}, err
	}

	mutexName, _ := windows.UTF16PtrFromString(`Local\CodexGitLabMrManualReviewQueue`)
	hMutex, err := windows.CreateMutex(nil, false, mutexName)
	if err != nil {
		return SubmitSelectionResult{}, fmt.Errorf("创建手动审核队列锁失败：%w", err)
	}
	defer windows.CloseHandle(hMutex)
	waitRes, err := windows.WaitForSingleObject(hMutex, 5000)
	if err != nil || (waitRes != windows.WAIT_OBJECT_0 && waitRes != uint32(windows.WAIT_ABANDONED)) {
		return SubmitSelectionResult{}, fmt.Errorf("手动审核队列正忙，请稍后重试")
	}
	defer windows.ReleaseMutex(hMutex)

	existingIids, _ := readQueuedIids(s.cfg.AutoReviewManualQueueDir)
	reviewableIids := make(map[int]bool)
	for _, item := range s.GetPendingMergeRequests() {
		if item.Reviewable {
			reviewableIids[item.Iid] = true
		}
	}
	added := make([]int, 0)
	skipped := make([]int, 0)
	rejected := make([]int, 0)
	for _, id := range effective {
		if existingIids[id] {
			skipped = append(skipped, id)
		} else if !reviewableIids[id] {
			rejected = append(rejected, id)
		} else {
			added = append(added, id)
		}
	}

	if len(added) > 0 {
		var rb [16]byte
		_, _ = rand.Read(rb[:])
		reqID := hex.EncodeToString(rb[:])
		now := time.Now()
		fileName := fmt.Sprintf("%s-%s.json", now.Format("20060102150405.000"), reqID)
		fileName = strings.ReplaceAll(fileName, ".", "")
		target := filepath.Join(s.cfg.AutoReviewManualQueueDir, fileName)
		payload := map[string]any{
			"version":    1,
			"request_id": reqID,
			"created_at": now.Format(time.RFC3339),
			"source":     "panel",
			"iids":       added,
		}
		if err := config.WriteJSONAtomic(target, payload); err != nil {
			return SubmitSelectionResult{}, err
		}
		cmd := exec.Command("pwsh.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", s.cfg.AutoReviewManualQueueDrainerPath)
		cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		_ = cmd.Start()
	}

	afterIids, reqCount := readQueuedIids(s.cfg.AutoReviewManualQueueDir)
	return SubmitSelectionResult{
		AddedIids:           added,
		SkippedIids:         skipped,
		RejectedIids:        rejected,
		PendingRequestCount: reqCount,
		QueuedIidCount:      len(afterIids),
	}, nil
}

func readQueuedIids(dir string) (map[int]bool, int) {
	iids := make(map[int]bool)
	reqCount := 0
	entries, err := os.ReadDir(dir)
	if err != nil {
		return iids, 0
	}
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(strings.ToLower(e.Name()), ".json") {
			continue
		}
		m := readJSONMap(filepath.Join(dir, e.Name()))
		if m == nil {
			continue
		}
		found := false
		for _, v := range mapSlice(m, "iids") {
			if id, err := strconv.Atoi(strings.TrimSpace(fmt.Sprint(v))); err == nil && id > 0 {
				iids[id] = true
				found = true
			}
		}
		if found {
			reqCount++
		}
	}
	return iids, reqCount
}

// StartFilterRefreshAsync 异步拉取最新 GitLab MR 列表快照，完成后自动触发回调通知前端。
func (s *Service) StartFilterRefreshAsync(onDone func(ok bool, errMsg string)) (bool, error) {
	s.mu.Lock()
	if s.filterRefreshing {
		s.mu.Unlock()
		return false, nil
	}
	pythonExe := findPythonExe()
	if pythonExe == "" {
		s.mu.Unlock()
		return false, fmt.Errorf("未找到 Python，无法刷新 GitLab MR 列表")
	}
	scriptPath := filepath.Join(s.cfg.AutoReviewRoot, "_filter_opened_mrs.py")
	if _, err := os.Stat(scriptPath); err != nil {
		s.mu.Unlock()
		return false, fmt.Errorf("未找到 MR 候选入口：%s", scriptPath)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	s.filterRefreshing = true
	s.lastFilterError = ""
	s.filterCancel = cancel
	s.mu.Unlock()

	go func() {
		defer cancel()
		cmd := exec.CommandContext(ctx, pythonExe, "-X", "utf8", scriptPath, "--snapshot-only", "--output", s.cfg.AutoReviewPanelFilterResultPath)
		cmd.Dir = s.cfg.AutoReviewRoot
		cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		out, err := cmd.CombinedOutput()

		s.mu.Lock()
		s.filterRefreshing = false
		s.filterCancel = nil
		errMsg := ""
		if err != nil {
			if ctx.Err() == context.DeadlineExceeded {
				errMsg = "刷新 GitLab MR 列表超时（超过 60 秒）"
			} else {
				errMsg = fmt.Sprintf("刷新失败：%v %s", err, strings.TrimSpace(string(out)))
			}
		} else {
			// 清报告索引缓存确保下次立刻读取新快照
			s.reportIndexCache = nil
		}
		s.lastFilterError = errMsg
		s.mu.Unlock()

		if onDone != nil {
			onDone(err == nil, errMsg)
		}
	}()
	return true, nil
}

// RunCommentAdmin 调用 mr_comment_admin.py 执行评论查询、忽略或删除。
func (s *Service) RunCommentAdmin(ctx context.Context, args []string) (json.RawMessage, error) {
	pythonExe := findPythonExe()
	scriptPath := filepath.Join(s.cfg.AutoReviewRoot, "mr_comment_admin.py")
	if pythonExe == "" {
		return nil, fmt.Errorf("未找到 Python 可执行文件")
	}
	if _, err := os.Stat(scriptPath); err != nil {
		return nil, fmt.Errorf("未找到评论管理脚本：%s", scriptPath)
	}
	tctx, cancel := context.WithTimeout(ctx, 45*time.Second)
	defer cancel()

	fullArgs := append([]string{"-X", "utf8", scriptPath}, args...)
	cmd := exec.CommandContext(tctx, pythonExe, fullArgs...)
	cmd.Dir = s.cfg.AutoReviewRoot
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := cmd.CombinedOutput()
	raw := strings.TrimSpace(string(out))
	if idx := strings.IndexByte(raw, '{'); idx >= 0 {
		raw = raw[idx:]
	}
	if err != nil {
		if tctx.Err() == context.DeadlineExceeded {
			return nil, fmt.Errorf("评论管理脚本执行超时（45 秒）")
		}
		return nil, fmt.Errorf("%v: %s", err, raw)
	}
	if !json.Valid([]byte(raw)) {
		return nil, fmt.Errorf("评论管理返回非法 JSON：%s", raw)
	}
	return json.RawMessage(raw), nil
}

func findPythonExe() string {
	const anaconda = `C:\ProgramData\anaconda3\python.exe`
	if _, err := os.Stat(anaconda); err == nil {
		return anaconda
	}
	if p, err := exec.LookPath("python.exe"); err == nil {
		return p
	}
	return ""
}

func uniquePositiveInts(in []int) []int {
	seen := make(map[int]bool, len(in))
	out := make([]int, 0, len(in))
	for _, v := range in {
		if v > 0 && !seen[v] {
			seen[v] = true
			out = append(out, v)
		}
	}
	return out
}

// 避免未引用 unsafe 警告（预留给底层 syscall 对齐）。
var _ = unsafe.Sizeof(0)
