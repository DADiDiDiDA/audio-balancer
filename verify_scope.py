# -*- coding: utf-8 -*-
"""验证「independent 会话隔离」（v1.12.0）：状态 / 配置 / 静音记录按会话分文件。

规则：session_policy=independent 且「非本机会话（不是活动控制台会话）」时，
config / status / mute_state / boost_mute_state 全部带 `.session<N>` 后缀；
本机会话与 local_primary 保持原名（兼容旧配置）。session_policy 始终读主 config。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as CFG  # noqa: E402
import ipc  # noqa: E402
import muter as M  # noqa: E402
import procloop  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        print("  FAIL  " + name + (("  " + str(extra)) if extra else ""))


tmp = tempfile.mkdtemp(prefix="ab_scope_")
_old_dir = CFG._CONFIG_DIR
_old_pair = CFG._session_pair
CFG._CONFIG_DIR = tmp


def write_base(cfg):
    with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)


def set_sess(sid, con):
    CFG._session_pair = lambda: (sid, con)


try:
    print("== 1) local_primary：即使远程会话也不加后缀 ==")
    write_base({"session_policy": "local_primary", "target_lufs": -10.0})
    set_sess(2, 1)
    check("policy 读主配置", CFG.policy_value_raw() == "local_primary", CFG.policy_value_raw())
    check("无后缀", CFG.session_suffix() == "", CFG.session_suffix())
    check("config 走主文件", CFG.scoped_config_path() == os.path.join(tmp, "config.json"))
    check("status 走主文件",
          CFG.scoped_artifact_path(".audiobalancer_status.json")
          == os.path.join(tmp, ".audiobalancer_status.json"))

    print("== 2) independent + 远程会话（会话 2）：全部带 .session2 ==")
    write_base({"session_policy": "independent", "target_lufs": -10.0,
                "output_device": "设备A", "output_device_id": "{id-A}"})
    set_sess(2, 1)
    check("后缀 .session2", CFG.session_suffix() == ".session2", CFG.session_suffix())
    p_cfg = CFG.scoped_config_path()
    check("config 路径 config.session2.json", p_cfg.endswith("config.session2.json"), p_cfg)
    check("status 路径 .audiobalancer_status.session2.json",
          CFG.scoped_artifact_path(".audiobalancer_status.json").endswith(
              ".audiobalancer_status.session2.json"))
    check("mute_state 路径 mute_state.session2.json",
          CFG.scoped_artifact_path("mute_state.json").endswith("mute_state.session2.json"))
    check("boost_mute_state 路径 boost_mute_state.session2.json",
          CFG.scoped_artifact_path("boost_mute_state.json").endswith(
              "boost_mute_state.session2.json"))

    print("== 3) 首次播种 + 两侧配置互不影响 ==")
    c2 = CFG.Config()
    check("会话2 Config 落在 config.session2.json", c2.path == p_cfg, c2.path)
    check("首次从主配置播种（字段一致）",
          c2.get("target_lufs") == -10.0 and c2.get("output_device") == "设备A",
          (c2.get("target_lufs"), c2.get("output_device")))
    c2.set("target_lufs", -20.0, force=True)
    c2.set("output_device", "设备B", force=True)
    c2.save_now()
    d_base = json.load(open(os.path.join(tmp, "config.json"), encoding="utf-8"))
    d_s2 = json.load(open(p_cfg, encoding="utf-8"))
    check("会话2 改配置不影响主配置",
          d_base.get("target_lufs") == -10.0 and d_base.get("output_device") == "设备A",
          (d_base.get("target_lufs"), d_base.get("output_device")))
    check("会话2 自己的配置已落盘",
          d_s2.get("target_lufs") == -20.0 and d_s2.get("output_device") == "设备B",
          (d_s2.get("target_lufs"), d_s2.get("output_device")))
    # 本机会话（会话1）仍读主配置
    set_sess(1, 1)
    c1 = CFG.Config()
    check("本机会话仍用主配置", c1.path == os.path.join(tmp, "config.json")
          and c1.get("target_lufs") == -10.0, (c1.path, c1.get("target_lufs")))
    set_sess(2, 1)
    check("会话2 重读仍是自己的值", CFG.Config().get("target_lufs") == -20.0)

    print("== 4) session_policy 始终跟主配置（会话私有配置不存它） ==")
    write_base({"session_policy": "local_primary", "target_lufs": -10.0})
    c2b = CFG.Config()
    c2b.load()
    check("主配置切回 local_primary，会话2 重载后也看到 local_primary",
          c2b.get("session_policy") == "local_primary", c2b.get("session_policy"))
    write_base({"session_policy": "independent", "target_lufs": -10.0})

    print("== 5) 状态文件按会话隔离（ipc） ==")
    p_s2 = ipc.status_path()
    check("status_path 用会话2文件", p_s2.endswith(".audiobalancer_status.session2.json"), p_s2)
    check("写状态成功", ipc.write_status({"who": "s2", "lufs": -20.0}) is True)
    check("会话2 读回自己的状态", ipc.read_status().get("who") == "s2", ipc.read_status())
    set_sess(1, 1)
    p_s1 = ipc.status_path()
    check("status_path(会话1) 用主文件", p_s1.endswith(".audiobalancer_status.json")
          and "session" not in os.path.basename(p_s1), p_s1)
    ipc.write_status({"who": "s1", "lufs": -30.0})
    check("会话1 读回自己的状态", ipc.read_status().get("who") == "s1", ipc.read_status())
    set_sess(2, 1)
    check("两侧状态互不覆盖（会话2 仍是 s2）", ipc.read_status().get("who") == "s2",
          ipc.read_status())

    print("== 6) 静音记录路径按会话隔离（muter / procloop） ==")
    set_sess(2, 1)
    c2c = CFG.Config()
    mm = M.Muter.__new__(M.Muter)
    mm.config = c2c
    check("muter 静音记录用 mute_state.session2.json",
          mm._state_path().endswith("mute_state.session2.json"), mm._state_path())
    check("procloop 旧账本用 boost_mute_state.session2.json",
          procloop._mute_state_path(c2c).endswith("boost_mute_state.session2.json"),
          procloop._mute_state_path(c2c))
    set_sess(1, 1)
    c1c = CFG.Config()
    mm1 = M.Muter.__new__(M.Muter)
    mm1.config = c1c
    check("本机会话 muter 仍用 mute_state.json",
          mm1._state_path().endswith("mute_state.json")
          and "session" not in os.path.basename(mm1._state_path()), mm1._state_path())
    check("本机会话 procloop 仍用 boost_mute_state.json",
          procloop._mute_state_path(c1c).endswith("boost_mute_state.json"),
          procloop._mute_state_path(c1c))

    print("== 7) 设备信息无关：session_pair 查询异常时回退不加后缀 ==")
    CFG._session_pair = lambda: (-1, -1)
    check("查询失败 → 无后缀（退化回原行为）", CFG.session_suffix() == "", CFG.session_suffix())
finally:
    CFG._CONFIG_DIR = _old_dir
    CFG._session_pair = _old_pair

print()
print("通过 %d · 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
