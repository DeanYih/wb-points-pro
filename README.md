# WorkBuddy积分加油站（wb-points-pro）

自动领取 WorkBuddy「Buddy 加油站」每日签到积分 + 派猫猫旅行奖励。纯 Python 标准库零依赖，跨平台 Windows / macOS / Linux。

当前版本：v1.6.12

## 特性

- **三通道自动降级**：`wbipc-module`（客户端内置 IPC）→ `wbipc-raw`（官方协议握手）→ `longtoken`（长效令牌自续期，客户端不开也能签）
- **稳定性设计**：请求级指数退避重试、接口路径/域名主备降级、领取后二次复核、并发守卫（5 分钟防重复触发）
- **幂等**：今日已签（`code=10001`）自动跳过，绝不重复领取
- **开机补签**：显式注册各平台自启（Startup / LaunchAgents / autostart），开机 45s 后自动跑完整闭环；`--dry-run` 可预览
- **多渠道推送**：桌面通知 + 企业微信 / 钉钉 / 飞书 / Bark / Telegram / ServerChan / PushPlus / Slack / 通用 webhook
- **安全边界**：登录态文件只读；长效令牌仅用户本人录入，Windows 下 DPAPI 加密存储；日志与输出全程脱敏

## 安装

克隆本仓库到 WorkBuddy 用户级技能目录：

```bash
git clone https://github.com/DeanYih/wb-points-pro ~/.workbuddy/skills/wb-points-pro
```

或直接用 WorkBuddy 内的技能市场安装（SkillHub slug：`wb-points-pro`）。

## 快速开始

```bash
# 环境自检（逐通道探测可用性）
python scripts/wb_points.py --diagnose

# 签到 + 派猫猫旅行（默认完整闭环）
python scripts/wb_points.py

# 无头 / 客户端不常开：先录入长效令牌，再跑签到
python scripts/wb_points.py --sync-token        # 从已登录客户端同步（推荐）
python scripts/wb_points.py --setup             # 注册开机补签
```

## 脚本说明

| 文件 | 作用 |
|---|---|
| `scripts/wb_points.py` | 主脚本：签到、旅行、令牌管理、自检、推送、自启注册 |
| `scripts/autostart.py` | 跨平台开机自启文件生成 |
| `scripts/notify.py` | 多渠道消息推送 |

## 输出

单行 JSON，退出码 0 成功 / 1 失败。最近一次结果写入 `logs/last_result.json`。

## 版本

- v1.6.12：客户端二进制识别扩展 `workbuddy-app.exe`（配合 `--sync-token` 取密钥）；版本号与文档对齐
- v1.6.11：版本号与发布标签对齐（内容等同 1.6.10）
- v1.6.10：冷启动加固（`open_channel` 异常捕获、通知子进程 `CREATE_NO_WINDOW`）
- v1.6.9：开机补签强制 `--channel longtoken`，消除 PowerShell 闪窗
- v1.6.8：自启脚本 ASCII 注释 + 非 ASCII 路径 UTF-16LE(BOM)，修复 VBScript 报错

## License

MIT
