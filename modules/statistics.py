# -*- coding: utf-8 -*-
"""能耗统计分析 — 多维分布、趋势、站型/场景对标"""
from flask import Blueprint, jsonify, render_template, request

from database import ENERGY_DB, get_db
from modules.auth import login_required

bp = Blueprint('statistics', __name__)

DIMS = {'station_type': 's.station_type', 'device_type': 'r.device_type',
        'scenario': 's.scenario', 'month': "substr(r.stat_date,1,7)"}


@bp.route('/statistics')
@login_required
def page():
    return render_template('statistics.html')


@bp.route('/api/stats/distribution')
@login_required
def distribution():
    """分布统计：记录数、用电量合计按维度分组"""
    dim = request.args.get('dim', 'station_type')
    col = DIMS.get(dim, DIMS['station_type'])
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT {col} AS label, COUNT(*) AS cnt,
                                   ROUND(SUM(r.electricity),1) AS total_kwh,
                                   ROUND(AVG(r.daily_energy),2) AS avg_daily
                            FROM energy_records r JOIN stations s ON s.name=r.station_name
                            GROUP BY {col} ORDER BY total_kwh DESC''').fetchall()
    conn.close()
    return jsonify({'ok': True, 'labels': [r['label'] for r in rows],
                    'counts': [r['cnt'] for r in rows],
                    'sums': [r['total_kwh'] for r in rows],
                    'avg_daily': [r['avg_daily'] for r in rows]})


@bp.route('/api/stats/trend')
@login_required
def trend():
    """趋势：按日/月聚合的总量与均值"""
    gran = request.args.get('gran', 'month')
    expr = "substr(r.stat_date,1,7)" if gran == 'month' else 'r.stat_date'
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT {expr} AS label,
                                   ROUND(SUM(r.electricity),1) AS total,
                                   ROUND(AVG(r.daily_energy),2) AS avg_daily
                            FROM energy_records r GROUP BY {expr} ORDER BY label''').fetchall()
    conn.close()
    return jsonify({'ok': True, 'labels': [r['label'] for r in rows],
                    'total': [r['total'] for r in rows],
                    'avg': [r['avg_daily'] for r in rows]})


@bp.route('/api/stats/benchmark')
@login_required
def benchmark():
    """对标：站型/场景维度的总量、平均日能耗、平均能效、异常占比"""
    conn = get_db(ENERGY_DB)
    out = {}
    for dim in ('station_type', 'scenario'):
        rows = conn.execute(f'''SELECT s.{dim} AS dim,
                                       ROUND(SUM(r.electricity),1) AS total_kwh,
                                       ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                       ROUND(AVG(r.efficiency),4) AS avg_efficiency,
                                       ROUND(SUM(r.is_abnormal)*100.0/COUNT(*),1) AS abnormal_ratio
                                FROM energy_records r JOIN stations s ON s.name=r.station_name
                                GROUP BY s.{dim} ORDER BY total_kwh DESC''').fetchall()
        out[dim] = [dict(r) for r in rows]
    conn.close()
    return jsonify({'ok': True, 'data': out})
