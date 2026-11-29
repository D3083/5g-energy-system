# -*- coding: utf-8 -*-
"""节能成效跟踪与碳核算 — 改造前后N天对比、实际节电率、碳减排量"""
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request, session

from database import (ENERGY_DB, get_config_float, get_config_int, get_db,
                      log_op, now_str)
from modules.auth import login_required

bp = Blueprint('tracking', __name__)


def avg_daily_in_range(station_name, start, end):
    """指定日期区间内的基站日均能耗（按日汇总各设备后取平均；无数据返回None）"""
    conn = get_db(ENERGY_DB)
    row = conn.execute('''SELECT AVG(day_total) AS v FROM (
                              SELECT stat_date, SUM(daily_energy) AS day_total
                              FROM energy_records
                              WHERE station_name=? AND stat_date>=? AND stat_date<?
                              GROUP BY stat_date)''',
                       (station_name, start, end)).fetchone()
    conn.close()
    return row['v'] if row and row['v'] is not None else None


def compute_tracking(t):
    """计算单条跟踪记录的前后能耗、实际节电率、节电量、碳减排；返回更新字段dict"""
    days = get_config_int('track_days', 30)
    factor = get_config_float('carbon_factor', 0.5703)
    try:
        d0 = datetime.strptime(t['implement_date'], '%Y-%m-%d')
    except (ValueError, TypeError):
        return {'status': '日期无效'}
    before = avg_daily_in_range(t['station_name'],
                                (d0 - timedelta(days=days)).strftime('%Y-%m-%d'),
                                t['implement_date'])
    after = avg_daily_in_range(t['station_name'], t['implement_date'],
                               (d0 + timedelta(days=days)).strftime('%Y-%m-%d'))
    if before is None or after is None:
        return {'before_energy': before, 'after_energy': after, 'status': '待数据'}
    actual_rate = round((before - after) / before, 4) if before else 0
    actual_saving = round((before - after) * days, 1)
    carbon = round(actual_saving * factor, 1)
    return {'before_energy': round(before, 2), 'after_energy': round(after, 2),
            'actual_rate': actual_rate, 'actual_saving': actual_saving,
            'carbon': carbon, 'status': '已评估'}


@bp.route('/tracking')
@login_required
def page():
    return render_template('tracking.html')


@bp.route('/api/tracking')
@login_required
def api_list():
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM trackings ORDER BY implement_date DESC, id DESC').fetchall()]
    conn.close()
    return jsonify({'ok': True, 'data': rows, 'track_days': get_config_int('track_days', 30)})


@bp.route('/api/tracking/add', methods=['POST'])
@login_required
def add():
    d = request.get_json(force=True)
    station = (d.get('station_name') or '').strip()
    measure = (d.get('measure_type') or '').strip()
    impl_date = (d.get('implement_date') or '').strip()
    if not station or not measure or not impl_date:
        return jsonify({'ok': False, 'msg': '基站、措施类型、实施日期均不能为空'})
    try:
        datetime.strptime(impl_date, '%Y-%m-%d')
    except ValueError:
        return jsonify({'ok': False, 'msg': '实施日期格式应为YYYY-MM-DD'})
    conn = get_db(ENERGY_DB)
    if not conn.execute('SELECT 1 FROM stations WHERE name=?', (station,)).fetchone():
        conn.close()
        return jsonify({'ok': False, 'msg': '基站不存在，请先在数据管理中建档'})
    # 预估节电率取策略库同名措施区间中值
    s = conn.execute('SELECT saving_min,saving_max FROM strategies WHERE name=?', (measure,)).fetchone()
    est = round((s['saving_min'] + s['saving_max']) / 2, 4) if s else None
    conn.execute('''INSERT INTO trackings(station_name,measure_type,implement_date,est_rate,created_at)
                    VALUES(?,?,?,?,?)''', (station, measure, impl_date, est, now_str()))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '成效跟踪', '新增跟踪',
           f'{station} {measure} {impl_date}')
    refresh_one_latest()
    return jsonify({'ok': True, 'msg': '已添加，正在计算成效'})


def refresh_one_latest():
    conn = get_db(ENERGY_DB)
    t = conn.execute('SELECT * FROM trackings ORDER BY id DESC LIMIT 1').fetchone()
    if t:
        upd = compute_tracking(t)
        sets = ','.join(f'{k}=?' for k in upd)
        conn.execute(f'UPDATE trackings SET {sets} WHERE id=?', list(upd.values()) + [t['id']])
        conn.commit()
    conn.close()


@bp.route('/api/tracking/refresh', methods=['POST'])
@login_required
def refresh():
    """重算全部跟踪记录"""
    conn = get_db(ENERGY_DB)
    rows = conn.execute('SELECT * FROM trackings').fetchall()
    for t in rows:
        upd = compute_tracking(t)
        sets = ','.join(f'{k}=?' for k in upd)
        conn.execute(f'UPDATE trackings SET {sets} WHERE id=?', list(upd.values()) + [t['id']])
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '成效跟踪', '重算全部', f'共{len(rows)}条')
    return jsonify({'ok': True, 'msg': f'已重算{len(rows)}条跟踪记录'})


@bp.route('/api/tracking/delete', methods=['POST'])
@login_required
def delete():
    tid = request.get_json(force=True).get('id')
    conn = get_db(ENERGY_DB)
    conn.execute('DELETE FROM trackings WHERE id=?', (tid,))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '成效跟踪', '删除', f'删除跟踪#{tid}')
    return jsonify({'ok': True, 'msg': '已删除'})
