# -*- coding: utf-8 -*-
"""告警中心 — 异常告警自动生成/指派/处理/关闭/统计，串联全系统闭环"""
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_db, log_op, now_str
from modules.auth import login_required

bp = Blueprint('alerts', __name__)


def api_generate_alert_for_records():
    """公共函数：为 energy_records 中已标红但未生成告警的记录创建告警
    （由异常识别、数据入库等流程自动调用）"""
    from database import ENERGY_DB, get_db, now_str, get_config_float
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''
        SELECT r.*, s.station_type, s.scenario,
        base.avg_daily as baseline_avg
        FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name
        LEFT JOIN baselines base ON base.station_type=s.station_type
            AND base.device_type=r.device_type AND base.scenario=s.scenario
        WHERE r.is_abnormal=1 AND r.stat_date>=date('now','-7 day')
          AND NOT EXISTS(
            SELECT 1 FROM alerts a WHERE a.station_name=r.station_name
              AND a.device_type=r.device_type AND a.status IN ('pending','processing'))
        ORDER BY r.stat_date DESC
    ''').fetchall()
    created = 0
    now = now_str()
    seen = set()  # 同一站点+设备只生成一条告警，避免逐日刷屏
    for r in rows:
        key = (r['station_name'], r['device_type'])
        if key in seen:
            continue
        seen.add(key)
        daily = r['daily_energy'] or 0
        base_avg = r['baseline_avg'] or daily
        dev = ((daily - base_avg) / base_avg * 100) if base_avg else 0
        level = 'critical' if dev > 50 else ('warning' if dev > 25 else 'info')
        title = f"{r['station_name']} {r['device_type']} 能耗异常"
        detail = f"统计日{r['stat_date']}，日均能耗{daily} kWh，基线均值{round(base_avg,1)} kWh，偏离{round(dev,1)}%"
        conn.execute('''INSERT INTO alerts(record_id,station_name,station_type,scenario,device_type,
            alert_type,level,title,detail,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (r['id'], r['station_name'], r['station_type'], r['scenario'], r['device_type'],
                      '基线偏离', level, title, detail, 'pending', now, now))
        created += 1
    conn.commit()
    conn.close()
    return created


# 状态翻译
STATUS_CN = {
    'pending': '待处理',
    'processing': '处理中',
    'resolved': '已解决',
    'ignored': '已忽略',
}
LEVEL_CN = {
    'info': '提示',
    'warning': '警告',
    'critical': '严重',
}

# ---- 社会服务视角：SLA 承诺时限（小时）与场景社会属性 ----
SLA_HOURS = {'critical': 4, 'warning': 24, 'info': 72}
SOCIAL_TAG = {
    '交通枢纽': '重点保障·交通', '高校': '重点保障·教育', '商圈': '高影响·商业',
    '住宅区': '民生·居民', '工业园区': '生产·企业', '旅游景区': '服务·游客',
}
USERS_BASE = {'宏站': 1500, '室分': 600, '分布式皮基站': 200}
USERS_FACTOR = {'商圈': 1.5, '高校': 1.8, '交通枢纽': 2.0,
                '住宅区': 1.2, '工业园区': 0.8, '旅游景区': 0.6}


def _impact_users(stype, scenario):
    return int(round(USERS_BASE.get(stype or '', 800) * USERS_FACTOR.get(scenario or '', 1.0)))


def _decorate(r):
    """补充 SLA、社会属性、影响用户、位置等民生字段"""
    now = datetime.now()
    try:
        created = datetime.strptime((r.get('created_at') or '')[:19], '%Y-%m-%d %H:%M:%S')
    except Exception:
        created = now
    sla_h = SLA_HOURS.get(r['level'], 24)
    age_h = (now - created).total_seconds() / 3600.0
    remain = sla_h - age_h
    closed = r['status'] in ('resolved', 'ignored')
    if closed:
        state = '已处置'
    elif remain < 0:
        state = '已超时'
    elif remain <= sla_h * 0.25:
        state = '即将超时'
    else:
        state = '正常'
    r['sla_hours'] = sla_h
    r['sla_deadline'] = (created + timedelta(hours=sla_h)).strftime('%Y-%m-%d %H:%M')
    r['age_hours'] = round(age_h, 1)
    r['sla_remain'] = round(remain, 1)
    r['sla_state'] = state
    r['overdue'] = 1 if state == '已超时' else 0
    r['social_tag'] = SOCIAL_TAG.get(r.get('scenario') or '', '一般区域')
    users = _impact_users(r.get('station_type'), r.get('scenario'))
    r['impact_users'] = users
    r['impact_level'] = '高' if users >= 2000 else ('中' if users >= 1000 else '低')
    return r


@bp.route('/alerts')
@login_required
def page():
    return render_template('alerts.html')


@bp.route('/api/alerts')
@login_required
def api_list():
    """告警列表，支持多条件筛选"""
    conn = get_db(ENERGY_DB)
    cond, params = ['1=1'], []
    if request.args.get('status'):
        cond.append('a.status=?'); params.append(request.args['status'])
    if request.args.get('level'):
        cond.append('a.level=?'); params.append(request.args['level'])
    if request.args.get('alert_type'):
        cond.append('a.alert_type=?'); params.append(request.args['alert_type'])
    if request.args.get('station'):
        cond.append('a.station_name LIKE ?'); params.append('%' + request.args['station'] + '%')
    if request.args.get('scenario'):
        cond.append('a.scenario=?'); params.append(request.args['scenario'])

    where = ' AND '.join(cond)
    rows = [dict(r) for r in conn.execute(
        f'SELECT a.*, s.name as _strategy_name, t.measure_type as _tracking_measure, '
        f'm.district AS district, m.area AS area, m.address AS address '
        f'FROM alerts a '
        f'LEFT JOIN strategies s ON s.id=a.strategy_id '
        f'LEFT JOIN trackings t ON t.id=a.tracking_id '
        f'LEFT JOIN station_meta m ON m.station_name=a.station_name '
        f'WHERE {where} ORDER BY CASE a.level WHEN "critical" THEN 0 WHEN "warning" THEN 1 ELSE 2 END, a.created_at DESC',
        params).fetchall()]
    conn.close()
    for r in rows:
        r['status_cn'] = STATUS_CN.get(r['status'], r['status'])
        r['level_cn'] = LEVEL_CN.get(r['level'], r['level'])
        _decorate(r)
    # SLA / 社会属性筛选
    if request.args.get('sla') == 'overdue':
        rows = [r for r in rows if r['overdue']]
    elif request.args.get('sla') == 'warn':
        rows = [r for r in rows if r['sla_state'] == '即将超时']
    if request.args.get('social') == 'key':
        rows = [r for r in rows if r['social_tag'].startswith('重点保障')]
    elif request.args.get('social') == 'high':
        rows = [r for r in rows if r['impact_level'] == '高']
    return jsonify({'ok': True, 'data': rows})


@bp.route('/api/alerts/stats')
@login_required
def api_stats():
    """告警统计：各状态/级别/类型计数（侧边栏/看板用）"""
    conn = get_db(ENERGY_DB)
    stat_rows = conn.execute(
        'SELECT status, COUNT(*) c FROM alerts GROUP BY status').fetchall()
    level_rows = conn.execute(
        'SELECT level, COUNT(*) c FROM alerts GROUP BY level').fetchall()
    today = datetime.now().strftime('%Y-%m-%d')
    today_rows = conn.execute(
        "SELECT COUNT(*) c FROM alerts WHERE DATE(created_at)=?", (today,)).fetchone()['c']
    # 平均处理时长（已解决）
    avg_row = conn.execute(
        "SELECT AVG(julianday(updated_at)-julianday(created_at)) FROM alerts WHERE status='resolved'"
    ).fetchone()
    avg_days = avg_row[0] if avg_row[0] else 0
    # 关联统计
    pending_cnt = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='pending'").fetchone()['c']
    resolved_cnt = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='resolved'").fetchone()['c']
    processing_cnt = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='processing'").fetchone()['c']
    # ---- 社会服务指标：SLA 超时 / 达成率 / 重点保障 / 影响用户 ----
    open_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM alerts WHERE status IN ('pending','processing')").fetchall()]
    overdue = warn = 0
    for r in open_rows:
        _decorate(r)
        overdue += r['overdue']
        warn += 1 if r['sla_state'] == '即将超时' else 0
    resolved_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM alerts WHERE status='resolved'").fetchall()]
    on_time = 0
    for r in resolved_rows:
        try:
            created = datetime.strptime((r['created_at'] or '')[:19], '%Y-%m-%d %H:%M:%S')
            closed = datetime.strptime((r.get('updated_at') or '')[:19], '%Y-%m-%d %H:%M:%S')
        except Exception:
            created = closed = datetime.now()
        hours = max((closed - created).total_seconds() / 3600.0, 0)
        on_time += 1 if hours <= SLA_HOURS.get(r['level'], 24) else 0
    key_area = sum(1 for r in open_rows if r['social_tag'].startswith('重点保障'))
    affected = sum(r['impact_users'] for r in open_rows)
    high_impact = sum(1 for r in open_rows if r['impact_level'] == '高')
    conn.close()

    status_map = {r['status']: r['c'] for r in stat_rows}
    level_map = {r['level']: r['c'] for r in level_rows}
    total = sum(status_map.values())
    resolution_rate = round(resolved_cnt / total * 100, 1) if total else 0
    sla_rate = round(on_time / len(resolved_rows) * 100, 1) if resolved_rows else 100.0
    return jsonify({'ok': True,
                    'total': total,
                    'pending': pending_cnt,
                    'processing': processing_cnt,
                    'resolved': resolved_cnt,
                    'ignored': status_map.get('ignored', 0),
                    'resolution_rate': resolution_rate,
                    'today_new': today_rows,
                    'avg_resolve_days': round(avg_days, 1),
                    'overdue': overdue,
                    'sla_warn': warn,
                    'sla_rate': sla_rate,
                    'key_area_open': key_area,
                    'high_impact_open': high_impact,
                    'affected_users': affected,
                    'level': {k: level_map.get(k, 0) for k in ('critical', 'warning', 'info')}})


@bp.route('/api/alerts/generate', methods=['POST'])
@login_required
def api_generate():
    """从 energy_records 的异常记录自动生成告警（批量）"""
    conn = get_db(ENERGY_DB)
    # 找到标红但还没生成过告警的记录
    rows = conn.execute('''
        SELECT r.*, s.station_type, s.scenario,
        base.avg_daily as baseline_avg
        FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name
        LEFT JOIN baselines base ON base.station_type=s.station_type
            AND base.device_type=r.device_type AND base.scenario=s.scenario
        WHERE r.is_abnormal=1 AND NOT EXISTS(
            SELECT 1 FROM alerts a WHERE a.record_id=r.id)
          AND NOT EXISTS(
            SELECT 1 FROM alerts a WHERE a.station_name=r.station_name
              AND a.device_type=r.device_type AND a.status IN ('pending','processing'))
    ''').fetchall()
    created = 0
    now = now_str()
    seen = set()
    for r in rows:
        key = (r['station_name'], r['device_type'])
        if key in seen:
            continue
        seen.add(key)
        daily = r['daily_energy'] or 0
        base_avg = r['baseline_avg'] or daily
        dev = ((daily - base_avg) / base_avg * 100) if base_avg else 0
        level = 'critical' if dev > 50 else ('warning' if dev > 25 else 'info')
        title = f"{r['station_name']} {r['device_type']} 能耗异常"
        detail = f"统计日{r['stat_date']}，日均能耗{daily} kWh，基线均值{round(base_avg,1)} kWh，偏离{round(dev,1)}%"
        conn.execute('''INSERT INTO alerts(record_id,station_name,station_type,scenario,device_type,
            alert_type,level,title,detail,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (r['id'], r['station_name'], r['station_type'], r['scenario'], r['device_type'],
                      '基线偏离', level, title, detail, 'pending', now, now))
        created += 1
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '告警中心', '自动生成告警', f'生成{created}条新告警')
    return jsonify({'ok': True, 'msg': f'已生成{created}条新告警', 'created': created})


@bp.route('/api/alerts/update', methods=['POST'])
@login_required
def api_update():
    """更新告警：状态 / 指派 / 关联策略 / 关联跟踪"""
    d = request.get_json(force=True)
    aid = d.get('id')
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM alerts WHERE id=?', (aid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'msg': '告警不存在'})

    updates, params = [], []
    if d.get('status'):
        updates.append('status=?'); params.append(d['status'])
    if d.get('assignee') is not None:
        updates.append('assignee=?'); params.append(d['assignee'] or None)
    if d.get('strategy_id'):
        updates.append('strategy_id=?'); params.append(d['strategy_id'])
    if d.get('tracking_id'):
        updates.append('tracking_id=?'); params.append(d['tracking_id'])
    if d.get('detail_note'):
        new_detail = (row['detail'] or '') + '\n\n[' + now_str() + '] ' + d['detail_note']
        updates.append('detail=?'); params.append(new_detail)
    if updates:
        updates.append('updated_at=?'); params.append(now_str())
        params.append(aid)
        conn.execute(f'UPDATE alerts SET {",".join(updates)} WHERE id=?', params)
    conn.commit()
    conn.close()
    if d.get('status'):
        log_op(session['username'], session['role'], '告警中心', '更新状态',
               f"告警#{aid}→{STATUS_CN.get(d['status'], d['status'])}")
    return jsonify({'ok': True, 'msg': '更新成功'})


@bp.route('/api/alerts/batch_status', methods=['POST'])
@login_required
def api_batch_status():
    """批量处理：指派 / 解决 / 忽略"""
    d = request.get_json(force=True)
    ids = d.get('ids', [])
    action = d.get('action')    # assign / resolve / ignore / processing
    assignee = d.get('assignee')
    if not ids or not action:
        return jsonify({'ok': False, 'msg': '缺少参数'})
    conn = get_db(ENERGY_DB)
    now = now_str()
    if action == 'assign':
        conn.execute("UPDATE alerts SET assignee=?, status='processing', updated_at=? WHERE id IN (%s)"
                     % ','.join('?' * len(ids)), [assignee, now] + ids)
    elif action == 'resolve':
        conn.execute("UPDATE alerts SET status='resolved', updated_at=? WHERE id IN (%s)"
                     % ','.join('?' * len(ids)), [now] + ids)
    elif action == 'ignore':
        conn.execute("UPDATE alerts SET status='ignored', updated_at=? WHERE id IN (%s)"
                     % ','.join('?' * len(ids)), [now] + ids)
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '告警中心', '批量处理',
           f"{action} {len(ids)}条告警")
    return jsonify({'ok': True, 'msg': f'已处理{len(ids)}条告警'})
