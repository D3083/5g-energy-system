# -*- coding: utf-8 -*-
"""节能运维时间线 — 聚合告警/策略/改造/复核全流程，甘特式可视化"""
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_db, log_op, now_str
from modules.auth import login_required

bp = Blueprint('timeline', __name__)


def _to_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], '%Y-%m-%d').date()
    except Exception:
        return None


@bp.route('/timeline')
@login_required
def page():
    return render_template('timeline.html')


def collect_events(start, end, event_types):
    """聚合全系统时间线事件（纯函数，供页面与开放 API 复用）"""
    conn = get_db(ENERGY_DB)
    events = []

    # 1. 告警事件（创建/更新）
    if 'alert' in event_types:
        rows = conn.execute("""
            SELECT a.id, a.title, a.station_name, a.level, a.status, a.alert_type,
                   a.created_at, a.updated_at
            FROM alerts a
            WHERE DATE(a.created_at)>=? AND DATE(a.created_at)<=?
            ORDER BY a.created_at
        """, (start, end)).fetchall()
        for r in rows:
            events.append({
                'id': f'alert_{r["id"]}',
                'type': 'alert',
                'type_label': '🔔 告警',
                'level': r['level'],
                'title': r['title'],
                'station': r['station_name'],
                'status': r['status'],
                'status_cn': {'pending': '待处理', 'processing': '处理中',
                              'resolved': '已解决', 'ignored': '已忽略'}.get(r['status'], r['status']),
                'start': (r['created_at'] or '')[:10],
                'start_time': r['created_at'] or '',
                'end': (r['updated_at'] or r['created_at'] or '')[:10],
                'detail': f"{r['alert_type'] or ''} · 级别{'严重' if r['level']=='critical' else '警告' if r['level']=='warning' else '提示'}",
                'color': '#e64545' if r['level'] == 'critical' else ('#f0a03c' if r['level'] == 'warning' else '#4da3ff'),
                'link': f'/alerts?id={r["id"]}',
            })

    # 2. 策略推荐事件（strategy 模块的推荐记录）
    if 'strategy' in event_types:
        rows = conn.execute("""
            SELECT o.id, o.detail, o.created_at
            FROM operation_logs o
            WHERE o.module='节能策略' AND o.action IN ('策略推荐','批量推荐','生成推荐')
              AND DATE(o.created_at)>=? AND DATE(o.created_at)<=?
            ORDER BY o.created_at
        """, (start, end)).fetchall()
        for r in rows:
            events.append({
                'id': f'strat_{r["id"]}',
                'type': 'strategy',
                'type_label': '💡 策略推荐',
                'title': '生成节能策略推荐',
                'station': '',
                'status': '-',
                'status_cn': '推荐完成',
                'start': (r['created_at'] or '')[:10],
                'start_time': r['created_at'] or '',
                'end': (r['created_at'] or '')[:10],
                'detail': r['detail'] or '',
                'color': '#7c5cd6',
                'link': '/strategy',
            })

    # 3. 改造跟踪事件
    if 'tracking' in event_types:
        rows = conn.execute("""
            SELECT t.id, t.station_name, t.measure_type, t.implement_date,
                   t.before_energy, t.after_energy, t.actual_saving, t.status,
                   CASE WHEN t.actual_rate IS NOT NULL
                        THEN DATE(t.implement_date, '+' || (SELECT value FROM config WHERE key='track_days') || ' days')
                        ELSE t.implement_date END as eval_date
            FROM trackings t
            WHERE DATE(t.implement_date)>=? AND DATE(t.implement_date)<=?
            ORDER BY t.implement_date
        """, (start, end)).fetchall()
        for r in rows:
            events.append({
                'id': f'track_{r["id"]}',
                'type': 'tracking',
                'type_label': '📈 改造跟踪',
                'title': f"{r['station_name']} — {r['measure_type']}",
                'station': r['station_name'],
                'status': r['status'],
                'status_cn': r['status'] or '待计算',
                'start': (r['implement_date'] or '')[:10],
                'start_time': r['implement_date'] or '',
                'end': (r['eval_date'] or r['implement_date'] or '')[:10],
                'detail': f"改造前{r['before_energy']}kWh→改造后{r['after_energy']}kWh" if r['before_energy'] else '',
                'color': '#34a06f',
                'link': f'/tracking?id={r["id"]}',
            })

    # 4. 复核事件
    if 'review' in event_types:
        rows = conn.execute("""
            SELECT r.id, r.station_name, r.device_type, r.review_time, r.review_reason,
                   r.daily_energy, s.scenario
            FROM energy_records r
            LEFT JOIN stations s ON s.name=r.station_name
            WHERE r.reviewed=1 AND DATE(r.review_time)>=? AND DATE(r.review_time)<=?
            ORDER BY r.review_time
        """, (start, end)).fetchall()
        for r in rows:
            events.append({
                'id': f'review_{r["id"]}',
                'type': 'review',
                'type_label': '✅ 数据复核',
                'title': f"{r['station_name']} {r['device_type']} 复核通过",
                'station': r['station_name'],
                'status': 'resolved',
                'status_cn': '已复核',
                'start': (r['review_time'] or '')[:10],
                'start_time': r['review_time'] or '',
                'end': (r['review_time'] or '')[:10],
                'detail': (r['review_reason'] or '')[:50],
                'color': '#4da3ff',
                'link': f'/records?id={r["id"]}',
            })

    # 5. 运维社会事件（重大保障/计划停电/投诉工单/电费结算）
    if 'ops' in event_types:
        try:
            from modules.ops_seed import OPS_COLORS
        except Exception:
            OPS_COLORS = {}
        rows = conn.execute("""
            SELECT * FROM ops_events
            WHERE DATE(event_date)>=? AND DATE(event_date)<=?
            ORDER BY event_date
        """, (start, end)).fetchall()
        for r in rows:
            events.append({
                'id': f'ops_{r["id"]}',
                'type': 'ops',
                'type_label': f'🧭 {r["event_type"]}',
                'level': 'warning',
                'title': r['title'],
                'station': r['station_name'] or '',
                'status': r['status'],
                'status_cn': r['status'] or '-',
                'start': (r['event_date'] or '')[:10],
                'start_time': r['event_date'] or '',
                'end': (r['event_date'] or '')[:10],
                'detail': r['detail'] or '',
                'social_tag': r['social_tag'] or '',
                'impact_users': r['impact_users'] or 0,
                'scope': r['scope'] or '',
                'color': OPS_COLORS.get(r['event_type'], '#4da3ff'),
                'link': '/timeline',
            })

    # 按开始时间排序
    events.sort(key=lambda e: e['start_time'] or '')
    conn.close()

    # 统计汇总
    stats = {}
    for e in events:
        stats[e['type']] = stats.get(e['type'], 0) + 1

    # 计算时间线范围给前端甘特图
    all_dates = [datetime.strptime((e['start'] or start), '%Y-%m-%d').date() for e in events if e['start']]
    all_dates += [datetime.strptime((e['end'] or start), '%Y-%m-%d').date() for e in events if e['end']]
    if all_dates:
        tl_start = min(all_dates) - timedelta(days=2)
        tl_end = max(all_dates) + timedelta(days=2)
    else:
        tl_start = datetime.strptime(start, '%Y-%m-%d').date()
        tl_end = datetime.strptime(end, '%Y-%m-%d').date()

    # 去重（同一事件有 start/end 两个点）
    seen = set()
    deduped = []
    for e in events:
        if e['id'] not in seen:
            seen.add(e['id'])
            deduped.append(e)

    return {'events': deduped, 'stats': stats,
            'range': {'start': tl_start.isoformat(), 'end': tl_end.isoformat()}}


@bp.route('/api/timeline/events')
@login_required
def api_events():
    """聚合全系统时间线事件"""
    start = request.args.get('start', (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d'))
    end = request.args.get('end', datetime.now().strftime('%Y-%m-%d'))
    types = set(request.args.get('types', 'alert,strategy,tracking,review,ops').split(','))
    return jsonify({'ok': True, **collect_events(start, end, types)})


@bp.route('/api/timeline/social')
@login_required
def api_social():
    """民生保障视角统计：重大保障、计划停电影响、投诉响应、未来任务"""
    conn = get_db(ENERGY_DB)
    today = datetime.now().strftime('%Y-%m-%d')
    ago90 = (datetime.now() - timedelta(days=90)).strftime('%Y-%m-%d')
    fwd30 = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')

    def _cnt(sql, args=()):
        return conn.execute(sql, args).fetchone()[0]

    protect = _cnt("""SELECT COUNT(*) FROM ops_events WHERE event_type IN ('重大保障','应急保障')
        AND event_date>=? AND event_date<=?""", (ago90, today))
    outage_cnt = _cnt("""SELECT COUNT(*) FROM ops_events WHERE event_type='计划停电'
        AND event_date>=? AND event_date<=?""", (ago90, today))
    outage_users = _cnt("""SELECT COALESCE(SUM(impact_users),0) FROM ops_events
        WHERE event_type='计划停电' AND event_date>=? AND event_date<=?""", (ago90, today))
    complaints = _cnt("""SELECT COUNT(*) FROM ops_events WHERE event_type='投诉工单'
        AND event_date>=? AND event_date<=?""", (ago90, today))
    complaints_ok = _cnt("""SELECT COUNT(*) FROM ops_events WHERE event_type='投诉工单'
        AND status IN ('已解决','已完成') AND event_date>=? AND event_date<=?""", (ago90, today))
    protect_users = _cnt("""SELECT COALESCE(SUM(impact_users),0) FROM ops_events
        WHERE event_type IN ('重大保障','应急保障') AND event_date>=? AND event_date<=?""",
                         (ago90, today))
    upcoming = [dict(r) for r in conn.execute("""
        SELECT event_date,event_type,title,station_name,social_tag,impact_users,status
        FROM ops_events WHERE event_date>? AND event_date<=? ORDER BY event_date LIMIT 6""",
        (today, fwd30)).fetchall()]
    total_ops = _cnt('SELECT COUNT(*) FROM ops_events')
    conn.close()
    return jsonify({'ok': True, 'data': {
        'protect_cnt': protect,
        'outage_cnt': outage_cnt,
        'outage_users': outage_users,
        'complaints': complaints,
        'complaint_rate': round(complaints_ok / complaints * 100, 1) if complaints else 100.0,
        'protect_users': protect_users,
        'upcoming': upcoming,
        'total_ops': total_ops,
        'range': {'start': ago90, 'end': today},
    }})


@bp.route('/api/timeline/flow')
@login_required
def api_flow():
    """全系统节能流程漏斗统计（告警→指派→策略→改造→见效）"""
    conn = get_db(ENERGY_DB)
    alert_total = conn.execute('SELECT COUNT(*) c FROM alerts').fetchone()['c']
    alert_pending = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='pending'").fetchone()['c']
    alert_resolved = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='resolved'").fetchone()['c']
    tracking_total = conn.execute('SELECT COUNT(*) c FROM trackings').fetchone()['c']
    tracking_with_strategy = conn.execute(
        "SELECT COUNT(*) c FROM alerts WHERE tracking_id IS NOT NULL AND strategy_id IS NOT NULL").fetchone()['c']
    records_abn = conn.execute('SELECT COUNT(*) c FROM energy_records WHERE is_abnormal=1').fetchone()['c']
    evaluated = conn.execute(
        'SELECT COUNT(*) c FROM trackings WHERE actual_rate IS NOT NULL').fetchone()['c']
    conn.close()

    steps = [
        {'name': '异常产生', 'count': records_abn, 'desc': 'energy_records 中标红异常记录'},
        {'name': '告警生成', 'count': alert_total, 'desc': '自动/手动生成的告警单'},
        {'name': '告警指派', 'count': alert_total - alert_pending, 'desc': '已进入处理流程'},
        {'name': '策略匹配', 'count': tracking_with_strategy, 'desc': '已匹配节能策略的告警'},
        {'name': '改造实施', 'count': tracking_total, 'desc': '实际登记的改造跟踪'},
        {'name': '成效评估', 'count': evaluated, 'desc': '实际节电率已计算'},
        {'name': '告警关闭', 'count': alert_resolved, 'desc': '告警处置完成'},
    ]
    return jsonify({'ok': True, 'steps': steps})
