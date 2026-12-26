# BYDAuto — 比亚迪双车数据套件（monorepo）

两个应用，围绕「小熊油耗」式充电账本协作：

| 目录 | 说明 | 状态 |
|---|---|---|
| [`byd-telemetry-hub/`](byd-telemetry-hub/) | **树莓派端**：BYD 云端轮询（pybyd CN 协议）+ 充电账本 + 充电结束邮件通知 + 车机上报 API + GPX 导出。详见其 [README](byd-telemetry-hub/README.md)（含完整部署步骤与坑位记录） | ✅ 运行中 |
| `car-app/` | **车机端 App**：采集 BMS 充电实测数据，经 HTTP 上报树莓派（`X-API-Token`），校准云端估算 | 🔜 待开发 |

## 数据流

```
BYD 云 (dilinksuperappserver-cn)
   ▲ pybyd CN 协议（WBSK 信封）每 N 分钟轮询：SOC/里程/GPS/充电态
   │
树莓派 byd-telemetry-hub (:8088) ── SQLite 账本 / 邮件通知 / GPX 导出
   ▲ POST /api/trip、/api/charge（X-API-Token）
   │
车机 car-app：BMS 精确度数 + 里程校准源
```

## 仓库约定

- **WBSK 表文件不在本仓库**（法律原因，BYD 2026-05 DMCA）。获取与校验方法见
  `byd-telemetry-hub/README.md` 的「参考仓库」与「法律声明」节；
- `PLAN.md` 为本地工作文档（含真实车辆信息），已 gitignore，不入库;
- 各应用自己的 `.gitignore` 继续生效，根级规则兜底。
