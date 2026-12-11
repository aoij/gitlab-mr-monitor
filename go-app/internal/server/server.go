package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"gitlab-mr-monitor/internal/autoreview"
	"gitlab-mr-monitor/internal/config"
	"gitlab-mr-monitor/internal/monitor"
	"gitlab-mr-monitor/internal/scheduler"
	"gitlab-mr-monitor/internal/winui"
)

// MonitorSnapshot 对应前端主控台与 CLI -snapshot-only 返回的监控全量或轻量快照。
type MonitorSnapshot struct {
	IsLightMode            bool                        `json:"is_light_mode"`
	IncludesLogs           bool                        `json:"includes_logs"`
	IncludesExceptions     bool                        `json:"includes_exceptions"`
	Overall                string                      `json:"overall"`
	RefreshedAt            string                      `json:"refreshed_at"`
	Tasks                  []monitor.TaskHealth        `json:"tasks"`
	NewAlerts              []monitor.AlertItem         `json:"new_alerts"`
	AutoReviewPaused       bool                        `json:"auto_review_paused"`
	AutoReviewPendingCount int                         `json:"auto_review_pending_count"`
	AutoReviewReportCount  int                         `json:"auto_review_report_count"`
	Projects               []monitor.ProjectHealth     `json:"projects,omitempty"`
	ExceptionHistory       *string                     `json:"exception_history,omitempty"`
	NotificationLog        *string                     `json:"notification_log,omitempty"`
	ReminderLog            *string                     `json:"reminder_log,omitempty"`
	ReviewReminderLog      *string                     `json:"review_reminder_log,omitempty"`
	AutoReviewLog          *string                     `json:"auto_review_log,omitempty"`
	NotificationSettings   *config.NotificationSettings `json:"notification_settings,omitempty"`
	RecipientOptions       []config.RecipientOption    `json:"recipient_options,omitempty"`
	AutoStartEnabled       bool                        `json:"auto_start_enabled"`
}

// Server 提供本地 127.0.0.1 HTTP API、内嵌静态前端与 SSE 窗口连接管理。
type Server struct {
	cfg           *config.Config
	sched         *scheduler.Client
	ar            *autoreview.Service
	webFS         fs.FS
	token         string
	onOpenUI      func(view string)
	onStateChange func()
	onNoClients   func()

	srv      *http.Server
	baseURL  string
	sseMu    sync.Mutex
	clients  map[chan string]struct{}
}

// New 创建本地服务实例。
func New(cfg *config.Config, sched *scheduler.Client, ar *autoreview.Service, webFS fs.FS, token string) *Server {
	return &Server{
		cfg:     cfg,
		sched:   sched,
		ar:      ar,
		webFS:   webFS,
		token:   token,
		clients: make(map[chan string]struct{}),
	}
}

// SetHooks 注册与托盘/窗口联动回调。
func (s *Server) SetHooks(onOpenUI func(view string), onStateChange func(), onNoClients func()) {
	s.onOpenUI = onOpenUI
	s.onStateChange = onStateChange
	s.onNoClients = onNoClients
}

// Start 在 127.0.0.1 随机可用端口启动 HTTP 服务并返回 BaseURL。
func (s *Server) Start() (string, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return "", err
	}
	s.baseURL = fmt.Sprintf("http://%s", ln.Addr().String())
	mux := http.NewServeMux()
	s.registerRoutes(mux)
	s.srv = &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
	}
	go func() {
		_ = s.srv.Serve(ln)
	}()
	return s.baseURL, nil
}

// Shutdown 优雅关闭本地 HTTP 服务。
func (s *Server) Shutdown() {
	if s.srv != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = s.srv.Shutdown(ctx)
	}
}

// HasActiveClients 判断当前是否有打开的前端窗口。
func (s *Server) HasActiveClients() bool {
	s.sseMu.Lock()
	defer s.sseMu.Unlock()
	return len(s.clients) > 0
}

// BroadcastEvent 向所有已打开窗口推送 JSON SSE 事件。
func (s *Server) BroadcastEvent(payload map[string]any) {
	b, err := json.Marshal(payload)
	if err != nil {
		return
	}
	msg := string(b)
	s.sseMu.Lock()
	for ch := range s.clients {
		select {
		case ch <- msg:
		default:
		}
	}
	s.sseMu.Unlock()
}

// BuildSnapshot 构建监控快照（供 HTTP API、后台心跳与 CLI 共用）。
func (s *Server) BuildSnapshot(lightMode, includeLogs, includeExceptions, force bool, tailLines int) MonitorSnapshot {
	if tailLines < 6 {
		tailLines = 50
	}
	if tailLines > 500 {
		tailLines = 500
	}
	if force {
		s.sched.ClearCache("")
	}
	s.sched.BatchPreload(s.cfg.Tasks, false)

	tasks := make([]monitor.TaskHealth, 0, len(s.cfg.Tasks))
	overall := "正常"
	autoPaused := false
	for _, def := range s.cfg.Tasks {
		var th monitor.TaskHealth
		if def.IsAutoReview {
			th = s.ar.GetHealth()
			autoPaused = th.SchedulePaused
		} else {
			th = monitor.GetTaskHealth(s.cfg, s.sched, def)
		}
		tasks = append(tasks, th)
		if th.Status == "异常" {
			overall = "异常"
		} else if th.Status == "注意" && overall != "异常" {
			overall = "注意"
		}
	}

	alerts := monitor.UpdateExceptionHistory(s.cfg, tasks)
	snap := MonitorSnapshot{
		IsLightMode:            lightMode,
		IncludesLogs:           !lightMode && includeLogs,
		IncludesExceptions:     !lightMode && includeExceptions,
		Overall:                overall,
		RefreshedAt:            time.Now().Format("2006-01-02 15:04:05"),
		Tasks:                  tasks,
		NewAlerts:              alerts,
		AutoReviewPaused:       autoPaused,
		AutoReviewPendingCount: s.ar.GetPendingCountFast(),
		AutoStartEnabled:       monitor.TestAutoStartEnabled(s.cfg),
	}
	if lightMode {
		return snap
	}

	snap.Projects = monitor.GetProjectHealth(s.cfg)
	snap.AutoReviewReportCount = len(s.ar.GetReports())
	ns := s.cfg.GetNotificationSettings()
	snap.NotificationSettings = &ns
	snap.RecipientOptions = s.cfg.GetRecipientOptions()

	if includeExceptions {
		ex := monitor.GetExceptionHistoryTail(s.cfg, max(80, tailLines))
		snap.ExceptionHistory = &ex
	}
	if includeLogs {
		l0 := monitor.GetLogTail(s.cfg.Tasks[0].LogPath, tailLines)
		l1 := monitor.GetLogTail(s.cfg.Tasks[1].LogPath, tailLines)
		l2 := monitor.GetLogTail(s.cfg.Tasks[2].LogPath, tailLines)
		l3 := s.ar.GetDisplayLog(tailLines)
		snap.NotificationLog = &l0
		snap.ReminderLog = &l1
		snap.ReviewReminderLog = &l2
		snap.AutoReviewLog = &l3
	}
	return snap
}

func (s *Server) authOK(r *http.Request) bool {
	if s.token == "" {
		return true
	}
	if r.Header.Get("X-Monitor-Token") == s.token {
		return true
	}
	if r.URL.Query().Get("token") == s.token {
		return true
	}
	if c, err := r.Cookie("mr_mon_tok"); err == nil && c.Value == s.token {
		return true
	}
	return false
}

func (s *Server) withAuth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if !s.authOK(r) {
			writeErr(w, http.StatusForbidden, "无效访问令牌")
			return
		}
		next(w, r)
	}
}

func (s *Server) registerRoutes(mux *http.ServeMux) {
	mux.HandleFunc("/favicon.ico", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "image/x-icon")
		w.Header().Set("Cache-Control", "public, max-age=86400")
		_, _ = w.Write(winui.EmbeddedIconBytes())
	})

	fileServer := http.FileServer(http.FS(s.webFS))
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/" || r.URL.Path == "/index.html" {
			if tok := r.URL.Query().Get("token"); tok != "" && tok == s.token {
				http.SetCookie(w, &http.Cookie{
					Name:     "mr_mon_tok",
					Value:    s.token,
					Path:     "/",
					HttpOnly: true,
					SameSite: http.SameSiteStrictMode,
				})
			} else if !s.authOK(r) {
				http.Error(w, "Forbidden: 请通过系统托盘打开监控台", http.StatusForbidden)
				return
			}
			w.Header().Set("Cache-Control", "no-store")
		}
		fileServer.ServeHTTP(w, r)
	})

	mux.HandleFunc("/api/events", s.withAuth(s.handleSSE))
	mux.HandleFunc("/api/ui/open", s.withAuth(s.handleUIOpen))
	mux.HandleFunc("/api/snapshot", s.withAuth(s.handleSnapshot))
	mux.HandleFunc("/api/logs", s.withAuth(s.handleLogs))
	mux.HandleFunc("/api/exceptions", s.withAuth(s.handleExceptions))
	mux.HandleFunc("/api/recipient", s.withAuth(s.handleRecipient))
	mux.HandleFunc("/api/tasks/run", s.withAuth(s.handleRunTask))
	mux.HandleFunc("/api/tasks/toggle", s.withAuth(s.handleToggleTask))
	mux.HandleFunc("/api/schedule", s.withAuth(s.handleSchedule))
	mux.HandleFunc("/api/autoreview/detail", s.withAuth(s.handleAutoReviewDetail))
	mux.HandleFunc("/api/autoreview/refresh", s.withAuth(s.handleAutoReviewRefresh))
	mux.HandleFunc("/api/autoreview/settings", s.withAuth(s.handleAutoReviewSettings))
	mux.HandleFunc("/api/autoreview/run", s.withAuth(s.handleAutoReviewRun))
	mux.HandleFunc("/api/autoreview/stop", s.withAuth(s.handleAutoReviewStop))
	mux.HandleFunc("/api/autoreview/schedule", s.withAuth(s.handleAutoReviewSchedule))
	mux.HandleFunc("/api/autoreview/submit", s.withAuth(s.handleAutoReviewSubmit))
	mux.HandleFunc("/api/autoreview/reports", s.withAuth(s.handleAutoReviewReports))
	mux.HandleFunc("/api/autoreview/report-content", s.withAuth(s.handleReportContent))
	mux.HandleFunc("/api/autoreview/comments", s.withAuth(s.handleCommentsList))
	mux.HandleFunc("/api/autoreview/comments/action", s.withAuth(s.handleCommentsAction))
	mux.HandleFunc("/api/system/open", s.withAuth(s.handleSystemOpen))
	mux.HandleFunc("/api/system/autostart", s.withAuth(s.handleAutoStart))
}

func (s *Server) handleSSE(w http.ResponseWriter, r *http.Request) {
	flusher, ok := w.(http.Flusher)
	if !ok {
		writeErr(w, http.StatusInternalServerError, "streaming unsupported")
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")

	ch := make(chan string, 16)
	s.sseMu.Lock()
	s.clients[ch] = struct{}{}
	s.sseMu.Unlock()

	defer func() {
		s.sseMu.Lock()
		delete(s.clients, ch)
		remaining := len(s.clients)
		s.sseMu.Unlock()
		if remaining == 0 && s.onNoClients != nil {
			go s.onNoClients()
		}
	}()

	_, _ = fmt.Fprintf(w, "data: {\"type\":\"connected\"}\n\n")
	flusher.Flush()

	keepAlive := time.NewTicker(25 * time.Second)
	defer keepAlive.Stop()

	for {
		select {
		case <-r.Context().Done():
			return
		case msg := <-ch:
			_, _ = fmt.Fprintf(w, "data: %s\n\n", msg)
			flusher.Flush()
		case <-keepAlive.C:
			_, _ = fmt.Fprintf(w, ": ping\n\n")
			flusher.Flush()
		}
	}
}

func (s *Server) handleUIOpen(w http.ResponseWriter, r *http.Request) {
	view := r.URL.Query().Get("view")
	if view == "" {
		view = "overview"
	}
	if s.onOpenUI != nil {
		go s.onOpenUI(view)
	}
	writeJSON(w, map[string]any{"ok": true})
}

func (s *Server) handleSnapshot(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	light := q.Get("light") == "1"
	logs := q.Get("logs") == "1"
	excs := q.Get("exceptions") == "1"
	force := q.Get("force") == "1"
	tail, _ := strconv.Atoi(q.Get("tail"))
	if tail <= 0 {
		tail = 50
	}
	snap := s.BuildSnapshot(light, logs, excs, force, tail)
	writeJSON(w, snap)
}

func (s *Server) handleLogs(w http.ResponseWriter, r *http.Request) {
	tail, _ := strconv.Atoi(r.URL.Query().Get("tail"))
	if tail <= 0 {
		tail = 50
	}
	writeJSON(w, map[string]any{
		"tail": tail,
		"tabs": []map[string]any{
			{"index": 0, "name": s.cfg.Tasks[0].DisplayName, "path": s.cfg.Tasks[0].LogPath, "dir": s.cfg.Tasks[0].RuntimeDir, "content": monitor.GetLogTail(s.cfg.Tasks[0].LogPath, tail)},
			{"index": 1, "name": s.cfg.Tasks[1].DisplayName, "path": s.cfg.Tasks[1].LogPath, "dir": s.cfg.Tasks[1].RuntimeDir, "content": monitor.GetLogTail(s.cfg.Tasks[1].LogPath, tail)},
			{"index": 2, "name": s.cfg.Tasks[2].DisplayName, "path": s.cfg.Tasks[2].LogPath, "dir": s.cfg.Tasks[2].RuntimeDir, "content": monitor.GetLogTail(s.cfg.Tasks[2].LogPath, tail)},
			{"index": 3, "name": s.cfg.Tasks[3].DisplayName, "path": s.cfg.Tasks[3].LogPath, "dir": s.cfg.Tasks[3].RuntimeDir, "content": s.ar.GetDisplayLog(tail)},
		},
	})
}

func (s *Server) handleExceptions(w http.ResponseWriter, r *http.Request) {
	tail, _ := strconv.Atoi(r.URL.Query().Get("tail"))
	if tail < 80 {
		tail = 120
	}
	writeJSON(w, map[string]any{
		"path":    s.cfg.ExceptionHistoryPath,
		"content": monitor.GetExceptionHistoryTail(s.cfg, tail),
	})
}

func (s *Server) handleRecipient(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		RecipientName        string `json:"recipient_name"`
		AutoTransitionZentao *bool  `json:"auto_transition_zentao"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "请求参数错误")
		return
	}
	cur := s.cfg.GetNotificationSettings()
	name := strings.TrimSpace(req.RecipientName)
	if name == "" {
		name = cur.RecipientName
	}
	autoTransition := cur.AutoTransitionZentao
	if req.AutoTransitionZentao != nil {
		autoTransition = *req.AutoTransitionZentao
	}
	saved, err := s.cfg.SaveNotificationSettings(name, autoTransition)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	writeJSON(w, map[string]any{"ok": true, "settings": saved})
}

func (s *Server) handleRunTask(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		TaskName string `json:"task_name"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "请求参数错误")
		return
	}
	if req.TaskName == "all_notify" {
		started, skipped, failed := make([]string, 0), make([]string, 0), make([]string, 0)
		for _, d := range s.cfg.Tasks {
			if !d.IncludeInRunAll {
				continue
			}
			st, msg := s.sched.StartTask(d)
			switch st {
			case "Started":
				started = append(started, d.DisplayName)
			case "Running":
				skipped = append(skipped, d.DisplayName+"：正在执行")
			case "Disabled":
				skipped = append(skipped, d.DisplayName+"：已禁用")
			default:
				failed = append(failed, d.DisplayName+"："+msg)
			}
		}
		s.notifyStateChange()
		parts := make([]string, 0)
		if len(started) > 0 {
			parts = append(parts, "已请求执行："+strings.Join(started, "、"))
		}
		if len(skipped) > 0 {
			parts = append(parts, "未重复启动："+strings.Join(skipped, "；"))
		}
		if len(failed) > 0 {
			parts = append(parts, "启动失败："+strings.Join(failed, "；"))
		}
		writeJSON(w, map[string]any{"ok": len(failed) == 0, "message": strings.Join(parts, "\n")})
		return
	}

	def := s.cfg.FindTask(req.TaskName)
	if def == nil {
		writeErr(w, http.StatusNotFound, "未找到指定任务")
		return
	}
	if def.IsAutoReview {
		if err := s.ar.InvokeNow(nil); err != nil {
			writeErr(w, http.StatusBadRequest, err.Error())
			return
		}
		s.notifyStateChange()
		writeJSON(w, map[string]any{"ok": true, "message": "已触发 MR 自动代码审查"})
		return
	}
	st, msg := s.sched.StartTask(*def)
	s.notifyStateChange()
	writeJSON(w, map[string]any{"ok": st == "Started", "status": st, "message": msg})
}

func (s *Server) handleToggleTask(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		TaskName string `json:"task_name"`
		Enabled  *bool  `json:"enabled"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "请求参数错误")
		return
	}
	def := s.cfg.FindTask(req.TaskName)
	if def == nil {
		writeErr(w, http.StatusNotFound, "未找到指定任务")
		return
	}
	var target bool
	if req.Enabled != nil {
		target = *req.Enabled
	} else {
		v, err := s.sched.GetTaskView(def.ScheduledTaskName, def.DefaultPeriodMinutes, true)
		if err != nil || v == nil {
			writeErr(w, http.StatusBadRequest, "无法读取计划任务状态")
			return
		}
		target = (v.State == "Disabled")
	}
	if _, err := s.sched.SetTaskEnabled(def.ScheduledTaskName, target); err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.notifyStateChange()
	action := "禁用"
	if target {
		action = "启用"
	}
	writeJSON(w, map[string]any{"ok": true, "enabled": target, "message": fmt.Sprintf("已%s「%s」", action, def.DisplayName)})
}

func (s *Server) handleSchedule(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet {
		s.sched.BatchPreload(s.cfg.Tasks, true)
		minStart := time.Now().Add(1 * time.Minute)
		items := make([]map[string]any, 0, len(s.cfg.Tasks))
		for _, def := range s.cfg.Tasks {
			if !def.AllowScheduleEdit {
				continue
			}
			v, _ := s.sched.GetTaskView(def.ScheduledTaskName, def.DefaultPeriodMinutes, false)
			enabled := true
			interval := def.DefaultPeriodMinutes
			nextAt := minStart
			if v != nil {
				enabled = (v.State != "Disabled")
				interval = v.IntervalMinutes
				if v.NextRunTime != nil && v.NextRunTime.After(minStart) {
					nextAt = *v.NextRunTime
				}
			}
			items = append(items, map[string]any{
				"display_name":        def.DisplayName,
				"task_name":           def.TaskName,
				"scheduled_task_name": def.ScheduledTaskName,
				"enabled":             enabled,
				"interval_minutes":    interval,
				"next_run":            nextAt.Local().Format("2006-01-02T15:04"),
			})
		}
		writeJSON(w, map[string]any{"items": items})
		return
	}
	if r.Method == http.MethodPost {
		var req struct {
			Items []struct {
				ScheduledTaskName string `json:"scheduled_task_name"`
				Enabled           bool   `json:"enabled"`
				IntervalMinutes   int    `json:"interval_minutes"`
				NextRun           string `json:"next_run"`
			} `json:"items"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			writeErr(w, http.StatusBadRequest, "请求参数错误")
			return
		}
		summaries := make([]string, 0, len(req.Items))
		for _, it := range req.Items {
			def := s.cfg.FindTask(it.ScheduledTaskName)
			if def == nil {
				continue
			}
			t, err := time.ParseInLocation("2006-01-02T15:04", strings.TrimSpace(it.NextRun), time.Local)
			if err != nil {
				t, err = time.ParseInLocation("2006-01-02 15:04", strings.TrimSpace(it.NextRun), time.Local)
			}
			if err != nil {
				writeErr(w, http.StatusBadRequest, fmt.Sprintf("「%s」时间格式无效：%s", def.DisplayName, it.NextRun))
				return
			}
			if !t.After(time.Now().Add(10 * time.Second)) {
				t = time.Now().Add(1 * time.Minute)
			}
			saved, err := s.sched.SetExecutionPlan(def.ScheduledTaskName, t, it.IntervalMinutes, it.Enabled)
			if err != nil {
				writeErr(w, http.StatusInternalServerError, fmt.Sprintf("保存「%s」失败：%s", def.DisplayName, err.Error()))
				return
			}
			stTxt := "已禁用"
			if it.Enabled {
				stTxt = "已启用"
			}
			summaries = append(summaries, fmt.Sprintf("%s：每 %d 分钟（%s）", def.DisplayName, saved.IntervalMinutes, stTxt))
		}
		s.notifyStateChange()
		writeJSON(w, map[string]any{"ok": true, "message": "执行计划已保存并回读确认：\n" + strings.Join(summaries, "\n")})
		return
	}
	writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
}

func (s *Server) handleAutoReviewDetail(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, s.ar.GetDetailSnapshot())
}

func (s *Server) handleAutoReviewRefresh(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	started, err := s.ar.StartFilterRefreshAsync(func(ok bool, errMsg string) {
		s.BroadcastEvent(map[string]any{
			"type":  "filter_refreshed",
			"ok":    ok,
			"error": errMsg,
		})
		s.notifyStateChange()
	})
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	writeJSON(w, map[string]any{"ok": true, "started": started})
}

func (s *Server) handleAutoReviewSettings(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		Model           string `json:"model"`
		ReasoningEffort string `json:"reasoning_effort"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "参数错误")
		return
	}
	saved, err := s.ar.SaveSettings(req.Model, req.ReasoningEffort)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	rt := s.ar.GetRuntimeInfo()
	text := autoreview.FormatModelText(saved.Model, saved.ReasoningEffort, saved.FollowCodexConfig, rt.Provider)
	writeJSON(w, map[string]any{"ok": true, "settings": saved, "message": "模型设置已保存：" + text})
}

func (s *Server) handleAutoReviewRun(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	if err := s.ar.InvokeNow(nil); err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	s.notifyStateChange()
	writeJSON(w, map[string]any{"ok": true, "message": "已触发立即巡检，正在后台启动..."})
}

func (s *Server) handleAutoReviewStop(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	pids, err := s.ar.StopRun()
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	s.notifyStateChange()
	strs := make([]string, len(pids))
	for i, p := range pids {
		strs[i] = strconv.Itoa(p)
	}
	writeJSON(w, map[string]any{"ok": true, "pids": pids, "message": "已中止审查进程（PID：" + strings.Join(strs, ", ") + "）"})
}

func (s *Server) handleAutoReviewSchedule(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		Enabled bool `json:"enabled"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "参数错误")
		return
	}
	if _, err := s.sched.SetTaskEnabled(s.cfg.AutoReviewScheduledTaskName, req.Enabled); err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	s.notifyStateChange()
	msg := "已暂停自动巡检（仍可手动执行）"
	if req.Enabled {
		msg = "已恢复自动巡检"
	}
	writeJSON(w, map[string]any{"ok": true, "enabled": req.Enabled, "message": msg})
}

func (s *Server) handleAutoReviewSubmit(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		Iids []int `json:"iids"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "参数错误")
		return
	}
	res, err := s.ar.SubmitSelection(req.Iids)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	s.notifyStateChange()
	msg := "所选 MR 已审核通过或当前不可审查，未加入队列。"
	if len(res.AddedIids) > 0 {
		msg = fmt.Sprintf("已将 %d 个 MR 加入最高优审核队列", len(res.AddedIids))
		if len(res.SkippedIids) > 0 {
			msg += fmt.Sprintf("（%d 个已在队列）", len(res.SkippedIids))
		}
		if len(res.RejectedIids) > 0 {
			msg += fmt.Sprintf("（%d 个已批准或不可审查）", len(res.RejectedIids))
		}
	} else if len(res.SkippedIids) > 0 {
		msg = "所选 MR 已在优先队列中，未重复提交。"
	}
	writeJSON(w, map[string]any{"ok": true, "result": res, "message": msg})
}

func (s *Server) handleAutoReviewReports(w http.ResponseWriter, r *http.Request) {
	reps := s.ar.GetReports()
	pass, fix, timeout := 0, 0, 0
	for _, rep := range reps {
		switch {
		case strings.Contains(rep.Outcome, "通过") || strings.Contains(rep.Outcome, "建议合并") || strings.Contains(rep.Outcome, "批准"):
			pass++
		case strings.Contains(rep.Outcome, "需要修复"):
			fix++
		case strings.Contains(rep.Outcome, "超时") || strings.Contains(rep.Outcome, "未完成"):
			timeout++
		}
	}
	writeJSON(w, map[string]any{
		"total":   len(reps),
		"pass":    pass,
		"fix":     fix,
		"timeout": timeout,
		"reports": reps,
	})
}

func (s *Server) handleReportContent(w http.ResponseWriter, r *http.Request) {
	p := strings.TrimSpace(r.URL.Query().Get("path"))
	if p == "" {
		writeErr(w, http.StatusBadRequest, "缺少报告路径")
		return
	}
	abs, err := filepath.Abs(p)
	if err != nil {
		writeErr(w, http.StatusBadRequest, "路径非法")
		return
	}
	rootAbs, _ := filepath.Abs(s.cfg.AutoReviewRoot)
	if !strings.HasPrefix(strings.ToLower(abs), strings.ToLower(rootAbs)+`\`) {
		writeErr(w, http.StatusForbidden, "拒绝读取自动审查目录以外的文件")
		return
	}
	raw, err := os.ReadFile(abs)
	if err != nil {
		writeErr(w, http.StatusNotFound, "报告文件不存在或无法读取")
		return
	}
	writeJSON(w, map[string]any{
		"path":    abs,
		"content": string(config.StripUTF8BOM(raw)),
	})
}

func (s *Server) handleCommentsList(w http.ResponseWriter, r *http.Request) {
	iid, _ := strconv.Atoi(r.URL.Query().Get("iid"))
	if iid <= 0 {
		writeErr(w, http.StatusBadRequest, "无效 MR 编号")
		return
	}
	raw, err := s.ar.RunCommentAdmin(r.Context(), []string{"--iid", strconv.Itoa(iid), "--list"})
	if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_, _ = w.Write(raw)
}

func (s *Server) handleCommentsAction(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		Iid          int   `json:"iid"`
		NoteIds      []int `json:"note_ids"`
		SuppressOnly bool  `json:"suppress_only"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Iid <= 0 || len(req.NoteIds) == 0 {
		writeErr(w, http.StatusBadRequest, "请先勾选要处理的评论")
		return
	}
	flag := "--apply"
	if req.SuppressOnly {
		flag = "--suppress"
	}
	ids := make([]string, len(req.NoteIds))
	for i, id := range req.NoteIds {
		ids[i] = strconv.Itoa(id)
	}
	raw, err := s.ar.RunCommentAdmin(r.Context(), []string{
		"--iid", strconv.Itoa(req.Iid),
		flag,
		"--note-ids", strings.Join(ids, ","),
		"--reason", "panel_manual_ignore",
	})
	if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_, _ = w.Write(raw)
}

func (s *Server) handleSystemOpen(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
		return
	}
	var req struct {
		Action string `json:"action"` // url / file / dir / select / taskschd
		Target string `json:"target"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeErr(w, http.StatusBadRequest, "参数错误")
		return
	}
	var err error
	switch req.Action {
	case "taskschd":
		err = winui.OpenExternal("taskschd.msc")
	case "url":
		if strings.HasPrefix(req.Target, "http://") || strings.HasPrefix(req.Target, "https://") {
			err = winui.OpenExternal(req.Target)
		} else {
			writeErr(w, http.StatusBadRequest, "无效 URL")
			return
		}
	case "dir":
		if st, e := os.Stat(req.Target); e == nil && st.IsDir() {
			err = winui.OpenDirectory(req.Target)
		} else {
			writeErr(w, http.StatusNotFound, "目录不存在")
			return
		}
	case "select":
		if _, e := os.Stat(req.Target); e == nil {
			err = winui.OpenExplorerSelect(req.Target)
		} else {
			writeErr(w, http.StatusNotFound, "文件不存在")
			return
		}
	case "file":
		if _, e := os.Stat(req.Target); e == nil {
			err = winui.OpenExternal(req.Target)
		} else {
			writeErr(w, http.StatusNotFound, "文件不存在")
			return
		}
	default:
		writeErr(w, http.StatusBadRequest, "不支持的操作类型")
		return
	}
	if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, map[string]any{"ok": true})
}

func (s *Server) handleAutoStart(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet {
		writeJSON(w, map[string]any{"enabled": monitor.TestAutoStartEnabled(s.cfg)})
		return
	}
	if r.Method == http.MethodPost {
		var req struct {
			Enabled bool `json:"enabled"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			writeErr(w, http.StatusBadRequest, "参数错误")
			return
		}
		actual, err := monitor.SetAutoStartEnabled(s.cfg, req.Enabled)
		if err != nil {
			writeErr(w, http.StatusInternalServerError, err.Error())
			return
		}
		s.notifyStateChange()
		writeJSON(w, map[string]any{"ok": true, "enabled": actual})
		return
	}
	writeErr(w, http.StatusMethodNotAllowed, "Method Not Allowed")
}

func (s *Server) notifyStateChange() {
	if s.onStateChange != nil {
		go s.onStateChange()
	}
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(v)
}

func writeErr(w http.ResponseWriter, code int, msg string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": false, "error": msg})
}
