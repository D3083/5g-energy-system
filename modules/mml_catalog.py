# -*- coding: utf-8 -*-
"""华为网管（WEBLMT / BTS3900·5900 V100R017C10）节能命令库

命令来源于本机离线网管帮助文档：
    WEBLMT_NR_offline/WEBLMT_Enhanced/offlineMML/client/LBTS3900_5900V100R017C10SPC180B168.tar
    → cn/help/hp/mml/ratN/mml/add_nrducellpowersaving.html.gz 等

用途：把“异常判断”映射为“可下发的真实 MML 脚本”，并提供
      查询校验(LST/DSP) → 下发(ADD/MOD) → 回滚(RMV) 的闭环脚本。
注意：StartTime/StopTime 采用帮助文档示例格式（时&分&秒），
      现场执行前请用 LST NRDUCELLPOWERSAVING 核对现网格式。
"""

# NR DU 小区节能类型（PowerSavingType 枚举，全部来自帮助文档）
PS_TYPES = {
    'TIMING_CARRIER_SHUTDOWN': '定时载波关断',
    'LNR_SMART_CARRIER_SHUTDOWN': 'LNR智能载波关断',
    'POWER_SAVING_SCHEDULE': '节能调度（深度休眠）',
    'RF_SHUTDOWN': '射频通道关断',
    'DYNAMIC_SSB': '动态SSB',
    'LNR_BUNDLED_SCHEDULING': 'LNR捆绑调度',
    'MULTI_RAT_RF_SHUTDOWN': '多制式射频关断',
    'DL_POWER_OPTIMIZE': '下行功率优化',
    'INTER_GNB_MULTI_CARR_SD': '跨基站多载波关断',
    'INTRA_GNB_MULTI_CARR_SD': '站内多载波关断',
    'LOW_PWR_MODE': '低功耗模式（备电）',
}

# 策略目录：key → 判断条件 + MML 命令 + 收益/风险/回滚/验证
CATALOG = {
    'deep_sleep': {
        'name': '深度休眠（节能调度）', 'short': '深度休眠',
        'power_saving_type': 'POWER_SAVING_SCHEDULE', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.12, 0.22), 'risk': '中', 'lead_time': '即时生效，次日核查KPI',
        'apply_when': '夜间(0-6点)业务占比 < 18%，平均PRB < 45%，无VIP/应急保障需求',
        'default_window': ('01&00&00', '05&00&00'), 'prb': 10, 'users': 5, 'policy': 1,
        'params': 'NrDuCellId, PowerSavingType, PowerSavingPolicyIndex, StartTime, StopTime, DlPrbThld, UserNumThld',
        'kpi': ['RRC连接建立成功率', '同频切换成功率', '下行平均速率', '无线接通率'],
        'advice': '夜间低业务时段进入深度休眠，AAU通道/载波按PRB门限自动关断，白天自动唤醒。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING', 'LST NRDUCELLPOWERSAVING'],
    },
    'smart_carrier_sd': {
        'name': 'LNR智能载波关断', 'short': '智能载波关断',
        'power_saving_type': 'LNR_SMART_CARRIER_SHUTDOWN', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.08, 0.15), 'risk': '低', 'lead_time': '即时生效，按负载自动决策',
        'apply_when': '平均PRB 20%~45%，夜间业务占比 < 25%，具备多载波能力',
        'default_window': ('23&00&00', '06&00&00'), 'prb': 20, 'users': 20, 'policy': 2,
        'params': 'NrDuCellId, PowerSavingType, StartTime, StopTime, DlPrbThld, UserNumThld',
        'kpi': ['载波关断次数', '同频切换成功率', 'E-RAB建立成功率'],
        'advice': '按本制式与异制式负载智能判定，业务升高自动恢复载波，兼顾体验与节能。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    'timing_carrier_sd': {
        'name': '定时载波关断', 'short': '载波关断',
        'power_saving_type': 'TIMING_CARRIER_SHUTDOWN', 'cmd': 'NRDUCELLCARRSHUTDOWN',
        'est': (0.06, 0.12), 'risk': '中', 'lead_time': '定时生效（建议凌晨）',
        'apply_when': '多载波宏站，凌晨业务占比 < 22%，且无重点保障区域',
        'default_window': ('23&30&00', '05&30&00'), 'prb': 10, 'users': 5, 'policy': 3,
        'params': 'NrDuCellId, StartTime, StopTime',
        'kpi': ['载波恢复时延', '接入成功率', '掉线率'],
        'advice': '在固定低业务时段关断冗余载波，时段外自动恢复；注意时段不可与其他节能类型重叠。',
        'rollback': 'RMV NRDUCELLCARRSHUTDOWN',
        'verify': ['LST NRDUCELLCARRSHUTDOWN'],
    },
    'rf_shutdown': {
        'name': '射频通道关断', 'short': '通道关断',
        'power_saving_type': 'RF_SHUTDOWN', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.05, 0.10), 'risk': '低', 'lead_time': '即时生效',
        'apply_when': '平均PRB < 30%，室分/低话务站点，覆盖冗余度较高',
        'default_window': ('22&00&00', '06&00&00'), 'prb': 15, 'users': 10, 'policy': 4,
        'params': 'NrDuCellId, PowerSavingType, StartTime, StopTime, DlPrbThld, UserNumThld',
        'kpi': ['覆盖率', '下行速率', '切换成功率'],
        'advice': '关闭部分射频通道降低静态功耗，负载回升自动开启，适合室分与低话务宏站。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    'multi_carrier_sd': {
        'name': '站内多载波关断', 'short': '多载波关断',
        'power_saving_type': 'INTRA_GNB_MULTI_CARR_SD', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.07, 0.14), 'risk': '低', 'lead_time': '即时生效',
        'apply_when': '小区数 ≥ 3，平均PRB < 35%，站内多载波可协同关断',
        'default_window': ('23&00&00', '06&00&00'), 'prb': 15, 'users': 10, 'policy': 5,
        'params': 'NrDuCellId, PowerSavingType, StartTime, StopTime, DlPrbThld, UserNumThld',
        'kpi': ['载波间负载均衡', '切换成功率'],
        'advice': '站内多载波按负载协同关断，保留主载波承载，兼顾容量与节能。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    'dynamic_ssb': {
        'name': '动态SSB', 'short': '动态SSB',
        'power_saving_type': 'DYNAMIC_SSB', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.03, 0.08), 'risk': '低', 'lead_time': '即时生效',
        'apply_when': '低话务景区/住宅，SSB波束固定导致功率浪费',
        'default_window': ('00&00&00', '06&00&00'), 'prb': 20, 'users': 5, 'policy': 6,
        'params': 'NrDuCellId, PowerSavingType, StartTime, StopTime',
        'kpi': ['SSB-RSRP', '小区重选成功率'],
        'advice': '按实际业务动态调整SSB波束数量与周期，减少广播信道常开功耗。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    'low_power_mode': {
        'name': '低功耗模式', 'short': '低功耗',
        'power_saving_type': 'LOW_PWR_MODE', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.08, 0.16), 'risk': '中', 'lead_time': '即时生效',
        'apply_when': '分布式皮基站/极低话务（日均 < 20 erl），允许降低发射功率',
        'default_window': ('22&00&00', '07&00&00'), 'prb': 5, 'users': 3, 'policy': 7,
        'params': 'NrDuCellId, PowerSavingType, StartTime, StopTime',
        'kpi': ['覆盖率', '边缘速率'],
        'advice': '皮基站进入低功耗模式，降低发射功率与通道数，适用于低话务补盲点位。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    'dl_power_opt': {
        'name': '下行功率优化', 'short': '功率优化',
        'power_saving_type': 'DL_POWER_OPTIMIZE', 'cmd': 'NRDUCELLPOWERSAVING',
        'est': (0.02, 0.05), 'risk': '低', 'lead_time': '即时生效',
        'apply_when': '高PRB但覆盖冗余，RSRP普遍偏高，可下调导频/业务功率',
        'default_window': ('00&00&00', '23&59&00'), 'prb': 30, 'users': 30, 'policy': 8,
        'params': 'NrDuCellId, PowerSavingType',
        'kpi': ['RSSI', 'SINR', '下行速率'],
        'advice': '在保证边缘覆盖前提下优化下行功率配置，属于精细化节能补充手段。',
        'rollback': 'RMV NRDUCELLPOWERSAVING',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    # 工程整治类（无对应节能MML，走工单）
    'ac_maintenance': {
        'name': '机房空调温控整治', 'short': '空调整治',
        'power_saving_type': None, 'cmd': None,
        'est': (0.08, 0.18), 'risk': '低', 'lead_time': '3~7个工作日',
        'apply_when': 'BBU温度 ≥ 65℃，配套能耗偏离基线，空调制冷效率下降',
        'default_window': (None, None), 'prb': None, 'users': None, 'policy': None,
        'params': '—（工程措施）',
        'kpi': ['机房温度', 'BBU单板温度', '配套设备日耗电'],
        'advice': '清洗/更换空调滤网、补充冷媒、封堵冷气泄露点，必要时增设智能温控；整治后再叠加软件节能。',
        'rollback': '无（工程措施）',
        'verify': ['DSP NRDUCELLPOWERSAVING'],
    },
    'bbu_relocate': {
        'name': 'BBU过热竖装迁移整治', 'short': 'BBU过热整治',
        'power_saving_type': None, 'cmd': None,
        'est': (0.05, 0.12), 'risk': '中', 'lead_time': '5~10个工作日',
        'apply_when': 'BBU温度 ≥ 70℃ 且空调整治后仍高温，机柜风道受阻',
        'default_window': (None, None), 'prb': None, 'users': None, 'policy': None,
        'params': '—（工程措施）',
        'kpi': ['BBU单板温度', '设备告警数'],
        'advice': 'BBU竖装、优化机柜风道、增加散热风扇，消除高温降频与故障隐患。',
        'rollback': '无（工程措施）',
        'verify': [],
    },
}


def _cells(meta):
    """取站点的小区标识列表"""
    ids = (meta or {}).get('nr_cell_ids') or ''
    cells = [c.strip() for c in ids.split(',') if c.strip()]
    return cells or ['0']


def build_script(key, meta, station_name='', start=None, stop=None,
                 prb=None, users=None, policy=None, include_query=True):
    """按策略生成可执行的 MML 脚本（查询→下发→验证→回滚）"""
    c = CATALOG.get(key)
    if not c or not c['cmd']:
        return {'available': False, 'reason': '该策略为工程措施，无对应节能MML命令',
                'script': '', 'rollback_script': '', 'verify_script': ''}

    start = start or c['default_window'][0]
    stop = stop or c['default_window'][1]
    prb = c['prb'] if prb is None else prb
    users = c['users'] if users is None else users
    policy = c['policy'] if policy is None else policy
    pst = c['power_saving_type']
    cells = _cells(meta)

    head = [f'// ===== 5G基站节能策略下发脚本（WEBLMT MML） =====',
            f'// 站点：{station_name}  策略：{c["name"]}  节能类型：{pst}',
            f'// 判定依据：{c["apply_when"]}',
            f'// 预计节电率：{c["est"][0]*100:.0f}%~{c["est"][1]*100:.0f}%  风险：{c["risk"]}',
            f'// 说明：StartTime/StopTime 格式为 时&分&秒（以现网 LST 结果为准）']

    lines = list(head)
    if c['cmd'] == 'NRDUCELLCARRSHUTDOWN':
        if include_query:
            lines.append('// --- 步骤1：查询当前载波关断配置 ---')
            for cell in cells:
                lines.append(f'LST NRDUCELLCARRSHUTDOWN: NrDuCellId={cell};')
        lines.append('// --- 步骤2：下发定时载波关断 ---')
        for cell in cells:
            lines.append(f'ADD NRDUCELLCARRSHUTDOWN: NrDuCellId={cell}, '
                         f'StartTime={start}, StopTime={stop};')
        lines.append('// --- 步骤3：验证配置生效 ---')
        for cell in cells:
            lines.append(f'LST NRDUCELLCARRSHUTDOWN: NrDuCellId={cell};')
        rollback = [f'RMV NRDUCELLCARRSHUTDOWN: NrDuCellId={cell}, '
                    f'StartTime={start}, StopTime={stop};' for cell in cells]
        verify = [f'LST NRDUCELLCARRSHUTDOWN: NrDuCellId={cell};' for cell in cells]
    else:
        if include_query:
            lines.append('// --- 步骤1：查询当前节能配置（避免时间段重叠） ---')
            for cell in cells:
                lines.append(f'LST NRDUCELLPOWERSAVING: NrDuCellId={cell};')
        lines.append('// --- 步骤2：下发小区节能策略 ---')
        for cell in cells:
            lines.append(f'ADD NRDUCELLPOWERSAVING: NrDuCellId={cell}, '
                         f'PowerSavingType={pst}, PowerSavingPolicyIndex={policy}, '
                         f'StartTime={start}, StopTime={stop}, '
                         f'DlPrbThld={prb}, UserNumThld={users};')
        lines.append('// --- 步骤3：验证配置生效 ---')
        for cell in cells:
            lines.append(f'DSP NRDUCELLPOWERSAVING: NrDuCellId={cell};')
        rollback = [f'RMV NRDUCELLPOWERSAVING: NrDuCellId={cell}, '
                    f'PowerSavingType={pst}, StartTime={start}, StopTime={stop};'
                    for cell in cells]
        verify = [f'DSP NRDUCELLPOWERSAVING: NrDuCellId={cell};' for cell in cells]

    return {'available': True, 'key': key, 'name': c['name'],
            'power_saving_type': pst, 'script': '\n'.join(lines),
            'rollback_script': '\n'.join(['// --- 异常回滚（KPI恶化时执行） ---'] + rollback),
            'verify_script': '\n'.join(['// --- 效果核验 ---'] + verify),
            'kpi': c['kpi'], 'risk': c['risk'], 'lead_time': c['lead_time'],
            'params': c['params'], 'est': c['est'], 'advice': c['advice']}


def catalog_list():
    out = []
    for k, c in CATALOG.items():
        out.append({'key': k, 'name': c['name'], 'power_saving_type': c['power_saving_type'],
                    'est_min': c['est'][0], 'est_max': c['est'][1], 'risk': c['risk'],
                    'apply_when': c['apply_when'], 'kpi': c['kpi'],
                    'advice': c['advice'], 'mml': bool(c['cmd']),
                    'verify': c.get('verify', [])})
    return out
