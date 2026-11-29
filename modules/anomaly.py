# -*- coding: utf-8 -*-
"""异常识别与能效评估

识别流程（软件开发流程闭环）：
    数据接入 → 基线建模 → 特征计算 → 异常判定 → 分级定责
    → 归因分析 → 策略生成 → 工单下发 → 成效跟踪 → 闭环归档

判定方法（多方法交叉，避免单一阈值误报）：
    1) 基线偏离法：与 站型×设备×场景 基线比较（偏高/偏低）
    2) 环比突变法：近7天 vs 前7天（突增/突降）
    3) 能效劣化法：能效比偏离基线（流量下滑/设备老化）
    4) Z-Score 离群法：同组内统计离群

方向维度（direction）：
    偏高 / 偏低 / 突增 / 突降 / 持续偏高 / 能效恶化 / 统计离群
"""
import time
from datetime import timedelta

import numpy as np
import pandas as pd
from flask import Blueprint, jsonify, render_template, request, session

from database import (ENERGY_DB, get_config, get_config_float, get_db,
                      log_op, set_config)
from modules.auth import login_required

bp = Blueprint('anomaly', __name__)

LEVEL_CN = {'critical': '严重', 'warning': '警告', 'info': '提示'}


def _load_frame():
    """加载近30天记录 + 基线 + 站点台账，供各判定方法复用"""
    conn = get_db(ENERGY_DB)
    df = pd.read_sql_query('''
        SELECT r.station_name, s.station_type, s.scenario, r.device_type,
               r.stat_date, r.daily_energy, r.efficiency
        FROM energy_records r JOIN stations s ON s.name=r.station_name
        WHERE r.daily_energy IS NOT NULL''', conn)
    base = pd.read_sql_query('SELECT * FROM baselines', conn)
    meta = pd.read_sql_query('SELECT * FROM station_meta', conn)
    conn.close()
    if df.empty:
        return df, base, meta
    df['stat_date'] = pd.to_datetime(df['stat_date'])
    return df, base, meta


def _root_cause(row):
    """按设备类型 + 台账特征 + 异常方向给出归因（可解释）"""
    dev = row['device_type']
    direction = row['direction']
    temp = row.get('bbu_temp') or 0
    night = row.get('night_ratio') or 0
    prb = row.get('avg_prb') or 0
    scen = row['scenario']

    if direction == '突降':
        return '站点退服/传输中断/计量采集异常，需现场核查供电与传输'
    if dev == '基带单元' and temp >= 70:
        return f'BBU单板温度{temp:.0f}℃，机房散热不良（空调制冷不足/冷气泄露）'
    if dev == '配套设备' and temp >= 65:
        return f'机房温度偏高（BBU {temp:.0f}℃），空调老旧满载运行，制冷能耗上升'
    if dev == '配套设备' and direction in ('偏高', '持续偏高'):
        return '空调/电源配套设备老化或设置不当，制冷与转换效率下降'
    if dev == '射频单元' and night and night < 0.20 and direction != '偏低':
        return f'夜间业务占比仅{night*100:.0f}%，AAU静态功耗未关断（缺少夜间节能策略）'
    if dev == '射频单元' and prb and prb < 25:
        return f'平均PRB利用率仅{prb:.0f}%，载波/通道配置冗余，低负荷高功耗'
    if direction in ('突增',) and scen in ('商圈', '交通枢纽', '旅游景区'):
        return '业务突发增长（活动/节假日话务激增），属业务性波动，建议先观察'
    if direction == '能效恶化':
        return '流量下滑而能耗未降，设备老化或波束场景不匹配，能效劣化'
    if direction == '偏低':
        return '能耗显著低于基线，疑似设备退服、通道关闭或计量异常'
    if direction == '统计离群':
        return '同组统计离群，需结合现场工况核查设备与配置'
    return '待现场核查（建议先执行MML查询确认当前节能配置）'


def _suggest(row):
    """给出处置方向：软件节能（MML）/工程整治/业务核查/退服排查"""
    if row['direction'] == '突降':
        return '退服排查'
    if row['device_type'] in ('基带单元', '配套设备') and (row.get('bbu_temp') or 0) >= 65:
        return '工程整治'
    if row['direction'] in ('突增',) and row['scenario'] in ('商圈', '交通枢纽', '旅游景区'):
        return '业务核查'
    if row['direction'] == '偏低':
        return '数据核查'
    return 'MML节能'


def detect_anomalies(window_days=30):
    """多方法异常识别主流程，返回带方向/级别/归因/闭环阶段的清单"""
    thr = get_config_float('baseline_threshold', 0.2)
    low_thr = get_config_float('low_threshold', 0.15)
    mom_thr = get_config_float('mom_threshold', 0.1)
    z_thr = get_config_float('zscore_threshold', 3.0)

    df, base, meta = _load_frame()
    if df.empty:
        return []
    max_date = df['stat_date'].max()
    recent = df[df['stat_date'] >= max_date - timedelta(days=window_days - 1)]
    prev = df[df['stat_date'] < max_date - timedelta(days=window_days - 1)]
    if prev.empty:  # 历史不足时用前半段作对比
        cut = df['stat_date'].min() + (max_date - df['stat_date'].min()) / 2
        recent = df[df['stat_date'] >= cut]
        prev = df[df['stat_date'] < cut]

    # 站点×设备 聚合
    agg = recent.groupby(['station_name', 'station_type', 'scenario', 'device_type']).agg(
        avg_daily=('daily_energy', 'mean'),
        avg_eff=('efficiency', 'mean'),
        max_daily=('daily_energy', 'max'),
        days=('daily_energy', 'count')).reset_index()

    # 环比：近7天 vs 前7天（设备日合计）
    d7 = df[df['stat_date'] > max_date - timedelta(days=7)]
    p7 = df[(df['stat_date'] <= max_date - timedelta(days=7)) &
            (df['stat_date'] > max_date - timedelta(days=14))]
    mom = pd.DataFrame()
    if not d7.empty and not p7.empty:
        a = d7.groupby(['station_name', 'device_type'])['daily_energy'].mean().rename('last7')
        b = p7.groupby(['station_name', 'device_type'])['daily_energy'].mean().rename('prev7')
        mom = pd.concat([a, b], axis=1).reset_index()
        mom['mom'] = (mom['last7'] - mom['prev7']) / mom['prev7'].replace(0, np.nan)
    if not mom.empty:
        agg = agg.merge(mom[['station_name', 'device_type', 'mom']],
                        on=['station_name', 'device_type'], how='left')

    # 组内 Z-Score
    grp = agg.groupby(['station_type', 'device_type', 'scenario'])['avg_daily']
    agg['grp_mean'] = grp.transform('mean')
    agg['grp_std'] = grp.transform('std')
    agg['zscore'] = (agg['avg_daily'] - agg['grp_mean']) / agg['grp_std'].replace(0, np.nan)

    # 基线
    if not base.empty:
        agg = agg.merge(base[['station_type', 'device_type', 'scenario',
                              'avg_daily', 'avg_efficiency']],
                        on=['station_type', 'device_type', 'scenario'], how='left',
                        suffixes=('', '_base'))
    else:
        agg['avg_daily_base'] = np.nan
        agg['avg_efficiency'] = np.nan

    # 台账
    if not meta.empty:
        agg = agg.merge(meta[['station_name', 'district', 'area', 'bbu_temp',
                              'night_ratio', 'avg_prb', 'has_ac', 'vendor']],
                        on='station_name', how='left')
    else:
        for c in ('district', 'area', 'bbu_temp', 'night_ratio', 'avg_prb', 'has_ac', 'vendor'):
            agg[c] = None

    result = []
    for _, r in agg.iterrows():
        base_v = r['avg_daily_base'] if pd.notna(r['avg_daily_base']) else None
        dev = (r['avg_daily'] / base_v - 1) if base_v else 0
        mom_v = r['mom'] if 'mom' in r and pd.notna(r['mom']) else None
        z = r['zscore'] if pd.notna(r['zscore']) else None
        base_eff = r['avg_efficiency'] if pd.notna(r['avg_efficiency']) else None
        eff_dev = (r['avg_eff'] / base_eff - 1) if base_eff and pd.notna(r['avg_eff']) else None

        abn_type, direction = None, None
        if dev >= thr:
            if mom_v is not None and mom_v >= mom_thr:
                abn_type, direction = '基线偏离+环比激增', '持续偏高'
            else:
                abn_type, direction = '基线偏离', '偏高'
        elif dev <= -low_thr:
            abn_type, direction = '能耗偏低', '偏低'
        elif mom_v is not None and mom_v >= mom_thr:
            abn_type, direction = '环比激增', '突增'
        elif mom_v is not None and mom_v <= -mom_thr:
            abn_type, direction = '环比突降', '突降'
        elif eff_dev is not None and eff_dev >= thr:
            abn_type, direction = '能效偏低', '能效恶化'
        elif z is not None and z >= z_thr:
            abn_type, direction = '统计离群', '统计离群'

        if not abn_type:
            continue

        # 分级
        sev = abs(dev)
        if direction == '偏低':
            level = 'critical' if dev <= -0.3 else 'warning'
        elif sev >= 0.5 or (mom_v or 0) >= 0.5 or (z or 0) >= 4:
            level = 'critical'
        elif sev >= 0.2 or (mom_v or 0) >= 0.1 or (z or 0) >= 2.5:
            level = 'warning'
        else:
            level = 'info'

        row = {
            'station_name': r['station_name'], 'station_type': r['station_type'],
            'scenario': r['scenario'], 'device_type': r['device_type'],
            'district': r.get('district') or '', 'area': r.get('area') or '',
            'avg_daily': round(float(r['avg_daily']), 2),
            'baseline_avg': round(float(base_v), 2) if base_v else None,
            'deviation': round(float(dev) * 100, 1),
            'max_mom': round(float(mom_v) * 100, 1) if mom_v is not None else None,
            'zscore': round(float(z), 2) if z is not None else None,
            'eff_deviation': round(float(eff_dev) * 100, 1) if eff_dev is not None else None,
            'abn_type': abn_type, 'direction': direction,
            'level': level, 'level_cn': LEVEL_CN[level],
            'days': int(r['days']), 'bbu_temp': r.get('bbu_temp'),
            'night_ratio': r.get('night_ratio'), 'avg_prb': r.get('avg_prb'),
            'vendor': r.get('vendor'),
        }
        row['root_cause'] = _root_cause(row)
        row['suggest'] = _suggest(row)
        row['confidence'] = '高' if (sev >= 0.3 or abs(mom_v or 0) >= 0.3) else (
            '中' if (sev >= 0.15 or (z or 0) >= 2.5) else '低')
        row['stage'] = '归因完成'
        row['next_stage'] = '策略生成'
        row['score'] = round(sev * 60 + max(0, mom_v or 0) * 40 + max(0, z or 0) * 5, 1)
        result.append(row)

    result.sort(key=lambda x: -x['score'])
    return result


def get_abnormal_stations():
    """兼容旧调用：返回异常站点清单（结构保持向后兼容并扩展方向/归因字段）"""
    try:
        return detect_anomalies()
    except Exception:
        return []


# ---------------- 流程闭环状态 ----------------
def pipeline_status():
    """输出异常识别闭环 10 个环节的实时状态，用于流程图展示"""
    conn = get_db(ENERGY_DB)
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    stations = q('SELECT COUNT(*) FROM stations')
    records = q('SELECT COUNT(*) FROM energy_records')
    latest = conn.execute('SELECT MAX(stat_date) FROM energy_records').fetchone()[0]
    base_groups = q('SELECT COUNT(*) FROM baselines')
    abnormal = detect_anomalies()
    n_abn = len(abnormal)
    n_crit = sum(1 for a in abnormal if a['level'] == 'critical')
    n_warn = sum(1 for a in abnormal if a['level'] == 'warning')
    n_info = sum(1 for a in abnormal if a['level'] == 'info')
    causes = {}
    for a in abnormal:
        causes[a['root_cause'][:16]] = causes.get(a['root_cause'][:16], 0) + 1
    actions = 0
    try:
        actions = q('SELECT COUNT(*) FROM saving_actions')
        closed = q("SELECT COUNT(*) FROM saving_actions WHERE stage IN ('已闭环','已结案')")
    except Exception:
        closed = 0
    alerts_pending = q("SELECT COUNT(*) FROM alerts WHERE status IN ('pending','processing')")
    trackings = q("SELECT COUNT(*) FROM trackings WHERE status='已评估'")
    conn.close()

    steps = [
        {'key': 'ingest', 'name': '数据接入', 'metric': f'{stations}站/{records}条',
         'status': 'done', 'hint': f'最新数据日 {latest}', 'link': '/records'},
        {'key': 'baseline', 'name': '基线建模', 'metric': f'{base_groups}组画像',
         'status': 'done' if base_groups else 'pending', 'hint': '站型×设备×场景',
         'link': '/profile'},
        {'key': 'feature', 'name': '特征计算', 'metric': '偏离/环比/ZScore/能效',
         'status': 'done', 'hint': '四类指标并行计算', 'link': '/profile'},
        {'key': 'detect', 'name': '异常判定', 'metric': f'{n_abn}项异常',
         'status': 'done' if n_abn else 'pending', 'hint': '多方法交叉校验',
         'link': '/anomaly'},
        {'key': 'grade', 'name': '分级定责', 'metric': f'严重{n_crit}/警告{n_warn}/提示{n_info}',
         'status': 'done', 'hint': '按偏离与突变程度分级', 'link': '/anomaly'},
        {'key': 'cause', 'name': '归因分析', 'metric': f'{len(causes)}类根因',
         'status': 'done' if n_abn else 'pending', 'hint': '散热/配置/业务/退服',
         'link': '/anomaly'},
        {'key': 'strategy', 'name': '策略生成', 'metric': f'{actions}条节能动作',
         'status': 'doing' if actions else ('done' if n_abn else 'pending'),
         'hint': '生成华为MML脚本', 'link': '/strategy'},
        {'key': 'workorder', 'name': '工单下发', 'metric': f'{alerts_pending}条待处理',
         'status': 'doing' if alerts_pending else 'pending', 'hint': '告警中心派单',
         'link': '/alerts'},
        {'key': 'track', 'name': '成效跟踪', 'metric': f'{trackings}条已评估',
         'status': 'done' if trackings else 'pending', 'hint': '改造前后N天对比',
         'link': '/tracking'},
        {'key': 'close', 'name': '归档结案', 'metric': f'{closed}条已结案',
         'status': 'done' if closed else 'pending', 'hint': '节电率达标归档',
         'link': '/dashboard'},
    ]
    return {'steps': steps, 'abnormal_total': n_abn,
            'level': {'critical': n_crit, 'warning': n_warn, 'info': n_info},
            'causes': sorted([{'cause': k, 'count': v} for k, v in causes.items()],
                             key=lambda x: -x['count'])[:8],
            'thresholds': {'baseline': get_config_float('baseline_threshold', 0.2),
                           'low': get_config_float('low_threshold', 0.15),
                           'mom': get_config_float('mom_threshold', 0.1),
                           'zscore': get_config_float('zscore_threshold', 3.0)}}


@bp.route('/anomaly')
@login_required
def page():
    cfg = {'baseline_threshold': get_config('baseline_threshold', '0.2'),
           'mom_threshold': get_config('mom_threshold', '0.1'),
           'low_threshold': get_config('low_threshold', '0.15'),
           'zscore_threshold': get_config('zscore_threshold', '3.0')}
    return render_template('anomaly.html', cfg=cfg)


@bp.route('/api/anomaly/run', methods=['POST'])
@login_required
def run():
    """保存阈值并重算：环比 + 异常标记"""
    d = request.get_json(force=True)
    try:
        b_thr = float(d.get('baseline_threshold', 0.2))
        m_thr = float(d.get('mom_threshold', 0.1))
        low_thr = float(d.get('low_threshold', 0.15))
        z_thr = float(d.get('zscore_threshold', 3.0))
        if not (0 < b_thr < 2) or not (0 < m_thr < 5) or not (0 < low_thr < 1) or not (1 <= z_thr <= 6):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': '阈值格式不正确（基线0~2，环比0~5，偏低0~1，ZScore1~6）'})
    set_config('baseline_threshold', b_thr)
    set_config('mom_threshold', m_thr)
    set_config('low_threshold', low_thr)
    set_config('zscore_threshold', z_thr)

    t0 = time.time()
    from modules.data_import import reflag_all
    n = reflag_all()
    cost = round(time.time() - t0, 2)

    try:
        from modules.alerts import api_generate_alert_for_records
        api_generate_alert_for_records()
    except Exception:
        pass

    log_op(session['username'], session['role'], '异常识别', '运行识别',
           f'基线{b_thr}，环比{m_thr}，偏低{low_thr}，Z{z_thr}，重标{n}条，耗时{cost}s')
    return jsonify({'ok': True, 'msg': f'识别完成，重标{n}条记录，耗时{cost}s。已同步生成新告警。',
                    'cost': cost})


@bp.route('/api/anomaly/list')
@login_required
def api_list():
    return jsonify({'ok': True, 'data': get_abnormal_stations()})


@bp.route('/api/anomaly/pipeline')
@login_required
def api_pipeline():
    """异常识别闭环流程图数据（10环节状态 + 根因分布 + 阈值）"""
    return jsonify({'ok': True, 'data': pipeline_status()})


@bp.route('/api/anomaly/ranking')
@login_required
def api_ranking():
    """能效排名：按站型或场景，平均能效比降序（值越高越差）"""
    by = request.args.get('by', 'station_type')
    if by not in ('station_type', 'scenario'):
        by = 'station_type'
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT s.{by} AS dim,
                                   COUNT(DISTINCT s.name) AS station_count,
                                   ROUND(AVG(r.efficiency),4) AS avg_efficiency,
                                   ROUND(SUM(r.electricity),1) AS total_kwh,
                                   ROUND(AVG(r.daily_energy),2) AS avg_daily
                            FROM energy_records r JOIN stations s ON s.name=r.station_name
                            WHERE r.efficiency IS NOT NULL
                            GROUP BY s.{by} ORDER BY avg_efficiency DESC''').fetchall()
    conn.close()
    return jsonify({'ok': True, 'data': [dict(r) for r in rows]})
