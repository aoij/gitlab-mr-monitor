package scheduler

import (
	"fmt"
	"os/exec"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/go-ole/go-ole"
	"github.com/go-ole/go-ole/oleutil"

	"gitlab-mr-monitor/internal/config"
)

// TaskView 描述单条 Windows 计划任务的快照信息。
type TaskView struct {
	TaskName        string     `json:"task_name"`
	State           string     `json:"state"`
	TaskPath        string     `json:"task_path"`
	IntervalMinutes int        `json:"interval_minutes"`
	LastRunTime     *time.Time `json:"last_run_time"`
	NextRunTime     *time.Time `json:"next_run_time"`
	LastTaskResult  uint32     `json:"last_task_result"`
}

type cacheEntry struct {
	stamp time.Time
	view  *TaskView
}

type comJob struct {
	fn   func(service *ole.IDispatch) error
	done chan error
}

// Client 通过专用 STA 线程复用 Windows Schedule.Service COM，保证零并发冲突与毫秒级响应。
type Client struct {
	cacheTTL time.Duration
	mu       sync.RWMutex
	cache    map[string]cacheEntry
	jobs     chan comJob
	quit     chan struct{}
}

var rxISOInterval = regexp.MustCompile(`^PT(?:(\d+)H)?(?:(\d+)M)?$`)

// NewClient 初始化计划任务 COM 调度客户端。
func NewClient(cacheTTLSeconds int) *Client {
	c := &Client{
		cacheTTL: time.Duration(cacheTTLSeconds) * time.Second,
		cache:    make(map[string]cacheEntry),
		jobs:     make(chan comJob, 32),
		quit:     make(chan struct{}),
	}
	go c.workerLoop()
	return c
}

// Close 停止后台 COM 线程并释放资源。
func (c *Client) Close() {
	select {
	case <-c.quit:
	default:
		close(c.quit)
	}
}

func (c *Client) workerLoop() {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	_ = ole.CoInitializeEx(0, ole.COINIT_APARTMENTTHREADED)
	defer ole.CoUninitialize()

	var service *ole.IDispatch
	ensureService := func() (*ole.IDispatch, error) {
		if service != nil {
			return service, nil
		}
		unk, err := oleutil.CreateObject("Schedule.Service")
		if err != nil {
			return nil, fmt.Errorf("创建 Schedule.Service COM 失败: %w", err)
		}
		disp, err := unk.QueryInterface(ole.IID_IDispatch)
		unk.Release()
		if err != nil {
			return nil, fmt.Errorf("查询 Schedule.Service IDispatch 失败: %w", err)
		}
		if _, err := oleutil.CallMethod(disp, "Connect"); err != nil {
			disp.Release()
			return nil, fmt.Errorf("连接任务计划程序服务失败: %w", err)
		}
		service = disp
		return service, nil
	}
	resetService := func() {
		if service != nil {
			service.Release()
			service = nil
		}
	}
	defer resetService()

	for {
		select {
		case <-c.quit:
			return
		case job := <-c.jobs:
			svc, err := ensureService()
			if err != nil {
				job.done <- err
				continue
			}
			err = job.fn(svc)
			if err != nil {
				// COM 断开时自动重建连接并重试一次。
				resetService()
				if svc2, err2 := ensureService(); err2 == nil {
					err = job.fn(svc2)
				}
			}
			job.done <- err
		}
	}
}

func (c *Client) runCOM(fn func(service *ole.IDispatch) error) error {
	done := make(chan error, 1)
	select {
	case c.jobs <- comJob{fn: fn, done: done}:
	case <-c.quit:
		return fmt.Errorf("计划任务客户端已关闭")
	}
	return <-done
}

// ClearCache 清空指定任务或全部任务的内存缓存。
func (c *Client) ClearCache(taskName string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if taskName == "" {
		clear(c.cache)
		return
	}
	delete(c.cache, strings.ToLower(taskName))
}

// BatchPreload 复用同一 COM 连接批量预热多条计划任务缓存。
func (c *Client) BatchPreload(defs []config.TaskDefinition, noCache bool) {
	now := time.Now()
	need := make([]config.TaskDefinition, 0, len(defs))
	if !noCache {
		c.mu.RLock()
		for _, d := range defs {
			ent, ok := c.cache[strings.ToLower(d.ScheduledTaskName)]
			if !ok || now.Sub(ent.stamp) >= c.cacheTTL {
				need = append(need, d)
			}
		}
		c.mu.RUnlock()
	} else {
		need = append(need, defs...)
	}
	if len(need) == 0 {
		return
	}

	fetched := make(map[string]*TaskView, len(need))
	_ = c.runCOM(func(svc *ole.IDispatch) error {
		rootVar, err := oleutil.CallMethod(svc, "GetFolder", `\`)
		if err != nil {
			return err
		}
		defer rootVar.Clear()
		rootFolder := rootVar.ToIDispatch()

		for _, d := range need {
			node := findTaskInFolder(rootFolder, d.ScheduledTaskName)
			if node == nil {
				continue
			}
			v := extractTaskView(node, d.ScheduledTaskName, d.DefaultPeriodMinutes)
			node.Release()
			fetched[strings.ToLower(d.ScheduledTaskName)] = v
		}
		return nil
	})

	if len(fetched) > 0 {
		c.mu.Lock()
		stamp := time.Now()
		for k, v := range fetched {
			c.cache[k] = cacheEntry{stamp: stamp, view: v}
		}
		c.mu.Unlock()
	}
}

// GetTaskView 获取单条计划任务视图（默认命中短期内存缓存）。
func (c *Client) GetTaskView(taskName string, defaultMinutes int, noCache bool) (*TaskView, error) {
	key := strings.ToLower(taskName)
	if !noCache {
		c.mu.RLock()
		if ent, ok := c.cache[key]; ok && time.Since(ent.stamp) < c.cacheTTL {
			c.mu.RUnlock()
			return ent.view, nil
		}
		c.mu.RUnlock()
	}

	var result *TaskView
	err := c.runCOM(func(svc *ole.IDispatch) error {
		rootVar, err := oleutil.CallMethod(svc, "GetFolder", `\`)
		if err != nil {
			return err
		}
		defer rootVar.Clear()
		rootFolder := rootVar.ToIDispatch()

		node := findTaskInFolder(rootFolder, taskName)
		if node == nil {
			return nil
		}
		defer node.Release()
		result = extractTaskView(node, taskName, defaultMinutes)
		return nil
	})
	if err != nil {
		return nil, err
	}
	if !noCache && result != nil {
		c.mu.Lock()
		c.cache[key] = cacheEntry{stamp: time.Now(), view: result}
		c.mu.Unlock()
	}
	return result, nil
}

// SetTaskEnabled 通过 COM 原生启停计划任务并回读校验。
func (c *Client) SetTaskEnabled(taskName string, enabled bool) (*TaskView, error) {
	err := c.runCOM(func(svc *ole.IDispatch) error {
		rootVar, err := oleutil.CallMethod(svc, "GetFolder", `\`)
		if err != nil {
			return err
		}
		defer rootVar.Clear()
		rootFolder := rootVar.ToIDispatch()

		node := findTaskInFolder(rootFolder, taskName)
		if node == nil {
			return fmt.Errorf("未找到计划任务：%s", taskName)
		}
		defer node.Release()

		if v, err := oleutil.PutProperty(node, "Enabled", enabled); err != nil {
			return err
		} else if v != nil {
			v.Clear()
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	c.ClearCache(taskName)
	after, err := c.GetTaskView(taskName, 10, true)
	if err != nil || after == nil {
		return nil, fmt.Errorf("操作后无法回读计划任务：%s", taskName)
	}
	actualEnabled := after.State != "Disabled"
	if actualEnabled != enabled {
		return nil, fmt.Errorf("计划任务状态未生效：当前为 %s", after.State)
	}
	return after, nil
}

// StartTask 通过 COM 立即触发计划任务。
func (c *Client) StartTask(def config.TaskDefinition) (status string, msg string) {
	view, err := c.GetTaskView(def.ScheduledTaskName, def.DefaultPeriodMinutes, true)
	if err != nil {
		return "Failed", err.Error()
	}
	if view == nil {
		return "Failed", fmt.Sprintf("未找到计划任务：%s", def.ScheduledTaskName)
	}
	if view.State == "Disabled" {
		return "Disabled", "任务当前已禁用，请先启用该计划任务。"
	}
	if view.State == "Running" {
		return "Running", fmt.Sprintf("%s 正在执行，本次未重复启动。", def.DisplayName)
	}

	err = c.runCOM(func(svc *ole.IDispatch) error {
		rootVar, err := oleutil.CallMethod(svc, "GetFolder", `\`)
		if err != nil {
			return err
		}
		defer rootVar.Clear()
		rootFolder := rootVar.ToIDispatch()

		node := findTaskInFolder(rootFolder, def.ScheduledTaskName)
		if node == nil {
			return fmt.Errorf("未找到计划任务：%s", def.ScheduledTaskName)
		}
		defer node.Release()
		if v, err := oleutil.CallMethod(node, "Run", nil); err != nil {
			return err
		} else if v != nil {
			v.Clear()
		}
		return nil
	})
	if err != nil {
		return "Failed", err.Error()
	}
	c.ClearCache(def.ScheduledTaskName)
	return "Started", fmt.Sprintf("已请求立即执行 %s。", def.DisplayName)
}

// SetExecutionPlan 更新计划任务的下次执行时间、循环间隔与启停状态，并回读确认。
func (c *Client) SetExecutionPlan(taskName string, startAt time.Time, intervalMinutes int, enabled bool) (*TaskView, error) {
	if intervalMinutes < 1 || intervalMinutes > 1440 {
		return nil, fmt.Errorf("循环间隔必须在 1~1440 分钟之间")
	}
	if !startAt.After(time.Now().Add(5 * time.Second)) {
		return nil, fmt.Errorf("下次执行时间必须晚于当前时间")
	}
	view, err := c.GetTaskView(taskName, intervalMinutes, true)
	if err != nil || view == nil {
		return nil, fmt.Errorf("未找到计划任务：%s", taskName)
	}

	// 先尝试原生 COM 更新触发器（毫秒级、零进程）；若因安全描述符受限则优雅降级到无窗 PowerShell Set-ScheduledTask。
	comErr := c.updateTriggerViaCOM(taskName, view.TaskPath, startAt, intervalMinutes)
	if comErr != nil {
		if psErr := updateTriggerViaPowerShell(taskName, view.TaskPath, startAt, intervalMinutes); psErr != nil {
			return nil, fmt.Errorf("修改触发器失败（COM: %v; PS: %v）", comErr, psErr)
		}
	}

	if _, err := c.SetTaskEnabled(taskName, enabled); err != nil {
		return nil, err
	}
	c.ClearCache(taskName)
	saved, err := c.GetTaskView(taskName, 0, true)
	if err != nil || saved == nil {
		return nil, fmt.Errorf("任务计划保存后无法回读：%s", taskName)
	}
	if saved.IntervalMinutes != intervalMinutes {
		return nil, fmt.Errorf("任务计划保存未生效：期望 %d 分钟，实际 %d 分钟", intervalMinutes, saved.IntervalMinutes)
	}
	return saved, nil
}

func (c *Client) updateTriggerViaCOM(taskName, taskPath string, startAt time.Time, intervalMinutes int) error {
	return c.runCOM(func(svc *ole.IDispatch) error {
		folderPath := strings.TrimRight(taskPath, `\`)
		if folderPath == "" {
			folderPath = `\`
		}
		folderVar, err := oleutil.CallMethod(svc, "GetFolder", folderPath)
		if err != nil {
			return err
		}
		folder := folderVar.ToIDispatch()
		defer folder.Release()

		taskVar, err := oleutil.CallMethod(folder, "GetTask", taskName)
		if err != nil {
			return err
		}
		task := taskVar.ToIDispatch()
		defer task.Release()

		defVar, err := oleutil.GetProperty(task, "Definition")
		if err != nil {
			return err
		}
		def := defVar.ToIDispatch()
		defer def.Release()

		triggersVar, err := oleutil.GetProperty(def, "Triggers")
		if err != nil {
			return err
		}
		triggers := triggersVar.ToIDispatch()
		defer triggers.Release()

		if _, err := oleutil.CallMethod(triggers, "Clear"); err != nil {
			return err
		}
		// TASK_TRIGGER_TIME = 1
		trigVar, err := oleutil.CallMethod(triggers, "Create", 1)
		if err != nil {
			return err
		}
		trig := trigVar.ToIDispatch()
		defer trig.Release()

		_, _ = oleutil.PutProperty(trig, "StartBoundary", startAt.Format("2006-01-02T15:04:05"))
		_, _ = oleutil.PutProperty(trig, "Enabled", true)

		repVar, err := oleutil.GetProperty(trig, "Repetition")
		if err != nil {
			return err
		}
		rep := repVar.ToIDispatch()
		defer rep.Release()

		_, err = oleutil.PutProperty(rep, "Interval", fmt.Sprintf("PT%dM", intervalMinutes))
		if err != nil {
			return err
		}
		// 保持无限期循环（空字符串表示 Indefinitely）
		_, _ = oleutil.PutProperty(rep, "Duration", "")

		// TASK_CREATE_OR_UPDATE = 6, TASK_LOGON_INTERACTIVE_TOKEN = 3
		_, err = oleutil.CallMethod(folder, "RegisterTaskDefinition", taskName, def, 6, nil, nil, 3, nil)
		return err
	})
}

func updateTriggerViaPowerShell(taskName, taskPath string, startAt time.Time, intervalMinutes int) error {
	script := fmt.Sprintf(
		`$t = New-ScheduledTaskTrigger -Once -At ([DateTime]::Parse('%s')) -RepetitionInterval (New-TimeSpan -Minutes %d); Set-ScheduledTask -TaskName '%s' -TaskPath '%s' -Trigger $t | Out-Null`,
		startAt.Format("2006-01-02 15:04:05"),
		intervalMinutes,
		strings.ReplaceAll(taskName, "'", "''"),
		strings.ReplaceAll(taskPath, "'", "''"),
	)
	cmd := exec.Command("pwsh.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("%v: %s", err, strings.TrimSpace(string(out)))
	}
	return nil
}

func findTaskInFolder(folder *ole.IDispatch, taskName string) *ole.IDispatch {
	if v, err := oleutil.CallMethod(folder, "GetTask", taskName); err == nil {
		if v.VT == ole.VT_DISPATCH && v.Val != 0 {
			disp := v.ToIDispatch()
			disp.AddRef()
			v.Clear()
			return disp
		}
		v.Clear()
	}
	subFoldersVar, err := oleutil.CallMethod(folder, "GetFolders", 0)
	if err != nil {
		return nil
	}
	defer subFoldersVar.Clear()
	if subFoldersVar.VT != ole.VT_DISPATCH || subFoldersVar.Val == 0 {
		return nil
	}
	subFolders := subFoldersVar.ToIDispatch()

	countVar, err := oleutil.GetProperty(subFolders, "Count")
	if err != nil {
		return nil
	}
	count := int(countVar.Val)
	countVar.Clear()

	for i := 1; i <= count; i++ {
		itemVar, err := oleutil.GetProperty(subFolders, "Item", i)
		if err != nil {
			continue
		}
		if itemVar.VT != ole.VT_DISPATCH || itemVar.Val == 0 {
			itemVar.Clear()
			continue
		}
		found := findTaskInFolder(itemVar.ToIDispatch(), taskName)
		itemVar.Clear()
		if found != nil {
			return found
		}
	}
	return nil
}

func extractTaskView(node *ole.IDispatch, taskName string, defaultMinutes int) *TaskView {
	stateCode := 0
	if v, err := oleutil.GetProperty(node, "State"); err == nil {
		stateCode = int(v.Val)
		v.Clear()
	}
	stateText := "Unknown"
	switch stateCode {
	case 1:
		stateText = "Disabled"
	case 2:
		stateText = "Queued"
	case 3:
		stateText = "Ready"
	case 4:
		stateText = "Running"
	}

	taskPath := `\`
	if v, err := oleutil.GetProperty(node, "Path"); err == nil {
		p := v.ToString()
		v.Clear()
		if idx := strings.LastIndex(p, `\`); idx > 0 {
			taskPath = p[:idx+1]
		}
	}

	var lastRun *time.Time
	if v, err := oleutil.GetProperty(node, "LastRunTime"); err == nil {
		if t, ok := variantToLocalTime(v); ok {
			lastRun = &t
		}
		v.Clear()
	}
	var nextRun *time.Time
	if v, err := oleutil.GetProperty(node, "NextRunTime"); err == nil {
		if t, ok := variantToLocalTime(v); ok {
			nextRun = &t
		}
		v.Clear()
	}

	var lastResult uint32
	if v, err := oleutil.GetProperty(node, "LastTaskResult"); err == nil {
		lastResult = uint32(v.Val)
		v.Clear()
	}

	intervalText := ""
	if defVar, err := oleutil.GetProperty(node, "Definition"); err == nil {
		if defVar.Val != 0 {
			def := defVar.ToIDispatch()
			if trigsVar, err := oleutil.GetProperty(def, "Triggers"); err == nil {
				if trigsVar.Val != 0 {
					trigs := trigsVar.ToIDispatch()
					if t1Var, err := oleutil.GetProperty(trigs, "Item", 1); err == nil {
						if t1Var.Val != 0 {
							t1 := t1Var.ToIDispatch()
							if repVar, err := oleutil.GetProperty(t1, "Repetition"); err == nil {
								if repVar.Val != 0 {
									rep := repVar.ToIDispatch()
									if iv, err := oleutil.GetProperty(rep, "Interval"); err == nil {
										intervalText = iv.ToString()
										iv.Clear()
									}
								}
								repVar.Clear()
							}
						}
						t1Var.Clear()
					}
				}
				trigsVar.Clear()
			}
		}
		defVar.Clear()
	}

	return &TaskView{
		TaskName:        taskName,
		State:           stateText,
		TaskPath:        taskPath,
		IntervalMinutes: ParseIntervalMinutes(intervalText, defaultMinutes),
		LastRunTime:     lastRun,
		NextRunTime:     nextRun,
		LastTaskResult:  lastResult,
	}
}

func variantToLocalTime(v *ole.VARIANT) (time.Time, bool) {
	if v == nil || v.VT != ole.VT_DATE {
		return time.Time{}, false
	}
	t, err := ole.GetVariantDate(uint64(v.Val))
	if err != nil || t.Year() <= 1900 {
		return time.Time{}, false
	}
	// Windows COM VT_DATE 在任务计划程序中已是本地时间，修正 Location 为 time.Local。
	local := time.Date(t.Year(), t.Month(), t.Day(), t.Hour(), t.Minute(), t.Second(), t.Nanosecond(), time.Local)
	return local, true
}

// ParseIntervalMinutes 将 ISO-8601 间隔（如 PT2M、PT1H30M）转为分钟数。
func ParseIntervalMinutes(interval string, fallback int) int {
	m := rxISOInterval.FindStringSubmatch(strings.TrimSpace(interval))
	if len(m) == 3 {
		hours, _ := strconv.Atoi(m[1])
		mins, _ := strconv.Atoi(m[2])
		total := hours*60 + mins
		if total >= 1 {
			return total
		}
	}
	return fallback
}
