# -*- coding: utf-8 -*-
"""能耗数据管理 — 多条件查询/新增/修改/删除/批量维护/一键异常筛选/复核弹窗"""
from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_config_float, get_db, log_op, now_str
from modules.auth import login_required
from modules.data_import import compute_derived, mark_abnormal

bp = Blueprint('records', __name__)


def build_where(args):
    cond, params = ['1=1'], []
    if args.get('station'):
        cond.append('r.station_name LIKE ?')
        params.append(f"%{args['station']}%")
    if args.get('station_type'):
        cond.append('s.station_type=?')
        params.append(args['station_type'])
    if args.get('scenario'):
        cond.append('s.scenario=?')
        params.append(args['scenario'])
    if args.get('device_type'):
        cond.append('r.device_type=?')
        params.append(args['device_type'])
    if args.get('district'):
        cond.append('r.station_name IN (SELECT station_name FROM station_meta WHERE district=?)')
        params.append(args['district'])
    if args.get('month'):
        cond.append("substr(r.stat_date,1,7)=?")
        params.append(args['month'])
    if args.get('date_from'):
        cond.append('r.stat_date>=?')
        params.append(args['date_from'])
    if args.get('date_to'):
        cond.append('r.stat_date<=?')
        params.append(args['date_to'])
    if args.get('abnormal') in ('0', '1'):
        cond.append('r.is_abnormal=?')
        params.append(int(args['abnormal']))
    if args.get('reviewed') in ('0', '1'):
        cond.append('r.reviewed=?')
        params.append(int(args['reviewed']))
    return ' AND '.join(cond), params


@bp.route('/records')
@login_required
def page():
    conn = get_db(ENERGY_DB)
    stations = [r['name'] for r in conn.execute('SELECT name FROM stations ORDER BY name')]
    conn.close()
    return render_template('records.html', stations=stations)


@bp.route('/api/records')
@login_required
def api_list():
    where, params = build_where(request.args)
    page_no = max(int(request.args.get('page', 1)), 1)
    size = min(max(int(request.args.get('size', 20)), 1), 200)
    conn = get_db(ENERGY_DB)
    total = conn.execute(f'''SELECT COUNT(*) c FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name WHERE {where}''', params).fetchone()['c']
    rows = [dict(r) for r in conn.execute(f'''
        SELECT r.*, s.station_type, s.scenario FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name
        WHERE {where} ORDER BY r.stat_date DESC, r.station_name
        LIMIT ? OFFSET ?''', params + [size, (page_no - 1) * size]).fetchall()]
    conn.close()
    filters = {k: v for k, v in request.args.items()
               if k in ('station', 'station_type', 'scenario', 'device_type', 'district',
                        'month', 'date_from', 'date_to', 'abnormal', 'reviewed') and v}
    log_op(session['username'], session['role'], '数据管理', '查询',
           f'条件{filters or "全部"}，第{page_no}页，命中{total}条')
    return jsonify({'ok': True, 'total': total, 'page': page_no, 'size': size, 'data': rows})


@bp.route('/api/records/detail', methods=['GET'])
@login_required
def api_detail():
    """获取单条记录的完整信息 + 异常分析（用于复核弹窗）"""
    rid = request.args.get('id', type=int)
    if not rid:
        return jsonify({'ok': False, 'msg': '缺少id参数'})
    conn = get_db(ENERGY_DB)
    row = conn.execute('''SELECT r.*, s.station_type, s.scenario
                          FROM energy_records r LEFT JOIN stations s ON s.name=r.station_name
                          WHERE r.id=?''', (rid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'msg': '记录不存在'})
    row = dict(row)

    # 异常分析
    analysis = {'reason_type': '正常记录', 'reason_detail': '', 'baseline_daily': None,
                'threshold': get_config_float('baseline_threshold', 0.2),
                'deviation_pct': 0, 'mom_pct': 0}
    if row['is_abnormal']:
        # 1. 基线偏离分析
        base = conn.execute('''SELECT avg_daily, median_daily, p75_daily
                               FROM baselines WHERE station_type=? AND device_type=? AND scenario=?''',
                            (row['station_type'], row['device_type'], row['scenario'])).fetchone()
        if base and base['avg_daily']:
            dev = round((row['daily_energy'] - base['avg_daily']) / base['avg_daily'] * 100, 1)
            analysis['baseline_daily'] = base['avg_daily']
            analysis['deviation_pct'] = dev
            analysis['reason_type'] = '基线偏离'
            analysis['reason_detail'] = f"日均能耗 {row['daily_energy']} kWh，场景基线均值 {base['avg_daily']} kWh，偏离 {dev:+.1f}%，超过阈值 {analysis['threshold']*100:.0f}% 触发标红"

        # 2. 环比激增分析（与前一日期比较）
        prev = conn.execute('''SELECT daily_energy FROM energy_records
                               WHERE station_name=? AND device_type=?
                               AND stat_date < ? ORDER BY stat_date DESC LIMIT 1''',
                            (row['station_name'], row['device_type'], row['stat_date'])).fetchone()
        if prev and prev['daily_energy'] and prev['daily_energy'] > 0:
            mom = round((row['daily_energy'] - prev['daily_energy']) / prev['daily_energy'] * 100, 1)
            analysis['mom_pct'] = mom
            if mom > 10 and analysis['reason_type'] == '基线偏离':
                analysis['reason_type'] = '基线偏离 + 环比激增'
                analysis['reason_detail'] += f"；环比上期 {prev['daily_energy']} kWh 激增 {mom:+.1f}%"
            elif mom > 10:
                analysis['reason_type'] = '环比激增'
                analysis['reason_detail'] = f"日均能耗 {row['daily_energy']} kWh，环比上期 {prev['daily_energy']} kWh 激增 {mom:+.1f}%"

        # 3. 无基线 fallback
        if analysis['reason_type'] == '基线偏离' and not base:
            analysis['reason_type'] = '数据异常'
            analysis['reason_detail'] = f"日均能耗 {row['daily_energy']} kWh 被判为异常（无基线参照，可能是录入或传输错误）"

    conn.close()

    # 状态映射
    if row['reviewed']:
        row['status_label'] = '已复核'
        row['status_color'] = 'green'
    elif row['is_abnormal']:
        row['status_label'] = '异常待复核'
        row['status_color'] = 'red'
    else:
        row['status_label'] = '正常'
        row['status_color'] = 'blue'

    return jsonify({'ok': True, 'record': row, 'analysis': analysis})


@bp.route('/api/records/add', methods=['POST'])
@login_required
def api_add():
    d = request.get_json(force=True)
    required = ['station_name', 'stat_date', 'electricity', 'device_type']
    if any(not str(d.get(k, '')).strip() for k in required):
        return jsonify({'ok': False, 'msg': '基站名称、统计日期、用电量、设备类型均为必填'})
    try:
        elec = float(d['electricity'])
        if elec < 0:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({'ok': False, 'msg': '用电量必须为非负数值'})
    traffic = d.get('traffic')
    try:
        traffic = float(traffic) if traffic not in (None, '') else None
        if traffic is not None and traffic < 0:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({'ok': False, 'msg': '话务量必须为非负数值'})

    period = d.get('period', 'day')
    daily, eff = compute_derived(elec, period, traffic)
    abn = mark_abnormal(d['station_name'], d['device_type'], daily)
    conn = get_db(ENERGY_DB)
    try:
        conn.execute('''INSERT INTO energy_records
            (station_name,stat_date,period,electricity,device_type,traffic,
             daily_energy,efficiency,is_abnormal,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)''',
                     (d['station_name'].strip(), d['stat_date'], period, elec,
                      d['device_type'], traffic, daily, eff, abn, now_str()))
        conn.commit()
    except Exception:
        conn.close()
        return jsonify({'ok': False, 'msg': '该基站该日期该设备类型已存在记录，不可重复新增'})
    conn.close()
    log_op(session['username'], session['role'], '数据管理', '新增',
           f"{d['station_name']} {d['stat_date']} {d['device_type']} {elec}kWh")
    return jsonify({'ok': True, 'msg': '新增成功', 'daily_energy': daily, 'efficiency': eff})


@bp.route('/api/records/update', methods=['POST'])
@login_required
def api_update():
    d = request.get_json(force=True)
    rid = d.get('id')
    try:
        elec = float(d['electricity'])
        if elec < 0:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        return jsonify({'ok': False, 'msg': '用电量必须为非负数值'})
    traffic = d.get('traffic')
    try:
        traffic = float(traffic) if traffic not in (None, '') else None
    except (ValueError, TypeError):
        return jsonify({'ok': False, 'msg': '话务量必须为非负数值'})

    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM energy_records WHERE id=?', (rid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'msg': '记录不存在'})
    daily, eff = compute_derived(elec, row['period'], traffic)
    abn = mark_abnormal(row['station_name'], row['device_type'], daily)
    conn.execute('''UPDATE energy_records SET electricity=?, traffic=?, daily_energy=?,
        efficiency=?, is_abnormal=? WHERE id=?''', (elec, traffic, daily, eff, abn, rid))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '数据管理', '修改',
           f"ID{rid} {row['station_name']} {row['stat_date']} 用电量→{elec}")
    return jsonify({'ok': True, 'msg': '修改成功', 'daily_energy': daily, 'efficiency': eff})


@bp.route('/api/records/delete', methods=['POST'])
@login_required
def api_delete():
    ids = request.get_json(force=True).get('ids', [])
    if not ids:
        return jsonify({'ok': False, 'msg': '请选择要删除的记录'})
    marks = ','.join('?' * len(ids))
    conn = get_db(ENERGY_DB)
    conn.execute(f'DELETE FROM energy_records WHERE id IN ({marks})', ids)
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '数据管理', '批量删除',
           f'删除{len(ids)}条记录')
    return jsonify({'ok': True, 'msg': f'已删除{len(ids)}条记录'})


@bp.route('/api/records/review', methods=['POST'])
@login_required
def api_review():
    """复核：记录复核时间与原因说明，同时重置异常标记
    联动告警中心：自动将该记录关联的告警标记为已解决"""
    d = request.get_json(force=True)
    rid = d.get('id')
    reason = (d.get('review_reason') or '').strip()
    conn = get_db(ENERGY_DB)
    conn.execute('''UPDATE energy_records SET is_abnormal=0, reviewed=1, review_time=?, review_reason=?
        WHERE id=?''', (now_str(), reason or None, rid))
    conn.commit()
    # 联动告警：该记录关联的 pending/processing 告警自动标记 resolved
    try:
        conn.execute("""UPDATE alerts SET status='resolved', updated_at=?
            WHERE record_id=? AND status IN ('pending','processing')""",
                     (now_str(), rid))
        conn.commit()
    except Exception:
        pass
    row = conn.execute('SELECT station_name,stat_date,device_type FROM energy_records WHERE id=?',
                       (rid,)).fetchone()
    conn.close()
    log_op(session['username'], session['role'], '数据管理', '复核',
           f'ID{rid} {row["station_name"]} {row["stat_date"]} {row["device_type"]}' +
           (f' 原因:{reason}' if reason else ''))
    return jsonify({'ok': True, 'msg': '已复核并取消标红（告警已同步关闭）'})


@bp.route('/api/stations/list')
@login_required
def api_stations_list():
    conn = get_db(ENERGY_DB)
    names = [r['name'] for r in conn.execute('SELECT name FROM stations ORDER BY name')]
    conn.close()
    return jsonify({'ok': True, 'data': names})


@bp.route('/api/stations/update', methods=['POST'])
@login_required
def api_station_update():
    d = request.get_json(force=True)
    conn = get_db(ENERGY_DB)
    conn.execute('UPDATE stations SET station_type=?, scenario=? WHERE name=?',
                 (d.get('station_type'), d.get('scenario'), d.get('name')))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '数据管理', '修改基站档案',
           f"{d.get('name')}→{d.get('station_type')}/{d.get('scenario')}")
    return jsonify({'ok': True, 'msg': '基站档案已更新'})
