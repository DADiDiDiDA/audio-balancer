# 音频均衡器（AudioBalancer）· AI 接手须知与项目地图

> 面向接手本项目的 AI / 新维护者。目标：5 分钟内建立系统模型、知道哪些约束不能破、改完怎么验证。
> 用户视角见 `README.md`；逐版本变更见 `update.md`；源码仓库 [DADiDiDiDA/audio-balancer](https://github.com/DADiDiDiDA/audio-balancer)。
> 本文代码事实核对基线：`presets.py:13` 的 `VERSION = "1.14.19"`（对应 `update.md` 的 v1.14.19 条目）。
>
> **阅读方式**：正文 §1–§9 是当前架构与硬约束（权威）；文末「附录」保留 v1.4–v1.10.21 的
> 原始设计文档与逐版本补记，章节编号沿用原版。附录与正文冲突时**以正文与当前代码为准**，
> 冲突清单见本轮变更摘要的「文档与代码不一致清单」。

---

## 1. 30 秒看懂

| 问题 | 答案 |
| --- | --- |
| 解决什么 | Windows 系统级实时音频处理：从 VB-CABLE 回环采集全系统声音 → 响度均衡（BS.1770 门控 + 自动电平 + 真峰值限幅）+ 十段图形均衡 + 自动静音 + 单程序增强 → WASAPI RAW 输出到真实耳机/扬声器。顺带接管系统默认输出 |
| 不做什么 | 不安装虚拟驱动、不写 APO、不修改 Windows 系统音量滑块（只读）、不管独占模式/ASIO 输出、不做离线音频文件批处理、不做系统提示音处理 |
| 入口在哪 | 核心进程：`main.py:848 main()`（无窗口，托盘常驻）；UI 进程：`ui_main.py:225 run_ui()`（`--ui` 拉起）；默认界面 Qt（`ui_qt/qt_win.py`），`TK_UI=1` 回退 Tk（`gui.py`）；预设与版本：`presets.py`；配置：`config.py` |
| 一键启动 | 双击 exe = 起核心 + 拉界面；`--minimized` = 只起核心（开机自启）；再次双击 = 单实例互斥体检测后只唤起已有界面 |
| 外部硬依赖 | VB-CABLE 虚拟声卡；Windows 10 build ≥ 20348 才支持「程序增强」的进程级回环 |

## 2. 系统模型

**进程分层（核心 / UI 分离，v1.4 起）**：核心进程持有全部音频 COM、引擎、静音、设备守护与托盘；UI 进程只跑界面，拿的是状态代理，不初始化 pycaw/soundcard（避免 COM 线程模式冲突）。两进程通过状态 JSON（核心写、UI 只读）、命名事件、互斥体与共享 `config.json` 通信。

```
                     ┌────────────────── 核心进程（main.py，无窗口）──────────────────┐
                     │ Engine(engine.py)     采集线程 → 单槽队列 → 播放线程            │
                     │ Muter(muter.py)       会话音量 / 前台检测 / 发声列表             │
                     │ DeviceGuard(device_guard.py)  默认输出接管                     │
                     │ BoostManager(procloop.py)     进程级回环副本（叠加式）           │
                     │ control_loop / watchdog / 托盘 / 版本握手(handshake.py)         │
                     └───────────────┬───────────────────────────────┬────────────────┘
                                     │ IPC（ipc.py）                  │ config.json（跨进程锁 + 按键合并）
                      .audiobalancer_status.json (0.2s)              │
                      命名事件 Global\AudioBalancer_*                │
                                     │                               │
                     ┌───────────────▼──────── UI 进程（--ui）────────▼────────────────┐
                     │ ui_main.py（状态代理 / 退出事件）                                │
                     │ ui_qt/qt_win.py → qt_pages.py（六页）→ qt_widgets/qt_extra      │
                     │ 或 gui.py + ui_kit.py + chrome.py（TK_UI=1 回退）               │
                     └────────────────────────────────────────────────────────────────┘
```

**音频数据流（`engine.py:982 _session()`，48 kHz / 双声道，块长 `block_ms` 默认 15 ms）**：

```
系统默认输出被守护成 CABLE 虚拟声卡
  → CABLE 回环采集（wait_for 活动会话后开；>2 声道按 BS.775 下混到立体声）
  → DcBlocker → GraphicEQ（十段）→ KWeighting + SlidingLUFS（测增益前响度）
  → 程序增强副本叠加（BoostManager.take，测量之后；与主链同参数 dc2/eq2 后相加）
  → pre_gain_db × Windows 音量曲线（volume_curve，只读系统滑块）
  → 自动电平 desired_gain / agc_step（或直通）→ TruePeakLimiter（2ms 前瞻）
  → ClickGuard（仅真实不连续时 2ms 淡化）→ RawPlayer（WASAPI RAW，绕过厂商 APO）→ 耳机
```

延迟约 68 ms（默认 15 ms 块；设备缓冲 = 2×块 + 6 ms，不低于 24 ms，另有 2 ms 限幅前瞻）。静音快路径：连续数字静音约 0.3 s 后跳过整条 DSP 链送零块，进出均 `reset()` 全部滤波器/测量/限幅/平滑器状态。

## 3. 模块职责表

| 文件 | 职责 | 关键入口 |
| --- | --- | --- |
| `main.py` | 核心进程入口、单实例与版本握手、托盘、控制循环、看门狗、按需拉起 UI、日志/缓存 7 天清理 | `main()` `:848`、`control_loop()` `:510`、`watchdog()` `:789`、`spawn_ui()` `:263`、`cleanup_runtime()` `:48`、`make_icon_image()` `:398` |
| `engine.py` | 音频引擎：设备挑选/热插拔/临时忽略、采集与播放线程、AGC、音量曲线、状态发布、输出端点系统音量设置 | `Engine` `:504`、`_session()` `:1015`、`desired_gain()` `:284`、`volume_curve()` `:254`、`request_reload()` `:827`、`_align_output_volume()` `:974`、`Engine.set_output_endpoint_volume()` `:1004`、`find_render_endpoint()` `:432`、`set_output_endpoint_volume()` `:462`、`_eq_targets()` `:553` |
| `dsp.py` | 直流阻断、十段 peaking biquad（`GraphicEQ`）、`ClickGuard`、8 点插值 `TruePeakLimiter`、BS.775 下混 | `EQ_BANDS` `:282`、`GraphicEQ` `:296`、`TruePeakLimiter` `:464`、`downmix_to_stereo()` `:630` |
| `loudness.py` | ITU-R BS.1770-4 K 计权 + 两级门控滑动 LUFS（默认 1 s 窗口） | `KWeighting`、`SlidingLUFS` |
| `wasapi_raw.py` | WASAPI RAW 播放器：核对 `GetMixFormat` 后 float32 直写，失败回退共享模式 | `RawPlayer` |
| `procloop.py` | 程序增强：Windows Application Loopback 采进程树、`BoostManager` 叠加式放大（不静音原会话）、遗留静音账恢复 | `available()` `:141`、`ProcessLoopback` `:237`、`BoostManager` `:653`、`take()` `:741`、`_desired()` `:835`、`restore_leftover_mutes()` `:508` |
| `muter.py` | 自动静音：名单后台压低、前台恢复、单程序前台音量、发声会话峰值采集、崩溃恢复账 | `Muter` `:101`、`tick()` `:365`、`restore()` `:568`、`_meter_round()` `:314`、`_user_intent()` `:58` |
| `device_guard.py` | 默认输出接管：用户换默认输出后接成输出设备并把默认改回 CABLE；RDP 策略下交还默认 | `DeviceGuard` `:154`、`_tick()` `:212`、`_release_for_rdp()` `:272` |
| `session.py` | 远程桌面/控制台会话判定，供引擎、守护、静音统一使用 | `blocked()` `:112`、`should_yield()` `:129`、`console_detached()` `:90` |
| `handshake.py` | 新旧实例版本握手与接管（文件版本资源 + PEB 命令行 + 优雅退出事件） | `decide()` `:325`、`takeover()` `:354`、`GRACEFUL_WAIT_S` `:37` |
| `ipc.py` | 状态 JSON 原子写、命名事件、互斥体（Global / Local 作用域） | `STATUS_NAME` `:22`、`MUTEX_CORE` `:50`、`_resolve_name()` `:73`、`write_status()` `:136` |
| `config.py` | `DEFAULTS`、归一化、跨进程文件锁、按键合并、损坏隔离、`config_dir()` 探测、会话隔离文件名 | `DEFAULTS` `:39`、`config_dir()` `:336`、`scoped_artifact_path()` `:430`、`_file_lock()` `:440`、`Config.load()` `:536`、`Config.save()` `:670` |
| `autostart.py` | 开机自启注册表读写与便携路径自愈 `repair()` | `repair()`、`is_enabled()` |
| `procdesc.py` | 进程名 → exe 文件说明（退回 ProductName / 目录名），内存缓存 + 磁盘缓存 | `describe()` |
| `presets.py` | 两套界面共享纯数据：`VERSION`、`LOUD_PRESETS`、`EQ_PRESETS`、`EQ_PRESET_MAP`、`RESERVED_EQ_PRESET_NAMES`（v1.14.15）、`EQ_BAND_LABELS`；v1.14.16 起新增 `BUILTIN_EFFECT_CHOICES` / `effect_choices(custom_names)`（程序音效选项 = 内置 + 自定义预设名）与 `eq_spec_for(name, custom_presets)`（内置优先、其次查 `eq_custom_presets`，返回 10 float 或 None），`engine._eq_targets()` 改经它解析——程序音效绑定自定义预设同样生效 | `:13` 起 |
| `hotkeys.py` | 全局快捷键（v1.14.18）：`parse_hotkey` / `normalize_hotkey` 解析与规范化，`HotkeyManager` 用 Win32 `RegisterHotKey` 在独立线程接收并按名字分发回调 | `parse_hotkey()`、`normalize_hotkey()`、`HotkeyManager` |
| `diag.py` | 统一诊断（v1.14.18）：`log_dir()`、`install_crash_hook()`（未捕获异常写 `crash.log`，>1MB 轮转）、`collect()`（最近 7 天日志 + 脱敏配置摘要打 zip）、`open_log_dir()` | `log_dir()`、`install_crash_hook()`、`collect()`、`redact()` |
| `demo_audio.py` | 内置示范音频（v1.14.9）：numpy 合成约 9.6 秒 C 大调柔和琶音旋律（钢琴风 + 弦乐感 pad），48 kHz/16-bit/立体声、峰值约 -9.9 dBFS；缓存 `config_dir()/demo_audio_v1.wav`（写不进回落临时目录）；`ensure_demo_wav()` 只生成文件，播放由 UI 的 winsound 负责 | `build_demo_samples()` `:88`、`ensure_demo_wav()` `:174`、`default_demo_wav_path()` `:162`、`duration_ms()` `:84` |
| `ui_main.py` | UI 进程入口，状态代理、命令队列、配置 mtime 轮询，默认拉 Qt、`TK_UI=1` 回退 Tk | `run_ui()` `:225`、`_watch_status()` `:108` |
| `ui_qt/` | 默认 Qt 界面：`qt_win`（主窗口/六页导航）、`qt_pages`（六页）、`qt_widgets`/`qt_extra`（控件/EQ 曲线/推子）、`qt_theme`（三套皮肤×明暗）、`qt_backdrop`（壁纸模糊） | `qt_win.py:33 NAV`、`_poll()` `:517`、`_poll_config()` `:591`、`_update_logo()` `:368` |
| `gui.py` / `ui_kit.py` / `theme.py` / `chrome.py` | Tk 回退界面（非默认）：自绘卡片/控件、亚克力与 DWM 着色、去系统标题栏保留原生拖动 | `gui.py`（`TK_UI=1`）、`chrome.py` |
| `verify_*.py` | 23 个回归/自检脚本（见 §8），不参与打包 | 各文件 main |
| `verify_smoke.py` / `check_docs.py` | 常驻一键回归冒烟（ruff + 文档一致性 + 纯逻辑 / 诊断包断言）与文档版本一致性校验，不参与打包 | 各文件 main |
| `音频均衡器.spec` | PyInstaller onedir 打包（v1.14.8 起）：`EXE(exclude_binaries=True)` + `COLLECT(contents_directory="_internal")`，从 `presets.py` 读版本打进资源、显式列 `ui_qt.*`、`upx=False` | `:13`、`hiddenimports` |

## 4. 关键不变量（改代码前必须看）

| 不变量（一句话） | 代码位置 |
| --- | --- |
| 测量必须在增益前、EQ 后：音量滑块与 `pre_gain_db` 不参与 LUFS，AGC 闭环才稳定；EQ 在测量前才不会「一开 EQ 就变小」 | `engine.py:982 _session()`、`engine.py:284 desired_gain()` |
| 程序增强副本在 LUFS 测量**之后**叠加、不静音原会话，并用短时归一化互相关求块偏移与极性（置信不足宁可不叠加）；加在测量前会被 AGC 抵消 | `engine.py:1320` 附近 `boost.take(main_ref)`、`procloop.py:741 take()` |
| RAW 播放前必须解析 `WAVEFORMATEX(TENSIBLE)`（`_pack_=1`）核对 float32/双声道/48k，不匹配就回退共享模式 | `wasapi_raw.py` |
| 回环采集必须等端点有活动会话才打开，断链后自动重开 | `engine.py:209 endpoint_has_active_session()`、`engine.py:982 capture()` |
| 每场 `_session()` 新建停止 `Event`，`request_reload()` 必须同时置 `_stop` 与 `_wake`，否则 10 s 退避期内的换设备请求会被吞 | `engine.py:982`、`engine.py:755 request_reload()`、`engine.py:797 _supervise()` |
| 音频线程异常必须写 `_thread_error` 再抛出，禁止吞异常导致「界面显示运行中却全程静音」 | `engine.py:1080` 附近 `capture()` / `playback()` 的 `except` |
| `Config.save()` 无脏键不写盘；写盘时按 `_dirty_keys` + `_dirty_base` 合并，仅 `force=True` 可无条件覆盖，且写盘期间版本变化就不改内存 | `config.py:670 save()` |
| 跨进程写 `config.json` 必须持 `config.json.lock`（`msvcrt.locking`）并原子替换；`config_dir()` 探测探针按 pid 命名 | `config.py:440 _file_lock()`、`config.py:336 config_dir()` |
| `local_primary` 下非本机会话核心直接退出、不抢全局锁；`independent` 下互斥量/事件与状态/配置/静音账按 `.session<N>` 隔离，但 `session_policy` 全局开关始终读主 `config.json` | `main.py:848 main()`、`session.py:129 should_yield()`、`ipc.py:73 _resolve_name()`、`config.py:413 session_suffix()` |
| 新实例启动抢锁前先版本握手；同会话同版本只唤醒界面不强杀，接管先发 PID 专属优雅退出事件、6 s 未退才强杀，权限不足则放弃本次启动 | `handshake.py:325 decide()` / `:354 takeover()` |
| 自动静音只还原自己真正改过的会话：`_orig` 记 `(原音量, pid, 进程名)`，`0` 不能当首次接管的原值，用户手动 0 是合法意图 | `muter.py:58 _user_intent()` / `:69 _user_vol()` / `:281 _orig_key()` |
| COM 会话对象属于创建它的线程；退出还原要在控制线程或新线程重新枚举后执行，禁止主线程跨线程调用 | `main.py` `finally` 分支、`muter.py:568 restore(rebind=...)` |
| 常驻 daemon 线程必须有外层异常隔离，读跨进程状态文件的字段一律做类型兜底 | `ui_main.py:108 _watch_status()`、`ui_qt/qt_pages.py` `_st_str/_st_list` |
| 所有短 TTL 缓存（会话检测、进程说明）用 `time.monotonic()`，不用墙钟 | `session.py:90 console_detached()`、`procdesc.py` |
| 配置目录可写探测改 `config_dir()`，`app_dir()` 不动（找 `main.py`、`icon.ico`、日志仍依赖 exe 目录） | `config.py:327 app_dir()` / `:336 config_dir()` |
| 输出端点系统音量只由核心进程的 `set_output_endpoint_volume()` 改（UI 不初始化音频 COM）：建会话/切设备走 `_align_output_volume`（目标 `output_volume`，`align_output_volume` 开关管是否自动改），手动滑块走 `EV_OUT_VOL` 事件；核心 `main.control_loop` 必须通过 `Engine` 实例的薄委托 `Engine.set_output_endpoint_volume()` 调它（v1.14.10 修复：此前误按实例方法调用模块级函数，拖动滑块必抛 `AttributeError`、端点音量不生效），且直接读磁盘 `output_volume`、不调 `config.load()`（会吞待重连项的 before/after 比较）；`output_volume` 不进热重载 `keys`（否则拖动会反复重连链路） | `engine.py:462 set_output_endpoint_volume()`、`engine.py:1004 Engine.set_output_endpoint_volume()`、`engine.py:974 _align_output_volume()`、`main.py` EV_OUT_VOL 分支、`Config.load()` 归一化 |

## 5. 常见坑（现象 → 原因 → 怎么避免）

| 现象 | 原因 | 怎么避免 |
| --- | --- | --- |
| 「装好了没声音」 | `CABLE Input` 与 `CABLE In 16ch` 是两个端点，选错监听空端点；或回环在端点空闲时打开后永远只采到静音 | 无配置时优先 `device_guard.current_default()`；等有活动会话再开采集；界面看「实际输出：X（RAW/共享）」与日志「音频输出设备：」 |
| 换设备后仍从旧设备出声 | 旧会话残留线程复活；或退出退避期吞掉重载请求；或配置自动写回覆盖用户选择 | 每场新建停止事件；`request_reload()` 同时置 `_wake`；用户当面点选走 `force=True`；`EV_RELOAD` 进入分支后无条件 `config.load()` |
| 声音「刺啦」/ 咔哒 | 设备缓冲低于 2×块 +6 ms 导致 WASAPI 补静音；或静音恢复时未 reset 平滑器/滤波器 | 保持自动缓冲；静音快路径进出口 `reset()` 全部状态；`ClickGuard` 只在真实不连续处淡化 |
| 启动 / 静音恢复瞬间「先大一下」 | 升温期把 desired 强制 0 或 gain 归零，0.4 s 后突然压下来 | 升温期只压不提 `min(0.0, desired)`，恢复时 `gain = min(0, gain)` 并置 `fresh` |
| 静音名单程序切前台仍无声 | 把「我们压下去的 0」记成原音量；会话重建后旧标识匹配不上 | `_user_vol()` 只兜首次接管的歧义 0；`_user_intent()` 允许用户手动 0；`mute_state.json` 的 `pressed` 区分压低态；`_orig_key()` 按 pid+进程名迁移 |
| 托盘拉起 UI 在沙箱失败、真机正常 | 沙箱窗口站/令牌上下文差异，PyInstaller 父子标记污染（旧 onefile 构建；v1.14.8 起 onedir 已无解压子进程） | 真机已验证正常；`_clean_pyi_env()` + `ShellExecuteW` 保留兜底；不要在沙箱里复现结论当作代码缺陷 |
| 只复制了 `音频均衡器.exe`，双击报缺少 DLL / 界面起不来 | onedir 模式依赖同级 `_internal\`（Qt 运行时与 Python 依赖都在其中） | 部署/迁移时 `音频均衡器.exe` 与 `_internal\` 一起复制（v1.14.8 起） |
| 配置「改了重启又变回去」 | 键名写错进了 `unknown_keys`；或两进程整份快照互相覆盖 | 查日志 warning 与 `Config.unknown_keys`；按脏键合并 + 跨进程锁 |
| 远程桌面里本机失去声音 / 界面跑到远程 | 跨会话抢 `Global\` 互斥量 | 默认 `local_primary` 在远程会话直接退出；需要两边各跑一套时选 `independent` |
| 按钮中文上下被裁 | QSS padding 与固定高度不匹配 | 按钮高度 ≥ 字体行高 + 上下 padding + 4；改 QSS 时同步检查 `setFixedHeight` |
| 切主题后部分文字颜色不刷新 | 动态 `tint()` 的文字没设 `_fg_key` | 统一用 `_lbl` / `refresh_labels()`，动态 tint 时同步 `_fg_key` |
| 拖完「输出设备音量」滑块没生效 / 音量被拉回去 | 只 `cfg.set` 不落盘，核心读不到新值；或在核心事件分支里调了 `config.load()` 把别的待重载项提前吃进内存，热重载 before/after 比较看不到变化；或把 `output_volume` 加进热重载 `keys` 导致每次拖动都重连链路 | UI 回调 `cfg.set(force=True)` + `save_now()` + `ipc.set_event(ipc.EV_OUT_VOL)`；核心直接读磁盘 `output_volume`；`output_volume` 不加入 `keys` |
| 点「示范」听不到均衡/EQ 处理效果 | winsound 走系统默认输出；默认被手动改到耳机等物理设备时，示范音频绕过 CABLE → 引擎 → 输出设备这条链 | 确认系统默认输出是 CABLE（自动接管会维持）；说明文字已注明走整条处理链 |
| 更新旋律/参数后用户仍听到旧示范音频 | 缓存文件 `config_dir()/demo_audio_v1.wav` 复用旧文件 | 改内容时把 `demo_audio.py` 的 `FILE_NAME` 版本号递增（`demo_audio_v2.wav`） |

## 6. 配置与状态文件

配置目录 `config_dir()`（`config.py:336`）：**exe 同目录可写就用同目录（便携），否则回落 `%APPDATA%\AudioBalancer`**；`independent` 且非本机会话时，除 `session_policy` 全局开关与主 `config.json` 外，其余文件按 `config.scoped_artifact_path()` 加 `.session<N>` 后缀（`config.py:413`）。

| 文件 | 写方 / 读方 | 损坏或回落行为 |
| --- | --- | --- |
| `config.json` | 核心 + UI 双方写（`_file_lock` + 按键合并），双方读 | JSON 坏/顶层非 dict → `_quarantine()` 备份 `config.json.corrupt-<时间>.bak` 并回落 `DEFAULTS`，界面脚注提示；`NaN`/`Infinity` 与非法规整值标脏标 forced，下次任何保存时清掉；未知键保留并记 `unknown_keys` warning，仅 `_OBSOLETE_KEYS` 落盘时清理 |
| `config.json.lock` | `config._file_lock()` | 不存在则 `a+b` 重建；启动 `cleanup_runtime()` 只删超 7 天陈旧锁 |
| `mute_state.json`（`{"volumes":...,"pressed":[...]}`） | `Muter` 写、核心/UI 读 | 以已写内容为底合并，不整份覆盖；损坏/缺失回落空账；`pressed` 用于区分我们压的 0 与用户手动 0（v1.14.0） |
| `boost_mute_state.json` | `procloop.py` 写、启动时 `restore_leftover_mutes()` 读 | 仅用于还原 ≤v1.11.1 遗留的会话静音；当前 v1.12.0 叠加式实现不再静音原会话，正常收工会清空 |
| `procdesc_cache.json` | `procdesc.py` 写（≤5 分钟一次）、UI 读 | 缺失/损坏忽略，回落现场查询 |
| `.audiobalancer_status.json` | 核心 `ipc.write_status()` 每 0.2 s 原子写（内容不变不写）、UI 只读 | 瞬态可删；字段类型做 `_st_str/_st_list/_st_int` 兜底；Qt 判活 `status_age()>15` 且过 12 s 启动宽限即退出界面 |
| `音频均衡器.log`（及 `.log.1/.2/.3`、`ui_qt_error.log`） | `main.log()` / Qt 启动失败日志 | >1 MB 轮转 `.log.1`；`cleanup_runtime(7)` 启动与每 24 h 清超 7 天的旧轮转与 `ui_qt_error.log`、陈旧 `.lock`；当前日志永不删 |
| `demo_audio_v1.wav` | `demo_audio.ensure_demo_wav()` 首次点「示范」时生成（约 1.8 MB，48 kHz/16-bit/立体声）；只读目录回落临时目录；`.gitignore` 已忽略 | 缺失/过小（≤4096 字节）时重新合成；升级旋律时把 `FILE_NAME` 版本号递增，不原地覆盖旧文件 |

## 7. 怎么扩展

| 扩展点 | 固定接点 |
| --- | --- |
| 新增响度预设 | `presets.py:LOUD_PRESETS` 加 `(名称, 参数字典, 说明)`；`PRESET_KEYS` 决定手动微调何时跳到「自定义」。两套界面共享，不要改 UI 内表 |
| 新增 EQ 预设 / 程序音效选项 | `presets.py:EQ_PRESETS` 加 `(名称, 10 段 dB 表, 说明)`；`EQ_PRESET_MAP` 与 `EFFECT_CHOICES` 自动派生；`config._norm_effect_map()` 校验只认 spec 非 None 的预设。用户自定义预设（v1.14.15）存 `config.json` 的 `eq_custom_presets`（名称 → 10 段 dB），由 `config._norm_custom_presets()` 清洗（≤12 字、不与 `RESERVED_EQ_PRESET_NAMES` 重名），Qt `EqPage` 的「我的预设」卡管理；程序音效（v1.14.16 起）可选内置或自定义预设（`eq_custom_presets` 里的名字）；删除自定义预设时 `EqPage` 自动解除 `program_effect_map` 中指向它的绑定。配置导出/导入（v1.14.16）：`config.CONFIG_TRANSFER_KEYS` / `export_transfer()` / `apply_transfer()`，schema=1，非法项中文报错，预设与映射均与现有配置合并、`eq_gains/eq_enabled/eq_preset` 校验后整体写入；「关于」页「导出配置…/导入配置…」入口 |
| 新增静音名单默认程序 / 中文备注 | `config.py:DEFAULTS["mute_games"]` 与 `["mute_note_map"]`；`Config.load()` 会把默认备注铺底、磁盘已有键（含显式空串）覆盖 |
| 新增单程序增强默认项 | `config.py:DEFAULTS["program_boost_map"]`（100..150 小写进程名）与 `["program_effect_map"]` |
| 新增配置项 | `config.py:DEFAULTS` + 必要时 `_norm_*` 归一化；**不要**写进 `_OBSOLETE_KEYS`；需要随会话隔离则走 `scoped_artifact_path()` |
| 新增 Qt 界面页 | `ui_qt/qt_pages.py` 加 `Page` 子类（实现 `sync(st)` / `sync_from_config()` / `refresh_theme()`），在 `ui_qt/qt_win.py:33 NAV` 注册六元组条目并加进 `pages`；同步更新 `verify_qt_ui.py` 的导航/页数断言 |
| 新增 DSP 环节 | `engine.py:_session()` 的 `playback()` 内按 §2 顺序插入，同步检查静音快路径进出两处的 `reset()` 与并行链 `dc2/eq2` |
| 新增打包依赖 | `音频均衡器.spec` 的 `hiddenimports` / `datas`；Qt 子模块必须显式列出，`upx=False` 不要改回；v1.14.8 起 onedir 下资源落在 `_internal\`（`sys._MEIPASS`），部署时 `exe` 与 `_internal\` 必须同级 |

## 8. 怎么验证

环境：Windows、Python 3，依赖 `numpy soundcard pycaw comtypes psutil pystray Pillow PySide6 pyinstaller`。

```bash
# 0) 一键冒烟（ruff + 文档一致性 + 关键纯逻辑，约 1 秒）
python verify_smoke.py
# 1) 语法与静态守卫（改 engine.py 后必跑）
python -m py_compile *.py ui_qt/*.py
python verify_engine.py            # AST 守卫：变量遮蔽/吞异常
# 2) 逻辑与 DSP 回归（不连真实设备）
python verify_loudness.py          # 门控测量 vs 参考实现
python verify_limiter.py           # 真峰值天花板、块边界
python verify_agc.py && python verify_agc_limit.py && python verify_gainstart.py
python verify_eq.py                # 十段 EQ 频响/平滑/界面
python verify_preset.py && python verify_program_boost.py
python verify_persist.py           # 配置持久化、静音恢复、归一化（覆盖面最广）
python verify_rdp.py && python verify_scope.py && python verify_version_handshake.py
python verify_device_busy.py       # 设备被独占 0x8889000A 识别/短重试/不误切设备（v1.14.11）
python verify_boost_guard.py       # 近期峰值提升护栏 / 提升去抖与软起（v1.14.12）
python verify_device_switch.py && python verify_watchdog.py && python verify_spawn_ui_145.py
python verify_demo_audio.py        # 示范音频波形/主音/WAV 往返/缓存（v1.14.9）
# 3) 界面与端到端
python verify_qt_ui.py             # Qt 六页与配置绑定（离屏）
python verify_procs_list.py && python verify_mute_ui_192.py && python verify_chrome.py
python verify_audio.py             # RAW 格式/失真/增益端到端（需音频设备）
# 4) 打包与部署（必须 --clean，否则秒过不更新 exe）
python -m PyInstaller 音频均衡器.spec --noconfirm --clean
# 产出 dist/音频均衡器/{音频均衡器.exe, _internal/}；先停旧核心进程，
# 旧 exe 与旧 _internal 移入回收站后，把新 exe 与 _internal 整体复制到上级目录
```

> 旧版 PROJECT.md 提到的 `_ui_audit.py` / `_audit_buttons.py` / `_probe_qt.py` / `_stress_ui.py` /
> `_audit_qt_layout.py` / `_shot_*.py` 等诊断脚本**当前仓库中不存在**，不要再按旧文档执行；
> 以仓库实际存在的 `verify_*.py` 为准。真机部署要点：先停旧进程、确认托盘与双击拉起 UI、
> 关窗后音频继续、退出后静音名单原音量还原。

## 9. 已知边界与未验证项

**已知边界（设计如此）**：
- 独占模式 / ASIO 输出的程序绕过系统混音器，无法处理；依赖 VB-CABLE 虚拟声卡。
- 程序增强需要 Windows build ≥ 20348；不支持时自动降级不生效。`BOOST_MAX=150%`。
- 两块同名输出设备在下拉框里外观相同，只能选到第一个（ID 兜底只在名字变了时起作用）。
- 十段 EQ 为固定频点、固定 Q≈1.41，不支持自定义频率/Q，也不做对数频率轴频谱曲线。
- 沙箱内托盘拉起 UI 会失败（窗口站/令牌上下文差异），真机已验证正常；**不要把沙箱失败记为代码缺陷**。
- **onedir 分发（v1.14.8）**：`音频均衡器.exe` 必须与同级 `_internal\` 一起部署/移动，单独拷走 exe 不能运行；核心经 `sys.executable` 拉起 UI（`main.py:284`），`app_dir()`/`config_dir()` 取 exe 所在目录（不是 `_internal\`），`icon.ico` 在 `_internal\`。未做代码签名与多版本 Windows 矩阵实测。
- **示范音频（v1.14.9）**：内置旋律为合成片段（约 9.6 秒，固定内容），不支持导入自定义音频；首次点「示范」会在配置目录生成 `demo_audio_v1.wav`（约 1.8 MB，`.gitignore` 已忽略）。自动化回归只校验生成波形/文件与按钮回调（mock winsound，不真出声），真实听感在真机点按钮验证。

**未验证 / 环境受限（不要写成通过）**：
- 附录中记录的 CPU/THD/延迟/逐块误差数值来自 v1.7–v1.10 时代的历史测量，当前 v1.14.x 未在本次文档核对中重测。
- 真机 7×24 小时长稳、跨天休眠唤醒与多设备热插拔组合场景：未在本次核对中运行，标「待验证」。
- 远程桌面 `independent` 模式双会话同时发声、程序增强在真实游戏中的互相关对齐成功率：依赖具体环境，标「待验证」。

---

# 附录：原《项目组成》全文（v1.4–v1.10.21 历史设计文档与逐版本补记，原文保留）

> 以下章节编号属于原始文档，与正文 §1–§9 无关。其中关于「程序增强静音原会话」
> （v1.10.16 补记）、「设备失效清空用户偏好」（v1.11.0 补记）、「窗口最小 940×790」等描述
> 已被 v1.11.1 / v1.12.0 / v1.10.1 之后的变更取代；验证脚本清单亦已过时。
> 保留原文只为追溯设计过程与回归依据，判断当前行为请以正文与代码为准。

---

# 音频均衡器 · 项目组成

一个常驻托盘的 Windows 音频工具：**响度均衡 + 十段频率均衡 + 自动静音 + 程序增强**，一个程序、一个托盘、一个界面。
源码仓库：[DADiDiDiDA/audio-balancer](https://github.com/DADiDiDiDA/audio-balancer)。

> 面向普通用户的功能说明见 `README.md`；本文档面向开发者，讲清项目由哪些部分组成、
> 各部分职责、数据如何流动、以及为什么这么设计。

---

## 1. 它解决什么问题

Windows 上不同来源（游戏、音乐、浏览器、视频）的响度差异很大：广告很吵、电影对白很轻。
本程序把所有声音统一汇集到一条链路，测出节目响度，自动拉进目标区间，再送到耳机；
同时可按名单把"挂机中的程序"静音。它不安装虚拟驱动、不改系统音量、不写 APO。

两个历史痛点决定了架构：

1. **音效 APO 导致电音**：Realtek 端点挂了 Nahimic / Voice Clarity APO，共享模式下必经，
   声音会变调、能听到歌词一样的金属音。→ 用 WASAPI **RAW 模式**播放，绕过 APO。
2. **回环采集的坑**：soundcard 的回环采集若在端点空闲时打开，之后**永远只采到静音**。
   → 等端点有活动会话才开采集，断链后自动重开。

---

## 2. 整体数据流

```
各程序播放
   │  系统默认输出被守护成 CABLE 虚拟声卡
   ▼
CABLE In 16ch（回环采集，6/8 声道自动探测） ← engine.py / wasapi_raw.py
   │  采集块 15ms（可调 10–100ms）
   │  >2 声道时按 BS.775 下混：FL/FR 系数 1.0，中置/环绕 0.707，LFE 不计
   │  （立体声内容与原样完全一致；5.1/7.1 的中置人声不会丢）
   ▼
DC 阻断 → K 计权 → 滑动 LUFS 测量          ← dsp.py / loudness.py
   │  测量的是增益前的信号（闭环稳定）
   ▼
自动电平增益（自动电平 / 仅限制两种模式）   ← engine.desired_gain()
   ×  处理前降低 pre_gain_db
   ×  Windows 音量滑块映射（对数曲线）      ← engine.volume_curve()
   ▼
真峰值限幅（前瞻 2ms，天花板 -1 dBTP）      ← dsp.TruePeakLimiter
   ▼
RAW 模式播放 → 真实耳机 / 扬声器            ← wasapi_raw.RawPlayer
```

延迟：端到端约 **68 ms**（采集/队列 2 块 + 设备缓冲 + 限幅前瞻 2ms，默认 15ms 块；
11ms 块约 52ms）。
设备缓冲 = 两块 + 6ms（不低于 24ms）：实测余量压到 20ms 时，每秒有十几次被写空，
WASAPI 补静音就是那声轻微「刺啦」。
低延迟不咔哒靠三件事：音频线程提到 TIME_CRITICAL、timeBeginPeriod(1) 定时精度、
以及 `dsp.ClickGuard` 在**检测到真实不连续时**才做 2ms 交叉淡化（连续音频一个采样都不改）。
增益按样本线性过渡（`apply_gain_ramp`），块间没有台阶，不会有拉链噪声。

---

## 3. 进程架构：核心 + UI 分离

这是 v1.4 的关键重构。目标是**省资源**：音频处理常驻，界面按需启动。

```
                   ┌─────────────────────────────┐
                   │  核心进程（main.py，无窗口）  │
                   │  · Engine 音频引擎           │
                   │  · Muter 自动静音            │
                   │  · DeviceGuard 默认输出守护  │
                   │  · 托盘图标                  │
                   │  · 控制线程（调度 + 心跳日志）│
                   └──────────┬──────────────────┘
                              │ IPC
        ┌─────────────────────┴─────────────────────┐
        │  状态 JSON（核心 0.2s 原子写，UI 只读）      │
        │  命名事件：唤出 UI / UI 退出               │
        │  配置 config.json（两边共享，核心监视 mtime）│
        └─────────────────────┬─────────────────────┘
                              │
                   ┌──────────▼──────────────────┐
                   │  UI 进程（--ui，ui_main.py） │
                   │  · 只跑 Tk 界面              │
                   │  · 拿的是 StatusEngine 等代理│
                   │  · 关窗即退出，不影响核心     │
                   └─────────────────────────────┘
```

- **双击 exe**：启动核心 + 拉起界面。
- **开机自启**（`--minimized`）：只启动核心，不弹界面。
- **关掉界面窗口**：UI 进程真退出，音频继续；托盘「打开主界面」可再拉起。
- **再次双击 exe**：单实例互斥体检测到已有核心，只发事件唤起界面，绝不开第二个引擎。
  互斥体/事件用 `Global\` 内核对象命名空间，**跨会话生效**——远程桌面（RDP）与本地控制台
  共用同一个实例。若用 `Local\`（按会话隔离），两个会话会各起一个核心抢 CABLE，
  导致「报找不到 CABLE 但声音又正常」的诡异现象。
- UI 里改配置写 `config.json`，核心监视 mtime 自动热重载（设备/缓冲/音量开关变化会重建链路；其它参数每块实时读，立即生效）。

---

## 4. 模块清单

### 音频处理

| 文件 | 职责 |
|---|---|
| `engine.py` | 引擎核心：会话管理、采集线程、播放线程、增益判定 `desired_gain()`、音量曲线 `volume_curve()`、状态发布。含回环采集门控与断链自愈 |
| `dsp.py` | 通用 DSP：dB 换算、DC 阻断、软限幅 `soft_limit()`、增益平滑 |
| `loudness.py` | ITU-R BS.1770-4 滑动 LUFS 测量（K 计权 + 块能量） |
| `wasapi_raw.py` | WASAPI RAW 播放器 `RawPlayer`：调 `IAudioClient` + `SetClientProperties(RAW)` 绕过 APO，不支持时回退共享模式 |

### 控制与系统

| 文件 | 职责 |
|---|---|
| `main.py` | 核心进程入口：单实例、托盘、控制线程、看门狗、按需拉起 UI |
| `muter.py` | 自动静音：按名单与规则（挂机静音）管理会话音量，退出时恢复原值；每轮先更新 `foreground`（程序增强的前台音效依赖它） |
| `procloop.py` | 程序增强（v1.10.16）：Application Loopback 按进程树采集单个程序 + 静音原会话去重 + `BoostManager` 按倍率混回主链；会话静音/还原、按名找 pid |
| `device_guard.py` | 默认输出守护：用户改默认输出后自动接管为输出设备并把默认改回 CABLE；远程桌面场景下按设置交还默认输出、不再接管 |
| `session.py` | 会话判定：本进程是否在 RDP 会话里、控制台会话是否已被远程桌面挤掉（`SM_REMOTESESSION` + `WTSQuerySessionInformation`），供引擎/守护/静音统一使用 |
| `autostart.py` | 开机自启：读写 `HKCU\...\Run`，以 `--minimized` 启动核心；`repair()` 便携自愈（核心启动时把 Run 键里指向旧位置的路径改写为当前路径） |

### 界面

| 文件 | 职责 |
|---|---|
| `ui_main.py` | UI 进程入口：状态代理（StatusEngine/Muter/Guard）、轮询状态文件与退出事件 |
| `gui.py` | 主界面：左侧导航 + 四页（响度均衡 / 自动静音 / 音频设备 / 关于），实时刷新；
音量均衡预设（`LOUD_PRESETS`，一次写入目标/范围/上下限/快慢）+ 悬停说明气泡 |
| `ui_kit.py` | 自绘控件：圆角卡片、开关、滑块、按钮、列表——PIL 超采样抗锯齿贴到 Canvas；
`Painter.help()` 注册「!」热点，`text_width()` 用于「标签 + 图标」排版 |
| `ui_qt/` | **默认界面（Qt）**：`qt_theme`（三套皮肤 + QSS）、`qt_widgets`（卡片/设置行/开关/分段/步进器/下拉/导航/Toast）、`qt_backdrop`（壁纸模糊）、`qt_extra`（浮点步进器 / 实时响度表 / EQ 推子与曲线）、`qt_pages`（六页，含 `ProgramPage` / `EnhRow`）、`qt_win`（主窗口） |
| `presets.py` | 两套界面共享的纯数据：版本号、音量均衡预设、EQ 预设、频段标签。改预设只改这里 |
| `theme.py` | 主题：亚克力底（抓桌面→高斯模糊→铺底色）、跟随系统深/浅色、DWM 标题栏着色、DPI 感知 |

### 基础设施

| 文件 | 职责 |
|---|---|
| `config.py` | 配置：`config.json` 原子写、0.4s 防抖合并、utf-8-sig 容错 |
| `ipc.py` | 核心/UI IPC：状态 JSON 原子写、命名事件、互斥体 |
| `verify_engine.py` | AST 守卫：防止引擎变量遮蔽 / 吞异常的老 bug 复发（改 `engine.py` 后必跑） |

`icon.ico` 是托盘、窗口标题栏、exe 三者共用的图标；`音频均衡器.spec` 是 PyInstaller 打包配置。
以 `_` / `tests_` 开头的是开发期的诊断与截图脚本，不参与打包。

---

## 5. 界面六页（Qt，v1.10.0 起，v1.10.16 增「程序增强」）

**默认界面是 Qt**（`ui_main._run_qt`），组件库与「自动化更新器」同源。窗口结构：
`FramelessWindowHint` + `WA_TranslucentBackground`，226px 侧栏（品牌块 + `NavButton` +
运行状态 + 主题快捷切换）、46px 标题行（页面名 + 三个 `WinBtn`）、`QStackedWidget` 六页。
拖动 / 双击最大化 / 贴边 / 缩放全部交给 Qt 的原生窗口行为。

页面基类 `Page` 提供三件事：`sync(st)`（250ms 状态刷新）、`sync_from_config()`
（外部改了配置后重设控件）、`refresh_theme()`（换主题后重刷 tint 过的文字与自绘控件）。
每页布局是「`SettingGroup` 小标题 + 若干 `SettingRow`」，两列参数用 `_two()` 并排，
并强制两卡同高。

Tk 版仍在（`TK_UI=1` 可回退，Qt 启动异常时也会自动降级）。Tk 侧栏结构（v1.9.3 起与
「自动化更新器」对齐）：品牌块（图标 + 名称 + 版本）→ 分隔线 → 导航项（`ui_kit.icon`
线描图标 + 文字，选中 = `nav_active` 圆角底 + 左侧 3px accent 竖条）→ 底部运行状态 +
主题快捷切换。`NAV` 必须保持 `(key, label)` 二元组：`_audit_buttons.py` 等自检脚本按
二元组解包。

1. **响度均衡**：处理方式（自动电平 / 仅限制）、目标响度与范围、最大提升/衰减、限幅上限、
   处理前降低、直通、启用开关；顶部实时响度表。
2. **频率均衡**：十段推子 + 曲线 + 五档预设（含 v1.10.16 的「枪战音效」）。
3. **自动静音**：启用开关、规则、音量与渐变时长、进程名单（左列运行中程序 + 右列名单表）。
4. **程序增强**（v1.10.16）：程序表（进程名 / 说明 / 提升% / 音效 / 移除），添加输入框 +
   删除选中 + 恢复默认；选中后详情面板用 `FloatStepper` 调提升（100~150，步长 5）、
   `ThemedCombo` 选音效（无 / 枪战音效 / 人声 / 低音增强 / 高频柔化）。状态来自
   `status.boosting`，显示「正在增强：…」。
5. **音频设备**：监听输入 / 输出设备下拉、缓冲滑块、自动接管开关、
   Windows 音量曲线（正常音量位置 / 最大增益）。
6. **关于**：程序简介、配置文件位置、**开机自启开关**、延迟说明、外观三选一。

卡片：`ui_kit.Painter.card()` 默认 14px 圆角、1px `line` 描边、偏移 3px 的柔边阴影
（Tk 没有模糊，阴影是「背景色往黑里压一点」的同尺寸圆角图，深色 0.36 / 浅色 0.06）。

---

## 6. 关键设计决策

- **RAW 而非共享/独占**：共享模式必经厂商 APO（电音），独占模式 soundcard 不支持。
  RAW 绕过 APO 又保留系统混音，是唯一可行解。
- **测量必须带门控（v1.8.0）**：早期只做滑动平均，窗口里一段静音就能把"响度"拉低十几 dB，
  于是均衡器在静音后拼命提升，一有声音就过响 —— 这就是"响度跳变"的来源。
  现在 `SlidingLUFS` 在窗口内做 BS.1770-4 的两级门控（绝对 −70 LUFS、相对 −10 LU），
  没有有效节目时返回 −70（不是 −120 这种假读数）。
  注意：标准里的积分响度是 400ms 块 + 75% 重叠；这里是实时短时响度，窗口可配（默认 1s），
  门控逻辑与标准一致（`verify_loudness.py` 与独立参考实现逐块差 0.000 dB）。
- **弱信号不放大：低电平拐点（v1.8.0）**：`desired_gain` 对提升量乘一个系数
  `clamp((lufs - (target-34)) / 10, 0, 1)`——比目标低 34 dB 以上完全不给提升，
  往上 10 dB 内线性恢复。为什么不用噪声门：门要检测、要开合过渡，反而更容易被听出来；
  拐点只是在增益层面"不给提升"，没有开关动作。配置项 `low_knee_db`（0=关闭）。
- **安静段落不提升：近期峰值护栏 + 提升去抖/软起（v1.14.12）**：`peak_track()` 维护最近
  `boost_guard_window_s`（默认 30s）内**有声块**的最高短期响度（低于静音门限的块不入账，
  旧峰值按时间过期）；`desired_gain(..., peak_lufs, guard_db)` 在当前 lufs 比峰值低超过
  `boost_guard_db`（默认 8 dB，0=关闭）时把正向增益压到 0——同一段节目里突然安静下来的
  片段（BGM 垫底、对白间隙、过场）不再被当成整体偏小声拉大；整段内容都偏小声时峰值同样
  偏低、落差小，提升不受影响。`agc_step(..., boost_debounce, boost_ramp)` 只在 auto 模式的
  正向提升（desired>0 且上升）生效：先连续观察 `boost_debounce_ms`（0.5s），确认后前
  `boost_ramp_ms`（0.5s）只走 30% 提升量；衰减与从衰减恢复不受影响，`fresh` 语义不变。
  回归：`verify_boost_guard.py`（47 项，含对白→BGM→对白场景仿真与护栏关闭对照）。
- **限幅用前瞻真峰值，而不是波形整形（v1.8.0）**：原先 `soft_limit` 是对每个采样做
  tanh 软膝——它会把峰顶压扁，增益提得多、限幅长期工作时听感发毛、动态被压扁，
  而且只看采样点，采样间峰值（fs/4 处可差 1 dB 以上）照样会在转码后削波。
  现在的 `TruePeakLimiter`：
  - 8 点拉格朗日插值估 t=0.25/0.5/0.75 三处采样间峰值（4 点在 fs/4 最坏低估 1.07 dB，
    8 点 0.20 dB），再留 0.3 dB 内部余量；
  - 2ms 前瞻 + 瞬时下压/慢释放（120ms），只降增益、不改波形；
  - 立体声联动（两个声道用同一个增益），不会拉扯声像；
  - 用 u=1−g 把释放写成闭式 `rel^i · max(u0/rel^j)`，整块向量化，省掉逐采样 Python 循环；
  - 峰值离天花板还有 4 dB 以上时直接跳过插值（正常音量下省掉整块插值开销）。
  实测开销：轻载 70µs/块（0.7% CPU），满幅 164µs/块（1.6%）。
  直通模式仍用 `soft_limit(0 dBFS)` 兜底：直通不想要 2ms 延迟，但也不能硬削波。
- **自动电平测增益前响度**：音量滑块、pre_gain 都不影响测量，闭环天然稳定，
  调 Windows 音量就是调音量，不会被 AGC 反向抵消。代价是音量推很高时内容会被
  AGC 提得偏高、由限幅器兜住——所以界面提示"最大增益别开太大"。
- **增益放在限幅之前**：100%（音量曲线 +10 dB）时由软限幅兜底，不硬削波。
- **音量用对数曲线**：线性映射下 20% 只有 0.2 倍（-14 dB）几乎无声；现在 20% = 正常音量，
  100% = +10 dB，中段逐步增大。程序**只读**系统音量滑块，绝不修改它。
- **自动电平目标是区间**：落在区间内也温和往中部拉（力度减半），小声片段会被托起，又不频繁抽吸。
- **多线程异常必须上报**：采集/播放线程的异常写入 `_thread_error`，会话结束抛出；
  早期版本吞异常导致界面显示"运行中"却全程静音，排查极其困难。
- **UI 不碰音频 COM**：设备列表由核心提供，UI 进程不初始化 pycaw/soundcard，避免 COM 线程模式冲突。
- **预设是「显式状态」而不是「数值反推」（v1.7.3）**：原来「选中哪一档」靠比较配置数值反推，
  而「自定义」不写任何值 → 点它之后反推回去还是原来那档，表现为「点自定义没反应，必须先改个数」。
  现在 `config.loud_preset` 记 `预设名 / "custom" / ""`：
  - `""`（老配置没有这个键）才按数值反推，升级用户看到的还是原来那一档；
  - 点预设写名 + 整套参数；点「自定义」只写 `custom`，不动参数；
  - 手动改 `PRESET_KEYS` 里任何一项（目标/范围/上限/跟随）且值真的变了 → 自动写 `custom`，
    同时只挪高亮和说明文字，不整页重绘（否则拖滑块时控件会被拆掉）；
  - `Segment` 现在对「点当前已选中的那一项」也回调：改完参数想点回来重新套用，否则永远点不动。
- **RAW 前必须核对混音格式（v1.7.3）**：`RawPlayer` 按 float32/本机声道/48k 直接 memmove 进
  设备缓冲。以前不看 `GetMixFormat` 的返回值 —— 端点若是 24bit 或 6 声道，声音会直接变调变噪。
  现在解析 `WAVEFORMATEX(TENSIBLE)`（注意 `_pack_=1`，否则 SubFormat 偏移错 4 字节，
  会把 float 误判成非 float）校验 float32/声道/采样率，不匹配就抛错让 `_Out` 回退共享模式。
- **直通也留一道 0 dBFS 软膝**：直通只跳过电平调整，音量/前级仍可能把信号推过满刻度；
  `soft_limit(y, 0.0)` 在 0.8 FS 以下一个采样都不改，超过才平滑压住，比驱动硬削波干净。
- **外部改配置要通知界面重画（v1.7.3）**：托盘勾选、设备守护改 `output_device` 都是核心进程
  写 config.json，UI 进程原来只重载配置不重绘，开关会停在旧样子。现在 UI 端重载后若内容
  真的变了就发一个 `refresh` 命令整页重绘；自己还有未落盘改动时先跳过重载，避免把刚拖的值盖掉。
- **远程桌面会话策略（v1.11.0）**：`session_policy` 取代旧的 `rdp_takeover`。
  - `local_primary`（默认）：`session.should_yield()` 成立（远程桌面会话 / 本机会话被
    挤掉）时，核心启动直接退出、UI 不显示 —— 不抢全局互斥量，界面与声音永远只归
    本机。根治「本机点开界面却跑到远程桌面、本机没声音」：RDP 连接在线重置音频
    端点（设备失效/被占用等错误），旧核心重连失败退出，RDP 会话随后抢走全局锁；旧行为下
    本机双击 exe 只会唤醒远程会话的界面。
  - `independent`（等价旧 `rdp_takeover=True`）：核心/UI 互斥量与事件全部改用会话级
    `Local\` 作用域（`ipc._resolve_name`），本机与远程桌面各跑一套、互不干扰。
  - 老配置 `rdp_takeover: true` 在 `Config.load()` 时自动升级为 `independent`。
  - 引擎 `_rdp_blocked(cfg)` 现在按 `session_policy` 判定：`local_primary` 在远程场景
    暂停（`paused="rdp"`），`independent` 则照常建链接管。
- **设备失效重连（v1.11.0）**：`_supervise` 记录同一错误连续次数；同一错误 30 次
  且退避已达 10 秒档后，把当前设备记为临时忽略并改挑健康设备（只针对
  `AUDCLNT_E_DEVICE_INVALIDATED` = `0x88890004` / 设备消失这类永久性错误；保留用户偏好）。
- **设备被独占（v1.14.11）**：`0x8889000A` 是 `AUDCLNT_E_DEVICE_IN_USE`（端点被其它程序独占，
  如游戏独占耳机），不是永久失效：`is_device_busy()` 识别异常/文本；`_Out` 两端都失败或
  `open_recorder` 全败时抛 `DeviceBusyError`（含槽位与设备名）；`_supervise` 固定 2 秒重试、
  不累计坏设备次数、不触发 `_ignore_failed_devices()`、不切走输出；释放后 `_session` 自动恢复
  并写日志；`main.py` 首次进入时发托盘提示，UI 侧栏悬停显示完整 error 文本。
- **CPU：先测再改（v1.7.2）**：py-spy 采样发现空闲时的开销根本不在算法，而在三处「等」和
  「重复」：① 静音时照样跑完整 DSP 链；② 采集每 2.5ms 醒一次问 WASAPI（一块要醒 4~7 次，
  而每次 `time.sleep` 本身约 40µs CPU）；③ 每次探测默认设备都走 pycaw `GetSpeakers()`→
  `CreateDevice()`，把端点属性表整表读一遍（实测 12.7ms/次）。对应改法：
  - **静音快路径**：连续 0.3s 数字静音后直接送预置零块，跳过下混/去直流/K 加权/测响度/限幅；
    离开时 `reset()` 滤波器与 LUFS，绝不把静音期的陈旧状态带进下一段音乐。
  - **采集按设备周期睡**：第一次轮询为空就睡 `dflt*0.95`，有积压时第一次轮询直接拿到，
    不会累积延迟（实测每块醒 1~2 次）。
  - **播放等整块空间**：`RawPlayer.play` 只在缓冲满时等，且一次睡够，不再 3ms 一醒。
  - **默认设备两段式探测**：先只取端点 id（0.87ms），id 没变就用缓存的名字，换设备才读属性。
  - **会话枚举**直接在默认端点上 `Activate(IAudioSessionManager2)`，省掉同一次 CreateDevice。
  - 帧内能合并的 scipy 调用都合并（`sosfilt/lfilter(axis=0)` 一次处理两声道）、
    下混改成 `n×2` 矩阵乘（17µs → 2.6µs，结果差异 1e-16）。
  - 状态 JSON 内容没变就不写盘（静音时 5 次/秒的原子写毫无意义）；日志超 1MB 自动轮转。
  - **界面也别空重绘**：Tk 的 `itemconfigure` 即使值没变也会标记重绘，`_update_live`
    每 220ms 把所有数值「写」一遍，等于一个什么都不做的窗口白吃 4~5% CPU。现在按
    「上次显示值」缓存，只有真的变化才写；`render()` 时清空缓存。UI 进程 4.8% → 0.3%。
  实测（同一台机器，10ms 缓冲）：静音空闲 8.8% → 3.0%，持续有声 17.4% → 11.7%，
  控制线程 1.39% → 0.15%，界面进程 4.8% → 0.3%；
  输入输出 THD+N 均为 −89.1dB（链路不增加失真）。

---

## 7. 一次「响度均衡 bug 清单」的核查结论（v1.8.1）

按「测量 / 限幅 / 多声道 / 实时 / 平台 / 元数据 / UI / 测试盲区」逐条核对，结论留档，
避免以后重复怀疑同一件事。标 ✅ 的是核查过没问题，标 🔧 的是这次改掉的。

| 项 | 结论 |
|---|---|
| 门控顺序 | ✅ 先绝对 −70 LUFS，再用「过绝对门限后的均值」算相对 −10 LU。与独立参考实现逐块对照，差 0.000 dB。 |
| 400ms 块 + 75% 重叠 | ✅ 不适用：这是**实时短时响度**（滑动窗口，默认 1s），不是离线积分响度；门控逻辑与标准一致。 |
| 短音频 / 纯静音 / 空输入 | ✅ 窗口里没有有效节目时返回 −70；`log10(0)` 进不到公式；喂 1 个采样、5ms、100ms 均无 NaN。 |
| K 加权系数 | 🔧 v1.8.1：改成 BS.1770 的标准双线性设计，48k 下与公布系数表逐位一致（差 9e-16）。原来用 RBJ 近似，中频读数偏低 0.25 dB（1kHz 正弦读 −20.25 而非 −20.0）。系数按采样率现算，44.1/48/96k 读数极差 0.02 dB。 |
| 真峰值 | ✅ 8 点插值（4 点在 fs/4 最坏低估 1.07 dB，8 点 0.20 dB）+ 0.3 dB 内部余量；fs/4 相位 45°、3 倍过载、方波、脉冲全部 ≤ −1 dBTP（4 倍过采样复核）。 |
| 前瞻对齐 | ✅ 输出正好是输入延迟 n 采样（2ms），群延迟一致，不会音画不同步。 |
| AGC 与限幅打架 | ✅ 实测「安静对白 + 每 4 秒一次爆炸」场景：只有 4.3% 的块触发限幅（且都在爆炸上），属于「瞬态兜底」而非长期重压。不加反馈，避免把爆炸的限幅量算到 AGC 头上、反而让对白更小。 |
| dB / 线性混用 | ✅ AGC 在 dB 域做一阶平滑，块内用线性增益斜坡；两处各自自洽，无「先猛后缓」。 |
| 整数格式溢出 | ✅ 不适用：全程 float32；RAW 前先核对设备混音格式，不是 float32/双声道/48k 就退回共享模式（由音频引擎转换并饱和）。 |
| 实时线程 | ✅ 不是 WASAPI 回调架构（独立线程 + 设备缓冲），无锁、无文件 IO、无日志；缓冲不足时丢块并打 gap 标记。 |
| 环形缓冲回绕 | ✅ 不适用：用 WASAPI 的 GetBuffer/ReleaseBuffer，没有自写环形缓冲。 |
| 切歌 / 暂停恢复状态 | ✅ 静音快路径进出都会 reset 滤波器、LUFS 窗口、限幅器前瞻缓冲与增益，不把上一段的陈旧状态带进来。 |
| 启用 / 旁路切换 | 🔧 v1.8.1：直通改成「同一个限幅器、天花板抬到 0 dBTP」。以前直通走另一条没有前瞻的路径，每次切换会吞掉/重复 2ms 音频；现在切换前后时间轴不变（有回归测试）。 |
| 采样率 / 声道变化 | ✅ 由会话重建处理：soundcard 请求 48k 且带 AUTOCONVERT/SRC 标志，端点原生 44.1/96k 也统一在 48k 处理；设备格式变了 RawPlayer 会失败并重连。 |
| 增益更新频率 | ✅ 增益目标每块算一次，但用 120ms / ≥1.2s 的一阶平滑 + 块内线性斜坡，不是阶跃。 |
| 多声道测量 | ✅ **有意在 downmix 之后测**。这是个系统级实时处理器，测的必须就是「将要播出去的信号」：5.1 环绕声内容若改在原始多声道上按 BS.1770 权重测，读数会比实际播放高 3.4 dB（下混把环绕按 −3dB 折进左右，标准权重却是 1.41），结果就是环绕声节目被压得比目标低 3.4 dB。LFE 在下混与测量里都不计（权重 0）。 |
| 平台（Android/iOS/offload/HLS） | ✅ 不适用：只做 Windows 系统级实时处理。独占模式 / ASIO 程序绕过系统混音器，已在「已知边界」写明。 |
| 元数据（ReplayGain/R128 标签） | ✅ 不适用：不写标签、不读标签，没有单位/正负号/专辑聚合问题。 |
| UI 显示 NaN / −Inf | 🔧 v1.8.1：格式化与实时刷新都加了 `isfinite` 兜底，非有限值显示「—」；状态字段缺失/None 也不会再让刷新链断掉。 |
| UI 增益精度 | ✅ `%+.1f dB`，−0.4 dB 不会显示成 0 dB。 |

---

### v1.8.2 核查补记（控制层与 UI）

- **`_poll` 必须 try/finally**：`after(220)` 在函数末尾才排，中间任何一次异常都会让界面永久停止刷新。包装成 `_poll` + `_poll_once`，`finally` 里排下一次。
- **配置要按键合并**：两个进程（核心 / 界面）各持完整快照，整份覆盖会抹掉对方刚改的值（守护改的 `output_device` 被界面关窗覆盖）。`Config` 记录 `_dirty_keys`，保存时只把这些键合并进磁盘最新内容；读取按 `DEFAULTS` 类型校验。
- **保存失败不能清 dirty**：先清标记再写盘 = 一次瞬时失败永久丢改动。
- **画布内嵌控件要自己销毁**：`canvas.delete("all")` 不销毁 `create_window` 里的 Tk 控件，`Painter._track()` 登记、`render()` 开头 `destroy()`。
- **自动静音只接管真正改过的会话**：`_orig` 只在第一次 `SetMasterVolume` 前记录；用户手动改音量（raw 与上次写入差 >0.05）以新值为准；前台判定加 PID，UWP 宿主在前台时不执行后台静音。
- **退出时在控制线程里 restore**：COM 会话对象属于创建它的线程，主线程跨线程调用会 `RPC_E_WRONG_THREAD` 被吞，留下 0 音量。

## 8. 构建与验证

```bash
# 环境：Python 3.15，依赖 numpy/soundcard/pycaw/comtypes/psutil/pystray/Pillow
# 语法与守卫
python -m py_compile *.py
python verify_engine.py          # 改 engine.py 后必跑
python verify_rdp.py             # 改 session/远程桌面相关逻辑后必跑（不碰真实设备）
python verify_preset.py          # 预设/自定义模式（含真实点击命中）
python verify_loudness.py        # 门控测量 vs 独立参考实现、静音不拉低
python verify_limiter.py         # 真峰值天花板、无过冲、块边界连续
python verify_audio.py           # 端到端：RAW 格式、THD、输出写空
python verify_agc.py             # 端到端行为：弱信号不提升 / 偏轻提到目标 / 过响被压
python _ui_audit.py 940x790 900x760   # 界面越界审计（两档尺寸都必须是 0）

# 打包（onefile，必须 --clean 否则秒过不更新 exe）
python -m PyInstaller 音频均衡器.spec --noconfirm --clean

# 部署：先停旧进程，再复制 dist/音频均衡器.exe 到上级目录
```

常用诊断脚本：`_tone_shot.py`（播音+截图）、`_shot_live.py`（截运行窗口）、
`_verify_novol.py`（验证不改系统音量）、`_test_nav.py`（模拟导航点击）。
测试音链路：源码引擎 + tap 钩子量输入/输出峰值，实测振幅 0.2 音源经各滑块位置的增益。

---

## 9. 已知边界

- 独占模式或 ASIO 输出的程序绕过系统混音器，管不到。
- 默认全部程序统一处理；v1.10.16 起可按程序单独提升（100~150%，进程级回环）与前台自动换音效，见文末补记。
- 进程级回环需 Windows 10 build ≥ 20348（实际 Win11 / Server 2022）；不支持时「程序增强」自动降级不生效。
- 托盘图标若显示为 pystray 默认羽毛，是 Windows 按旧 ID 缓存的结果——换 ID 后一般自动刷新，
  顽固时重启资源管理器或注销一次即可。

### v1.8.3 核查补记（配置一致性与静音恢复）

- **`Config.save()` 的语义**：没有脏键（`_dirty_keys` 为空）时**直接返回、不写盘**。
  核心进程和界面进程各持一份完整快照，核心退出时的 `save_now()` 以前会把界面运行中改好的
  目标响度 / 增益 / 名单整份覆盖回启动值 —— 这是「运行中调好、重启又变」的根因。
  有脏键时先读磁盘最新内容，只覆盖自己改过的键，其余以磁盘为准。
- **`Muter._orig` 的值类型是三元组 `(原音量, pid, 进程名)`**。会话标识（InstanceIdentifier）
  会随进程重开 / 音频引擎重建而变化，只按标识记会导致「压低过一次就永远恢复不了」。
  `_orig_key()` 先按标识找，找不到再按 pid + 进程名迁移到新标识。
- 会话暂时不在枚举里（程序暂停出声）时**不要立刻丢弃 `_orig`**：`_pid_alive()` 为真就保留，
  等会话回来再还原；进程已经退出才清理。
- `restore()` 与 `tick()` 统一走 `_orig_key()`；关闭总开关的判断是 `if self._vol or self._orig`
  （只看 `_vol` 会漏掉标识变化后只剩 `_orig` 的情况）。
- **渐变系数按真实 dt 算**：`alpha = 1 - exp(-dt/tau)`，`_last_tick` 初值是 `None`，
  第一拍只记录时间不改变音量。以前按固定 0.3 秒估算，300ms 实际要 0.9 秒。
- 界面名单：显示、添加、恢复默认都 `sorted(key=str.lower)`；删除用 listbox 里的名字集合，
  不再用索引（显示顺序和配置顺序可以不同）。
- 回归：`verify_persist.py`（配置 11 项 + 静音 8 项）、`_audit_buttons.py`（25 项）。

### v1.8.3 第二轮代码核对补记

- **`Muter.tick` 的前台分支**：`target = base * fg_vol`，`base` 是该会话记录的原始音量
  （没有记录时用当前音量）。以前 `target = fg_vol`（默认 1.0），会把用户手动调到 30%
  的程序硬拉回 100%。同理，如果算出来的 target 与当前值只差 ≤0.005，**不要记录 `_orig`**
  直接放手——否则退出时反而会去动一个本来没被接管的程序。
- `_orig_key()` 迁移后要把新键补进 `seen`，否则 tick 末尾的 `_vol` 清理会把它当「本轮没见过」删掉。
- **`Config.load()` 跳过 `_dirty_keys`**：本进程还没落盘的改动优先，避免热重载把
  设备守护刚设好的 `output_device` 盖回磁盘旧值。
- `_on_autostart` 失败时 `after(10, self.render)`：开关视觉已经翻过去，不重画会一直显示错的状态。
- 回归：`verify_persist.py` 扩到 25 项（新增前台音量 4 项、热重载 2 项）。

### v1.8.4 补记：原音量不能是 0

- `Muter._orig` 的值是「接管前音量」。**0 绝对不能当原值**：它多半是我们自己压下去的。
  把 0 记成原值后，前台分支 `target = base * fg_vol` 算出 0，而 `abs(target-raw) <= 0.005`
  又会直接放手，于是「模拟器在前台也没声音」，退出程序也不恢复。
  统一走 `_user_vol(raw)`：NaN / 取不到 / `<= 0.01` 一律按 1.0。
- **原音量跨重启保留**：`mute_state.json`（与 config 同目录）存 `{进程名: 原音量}`，
  tick 里最多 5 秒写一次、内容不变不写；`_remember()` 以已写内容为底合并，
  不要整份覆盖（`restore()` 会清空 `_orig`，覆盖会把记录写没）。
- 启动/运行中若「名单里的程序」当前音量为 0 且状态文件里有记录 → 用记录值补一条 `_orig`
  （只在 raw ≈ 0 时补，避免把过时值当成当前意图）；前台分支在没有记录时也走 `_user_vol(raw)`，
  保证切到前台一定有声。
- 记住：早期 `restore()` 也用 `_user_vol()`，否则退出时会把 0 又写回去。

### v1.14.0 补记（H7：区分「我们压的 0」与「用户手动 0」）

- `_user_vol()` 只用于**首次接管**时把歧义 0 兜成 1.0（崩溃自愈优先）；
  `_user_intent()` 用于用户明确改过的音量与状态文件里的基线，**0 是合法值**。
- `mute_state.json` 现在写 `{"volumes": {...}, "pressed": [...]}`:
  `volumes` 是用户基线（可为 0），`pressed` 是当前正被我们压在后台的程序名。
- 崩溃恢复仅对 `pressed` 中的程序（或旧版无 `pressed` 字段的状态文件）生效；
  前台未被接管期间检测到用户手动改音量（`raw` 与上次写入值 `_vol[key]` 相差 >0.05）
  立即更新 `_orig`、`_saved` 并落盘。因此手动 0 → 后台 → 回前台不会弹回旧值，
  同时 CRH-01（后台压低态强杀 → 重启 → 前台还原）仍按基线还原。

### v1.8.5 补记：静音规则收敛 + 单程序前台音量

- 规则只剩「名单程序在后台时静音自己」。`mute_others_in_game` 已从 `DEFAULTS` 删除
  （旧配置里的同名字段加载时被丢弃），`tick()` 里不再有「游戏在前台就把其它程序压低」的分支。
- 新增 `mute_force_fg`（默认 False）：True → 前台 `target = 该程序前台音量`（丢弃用户手动音量）；
  False → `target = 用户原音量 × 该程序前台音量`。注意 **0 是合法值**（前台也静音），
  不要拿 `or` 取默认值，否则 0 会被当成「没设」。
- 新增 `mute_fg_map` / `mute_note_map`（都是 `{进程名小写: 值}`）。`fg_for()` 取单程序音量，
  非数字 / 越界回落 `mute_fg_volume`；`mute_note_map` 只影响显示。
- 界面：规则卡三行（启用 / 挂机静音 / 丢弃手动音量）、音量卡三字段、名单每行
  「进程名 · 是什么程序 · 前台音量%」；选中一行后可单独设音量 / 写备注 / 用默认值。
- **`_rows` 存原始进程名**：列表框里显示的是带说明的整行，删除必须按 `_rows[i]` 取，
  否则 `picked` 里是整行文本，`mute_games` 一条都匹配不上（删不掉）。
- 列表高度按 Tk 实际行高算：`_list_metrics()` 用 `height=1/2` 的 `winfo_reqheight()`
  探出 `(row_px, base_px)`，`list_h = base_px + rows*row_px`；直接按剩余空间给像素高度
  会把最后一行切成半个。
- 新增 `procdesc.py`：进程名 → `FileDescription`（退回 `ProductName` → exe 所在目录名），
  20 秒缓存；再把「见过的 exe 路径 + 说明」写进 `procdesc_cache.json`（与 config 同目录），
  程序没启动时也能显示它是什么（最多 5 分钟写一次盘）；`FileDescription` 通常才是「MuMu模拟器」这种友好名，`ProductName` 常是
  「Microsoft® Windows® Operating System」这类通用串。**备注优先于自动识别**。
- 回归：`verify_persist.py` 44 项（单程序音量 3 / 强制模式 4 / 只剩一条规则 4）；
  `_audit_buttons.py` 33 项（备注、用默认值、强制开关、删除按原始名、行内百分比）。

### v1.8.6 补记：名单表格化 + 两个「看着生效其实没有」的坑

- 名单从纯文本行改成表格观感：斑马纹 `Listbox.itemconfig(background=...)`、`<Motion>` 悬停
  高亮（`_hover_row`）、百分比右对齐成列。右对齐不能用字符数补空格（中英文宽度差很多），
  必须 `ui_kit.text_width()` 量出实际宽度再算补几个空格。
- **没选中时拖前台音量滑块**：以前只弹一句提示，滑块却停在拖到的位置，看起来像设好了。
  现在 `_on_pick_fg` 发现没选中就 `after(30, self._sync_pick)` 弹回真实值。
- **删除程序**：`_del_game` 同时把 `mute_fg_map` / `mute_note_map` 里对应的键删掉，
  否则删掉的程序会在配置里留下永远用不到的条目。
- 选中项设置放进淡色面板（`theme.alpha_on(accent, card2, 0.07)`），和列表在视觉上分开；
  面板高度固定 92px，`foot_h=132`，所以列表行数不变。
- `_list_metrics()` 结果按 Tk `scaling` 缓存到类属性，重绘不再每次都建两个探针 Listbox。
- 空名单显示一行提示（不是空白的白框），`_rows` 保持为空，避免选中/删除拿到假名字。
- 回归：`_audit_buttons.py` 39 项（新增空名单、没选中拖滑块不写盘、删除清配置、百分比成列）。

### v1.8.7 补记：名单滚动 / 识别开销

- **改单程序音量后列表跳回顶部**：`_fill_list()` 是「全删全插」，Tk 的 Listbox 在 `delete(0,'end')`
  之后视图一定回到第一行。用户正看着第 15 行、拖完滑块一刷新就跳回顶部，很难继续操作。
  现在先记 `lb.yview()[0]`，插完再 `yview_moveto()` 还原；选中项仍按名字保留。
- **名单没有滚动条看不出还有内容**：`p.listbox()` 是裸 Listbox，20 个程序只露 10 行，没有任何
  「下面还有」的提示。加了 4px 的自绘轨道 + 滑块（`_list_rail()` / `_on_list_scroll()`，
  接 `yscrollcommand`），放得下时自动隐藏；不引原生 `tk.Scrollbar`，免得破坏卡片圆角。
- **识别说明只在需要时查**：`procdesc._scan(wanted)` 以前对本机所有进程读 exe 版本资源
  （每个进程一次 `GetFileVersionInfo`，两百个进程能卡一两百毫秒，还是在 UI 线程）。
  现在只查名单里的名字；`_cache["scanned"]` 记住这一轮扫过谁，没在运行的程序不会被反复重扫。
- **`describe()` 抛异常不再把名单清空**：以前整段 `try` 一起兜底，识别失败 = 列表空白；
  现在单独兜底，识别不出就只显示进程名。
- **关掉再打开自动静音会「啪」一下**：`tick()` 在 `mute_enabled=False` 时提前返回且不更新
  `_last_tick`，重新开启时 `dt` 是关掉的整段时间、被夹到 1 秒上限 → 一帧到位。现在关闭期间
  也续上时间戳，恢复时按设定的渐变时长走。
- 添加程序允许直接粘 exe 路径（自动取文件名）；识别不到的会提示「启动后会自动识别」，
  输入框右侧加了「例：MuMuPlayer.exe」。
- 回归：`_audit_buttons.py` 39 项、`verify_persist.py` 44 项、`_ui_audit.py` 两档尺寸 0 越界。

### v1.8.8 补记：启动/恢复时「音量先大一下」

- 现象：打开程序（或游戏刚开始出声）时，音量会明显偏大一瞬间，随后自己回到正常。
- 根因在增益升温策略，不在限幅也不在静音：`state["gain"]` 启动为 0 dB，且
  `state["warm"] < 0.4` 期间把 `desired` 强制成 0（担心测量窗口没填满时误判）。
  多数内容在 -12 LUFS 上下、目标 -18 LUFS，稳态要压 -6 ~ -8 dB，于是开头 0.4 秒
  原样放 0 dB（响一倍），再用 120ms attack 压下来 —— 就是「偏大一下」。
  静音快路径退出时同样把 gain 归零，所以每次「静音→有声」都会重演一次。
- 改法（`engine.agc_step()` + 两处静音切换）：
  1) 升温期只允许压、不允许提：`desired = min(0.0, desired)`，不再整段置 0；
  2) 启动 / 静音恢复时 `gain` 只保留衰减部分（`min(0, gain)`）并置 `state["fresh"]`，
     第一段有声音频若要衰减就直接落位（块内线性过渡，无台阶），要提升仍走慢释放；
  3) `apply_gain_ramp` 不变，仍按样本线性过渡。
- 实测包络（-12 LUFS 内容，10ms 块）：旧策略第 1 块 0.0 dB、0.5 秒才 -3.8 dB；
  新策略第 1 块 -5.5 dB、0.5 秒 -6.0 dB（稳态），过冲 0.5 dB，人耳不可闻。
- 回归：新增 `verify_gainstart.py`（7 项，不连设备）；`verify_engine/loudness/limiter/preset/persist` 全绿。

### v1.8.9 补记：换设备、毛玻璃时效、跨进程锁

- **换设备不生效**（用户反馈）：三个可能的吞掉点一起修。
  1) UI `_apply_device` 原来只 `config.update()` 就返回，靠 0.4 秒自动保存 + 核心 mtime 轮询；
     现在 `save_now()` 立刻落盘并 `ipc.set_event(EV_RELOAD)`。核心 `control_loop` 新增 `reload_evt`，
     收到就重连并写日志 —— 不依赖 mtime（核心自己写配置的那 0.4 秒里 `load()` 会跳过脏键）。
  2) `gui._follow_config()` 原来拿「控件值 vs 配置值」比对，用户刚选、还没写盘时会被 220ms 的
     轮询改回旧值。改成只在「配置值本身变了」时同步（`_cfg_out_seen` / `_cfg_in_seen`）。
  3) `engine._pick_output()` 配的设备枚举不到时静默回退到别的设备。现在写 `status["device_warning"]`，
     UI 弹脚注、核心写日志。逻辑名比较统一 `strip().lower()`。
- 日志新增「音频输出设备：X」「设备提示：X」，下次再出现「还在用旧设备」可直接定位。
- **毛玻璃**：`_capture_glass` 加 `all_screens=True`（副屏/负坐标不再黑块）；`_on_root_configure`
  在位置/尺寸变化后 380ms 重抓（`-alpha 0.01` 让出画面 → 抓 → 恢复 → 只换背景层，不重建页面）。
  `_draw_glass` 复用同一个背景图元（`_bg_id`），否则每次加图都会盖住整页。
  `apply_theme` 故意不重抓（窗口可见时抓到的全是自己）。
- **亚克力口径统一**：`apply_acrylic` 固定 `alpha=1.0`。整窗半透明会让 Tk 把文字一起变灰，
  模糊由抓屏层负责；`theme.py` 顶部注释改成与实现一致，别再写成「必须半透明」。
- **配置跨进程锁**：`config._file_lock()` 用 `msvcrt.locking` 锁 `config.json.lock`，包住
  「读盘 → 合并 → 原子替换」。以前两个进程各持快照，后写的整份覆盖前一个（换好设备又变回去）。
- **退出还原**：`Muter.restore(rebind=False)` —— `rebind=True` 先重新枚举（退出兜底在新线程调用，
  跨线程用旧 STA 对象只会 RPC_E_WRONG_THREAD）。还原成功一条才 pop 一条，失败留着下轮再试；
  `main` 不再在主线程调 `restore()`，改成 `pending_restore()` 判断 + 新线程重试。
- **静音名单删除后的还原**：`tick()` 里 `_saved` 复活不再要求「还在名单里」（删名单时核心可能没在跑）。
- **外观**：新增 `ui_theme`（auto/light/dark），关于页分段控件；`_poll_once` 只在 auto 时跟随系统。
- **对比度**：DARK dim `#6f7887`→`#8a93a1`、on_accent 白→`#0b1020`；LIGHT dim `#98a0ae`→`#6b7382`、
  sub→`#575f6d`、accent→`#2662ef`。正文/小字全部 ≥4.5:1（脚本断言）。
- 其他：`theme.system_dark()` 失败时沿用上次值；`_win10_blur` / 事件等待补 `argtypes`（64 位句柄截断）；
  `_poll` 异常写日志（限频 30s）；`_list_metrics` 缓存键加 DPI。
- 回归：新增 `verify_device_switch.py`（32 项：并发保存、无名单还原、部分失败保留、找不到设备提示、
  界面不被轮询改回、外观切换、读注册表失败、配色对比度）；`verify_*` 全绿，按钮 39 项 / 布局两档 0 越界。

### v1.8.10 补记：常见场景复查

按「新装 → 日常 → 换设备 → 设备不见了 → 退出」过了一遍，补掉 6 处：

- **空配置监听错端点（会完全没声音）**：`_pick_input` 无配置时按名字找 "cable input"，而机器上
  常常同时存在 `CABLE Input` 与 `CABLE In 16ch` 两个端点。系统默认输出是后者时，引擎会去监听
  前者那个空端点 —— 程序在跑、开关都生效、就是没声音。现在无配置时优先取
  `device_guard.current_default()` 的端点（是虚拟声卡时）。
- **`find_loopback` 从精确 `==` 改成归一化（strip/lower）+ 子串兜底**：驱动更新/本地化后名字多一个
  空格就报「不支持回环采集」。
- **自动选中的设备写回配置**：`_session()` 里若 `input_device` / `output_device` 为空，把本次真正
  选中的写回。否则界面下拉框空白、每次重连都可能换设备。
- **设备回来自动切回**：`control_loop` 在设备列表发生变化、且配置里的输出设备重新出现在列表里
  （蓝牙重连/耳机插回）、当前实际输出不是它时，主动 `request_reload()`（8 秒防抖）。
- **`Muter._remember` 新增条目立刻落盘**：值变化仍 5 秒节流，但「第一次压某程序」必须立刻写，
  否则刚压下就被强杀，重启后没依据还原。
- **配置损坏先备份**：`Config.load` 失败时复制成 `config.json.corrupt-<时间>.bak`，界面脚注提示，
  避免下一次保存用默认值把原件覆盖。
- 另外：UI 里 `engine.request_reload()` 是只读代理的空实现，`_on_winvol` / `_apply_block` 原来
  等于什么都没做，全靠 mtime 兜底；现在统一走 `_reload_engine()`（save_now + EV_RELOAD）。
  `render()` 里把 `m_default` / `m_actual` / `m_lat` 的 item id 清空，避免切页后写到别的图元上。
- 设备页右下角新增「实际输出：X（RAW / 共享模式）」，配置与实际不一致时不用靠听。
- 回归：`verify_device_switch.py` 扩到 40 项（含空配置端点、回环名字容错、配置损坏备份、
  静音记录立即落盘）。

### v1.8.11 补记：按审查清单逐条修（设备/重连/静音接缝/配置竞态）

一、**设备匹配加端点 ID**（`engine.match_device`）

- 顺序：名字完全一致 → `output_device_id` / `input_device_id` → 名字子串。
  名字优先是因为界面只给得出名字（设备列表来自状态文件），用户选的是名字；
  ID 只做兜底（蓝牙重连后变成「XXX (2)」、系统里改过名）。
- 靠 ID 认出来时（`_out_how == "id"`），`_remember_devices()` 顺手把配置里的旧名字改对，
  否则界面一直显示那个已经不存在的名字。
- 界面换设备会把对应的 `*_device_id` 清空、由核心在真正选中后写回：留着旧 ID 的话，
  新名字万一还没枚举出来，引擎会顺着旧 ID 退回上一台设备（又变成「换了却还在旧设备」）。
- `device_guard` 切默认输出时同样写 `output_device_id=""`。
- 已知限制：两块同名设备在下拉框里长得一样，只能选到第一个（要解决得把 ID 一起传给界面）。

二、**「自动写回」不再盖掉用户的设备选择**（`Config._dirty_base`）

- 每个脏键记下「变脏之前的值」。落盘时若磁盘上的值≠基线，说明别的进程在这之后改过，
  以磁盘为准、不覆盖；被丢弃的键把内存也改成磁盘值（否则下一轮轮询又写回去）。
- `set(force=True)` / `update(force=True)` 给「用户当面点的」用（`_apply_device`）：
  无条件覆盖。否则用户刚选 B、核心 0.2 秒前刚写 C，B 会被判成过期而丢掉。
- 名字与 ID 成对处理：名字被判成冲突时 ID 也以磁盘为准，避免「名字是 B、ID 还是 A」错配。

三、**每场会话一个停止信号**（`Engine._session`）

- 以前全生命周期共用一个 `_stop`，重连时 `clear()` 会让上一场没退干净的采集/播放线程复活，
  它们手里的 `_Out` 还是旧设备 → 新旧设备同时出声。现在 `_session()` 新建 `Event`，
  闭包捕获它，旧线程持有的永远是「已停止」的那个。
- 监督线程另用 `_wake`（`stop()` 置位）来打断 0.5~10 秒的退避等待，不再碰会话信号。

四、**静音恢复的接缝**（`engine` 播放循环）

- 离开静音快路径时 `guard.reset()`：块边界平滑器记着静音前那一块的尾部电平，
  不复位就会从那个早已消失的电平淡入 —— 听感是恢复瞬间「噗」一下。进入快路径也复位。

五、**其他**

- 设备列表轮询 15s → 4s（热插拔切回更快）。
- UI 判活 6s → 15s（核心枚举设备忙 2-3 秒时界面不会自己关掉）。
  v1.14.1 修复 H9：Qt 版 `_poll()` 原先只在 `read_status()` 为空时才查 `status_age()`，
  状态文件残留时核心卡死/退出界面仍显示冻结状态；现改为与 Tk 版一致的无条件检查
  （`age > 15` 且过启动宽限期即 `close()`）。
- `AudioUtilities.GetAllDevices(data_flow=EDataFlow.eRender)`：`_healthy_names`、`_release_target`、
  `_fallback_virtual` 都只看渲染端点，避免把「CABLE Output」（采集端）当默认输出。
- `window_size` 校验（`config.window_size_ok`）：非法值退回 940x790，`load()` 记提示，
  `gui` 建窗时再校验一次（TclError 会让界面完全起不来）。
- 删掉 `dsp.Biquad` / `dsp.VoiceEnhancer`（269 行死代码）：本程序是响度均衡，不是多段频率 EQ。
- 文案对齐实现：直通仍受「处理前降低 / 系统音量」影响；「范围内不动」改为「不再调增益」；
  关于页不再写「让其它程序让路」（该功能已删）。
- 回归：`verify_persist` 65 项（新增基线冲突 ×4、force 覆盖 ×3、window_size ×15）、
  `verify_device_switch` 51 项（新增设备匹配 ×11、停止信号 ×2），
  `verify_gainstart/engine/limiter/loudness/rdp/preset` 全绿，按钮 39 项、布局两档 0 越界。

### v1.9.0：十段图形均衡（新功能）

需求：`音量均衡器` 名字里有「均衡」，但之前只有响度（宽带增益），没有频率均衡；
上一轮还删掉了没人调用的 `VoiceEnhancer`。这次按「10 段 ISO / 独立导航页 / 四档预设」实现。

- **DSP**（`dsp.GraphicEQ`）：十级 RBJ peaking biquad 级联，Q=1.41（约一个倍频程），
  单段 ±12 dB。三个必须做对的点：
  1) 保留 `lfilter` 的 `zi`：不保留就是每块从零状态启动，块首有瞬态（持续「噗噗」）；
  2) 增益先做 80 ms 一阶平滑、再重算系数：否则拖动即阶跃，系数突变会爆音；
  3) 全段平直时整个跳过（零开销），进出直通时 `reset()` 状态。
  实测 1 kHz 单段 +6 dB 实测 +6.00 dB，相邻频段 <0.5 dB；10 ms 块 0.12 ms（单核 1.2%）。
- **顺序**：`去直流 → EQ → 量响度 → AGC → 限幅`。测量必须在 EQ 之后，
  否则低频提升会被 AGC 当成"变响了"整体压回去（用户感知是「EQ 一开就变小」）。
- **配置**：`eq_enabled`（默认 False）、`eq_gains`（10 个 dB，`_norm_eq_gains` 规整
  长度/类型/范围）、`eq_preset`（名 / "custom" / ""=按数值反推）。
- **界面**：导航新增「频率均衡」（5 项，92+5×46=322，仍不挤）；新增 `ui_kit.VSlider`
  （竖直推子，旋钮必须有描边 —— 浅色主题下纯白旋钮在卡片上等于看不见）；
  `Toggle.set_on()` 供「拖推子自动启用」时同步开关外观；数值只在非 0 时显示，平直时整行干净。
- **验证**：新增 `verify_eq.py` 39 项（频响/直通/块边界/平滑/发散/配置规整/界面预设与推子）；
  `_ui_audit` 与 `_shot_pages` 加入 eq 页，940x790 与 900x760 均 0 越界；按钮审计 40 项。
- 已知取舍：十段是固定频点，没有 Q/频率可调；不做频谱曲线叠加（横轴按段等距排布，
  不是对数频率轴，画曲线会与推子位置对不上）。

### v1.9.0 复核 → v1.9.1

按「再核查一下 bug」做了一轮针对新代码的核查（静态审 + 整链仿真 + 真实鼠标事件模拟）。

- **整链仿真**（去直流 → EQ → 测响度 → AGC → 限幅，-9 dBFS 粉噪）：
  平直 -21.7 LUFS / 人声 -20.2 / 全段 +12 → -6.7，输出峰值 -1.30 dBFS、限幅 GR 1.7~16.4 dB、
  无 NaN；性能增量 0.145 ms / 15ms 块 ≈ 1.0% 单核；44.1k/96k 下 16k 段仍 +6.00 dB。
- **真实鼠标事件**（press/B1-Motion/release）：拖动中不重绘（图元数不变）、配置实时写入、
  自动启用、松手落盘、拖出轨道被夹在 ±12。
- **发现并修掉 4 处**：
  1. `_on_eq_preset` 用 `after(10, render)` 整页重绘：会闪、且切页后重绘落在新页面上。
     改为就地更新（`_sync_eq_widgets`：推子 + 数值 + 高亮 + 开关 + 说明），并给其余三处
     延迟重绘加 `_render_same_page` 保护（只在本页才画）。
  2. EQ 页没有说明「直通时 EQ 不生效」—— 用户会以为坏了。脚注按 未启用/已启用/直通 三态提示。
  3. 静音快路径期间改 EQ，恢复时 `reset()` 落在静音前的旧目标上（最多 80ms 音色不对）。
     两个快路径进出口都先 `set_targets` 再 `reset`。
  4. 拖到别的窗口松手时可能收不到 ButtonRelease，`_active` 残留 → 鼠标一动继续改值。
     加 `<FocusOut>` 清理 `_active`。
- 回归：`verify_eq` 扩到 46 项（新增「点预设不重绘」「跨页不重置下拉框」「脚注三态」）；
  `_audit_buttons` 连跑 14 次全过（此前出现过一次 38/2 的偶发失败，改后再未复现）；
  其余 verify_* 与两档布局审计全绿。

## v1.9.2 补记：关于页补齐、输入框占位、清理孤立设置

- **关于页与事实不符**：v1.9.0 加了频率均衡，但「关于」仍写「一个程序做两件事」，
  只列响度/静音。改成「三件事」，三条说明压成单行（响度/频率/自动静音），
  卡片高度仍是 258，后续两张卡不用挪。README/PROJECT 的一句话简介同步改成
  「响度均衡 + 十段频率均衡 + 自动静音」；`使用说明.txt` 开头同样改。
- **`ui_kit.Painter.entry(placeholder=...)`**：Tk Entry 没有占位符，用一个同位置的
  `tk.Label` 盖在上面；点标签聚焦输入框，聚焦或有内容时隐藏，`var` 的 write 回调
  同步显隐。注意：`var_newgame` 跨页复用，每次重绘 `trace_add` 会累积，先
  `trace_remove` 上一轮的 id（存在 `var._ph_trace`）。标签也要 `_track()`，
  否则每次重绘留在 Tcl 里。
- 静音页：添加框 202→262 并用占位「进程名，或粘贴 exe 路径」；备注框占位「备注（可选）」；
  删掉原来 x+512 的「例：MuMuPlayer.exe」（会顶到内容区右边界），改成右对齐的
  「可直接粘贴 exe 路径（自动取文件名）」。
- **`_reset_games()` 清理孤立设置**：恢复默认名单等于移除所有自定义程序，
  但以前只改 `mute_games`，`mute_fg_map` / `mute_note_map` 里它们的键会永远留着。
  现在与 `_del_game()` 对齐，按新名单的小写集合删掉多余键。
- 回归：`verify_mute_ui_192.py`（8 项：两个占位提示、空/有值显隐、名单恢复、
  孤立键清理、默认项设置保留）；`_ui_audit` 940x790/900x760 均 0；
  其余 verify_* 全绿。

## v1.9.3 补记：界面改版 + 配置未知键检查

- **侧栏**：品牌块下加分隔线；导航项加 `ui_kit.icon` 线描图标（loudness / eq / mute /
  device / about / theme 六种形状，只用 canvas 图元画，换主题只换 fill）；选中态用
  `pal["nav_active"]` 圆角底 + 左侧 3px accent 竖条；悬停另有一层 `nav_hover` 底，
  `_side_motion` 只 `coords` + `state` 挪那张隐藏图，**不重绘整栏**（重绘会打断正在拖的东西）。
  底部加「主题：跟随系统」胶囊，点一下 auto → light → dark 循环（`_cycle_theme`）。
- **卡片 / 排版**：`Painter.card()` 加 `shadow=True`（偏移 3px、半径 +1 的压黑圆角图）；
  页面标题 20px、`Painter.section()` 标题 12px；浅色调色板：bg `#e9edf5`、
  card `#fcfeff`（不再纯白）、line `#e2e8f2`、sidebar `#e5e9f2`；深色 bg `#171a21`、
  card `#212630`、sidebar `#1b1f26`。
- **配置未知键**：`Config._note_unknown()` 在 `set()` / `update()` 里检查键是否在
  `DEFAULTS`，不在就记进 `self.unknown_keys` 并 `logging.warning`。这些键会被写进磁盘，
  但 `load()` 不认识就丢掉 ——「改了，重启又变回去」的典型成因。`verify_persist.py`
  第 22 节覆盖。
- 回归：`_ui_audit.py 940x790 900x760` 全 0 越界；`_audit_buttons.py` 40 项全过；
  `verify_eq` 46 / `verify_preset` / `verify_mute_ui_192` / `verify_rdp` / `verify_persist` 68 全过。

## v1.9.4 补记：自绘标题栏 / 深色文字 / 间距

- **`chrome.py`**：子类化窗口过程去掉非客户区（`WM_NCCALCSIZE` 把 rgrc[0] 抄成
  窗口矩形再返回 0），`WM_NCHITTEST` 把顶部 56px 报 `HTCAPTION`、四周 6px 报
  `HTLEFT/HTTOP/…`、窗口按钮矩形报 `HTCLIENT`。这样拖动、双击最大化、Aero Snap、
  原生缩放全部保留，程序不需要自己算拖动和缩放。
  - 两个必须踩过的坑：① 只 `return 0` 不抄 rgrc，标题栏不会消失；
    ② 子类化后要 `SetWindowPos(SWP_FRAMECHANGED)` 才会重新算非客户区。
  - `overrideredirect(True)` 不能用：那样窗口不能拖、不能缩放、不进任务栏。
  - Tk 的边框账本是错的（客户区比请求值大 18x47）：不要去改 Tk 的几何，
    而是**存盘时减掉这个固定偏差**（`_save_size()`），否则每次启动窗口都会大一圈。
  - 窗口按钮画在 body 画布上，登记命中矩形时要把 `SIDE_W` 加回去（客户区坐标）。
- **深色调色板**：`sub` `#9aa3b2 → #adb7c6`、`dim` `#8a93a1 → #9aa4b4`。
- **间距**：响度页预设卡 92 → 104（标题 +24 / 分段 +46 / 说明 +88），
  静音页规则卡 180 → 196（行距 50、说明 +22），名单卡 `foot_h` 132 → 136（按钮不再压出卡片）。
- **侧栏悬停**：`_nav_hover` 在导航项之前创建，天然压在文字下面；**不要 `tag_raise`**。
- 回归：新增 `verify_chrome.py`（16 项：客户区 == 窗口、命中测试、尺寸不漂）；
  `_ui_audit` 940x790 与 900x760 均 0 越界（阴影图打 `shadow` 标记，不计入越界）。

## v1.10.0：界面迁移到 PySide6（与更新器共用组件库）

### 怎么搬的
- 更新器的 `theme.py` / `widgets.py` / `backdrop.py` 复制到 `ui_qt/`，改名
  `qt_theme` / `qt_widgets` / `qt_backdrop` —— **不能沿用原名**：项目根目录已有 Tk 版
  `theme.py`，同名模块会让 `import theme` 随机拿到其中一个。包内一律相对导入
  （`from .qt_theme import ...`），入口只有 `ui_main` 与 `_shot_qt.py` 从包外引入。
- `qt_widgets` 里只去掉了对更新器 `core` 的依赖（`INSTALL_MODE_LABELS/SHORT` 两个
  常量，音频用不到程序行），其余原样保留，方便以后把上游的控件改进同步回来。
- 版本号与预设表抽到 `presets.py`：两套界面读同一份，避免「预设改一处漏一处」。

### 给步进器加的三个钩子
`NumberStepper` 内部按整数存值、绘制时写死 `f"{self._value}{self._suffix}"`。
浮点参数（目标响度 −18.0、限幅 −1.0 dBTP…）要复用它的绘制，就得有钩子。现在它暴露
`_text()` / `_edit_text()` / `_parse()` 三个可覆写方法，`FloatStepper` 只覆盖这三个、
用 `scale` 放大存放，绘制代码一行没复制。

### 三个布局坑
1. **QScrollArea 的 stretch 不能给 0**：`outer.addWidget(area, 0)` 时内容少的页面
   （关于页）会被垂直居中，顶部空一大片。必须 `1`。
2. **`addStretch` 要加在 `_build()` 之后**：加在基类构造里，后面 `addWidget` 的卡片
   全排在 stretch 下面，等于把内容推到中间。
3. **两列卡片不会自动等高**：`SettingRow` 默认垂直 `Fixed`，说明文字行数不同就一高一矮。
   `_two()` 里改成 `Preferred`，让 `QBoxLayout` 按较高的那张拉齐。

### 自绘控件的调色板字段
音频这套 `Palette` 里没有 `on_accent`，对应字段是 `accent_on`；`surface()` 已经返回
`QColor`，不要再套 `qc()`。图标码点补了 `volume E767 / eq E9E9 / mute E74F / audio E8D6`
（Fluent Icons 与 MDL2 都有）；`palette` 那个码点在部分系统上显示成一条竖线，关于页改用
`moon`。

### 回归
- 新增 `verify_qt_ui.py`：44 项，覆盖五页构建、开关/预设/推子/下拉/名单的配置写入、
  预设自动落「自定义」、假状态喂给 `sync()` 不抛异常、关窗保存尺寸。
- 引擎与 Tk 侧：`verify_engine` / `verify_eq`(46) / `verify_persist`(68) 全过；
  `verify_preset` 单跑全过。
- 打包：spec 里显式列出 `ui_qt.*` 子模块，并 **关闭 UPX**（压缩过的 Qt DLL 偶发加载失败）。

## v1.10.1 补记：按钮高度必须跟着 QSS padding 走

- **症状**：名单行「移除」按钮里的中文上下各缺一截。
- **根因**：`QPushButton#ghost` 的 QSS 是 `padding: 8px 16px`，13px 字的行高约 18 —
  按钮至少要 18+16=34 才放得下。代码里写死 24/28，内容区只剩 8~12px，字体被裁。
- **规则**：**按钮高度 ≥ 字体行高 + 上下 padding + 4**。
  - 普通动作按钮：32 高（padding 6px，内容 20px）；
  - 小号动作（名单行）：`#sm`（11px 字 + padding 4px）+ 28 高；
  - 自绘控件（WinBtn / NumberStepper / SegmentedControl）不受 QSS 影响，另算。
  - 改 QSS padding 时必须同步检查所有 `setFixedHeight`。
- `_probe_qt.py` 会遍历每页按钮，按 `QFontMetrics.height()+14` 报出「高度不足」，
  改完跑一遍应当是 0。

## v1.10.1 补记：窗口基准与 EQ 推子区

- 最小尺寸 1060×700（原 940×680 是从 Tk 版抄的，Qt 控件内边距更大，同样宽度会挤）。
  `_saved_size()` 遇到低于新下限的值一律换成默认，避免继承 Tk 时代的 940×790。
- EQ 的曲线与推子放进 `band` 容器（`setMaximumWidth(700)` + 两侧 stretch 居中）。
  不限宽的话 1220 窗口下每根推子间隔 92px、本体 42px，看着像散落的一排线。
- 曲线节点的 x 用 `(i + 0.5) * 宽度/10`，与推子所在格子的中心对齐；曲线左右不留内边距，
  否则差 5px 能看出来歪。

## v1.10.5 / v1.10.6 补记

- **配置目录可写探测**（v1.10.6）：`config.config_dir()` 按「exe 同目录 → `%APPDATA%\AudioBalancer`」
  顺序写探针试可写，结果存 `_CONFIG_DIR` 缓存；`Config.__init__` 的默认路径改用它。
  **`app_dir()` 不动**——`spawn_ui` 找 `main.py`、`icon.ico`、日志路径都还依赖 exe 目录。
  只读目录下可 `Config.save()` 原本只是返回 False（静默丢改动），现在至少能写进 APPDATA。
- **`verify_qt_ui`「侧栏状态跟着更新」必须显式驱动**：`side_status` 只在 `_poll`（读
  `ipc.read_status()`）里更新，页面 `sync(fake)` 不碰它。测试里靠定时器碰巧跑过一轮 =
  时序运气，机器一忙就稳定失败。改为直接 `win._update_side_status(fake)`。
- **`ThemedCombo` 弹层要关旧 + deleteLater**（v1.10.5）：每次 `_open` 新建弹层并以行控件为父级，
  连点下拉会累积；现在先关掉旧弹层再建。
- **EQ 曲线只认绘图区内的点**：原先点到下方的频率刻度（`-12 dB` 标签位置）会被算成该段增益
  -12 dB。`_in_plot()` 做纵向判定后再改值。
- **`closeEvent` 先 `flush_edits()`**：备注输入框只在 `editingFinished` 保存，敲完直接关窗会丢。
- **最大化时保存 `normalGeometry()`**：`_save_size` 直接存 `geometry()` 会把最大化尺寸写进配置，
  下次启动按最大化尺寸铺满，退出最大化后窗口变小不复原。

## v1.10.7 补记：保存尺寸夹取 / 菜单回收

- **`_saved_size()` 返回前要按当前主屏夹取**：配置里 `window_size` 只校验 600~6000，
  不夹可用区 → 外接大屏上存的 6000×4000，拔屏后窗口整个出屏，自绘标题栏拖不回来。
  `w = max(min_w, min(w, avail.width()))`，h 同理；`_default_size()` 本来就有夹取，
  别只在默认分支夹、保存分支漏掉。
- **`contextMenuEvent` 的 `ThemedMenu` 用 `try/finally: m.deleteLater()`**：
  `exec()` 返回 None 会提前 return，销毁必须覆盖该分支与异常路径。

## v1.10.8 ~ v1.10.12 补记：发声列表与会话峰值

- 静音页左列「运行中的程序」由 `Muter._meter_round()` 采集会话峰值：0.5 秒一轮、
  `IAudioMeterInformation.GetPeakValue()`，按进程名取最大；每轮 ×0.5 衰减，
  只有「发声集合」变化才写状态文件（原始峰值抖动太频繁，不能原样写盘）。
- **暂停接管时必须清峰值**（v1.10.12）：`main.control_loop` 的 `session.blocked()`
  分支不调 `muter.tick()`，若不清 `_peaks`，界面会一直把断线前的程序标成
  「正在发声」。调用 `muter.clear_audio_procs()`，回到本机会话后重新采样即可。
- `procdesc.py` 的 20 秒缓存与 5 分钟落盘节流统一用 `time.monotonic()`：
  墙钟回拨会让 `now - last` 为负，缓存长期不过期、识别说明停在旧结果上。
- 离屏截图/验证脚本里要先停 `qt_win` 的 `_poll_timer` / `_cfg_timer`，
  否则真实状态会把喂进去的假 status 刷掉。

## v1.10.13 补记：热重载 / 主题 / 会话缓存

- **`qt_win._poll_config()` 的两个坑**：
  1. 焦点判断只认文本输入控件（`QLineEdit / QPlainTextEdit / QTextEdit /
     QAbstractSpinBox`）。`hasattr(fw, "text")` 对 `QPushButton` 也为真（`.text()` 是方法），
     点过任意按钮后热重载就整体失效；以后新增文本型控件也要加进这个元组。
  2. **只有真正调用 `self.cfg.load()` 之后才能推进 `self._mtime`**。被 `is_dirty()`
     或焦点挡下时直接 return、不更新 `_mtime`，下个 400ms 轮询自动重试；先推进
     mtime 会把这次外部改动永久吞掉（核心写回的设备/状态界面一直不刷新）。
- **`ProgRow.name_lbl` 必须设 `_fg_key="text"`**：动态 `tint()` 的文字都靠
  `refresh_labels()`（`_lbl` / `_elide_lbl` / ListRow 同款）在切皮肤时按属性重刷；
  自绘行里手写 `tint()` 漏了属性，主题切换后名称保留旧主题色。
- **`session.console_detached()` 的缓存用 `time.monotonic()`**：`blocked()` 被控制循环
  每 0.3s 调用一次，缓存 TTL 1.5s。墙钟回拨时 `time.time()` 差值变负，缓存永不过期，
  `blocked=True` 会把音频暂停冻结数小时。同类「短 TTL 缓存」一律用单调时钟。

## v1.10.14 补记：设备重连的两个边界场景

- **`Engine.request_reload()` 必须同时置 `_stop` 与 `_wake`**：`_stop` 只停「当前这一场」
  会话（`_session()` 里每场新建 Event），但 `_supervise` 在异常退避（`_wake.wait(backoff)`，
  backoff 上限 10 秒）和远程桌面暂停时根本不看 `_stop`。只 set `_stop` 会让这段时间里的
  设备切换请求被吞——用户换了设备最长 10 秒才出声。置 `_wake` 才能立刻打断等待重连；
  `stop()` 本来就是两个信号都置的，重载应与它对齐。
- **热重载分支里 `config.load()` 不能再用 mtime 二次判断**：`main.control_loop` 监听
  `EV_RELOAD` 事件专为兜住「两次写落进同一 mtime 时间片」，`if wake or new_mtime != mtime`
  进入分支后若再写 `if new_mtime != mtime: config.load()`，mtime 没变时就是按旧内存值
  重建链路。进入分支后无条件 `config.load()`；两个保护仍在——脏键由 `load()` 自身跳过，
  `wake and is_dirty` 分支拦下错误重连、留待落盘后的下一轮判断。
- 以后新增「要求引擎立刻重连」的入口一律用 `request_reload()`（已含两个信号），别直接
  `engine._stop.set()`。

## v1.10.15 补记：Tk 回退路径的畸形状态容错

- `ui_main._watch_status()` 是 daemon 线程，整段状态处理**没有 try/except 包裹**
  （只有后面的配置 mtime 段有）。任何一处 `int()` / `list()` / `dict()` 抛异常都会
  直接终结线程，界面状态从此永久冻结、且无任何日志。Qt 主路径在 `qt_pages` 里已有
  `_st_str/_st_list` 兜底，Tk 回退路径（`TK_UI=1`）遗漏了。
- 读跨进程状态文件的字段一律假设可能被写坏（手改 / 半截写 / 旧版本残留）：列表字段
  用 `_st_list`、字符串用 `_st_str`、数字用 `_st_int`、`guard` 非 dict 退回 `{}`。
  `ipc.read_status()` 只保证顶层是 dict，不保证字段类型。
- 原则：任何常驻 daemon 线程若没有外层异常隔离，其内部每个可能抛异常的类型转换
  都必须源头兜底；不能依赖「状态文件一般是好的」。

## v1.10.16 补记：程序增强（进程级回环单程序放大 + 前台自动音效）

### 需求与方案选择
- 用户要「单独程序额外提升音量（100→150，默认无畏契约）」「单独设置音效（默认无畏契约=枪战音效，
  提高脚步声但不刺耳）」。会话音量上限 100% 且「播放音量不能超过 100%」，所以放大必须走
  **进程级采集**：用 Windows Application Loopback 只采目标进程树，放大后混回主链路，同时把
  目标程序的会话静音避免重复出声。

### `procloop.py`（新建）
- `available()`：`sys.getwindowsversion().build >= 20348`（Win10 2004+ / Win11）。
- 激活：`mmdevapi.ActivateAudioInterfaceAsync("VAD\\Process_Loopback", IID_IAudioClient,
  PROPVARIANT{VT_BLOB → AUDIOCLIENT_ACTIVATION_PARAMS{ActivationType=1, TargetProcessId,
  ProcessLoopbackMode=0(INCLUDE_TARGET_PROCESS_TREE)}}, handler, &op)`。结构按头文件对齐
  （`_ActParams` 12 字节、`_PropVariant` 的 blob 在偏移 8），回调用 ctypes WINFUNCTYPE。
- `ProcessLoopback(pid, samplerate, channels)`：`Initialize(share=0, flags=0x20000|0x40000|0x80000000|0x08000000,
  hnsBufferDuration=2s, 0, WAVEFORMATEX{PCM 16bit})` → `SetEventHandle(hEvent)` → `GetService(IAudioCaptureClient)`
  → `Start()`；线程循环 `WaitForSingleObject(hev,40)` + `GetNextPacketSize/GetBuffer/ReleaseBuffer`，
  `AUDCLNT_BUFFERFLAGS_SILENT(0x2)` 跳过，int16 → float32/32768，入 `deque`（最长 1.5s）；`read(frames)` 取块不足补零。
- **坑**：
  - `ActivateAudioInterfaceAsync` 必须在已 `CoInitializeEx` 的线程（否则 `CO_E_NOTINITIALIZED`）。
  - ctypes 回调必须 `return 0`（返回 None 会 TypeError）。
  - **pycaw/comtypes 必须在模块顶层 import**：comtypes 首次导入时自己 `CoInitializeEx(STA)`，
    线程里再设 MTA 就 `RPC_E_CHANGED_MODE`；与 engine 的既有约定一致。
  - 异步激活的参数/回调对象放 `_ACT_KEEP` 保活到回调完成，否则被 GC。
- 会话静音：`mute_sessions(pids) -> {pid: 原静音值}`（只静音原来没静音的）、`restore_sessions(saved)`
  （只还原原来不是静音的）。**实测语义**：进程回环采集**受**会话音量线性影响（0.5→半幅），
  **不受** `SetMute` 影响（静音后仍采到原幅），所以「静音原会话 + 回环采集」互不干扰。
- 查找：`find_pids(name)` 精确匹配 exe 名不区分大小写；`tree_pids(root)` = 自身 + 递归子进程。
- `BoostManager(config, samplerate, channels)`：独立线程 `POLL=0.4s` `_sync()`：
  - `_desired()`：`program_boost_map` 中 `>100` 的条目 → `{pid: (名小写, min(150,pct)/100)}`，跳过自身 pid。
  - `_add`：先 `ProcessLoopback.start(2s)`，**就绪后**才 `mute_sessions(tree)`（失败只记 `error` 绝不静音）；
    若 stop 期间起好了立刻停掉并还原。
  - `_drop`：停采集、只还原「不在其它目标树里」的静音；`_ensure_muted()` 每轮补静音并更新子进程树。
  - `take(frames)`：各目标 `read(frames) * scale` 求和，无增强或全零返回 None（音频线程不碰 COM）。
  - `stop()` / `_teardown()` 兜底停采集、还原所有静音。

### 引擎 / 主程序 / 静音
- `engine.py`：`__init__` 增 `_fg_getter`、`status["boosting"]`；`set_foreground_getter(fn)`；
  `boost` 在 `available()` 时创建并 `start()`（异常降级为 None）；`playback()` 在
  `np.isfinite` 检查后 `extra = boost.take(blk); x = x + extra`（在 EQ 之前，EQ/响度/限幅都覆盖增强内容）；
  两处 `_publish` 带 `boosting=boost.names()`；线程收尾 `finally: boost.stop()`。
- **前台自动音效**：`Engine._eq_targets(cfg)`——`program_effect_map[foreground]` 命中
  `presets.EQ_PRESET_MAP`（预设真存在且 spec 非 None）就返回 `(spec, True)`（即使总开关关着也临时开），
  否则返回 `(cfg.eq_gains, cfg.eq_enabled)`；`_session()` 里四处 `eq.set_targets` 全部改走它。
  `main.py`：`engine.set_foreground_getter(lambda: muter.foreground)`。
- `muter.tick()`：`self.foreground, self._fg_pid = foreground_info()` 提前到 `mute_enabled` 提前返回之前，
  保证关掉自动静音时前台程序仍然更新（音效依赖）。
- `presets.py`：新增 EQ 预设「枪战音效」`[0,0,0,1,2,3,4,1,-1,-2]`（抬 250Hz~2kHz 脚步/换弹，
  8~16kHz 轻压）与 `EQ_PRESET_MAP`（名→增益表，不含自定义）。

### 配置（`config.py`）
- 默认：`program_boost_map={"valorant-win64-shipping.exe": 150}`、
  `program_effect_map={"valorant-win64-shipping.exe": "枪战音效"}`；`mute_note_map` 现有程序补中文备注
  （查不到确切中文名的 `dragon.exe` / `dragonsoul.exe` / `lss.exe` 留空）。
- 归一化（`Config.load()` 按 key 调用）：`_norm_boost_map` 整数 100..150、键小写、丢 bool/坏值；
  `_norm_effect_map` 值必须是 `EQ_PRESETS` 里存在且 spec 非 None 的预设名；非 dict 回默认。

### Qt 界面
- `ui_qt/qt_pages.py`：`EnhRow(QWidget)`（列：名称 / 说明 / 提升% / 音效 / 移除按钮；可选中、
  `set_boost/set_fx/set_selected`）与 `ProgramPage(Page)`：列标题 + 滚动列表 + 添加输入框
  （粘贴路径只取 basename）+ 「添加 / 删除选中 / 恢复默认」+ 选中详情（`FloatStepper` 100–150 步长 5、
  `ThemedCombo` 无/EFFECT_CHOICES）。改动直接 `cfg.set(..., force=True)` 写盘；`sync(st)` 用
  `st["boosting"]` 显示「正在增强：…」；名称按 `DEFAULTS["mute_games"]` 原大小写/备注显示。
- `ui_qt/qt_win.py`：`NAV` 增 `("program","rocket","程序增强")`（mute 后、device 前），`pages` 6 页。
- `verify_qt_ui.py` 断言改 6 导航/6 页并增程序增强页整段（默认值、选行改值、换音效、选无、添加路径、
  移除、boosting 显示、恢复默认）；`verify_persist.py` 增第 24 段（默认/归一化/中文备注/读盘夹值）；
  新建 `verify_program_boost.py`（预设/前台切 EQ/muter 前景更新/回环读写/BoostManager `_desired`/take）。
- 回归全绿：`verify_program_boost` 20/20、`verify_qt_ui` 83/83、`verify_persist` 101/101，其余既有脚本不变通过。

## v1.10.17 补记：程序增强六轮核查

- **激活保活回收**：`_ACT_KEEP` 条目末尾带 `done` 事件和创建时间，`_prune_act_keep()` 回收
  已回调完成或超时 60 秒的条目（上限 64）；`_activate()` 的 `finally` 里释放 operation 并回收。
- **静音按会话记**：`mute_sessions()` 返回 `{InstanceIdentifier: (pid, 原静音值)}`，
  `restore_sessions()` 按标识精确还原，标识变了（进程重开）按 pid 兜底：
  只有该 pid 记录里「全部原本都静音」才保持静音，否则一律还原。
  `BoostManager._muted` 同格式，`_drop` 用 `rec[0]` 比 pid 树。
- **欠载不丢增强**：播放线程 `queue.Empty` 分支若 `boost.has_targets()` 为真，
  用零块继续走 DSP（下方 `boost.take()` 会混入增强音频），否则才 `guard.silence()` 淡出。
- **老配置备注合并**：`Config.load()` 对 `mute_note_map` 做「默认值先铺底、磁盘已有键覆盖」，
  用户显式清空（空串）也算已有，不被默认值盖回。
- **音效选项派生**：`EFFECT_CHOICES` 从 `EQ_PRESETS` 里 spec 非 None 且非「平直」的项生成，
  枪战音效排在最前；新增预设自动进下拉。
- **崩溃恢复**：`boost_mute_state.json`（与 config 同目录）记录 `{会话标识: [pid, 原静音值]}`，
  `_persist()` 在静音发生/还原/收工时更新；`BoostManager.start()` 先 `restore_leftover_mutes()`
  还原上次遗留，避免 taskkill /F 后游戏被永久静音。原子写（mkstemp + replace）。
- **自身进程**：`_desired()` 跳过 `os.getpid()` 与 `os.getppid()`（PyInstaller bootloader 父进程）。
- 验证：`verify_program_boost` 32/32、`verify_persist` 104/104、`verify_qt_ui` 83/83，
  `verify_rdp` / `verify_device_switch` / `verify_engine` 全通过。

## v1.10.18 补记：第二轮六轮核查（并发/状态/容错/输入/性能/回归）

- **配置写盘竞态**：`Config.save()` 快照 `data/keys/base/forced/ver` 后释放锁，
  写盘期间别的线程 `set()`（version 变了）时，原冲突处理会把内存改回磁盘快照值
  并 `discard` 脏标记 → 用户当面的改动被静默吞掉。修复：冲突处理与清空脏标记
  都放进 `if self._version == ver:`，版本变了就不动内存，下一轮 save 会把新改动写出。
  复现方式：hook `os.replace` 在写盘瞬间 `set(..., force=True)`。
- **boosting 状态生命周期**：`Engine._publish()` 在 `running=False` 且调用方未显式
  传 `boosting` 时自动置 `[]`。所有暂停/异常/停止路径统一覆盖，避免界面残留
  "正在增强"假象；显式传入的值不被覆盖，`running=True` 不改。
- **`_muted` 并发访问**：`BoostManager.stop()`/`_teardown()` 原先无锁读
  `self._muted`（join 超时后 `_run` 线程可能仍在 `_add`/`_ensure_muted` 里改它）。
  修复：持锁 `owed = dict(self._muted); self._muted.clear()`，拷贝出去再
  `restore_sessions(owed)`；清空崩溃恢复文件直接 `_save_mute_state(config, {})`。
- **步进器极端输入**：`qt_widgets.NumberStepper._parse` 与 `qt_extra.FloatStepper._parse`
  补 `math.isfinite` 检查 + 捕获 `OverflowError`：输入 `inf`/`-inf`/`nan`/`1e999`
  一律返回当前值（Qt 槽吞异常时表现为"输入无反应"）。两文件顶部补 `import math`。
- 验证：`verify_persist` 106/106、`verify_qt_ui` 95/95、`verify_program_boost` 35/35；
  第五轮资源核查（反复启停 30 次线程数 1→1、ACT_KEEP=0）无泄漏。

## v1.10.19 补记：第三轮 15 次核查

- **采集线程健康检测**：`BoostManager._capture_dead(pl)`（线程 None / 已退出 = 死），`_sync()`
  对已有条目先查活，死亡 → `_drop`（还原静音）→ `_add` 重建；专项新增第 9 段
  （死线程识别 / 活线程不误判 / drop 后重建换新对象）。
- **增强错误外显**：`engine._publish` 两个发布点带 `boost_error=(boost.error or None)`；
  `main.control_loop` 跟踪 `last_boost_err` 变化写日志；`ProgramPage.sync` 优先显示
  「增强失败：<原因>」。
- **配置键**：`ui_frame`（Tk 回退边框样式）补进 DEFAULTS；其余键经 `_num()` 动态读取，
  全景核对一致。
- 其余 12 项核查（DSP 边界 / muter 互操作 / 设备守护 / 睡眠唤醒 / IPC / 预设 / 布局 DPI /
  安全 / 打包 / 文档一致性）确认健全无改动；布局用离屏渲染验证 900x760 下超长进程名
  省略、行宽不溢出。

## v1.10.20 补记：第四轮 15 次核查（启动时序 / 状态一致性 / 回归）

- **NaN/Infinity 配置字面量彻底清掉**：`json.load` 按 Python 扩展接受 `NaN` / `Infinity`
  字面量（非标准 JSON），`_coerce` 原来只做 `isinstance` 类型检查，非有限值能混进配置；
  下次保存时 `json.dump` 又把 NaN 原样写回磁盘 → 配置文件变成其它工具读不了的非法 JSON。
  修复两层：
  1. `_coerce` 数值分支补有限性检查（`float(value) != float(value)` 或
     `abs == inf` 返回 None 回退默认值）；
  2. `Config.load()` 遇到「类型错误 / window_size 非法 / 规整结果 ≠ 原值」
     （eq_gains / boost_map / effect_map / mute_note_map 归一化后不同）时
     把该键标脏并进 `_forced` —— 只清内存不够，`save()` 以磁盘快照为底合并
     （`k in base` 为 True 且磁盘 != 基线时才判冲突；load 标脏的键没有 base，
     会走 `forced` 无条件覆盖），坏值在下一次任何保存时被清掉，磁盘恢复严格 JSON。
     注意不能只标脏不标 forced：用户随后对同一键 `set()` 后，
     `_dirty_base` 记的是修正后的默认值，与磁盘坏值不一致会误判「磁盘更新」而保留 NaN。
  3. 标脏但**不主动写盘**（`is_dirty()` 仍为 False）：启动瞬间不碰磁盘，
     用户改任何配置时一并清理。
- **Qt 设备页「系统默认输出」永远显示「—」**：`DevicePage._update_actual()` 读顶层
  `st["default_name"]`，但主进程从不写这个字段（只在看门狗日志里用
  `guard.default_name`）；默认输出在嵌套的 `st["guard"]["default"]` 里（Tk 版一直
  这么读）。改成与 Tk 一致的嵌套读取，并补充 guard 缺失兜底、错误尾巴（⚠ 原因 /
  远程桌面不接管 / 虚拟声卡正常）与错误态红色提示。
- 状态字段全景比对：生产方（main.py `st.update`：engine.status + devices +
  mute_in_game/foreground/controlled/muted/audio_procs/guard/core_version/ts）与
  消费方（Qt 各页 sync / Tk `_watch_status`）逐字段核对，除上条外全部一致，
  `_st_str/_st_list` 兜底覆盖到位。
- 回归：`verify_persist` 139/139（新增 NaN/Infinity 清理 12 项）、
  `verify_qt_ui` 105/105（新增 guard 默认输出 4 项）、`verify_program_boost` 45/45、
  `verify_eq` 51/51，其余 12 套全绿。

## v1.10.21 补记：日志/缓存保留 7 天清理

- **`cleanup_runtime(keep_days=7)`**（main.py，`log()` 之后）：核心进程
  启动时立即清一遍，主循环里每 24 小时再清一次（`last_cleanup` 时间戳判断，
  常驻程序不能只靠启动那一次，也不能每次循环扫盘）。
- **删什么**：`音频均衡器.log.1/.2/.3` 旧轮转（当前 `音频均衡器.log` 永不删，
  保留排查线索）、`ui_qt_error.log`（Qt 界面启动失败日志，无轮转靠时间清）、
  `config_dir()` 与 `app_dir()` 两个目录里的 `.lock` 陈旧锁文件。
- **双目录为什么都要扫**：`ui_qt_error.log` 写在 `__file__` 所在目录
  （`app_dir()`），不是 `config_dir()`——只扫配置目录永远删不到它。
- **`.lock` 删除的安全性**：`_file_lock` 每次 `open(path, "a+b")` 不存在会自动
  重建，删除锁文件没有功能影响；只删超过 7 天没动的（正常使用会常驻但 mtime
  不随加锁刷新，所以按创建时间判定）。
- 细节：`_LOG_KEEP_DAYS = 7` 常量；`LOG_PATH.split(os.sep)[-1]` 取日志名
  （不硬编码路径）；清理函数返回删除文件数（测试用）。
