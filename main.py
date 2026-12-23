"""音频均衡器 · 核心进程。

职责：音频引擎、自动静音、设备守护、托盘。**不创建任何窗口，也不 import tkinter**。
界面在独立进程（--ui）里按需启动；关掉界面核心继续跑，开机自启只跑核心。

一个托盘图标、一个常驻进程。
"""
import ctypes
import os
import subprocess
import sys
import threading
import time
import traceback

import ipc
import autostart
import handshake
import muter as muter_mod          # 先 import：pycaw(comtypes) 必须先于 soundcard
import session
import theme
from config import Config, app_dir, config_dir
from device_guard import DeviceGuard
from engine import Engine
from muter import Muter, ensure_com
from presets import VERSION

# 日志跟状态文件一样跟着配置目录走：程序装进 Program Files 之后
# exe 旁边写不进去，日志会静默丢失 —— 出问题时恰恰最需要它。
LOG_PATH = os.path.join(config_dir(), "音频均衡器.log")
LOG_MAX = 1024 * 1024      # 超过 1MB 就轮转成 .log.1（常驻几天能涨到几 MB）
_LOG_KEEP_DAYS = 7          # 日志/残留文件统一保留 7 天


def log(msg):
    try:
        try:
            if os.path.getsize(LOG_PATH) > LOG_MAX:
                os.replace(LOG_PATH, LOG_PATH + ".1")
        except OSError:
            pass            # 文件不存在 / 正被占用：照常追加就行
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def cleanup_runtime(keep_days: int = _LOG_KEEP_DAYS) -> int:
    """清理配置目录与程序目录里超过保留期的日志/残留文件，返回清理的文件数。

    覆盖：音频均衡器.log* 轮转（1MB 轮转只滚一份 .1，旧的 .1 过了 7 天再没
    轮转就删）、ui_qt_error.log（Qt 界面启动失败日志，无轮转——靠时间清；
    注意它写在 app_dir() 不是 config_dir()）、两个目录里的 .lock
    （上次异常退出留下的常驻锁文件）。
    只删「超过 keep_days 天没再写过」的文件，正在用的当前日志不受影响。
    """
    removed = 0
    now = time.time()
    log_name = LOG_PATH.split(os.sep)[-1]
    for base in (config_dir(), app_dir()):
        # 同一份日志不会同时存在于两个目录，重复清扫无害；带 base 判断避免
        # 两个目录都扫出同一轮转文件时报目录遍历噪音。
        for n in (log_name + ".1", log_name + ".2", log_name + ".3",
                  "ui_qt_error.log"):
            p = os.path.join(base, n)
            try:
                if os.path.isfile(p) and (now - os.path.getmtime(p)) > keep_days * 86400:
                    os.remove(p)
                    removed += 1
            except OSError:
                pass
        try:
            for f in os.listdir(base):
                if f.endswith(".lock") and (now - os.path.getmtime(os.path.join(base, f))) > keep_days * 86400:
                    os.remove(os.path.join(base, f))
                    removed += 1
        except OSError:
            pass
    return removed


def _exit_listener(stop_ev, handle):
    """等待接管方发来的优雅退出请求（Global\\AudioBalancer_Exit_v3_<本PID>）。
    用 handshake.k32：那边已显式声明句柄函数的 restype/argtypes，
    避免 64 位句柄被默认 c_int 截断导致等待永远失效。"""
    while not stop_ev.is_set():
        rc = handshake.k32.WaitForSingleObject(handle, 500)
        if rc == 0:
            log("收到新实例的接管请求，优雅退出（先还原音量/静音账再交锁）")
            stop_ev.set()
            return
        if rc not in (0, 0x102):     # WAIT_TIMEOUT 之外的异常状态：别空转
            stop_ev.wait(1.0)


def spawn_ui(local_scope=False):
    """拉起（或唤出）界面进程。核心进程永远不自己建窗口。

    local_scope：independent 模式下 UI 事件是会话级的，界面开在发起方的会话。
    """
    try:
        if getattr(sys, "frozen", False):
            args = [sys.executable, "--ui"]
        else:
            args = [sys.executable, os.path.join(app_dir(), "main.py"), "--ui"]
        if local_scope:
            args.append("--local")
        subprocess.Popen(args, close_fds=True)
    except Exception:
        log("启动界面失败：\n" + traceback.format_exc())


def make_icon_image():
    """托盘、窗口、exe 共用同一张 icon.ico，保证三处图标完全一致。"""
    ico = os.path.join(app_dir(), "icon.ico")
    if not os.path.exists(ico):
        ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
    # 托盘 / 窗口 / exe 三者都从同一个 icon.ico 取，保证完全一致。
    # 注意：多尺寸 ICO 必须设 .size 再 .load().copy()；直接 convert 可能拿到空帧。
    try:
        from PIL import Image, ImageDraw
        img = None
        with Image.open(ico) as f:
            for sz in (64, 32, 256, 48):
                try:
                    f.size = (sz, sz)
                    f.load()
                    cand = f.convert("RGBA")
                    if cand.getchannel("A").getbbox():
                        img = cand
                        break
                except Exception:
                    continue
        if img is not None:
            return img
        # 兜底：ICO 取帧全失败时重画同款图案，绝不让托盘变空白
        s = 256
        img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((5, 5, s-6, s-6), radius=56, fill=(37, 99, 235, 255))
        for x0, top, bot in ((21, 50, 82), (43, 28, 82), (65, 40, 82)):
            d.rounded_rectangle((int(x0*s/100), int(top*s/100),
                                 int((x0+13)*s/100), int(bot*s/100)),
                                radius=int(3*s/100), fill=(255, 255, 255, 255))
        return img
    except Exception:
        return None


def build_tray(config, stop):
    try:
        import pystray
        from pystray import Menu, MenuItem
    except Exception as exc:
        log("托盘不可用：%s" % exc)
        return None

    def show(_icon, _item):
        spawn_ui()

    def toggle_enabled(_icon, _item):
        config.set("enabled", not config.get("enabled", True))

    def toggle_mute(_icon, _item):
        config.set("mute_enabled", not config.get("mute_enabled", True))

    def toggle_rdp(_icon, _item):
        # v1.11 起用 session_policy 取代 rdp_takeover：托盘切换 = 在
        # 「本机优先（local_primary）」↔「两边独立（independent）」之间切换
        cur = config.get("session_policy", "local_primary")
        config.set("session_policy",
                   "independent" if cur == "local_primary" else "local_primary")

    def quit_app(_icon, _item):
        ipc.set_event(ipc.EV_UI_QUIT)
        stop.set()

    menu = Menu(
        MenuItem("打开主界面", show, default=True),
        Menu.SEPARATOR,
        MenuItem("响度均衡", toggle_enabled,
                 checked=lambda i: bool(config.get("enabled", True))),
        MenuItem("自动静音", toggle_mute,
                 checked=lambda i: bool(config.get("mute_enabled", True))),
        MenuItem("远程桌面：独立运行", toggle_rdp,
                 checked=lambda i: bool(config.get("session_policy") == "independent")),
        Menu.SEPARATOR,
        MenuItem("退出", quit_app),
    )
    # 换 ID 强制 Windows 重新注册托盘图标：旧 ID 曾被缓存成 pystray 默认羽毛图标
    # （早期版本图标取到空帧时 pystray 用了默认图，Windows 按 ID 缓存了下来）。
    return pystray.Icon("AudioBalancer_v2", make_icon_image(), "音频均衡器", menu)


def watch_show_event(stop):
    """双击 exe / 托盘打开：核心已存在时拉起界面。"""
    # 事件作用域跟着会话策略走：main() 启动时已把 local_scope 存到模块变量
    local_scope = getattr(sys, "_ab_local_scope", False)
    h = ipc.create_event(ipc.EV_SHOW_UI, local=local_scope)
    if not h:
        # 句柄创建失败时 WaitForSingleObject(0, ...) 会立刻返回 WAIT_FAILED，
        # 这个循环会变成 100% 占一个核的空转，日志里还什么线索都没有
        log("无法创建「显示界面」事件，双击 exe 拉起界面的功能不可用")
        return
    k32 = ctypes.windll.kernel32
    while not stop.is_set():
        rc = k32.WaitForSingleObject(h, 200)
        if rc == 0:
            spawn_ui(local_scope)
        elif rc != 0x102:      # WAIT_TIMEOUT 之外的异常状态：别空转
            stop.wait(1.0)


PHASE = {"name": "idle", "since": time.time()}


def set_phase(name):
    PHASE["name"] = name
    PHASE["since"] = time.time()


def control_loop(config, engine, muter, guard, stop, icon=None):
    """调度自动静音 + 设备守护；顺带写状态文件、监视配置、监控引擎异常。"""
    ensure_com()
    last_err = None
    last_guard = 0.0
    last_status = 0.0
    last_devices = 0.0
    last_payload = None
    last_write = 0.0
    last_procs_sig = None
    procs_payload: list = []
    last_paused = None
    rdp_restored = False
    last_muted = ()
    was_muted = False
    last_out = None
    last_warn = None
    last_avoid = False
    last_boost_err = None
    last_switch_try = 0.0
    devices = {"inputs": [], "outputs": []}
    try:
        mtime = os.path.getmtime(config.path)
    except Exception:
        mtime = 0.0
    keys = ("input_device", "output_device", "block_ms", "use_windows_volume",
            "downmix", "session_policy")
    labels = {"input_device": "监听输入", "output_device": "输出设备",
              "block_ms": "缓冲", "use_windows_volume": "系统音量",
              "downmix": "多声道下混", "session_policy": "远程桌面会话策略"}
    # 事件作用域跟着会话策略走：independent 用会话级，避免远程桌面点开界面
    # 把本机的界面也唤醒（「本机点开却跑到远程」的另一个出口）。
    local_scope = config.get("session_policy", "local_primary") == "independent"
    rescan_evt = ipc.create_event(ipc.EV_RESCAN, local=local_scope)   # 界面点「重新扫描」用
    reload_evt = ipc.create_event(ipc.EV_RELOAD, local=local_scope)   # 界面换了设备/缓冲，要求立刻重连
    k32 = ctypes.windll.kernel32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.WaitForSingleObject.restype = ctypes.c_uint
    while not stop.is_set():
        try:
            # 1) 设备守护优先：换默认输出时会话枚举很慢，放后面会拖住它
            if guard is not None:
                now = time.time()
                if now - last_guard >= guard.interval:
                    last_guard = now
                    set_phase("guard.tick")
                    guard.tick()
            # 远程桌面场景（默认 local_primary 本机优先）：自动静音停手、还音量
            if session.blocked(config.get("session_policy", "local_primary") == "independent"):
                if not rdp_restored:
                    rdp_restored = True
                    try:
                        muter.restore()
                    except Exception:
                        pass
                    muter.in_game = False
                    muter.controlled = 0
                    muter.muted = []
                    # 峰值表是接管时采的：远程桌面里既不接管也不刷新，留着会让
                    # 界面一直把断开前的程序标成「正在发声」。
                    muter.clear_audio_procs()
                    log("远程桌面场景：不接管声音，自动静音已暂停")
            else:
                if rdp_restored:
                    rdp_restored = False
                    log("回到本机会话：恢复接管声音")
                set_phase("muter.tick")
                muter.tick(time.time())
                # 静音名单变化记一行：出现「明明在前台却没声音」时，
                # 日志里能直接看到是哪一拍压了谁，不用靠猜。
                muted_now = tuple(muter.muted or [])
                if muted_now != last_muted:
                    last_muted = muted_now
                    if muted_now:
                        log("自动静音：压低 %s（前台 %s）"
                            % ("、".join(muted_now), muter.foreground or "?"))
                    elif was_muted:
                        log("自动静音：已全部恢复（前台 %s）"
                            % (muter.foreground or "?"))
                    was_muted = bool(muted_now)
            set_phase("idle")

            err = engine.status.get("error")
            if err != last_err:
                last_err = err
                if err:
                    log("引擎异常：%s" % err)

            # 设备被临时忽略（连续失败后切走）/ 恢复：托盘弹通知，用户能看到
            # 「H3S 休眠了所以切到耳机」而不是毫无提示地换设备（v1.14.2）。
            avoid = bool(engine._avoid_active())
            if avoid and not last_avoid:
                last_avoid = True
                if icon is not None:
                    try:
                        icon.notify("输出设备连续出错，已临时切到其它设备（恢复后自动切回）",
                                    "音频均衡器")
                    except Exception:
                        pass
            elif not avoid and last_avoid:
                last_avoid = False
                if icon is not None:
                    try:
                        icon.notify("输出设备已恢复，正在切回你选择的设备", "音频均衡器")
                    except Exception:
                        pass

            # 实际在用的输出设备 / 「所选设备找不到」这类提示，都写进日志：
            # 用户反馈「换了设备却还是旧的声音」时，第一眼看的就是这两行。
            out_now = engine.status.get("output")
            if out_now != last_out:
                last_out = out_now
                if out_now and out_now != "-":
                    log("音频输出设备：%s" % out_now)
            warn = engine.status.get("device_warning")
            if warn != last_warn:
                last_warn = warn
                if warn:
                    log("设备提示：%s" % warn)
            berr = engine.status.get("boost_error")
            if berr != last_boost_err:
                last_boost_err = berr
                if berr:
                    log("程序增强异常：%s" % berr)
                elif engine.status.get("boosting"):
                    log("程序增强已恢复")

            # 2) 配置热重载：UI 进程改了 config.json，核心必须跟上
            #    除了盯 mtime，还听界面发来的「立刻重连」事件：核心自己写配置
            #    的那 0.4 秒里 load() 会跳过脏键，单靠 mtime 会把设备改动吞掉。
            try:
                wake = bool(reload_evt and k32.WaitForSingleObject(reload_evt, 0) == 0)
            except Exception:
                wake = False
            try:
                new_mtime = os.path.getmtime(config.path)
            except Exception:
                new_mtime = mtime
            if wake or new_mtime != mtime:
                before = tuple(config.get(k) for k in keys)
                # wake（EV_RELOAD）的意义正是兜住 mtime 没变的情况：界面刚写完
                # 配置，两次写落进同一时间片时 new_mtime == mtime，只靠 mtime
                # 判断会把这次改动整个吞掉，用户换了设备却迟迟不生效。
                # 有脏键时 load() 自己会跳过那几个键，下面的 is_dirty 分支也会
                # 拦住错误重连，所以进到这个分支后无条件重读是安全的。
                config.load()
                after = tuple(config.get(k) for k in keys)
                # 自己还有没落盘的改动时 load() 会跳过那些键 —— 那不叫「没变化」，
                # 只是还没写出去；先不推进 mtime，0.4 秒后再看一次。
                if not config.is_dirty():
                    mtime = new_mtime
                changed = [k for k, a, b in zip(keys, before, after) if a != b]
                if changed:
                    bits = []
                    for k in changed:
                        i = keys.index(k)
                        bits.append("%s %r → %r" % (labels.get(k, k),
                                                    before[i], after[i]))
                    log("配置变更（%s），重建音频链路" % "、".join(bits))
                    # 用户/界面改了输出设备 = 当下的明确意图：若新选的设备正被
                    # 临时忽略（休眠/瞬时失效），立即解除忽略让它生效（v1.14.2）。
                    # 否则引擎 _pick_output 会看到黑名单里的设备又走兜底，
                    # 表现就是「切了设备却还在旧设备上出声」。
                    if "output_device" in changed or "output_device_id" in changed:
                        try:
                            engine.retry_device({
                                "name": config.get("output_device", "") or "",
                                "id": config.get("output_device_id", "") or ""})
                        except Exception:
                            pass
                    if "input_device" in changed or "input_device_id" in changed:
                        try:
                            engine.retry_device({
                                "name": config.get("input_device", "") or "",
                                "id": config.get("input_device_id", "") or ""})
                        except Exception:
                            pass
                    engine.request_reload()
                elif wake and config.is_dirty():
                    # 自己刚写了配置还没落盘（例如引擎把自动选中的设备写回去），
                    # 这时的内存值是「旧的」——此刻重连会用错设备。等它落盘后
                    # mtime 那一轮再判断。
                    log("界面请求重连，但本地配置还没落盘，稍后按文件内容再判断")
                elif wake:
                    log("界面请求重连音频链路（设备项没有变化）")
                    engine.request_reload()

            # 3) 设备列表给 UI 用（UI 进程不再自己初始化音频 COM）
            now = time.time()
            if rescan_evt and k32.WaitForSingleObject(rescan_evt, 0) == 0:
                last_devices = 0.0           # 界面要求立刻重扫
            if now - last_devices > 4.0:
                # 4 秒（原来 15 秒）：蓝牙耳机重连、耳机插回、扩展坞接上之后，
                # 用户等 15 秒才听到声音是不能接受的。一次枚举 ~20-40ms，
                # 4 秒一次约占单核 1%，比 15 秒的迟钝值这个代价。
                last_devices = now
                ins, outs = engine.list_devices()      # 一次枚举，别枚举两遍
                if ins != devices["inputs"] or outs != devices["outputs"]:
                    devices = {"inputs": ins, "outputs": outs}
                    # 之前配的输出设备回来了（蓝牙重连 / 耳机插回 / 扩展坞接上）：
                    # 切回去。不切的话引擎会一直挂在回退设备上，用户以为
                    # 「原来的耳机再也回不去了」。只在设备列表发生变化时判断，
                    # 平时不会和用户的主动切换抢。
                    want_out = (config.get("output_device") or "").strip()
                    actual = (engine.status.get("output") or "").strip()
                    if (want_out and actual and actual != "-"
                            and want_out.lower() != actual.lower()
                            and want_out.lower() in [str(o).strip().lower()
                                                     for o in outs]
                            and now - last_switch_try > 8.0):
                        last_switch_try = now
                        log("所选输出设备「%s」重新可用，切回它" % want_out)
                        try:
                            engine.retry_device({
                                "name": config.get("output_device", "") or "",
                                "id": config.get("output_device_id", "") or ""})
                        except Exception:
                            pass
                        engine.request_reload()

            # 4) 状态文件：UI 进程只读它
            if now - last_status >= 0.2:
                last_status = now
                # 「运行中的程序」列表：峰值每 0.5s 都在抖，若原样放进状态
                # 会把「内容没变不写盘」打破（0.2s 一次建临时文件）。
                # 只有「哪些程序在发声」的集合变化才更新 payload。
                procs_sig = tuple(map(tuple, muter.audio_proc_list()))
                if procs_sig != last_procs_sig:
                    last_procs_sig = procs_sig
                    procs_payload = muter.audio_proc_list()
                st = dict(engine.status)
                st.update(devices)
                st.update({
                    "mute_in_game": bool(muter.in_game),
                    "foreground": muter.foreground or "",
                    "controlled": int(muter.controlled or 0),
                    "muted": list(muter.muted or []),
                    "audio_procs": procs_payload,
                    "guard": guard.status() if guard else {},
                    # 核心自己的版本号。升级后常出现「新界面 + 旧核心」共存
                    # （旧核心还在托盘里跑，没被替换掉），旧核心不认识新字段，
                    # 界面读到的是缺项/旧语义，看起来就是「新功能不生效」。
                    # 界面拿这个值和新界面自己的版本比，不一致就提示重启核心。
                    "core_version": VERSION,
                    # 握手可观测性：哪个 PID / 会话在写这份状态（多实例排障用）
                    "pid": os.getpid(),
                    "sid": session.session_id(),
                })
                # 内容没变就别写盘：静音时每秒 5 次「建临时文件 + 原子替换」纯属
                # 折腾磁盘。最长 1 秒兜底写一次，界面判活（>15s 认为核心没了）依旧安全。
                if st != last_payload or now - last_write >= 1.0:
                    last_payload = dict(st)
                    last_write = now
                    st["ts"] = now
                    ipc.write_status(st)
                # 托盘提示跟着「远程桌面未接管」状态变，鼠标停上去就能看出来
                paused = st.get("paused")
                if icon is not None and paused != last_paused:
                    last_paused = paused
                    try:
                        icon.title = ("音频均衡器 · 远程桌面未接管"
                                      if paused == "rdp" else "音频均衡器")
                    except Exception:
                        pass
        except Exception:
            log("控制循环异常：\n" + traceback.format_exc())
        stop.wait(0.3)

    # 退出：在本线程还原音量。主线程调 restore() 会跨线程碰 STA 的会话对象
    # （RPC_E_WRONG_THREAD 被 except 吞掉），上一轮 SetMasterVolume(0) 就残留在系统里。
    try:
        muter.restore()
    except Exception:
        pass
    muter.in_game = False
    muter.controlled = 0
    muter.muted = []


def watchdog(guard, stop):
    """盯住控制线程：卡在哪一步、卡了多久，直接写进日志。"""
    last_heartbeat = time.time()
    stuck_logged = False
    last_stuck_log = 0.0
    while not stop.is_set():
        stop.wait(5)
        if stop.is_set():
            return
        got = watchdog_tick(guard, stuck_logged, last_stuck_log,
                            last_heartbeat, time.time())
        stuck_logged, last_stuck_log, last_heartbeat, logs = got
        for m in logs:
            log(m)


_WD_STUCK_SEC = 8.0              # 超过这么久算卡死
_WD_STUCK_REPEAT = 60.0          # 卡死期间日志节流：每 60 秒才补一条进度


def watchdog_tick(guard, stuck_logged, last_stuck_log, last_heartbeat, now):
    """看门狗单拍判定（纯函数，便于单测）。

    返回 (stuck_logged, last_stuck_log, last_heartbeat, logs)。

    卡死日志必须节流：控制线程卡住时本函数每 5 秒被调一次，不节流的话一次
    长时间卡死（会话枚举能卡几分钟）会把日志刷出几百行同一句话，1MB 轮转后
    真正有价值的最后状态反而被挤掉 —— 卡死诊断功能毁掉了自己的诊断依据。
    策略：进入卡死记 1 条 → 之后每 60 秒记 1 条进度 → 恢复记 1 条收尾。
    """
    logs = []
    stuck = now - PHASE["since"]
    if stuck > _WD_STUCK_SEC:
        if not stuck_logged:
            stuck_logged = True
            last_stuck_log = now
            logs.append("控制线程卡在「%s」已 %.0f 秒（超过 %d 秒视为卡死）"
                        % (PHASE["name"], stuck, int(_WD_STUCK_SEC)))
        elif now - last_stuck_log >= _WD_STUCK_REPEAT:
            last_stuck_log = now
            # 秒数都在涨，列一个「持续时间」就够定位了
            logs.append("控制线程仍在「%s」卡死，持续 %.0f 秒"
                        % (PHASE["name"], stuck))
        return stuck_logged, last_stuck_log, last_heartbeat, logs
    if stuck_logged:
        stuck_logged = False
        logs.append("控制线程已从「%s」恢复（卡了 %.0f 秒）"
                    % (PHASE["name"], stuck))
    if now - last_heartbeat >= 30:
        last_heartbeat = now
        logs.append("心跳 guard.ticks=%d 默认=%s 注入=%d 错误=%s 阶段=%s"
                    % (guard.ticks if guard else -1,
                       (guard.default_name if guard else "") or "-",
                       guard.restored if guard else -1,
                       (guard.error if guard else None) or "-",
                       PHASE["name"]))
    return stuck_logged, last_stuck_log, last_heartbeat, logs


def main():
    theme.set_dpi_aware()
    if "--ui" in sys.argv:
        from ui_main import run_ui
        run_ui()
        return

    config = Config()
    # 便携自愈：程序被移动后，从新路径启动时把 Run 键里的旧路径改回来
    try:
        autostart.repair()
    except Exception:
        pass
    # local_primary（默认）：远程桌面/被挤掉的控制台里启动 → 退出，
    # 把声音和界面都留给本机。绝不抢全局互斥量 —— 那是「本机点开界面却
    # 跑到远程桌面、本机没声音」的根因。
    if session.should_yield(config.get("session_policy", "local_primary") == "local_primary"):
        log("本机优先模式：当前会话不是本机活动控制台（%s），程序退出，"
            "声音与界面仍归本机" % session.describe())
        return
    # independent 模式：核心锁按会话隔离，本机与远程桌面各跑各的
    policy_name = config.get("session_policy", "local_primary")
    local_scope = policy_name == "independent"
    # 供 watch_show_event / control_loop / 退出点读取，避免到处传参
    sys._ab_local_scope = local_scope

    # ---- 版本握手（v1.13.0）：抢锁之前先处理同名的旧实例 ----
    # 升级共存（H1）：旧核心可能在远程桌面持 Global 锁；独立模式下的跨会话
    # 旧核心也可能跟本机抢 CABLE。规则见 handshake.py 模块注释。
    act, handshake_killed = handshake.takeover(handshake.parse_version(VERSION),
                                               session.session_id(), policy_name,
                                               os.path.basename(sys.executable), log)
    if act == "abort":
        log("本机优先/接管失败：存在结束不掉的同类实例，本次启动放弃")
        return
    if act == "yield":
        # 运行中的是更新版本（降级启动）：唤醒它的界面后退出
        ipc.set_event(ipc.EV_SHOW_UI, local=local_scope)
        return

    # 抢锁。刚强杀过旧实例时，内核清理 dying process 句柄表有毫秒~秒级延迟，
    # 立刻抢锁会撞 ERROR_ALREADY_EXISTS 假象 —— 最多重试 8 秒。
    # 没杀过东西（同版本唤醒/快速双击）则单次抢锁，失败立即走唤醒，保持跟手。
    if handshake_killed:
        got = False
        for _ in range(16):
            if ipc.acquire_mutex(ipc.MUTEX_CORE, local=local_scope):
                got = True
                break
            time.sleep(0.5)
        if not got:
            log("握手已结束旧实例，但互斥量 8 秒内仍被占：唤出其界面，本实例退出")
            ipc.set_event(ipc.EV_SHOW_UI, local=local_scope)
            return
    elif not ipc.acquire_mutex(ipc.MUTEX_CORE, local=local_scope):
        # 已有核心进程：叫它把界面拉出来，绝不再起一个引擎/托盘
        # independent 模式远程会话里再点开，唤醒的是本会话的界面（local 事件）
        log("互斥量被占（握手后仍有同版本核心在运行）：唤出其界面，本实例退出")
        ipc.set_event(ipc.EV_SHOW_UI, local=local_scope)
        return

    log("===== 核心启动 =====")
    log("运行在%s" % session.describe())
    log("会话策略：%s（本机优先 / 独立运行）"
        % ("本机优先（远程桌面退出）" if config.get("session_policy", "local_primary") == "local_primary"
           else "独立运行（各会话一套）"))
    engine = Engine(config, log=log)
    muter = Muter(config)
    # 前台程序绑定的音效：引擎每块都问一次当前前台（自动静音模块一直在更新）
    engine.set_foreground_getter(lambda: muter.foreground)
    guard = DeviceGuard(config, engine, on_event=log, log=log)
    stop = threading.Event()

    icon = build_tray(config, stop)
    if icon is not None:
        threading.Thread(target=icon.run, daemon=True).start()
    threading.Thread(target=watch_show_event, args=(stop,), daemon=True).start()
    ctl = threading.Thread(target=control_loop,
                           args=(config, engine, muter, guard, stop, icon), daemon=True)
    ctl.start()
    threading.Thread(target=watchdog, args=(guard, stop), daemon=True).start()

    # 优雅退出监听：新实例接管时通过 Global\\AudioBalancer_Exit_v3_<pid> 请求
    # 本核心让位 —— 收到后走正常退出路径（音量/静音账先还原，再交锁）。
    try:
        _exit_h, _exit_name = handshake.open_own_exit_event()
        if _exit_h:
            threading.Thread(target=_exit_listener, args=(stop, _exit_h),
                             daemon=True).start()
    except Exception:
        log("创建接管退出事件失败（不影响其他功能）：\n" + traceback.format_exc())

    ensure_com()
    set_phase("engine.start")
    engine.start()
    set_phase("idle")

    # 双击 exe 默认把界面带出来；开机自启（--minimized）只跑核心
    if "--minimized" not in sys.argv and not config.get("start_minimized", False):
        spawn_ui(local_scope)

    try:
        # 启动时先清一遍旧日志/残留，之后每 24 小时清一次：
        # 常驻程序不能依赖「启动那一次」，但也不能每次循环都扫盘
        try:
            cleanup_runtime()
        except Exception:
            pass
        last_cleanup = time.time()
        while not stop.is_set():
            set_phase("idle")
            if time.time() - last_cleanup > 86400:
                last_cleanup = time.time()
                try:
                    cleanup_runtime()
                except Exception:
                    pass
            stop.wait(0.5)
    finally:
        log("===== 核心退出 =====")
        ipc.set_event(ipc.EV_UI_QUIT, local=bool(getattr(sys, "_ab_local_scope", False)))
        stop.set()
        try:
            ctl.join(timeout=3.0)       # 等控制线程把音量还回去再退出
        except Exception:
            pass
        if ctl.is_alive() or muter.pending_restore():
            # 控制线程卡在 guard.tick()（换默认输出时会话枚举很慢）时跑到这里。
            # 绝不能在主线程直接调 muter.restore()：那些 COM 会话对象属于控制线程
            # 的 STA，跨线程只会 RPC_E_WRONG_THREAD —— 每个 SetMasterVolume 都失败，
            # 记录却被当成「还原过」清掉，被压到 0 的程序就永久没声了。
            # 换一个线程、重新枚举会话再还原，才是这个线程能用的对象。
            log("控制线程 3 秒内没退出，改在新线程里重新枚举会话还原音量")
            try:
                t = threading.Thread(target=muter.restore, kwargs={"rebind": True},
                                     name="RestoreOnExit", daemon=True)
                t.start()
                t.join(timeout=5.0)
            except Exception:
                log("退出时还原音量失败：\n" + traceback.format_exc())
        try:
            guard.stop()
        except Exception:
            pass
        engine.stop()
        try:
            config.save_now()
        except Exception:
            pass
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("核心启动失败：\n" + traceback.format_exc())
        sys.exit(1)
