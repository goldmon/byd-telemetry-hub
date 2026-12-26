"""realtime 端点 118 个字段的中文备注表（网页看板用）。

来源：2026-12-26 从 Pi 数据库合并两车全部快照提取的字段清单，
结合比亚迪 APP 显示语义、用户确认（energyConsumption=最近~50km电耗）
与实测样本值标注。不确定的标"待验证"——后续用行驶/充电事件反查校准。

结构：FIELD_NOTES[name] = (中文名, 备注)；GROUPS 定义展示分组顺序。
"""

from __future__ import annotations

# ----------------------------------------------------------------------
# 字段备注（name -> (中文名, 备注)）
# ----------------------------------------------------------------------
FIELD_NOTES: dict[str, tuple[str, str]] = {
    # --- 动力 / 电池 ---
    "elecPercent": ("电量 SOC", "%，动力电池荷电状态（核心字段）"),
    "evEndurance": ("纯电续航", "km，按当前电量估算的纯电可行驶里程"),
    "enduranceMileage": ("总剩余续航", "km，纯电+燃油综合剩余里程（待验证）"),
    "totalMileage": ("总里程", "km，车辆累计行驶里程（核心字段）"),
    "hevMileage": ("发动机模式里程", "km，疑似 DM-i 用油工况累计里程（3032 vs 总9517，待验证）"),
    "speed": ("当前车速", "km/h（核心字段；GPS/充电门控都用它判断行驶状态）"),
    "powerGear": ("挡位", "P/R/N/D 编码（样本=1，映射关系待验证）"),
    "engineStatus": ("发动机状态", "DM-i：0=熄火 1=运转（待验证）"),
    "totalPower": ("实时总功率", "kW，整车输出/输入功率（样本=0.0，待验证）"),
    "rate": ("实时充放电功率", "kW，-999=无效（非充电时），待验证"),
    "pwr": ("动力模式", "疑似 EV/HEV 模式编码（样本=2，待验证）"),
    "batteryPrepare": ("电池就绪状态", "高压系统准备完成标志（0=未就绪? 待验证）"),
    "powerBatteryConnection": ("电池连接状态", "-1=无效（待验证）"),

    # --- 燃油（DM-i 专用；BEV 报 -1/0）---
    "oilPercent": ("油量", "%，油箱剩余百分比（核心字段；加油检测的数据源）"),
    "oilEndurance": ("燃油续航", "km，按当前油量估算的可行驶里程"),
    "totalOil": ("累计用油?", "样本=0.0，疑似累计加油升数或剩余升数（待验证）"),

    # --- 能耗统计 ---
    "energyConsumption": ("近期电耗", "kWh/100km，最近约50km滚动窗口（用户已确认语义；APP显示'15.5度+0.8升)/百公里'的电侧部分）"),
    "totalConsumption": ("官方累计电耗(中)", "如 '9.6度/百公里'，云端口径的累计平均电耗"),
    "totalConsumptionEn": ("官方累计电耗(英)", "同上英文格式 '9.6kW·h/100km'"),

    # --- 充电 ---
    "chargingState": ("充电状态(realtime副本)", "⚠️宋L实测：活跃充电时此字段仍为0，不可靠；以 smart-charge 端点为准"),
    "chargeState": ("充电状态枚举", "1=充电中 0=未充电 15=插枪待机/停车常态（海鸥实测常驻15）"),
    "connectState": ("充电枪连接", "0=未插枪 1=已插枪（物理事实，拔枪关账的兜底信号）"),
    "chargeGunConnectStatus": ("充电枪状态(realtime)", "同 connectState 的 realtime 侧副本"),
    "chargeGunConnectStatusRaw": ("充电枪状态(原始值)", "未解码原始编码"),
    "fullHour": ("充满还需-时", "小时，ETA to full（非充电时为0）"),
    "fullMinute": ("充满还需-分", "分钟，ETA to full"),
    "remainingHours": ("剩余充电时间-时", "-1=无效（待验证与full*的区别）"),
    "remainingMinutes": ("剩余充电时间-分", "-1=无效"),
    "chargeCostHour": ("充电费用时长-时?", "样本=0，疑似计费/预约相关（待验证）"),
    "chargeCostMinute": ("充电费用时长-分?", "同上（待验证）"),
    "bookingChargeState": ("预约充电状态", "0=未启用；配合 smallUiSmartChargeTips 显示'已预约充电'"),
    "bookingChargingHour": ("预约开始-时", "HH，预约充电开始时间"),
    "bookingChargingMinute": ("预约开始-分", "MM，预约充电开始时间"),
    "dripCharge": ("涓流充电标志", "0=未启用（小电流补电维持电量，待验证）"),
    "flashCharge": ("快充标志", "0=非直流快充中（待验证）"),
    "chargeFaultStatus": ("充电故障状态", "0=正常，非0=有充电系统故障码"),
    "chargingCoverLeft": ("左充电口盖?", "样本=0，疑似充电口盖板开合（待验证）"),
    "chargingCoverRight": ("右充电口盖?", "同上（待验证）"),
    "chargingPortA": ("充电口A状态", "-1=不适用/无效（待验证）"),
    "chargingPortB": ("充电口B状态", "-1=不适用/无效（待验证）"),
    "chargeLeftText": ("剩余充电文本?", "样本=0，疑似车机显示用文案字段（待验证）"),
    "smallUiSmartChargeTips": ("智能充电提示文案", "如 '已预约充电'，APP/车机小卡片直接显示的字符串"),

    # --- 车门 / 车窗 / 锁 ---
    "leftFrontDoor": ("左前门", "0=关 1=开（待验证）"),
    "rightFrontDoor": ("右前门", "0=关 1=开（待验证）"),
    "leftRearDoor": ("左后门", "0=关 1=开（待验证）"),
    "rightRearDoor": ("右后门", "0=关 1=开（待验证）"),
    "trunkLid": ("后备箱", "0=关 1=开（待验证）"),
    "forehold": ("前机盖", "0=关 1=开（DM-i有发动机舱盖）"),
    "skylight": ("天窗", "样本=1，疑似 1=关闭（待验证）"),
    "leftFrontDoorLock": ("左前门锁", "2=已锁?（编码待验证）"),
    "rightFrontDoorLock": ("右前门锁", "2=已锁?（编码待验证）"),
    "leftRearDoorLock": ("左后门锁", "2=已锁?（编码待验证）"),
    "rightRearDoorLock": ("右后门锁", "2=已锁?（编码待验证）"),
    "leftFrontWindow": ("左前窗", "样本=1，疑似 1=全关（开度编码待验证）"),
    "rightFrontWindow": ("右前窗", "同上（待验证）"),
    "leftRearWindow": ("左后窗", "同上（待验证）"),
    "rightRearWindow": ("右后窗", "同上（待验证）"),

    # --- 胎压 ---
    "leftFrontTirepressure": ("左前胎压", "kPa（核心字段；样本230）"),
    "rightFrontTirepressure": ("右前胎压", "kPa（样本230）"),
    "leftRearTirepressure": ("左后胎压", "kPa（样本227）"),
    "rightRearTirepressure": ("右后胎压", "kPa（样本227）"),
    "spareTirePressure": ("备胎气压", "0=无数据/不适用"),
    "leftFrontTireStatus": ("左前轮胎状态", "0=正常，非0=异常码"),
    "rightFrontTireStatus": ("右前轮胎状态", "0=正常"),
    "leftRearTireStatus": ("左后轮胎状态", "0=正常"),
    "rightRearTireStatus": ("右后轮胎状态", "0=正常"),
    "spareTireStatus": ("备胎状态", "0=无数据/正常"),
    "rapidTireLeak": ("胎压急降报警", "-1=无效，疑似 1=快速漏气报警（待验证）"),
    "tirepressureSystem": ("胎压系统故障灯", "0=正常"),

    # --- 故障灯 / 液位 ---
    "abs": ("ABS故障灯", "0=熄灭(正常)"),
    "eps": ("电动助力转向故障灯", "0=熄灭"),
    "esp": ("车身稳定系统故障灯", "0=熄灭"),
    "srs": ("安全气囊故障灯", "0=熄灭"),
    "pwr": ("动力模式指示?", "样本=2，疑似与 pwr 动力模式相关（待验证）"),
    "brakingSystem": ("制动系统故障灯", "0=熄灭"),
    "chargingSystem": ("充电系统故障灯", "0=熄灭"),
    "steeringSystem": ("转向系统故障灯", "0=熄灭"),
    "powerSystem": ("高压系统故障灯", "0=熄灭"),
    "oilPressureSystem": ("机油压力系统故障灯", "0=熄灭（DM-i）"),
    "okLight": ("OK总指示?", "样本=0，疑似全车无故障汇总标志（待验证）"),
    "brakeFluid": ("制动液液位/报警", "0=正常"),
    "brakeFluidColor": ("制动液提示色", "UI 颜色编码（0=绿? 待验证）"),
    "engineOil": ("发动机机油液位/报警", "0=正常（DM-i）"),
    "engineOilColor": ("机油提示色", "UI 颜色编码（待验证）"),
    "transmission": ("变速箱油液位/报警", "0=正常"),
    "transmissionColor": ("变速箱油提示色", "UI 颜色编码（待验证）"),
    "bladeBatteryCoolant": ("刀片电池冷却液", "0=正常"),
    "bladeBatteryCoolantColor": ("刀片电池冷却液提示色", "UI 颜色编码（待验证）"),
    "motorCoolantPercent": ("电机冷却液液位%", "样本=0，百分比或报警码（待验证）"),
    "motorCoolantColor": ("电机冷却液提示色", "UI 颜色编码（待验证）"),
    "longLifeCoolant": ("长效防冻液", "0=正常"),
    "longLifeCoolantColor": ("长效防冻液提示色", "UI 颜色编码（待验证）"),
    "diffOilPercent": ("后桥油液位%", "样本=0（DM-i，待验证）"),
    "diffOilColor": ("后桥油提示色", "UI 颜色编码（待验证）"),
    "genTransOilPercent": ("发电机传动油液位%", "样本=0（DM-i，待验证）"),
    "genTransOilColor": ("发电机传动油提示色", "UI 颜色编码（待验证）"),
    "rearTransOilPercent": ("后传动油液位%", "样本=0（待验证）"),
    "rearTransOilColor": ("后传动油提示色", "UI 颜色编码（待验证）"),
    "shockOilPercent": ("减震器油?", "样本=0，疑似底盘相关液位（待验证）"),
    "shockOilColor": ("减震器油提示色", "UI 颜色编码（待验证）"),

    # --- 车辆状态 / 通信 ---
    "vehicleState": ("车辆状态枚举", "样本=2，疑似 1=行驶 2=驻车（待验证）"),
    "vehicleStatus": ("车辆状态汇总?", "样本=0（待验证）"),
    "onlineStatus": ("在线状态", "1=在线（车机4G联网中）"),
    "networkType": ("网络类型", "如 '4G'，车机通信制式"),
    "signalStrength": ("信号强度", "样本=1，0-3 或 0-5 编码（待验证）"),
    "time": ("车辆时间戳", "unix秒，云端上报时刻（与快照时间互为校验）"),
    "epb": ("电子手刹", "-1=无效，疑似 0=释放 1=拉起（待验证）"),
    "hazardLightStatus": ("双闪灯状态", "0=关闭 1=开启（待验证）"),
    "ect": ("ECT标志?", "样本=0（待验证；ECT常指发动机冷却液温度，此处为编码）"),
    "ectValue": ("ECT数值", "-1=无效（EV模式下无发动机温度）"),

    # --- 未解码 ---
    "ccyhgcl": ("未解码 ccyhgcl", "疑似内部状态码（恒0）"),
    "ccyqgcl": ("未解码 ccyqgcl", "疑似内部状态码（恒0）"),
    "cczhgcl": ("未解码 cczhgcl", "疑似内部状态码（恒0）"),
    "cczqgcl": ("未解码 cczqgcl", "疑似内部状态码（恒0）"),
    "ins": ("未解码 ins", "-1=无效"),
    "svs": ("未解码 svs", "-1=无效"),
    "planType": ("计划类型?", "样本=1，疑似预约充电计划种类（待验证）"),
    "streamingMediaMirror": ("流媒体后视镜标志?", "样本=0，功能开关类字段（待验证）"),
}

# ----------------------------------------------------------------------
# 展示分组（顺序即页面渲染顺序；未列出的字段归入"其他"兜底组）
# ----------------------------------------------------------------------
GROUPS: list[tuple[str, str]] = [
    ("动力 / 电池", "elecPercent,evEndurance,enduranceMileage,totalMileage,hevMileage,speed,powerGear,engineStatus,totalPower,rate,pwr,batteryPrepare,powerBatteryConnection"),
    ("燃油（DM-i）", "oilPercent,oilEndurance,totalOil"),
    ("能耗统计", "energyConsumption,totalConsumption,totalConsumptionEn"),
    ("充电", "chargingState,chargeState,connectState,chargeGunConnectStatus,chargeGunConnectStatusRaw,fullHour,fullMinute,remainingHours,remainingMinutes,chargeCostHour,chargeCostMinute,bookingChargeState,bookingChargingHour,bookingChargingMinute,dripCharge,flashCharge,chargeFaultStatus,chargingCoverLeft,chargingCoverRight,chargingPortA,chargingPortB,chargeLeftText,smallUiSmartChargeTips"),
    ("车门 / 车窗 / 锁", "leftFrontDoor,rightFrontDoor,leftRearDoor,rightRearDoor,trunkLid,forehold,skylight,leftFrontDoorLock,rightFrontDoorLock,leftRearDoorLock,rightRearDoorLock,leftFrontWindow,rightFrontWindow,leftRearWindow,rightRearWindow"),
    ("胎压", "leftFrontTirepressure,rightFrontTirepressure,leftRearTirepressure,rightRearTirepressure,spareTirePressure,leftFrontTireStatus,rightFrontTireStatus,leftRearTireStatus,rightRearTireStatus,spareTireStatus,rapidTireLeak,tirepressureSystem"),
    ("故障灯 / 液位", "abs,eps,esp,srs,pwr2,brakingSystem,chargingSystem,steeringSystem,powerSystem,oilPressureSystem,okLight,brakeFluid,brakeFluidColor,engineOil,engineOilColor,transmission,transmissionColor,bladeBatteryCoolant,bladeBatteryCoolantColor,motorCoolantPercent,motorCoolantColor,longLifeCoolant,longLifeCoolantColor,diffOilPercent,diffOilColor,genTransOilPercent,genTransOilColor,rearTransOilPercent,rearTransOilColor,shockOilPercent,shockOilColor"),
    ("车辆状态 / 通信", "vehicleState,vehicleStatus,onlineStatus,networkType,signalStrength,time,epb,hazardLightStatus,ect,ectValue"),
    ("未解码", "ccyhgcl,ccyqgcl,cczhgcl,cczqgcl,ins,svs,planType,streamingMediaMirror"),
]

# 注意：GROUPS 里 pwr2 是占位（pwr 已归入动力组），渲染时按 FIELD_NOTES 过滤无效键。


def annotate(raw: dict) -> list[dict]:
    """把 realtime raw dict 转成 [{group, key, name_zh, note, value}, ...]，按 GROUPS 顺序。"""
    out: list[dict] = []
    seen: set[str] = set()
    for group_name, keys in GROUPS:
        for k in keys.split(","):
            if k not in raw or k == "pwr2":
                continue
            zh, note = FIELD_NOTES.get(k, (k, ""))
            out.append({"group": group_name, "key": k, "name_zh": zh, "note": note, "value": raw[k]})
            seen.add(k)
    # 兜底：新出现的未知字段不丢
    extra = [k for k in raw if k not in seen]
    if extra:
        for k in sorted(extra):
            out.append({"group": "其他(新增)", "key": k, "name_zh": FIELD_NOTES.get(k, (k, ""))[0],
                        "note": "", "value": raw[k]})
    return out
