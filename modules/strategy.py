# -*- coding: utf-8 -*-
"""节能策略中心 —— 判断 → 策略 → MML脚本 → 下发 → 跟踪 → 闭环

与华为网管命令库（modules/mml_catalog.py）联动：
    依据站点台账（温度/夜间业务占比/PRB/站型/场景）与能耗特征做规则判定，
    输出可执行的 NR 节能 MML 脚本（含查询、下发、验证、回滚），
    下发后自动生成改造跟踪记录，形成“策略—工单—成效”闭环。
"""
import json
from datetime import date, timedelta

from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_config_float, get_db, log_op, now_str
from modules.auth import login_required
from modules.mml_catalog import CATALOG, build_script, catalog_list

bp = Blueprint('strategy', __name__)


def load_level(avg_traffic):
    if not avg_traffic:
        return '*'
    if avg_traffic < 60:
        return '低负荷'
    if avg_traffic < 200:
        return '中负荷'
    return '高负荷'


def _features(station_name):
    """采集判定所需特征：能耗/话务/PRB/夜间占比/温度/趋势"""
    conn = get_db(ENERGY_DB)
    st = conn.execute('SELECT * FROM stations WHERE name=?', (station_name,)).fetchone()
    if not st:
        conn.close()
        return None
    meta_row = conn.execute('SELECT * FROM station_meta WHERE station_name=?',
                            (station_name,)).fetchone()
    meta = dict(meta_row) if meta_row else {}

    daily = conn.execute('''
        SELECT stat_date, SUM(daily_energy) AS day_total, SUM(traffic) AS day_traffic
        FROM energy_records WHERE station_name=? GROUP BY stat_date ORDER BY stat_date''',
                        (station_name,)).fetchall()
    conn.close()
    if not daily:
        return None

    total = [d['day_total'] or 0 for d in daily]
    traffic = [d['day_traffic'] or 0 for d in daily]
    avg_daily = sum(total) / len(total)
    avg_traffic = sum(traffic) / len(traffic)
    last7 = total[-7:]
    prev7 = total[-14:-7] if len(total) >= 14 else total[:max(1, len(total) - 7)]
    mom = ((sum(last7) / len(last7)) / (sum(prev7) / len(prev7)) - 1) if prev7 and sum(prev7) else 0

    night = meta.get('night_ratio')
    if night is None:
        night = 0.20
    prb = meta.get('avg_prb')
    if prb is None:
        prb = min(95.0, avg_traffic / 6.0)
    temp = meta.get('bbu_temp')
    if temp is None:
        temp = 55.0

    return {
        'station': dict(st), 'meta': meta,
        'avg_daily': round(avg_daily, 2),
        'avg_traffic': round(avg_traffic, 1),
        'mom': round(mom * 100, 1),
        'night_ratio': float(night), 'avg_prb': float(prb), 'bbu_temp': float(temp),
        'cell_count': int(meta.get('cell_count') or 3),
    }


def _choose(f):
    """规则决策树：返回 (策略key, 决策链)"""
    st, meta = f['station'], f['meta']
    stype, scen = st['station_type'], st['scenario']
    temp, night, prb, cells = f['bbu_temp'], f['night_ratio'], f['avg_prb'], f['cell_count']

    chain = [
        {'step': '① 数据完备性', 'condition': '站点台账 + 近30天能耗记录',
         'value': f"{f['avg_daily']} kWh/日", 'pass': True,
         'result': '数据完整，可进入策略判定'},
        {'step': '② 散热状态', 'condition': 'BBU温度 < 65℃',
         'value': f'{temp:.0f}℃', 'pass': temp < 65,
         'result': '散热正常' if temp < 65 else '散热异常，优先工程整治'},
        {'step': '③ 夜间业务占比', 'condition': '夜间(0-6点)业务占比 < 18%',
         'value': f'{night*100:.1f}%', 'pass': night < 0.18,
         'result': '具备深度休眠条件' if night < 0.18 else '夜间仍有业务，采用智能/定时节能'},
        {'step': '④ PRB利用率', 'condition': '平均PRB < 45%',
         'value': f'{prb:.1f}%', 'pass': prb < 45,
         'result': '负荷偏低，可关断冗余资源' if prb < 45 else '负荷较高，仅做功率优化'},
        {'step': '⑤ 话务趋势', 'condition': '近7天环比波动 ±10% 以内',
         'value': f'{f["mom"]:+.1f}%', 'pass': abs(f['mom']) < 10,
         'result': '趋势平稳' if abs(f['mom']) < 10 else '存在突变，先核查业务/故障'},
    ]

    if temp >= 70:
        return 'bbu_relocate', chain
    if temp >= 65:
        return 'ac_maintenance', chain
    if stype == '分布式皮基站' or (prb < 12 and cells <= 1):
        return 'rf_shutdown', chain
    if scen == '交通枢纽' and cells >= 3 and night < 0.22:
        return 'timing_carrier_sd', chain
    if scen == '旅游景区' and prb < 40:
        return 'dynamic_ssb', chain
    if stype == '宏站' and cells >= 3 and prb < 35 and night < 0.25:
        return 'multi_carrier_sd', chain
    if night < 0.18 and prb < 45:
        return 'deep_sleep', chain
    if prb < 25:
        return 'rf_shutdown', chain
    if prb >= 55:
        return 'dl_power_opt', chain
    return 'smart_carrier_sd', chain


def plan_for_station(station_name):
    """生成单站完整节能方案：特征 → 决策链 → MML脚本 → 收益 → 闭环"""
    f = _features(station_name)
    if not f:
        return None
    key, chain = _choose(f)
    c = CATALOG[key]
    script = build_script(key, f['meta'], station_name=station_name)

    price = get_config_float('price', 0.75)
    carbon_factor = get_config_float('carbon_factor', 0.5703)
    mid = (c['est'][0] + c['est'][1]) / 2
    monthly_kwh = round(f['avg_daily'] * 30, 1)
    saving_kwh = round(monthly_kwh * mid, 1)
    revenue = round(saving_kwh * price, 1)
    annual_saving = round(revenue * 12, 1)
    carbon = round(saving_kwh * 12 * carbon_factor, 1)
    engineering = not c['cmd']
    invest = 0 if not engineering else (2500 if key == 'ac_maintenance' else 6000)
    payback = '即时见效（软件配置）' if not engineering else (
        f'{invest / annual_saving:.1f} 个月' if annual_saving else '—')

    return {
        'station_name': station_name,
        'station_type': f['station']['station_type'],
        'scenario': f['station']['scenario'],
        'district': f['station'].get('district') or f['meta'].get('district') or '',
        'area': f['meta'].get('area') or '',
        'load_level': load_level(f['avg_traffic']),
        'avg_daily': f['avg_daily'], 'avg_traffic': f['avg_traffic'],
        'features': {'bbu_temp': f['bbu_temp'], 'night_ratio': f['night_ratio'],
                     'avg_prb': f['avg_prb'], 'cell_count': f['cell_count'],
                     'mom': f['mom'], 'vendor': f['meta'].get('vendor') or '',
                     'bbu_model': f['meta'].get('bbu_model') or ''},
        'decisions': chain,
        'strategy': {
            'key': key, 'name': c['name'], 'short': c['short'],
            'advice': c['advice'], 'apply_when': c['apply_when'],
            'saving_min': c['est'][0], 'saving_max': c['est'][1],
            'risk': c['risk'], 'lead_time': c['lead_time'],
            'kpi': c['kpi'], 'power_saving_type': c['power_saving_type'],
            'type': '工程整治' if engineering else '软件节能（MML）',
        },
        'script': script,
        'est': {'monthly_kwh': monthly_kwh, 'saving_kwh': saving_kwh,
                'revenue': revenue, 'annual_saving': annual_saving,
                'carbon': carbon, 'price': price, 'invest': invest,
                'payback': payback, 'mid_rate': round(mid, 4)},
        'closed_loop': [
            {'stage': '异常判定', 'status': 'done'},
            {'stage': '策略匹配', 'status': 'done'},
            {'stage': 'MML脚本', 'status': 'done' if not engineering else 'skip'},
            {'stage': '下发执行', 'status': 'pending'},
            {'stage': '成效跟踪', 'status': 'pending'},
            {'stage': '成本核算', 'status': 'pending'},
        ],
    }


def recommend_for(station_name):
    """兼容旧接口：单站策略推荐（新引擎）"""
    return plan_for_station(station_name)


# ==================== 页面与基础策略库 ====================
@bp.route('/strategy')
@login_required
def page():
    return render_template('strategy.html')


@bp.route('/api/strategies', methods=['GET'])
@login_required
def api_list():
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM strategies ORDER BY id').fetchall()]
    conn.close()
    return jsonify({'ok': True, 'data': rows})


@bp.route('/api/strategies/save', methods=['POST'])
@login_required
def api_save():
    d = request.get_json(force=True)
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'msg': '策略名称不能为空'})
    try:
        smin = float(d.get('saving_min', 0))
        smax = float(d.get('saving_max', 0))
        if not (0 <= smin <= smax <= 1):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': '节电率需为0~1的小数，且下限≤上限'})

    conn = get_db(ENERGY_DB)
    sid = d.get('id')
    if sid:
        conn.execute('''UPDATE strategies SET name=?,station_type=?,scenario=?,load_condition=?,
                        saving_min=?,saving_max=?,advice=? WHERE id=?''',
                     (name, d.get('station_type', '*'), d.get('scenario', '*'),
                      d.get('load_condition', '*'), smin, smax, d.get('advice', ''), sid))
    else:
        conn.execute('''INSERT INTO strategies(name,station_type,scenario,load_condition,
                        saving_min,saving_max,advice) VALUES(?,?,?,?,?,?,?)''',
                     (name, d.get('station_type', '*'), d.get('scenario', '*'),
                      d.get('load_condition', '*'), smin, smax, d.get('advice', '')))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '节能策略', '保存策略', name)
    return jsonify({'ok': True, 'msg': '保存成功'})


@bp.route('/api/strategies/delete', methods=['POST'])
@login_required
def api_delete():
    d = request.get_json(force=True)
    conn = get_db(ENERGY_DB)
    conn.execute('DELETE FROM strategies WHERE id=?', (d.get('id'),))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '节能策略', '删除策略', f'id={d.get("id")}')
    return jsonify({'ok': True, 'msg': '已删除'})


# ==================== 新引擎：方案 / 脚本 / 下发 / 闭环 ====================
@bp.route('/api/strategy/catalog')
@login_required
def api_catalog():
    """华为网管节能命令能力清单"""
    return jsonify({'ok': True, 'data': catalog_list()})


@bp.route('/api/strategy/plan')
@login_required
def api_plan():
    """单站完整方案（判断链 + MML脚本 + 收益 + 闭环阶段）"""
    name = (request.args.get('station') or '').strip()
    if not name:
        return jsonify({'ok': False, 'msg': '请选择基站'})
    r = plan_for_station(name)
    if not r:
        return jsonify({'ok': False, 'msg': '基站不存在或暂无能耗数据'})
    return jsonify({'ok': True, 'data': r})


@bp.route('/api/strategy/recommend')
@login_required
def api_recommend():
    return api_plan()


@bp.route('/api/strategy/recommend_all')
@login_required
def api_recommend_all():
    """批量生成方案：默认取异常站点 Top N"""
    limit = request.args.get('limit', default=20, type=int)
    scope = request.args.get('scope', 'abnormal')
    conn = get_db(ENERGY_DB)
    if scope == 'abnormal':
        try:
            from modules.anomaly import get_abnormal_stations
            names = []
            for a in get_abnormal_stations():
                if a['station_name'] not in names:
                    names.append(a['station_name'])
        except Exception:
            names = []
    else:
        names = [r['name'] for r in conn.execute(
            'SELECT name FROM stations ORDER BY name').fetchall()]
    conn.close()

    results = [r for r in (plan_for_station(n) for n in names[:limit]) if r]
    return jsonify({'ok': True, 'total': len(results), 'data': results})


@bp.route('/api/strategy/dispatch', methods=['POST'])
@login_required
def api_dispatch():
    """下发节能方案：写入节能动作 + 关联告警转处理中 + 生成跟踪工单（闭环）"""
    d = request.get_json(force=True)
    name = (d.get('station') or '').strip()
    plan = plan_for_station(name)
    if not plan:
        return jsonify({'ok': False, 'msg': '基站不存在或暂无能耗数据'})

    conn = get_db(ENERGY_DB)
    now = now_str()
    key = plan['strategy']['key']
    cur = conn.execute('''INSERT INTO saving_actions(station_name,alert_id,strategy,mml_type,stage,
            decision,script,rollback_script,est_rate,est_saving,risk,owner,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (name, None, plan['strategy']['name'],
                        plan['strategy']['power_saving_type'],
                        '脚本已下发' if plan['script'].get('available') else '工程待处理',
                        json.dumps({'decisions': plan['decisions'], 'features': plan['features'],
                                    'est': plan['est']}, ensure_ascii=False),
                        plan['script'].get('script', ''), plan['script'].get('rollback_script', ''),
                        (plan['strategy']['saving_min'] + plan['strategy']['saving_max']) / 2,
                        plan['est']['saving_kwh'], plan['strategy']['risk'],
                        session['username'], now, now))
    action_id = cur.lastrowid

    # 关联最近一条待处理告警 → 处理中
    alert = conn.execute('''SELECT id FROM alerts WHERE station_name=?
                            AND status IN ('pending','processing')
                            ORDER BY created_at DESC LIMIT 1''', (name,)).fetchone()
    if alert:
        conn.execute('''UPDATE alerts SET status='processing', strategy_id=?,
                        assignee=COALESCE(assignee,?), updated_at=? WHERE id=?''',
                     (action_id, session['username'], now, alert['id']))
        conn.execute('UPDATE saving_actions SET alert_id=? WHERE id=?', (alert['id'], action_id))

    # 生成/复用改造跟踪工单
    tr = conn.execute('''SELECT id FROM trackings WHERE station_name=?
                         AND status IN ('待计算','跟踪中') ORDER BY id DESC LIMIT 1''', (name,)).fetchone()
    if tr:
        conn.execute('''UPDATE trackings SET measure_type=?, implement_date=?, est_rate=?
                        WHERE id=?''',
                     (plan['strategy']['name'], date.today().isoformat(),
                      plan['est']['mid_rate'], tr['id']))
    else:
        conn.execute('''INSERT INTO trackings(station_name,measure_type,implement_date,
                        est_rate,status,created_at) VALUES(?,?,?,?,?,?)''',
                     (name, plan['strategy']['name'], date.today().isoformat(),
                      plan['est']['mid_rate'], '跟踪中', now))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '节能策略', '下发方案',
           f'{name} → {plan["strategy"]["name"]}')
    return jsonify({'ok': True, 'msg': f'已下发「{plan["strategy"]["name"]}」并生成跟踪工单',
                    'action_id': action_id, 'script': plan['script'].get('script', '')})


@bp.route('/api/strategy/actions')
@login_required
def api_actions():
    """节能动作列表（闭环进度）"""
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM saving_actions ORDER BY id DESC LIMIT 100').fetchall()]
    conn.close()
    return jsonify({'ok': True, 'data': rows})


@bp.route('/api/strategy/actions/<int:aid>', methods=['PATCH'])
@login_required
def api_action_update(aid):
    """推进闭环阶段：脚本已下发→跟踪中→已闭环/已回滚，并核算实际节电"""
    d = request.get_json(force=True)
    stage = d.get('stage')
    if stage not in ('已审核', '脚本已下发', '跟踪中', '已闭环', '已结案', '已回滚'):
        return jsonify({'ok': False, 'msg': '非法阶段'})
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM saving_actions WHERE id=?', (aid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'msg': '记录不存在'})
    actual_rate = row['actual_rate']
    actual_saving = row['actual_saving']
    if stage in ('已闭环', '已结案'):
        # 用跟踪工单的实际节电率回写
        tr = conn.execute('''SELECT actual_rate, actual_saving FROM trackings
                             WHERE station_name=? AND status='已评估'
                             ORDER BY id DESC LIMIT 1''', (row['station_name'],)).fetchone()
        if tr:
            actual_rate, actual_saving = tr['actual_rate'], tr['actual_saving']
    conn.execute('''UPDATE saving_actions SET stage=?, actual_rate=?, actual_saving=?, updated_at=?
                    WHERE id=?''', (stage, actual_rate, actual_saving, now_str(), aid))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '节能策略', '推进阶段', f'#{aid}→{stage}')
    return jsonify({'ok': True, 'msg': f'已更新为 {stage}'})
