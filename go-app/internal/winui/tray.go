package winui

import (
	_ "embed"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

//go:embed assets/gitlab.ico
var embeddedIconBytes []byte

// EmbeddedIconBytes 返回内嵌的 gitlab.ico 原始字节（供 HTTP favicon 使用）。
func EmbeddedIconBytes() []byte {
	return embeddedIconBytes
}

var (
	shell32                 = windows.NewLazySystemDLL("shell32.dll")
	procShellNotifyIconW    = shell32.NewProc("Shell_NotifyIconW")
	procRegisterClassExW    = user32Win.NewProc("RegisterClassExW")
	procCreateWindowExW     = user32Win.NewProc("CreateWindowExW")
	procDefWindowProcW      = user32Win.NewProc("DefWindowProcW")
	procDestroyWindow       = user32Win.NewProc("DestroyWindow")
	procGetMessageW         = user32Win.NewProc("GetMessageW")
	procTranslateMessage    = user32Win.NewProc("TranslateMessage")
	procDispatchMessageW    = user32Win.NewProc("DispatchMessageW")
	procPostMessageW        = user32Win.NewProc("PostMessageW")
	procPostQuitMessage     = user32Win.NewProc("PostQuitMessage")
	procRegisterWindowMsgW  = user32Win.NewProc("RegisterWindowMessageW")
	procLoadImageW          = user32Win.NewProc("LoadImageW")
	procDrawIconEx          = user32Win.NewProc("DrawIconEx")
	procCreateIconIndirect  = user32Win.NewProc("CreateIconIndirect")
	procDestroyIcon         = user32Win.NewProc("DestroyIcon")
	procCreateDIBSection    = gdi32.NewProc("CreateDIBSection")
	procCreateCompatibleDC  = gdi32.NewProc("CreateCompatibleDC")
	procCreateBitmap        = gdi32.NewProc("CreateBitmap")
	procDeleteDC            = gdi32.NewProc("DeleteDC")
	procGetModuleHandleW    = kernel32.NewProc("GetModuleHandleW")
)

const (
	wmApp             = 0x8000
	wmTrayCallback    = wmApp + 1
	wmTrayInvoke      = wmApp + 2
	wmMeasureItem     = 0x002C
	wmDrawItem        = 0x002B
	wmDestroy         = 0x0002
	wmLButtonDblClk   = 0x0203
	wmRButtonUp       = 0x0205
	wmContextMenu     = 0x007B
	ninBalloonUserClk = 0x0405

	nimAdd        = 0x00000000
	nimModify     = 0x00000001
	nimDelete     = 0x00000002
	nimSetVersion = 0x00000004

	nifMessage = 0x00000001
	nifIcon    = 0x00000002
	nifTip     = 0x00000004
	nifInfo    = 0x00000010

	niifInfo    = 0x00000001
	niifWarning = 0x00000002
	niifError   = 0x00000003

	imageIcon      = 1
	lrLoadFromFile = 0x00000010
	diNormal       = 0x0003
)

type wndClassExW struct {
	cbSize        uint32
	style         uint32
	lpfnWndProc   uintptr
	cbClsExtra    int32
	cbWndExtra    int32
	hInstance     uintptr
	hIcon         uintptr
	hCursor       uintptr
	hbrBackground uintptr
	lpszMenuName  *uint16
	lpszClassName *uint16
	hIconSm       uintptr
}

type msgStruct struct {
	hwnd    uintptr
	message uint32
	wParam  uintptr
	lParam  uintptr
	time    uint32
	pt      point
}

type notifyIconDataW struct {
	cbSize           uint32
	hWnd             uintptr
	uID              uint32
	uFlags           uint32
	uCallbackMessage uint32
	hIcon            uintptr
	szTip            [128]uint16
	dwState          uint32
	dwStateMask      uint32
	szInfo           [256]uint16
	uTimeoutOrVer    uint32
	szInfoTitle      [64]uint16
	dwInfoFlags      uint32
	guidItem         windows.GUID
	hBalloonIcon     uintptr
}

type bitmapInfoHeader struct {
	biSize          uint32
	biWidth         int32
	biHeight        int32
	biPlanes        uint16
	biBitCount      uint16
	biCompression   uint32
	biSizeImage     uint32
	biXPelsPerMeter int32
	biYPelsPerMeter int32
	biClrUsed       uint32
	biClrImportant  uint32
}

type iconInfo struct {
	fIcon    int32
	xHotspot uint32
	yHotspot uint32
	hbmMask  uintptr
	hbmColor uintptr
}

// TrayState 表示托盘与右键菜单的动态状态。
type TrayState struct {
	StatusTag        string
	StatusText       string
	Tooltip          string
	AutoReviewPaused bool
	AutoStartChecked bool
}

// TrayCallbacks 定义托盘用户交互事件回调。
type TrayCallbacks struct {
	OnCommand      func(cmdID uint32)
	OnDoubleClick  func()
	OnBalloonClick func()
	GetState       func() TrayState
}

// TrayApp 管理纯 Win32 系统托盘消息循环与资源生命周期。
type TrayApp struct {
	cb           TrayCallbacks
	hwnd         uintptr
	menu         *ModernMenuRenderer
	icons        map[string]uintptr
	baseIcon     uintptr
	taskbarMsg   uint32
	mu           sync.Mutex
	pendingTasks []func()
	ready        chan struct{}
	currentState TrayState
}

var (
	globalTrayMu sync.Mutex
	globalTray   *TrayApp
)

// NewTrayApp 创建托盘控制器。
func NewTrayApp(cb TrayCallbacks) *TrayApp {
	return &TrayApp{
		cb:    cb,
		icons: make(map[string]uintptr),
		ready: make(chan struct{}),
		currentState: TrayState{
			StatusTag:  "加载",
			StatusText: "正在读取监控状态...",
			Tooltip:    "GitLab MR 任务监控",
		},
	}
}

// Run 阻塞运行 Win32 托盘消息循环（需在主协程调用）。
func (t *TrayApp) Run() error {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()

	globalTrayMu.Lock()
	globalTray = t
	globalTrayMu.Unlock()

	hInst, _, _ := procGetModuleHandleW.Call(0)
	className, _ := syscall.UTF16PtrFromString("GitLabMRMonitorTrayClass")
	tbName, _ := syscall.UTF16PtrFromString("TaskbarCreated")
	tbMsg, _, _ := procRegisterWindowMsgW.Call(uintptr(unsafe.Pointer(tbName)))
	t.taskbarMsg = uint32(tbMsg)

	wc := wndClassExW{
		cbSize:        uint32(unsafe.Sizeof(wndClassExW{})),
		lpfnWndProc:   syscall.NewCallback(trayWndProc),
		hInstance:     hInst,
		lpszClassName: className,
	}
	_, _, _ = procRegisterClassExW.Call(uintptr(unsafe.Pointer(&wc)))

	hwnd, _, err := procCreateWindowExW.Call(
		0,
		uintptr(unsafe.Pointer(className)),
		uintptr(unsafe.Pointer(className)),
		0, 0, 0, 0, 0, 0, 0, hInst, 0,
	)
	if hwnd == 0 {
		return err
	}
	t.hwnd = hwnd
	t.menu = newModernMenuRenderer()
	t.initIcons()
	t.addTrayIcon()
	close(t.ready)

	var m msgStruct
	for {
		ret, _, _ := procGetMessageW.Call(uintptr(unsafe.Pointer(&m)), 0, 0, 0)
		if int32(ret) <= 0 {
			break
		}
		_, _, _ = procTranslateMessage.Call(uintptr(unsafe.Pointer(&m)))
		_, _, _ = procDispatchMessageW.Call(uintptr(unsafe.Pointer(&m)))
	}

	t.deleteTrayIcon()
	t.cleanupIcons()
	if t.menu != nil {
		t.menu.dispose()
	}
	return nil
}

// WaitReady 等待托盘窗口初始化完成。
func (t *TrayApp) WaitReady() {
	<-t.ready
}

func (t *TrayApp) postUI(fn func()) {
	t.mu.Lock()
	t.pendingTasks = append(t.pendingTasks, fn)
	hwnd := t.hwnd
	t.mu.Unlock()
	if hwnd != 0 {
		_, _, _ = procPostMessageW.Call(hwnd, wmTrayInvoke, 0, 0)
	}
}

// UpdateState 线程安全更新托盘图标、悬浮文案与状态摘要。
func (t *TrayApp) UpdateState(st TrayState) {
	t.postUI(func() {
		t.currentState = st
		nid := notifyIconDataW{
			cbSize: uint32(unsafe.Sizeof(notifyIconDataW{})),
			hWnd:   t.hwnd,
			uID:    1,
			uFlags: nifIcon | nifTip,
			hIcon:  t.iconForStatus(st.StatusTag),
		}
		copyUTF16(nid.szTip[:], st.Tooltip)
		_, _, _ = procShellNotifyIconW.Call(nimModify, uintptr(unsafe.Pointer(&nid)))
	})
}

// ShowBalloon 线程安全弹出系统托盘气泡通知。
func (t *TrayApp) ShowBalloon(title, body string, level string) {
	t.postUI(func() {
		var flags uint32 = niifInfo
		switch level {
		case "warning":
			flags = niifWarning
		case "error":
			flags = niifError
		}
		nid := notifyIconDataW{
			cbSize:      uint32(unsafe.Sizeof(notifyIconDataW{})),
			hWnd:        t.hwnd,
			uID:         1,
			uFlags:      nifInfo,
			dwInfoFlags: flags,
		}
		copyUTF16(nid.szInfoTitle[:], title)
		copyUTF16(nid.szInfo[:], body)
		_, _, _ = procShellNotifyIconW.Call(nimModify, uintptr(unsafe.Pointer(&nid)))
	})
}

// Quit 退出消息循环并关闭托盘。
func (t *TrayApp) Quit() {
	t.postUI(func() {
		if t.hwnd != 0 {
			_, _, _ = procDestroyWindow.Call(t.hwnd)
		}
	})
}

func (t *TrayApp) initIcons() {
	icoFile := filepath.Join(os.TempDir(), "gitlab-mr-monitor-embedded.ico")
	_ = os.WriteFile(icoFile, embeddedIconBytes, 0o644)
	defer os.Remove(icoFile)
	p, _ := syscall.UTF16PtrFromString(icoFile)
	base, _, _ := procLoadImageW.Call(0, uintptr(unsafe.Pointer(p)), imageIcon, 32, 32, lrLoadFromFile)
	t.baseIcon = base
	if base == 0 {
		return
	}
	t.icons["正常"] = createBadgedIcon(base, 22, 163, 74)
	t.icons["注意"] = createBadgedIcon(base, 234, 150, 0)
	t.icons["异常"] = createBadgedIcon(base, 220, 38, 38)
}

func (t *TrayApp) cleanupIcons() {
	for _, h := range t.icons {
		if h != 0 {
			_, _, _ = procDestroyIcon.Call(h)
		}
	}
	if t.baseIcon != 0 {
		_, _, _ = procDestroyIcon.Call(t.baseIcon)
		t.baseIcon = 0
	}
}

func (t *TrayApp) iconForStatus(tag string) uintptr {
	if h, ok := t.icons[tag]; ok && h != 0 {
		return h
	}
	return t.baseIcon
}

func (t *TrayApp) addTrayIcon() {
	nid := notifyIconDataW{
		cbSize:           uint32(unsafe.Sizeof(notifyIconDataW{})),
		hWnd:             t.hwnd,
		uID:              1,
		uFlags:           nifMessage | nifIcon | nifTip,
		uCallbackMessage: wmTrayCallback,
		hIcon:            t.iconForStatus(t.currentState.StatusTag),
	}
	copyUTF16(nid.szTip[:], t.currentState.Tooltip)
	_, _, _ = procShellNotifyIconW.Call(nimAdd, uintptr(unsafe.Pointer(&nid)))
}

func (t *TrayApp) deleteTrayIcon() {
	nid := notifyIconDataW{
		cbSize: uint32(unsafe.Sizeof(notifyIconDataW{})),
		hWnd:   t.hwnd,
		uID:    1,
	}
	_, _, _ = procShellNotifyIconW.Call(nimDelete, uintptr(unsafe.Pointer(&nid)))
}

// createBadgedIcon 在 32x32 原图标右下角叠加抗锯齿白边语义状态圆点，生成透明 HICON。
func createBadgedIcon(baseIcon uintptr, cr, cg, cb byte) uintptr {
	const size = 32
	bmi := bitmapInfoHeader{
		biSize:     uint32(unsafe.Sizeof(bitmapInfoHeader{})),
		biWidth:    size,
		biHeight:   -size, // 自顶向下 DIB
		biPlanes:   1,
		biBitCount: 32,
	}
	var bits unsafe.Pointer
	hdcScreen, _, _ := procGetDC.Call(0)
	defer procReleaseDC.Call(0, hdcScreen)
	hdcMem, _, _ := procCreateCompatibleDC.Call(hdcScreen)
	defer procDeleteDC.Call(hdcMem)

	hColor, _, _ := procCreateDIBSection.Call(hdcMem, uintptr(unsafe.Pointer(&bmi)), 0, uintptr(unsafe.Pointer(&bits)), 0, 0)
	if hColor == 0 || bits == nil {
		return 0
	}
	defer procDeleteObject.Call(hColor)

	oldBmp, _, _ := procSelectObject.Call(hdcMem, hColor)
	// 先清空为全透明
	pixels := unsafe.Slice((*byte)(bits), size*size*4)
	clear(pixels)
	_, _, _ = procDrawIconEx.Call(hdcMem, 0, 0, baseIcon, size, size, 0, 0, diNormal)
	_, _, _ = procSelectObject.Call(hdcMem, oldBmp)

	// 右下角绘制抗锯齿带白边状态圆点（中心 23.5, 23.5，白环半径 7.5，色心半径 5.5）
	cx, cy := 23.5, 23.5
	for y := 14; y < size; y++ {
		for x := 14; x < size; x++ {
			dx := float64(x) + 0.5 - cx
			dy := float64(y) + 0.5 - cy
			d := math.Hypot(dx, dy)
			if d > 8.2 {
				continue
			}
			idx := (y*size + x) * 4
			if d <= 5.2 {
				// 纯语义色心
				pixels[idx+0] = cb
				pixels[idx+1] = cg
				pixels[idx+2] = cr
				pixels[idx+3] = 255
			} else if d <= 6.2 {
				// 语义色到白环的平滑抗锯齿过渡
				t := (d - 5.2)
				pixels[idx+0] = byte(float64(cb)*(1-t) + 255*t)
				pixels[idx+1] = byte(float64(cg)*(1-t) + 255*t)
				pixels[idx+2] = byte(float64(cr)*(1-t) + 255*t)
				pixels[idx+3] = 255
			} else if d <= 7.2 {
				// 白色外描边
				pixels[idx+0] = 255
				pixels[idx+1] = 255
				pixels[idx+2] = 255
				pixels[idx+3] = 255
			} else {
				// 外边缘柔化混合
				a := 1.0 - (d - 7.2)
				if a < 0 {
					a = 0
				}
				pixels[idx+0] = byte(float64(pixels[idx+0])*(1-a) + 255*a)
				pixels[idx+1] = byte(float64(pixels[idx+1])*(1-a) + 255*a)
				pixels[idx+2] = byte(float64(pixels[idx+2])*(1-a) + 255*a)
				newA := float64(pixels[idx+3])*(1-a) + 255*a
				if newA > 255 {
					newA = 255
				}
				pixels[idx+3] = byte(newA)
			}
		}
	}

	maskBits := make([]byte, size*4)
	hMask, _, _ := procCreateBitmap.Call(size, size, 1, 1, uintptr(unsafe.Pointer(&maskBits[0])))
	defer procDeleteObject.Call(hMask)

	ii := iconInfo{
		fIcon:    1,
		hbmMask:  hMask,
		hbmColor: hColor,
	}
	hIcon, _, _ := procCreateIconIndirect.Call(uintptr(unsafe.Pointer(&ii)))
	return hIcon
}

func copyUTF16(dst []uint16, src string) {
	u16, err := syscall.UTF16FromString(src)
	if err != nil {
		return
	}
	n := len(u16)
	if n > len(dst) {
		n = len(dst)
		u16[n-1] = 0
	}
	copy(dst, u16[:n])
}

func trayWndProc(hwnd uintptr, msg uint32, wParam, lParam uintptr) uintptr {
	globalTrayMu.Lock()
	t := globalTray
	globalTrayMu.Unlock()
	if t == nil {
		ret, _, _ := procDefWindowProcW.Call(hwnd, uintptr(msg), wParam, lParam)
		return ret
	}

	if t.taskbarMsg != 0 && msg == t.taskbarMsg {
		// Explorer 重启时自动恢复托盘图标
		t.addTrayIcon()
		return 0
	}

	switch msg {
	case wmTrayInvoke:
		t.mu.Lock()
		tasks := t.pendingTasks
		t.pendingTasks = nil
		t.mu.Unlock()
		for _, fn := range tasks {
			fn()
		}
		return 0

	case wmMeasureItem:
		if t.menu != nil {
			t.menu.handleMeasureItem(lParam)
			return 1
		}

	case wmDrawItem:
		if t.menu != nil {
			t.menu.handleDrawItem(lParam)
			return 1
		}

	case wmTrayCallback:
		ev := uint32(lParam & 0xFFFF)
		switch ev {
		case wmLButtonDblClk:
			if t.cb.OnDoubleClick != nil {
				go t.cb.OnDoubleClick()
			}
		case wmRButtonUp, wmContextMenu:
			st := t.currentState
			if t.cb.GetState != nil {
				st = t.cb.GetState()
			}
			cmd := t.menu.ShowTrayMenu(hwnd, st.StatusTag, st.StatusText, st.AutoReviewPaused, st.AutoStartChecked)
			if cmd != 0 && t.cb.OnCommand != nil {
				go t.cb.OnCommand(cmd)
			}
		case ninBalloonUserClk:
			if t.cb.OnBalloonClick != nil {
				go t.cb.OnBalloonClick()
			}
		}
		return 0

	case wmDestroy:
		_, _, _ = procPostQuitMessage.Call(0)
		return 0
	}

	ret, _, _ := procDefWindowProcW.Call(hwnd, uintptr(msg), wParam, lParam)
	return ret
}
