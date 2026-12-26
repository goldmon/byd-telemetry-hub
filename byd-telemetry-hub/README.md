# byd-telemetry-hub — BYD 双车数据汇聚 & 「小熊油耗」充电账本中心

在树莓派上独立运行（**不依赖 Home Assistant**）的比亚迪车辆数据中心：

- **云端轮询**：通过 `pybyd` CN 协议（WBSK 信封加密）每 N 分钟拉取多辆车的实时遥测
  （SOC / 总里程 / 续航 / GPS / 充电状态），VIN 为主键、各车严格隔离；
- **充电账本**：按 VIN 独立维护充电状态机，云端估算（SOC 差值 × 电池容量）与
  车机 BMS 实测数据合并（A/B/C 三种情形 + 跨天多次充电的加权拆分），
  形成「小熊油耗」风格的充电记录；
- **邮件通知**：充电结束后自动发送完整会话报告（SMTP，如 QQ 邮箱）——起止时间、电量变化、里程、GPS 充电地点（附地图链接）、估算度数、期间每轮快照明细；
- **车机上报 API**：FastAPI 端点（`X-API-Token` 保护）接收车机 App 上传的行程与充电数据，
  作为云端数据的校准源（精确里程、BMS 度数）；
- **GPX 轨迹导出**：按 VIN 生成 GPX 文件。

## 目录结构

```
byd_telemetry_hub/
├── config.py            # YAML 配置加载与校验（pydantic）
├── db.py                # SQLite：cloud_snapshots / car_trips / charge_logs + 内部表 charge_state
├── byd_cloud_client.py  # pybyd 生命周期封装：懒启动、auth 失败自动重登、guest 声明注册、降级模式
├── poller.py            # 轮询调度（APScheduler）+ 充电状态机
├── merger.py            # 云端估算 × BMS 实测合并逻辑
├── email_report.py      # 充电结束 SMTP 邮件报告（QQ/163 等）
├── api.py               # FastAPI：车机上报 + /healthz
├── gpx_export.py        # GPX 轨迹导出（gpxpy）
└── healthcheck.py       # 健康检查
run_server.py            # 入口：uvicorn + APScheduler
check_cloud.py           # 云端连通性验证脚本（登录 → 车辆列表 → 逐车快照）
validate_tables.py       # WBSK 表文件黄金向量校验器（exit: 0=有效 1=无效 2=文件错误）
tools/patch_cn_guest_identifier.py  # pybyd CN 分支 guest 声明补丁（幂等，重装后重跑）
tests/test_pipeline.py   # 9 个离线测试（FakeCloudClient 注入，不触网）
config.yaml.example      # 配置模板（真实 config.yaml 已被 .gitignore 排除）
requirements-cn.txt      # CN 分支 pybyd（固定 SHA）+ 依赖
byd-telemetry.service    # systemd 服务单元
```

## 快速开始（树莓派 / Linux）

```bash
# 1. Python ≥3.11，建议 venv
python3 -m venv venv && . venv/bin/activate
pip install -r requirements-cn.txt        # CN 分支 pybyd（固定 SHA，见文件内注释）

# 2. WBSK 表文件（法律敏感，本仓库不包含，获取途径见下文「参考仓库」与「法律声明」）
python validate_tables.py <你的wbsk_tables.json>     # 必须先校验通过！
mkdir -p venv/lib/python3*/site-packages/pybyd/data
cp <你的wbsk_tables.json> venv/lib/python3*/site-packages/pybyd/data/

# 3. guest（共享账号）声明补丁 —— 副账号必须，见「坑位记录」第 5 条
python tools/patch_cn_guest_identifier.py

# 4. 配置
cp config.yaml.example config.yaml        # 填入账号、VIN、电池容量、推送 token

# 5. 验证云端连通性（预期：登录成功 + 每车里程/SOC）
python check_cloud.py

# 6. systemd 常驻（需要 sudo）
sudo cp byd-telemetry.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now byd-telemetry
journalctl -u byd-telemetry -f           # 观察轮询日志
```

## 配置说明（config.yaml 关键字段）

| 字段 | 说明 |
|---|---|
| `byd_cloud.username/password` | BYD App 登录账号（支持车主或共享/授权副账号，见坑位第 5 条） |
| `byd_cloud.base_url` | CN 网关：`https://dilinksuperappserver-cn.byd.auto`（勿用 `byd.auto`，见坑位第 3 条） |
| `byd_cloud.control_pin` | 远程控制 PIN（仅遥测可不填） |
| `vehicles.<VIN>.battery_kwh` | **必填**：电池容量 kWh，SOC→度数估算的换算基准 |
| `poll.interval_minutes` | 轮询间隔（默认建议 ≥2；频繁 code=224 时调大） |
| `api.token` | 车机上报 API 的 `X-API-Token`（随机长字符串） |
| `email.*` | 充电结束邮件报告的 SMTP 配置（服务器/端口/发件人/授权码/收件人列表），enabled=false 时可不填 |

## 数据模型

- `cloud_snapshots`：每次轮询每车一行（里程/SOC/续航/GPS/充电态 + raw_json 审计）；
- `car_trips`：车机上报行程（BMS 精确里程、能耗）；
- `charge_logs`：账本主表——一次充电一条记录，含开始/结束时间、度数（云端估算或 BMS 实测）、
  里程差、GPS 轨迹引用；
- `charge_state`（内部）：状态机持久化，进程重启不丢「正在充电」上下文。

合并规则摘要：车机 BMS 数据到达后校准对应云端记录；跨天/多次充电按 SOC 加权拆分总度数，
仅最后一条使用车机精确里程（其余保留云端值）。

## 参考仓库（重要）

| 仓库 | 用途 |
|---|---|
| [`jkaberg/pyBYD`](https://github.com/jkaberg/pyBYD) | **核心协议库**。PyPI 版仅海外协议；**PR #28（CN 分支）**含 WBSK 信封 / SHA-256 checkcode / `/app/auth/login`，本项目固定其 commit `2db0356c9`。PR #81 是海外共享账号 `userType="1"` 修复——与 CN 侧 `identifierType=1` 坑位同源 |
| [`jkaberg/hass-byd-vehicle`](https://github.com/jkaberg/hass-byd-vehicle) | Home Assistant 集成。**仅作架构/生命周期模式参考**（懒启动、auth 失败重登），本项目运行时零代码依赖它，且刻意不引入 homeassistant |
| [`AwangYes/BYD-re`](https://github.com/AwangYes/BYD-re) | WBSK 表文件的公开副本（`wbsk_tables.js`）。其原始来源 `Niek/BYD-re` 已于 **2026-05-22 被比亚迪 DMCA 下架**（[记录](https://github.com/github/dmca/blob/master/2026/05/2026-05-22-byd-auto-app.md)）。该副本随时可能被下架——拿到后请保留本地备份，**切勿提交到任何公开仓库** |
| [`pneuma6/BYD-re`](https://github.com/pneuma6/BYD-re) | 海外 App RE 笔记（协议背景资料） |

## 坑位记录（2026-12 实测踩出来的，按遇到顺序）

1. **PyPI pybyd 只有海外协议**：CN 协议（WBSK 信封、SHA-256 checkcode、`/app/auth/login`）
   只存在于未合并的 PR #28 分支 → `requirements-cn.txt` 用固定 SHA 从 git 安装，可回滚到 PyPI 版。
2. **WBSK 表文件拿不到**：作者把 `data/wbsk_tables.json` .gitignore 了；原始来源被 DMCA。
   公开渠道仅有 `AwangYes/BYD-re` 的 JS 版本（转 JSON 即可）。安装前务必用
   `validate_tables.py` 跑黄金向量校验（含整段真实抓包信封解密），防止错误/过期表浪费登录尝试。
3. **网关选择**：`https://byd.auto` 不是 API 网关（树莓派上 TCP 443 超时）；
   `dilinkappserver-cn.byd.auto`（旧王朝 App）已停止服务，服务器明文返回
   「比亚迪王朝App已停止服务」→ 用新统一 App 网关 **`dilinksuperappserver-cn.byd.auto`**。
4. **风控拒绝占位设备指纹**：pybyd 默认 `imei="BANGCLE01234"`、IMEI-MD5 全零，
   登录被拒 code=2「网络繁忙」→ `_stable_device_profile()` 按账号名确定性生成真实感
   IMEI/MAC/机型（同一账号永远同一设备，避免频繁换设备触发风控）。
5. **共享账号必须声明 guest 身份**：CN 协议车辆请求带 `identifierType`——
   `0`=车主、`1`=共享授权账号、`2`=账号级。pybyd CN 分支硬编码 0 → 副账号调任何车辆端点都返回
   code=240「该功能需要车主认证」。修复：`tools/patch_cn_guest_identifier.py`（guest VIN 注册表，
   客户端按车辆列表中的 `empowerId` 自动识别共享车）。**重装 pybyd 后必须重跑**。
   海外版对应机制见 PR #81（`userType="1"`，2026-11-12 起生效）。
6. **副账号权限边界与降级模式**：修复 guest 声明前，副账号仅能读车辆列表 + 充电状态端点；
   `byd_cloud_client.py` 内置降级路径——realtime 被拒/限流（code=224「网络繁忙」）时自动改走
   充电端点取 SOC/充电态，raw_json 留审计。修复后实时遥测、里程、GPS 全部可用，降级保留作安全网。
7. **CN 分支 session 泄漏**：`async_start()` 先建 aiohttp session 再加载 WBSK 表；
   表缺失时半初始化 client 会泄漏打开的 session → 封装层在 except 中 `async_close()` 后再抛出。
8. **gpxpy 1.6.2 parse API 问题**：测试改用标准库 `xml.etree.ElementTree` 校验 GPX 结构，
   导出仍用 gpxpy（写入侧正常）。
9. **线程锁死锁**：客户端生命周期方法存在重入调用 → `threading.Lock` 改 `RLock`。
10. **systemd 权限**：Raspberry Pi OS 上 pi 用户不能直接 `systemctl restart` 系统服务，
    需要 sudo；服务单元带 `Restart=always` + `RestartSec=10` 自愈。

## 法律声明与合规提示

- 本仓库**不包含** WBSK 表文件、BYD 专有数据或任何账号凭据（config.yaml 已 gitignore）；
- BYD 已于 2026-05-22 对 `Niek/BYD-re` 发起 DMCA，指控「硬编码查找表」构成绕过技术保护措施。
  WBSK 表的获取与使用请自行评估法律风险、通过自己的渠道解决；本仓库只负责校验（`validate_tables.py`）
  与加载已存在的文件；
- 轮询频率请保持克制（默认建议 ≥2 分钟/轮），频繁触发 code=224 限流时调大间隔；
- 仅供个人管理自己的车辆使用。

## 测试

```bash
python -m pytest tests/test_pipeline.py -q    # 9 个离线测试，FakeCloudClient 注入，不触网
```
