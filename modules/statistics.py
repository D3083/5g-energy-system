# -*- coding: utf-8 -*-
"""能耗统计分析 — 多维分布、趋势、站型/场景对标"""
from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_db, log_op
from modules.auth import login_required
from modules.records import build_where

bp = Blueprint('statistics', __name__)

DIMS = {'station_type': 's.station_type', 'device_type': 'r.device_type',
        'scenario': 's.scenario', 'month': "substr(r.stat_date,1,7)"}
DIST_SORTS = {'total_kwh': 'total_kwh', 'cnt': 'cnt', 'avg_daily': 'avg_daily', 'label': 'label'}
BENCH_SORTS = {'total_kwh': 'total_kwh', 'avg_daily': 'avg_daily',
               'avg_efficiency': 'avg_efficiency', 'abnormal_ratio': 'abnormal_ratio', 'dim': 'dim'}
FILTER_KEYS = ('station', 'station_type', 'scenario', 'device_type', 'district',
               'month', 'date_from', 'date_to', 'abnormal', 'reviewed')


def _sort_sql(args, allowed, default):
    """排序字段和方向均使用白名单，避免把用户输入直接拼进 SQL。"""
    field = allowed.get(args.get('sort', default), default)
    direction = 'ASC' if args.get('order') == 'asc' else 'DESC'
    return f'{field} {direction}'


def _log_query(action, result_count, args):
    filters = {k: args[k] for k in FILTER_KEYS if args.get(k)}
    log_op(session['username'], session['role'], '统计分析', action,
           f'条件{filters or "全部"}，结果{result_count}组')


@bp.route('/statistics')
@login_required
def page():
    return render_template('statistics.html')


@bp.route('/api/stats/distribution')
@login_required
def distribution():
    """分布统计：支持组合筛选、排序及按维度分组。"""
    dim = request.args.get('dim', 'station_type')
    col = DIMS.get(dim, DIMS['station_type'])
    where, params = build_where(request.args)
    order_sql = _sort_sql(request.args, DIST_SORTS, 'total_kwh')
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT {col} AS label, COUNT(*) AS cnt,
                                   ROUND(SUM(r.electricity),1) AS total_kwh,
                                   ROUND(AVG(r.daily_energy),2) AS avg_daily
                            FROM energy_records r JOIN stations s ON s.name=r.station_name
                            WHERE {where}
                            GROUP BY {col} ORDER BY {order_sql}, label ASC''', params).fetchall()
    conn.close()
    _log_query('分布查询', len(rows), request.args)
    return jsonify({'ok': True, 'labels': [r['label'] for r in rows],
                    'counts': [r['cnt'] for r in rows],
                    'sums': [r['total_kwh'] for r in rows],
                    'avg_daily': [r['avg_daily'] for r in rows]})


@bp.route('/api/stats/trend')
@login_required
def trend():
    """趋势：与其他统计图共用组合筛选，时间轴保持升序。"""
    gran = request.args.get('gran', 'month')
    expr = "substr(r.stat_date,1,7)" if gran == 'month' else 'r.stat_date'
    where, params = build_where(request.args)
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT {expr} AS label,
                                   ROUND(SUM(r.electricity),1) AS total,
                                   ROUND(AVG(r.daily_energy),2) AS avg_daily
                            FROM energy_records r JOIN stations s ON s.name=r.station_name
                            WHERE {where}
                            GROUP BY {expr} ORDER BY label ASC''', params).fetchall()
    conn.close()
    _log_query('趋势查询', len(rows), request.args)
    return jsonify({'ok': True, 'labels': [r['label'] for r in rows],
                    'total': [r['total'] for r in rows],
                    'avg': [r['avg_daily'] for r in rows]})


@bp.route('/api/stats/benchmark')
@login_required
def benchmark():
    """站型/场景横向对标，使用同一组合筛选和排序条件。"""
    where, params = build_where(request.args)
    order_sql = _sort_sql(request.args, BENCH_SORTS, 'total_kwh')
    conn = get_db(ENERGY_DB)
    out = {}
    for dim in ('station_type', 'scenario'):
        rows = conn.execute(f'''SELECT s.{dim} AS dim,
                                       ROUND(SUM(r.electricity),1) AS total_kwh,
                                       ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                       ROUND(AVG(r.efficiency),4) AS avg_efficiency,
                                       ROUND(SUM(r.is_abnormal)*100.0/COUNT(*),1) AS abnormal_ratio
                                FROM energy_records r JOIN stations s ON s.name=r.station_name
                                WHERE {where}
                                GROUP BY s.{dim} ORDER BY {order_sql}, dim ASC''', params).fetchall()
        out[dim] = [dict(r) for r in rows]
    conn.close()
    _log_query('对标查询', sum(len(v) for v in out.values()), request.args)
    return jsonify({'ok': True, 'data': out})
