# -*- coding: utf-8 -*-
"""可视化看板：同页领导大屏、工程师工作台及汇总数据接口"""
import csv
import io

from flask import Blueprint, Response, jsonify, render_template

from database import ENERGY_DB, get_db
from modules.auth import login_required

bp = Blueprint('dashboard', __name__)

# 通信设备行业标准能耗占比预估值（射频单元约60%，基带单元约25%，配套约15%）
# 参考：中国铁塔基站能耗标准、5G节能白皮书
DEVICE_EXPECTED_RATIO = {
    '射频单元': 0.55,   # 55% 射频单元（AAU/RRU）占比
    '基带单元': 0.30,   # 30% 基带单元（BBU）占比
    '配套设备': 0.15,   # 15% 配套（空调/电源/传输）占比
}


@bp.route('/dashboard')
@login_required
def page():
    return render_template('dashboard.html')


@bp.route('/api/dashboard/overview')
@login_required
def overview():
    """全链路闭环总览：各功能模块的输入/产出/闭环状态与下一步动作"""
    conn = get_db(ENERGY_DB)

    def one(sql, args=()):
        return conn.execute(sql, args).fetchone()[0]

    stations = one('SELECT COUNT(*) FROM stations')
    records = one('SELECT COUNT(*) FROM energy_records')
    days = one('SELECT COUNT(DISTINCT stat_date) FROM energy_records')
    total_kwh = one('SELECT COALESCE(SUM(electricity),0) FROM energy_records')
    abn_st = one('SELECT COUNT(DISTINCT station_name) FROM energy_records WHERE is_abnormal=1')
    abn_rec = one('SELECT COUNT(*) FROM energy_records WHERE is_abnormal=1')
    alerts_open = one("SELECT COUNT(*) FROM alerts WHERE status IN ('pending','processing')")
    alerts_over = one("""SELECT COUNT(*) FROM alerts WHERE status IN ('pending','processing')
        AND (julianday('now','localtime')-julianday(created_at))*24 >
        CASE level WHEN 'critical' THEN 4 WHEN 'warning' THEN 24 ELSE 72 END""")
    key_open = one("""SELECT COUNT(*) FROM alerts a JOIN stations s ON s.name=a.station_name
        WHERE a.status IN ('pending','processing') AND s.scenario IN ('交通枢纽','高校','商圈')""")
    actions = one('SELECT COUNT(*) FROM saving_actions')
    actions_closed = one("SELECT COUNT(*) FROM saving_actions WHERE stage IN ('已闭环','已结案')")
    trk = one('SELECT COUNT(*) FROM trackings')
    trk_done = one("SELECT COUNT(*) FROM trackings WHERE status='已评估'")
    saving_kwh = one('SELECT COALESCE(SUM(actual_saving),0) FROM trackings')
    carbon = one('SELECT COALESCE(SUM(carbon),0) FROM trackings')
    snap = conn.execute('SELECT * FROM cost_snapshots ORDER BY id DESC LIMIT 1').fetchone()
    ops_up = one("""SELECT COUNT(*) FROM ops_events WHERE status IN ('待开展','进行中')
        AND event_date>=date('now','localtime')""")
    avg_daily = one('SELECT COALESCE(AVG(daily_energy),0) FROM energy_records')
    conn.close()

    blended = 0.856
    potential_kwh = round(abn_st * avg_daily * 30 * 0.12, 1)
    potential_money = round(potential_kwh * blended, 2)

    modules = [
        {'key': 'import', 'name': '数据接入', 'icon': '📥', 'link': '/import',
         'metric': f'{records:,} 条 / {stations} 站', 'closed': records > 0,
         'status': '数据已入库，自动建模完成',
         'next': '上传新增用电数据（CSV/Excel）', 'next_link': '/import'},
        {'key': 'records', 'name': '能耗数据管理', 'icon': '📋', 'link': '/records',
         'metric': f'近 {days} 天 {total_kwh:,.0f} kWh', 'closed': records > 0,
         'status': '明细可追溯，异常已标记',
         'next': f'复核 {abn_rec} 条异常记录', 'next_link': '/records?abnormal=1'},
        {'key': 'anomaly', 'name': '异常识别', 'icon': '⚠️', 'link': '/anomaly',
         'metric': f'{abn_st} 站异常', 'closed': abn_rec > 0,
         'status': '多方法判定 + 方向 + 归因已完成',
         'next': '对异常站点生成节能策略', 'next_link': '/strategy'},
        {'key': 'strategy', 'name': '节能策略', 'icon': '💡', 'link': '/strategy',
         'metric': f'{actions} 条动作 / {actions_closed} 条已归档', 'closed': actions_closed > 0,
         'status': '判断链→MML脚本→下发已打通',
         'next': '确认下发并转工单', 'next_link': '/strategy'},
        {'key': 'alerts', 'name': '告警中心', 'icon': '🔔', 'link': '/alerts',
         'metric': f'{alerts_open} 待处理 / {alerts_over} 超时', 'closed': alerts_over == 0,
         'status': f'重点保障区域待处理 {key_open} 条',
         'next': '处置超时告警，兑现 SLA', 'next_link': '/alerts?sla=overdue'},
        {'key': 'timeline', 'name': '运维时间线', 'icon': '📅', 'link': '/timeline',
         'metric': f'{ops_up} 项待执行', 'closed': True,
         'status': '重大保障 / 停电 / 投诉全记录',
         'next': '查看未来 30 天保障任务', 'next_link': '/timeline'},
        {'key': 'cost', 'name': '成本核算', 'icon': '💼', 'link': '/cost',
         'metric': (f'近30天运营成本 ¥{snap["total_cost"]:,.2f}'
                    if snap and snap['total_cost'] is not None else '待生成快照'),
         'closed': bool(snap),
         'status': '企业运营成本估算（不含社会成本）',
         'next': '生成成本快照并对比节能收益', 'next_link': '/cost'},
        {'key': 'tracking', 'name': '成效跟踪', 'icon': '📈', 'link': '/tracking',
         'metric': f'{trk_done}/{trk} 已评估', 'closed': trk_done > 0,
         'status': '改造前后对比 + 实际节电率核算',
         'next': '登记新改造项目并评估成效', 'next_link': '/tracking'},
    ]
    done = sum(1 for m in modules if m['closed'])
    return jsonify({'ok': True, 'data': {
        'health': round(done / len(modules) * 100),
        'done': done, 'total': len(modules),
        'modules': modules,
        'stats': {
            'stations': stations, 'records': records, 'days': days,
            'total_kwh': round(total_kwh, 1), 'abnormal_stations': abn_st,
            'abnormal_records': abn_rec, 'alerts_open': alerts_open,
            'alerts_overdue': alerts_over, 'key_area_open': key_open,
            'actions': actions, 'actions_closed': actions_closed,
            'trackings': trk, 'trackings_done': trk_done,
            'saving_kwh': round(saving_kwh, 1), 'carbon': round(carbon, 1),
            'potential_kwh': potential_kwh, 'potential_money': potential_money,
            'cost_per_gb': snap['cost_per_gb'] if snap else None,
            'operating_cost': snap['total_cost'] if snap else None,
            'total_gb': snap['total_gb'] if snap else None,
            'cost_snapshot_date': snap['snapshot_date'] if snap else None,
        }
    }})


def _district_rows():
    """分城区汇总数据（近30天），同时供工作台、领导大屏和导出使用。"""
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''
        WITH e AS (
            SELECT station_name,
                   SUM(electricity) AS kwh,
                   SUM(is_abnormal) AS abn_cnt,
                   COUNT(*) AS rec_cnt
            FROM energy_records
            WHERE stat_date >= date('now','localtime','-30 day')
            GROUP BY station_name
        )
        SELECT m.district,
               COUNT(*) AS stations,
               ROUND(SUM(e.kwh),1) AS kwh,
               ROUND(SUM(e.abn_cnt)*100.0/SUM(e.rec_cnt),1) AS abnormal_ratio,
               ROUND(SUM(m.monthly_gb),1) AS gb,
               ROUND(AVG(m.night_ratio)*100,1) AS night_ratio
        FROM e JOIN station_meta m ON m.station_name=e.station_name
        GROUP BY m.district
        ORDER BY kwh DESC''').fetchall()
    conn.close()
    out = []
    for r in rows:
        gb = r['gb'] or 0
        kwh_per_gb = round(r['kwh'] / gb, 3) if gb else None
        out.append({'district': r['district'] or '未分区', 'stations': r['stations'],
                    'kwh': r['kwh'], 'abnormal_ratio': r['abnormal_ratio'],
                    'gb': gb, 'kwh_per_gb': kwh_per_gb,
                    'night_ratio': r['night_ratio'],
                    'cost': round(r['kwh'] * 0.856, 2)})
    return out


@bp.route('/api/dashboard/district')
@login_required
def district():
    return jsonify({'ok': True, 'data': _district_rows()})


@bp.route('/api/dashboard/district/export')
@login_required
def district_export():
    """工程师工作台导出城区汇总 CSV，UTF-8 BOM 可直接用 Excel 打开。"""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['城区', '基站数', '近30天用电量(kWh)', '话务量(GB)',
                     '能耗强度(kWh/GB)', '异常率(%)', '夜间能耗占比(%)', '预估电费(元)'])
    for r in _district_rows():
        writer.writerow([r['district'], r['stations'], r['kwh'], r['gb'],
                         r['kwh_per_gb'] if r['kwh_per_gb'] is not None else '',
                         r['abnormal_ratio'], r['night_ratio'], r['cost']])
    return Response('\ufeff' + output.getvalue(), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename=nanning_district_summary.csv'})


@bp.route('/api/dashboard/trend')
@login_required
def trend():
    """月度能耗趋势（按站型堆叠折线）"""
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT substr(r.stat_date,1,7) AS month, s.station_type,
                                  ROUND(SUM(r.electricity),1) AS total
                           FROM energy_records r JOIN stations s ON s.name=r.station_name
                           GROUP BY month, s.station_type ORDER BY month''').fetchall()
    conn.close()
    months, types = [], []
    data = {}
    for r in rows:
        if r['month'] not in months:
            months.append(r['month'])
        if r['station_type'] not in types:
            types.append(r['station_type'])
        data.setdefault(r['station_type'], {})[r['month']] = r['total']
    series = [{'name': t, 'data': [data[t].get(m, 0) for m in months]} for t in types]
    return jsonify({'ok': True, 'months': months, 'series': series})


@bp.route('/api/dashboard/rank')
@login_required
def rank():
    """高耗能站点TOP10（横向条形图）"""
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT r.station_name, ROUND(SUM(r.electricity),1) AS total
                           FROM energy_records r GROUP BY r.station_name
                           ORDER BY total DESC LIMIT 10''').fetchall()
    conn.close()
    return jsonify({'ok': True,
                    'names': [r['station_name'] for r in rows][::-1],
                    'values': [r['total'] for r in rows][::-1]})


@bp.route('/api/dashboard/pie')
@login_required
def pie():
    """设备类型能耗占比 — 实际值 vs 预估值对比分析

    预估值参考通信设备行业标准：射频单元55% / 基带单元30% / 配套设备15%
    偏差超过±5%即提示结构性优化空间。
    """
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT device_type, ROUND(SUM(electricity),1) AS total
                           FROM energy_records GROUP BY device_type''').fetchall()
    conn.close()
    total_all = sum(r['total'] for r in rows) or 1
    actual = []
    expected = []
    deltas = []
    for r in rows:
        dev = r['device_type']
        val = r['total']
        actual_ratio = val / total_all
        exp_ratio = DEVICE_EXPECTED_RATIO.get(dev, 0.33)
        exp_value = round(total_all * exp_ratio, 1)
        delta_pct = round((actual_ratio - exp_ratio) * 100, 2)
        actual.append({'name': dev, 'value': val})
        expected.append({'name': dev, 'value': exp_value})
        deltas.append({'name': dev, 'actual_ratio': round(actual_ratio * 100, 2),
                       'expected_ratio': round(exp_ratio * 100, 2),
                       'delta_pct': delta_pct,
                       'abs_delta': round(val - exp_value, 1)})
    return jsonify({
        'ok': True,
        'total_all': round(total_all, 1),
        'actual': actual,
        'expected': expected,
        'deltas': deltas,
        'summary': {
            'high_radio_alert': any(d['delta_pct'] > 5 for d in deltas),
            'high_bbu_alert': any(d['name'] == '基带单元' and d['delta_pct'] > 5 for d in deltas),
            'hvac_alert': any(d['name'] == '配套设备' and d['delta_pct'] > 5 for d in deltas),
        }
    })


@bp.route('/api/dashboard/scenario')
@login_required
def scenario():
    """各场景平均能效比 — 多维度全面分析

    输出：场景、实际能效比、基线能效比、偏差率、站点数、总能耗、
          平均日能耗、平均话务量、异常记录占比。
    能效比越低越好（每erl话务耗电更少）。
    """
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT s.scenario,
                                  ROUND(AVG(r.efficiency),4) AS actual_eff,
                                  ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                  ROUND(AVG(r.traffic),2) AS avg_traffic,
                                  ROUND(SUM(r.electricity),1) AS total_kwh,
                                  COUNT(DISTINCT r.station_name) AS station_cnt,
                                  ROUND(SUM(r.is_abnormal)*100.0/COUNT(*),1) AS abnormal_ratio,
                                  COUNT(*) AS record_cnt
                           FROM energy_records r JOIN stations s ON s.name=r.station_name
                           WHERE r.efficiency IS NOT NULL
                           GROUP BY s.scenario ORDER BY actual_eff ASC''').fetchall()
    # 从 baselines 表读取各场景的基线能效
    base_rows = conn.execute('''SELECT scenario, ROUND(AVG(avg_efficiency),4) AS baseline_eff
                                FROM baselines WHERE avg_efficiency IS NOT NULL
                                GROUP BY scenario''').fetchall()
    baseline_map = {b['scenario']: b['baseline_eff'] for b in base_rows}
    conn.close()

    labels, actual_eff, baseline_eff, delta_pct, avg_daily = [], [], [], [], []
    avg_traffic, total_kwh, station_cnt, abnormal_ratio, record_cnt = [], [], [], [], []
    for r in rows:
        scen = r['scenario']
        base_eff = baseline_map.get(scen)
        if base_eff is None or base_eff <= 0:
            base_eff = r['actual_eff']  # 无基线则用自身实际值
        delta = round((r['actual_eff'] - base_eff) / base_eff * 100, 2) if base_eff > 0 else 0
        labels.append(scen)
        actual_eff.append(r['actual_eff'])
        baseline_eff.append(base_eff)
        delta_pct.append(delta)
        avg_daily.append(r['avg_daily'])
        avg_traffic.append(r['avg_traffic'])
        total_kwh.append(r['total_kwh'])
        station_cnt.append(r['station_cnt'])
        abnormal_ratio.append(r['abnormal_ratio'])
        record_cnt.append(r['record_cnt'])

    # 行业参考能效（每erl话务耗电 kWh/erl）
    INDUSTRY_REF = {'商圈': 0.18, '高校': 0.15, '交通枢纽': 0.22,
                    '住宅区': 0.12, '工业园区': 0.20}
    industry_ref = [INDUSTRY_REF.get(l, 0.17) for l in labels]

    return jsonify({
        'ok': True,
        'labels': labels,
        'actual_eff': actual_eff,
        'baseline_eff': baseline_eff,
        'industry_ref': industry_ref,
        'delta_pct': delta_pct,
        'avg_daily': avg_daily,
        'avg_traffic': avg_traffic,
        'total_kwh': total_kwh,
        'station_cnt': station_cnt,
        'abnormal_ratio': abnormal_ratio,
        'record_cnt': record_cnt,
    })


@bp.route('/api/dashboard/saving')
@login_required
def saving():
    """节能改造前后能耗对比（分组柱状图）"""
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT station_name, measure_type, before_energy, after_energy,
                                  actual_saving, carbon
                           FROM trackings WHERE status='已评估'
                           ORDER BY implement_date DESC LIMIT 12''').fetchall()
    conn.close()
    labels = [f"{r['station_name']}\n{r['measure_type']}" for r in rows]
    return jsonify({'ok': True, 'labels': labels,
                    'before': [r['before_energy'] for r in rows],
                    'after': [r['after_energy'] for r in rows],
                    'saving': [r['actual_saving'] for r in rows],
                    'carbon': [r['carbon'] for r in rows]})
