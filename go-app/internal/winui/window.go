package winui

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime/debug"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	kernel32                 = windows.NewLazySystemDLL("kernel32.dll")
	procSetWorkingSetEx      = kernel32.NewProc("SetProcessWorkingSetSizeEx")
	user32Win                = windows.NewLazySystemDLL("user32.dll")
	procEnumWindows          = user32Win.NewProc("EnumWindows")
	procGetWindowTextW       = user32Win.NewProc("GetWindowTextW")
	procGetWindowTextLengthW = user32Win.NewProc("GetWindowTextLengthW")
	procIsWindowVisible      = user32Win.NewProc("IsWindowVisible")
	procShowWindow           = user32Win.NewProc("ShowWindow")
	procSetForegroundWindow  = user32Win.NewProc("SetForegroundWindow")
	procGetSystemMetrics     = user32Win.NewProc("GetSystemMetrics")
)

const (
	swRestore  = 9
	swShow     = 5
	smCXScreen = 0
	smCYScreen = 1
	wmClose    = 0x0010
)

// OptimizeProcessMemory 释放 Go 闲置堆并回退物理工作集冷页，压低托盘静默内存占用。
func OptimizeProcessMemory() {
	debug.FreeOSMemory()
	h, err := windows.GetCurrentProcess()
	if err != nil {
		return
	}
	minusOne := ^uintptr(0)
	_, _, _ = procSetWorkingSetEx.Call(uintptr(h), minusOne, minusOne, 0)
}

// WindowManager 管理销毁式 Edge App 独立窗口：
// - 窗口未开时以 --app + 独立 profile 秒开无地址栏原生窗口；
// - 窗口已开时通过 SSE 切换页面并把已有窗口前置聚焦；
// - 窗口关闭后 Edge 独立进程立刻退出，浏览器内存 100% 归零。
type WindowManager struct {
	mu          sync.Mutex
	baseURL     string
	token       string
	profileDir  string
	edgePath    string
	isUIClient  func() bool
	sendNav     func(view string)
	onAllClosed func()
}

// NewWindowManager 创建独立应用窗口管理器。
func NewWindowManager(baseURL, token string, isUIClient func() bool, sendNav func(view string), onAllClosed func()) *WindowManager {
	profileDir := filepath.Join(os.TempDir(), "gitlab-mr-monitor-edge-app")
	return &WindowManager{
		baseURL:     strings.TrimRight(baseURL, "/"),
		token:       token,
		profileDir:  profileDir,
		edgePath:    findEdgePath(),
		isUIClient:  isUIClient,
		sendNav:     sendNav,
		onAllClosed: onAllClosed,
	}
}

func findEdgePath() string {
	candidates := []string{
		`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`,
		`C:\Program Files\Microsoft\Edge\Application\msedge.exe`,
	}
	if local := os.Getenv("LOCALAPPDATA"); local != "" {
		candidates = append(candidates, filepath.Join(local, `Microsoft\Edge\Application\msedge.exe`))
	}
	for _, p := range candidates {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}
	if p, err := exec.LookPath("msedge.exe"); err == nil {
		return p
	}
	return ""
}

// Open 打开或聚焦到指定视图（overview / autoreview / history / exceptions / logs / plan）。
func (w *WindowManager) Open(view string) error {
	if view == "" {
		view = "overview"
	}
	// 若前端已有活跃窗口连接，直接指令切页并前置聚焦，避免重复弹多个窗。
	if w.isUIClient != nil && w.isUIClient() {
		if w.sendNav != nil {
			w.sendNav(view)
		}
		if focusMonitorWindow() {
			return nil
		}
	} else if w.CloseStaleWindows() > 0 {
		// 当前后端无活跃连接但桌面残留同名窗口，属于旧后端遗留僵尸窗，先温和关闭再开新窗。
		time.Sleep(220 * time.Millisecond)
	}

	targetURL := fmt.Sprintf("%s/?token=%s#%s", w.baseURL, w.token, view)
	w.mu.Lock()
	edge := w.edgePath
	profileDir := w.profileDir
	w.mu.Unlock()

	if edge == "" {
		// 极端无 Edge 环境兜底使用系统默认浏览器打开。
		return OpenExternal(targetURL)
	}
	_ = os.MkdirAll(profileDir, 0o755)
	winW, winH := calcInitialWindowSize()
	args := []string{
		"--app=" + targetURL,
		"--user-data-dir=" + profileDir,
		fmt.Sprintf("--window-size=%d,%d", winW, winH),
		"--no-first-run",
		"--no-default-browser-check",
		"--disable-extensions",
		"--disable-sync",
		"--disable-background-networking",
		"--disable-component-update",
		"--disable-gpu-shader-disk-cache",
		"--disk-cache-size=1",
		"--media-cache-size=1",
		"--disable-breakpad",
		"--disable-crash-reporter",
		"--disable-domain-reliability",
		"--disable-features=msEdgeSidebarV2",
	}
	cmd := exec.Command(edge, args...)
	if err := cmd.Start(); err != nil {
		return OpenExternal(targetURL)
	}
	go func() {
		_ = cmd.Wait()
		PruneEdgeProfileCache(profileDir)
		if w.onAllClosed != nil {
			w.onAllClosed()
		}
		OptimizeProcessMemory()
	}()
	return nil
}

func calcInitialWindowSize() (int, int) {
	sw, _, _ := procGetSystemMetrics.Call(smCXScreen)
	sh, _, _ := procGetSystemMetrics.Call(smCYScreen)
	w, h := 1280, 820
	if sw > 600 {
		maxW := int(float64(sw) * 0.90)
		if w > maxW {
			w = maxW
		}
	}
	if sh > 500 {
		maxH := int(float64(sh) * 0.88)
		if h > maxH {
			h = maxH
		}
	}
	return w, h
}

// PruneEdgeProfileCache 清理独立 Edge App Profile 产生的组件/着色器/崩溃转储等磁盘垃圾，保留极小配置。
func PruneEdgeProfileCache(profileDir string) {
	if strings.TrimSpace(profileDir) == "" {
		return
	}
	junkDirs := []string{
		"ShaderCache", "GrShaderCache", "GraphiteDawnCache", "Crashpad",
		"BrowserMetrics", "ZxcvbnData", "SmartScreen", "OriginTrials",
		"Subresource Filter", "SafetyTips", "CertificateRevocation",
		"FileTypePolicies", "MEIPreload", "WidevineCdm", "Edge Wallet",
		filepath.Join("Default", "Cache"),
		filepath.Join("Default", "Code Cache"),
		filepath.Join("Default", "GPUCache"),
		filepath.Join("Default", "DawnGraphiteCache"),
		filepath.Join("Default", "DawnWebGPUCache"),
		filepath.Join("Default", "Service Worker"),
	}
	for _, rel := range junkDirs {
		_ = os.RemoveAll(filepath.Join(profileDir, rel))
	}
}

var (
	focusMu     sync.Mutex
	focusFound  bool
	focusWinCb  = syscall.NewCallback(enumFocusWindowProc)
	closeMu     sync.Mutex
	closedCount int
	closeWinCb  = syscall.NewCallback(enumCloseWindowProc)
)

func enumCloseWindowProc(hwnd uintptr, lparam uintptr) uintptr {
	vis, _, _ := procIsWindowVisible.Call(hwnd)
	if vis == 0 {
		return 1
	}
	n, _, _ := procGetWindowTextLengthW.Call(hwnd)
	if n == 0 || n > 256 {
		return 1
	}
	buf := make([]uint16, n+1)
	_, _, _ = procGetWindowTextW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), n+1)
	title := syscall.UTF16ToString(buf)
	if strings.Contains(title, "GitLab MR 任务监控") {
		_, _, _ = procPostMessageW.Call(hwnd, wmClose, 0, 0)
		closedCount++
	}
	return 1
}

// CloseStaleWindows 温和关闭桌面上所有标题为「GitLab MR 任务监控」的独立应用窗口（不影响普通浏览器标签）。
func (w *WindowManager) CloseStaleWindows() int {
	closeMu.Lock()
	defer closeMu.Unlock()
	closedCount = 0
	_, _, _ = procEnumWindows.Call(closeWinCb, 0)
	return closedCount
}

func enumFocusWindowProc(hwnd uintptr, lparam uintptr) uintptr {
	vis, _, _ := procIsWindowVisible.Call(hwnd)
	if vis == 0 {
		return 1
	}
	n, _, _ := procGetWindowTextLengthW.Call(hwnd)
	if n == 0 || n > 256 {
		return 1
	}
	buf := make([]uint16, n+1)
	_, _, _ = procGetWindowTextW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), n+1)
	title := syscall.UTF16ToString(buf)
	if strings.Contains(title, "GitLab MR 任务监控") {
		_, _, _ = procShowWindow.Call(hwnd, swRestore)
		_, _, _ = procShowWindow.Call(hwnd, swShow)
		_, _, _ = procSetForegroundWindow.Call(hwnd)
		focusFound = true
		return 0
	}
	return 1
}

func focusMonitorWindow() bool {
	focusMu.Lock()
	defer focusMu.Unlock()
	focusFound = false
	_, _, _ = procEnumWindows.Call(focusWinCb, 0)
	return focusFound
}

// OpenExternal 使用系统关联程序打开 URL、文件或目录。
func OpenExternal(target string) error {
	if strings.TrimSpace(target) == "" {
		return nil
	}
	cmd := exec.Command("cmd.exe", "/c", "start", "", target)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd.Start()
}

// OpenExplorerSelect 在资源管理器中打开并高亮选中文件。
func OpenExplorerSelect(filePath string) error {
	if strings.TrimSpace(filePath) == "" {
		return nil
	}
	cmd := exec.Command("explorer.exe", fmt.Sprintf(`/select,"%s"`, filePath))
	return cmd.Start()
}

// OpenDirectory 打开资源管理器目录。
func OpenDirectory(dir string) error {
	if strings.TrimSpace(dir) == "" {
		return nil
	}
	cmd := exec.Command("explorer.exe", dir)
	return cmd.Start()
}
