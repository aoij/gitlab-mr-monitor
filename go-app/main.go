package main

import (
	"crypto/rand"
	"embed"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"runtime/debug"
	"strings"
	"sync"
	"time"

	"golang.org/x/sys/windows"

	"gitlab-mr-monitor/internal/autoreview"
	"gitlab-mr-monitor/internal/config"
	"gitlab-mr-monitor/internal/monitor"
	"gitlab-mr-monitor/internal/scheduler"
	"gitlab-mr-monitor/internal/server"
	"gitlab-mr-monitor/internal/winui"
)

//go:embed web/*
var embeddedWebFS embed.FS

type instanceFile struct {
	URL   string `json:"url"`
	Token string `json:"token"`
	PID   int    `json:"pid"`
}

func appendDiagLog(cfg *config.Config, level, msg string) {
	logPath := filepath.Join(cfg.MonitorRoot, "go-monitor.log")
	monitor.RotateLogIfNeeded(logPath, 1024*1024, 3)
	f, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = fmt.Fprintf(f, "[%s] [%s] %s\r\n", time.Now().Format("2006-01-02 15:04:05"), level, msg)
}

func main() {
	snapshotOnly := flag.Bool("snapshot-only", false, "无 UI 快路径，直接输出监控 JSON 快照后退出")
	lightMode := flag.Bool("light", false, "配合 -snapshot-only 仅输出轻量托盘心跳快照")
	autoReviewOnly := flag.Bool("autoreview-detail-only", false, "无 UI 快路径，输出自动审查详情 JSON 后退出")
	silentStart := flag.Bool("silent", false, "静默启动仅驻留系统托盘，不自动弹出主控台")
	refreshSeconds := flag.Int("refresh", 60, "后台托盘静默心跳周期（秒）")
	logTailLines := flag.Int("tail", 50, "日志默认尾部行数")
	flag.Parse()

	cfg := config.Load()
	defer func() {
		if r := recover(); r != nil {
			appendDiagLog(cfg, "PANIC", fmt.Sprintf("%v\n%s", r, string(debug.Stack())))
		}
	}()
	sched := scheduler.NewClient(cfg.ScheduledTaskViewCacheSeconds)
	defer sched.Close()
	ar := autoreview.NewService(cfg, sched)

	webSub, err := fs.Sub(embeddedWebFS, "web")
	if err != nil {
		os.Exit(1)
	}

	if *snapshotOnly || *autoReviewOnly {
		if *autoReviewOnly {
			b, _ := json.Marshal(ar.GetDetailSnapshot())
			fmt.Println(string(b))
			return
		}
		srv := server.New(cfg, sched, ar, webSub, "")
		snap := srv.BuildSnapshot(*lightMode, !*lightMode, !*lightMode, false, *logTailLines)
		b, _ := json.Marshal(snap)
		fmt.Println(string(b))
		return
	}

	// 单实例保护：若已在运行，则直接向已运行的本地服务发送唤醒命令打开主控台，零闪烁。
	instPath := filepath.Join(os.TempDir(), "gitlab-mr-monitor-go.instance.json")
	mutexName, _ := windows.UTF16PtrFromString(`Local\Codex-GitLabMRMonitor-Go-Single`)
	hMutex, err := windows.CreateMutex(nil, false, mutexName)
	if err == windows.ERROR_ALREADY_EXISTS {
		if hMutex != 0 {
			_ = windows.CloseHandle(hMutex)
		}
		wakeExistingInstance(instPath)
		return
	}
	if hMutex != 0 {
		defer windows.CloseHandle(hMutex)
	}

	token := randomHex(16)
	srv := server.New(cfg, sched, ar, webSub, token)
	baseURL, err := srv.Start()
	if err != nil {
		os.Exit(1)
	}
	defer srv.Shutdown()

	_ = config.WriteJSONAtomic(instPath, instanceFile{URL: baseURL, Token: token, PID: os.Getpid()})
	defer os.Remove(instPath)

	var (
		stateMu          sync.Mutex
		trayState        = winui.TrayState{StatusTag: "加载", StatusText: "正在读取监控状态...", Tooltip: cfg.AppTitle, AutoStartChecked: monitor.TestAutoStartEnabled(cfg)}
		hasFirstSnapshot bool
		notifiedFPs      = make(map[string]bool)
		lastAlertView    = "exceptions"
	)

	var tray *winui.TrayApp
	winMgr := winui.NewWindowManager(
		baseURL,
		token,
		srv.HasActiveClients,
		func(view string) {
			srv.BroadcastEvent(map[string]any{"type": "navigate", "view": view})
		},
		func() {
			// 所有 Edge 独立窗关闭后主动整理 Go 物理内存
			winui.OptimizeProcessMemory()
		},
	)

	var refreshHeartbeat func(force bool)
	refreshHeartbeat = func(force bool) {
		snap := srv.BuildSnapshot(true, false, false, force, *logTailLines)
		abnormalCount, attentionCount := 0, 0
		for _, t := range snap.Tasks {
			switch t.Status {
			case "异常":
				abnormalCount++
			case "注意":
				attentionCount++
			}
		}

		statusText := "全部正常 · 无待审 MR"
		switch snap.Overall {
		case "正常":
			if snap.AutoReviewPendingCount > 0 {
				statusText = fmt.Sprintf("全部正常 · %d 条待审", snap.AutoReviewPendingCount)
			}
		case "注意":
			if snap.AutoReviewPendingCount > 0 {
				statusText = fmt.Sprintf("存在注意项 · %d 条待审", snap.AutoReviewPendingCount)
			} else {
				statusText = fmt.Sprintf("存在 %d 项注意", attentionCount)
			}
		default:
			statusText = fmt.Sprintf("发现 %d 项异常（点击排查）", abnormalCount)
		}

		tip := fmt.Sprintf("GitLab MR 监控：%s", snap.Overall)
		if snap.AutoReviewPendingCount > 0 {
			tip += fmt.Sprintf("（%d 待审）", snap.AutoReviewPendingCount)
		}
		tip += " " + time.Now().Format("15:04:05")

		newState := winui.TrayState{
			StatusTag:        snap.Overall,
			StatusText:       statusText,
			Tooltip:          tip,
			AutoReviewPaused: snap.AutoReviewPaused,
			AutoStartChecked: snap.AutoStartEnabled,
		}

		stateMu.Lock()
		trayState = newState
		firstDone := hasFirstSnapshot
		hasFirstSnapshot = true

		freshAlerts := make([]monitor.AlertItem, 0)
		for _, a := range snap.NewAlerts {
			if a.Status != "异常" && !a.IsAuthBlocked {
				continue
			}
			if firstDone && !notifiedFPs[a.Fingerprint] {
				notifiedFPs[a.Fingerprint] = true
				freshAlerts = append(freshAlerts, a)
			}
		}
		if snap.Overall == "正常" && len(notifiedFPs) > 0 {
			clear(notifiedFPs)
		}
		stateMu.Unlock()

		if tray != nil {
			tray.UpdateState(newState)
		}
		if srv.HasActiveClients() {
			srv.BroadcastEvent(map[string]any{"type": "refresh"})
		}

		if len(freshAlerts) > 0 && tray != nil {
			hasAuth := false
			lines := make([]string, 0, len(freshAlerts))
			for _, a := range freshAlerts {
				if a.IsAuthBlocked {
					hasAuth = true
				}
				lines = append(lines, fmt.Sprintf("[%s] %s", a.Name, a.Message))
			}
			title := "GitLab MR 监控：任务异常提醒"
			level := "error"
			if hasAuth {
				title = "GitLab MR 监控：DWS 需要人工授权"
				level = "warning"
			}
			body := strings.Join(lines, "\n")
			if r := []rune(body); len(r) > 220 {
				body = string(r[:217]) + "..."
			}
			lastAlertView = "exceptions"
			tray.ShowBalloon(title, body, level)
		}
	}

	srv.SetHooks(
		func(view string) { _ = winMgr.Open(view) },
		func() { refreshHeartbeat(true) },
		func() { winui.OptimizeProcessMemory() },
	)

	tray = winui.NewTrayApp(winui.TrayCallbacks{
		OnDoubleClick: func() { _ = winMgr.Open("overview") },
		OnBalloonClick: func() {
			_ = winMgr.Open(lastAlertView)
		},
		GetState: func() winui.TrayState {
			stateMu.Lock()
			st := trayState
			stateMu.Unlock()
			st.AutoStartChecked = monitor.TestAutoStartEnabled(cfg)
			return st
		},
		OnCommand: func(cmdID uint32) {
			switch cmdID {
			case winui.CmdOpenOverview:
				_ = winMgr.Open("overview")
			case winui.CmdOpenAutoReview:
				_ = winMgr.Open("autoreview")
			case winui.CmdOpenHistory:
				_ = winMgr.Open("history")
			case winui.CmdOpenSchedulePlan:
				_ = winMgr.Open("plan")
			case winui.CmdRefreshNow:
				refreshHeartbeat(true)
			case winui.CmdRunAllNotify:
				started := make([]string, 0)
				for _, d := range cfg.Tasks {
					if d.IncludeInRunAll {
						if st, _ := sched.StartTask(d); st == "Started" {
							started = append(started, d.DisplayName)
						}
					}
				}
				refreshHeartbeat(true)
				msg := "没有可新启动的通知任务（可能正在执行或已禁用）。"
				if len(started) > 0 {
					msg = "已请求执行：" + strings.Join(started, "、")
				}
				tray.ShowBalloon(cfg.AppTitle, msg, "info")
			case winui.CmdRunTask0, winui.CmdRunTask1, winui.CmdRunTask2:
				idx := int(cmdID - winui.CmdRunTask0)
				if idx >= 0 && idx < len(cfg.Tasks) {
					_, msg := sched.StartTask(cfg.Tasks[idx])
					refreshHeartbeat(true)
					tray.ShowBalloon(cfg.AppTitle, msg, "info")
				}
			case winui.CmdRunTask3:
				if err := ar.InvokeNow(nil); err != nil {
					tray.ShowBalloon(cfg.AppTitle, err.Error(), "warning")
				} else {
					refreshHeartbeat(true)
					tray.ShowBalloon(cfg.AppTitle, "已触发 MR 自动代码审查。", "info")
				}
			case winui.CmdToggleAutoReview:
				stateMu.Lock()
				wantEnable := trayState.AutoReviewPaused
				stateMu.Unlock()
				if _, err := sched.SetTaskEnabled(cfg.AutoReviewScheduledTaskName, wantEnable); err != nil {
					tray.ShowBalloon(cfg.AppTitle, "切换巡检失败："+err.Error(), "error")
					return
				}
				refreshHeartbeat(true)
				if wantEnable {
					tray.ShowBalloon(cfg.AppTitle, "已恢复 MR 自动代码审查定时巡检。", "info")
				} else {
					tray.ShowBalloon(cfg.AppTitle, "已暂停 MR 自动代码审查定时巡检（仍可手动触发）。", "info")
				}
			case winui.CmdOpenDirNotify:
				_ = winui.OpenDirectory(cfg.MergeNotifyRoot)
			case winui.CmdOpenDirReminder:
				_ = winui.OpenDirectory(cfg.MergeReminderRoot)
			case winui.CmdOpenDirReviewRem:
				_ = winui.OpenDirectory(cfg.ReviewReminderRoot)
			case winui.CmdOpenDirAutoReview:
				_ = winui.OpenDirectory(cfg.AutoReviewRoot)
			case winui.CmdOpenTaskScheduler:
				_ = winui.OpenExternal("taskschd.msc")
			case winui.CmdToggleAutoStart:
				cur := monitor.TestAutoStartEnabled(cfg)
				if actual, err := monitor.SetAutoStartEnabled(cfg, !cur); err != nil {
					tray.ShowBalloon(cfg.AppTitle, "设置开机自启失败："+err.Error(), "error")
				} else {
					refreshHeartbeat(false)
					if actual {
						tray.ShowBalloon(cfg.AppTitle, "已开启开机自动启动（Go 原生单文件版）。", "info")
					} else {
						tray.ShowBalloon(cfg.AppTitle, "已关闭开机自动启动。", "info")
					}
				}
			case winui.CmdExit:
				srv.BroadcastEvent(map[string]any{"type": "shutdown"})
				time.Sleep(120 * time.Millisecond)
				winMgr.CloseStaleWindows()
				tray.Quit()
			}
		},
	})

	stopTicker := make(chan struct{})
	go func() {
		tray.WaitReady()
		refreshHeartbeat(false)
		// 首次静默启动时先主动压缩一轮物理工作集，把托盘常驻内存压到个位数 MB
		winui.OptimizeProcessMemory()
		if !*silentStart {
			_ = winMgr.Open("overview")
		}

		interval := *refreshSeconds
		if interval < 15 {
			interval = 60
		}
		ticker := time.NewTicker(time.Duration(interval) * time.Second)
		defer ticker.Stop()

		// 窗口打开时轻量监听自动审查状态文件 mtime，有变更立即经 SSE 推前端（无窗口时零开销）。
		watchTick := time.NewTicker(2 * time.Second)
		defer watchTick.Stop()
		watchSig := func() string {
			var b strings.Builder
			for _, p := range []string{cfg.AutoReviewRunStatusPath, cfg.AutoReviewFilterResultPath, cfg.AutoReviewPanelFilterResultPath} {
				if st, err := os.Stat(p); err == nil {
					fmt.Fprintf(&b, "%d:%d|", st.Size(), st.ModTime().UnixNano())
				} else {
					b.WriteString("0|")
				}
			}
			return b.String()
		}
		lastWatchSig := watchSig()

		for {
			select {
			case <-stopTicker:
				return
			case <-watchTick.C:
				if !srv.HasActiveClients() {
					continue
				}
				curSig := watchSig()
				if curSig != lastWatchSig {
					lastWatchSig = curSig
					srv.BroadcastEvent(map[string]any{"type": "autoreview_updated"})
				}
			case <-ticker.C:
				refreshHeartbeat(false)
				if !srv.HasActiveClients() {
					winui.OptimizeProcessMemory()
				}
			}
		}
	}()

	_ = tray.Run()
	close(stopTicker)
}

func wakeExistingInstance(instPath string) {
	raw, err := os.ReadFile(instPath)
	if err != nil {
		return
	}
	var inst instanceFile
	if json.Unmarshal(config.StripUTF8BOM(raw), &inst) != nil || inst.URL == "" {
		return
	}
	client := &http.Client{Timeout: 2 * time.Second}
	req, err := http.NewRequest(http.MethodPost, inst.URL+"/api/ui/open?view=overview", nil)
	if err != nil {
		return
	}
	req.Header.Set("X-Monitor-Token", inst.Token)
	resp, err := client.Do(req)
	if err == nil {
		_ = resp.Body.Close()
	}
}

func randomHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}
