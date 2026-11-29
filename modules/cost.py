# -*- coding: utf-8 -*-
"""能源成本收益核算 — 电价/人工/折旧/折现/NPV/ROI/回收期，与策略推荐和成效跟踪联动"""
from datetime import datetime

from flask import Blueprint, jsonify, render_template, request, session

from database import (ENERGY_DB, get_config_float, get_db, log_op, now_str,
                      set_config)
from modules.auth import login_required

bp = Blueprint('cost', __name__)


@bp.route('/cost')
@login_required
def page():
    cfg = {
        'price': get_config_float('price', 0.75),
        'peak_price': get_config_float('peak_price', 1.28),
        'flat_price': get_config_float('flat_price', 0.78),
        'valley_price': get_config_float('valley_price', 0.36),
        'peak_ratio': get_config_float('peak_ratio', 0.32),
        'flat_ratio': get_config_float('flat_ratio', 0.48),
        'valley_ratio': get_config_float('valley_ratio', 0.2),
        'demand_price': get_config_float('demand_price', 38),
        'pf_target': get_config_float('pf_target', 0.9),
        'pf_penalty': get_config_float('pf_penalty', 0.015),
        'om_cost_station': get_config_float('om_cost_station', 420),
        'site_rent': get_config_float('site_rent', 1500),
        'labor_cost': get_config_float('labor_cost', 1500),
        'equipment_life': get_config_float('equipment_life', 5),
        'depreciation_rate': get_config_float('depreciation_rate', 0.2),
        'discount_rate': get_config_float('discount_rate', 0.04),
        'maintenance_rate': get_config_float('maintenance_rate', 0.05),
        'carbon_factor': get_config_float('carbon_factor', 0.5703),
        # 社会成本（民生/治理视角）
        'carbon_price': get_config_float('carbon_price', 60),
        'outage_hours_year': get_config_float('outage_hours_year', 8),
        'outage_loss_per_user': get_config_float('outage_loss_per_user', 0.6),
        'complaint_rate': get_config_float('complaint_rate', 2.5),
        'complaint_cost': get_config_float('complaint_cost', 120),
        'sla_penalty': get_config_float('sla_penalty', 500),
        'key_event_times': get_config_float('key_event_times', 6),
        'key_event_cost': get_config_float('key_event_cost', 200),
        'renewable_ratio': get_config_float('renewable_ratio', 0.15),
    }
    return render_template('cost.html', cfg=cfg)


@bp.route('/api/cost/config', methods=['POST'])
@login_required
def api_save_config():
    """保存成本参数"""
    d = request.get_json(force=True)
    keys = ['price', 'labor_cost', 'equipment_life', 'depreciation_rate',
            'discount_rate', 'maintenance_rate', 'peak_price', 'flat_price',
            'valley_price', 'peak_ratio', 'flat_ratio', 'valley_ratio',
            'demand_price', 'pf_target', 'pf_penalty', 'om_cost_station', 'site_rent',
            'carbon_price', 'outage_hours_year', 'outage_loss_per_user', 'complaint_rate',
            'complaint_cost', 'sla_penalty', 'key_event_times', 'key_event_cost',
            'renewable_ratio']
    for k in keys:
        if k in d:
            try:
                set_config(k, str(float(d[k])))
            except (ValueError, TypeError):
                pass
    log_op(session['username'], session['role'], '成本核算', '保存参数',
           f"电价{d.get('price')},人工{d.get('labor_cost')}")
    return jsonify({'ok': True, 'msg': '成本参数已更新'})


def analyze_cost():
    """核心：成本收益分析。基于 trackings 表的改造记录，算钱（纯函数，供页面与 API 复用）"""
    price = get_config_float('price', 0.8)
    labor = get_config_float('labor_cost', 1500)
    life = get_config_float('equipment_life', 5)
    dep_rate = get_config_float('depreciation_rate', 0.2)
    disc_rate = get_config_float('discount_rate', 0.04)
    maint_rate = get_config_float('maintenance_rate', 0.05)
    carbon_factor = get_config_float('carbon_factor', 0.5703)

    conn = get_db(ENERGY_DB)
    trackings = [dict(r) for r in conn.execute("""
        SELECT t.*, s.station_type, s.scenario,
        st.investment AS strat_investment, st.name AS strat_name,
        st.saving_min, st.saving_max
        FROM trackings t
        LEFT JOIN stations s ON s.name=t.station_name
        LEFT JOIN strategies st ON st.name=t.measure_type
        ORDER BY t.implement_date DESC
    """).fetchall()]
    conn.close()

    if not trackings:
        return {'summary': _empty_summary(), 'per_station': [],
                'roi_list': [], 'cashflow': [], 'config': _cfg_dict()}

    # 计算每条记录
    results = []
    for t in trackings:
        # 基础数据
        before = t['before_energy'] or 0
        after = t['after_energy'] or before
        actual_saving = t['actual_saving'] if t['actual_saving'] else (before - after) * get_config_float('track_days', 30)
        # 预估总投资：策略推荐值（或按节电率反推：年节电kWh × 单价的2倍作为改造投入）
        est_saving_rate = t['actual_rate'] or ((before - after) / before if before else 0)
        annual_saving_kwh = actual_saving * (365 / max(get_config_float('track_days', 30), 1))
        annual_revenue = annual_saving_kwh * price            # 年节电收益
        carbon_saved = annual_saving_kwh * carbon_factor     # 年碳减排 kg
        # 设备投资估算
        strategy_invest = (t['strat_investment'] or 0) if t['strat_investment'] else None
        if strategy_invest is None:
            # 按站型估算
            st_type = t['station_type'] or ''
            est_equip = {'宏站': 25000, '室分': 12000, '分布式皮基站': 8000}.get(st_type, 15000)
        else:
            est_equip = float(strategy_invest)
        # 总投资 = 设备 + 人工
        total_investment = est_equip + labor
        # 年折旧
        annual_depreciation = est_equip * dep_rate
        # 年维护成本
        annual_maintenance = est_equip * maint_rate
        # 年净收益 = 年节电收益 - 年折旧 - 年维护
        annual_net_profit = annual_revenue - annual_depreciation - annual_maintenance
        # 投资回收期（年）
        payback_years = total_investment / annual_net_profit if annual_net_profit > 0 else None
        # 简单 ROI（5 年累计）
        roi_5yr = None
        if payback_years is not None:
            roi_5yr = round((annual_net_profit * 5 - total_investment) / total_investment * 100, 1)
        # NPV（5 年）
        npv = -total_investment
        for y in range(1, int(life) + 1):
            npv += annual_net_profit / ((1 + disc_rate) ** y)
        npv = round(npv, 2)

        results.append({
            'tracking_id': t['id'],
            'station_name': t['station_name'],
            'measure_type': t['measure_type'],
            'implement_date': t['implement_date'],
            'station_type': t['station_type'],
            'scenario': t['scenario'],
            'annual_saving_kwh': round(annual_saving_kwh, 1),
            'annual_revenue': round(annual_revenue, 2),
            'carbon_saved': round(carbon_saved, 1),
            'total_investment': round(total_investment, 2),
            'annual_net_profit': round(annual_net_profit, 2),
            'payback_years': round(payback_years, 2) if payback_years is not None else None,
            'roi_5yr': roi_5yr,
            'npv': npv,
            'status': t['status'],
            'actual_rate': round(t['actual_rate'] * 100, 1) if t['actual_rate'] else None,
        })

    # 汇总
    s = _summary(results, price, carbon_factor)

    # ROI 排序图
    roi_list = sorted(results, key=lambda x: -(x['roi_5yr'] or -999))[:10]

    # 现金流（按所有改造汇总 5 年）
    cashflow = []
    total_initial_invest = sum(r['total_investment'] for r in results)
    cashflow.append({'year': 0, 'amount': -round(total_initial_invest, 2),
                     'label': f'初始投资 {len(results)} 站', 'type': 'invest'})
    for y in range(1, int(life) + 1):
        year_net = sum(r['annual_net_profit'] for r in results)
        cumulative = total_initial_invest * -1 + year_net * y
        cashflow.append({'year': y, 'amount': round(year_net, 2),
                         'cumulative': round(cumulative, 2),
                         'label': f'第{y}年净收益', 'type': 'profit'})

    return {'summary': s, 'per_station': results,
            'roi_list': roi_list, 'cashflow': cashflow, 'config': _cfg_dict()}


@bp.route('/api/cost/analysis')
@login_required
def api_analysis():
    """成本收益分析（页面接口）"""
    return jsonify({'ok': True, **analyze_cost()})


def _cfg_dict():
    return {
        'price': get_config_float('price', 0.8),
        'labor_cost': get_config_float('labor_cost', 1500),
        'equipment_life': get_config_float('equipment_life', 5),
        'depreciation_rate': get_config_float('depreciation_rate', 0.2),
        'discount_rate': get_config_float('discount_rate', 0.04),
        'maintenance_rate': get_config_float('maintenance_rate', 0.05),
        'carbon_factor': get_config_float('carbon_factor', 0.5703),
    }


def _empty_summary():
    return {'total_investment': 0, 'annual_saving_kwh': 0, 'annual_revenue': 0,
            'annual_net_profit': 0, 'total_carbon_saved': 0,
            'avg_payback': None, 'total_npv': 0, 'project_count': 0}


def _summary(results, price, carbon_factor):
    if not results:
        return _empty_summary()
    return {
        'project_count': len(results),
        'total_investment': round(sum(r['total_investment'] for r in results), 2),
        'annual_saving_kwh': round(sum(r['annual_saving_kwh'] for r in results), 1),
        'annual_revenue': round(sum(r['annual_revenue'] for r in results), 2),
        'annual_net_profit': round(sum(r['annual_net_profit'] for r in results), 2),
        'total_carbon_saved': round(sum(r['carbon_saved'] for r in results), 1),
        'avg_payback': round(sum(r['payback_years'] or 999 for r in results) / len(results), 2),
        'total_npv': round(sum(r['npv'] for r in results), 2),
        'avg_roi_5yr': round(sum(r['roi_5yr'] or 0 for r in results) / len(results), 1),
    }


# ==================== 运营成本分析（贴近现网：分时电价+需量+力调+运维+租费） ====================
def _tariffs():
    return {
        'peak': get_config_float('peak_price', 1.28),
        'flat': get_config_float('flat_price', 0.78),
        'valley': get_config_float('valley_price', 0.36),
        'peak_ratio': get_config_float('peak_ratio', 0.32),
        'flat_ratio': get_config_float('flat_ratio', 0.48),
        'valley_ratio': get_config_float('valley_ratio', 0.20),
        'demand': get_config_float('demand_price', 38),
        'pf_target': get_config_float('pf_target', 0.90),
        'pf_penalty': get_config_float('pf_penalty', 0.015),
        'om': get_config_float('om_cost_station', 420),
        'rent': get_config_float('site_rent', 1500),
        'carbon': get_config_float('carbon_factor', 0.5703),
        'carbon_price': get_config_float('carbon_price', 60),
        'outage_hours_year': get_config_float('outage_hours_year', 8),
        'outage_loss_per_user': get_config_float('outage_loss_per_user', 0.6),
        'complaint_rate': get_config_float('complaint_rate', 2.5),
        'complaint_cost': get_config_float('complaint_cost', 120),
        'sla_penalty': get_config_float('sla_penalty', 500),
        'key_event_times': get_config_float('key_event_times', 6),
        'key_event_cost': get_config_float('key_event_cost', 200),
        'renewable_ratio': get_config_float('renewable_ratio', 0.15),
    }


# 影响用户估算：站型基础用户数 × 场景社会影响系数
STATION_USERS = {'宏站': 1500, '室分': 600, '分布式皮基站': 200}
SCENARIO_USERS = {'商圈': 1.5, '高校': 1.8, '交通枢纽': 2.0,
                  '住宅区': 1.2, '工业园区': 0.8, '旅游景区': 0.6}
KEY_SCENARIOS = ('交通枢纽', '高校', '商圈')


def impact_users(station_type, scenario):
    """估算单站覆盖影响用户数（民生口径）"""
    base = STATION_USERS.get(station_type or '', 800)
    factor = SCENARIO_USERS.get(scenario or '', 1.0)
    return int(round(base * factor))


def blended_price():
    """分时加权电价（元/kWh）"""
    t = _tariffs()
    total_ratio = t['peak_ratio'] + t['flat_ratio'] + t['valley_ratio'] or 1
    return round((t['peak'] * t['peak_ratio'] + t['flat'] * t['flat_ratio'] +
                  t['valley'] * t['valley_ratio']) / total_ratio, 4)


def analyze_operating_cost(days=30, group_by='station_type', limit=50):
    """按站点核算运营成本：
       电费(峰谷分时) + 需量电费 + 力调电费 + 运维 + 场地租费 → 单站成本 / 单GB成本
       并汇总节能收益（来自已评估的改造跟踪）
    """
    t = _tariffs()
    blended = blended_price()
    months = days / 30.0
    conn = get_db(ENERGY_DB)
    if group_by not in ('station_type', 'scenario', 'district'):
        group_by = 'station_type'
    rows = conn.execute(f'''
        SELECT s.name, s.station_type, s.scenario, s.district,
               COALESCE(SUM(r.electricity),0) AS kwh,
               COALESCE(AVG(m.power_factor),0.92) AS pf,
               COALESCE(MAX(m.contracted_kva),10) AS kva,
               COALESCE(MAX(m.monthly_gb),0) AS monthly_gb
        FROM stations s
        LEFT JOIN energy_records r ON r.station_name=s.name
             AND r.stat_date >= (SELECT date(MAX(stat_date), ?) FROM energy_records)
        LEFT JOIN station_meta m ON m.station_name=s.name
        GROUP BY s.name ORDER BY kwh DESC''', (f'-{days - 1} day',)).fetchall()

    trak = {r['station_name']: dict(r) for r in conn.execute('''
        SELECT station_name, SUM(actual_saving) AS saving,
               SUM(COALESCE(carbon,0)) AS carbon, AVG(actual_rate) AS rate
        FROM trackings WHERE status='已评估' GROUP BY station_name''').fetchall()}
    conn.close()

    per_station, groups = [], {}
    for r in rows:
        if not r['kwh']:
            continue
        months_i = max(months, 0.1)
        energy_cost = r['kwh'] * blended
        demand_cost = r['kva'] * t['demand'] * months_i
        pf = r['pf'] or 0.92
        pf_cost = 0.0
        if pf < t['pf_target']:
            pf_cost = energy_cost * t['pf_penalty'] * round((t['pf_target'] - pf) / 0.01, 2)
        elif pf >= t['pf_target']:
            pf_cost = -energy_cost * t['pf_penalty'] * 0.75  # 力调奖励
        om = t['om'] * months_i
        rent = t['rent'] * months_i
        total = energy_cost + demand_cost + pf_cost + om + rent
        gb = (r['monthly_gb'] or 0) * months_i
        # ---- 社会成本（民生口径）----
        users = impact_users(r['station_type'], r['scenario'])
        outage_cost = users * t['outage_loss_per_user'] * (t['outage_hours_year'] / 12.0)
        complaint_cost = users / 10000.0 * t['complaint_rate'] * t['complaint_cost']
        carbon_social = r['kwh'] * t['carbon'] * (1 - t['renewable_ratio']) * t['carbon_price'] / 1000.0
        key_event = (t['key_event_cost'] * t['key_event_times'] / 12.0
                     if r['scenario'] in KEY_SCENARIOS else 0.0)
        social = outage_cost + complaint_cost + carbon_social + key_event
        comprehensive = total + social
        item = {
            'station_name': r['name'], 'station_type': r['station_type'],
            'scenario': r['scenario'], 'district': r['district'] or '',
            'kwh': round(r['kwh'], 1),
            'energy_cost': round(energy_cost, 2),
            'demand_cost': round(demand_cost, 2),
            'pf_cost': round(pf_cost, 2),
            'om_cost': round(om, 2), 'rent_cost': round(rent, 2),
            'total_cost': round(total, 2),
            'gb': round(gb, 1),
            'cost_per_gb': round(total / gb, 3) if gb else None,
            'cost_per_kwh': round(total / r['kwh'], 3) if r['kwh'] else None,
            'saving_kwh': round(trak.get(r['name'], {}).get('saving') or 0, 1),
            'saving_amount': round((trak.get(r['name'], {}).get('saving') or 0) * blended, 2),
            'carbon_saved': round(trak.get(r['name'], {}).get('carbon') or 0, 1),
            'users': users,
            'outage_cost': round(outage_cost, 2),
            'complaint_cost': round(complaint_cost, 2),
            'carbon_social_cost': round(carbon_social, 2),
            'key_event_cost': round(key_event, 2),
            'social_cost': round(social, 2),
            'comprehensive_cost': round(comprehensive, 2),
            'comprehensive_cost_per_gb': round(comprehensive / gb, 3) if gb else None,
        }
        per_station.append(item)
        g = groups.setdefault(r[group_by] or '未分类',
                              {'dim': r[group_by] or '未分类', 'stations': 0, 'kwh': 0,
                               'total_cost': 0, 'gb': 0, 'saving_amount': 0,
                               'social_cost': 0, 'comprehensive_cost': 0})
        g['stations'] += 1
        g['kwh'] += item['kwh']
        g['total_cost'] += item['total_cost']
        g['social_cost'] += item['social_cost']
        g['comprehensive_cost'] += item['comprehensive_cost']
        g['gb'] += item['gb']
        g['saving_amount'] += item['saving_amount']

    group_list = []
    for g in groups.values():
        g['kwh'] = round(g['kwh'], 1)
        g['total_cost'] = round(g['total_cost'], 2)
        g['gb'] = round(g['gb'], 1)
        g['saving_amount'] = round(g['saving_amount'], 2)
        g['social_cost'] = round(g['social_cost'], 2)
        g['comprehensive_cost'] = round(g['comprehensive_cost'], 2)
        g['cost_per_gb'] = round(g['total_cost'] / g['gb'], 3) if g['gb'] else None
        g['comprehensive_cost_per_gb'] = (
            round(g['comprehensive_cost'] / g['gb'], 3) if g['gb'] else None)
        group_list.append(g)
    group_list.sort(key=lambda x: -x['total_cost'])

    tot_kwh = sum(i['kwh'] for i in per_station)
    tot_cost = sum(i['total_cost'] for i in per_station)
    tot_gb = sum(i['gb'] for i in per_station)
    # 跨模块联动：严重告警超 SLA → 社会服务承诺违约成本
    conn2 = get_db(ENERGY_DB)
    sla_overdue = conn2.execute('''SELECT COUNT(*) c FROM alerts
        WHERE level='critical' AND status IN ('pending','processing')
          AND (julianday('now','localtime')-julianday(created_at))*24 > 4''').fetchone()['c']
    conn2.close()
    sla_cost = round(sla_overdue * t['sla_penalty'], 2)
    social_total = round(sum(i['social_cost'] for i in per_station) + sla_cost, 2)
    comp_total = round(tot_cost + social_total, 2)
    summary = {
        'days': days, 'station_count': len(per_station),
        'total_kwh': round(tot_kwh, 1),
        'energy_cost': round(sum(i['energy_cost'] for i in per_station), 2),
        'demand_cost': round(sum(i['demand_cost'] for i in per_station), 2),
        'pf_cost': round(sum(i['pf_cost'] for i in per_station), 2),
        'om_cost': round(sum(i['om_cost'] for i in per_station), 2),
        'rent_cost': round(sum(i['rent_cost'] for i in per_station), 2),
        'total_cost': round(tot_cost, 2),
        'total_gb': round(tot_gb, 1),
        'cost_per_gb': round(tot_cost / tot_gb, 3) if tot_gb else None,
        'cost_per_kwh': round(tot_cost / tot_kwh, 3) if tot_kwh else None,
        'avg_cost_per_station': round(tot_cost / len(per_station), 2) if per_station else 0,
        'saving_kwh': round(sum(i['saving_kwh'] for i in per_station), 1),
        'saving_amount': round(sum(i['saving_amount'] for i in per_station), 2),
        'carbon_saved': round(sum(i['carbon_saved'] for i in per_station), 1),
        'blended_price': blended,
        # ---- 社会成本与综合成本 ----
        'affected_users': sum(i['users'] for i in per_station),
        'outage_cost': round(sum(i['outage_cost'] for i in per_station), 2),
        'complaint_cost': round(sum(i['complaint_cost'] for i in per_station), 2),
        'carbon_social_cost': round(sum(i['carbon_social_cost'] for i in per_station), 2),
        'key_event_cost': round(sum(i['key_event_cost'] for i in per_station), 2),
        'sla_overdue': sla_overdue,
        'sla_penalty_cost': sla_cost,
        'social_cost': social_total,
        'comprehensive_cost': comp_total,
        'comprehensive_cost_per_gb': round(comp_total / tot_gb, 3) if tot_gb else None,
        'social_ratio': round(social_total / comp_total * 100, 1) if comp_total else 0,
    }
    return {'summary': summary, 'groups': group_list,
            'top_cost': per_station[:limit], 'tariffs': t}


@bp.route('/api/cost/operating')
@login_required
def api_operating():
    days = request.args.get('days', default=30, type=int)
    group = request.args.get('group', 'station_type')
    if days not in (7, 30, 90):
        days = 30
    return jsonify({'ok': True, **analyze_operating_cost(days=days, group_by=group)})


def snapshot_costs(days=30):
    """生成成本快照（供闭环编排自动调用，留存历史趋势）"""
    data = analyze_operating_cost(days=days)
    s = data['summary']
    conn = get_db(ENERGY_DB)
    conn.execute('''INSERT INTO cost_snapshots(snapshot_date,station_count,total_kwh,
        energy_cost,demand_cost,pf_cost,om_cost,rent_cost,total_cost,total_gb,cost_per_gb,
        saving_kwh,saving_amount,carbon_saved,
        social_cost,comprehensive_cost,comprehensive_cost_per_gb,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                 (datetime.now().strftime('%Y-%m-%d'), s['station_count'], s['total_kwh'],
                  s['energy_cost'], s['demand_cost'], s['pf_cost'], s['om_cost'],
                  s['rent_cost'], s['total_cost'], s['total_gb'], s['cost_per_gb'],
                  s['saving_kwh'], s['saving_amount'], s['carbon_saved'],
                  s['social_cost'], s['comprehensive_cost'],
                  s['comprehensive_cost_per_gb'], now_str()))
    conn.commit()
    conn.close()
    return s


@bp.route('/api/cost/snapshot', methods=['POST'])
@login_required
def api_snapshot():
    s = snapshot_costs()
    log_op(session['username'], session['role'], '成本核算', '生成快照',
           f"总成本{s['total_cost']}元，单GB成本{s['cost_per_gb']}")
    return jsonify({'ok': True, 'msg': '成本快照已生成', 'data': s})


@bp.route('/api/cost/snapshots')
@login_required
def api_snapshots():
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM cost_snapshots ORDER BY id DESC LIMIT 30').fetchall()]
    conn.close()
    return jsonify({'ok': True, 'data': rows})
