package winui

import (
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	gdi32                    = windows.NewLazySystemDLL("gdi32.dll")
	procCreateFontW          = gdi32.NewProc("CreateFontW")
	procSelectObject         = gdi32.NewProc("SelectObject")
	procDeleteObject         = gdi32.NewProc("DeleteObject")
	procCreateSolidBrush     = gdi32.NewProc("CreateSolidBrush")
	procCreatePen            = gdi32.NewProc("CreatePen")
	procSetBkMode            = gdi32.NewProc("SetBkMode")
	procSetTextColor         = gdi32.NewProc("SetTextColor")
	procRoundRect            = gdi32.NewProc("RoundRect")
	procEllipse              = gdi32.NewProc("Ellipse")
	procMoveToEx             = gdi32.NewProc("MoveToEx")
	procLineTo               = gdi32.NewProc("LineTo")
	procGetTextExtentPoint32 = gdi32.NewProc("GetTextExtentPoint32W")
	procGetDeviceCaps        = gdi32.NewProc("GetDeviceCaps")

	procGetDC            = user32Win.NewProc("GetDC")
	procReleaseDC        = user32Win.NewProc("ReleaseDC")
	procFillRect         = user32Win.NewProc("FillRect")
	procDrawTextW        = user32Win.NewProc("DrawTextW")
	procCreatePopupMenu  = user32Win.NewProc("CreatePopupMenu")
	procDestroyMenu      = user32Win.NewProc("DestroyMenu")
	procInsertMenuItemW  = user32Win.NewProc("InsertMenuItemW")
	procTrackPopupMenuEx = user32Win.NewProc("TrackPopupMenuEx")
	procGetCursorPos     = user32Win.NewProc("GetCursorPos")
	procSetMenuInfo      = user32Win.NewProc("SetMenuInfo")
	procExcludeClipRect  = gdi32.NewProc("ExcludeClipRect")
)

const (
	miimState   = 0x00000001
	miimID      = 0x00000002
	miimSubMenu = 0x00000004
	miimFType   = 0x00000100
	miimData    = 0x00000020

	mftOwnerDraw = 0x00000100
	mftSeparator = 0x00000800
	mfsDisabled  = 0x00000003

	mimBackground = 0x00000002

	odsSelected = 0x0001
	odsDisabled = 0x0004

	tpmLeftAlign    = 0x0000
	tpmRightButton  = 0x0002
	tpmReturnCmd    = 0x0100
	tpmBottomAlign  = 0x0020
	transparentMode = 1

	dtLeft       = 0x00000000
	dtVCenter    = 0x00000004
	dtSingleLine = 0x00000020
	dtNoPrefix   = 0x00000800

	psSolid      = 0
	psNull       = 5
	logPixelSY   = 90
	fwNormal     = 400
	fwSemiBold   = 600
	fwBold       = 700
	clearTypeQ   = 5
)

// 菜单命令 ID 常量表。
const (
	CmdOpenOverview      = 1001
	CmdOpenAutoReview    = 1002
	CmdOpenHistory       = 1003
	CmdRefreshNow        = 1004
	CmdRunAllNotify      = 1010
	CmdRunTask0          = 1011
	CmdRunTask1          = 1012
	CmdRunTask2          = 1013
	CmdRunTask3          = 1014
	CmdOpenSchedulePlan  = 1020
	CmdToggleAutoReview  = 1021
	CmdOpenDirNotify     = 1030
	CmdOpenDirReminder   = 1031
	CmdOpenDirReviewRem  = 1032
	CmdOpenDirAutoReview = 1033
	CmdOpenTaskScheduler = 1034
	CmdToggleAutoStart   = 1040
	CmdExit              = 1099
)

type menuItemKind int

const (
	kindNormal menuItemKind = iota
	kindStatus
	kindSeparator
	kindCheck
	kindDanger
)

type ownerDrawItem struct {
	id         uint32
	text       string
	kind       menuItemKind
	bold       bool
	checked    bool
	hasSubMenu bool
	hasSlot    bool
	statusTag  string // 正常 / 注意 / 异常 / 加载
}

type menuItemInfo struct {
	cbSize        uint32
	fMask         uint32
	fType         uint32
	fState        uint32
	wID           uint32
	hSubMenu      uintptr
	hbmpChecked   uintptr
	hbmpUnchecked uintptr
	dwItemData    uintptr
	dwTypeData    *uint16
	cch           uint32
	hbmpItem      uintptr
}

type menuInfo struct {
	cbSize          uint32
	fMask           uint32
	dwStyle         uint32
	cyMax           uint32
	hbrBack         uintptr
	dwContextHelpID uint32
	dwMenuData      uintptr
}

type measureItemStruct struct {
	ctlType    uint32
	ctlID      uint32
	itemID     uint32
	itemWidth  uint32
	itemHeight uint32
	itemData   uintptr
}

type rect struct {
	left, top, right, bottom int32
}

type drawItemStruct struct {
	ctlType    uint32
	ctlID      uint32
	itemID     uint32
	itemAction uint32
	itemState  uint32
	hwndItem   uintptr
	hDC        uintptr
	rcItem     rect
	itemData   uintptr
}

type point struct {
	x, y int32
}

type sizeStruct struct {
	cx, cy int32
}

func rgb(r, g, b byte) uintptr {
	return uintptr(r) | uintptr(g)<<8 | uintptr(b)<<16
}

// ModernMenuRenderer 负责纯 Win32 OwnerDraw 现代纯白圆角右键菜单的创建、测量与绘制。
type ModernMenuRenderer struct {
	fontRegular uintptr
	fontBold    uintptr
	whiteBrush  uintptr
	scale       float64
	items       map[uintptr]*ownerDrawItem
}

func newModernMenuRenderer() *ModernMenuRenderer {
	scale := 1.0
	if hdc, _, _ := procGetDC.Call(0); hdc != 0 {
		dpi, _, _ := procGetDeviceCaps.Call(hdc, logPixelSY)
		_, _, _ = procReleaseDC.Call(0, hdc)
		if dpi > 0 {
			scale = float64(dpi) / 96.0
		}
	}
	fontHeight := -int32(13.5 * scale)
	face, _ := syscall.UTF16PtrFromString("Microsoft YaHei UI")
	createF := func(weight int32) uintptr {
		h, _, _ := procCreateFontW.Call(
			uintptr(fontHeight), 0, 0, 0,
			uintptr(weight), 0, 0, 0,
			1, 0, 0, clearTypeQ, 0,
			uintptr(unsafe.Pointer(face)),
		)
		return h
	}
	wb, _, _ := procCreateSolidBrush.Call(rgb(255, 255, 255))
	return &ModernMenuRenderer{
		fontRegular: createF(fwNormal),
		fontBold:    createF(fwBold),
		whiteBrush:  wb,
		scale:       scale,
		items:       make(map[uintptr]*ownerDrawItem),
	}
}

func (r *ModernMenuRenderer) dispose() {
	if r.fontRegular != 0 {
		_, _, _ = procDeleteObject.Call(r.fontRegular)
		r.fontRegular = 0
	}
	if r.fontBold != 0 {
		_, _, _ = procDeleteObject.Call(r.fontBold)
		r.fontBold = 0
	}
	if r.whiteBrush != 0 {
		_, _, _ = procDeleteObject.Call(r.whiteBrush)
		r.whiteBrush = 0
	}
}

func (r *ModernMenuRenderer) s(px int) int32 {
	v := int32(float64(px)*r.scale + 0.5)
	if v < 1 && px > 0 {
		return 1
	}
	return v
}

func (r *ModernMenuRenderer) applyWhiteBackground(hMenu uintptr) {
	mi := menuInfo{
		cbSize:  uint32(unsafe.Sizeof(menuInfo{})),
		fMask:   mimBackground,
		hbrBack: r.whiteBrush,
	}
	_, _, _ = procSetMenuInfo.Call(hMenu, uintptr(unsafe.Pointer(&mi)))
}

func (r *ModernMenuRenderer) addItem(hMenu uintptr, pos uint32, item *ownerDrawItem, subMenu uintptr) {
	key := uintptr(len(r.items) + 1)
	r.items[key] = item
	mii := menuItemInfo{
		cbSize:     uint32(unsafe.Sizeof(menuItemInfo{})),
		fMask:      miimFType | miimID | miimData | miimState,
		fType:      mftOwnerDraw,
		wID:        item.id,
		dwItemData: key,
	}
	if subMenu != 0 {
		mii.fMask |= miimSubMenu
		mii.hSubMenu = subMenu
		item.hasSubMenu = true
	}
	_, _, _ = procInsertMenuItemW.Call(hMenu, uintptr(pos), 1, uintptr(unsafe.Pointer(&mii)))
}

// ShowTrayMenu 构建并弹出新版现代托盘右键菜单，返回用户选择的命令 ID（0 表示取消）。
func (r *ModernMenuRenderer) ShowTrayMenu(hwnd uintptr, statusTag, statusText string, autoReviewPaused, autoStartChecked bool) uint32 {
	clear(r.items)

	root, _, _ := procCreatePopupMenu.Call()
	if root == 0 {
		return 0
	}
	defer procDestroyMenu.Call(root)
	r.applyWhiteBackground(root)

	subRun, _, _ := procCreatePopupMenu.Call()
	r.applyWhiteBackground(subRun)
	r.addItem(subRun, 0, &ownerDrawItem{id: CmdRunAllNotify, text: "全部通知类任务", bold: true}, 0)
	r.addItem(subRun, 1, &ownerDrawItem{kind: kindSeparator}, 0)
	r.addItem(subRun, 2, &ownerDrawItem{id: CmdRunTask0, text: "合并提测通知"}, 0)
	r.addItem(subRun, 3, &ownerDrawItem{id: CmdRunTask1, text: "审核通过合并提醒"}, 0)
	r.addItem(subRun, 4, &ownerDrawItem{id: CmdRunTask2, text: "待审核 MR 催审"}, 0)
	r.addItem(subRun, 5, &ownerDrawItem{id: CmdRunTask3, text: "MR 自动代码审查"}, 0)

	subTools, _, _ := procCreatePopupMenu.Call()
	r.applyWhiteBackground(subTools)
	r.addItem(subTools, 0, &ownerDrawItem{id: CmdOpenDirNotify, text: "合并通知运行目录"}, 0)
	r.addItem(subTools, 1, &ownerDrawItem{id: CmdOpenDirReminder, text: "合并提醒运行目录"}, 0)
	r.addItem(subTools, 2, &ownerDrawItem{id: CmdOpenDirReviewRem, text: "催审任务运行目录"}, 0)
	r.addItem(subTools, 3, &ownerDrawItem{id: CmdOpenDirAutoReview, text: "自动审查运行目录"}, 0)
	r.addItem(subTools, 4, &ownerDrawItem{kind: kindSeparator}, 0)
	r.addItem(subTools, 5, &ownerDrawItem{id: CmdOpenTaskScheduler, text: "Windows 任务计划程序"}, 0)

	toggleAutoText := "暂停自动审查巡检"
	if autoReviewPaused {
		toggleAutoText = "恢复自动审查巡检"
	}

	var pos uint32
	add := func(it *ownerDrawItem, sub uintptr) {
		it.hasSlot = true
		r.addItem(root, pos, it, sub)
		pos++
	}
	add(&ownerDrawItem{id: CmdOpenOverview, text: statusText, kind: kindStatus, bold: true, statusTag: statusTag}, 0)
	add(&ownerDrawItem{kind: kindSeparator}, 0)
	add(&ownerDrawItem{id: CmdOpenOverview, text: "打开主控台", bold: true}, 0)
	add(&ownerDrawItem{id: CmdOpenAutoReview, text: "自动审查控制台"}, 0)
	add(&ownerDrawItem{id: CmdOpenHistory, text: "历史审核报告 (30天)"}, 0)
	add(&ownerDrawItem{id: CmdRefreshNow, text: "立即刷新"}, 0)
	add(&ownerDrawItem{kind: kindSeparator}, 0)
	add(&ownerDrawItem{id: 0, text: "立即执行一次"}, subRun)
	add(&ownerDrawItem{id: CmdOpenSchedulePlan, text: "设置执行计划..."}, 0)
	add(&ownerDrawItem{id: CmdToggleAutoReview, text: toggleAutoText}, 0)
	add(&ownerDrawItem{id: 0, text: "快捷目录与工具"}, subTools)
	add(&ownerDrawItem{kind: kindSeparator}, 0)
	add(&ownerDrawItem{id: CmdToggleAutoStart, text: "开机自动启动", kind: kindCheck, checked: autoStartChecked}, 0)
	add(&ownerDrawItem{id: CmdExit, text: "退出监控", kind: kindDanger}, 0)

	var pt point
	_, _, _ = procGetCursorPos.Call(uintptr(unsafe.Pointer(&pt)))
	_, _, _ = procSetForegroundWindow.Call(hwnd)
	cmd, _, _ := procTrackPopupMenuEx.Call(
		root,
		tpmLeftAlign|tpmBottomAlign|tpmRightButton|tpmReturnCmd,
		uintptr(pt.x), uintptr(pt.y),
		hwnd, 0,
	)
	return uint32(cmd)
}

func lparamToPointer(p uintptr) unsafe.Pointer {
	return *(*unsafe.Pointer)(unsafe.Pointer(&p))
}

func (r *ModernMenuRenderer) handleMeasureItem(lparam uintptr) {
	mis := (*measureItemStruct)(lparamToPointer(lparam))
	item, ok := r.items[mis.itemData]
	if !ok {
		return
	}
	if item.kind == kindSeparator {
		mis.itemHeight = uint32(r.s(9))
		mis.itemWidth = uint32(r.s(150))
		return
	}

	hdc, _, _ := procGetDC.Call(0)
	var sz sizeStruct
	if hdc != 0 {
		font := r.fontRegular
		if item.bold {
			font = r.fontBold
		}
		oldFont, _, _ := procSelectObject.Call(hdc, font)
		u16, _ := syscall.UTF16FromString(item.text)
		textLen := len(u16) - 1
		if textLen > 0 {
			_, _, _ = procGetTextExtentPoint32.Call(hdc, uintptr(unsafe.Pointer(&u16[0])), uintptr(textLen), uintptr(unsafe.Pointer(&sz)))
		}
		_, _, _ = procSelectObject.Call(hdc, oldFont)
		_, _, _ = procReleaseDC.Call(0, hdc)
	}

	leftPad := r.s(14)
	if item.hasSlot {
		leftPad = r.s(34)
	}
	rightPad := r.s(26)
	if item.hasSubMenu {
		rightPad = r.s(34)
	}
	w := leftPad + sz.cx + rightPad
	minW := r.s(188)
	if item.hasSlot {
		minW = r.s(216)
	}
	if w < minW {
		w = minW
	}
	mis.itemWidth = uint32(w)
	if item.kind == kindStatus {
		mis.itemHeight = uint32(r.s(36))
	} else {
		mis.itemHeight = uint32(r.s(32))
	}
}

func (r *ModernMenuRenderer) handleDrawItem(lparam uintptr) {
	dis := (*drawItemStruct)(lparamToPointer(lparam))
	item, ok := r.items[dis.itemData]
	if !ok {
		return
	}
	hdc := dis.hDC
	rc := dis.rcItem

	// 纯白底填充，消除老旧 Win32 灰背景。
	_, _, _ = procFillRect.Call(hdc, uintptr(unsafe.Pointer(&rc)), r.whiteBrush)

	if item.kind == kindSeparator {
		y := (rc.top + rc.bottom) / 2
		pen, _, _ := procCreatePen.Call(psSolid, 1, rgb(226, 232, 240))
		oldPen, _, _ := procSelectObject.Call(hdc, pen)
		_, _, _ = procMoveToEx.Call(hdc, uintptr(rc.left+r.s(10)), uintptr(y), 0)
		_, _, _ = procLineTo.Call(hdc, uintptr(rc.right-r.s(10)), uintptr(y))
		_, _, _ = procSelectObject.Call(hdc, oldPen)
		_, _, _ = procDeleteObject.Call(pen)
		return
	}

	selected := (dis.itemState & odsSelected) != 0
	disabled := (dis.itemState & odsDisabled) != 0

	drawRoundPill := func(left, top, right, bottom int32, radius int32, fillColor uintptr) {
		brush, _, _ := procCreateSolidBrush.Call(fillColor)
		pen, _, _ := procCreatePen.Call(psNull, 0, 0)
		oldBrush, _, _ := procSelectObject.Call(hdc, brush)
		oldPen, _, _ := procSelectObject.Call(hdc, pen)
		_, _, _ = procRoundRect.Call(hdc, uintptr(left), uintptr(top), uintptr(right), uintptr(bottom), uintptr(radius*2), uintptr(radius*2))
		_, _, _ = procSelectObject.Call(hdc, oldBrush)
		_, _, _ = procSelectObject.Call(hdc, oldPen)
		_, _, _ = procDeleteObject.Call(brush)
		_, _, _ = procDeleteObject.Call(pen)
	}

	var textColor uintptr = rgb(30, 41, 59)

	if item.kind == kindStatus {
		bgColor := rgb(241, 245, 249)
		dotColor := rgb(100, 116, 139)
		textColor = rgb(71, 85, 105)
		switch item.statusTag {
		case "正常":
			if selected {
				bgColor = rgb(220, 252, 231)
			} else {
				bgColor = rgb(240, 253, 244)
			}
			dotColor = rgb(22, 163, 74)
			textColor = rgb(21, 128, 61)
		case "注意":
			if selected {
				bgColor = rgb(254, 243, 199)
			} else {
				bgColor = rgb(255, 251, 235)
			}
			dotColor = rgb(217, 119, 6)
			textColor = rgb(180, 83, 9)
		case "异常":
			if selected {
				bgColor = rgb(254, 226, 226)
			} else {
				bgColor = rgb(254, 242, 242)
			}
			dotColor = rgb(220, 38, 38)
			textColor = rgb(185, 28, 28)
		}
		drawRoundPill(rc.left+r.s(5), rc.top+r.s(2), rc.right-r.s(5), rc.bottom-r.s(2), r.s(6), bgColor)

		// 左侧语义状态实心圆点（与下方勾选框中心对齐）
		dotSize := r.s(8)
		cx := rc.left + r.s(18)
		cy := (rc.top + rc.bottom) / 2
		dotBrush, _, _ := procCreateSolidBrush.Call(dotColor)
		dotPen, _, _ := procCreatePen.Call(psNull, 0, 0)
		oldB, _, _ := procSelectObject.Call(hdc, dotBrush)
		oldP, _, _ := procSelectObject.Call(hdc, dotPen)
		_, _, _ = procEllipse.Call(hdc, uintptr(cx-dotSize/2), uintptr(cy-dotSize/2), uintptr(cx+dotSize/2), uintptr(cy+dotSize/2))
		_, _, _ = procSelectObject.Call(hdc, oldB)
		_, _, _ = procSelectObject.Call(hdc, oldP)
		_, _, _ = procDeleteObject.Call(dotBrush)
		_, _, _ = procDeleteObject.Call(dotPen)
	} else {
		if selected && !disabled {
			fill := rgb(239, 246, 255)
			if item.kind == kindDanger {
				fill = rgb(254, 242, 242)
			}
			drawRoundPill(rc.left+r.s(5), rc.top+r.s(2), rc.right-r.s(5), rc.bottom-r.s(2), r.s(5), fill)
		}
		if disabled {
			textColor = rgb(148, 163, 184)
		} else if item.kind == kindDanger {
			textColor = rgb(185, 28, 28)
		} else if selected {
			textColor = rgb(29, 78, 216)
		}
	}

	// 现代蓝色圆角勾选框
	if item.kind == kindCheck {
		boxSize := r.s(15)
		cx := rc.left + r.s(18)
		cy := (rc.top + rc.bottom) / 2
		bx := cx - boxSize/2
		by := cy - boxSize/2
		if item.checked {
			drawRoundPill(bx, by, bx+boxSize, by+boxSize, r.s(4), rgb(37, 99, 235))
			pen, _, _ := procCreatePen.Call(psSolid, uintptr(r.s(2)), rgb(255, 255, 255))
			oldP, _, _ := procSelectObject.Call(hdc, pen)
			_, _, _ = procMoveToEx.Call(hdc, uintptr(bx+r.s(3)), uintptr(by+r.s(8)), 0)
			_, _, _ = procLineTo.Call(hdc, uintptr(bx+r.s(6)), uintptr(by+r.s(11)), 0)
			_, _, _ = procLineTo.Call(hdc, uintptr(bx+r.s(12)), uintptr(by+r.s(4)), 0)
			_, _, _ = procSelectObject.Call(hdc, oldP)
			_, _, _ = procDeleteObject.Call(pen)
		} else {
			// 未勾选时画极简浅灰圆角空框
			brush, _, _ := procCreateSolidBrush.Call(rgb(255, 255, 255))
			pen, _, _ := procCreatePen.Call(psSolid, 1, rgb(203, 213, 225))
			oldB, _, _ := procSelectObject.Call(hdc, brush)
			oldP, _, _ := procSelectObject.Call(hdc, pen)
			_, _, _ = procRoundRect.Call(hdc, uintptr(bx), uintptr(by), uintptr(bx+boxSize), uintptr(by+boxSize), uintptr(r.s(6)), uintptr(r.s(6)))
			_, _, _ = procSelectObject.Call(hdc, oldB)
			_, _, _ = procSelectObject.Call(hdc, oldP)
			_, _, _ = procDeleteObject.Call(brush)
			_, _, _ = procDeleteObject.Call(pen)
		}
	}

	// 绘制文本
	_, _, _ = procSetBkMode.Call(hdc, transparentMode)
	_, _, _ = procSetTextColor.Call(hdc, textColor)
	font := r.fontRegular
	if item.bold {
		font = r.fontBold
	}
	oldFont, _, _ := procSelectObject.Call(hdc, font)
	textRect := rc
	if item.hasSlot {
		textRect.left += r.s(34)
	} else {
		textRect.left += r.s(14)
	}
	textRect.right -= r.s(14)
	u16, _ := syscall.UTF16FromString(item.text)
	_, _, _ = procDrawTextW.Call(hdc, uintptr(unsafe.Pointer(&u16[0])), uintptr(len(u16)-1), uintptr(unsafe.Pointer(&textRect)), dtLeft|dtVCenter|dtSingleLine|dtNoPrefix)
	_, _, _ = procSelectObject.Call(hdc, oldFont)

	// 屏蔽 Win32 系统默认黑色三角子菜单箭头，自绘柔和矢量折线箭头
	if item.hasSubMenu {
		arrowColor := rgb(148, 163, 184)
		if selected {
			arrowColor = rgb(37, 99, 235)
		}
		ax := rc.right - r.s(15)
		ay := (rc.top + rc.bottom) / 2
		pen, _, _ := procCreatePen.Call(psSolid, uintptr(r.s(2)), arrowColor)
		oldP, _, _ := procSelectObject.Call(hdc, pen)
		_, _, _ = procMoveToEx.Call(hdc, uintptr(ax-r.s(2)), uintptr(ay-r.s(4)), 0)
		_, _, _ = procLineTo.Call(hdc, uintptr(ax+r.s(2)), uintptr(ay))
		_, _, _ = procLineTo.Call(hdc, uintptr(ax-r.s(2)), uintptr(ay+r.s(4)))
		_, _, _ = procSelectObject.Call(hdc, oldP)
		_, _, _ = procDeleteObject.Call(pen)
		// 阻止系统在右侧覆盖绘制默认黑色三角
		_, _, _ = procExcludeClipRect.Call(hdc, uintptr(rc.right-r.s(24)), uintptr(rc.top), uintptr(rc.right), uintptr(rc.bottom))
	}
}
