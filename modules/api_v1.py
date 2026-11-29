# -*- coding: utf-8 -*-
"""开放 API v1 —— 统一鉴权、限流、响应封装、OpenAPI 文档，覆盖全部业务模块

鉴权：请求头 X-API-Key / Authorization: Bearer <key> / ?api_key=<key>，
     也兼容浏览器登录会话（便于文档页在线调试）。
响应：{"code":0,"message":"ok","data":...,"timestamp":"..."}，code 非 0 即错误。
"""
import hashlib
import os
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, g, jsonify, render_template, request, send_file, session

from database import (ENERGY_DB, get_config, get_config_float, get_config_int,
                      get_db, log_op, now_str, set_config)
from modules.api_registry import ENDPOINTS, check as registry_check
from modules.auth import login_required

API_VERSION = '1.0.0'
bp = Blueprint('api_v1', __name__, url_prefix='/api/v1')
docs_bp = Blueprint('api_docs', __name__)


# ==================== 统一响应 ====================
def _ok(data=None, **extra):
    payload = {'code': 0, 'message': 'ok', 'timestamp': now_str(), 'data': data}
    payload.update(extra)
    return jsonify(payload)


def _fail(code, message, http=None):
    return jsonify({'code': code, 'message': message, 'timestamp': now_str(), 'data': None}), \
        (http if http is not None else code)


def _page():
    try:
        page = max(int(request.args.get('page', 1)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = min(max(int(request.args.get('size', 20)), 1), 200)
    except (TypeError, ValueError):
        size = 20
    return page, size, (page - 1) * size


# ==================== API Key 鉴权 ====================
def _hash_token(raw):
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _resolve_identity():
    """浏览器会话或 API Key → 身份字典；无效返回 None"""
    if session.get('username'):
        return {'owner': session['username'], 'role': session.get('role', 'user'),
                'name': '浏览器会话', 'token_id': None}
    raw = request.headers.get('X-API-Key') or request.args.get('api_key') or ''
    auth = request.headers.get('Authorization', '')
    if not raw and auth.lower().startswith('bearer '):
        raw = auth[7:].strip()
    if not raw:
        return None
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_tokens WHERE token_hash=?', (_hash_token(raw),)).fetchone()
    if not row or row['status'] != 'active':
        conn.close()
        return None
    if row['expires_at']:
        try:
            if datetime.strptime(row['expires_at'][:10], '%Y-%m-%d').date() < datetime.now().date():
                conn.close()
                return None
        except ValueError:
            pass
    conn.execute('UPDATE api_tokens SET last_used=? WHERE id=?', (now_str(), row['id']))
    conn.commit()
    conn.close()
    return {'owner': row['owner'], 'role': row['role'], 'name': row['name'],
            'token_id': row['id']}


# 简易内存限流：单密钥每分钟 N 次（config.api_rate_limit，0=不限）
_rl_lock = threading.Lock()
_rl = {}


def _rate_limit(ident):
    limit = get_config_int('api_rate_limit', 120)
    if limit <= 0:
        return True, ''
    key = ident.get('token_id') or f"session:{ident['owner']}"
    now = time.time()
    with _rl_lock:
        dq = _rl.setdefault(key, deque())
        while dq and now - dq[0] > 60:
            dq.popleft()
        if len(dq) >= limit:
            return False, f'请求过于频繁，超过限流 {limit} 次/分钟'
        dq.append(now)
    return True, ''


def _write_access_log(ident, resp, started):
    status = getattr(resp, 'status_code', None)
    if status is None and isinstance(resp, tuple):
        status = resp[1]
    cost = int((time.time() - started) * 1000)
    conn = get_db(ENERGY_DB)
    conn.execute('''INSERT INTO api_access_logs(token_name,owner,method,path,status_code,
                    ip,cost_ms,created_at) VALUES(?,?,?,?,?,?,?,?)''',
                 (ident['name'], ident['owner'], request.method, request.path,
                  status or 200, request.remote_addr or '', cost, now_str()))
    # 只保留最近 5000 条，避免日志表无限增长
    conn.execute('DELETE FROM api_access_logs WHERE id <= (SELECT MAX(id)-5000 FROM api_access_logs)')
    conn.commit()
    conn.close()


def require_key(admin=False):
    """鉴权 + 限流 + 调用日志装饰器"""
    def deco(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            ident = _resolve_identity()
            if ident is None:
                return _fail(401, '缺失或无效的 API Key（请在请求头 X-API-Key 中携带）', 401)
            rule = getattr(request, 'url_rule', None)
            allowed, reason = registry_check(
                request.method, rule.rule if rule is not None else request.path)
            if not allowed:
                return _fail(403, reason, 403)
            if admin and ident['role'] != 'admin':
                return _fail(403, '该接口需要管理员权限的密钥', 403)
            allowed, msg = _rate_limit(ident)
            if not allowed:
                return _fail(429, msg, 429)
            g.api_identity = ident
            t0 = time.time()
            resp = f(*args, **kwargs)
            try:
                _write_access_log(ident, resp, t0)
            except Exception:
                pass
            return resp
        return wrapper
    return deco


# ==================== 接口目录（见 modules/api_registry.py） ====================


def _openapi():
    paths = {}
    for method, path, tag, summary in ENDPOINTS:
        paths.setdefault(path, {})[method.lower()] = {
            'tags': [tag],
            'summary': summary,
            'security': [{'ApiKeyAuth': []}],
            'responses': {
                '200': {'description': '统一响应：{"code":0,"message":"ok","data":...,"timestamp":"..."}'},
                '401': {'description': '缺少或无效 API Key'},
                '429': {'description': '超出限流'},
            },
        }
    return {
        'openapi': '3.0.3',
        'info': {'title': '5G基站能耗分析与节能决策系统 API',
                 'version': API_VERSION,
                 'description': '统一鉴权、限流与响应封装。密钥在 系统管理 → 开放API 中创建。'},
        'servers': [{'url': '/api/v1'}],
        'tags': [{'name': t} for t in dict.fromkeys(e[2] for e in ENDPOINTS)],
        'paths': paths,
        'components': {'securitySchemes': {
            'ApiKeyAuth': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'}}},
    }


# ==================== 系统 ====================
@bp.route('/health')
def health():
    """公开健康检查：不需要密钥，便于监控探针"""
    conn = get_db(ENERGY_DB)
    stations = conn.execute('SELECT COUNT(*) c FROM stations').fetchone()['c']
    records = conn.execute('SELECT COUNT(*) c FROM energy_records').fetchone()['c']
    conn.close()
    return _ok({'status': 'ok', 'version': API_VERSION, 'db': 'connected',
                'stations': stations, 'records': records, 'server_time': now_str()})


@bp.route('/meta')
@require_key()
def meta():
    return _ok({'version': API_VERSION, 'base_url': '/api/v1',
                'auth': '请求头 X-API-Key（或 Authorization: Bearer <key>）',
                'rate_limit_per_minute': get_config_int('api_rate_limit', 120),
                'modules': list(dict.fromkeys(e[2] for e in ENDPOINTS)),
                'endpoint_count': len(ENDPOINTS), 'server_time': now_str()})


@bp.route('/openapi.json')
def openapi_doc():
    return jsonify(_openapi())


# ---- API 密钥管理（管理员） ----
def _token_dict(row):
    keys = row.keys()
    return {'id': row['id'], 'name': row['name'], 'prefix': row['prefix'],
            'owner': row['owner'], 'role': row['role'], 'status': row['status'],
            'created_at': row['created_at'], 'last_used': row['last_used'],
            'expires_at': row['expires_at'],
            'source': row['source'] if 'source' in keys else 'admin',
            'created_by': row['created_by'] if 'created_by' in keys else ''}


@bp.route('/tokens')
@require_key(admin=True)
def tokens_list():
    conn = get_db(ENERGY_DB)
    rows = conn.execute('SELECT * FROM api_tokens ORDER BY id DESC').fetchall()
    conn.close()
    return _ok([_token_dict(r) for r in rows])


@bp.route('/tokens', methods=['POST'])
@require_key(admin=True)
def tokens_create():
    d = request.get_json(silent=True) or {}
    name = (d.get('name') or '').strip()
    if not name:
        return _fail(400, '密钥名称不能为空', 400)
    role = d.get('role') or 'user'
    if role not in ('user', 'admin'):
        return _fail(400, 'role 仅支持 user 或 admin', 400)
    expires_at = None
    try:
        days = int(d.get('expires_days') or 0)
        if days > 0:
            expires_at = (datetime.now() + timedelta(days=days)).strftime('%Y-%m-%d')
    except (TypeError, ValueError):
        return _fail(400, 'expires_days 需为整数', 400)

    raw = 'sk-' + secrets.token_urlsafe(32)
    conn = get_db(ENERGY_DB)
    conn.execute('''INSERT INTO api_tokens(name,token_hash,prefix,owner,role,status,
                    created_at,expires_at,source,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                 (name, _hash_token(raw), raw[:12], g.api_identity['owner'], role,
                  'active', now_str(), expires_at, 'admin', g.api_identity['owner']))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '创建密钥', f'{name}（{role}）')
    return _ok({'name': name, 'role': role, 'expires_at': expires_at, 'api_key': raw},
               message='密钥创建成功，明文仅显示一次，请妥善保存')


@bp.route('/tokens/<int:tid>', methods=['DELETE'])
@require_key(admin=True)
def tokens_revoke(tid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_tokens WHERE id=?', (tid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '密钥不存在', 404)
    conn.execute("UPDATE api_tokens SET status='revoked' WHERE id=?", (tid,))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], 'admin', '开放API', '吊销密钥', row['name'])
    return _ok({'id': tid, 'status': 'revoked'})


@bp.route('/tokens/<int:tid>/rotate', methods=['POST'])
@require_key(admin=True)
def tokens_rotate(tid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_tokens WHERE id=?', (tid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '密钥不存在', 404)
    raw = 'sk-' + secrets.token_urlsafe(32)
    conn.execute("UPDATE api_tokens SET token_hash=?, prefix=?, status='active' WHERE id=?",
                 (_hash_token(raw), raw[:12], tid))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], 'admin', '开放API', '轮换密钥', row['name'])
    return _ok({'id': tid, 'api_key': raw}, message='密钥已轮换，旧密钥立即失效')


@bp.route('/logs')
@require_key()
def logs():
    module = request.args.get('module', '').strip()
    username = request.args.get('username', '').strip()
    date = request.args.get('date', '').strip()
    page, size, offset = _page()
    sql, args = 'SELECT * FROM operation_logs WHERE 1=1', []
    if module:
        sql += ' AND module LIKE ?'
        args.append(f'%{module}%')
    if username:
        sql += ' AND username LIKE ?'
        args.append(f'%{username}%')
    if date:
        sql += ' AND created_at LIKE ?'
        args.append(f'{date}%')
    conn = get_db(ENERGY_DB)
    total = conn.execute(sql.replace('SELECT *', 'SELECT COUNT(*) AS c'), args).fetchone()['c']
    rows = [dict(r) for r in conn.execute(sql + ' ORDER BY id DESC LIMIT ? OFFSET ?',
                                          args + [size, offset]).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total}})


@bp.route('/access-logs')
@require_key(admin=True)
def access_logs():
    page, size, offset = _page()
    conn = get_db(ENERGY_DB)
    total = conn.execute('SELECT COUNT(*) c FROM api_access_logs').fetchone()['c']
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM api_access_logs ORDER BY id DESC LIMIT ? OFFSET ?',
        (size, offset)).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total}})


# ==================== 基站 ====================
def _station_types():
    from sample_data import STATION_TYPES, SCENARIOS
    return STATION_TYPES, SCENARIOS


@bp.route('/stations')
@require_key()
def stations_list():
    kw = (request.args.get('keyword') or '').strip()
    stype = request.args.get('station_type')
    scen = request.args.get('scenario')
    page, size, offset = _page()
    cond, params = ['1=1'], []
    if kw:
        cond.append('s.name LIKE ?')
        params.append(f'%{kw}%')
    if stype:
        cond.append('s.station_type=?')
        params.append(stype)
    if scen:
        cond.append('s.scenario=?')
        params.append(scen)
    where = ' AND '.join(cond)
    conn = get_db(ENERGY_DB)
    total = conn.execute(f'SELECT COUNT(*) c FROM stations s WHERE {where}', params).fetchone()['c']
    rows = conn.execute(f'''SELECT s.id, s.name, s.station_type, s.scenario,
                COUNT(r.id) AS record_cnt,
                ROUND(COALESCE(SUM(r.electricity),0),1) AS total_kwh,
                ROUND(AVG(r.daily_energy),2) AS avg_daily,
                COALESCE(SUM(r.is_abnormal),0) AS abnormal_cnt
            FROM stations s LEFT JOIN energy_records r ON r.station_name=s.name
            WHERE {where} GROUP BY s.id ORDER BY s.name LIMIT ? OFFSET ?''',
                          params + [size, offset]).fetchall()
    conn.close()
    return _ok({'items': [dict(r) for r in rows],
                'pagination': {'page': page, 'size': size, 'total': total}})


@bp.route('/stations', methods=['POST'])
@require_key()
def stations_create():
    types, scenarios = _station_types()
    d = request.get_json(silent=True) or {}
    name = (d.get('name') or '').strip()
    stype = d.get('station_type') or '宏站'
    scen = d.get('scenario') or '商圈'
    if not name:
        return _fail(400, '基站名称不能为空', 400)
    if stype not in types:
        return _fail(400, f'station_type 仅支持：{"、".join(types)}', 400)
    if scen not in scenarios:
        return _fail(400, f'scenario 仅支持：{"、".join(scenarios)}', 400)
    conn = get_db(ENERGY_DB)
    if conn.execute('SELECT 1 FROM stations WHERE name=?', (name,)).fetchone():
        conn.close()
        return _fail(409, '基站已存在', 409)
    conn.execute('INSERT INTO stations(name,station_type,scenario) VALUES(?,?,?)',
                 (name, stype, scen))
    conn.commit()
    sid = conn.execute('SELECT id FROM stations WHERE name=?', (name,)).fetchone()['id']
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '新建基站', name)
    return _ok({'id': sid, 'name': name, 'station_type': stype, 'scenario': scen})


@bp.route('/stations/<int:sid>')
@require_key()
def stations_detail(sid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM stations WHERE id=?', (sid,)).fetchone()
    conn.close()
    if not row:
        return _fail(404, '基站不存在', 404)
    return _ok(dict(row))


@bp.route('/stations/<int:sid>', methods=['PUT'])
@require_key()
def stations_update(sid):
    types, scenarios = _station_types()
    d = request.get_json(silent=True) or {}
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM stations WHERE id=?', (sid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '基站不存在', 404)
    stype = d.get('station_type', row['station_type'])
    scen = d.get('scenario', row['scenario'])
    if stype not in types:
        return _fail(400, f'station_type 仅支持：{"、".join(types)}', 400)
    if scen not in scenarios:
        return _fail(400, f'scenario 仅支持：{"、".join(scenarios)}', 400)
    conn.execute('UPDATE stations SET station_type=?, scenario=? WHERE id=?', (stype, scen, sid))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '更新基站',
           f'{row["name"]}→{stype}/{scen}')
    return _ok({'id': sid, 'name': row['name'], 'station_type': stype, 'scenario': scen})


@bp.route('/stations/<int:sid>', methods=['DELETE'])
@require_key()
def stations_delete(sid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM stations WHERE id=?', (sid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '基站不存在', 404)
    cnt = conn.execute('SELECT COUNT(*) c FROM energy_records WHERE station_name=?',
                       (row['name'],)).fetchone()['c']
    if cnt:
        conn.close()
        return _fail(409, f'该基站存在 {cnt} 条能耗记录，请先删除记录后再删除档案', 409)
    conn.execute('DELETE FROM stations WHERE id=?', (sid,))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '删除基站', row['name'])
    return _ok({'deleted': sid})


@bp.route('/stations/<int:sid>/profile')
@require_key()
def station_profile(sid):
    from modules.analytics import station_profile as build
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT name FROM stations WHERE id=?', (sid,)).fetchone()
    conn.close()
    if not row:
        return _fail(404, '基站不存在', 404)
    days = request.args.get('days', default=30, type=int)
    return _ok(build(row['name'], days=days))


# ==================== 能耗记录 ====================
@bp.route('/records')
@require_key()
def records_list():
    from modules.records import build_where
    where, params = build_where(request.args)
    page, size, offset = _page()
    conn = get_db(ENERGY_DB)
    total = conn.execute(f'''SELECT COUNT(*) c FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name WHERE {where}''', params).fetchone()['c']
    rows = [dict(r) for r in conn.execute(f'''SELECT r.*, s.station_type, s.scenario
        FROM energy_records r LEFT JOIN stations s ON s.name=r.station_name
        WHERE {where} ORDER BY r.stat_date DESC, r.station_name
        LIMIT ? OFFSET ?''', params + [size, offset]).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total}})


@bp.route('/records', methods=['POST'])
@require_key()
def records_create():
    from modules.data_import import compute_derived, mark_abnormal
    d = request.get_json(silent=True) or {}
    station = (d.get('station_name') or '').strip()
    stat_date = (d.get('stat_date') or '').strip()
    device = (d.get('device_type') or '').strip()
    if not station or not stat_date or not device:
        return _fail(400, 'station_name、stat_date、device_type 均为必填', 400)
    try:
        elec = float(d.get('electricity'))
        if elec < 0:
            raise ValueError
    except (TypeError, ValueError):
        return _fail(400, 'electricity 必须为非负数值', 400)
    try:
        datetime.strptime(stat_date, '%Y-%m-%d')
    except ValueError:
        return _fail(400, 'stat_date 格式应为 YYYY-MM-DD', 400)
    traffic = d.get('traffic')
    try:
        traffic = float(traffic) if traffic not in (None, '') else None
    except (TypeError, ValueError):
        return _fail(400, 'traffic 必须为非负数值', 400)
    conn = get_db(ENERGY_DB)
    if not conn.execute('SELECT 1 FROM stations WHERE name=?', (station,)).fetchone():
        conn.close()
        return _fail(400, '基站不存在，请先通过 POST /stations 建档', 400)
    conn.close()
    daily, eff = compute_derived(elec, 'day', traffic)
    abn = mark_abnormal(station, device, daily)
    conn = get_db(ENERGY_DB)
    try:
        cur = conn.execute('''INSERT INTO energy_records
            (station_name,stat_date,period,electricity,device_type,traffic,daily_energy,
             efficiency,is_abnormal,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                           (station, stat_date, 'day', elec, device, traffic, daily,
                            eff, abn, now_str()))
        conn.commit()
        rid = cur.lastrowid
    except Exception:
        conn.close()
        return _fail(409, '该基站该日期该设备类型已存在记录', 409)
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '新增记录',
           f'{station} {stat_date} {device} {elec}kWh')
    return _ok({'id': rid, 'daily_energy': daily, 'efficiency': eff, 'is_abnormal': abn})


@bp.route('/records/<int:rid>')
@require_key()
def records_detail(rid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('''SELECT r.*, s.station_type, s.scenario FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name WHERE r.id=?''', (rid,)).fetchone()
    conn.close()
    if not row:
        return _fail(404, '记录不存在', 404)
    return _ok(dict(row))


@bp.route('/records/<int:rid>', methods=['PUT'])
@require_key()
def records_update(rid):
    from modules.data_import import compute_derived, mark_abnormal
    d = request.get_json(silent=True) or {}
    try:
        elec = float(d.get('electricity'))
        if elec < 0:
            raise ValueError
    except (TypeError, ValueError):
        return _fail(400, 'electricity 必须为非负数值', 400)
    try:
        traffic = float(d['traffic']) if d.get('traffic') not in (None, '') else None
    except (TypeError, ValueError):
        return _fail(400, 'traffic 必须为非负数值', 400)
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM energy_records WHERE id=?', (rid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '记录不存在', 404)
    daily, eff = compute_derived(elec, row['period'], traffic)
    abn = mark_abnormal(row['station_name'], row['device_type'], daily)
    conn.execute('''UPDATE energy_records SET electricity=?,traffic=?,daily_energy=?,
                    efficiency=?,is_abnormal=? WHERE id=?''',
                 (elec, traffic, daily, eff, abn, rid))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '修改记录',
           f'ID{rid} 用电量→{elec}')
    return _ok({'id': rid, 'daily_energy': daily, 'efficiency': eff, 'is_abnormal': abn})


@bp.route('/records/<int:rid>', methods=['DELETE'])
@require_key()
def records_delete(rid):
    conn = get_db(ENERGY_DB)
    cur = conn.execute('DELETE FROM energy_records WHERE id=?', (rid,))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return _fail(404, '记录不存在', 404)
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '删除记录', f'ID{rid}')
    return _ok({'deleted': rid})


@bp.route('/records/<int:rid>/review', methods=['POST'])
@require_key()
def records_review(rid):
    d = request.get_json(silent=True) or {}
    reason = (d.get('review_reason') or '').strip()
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM energy_records WHERE id=?', (rid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '记录不存在', 404)
    conn.execute('''UPDATE energy_records SET is_abnormal=0, reviewed=1, review_time=?,
                    review_reason=? WHERE id=?''', (now_str(), reason or None, rid))
    conn.execute("""UPDATE alerts SET status='resolved', updated_at=?
                    WHERE record_id=? AND status IN ('pending','processing')""",
                 (now_str(), rid))
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '复核记录',
           f'ID{rid} {row["station_name"]} {row["stat_date"]}')
    return _ok({'id': rid, 'reviewed': 1, 'review_reason': reason or None})


# ---- 批量导入 ----
def _insert_imports(items, auto_create=True):
    """批量写入记录（单连接 + 预载基线，避免逐行查库），返回(成功数, 跳过数, 错误清单)"""
    from modules.data_import import compute_derived
    inserted, skipped, errors = 0, 0, []
    conn = get_db(ENERGY_DB)
    thr = get_config_float('baseline_threshold', 0.2)
    sta = {r['name']: (r['station_type'], r['scenario'])
           for r in conn.execute('SELECT name,station_type,scenario FROM stations')}
    base = {(r['station_type'], r['device_type'], r['scenario']): r['avg_daily']
            for r in conn.execute('SELECT station_type,device_type,scenario,avg_daily FROM baselines')}
    for i, v in enumerate(items):
        if not isinstance(v, dict):
            errors.append(f'第{i + 1}条：格式应为 JSON 对象')
            continue
        station = str(v.get('station_name') or '').strip()
        stat_date = str(v.get('stat_date') or '').strip()
        device = str(v.get('device_type') or '').strip()
        if not station or not stat_date or not device:
            errors.append(f'第{i + 1}条：station_name/stat_date/device_type 缺失')
            continue
        try:
            elec = float(v.get('electricity'))
            if elec < 0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f'第{i + 1}条：electricity 必须为非负数值')
            continue
        try:
            datetime.strptime(stat_date, '%Y-%m-%d')
        except ValueError:
            errors.append(f'第{i + 1}条：stat_date 格式应为 YYYY-MM-DD')
            continue
        traffic = v.get('traffic')
        try:
            traffic = float(traffic) if traffic not in (None, '') else None
        except (TypeError, ValueError):
            errors.append(f'第{i + 1}条：traffic 必须为非负数值')
            continue
        if station not in sta:
            if not auto_create:
                errors.append(f'第{i + 1}条：基站 {station} 不存在')
                continue
            conn.execute("INSERT OR IGNORE INTO stations(name,station_type,scenario) VALUES(?,?,?)",
                         (station, '宏站', '商圈'))
            sta[station] = ('宏站', '商圈')
        st = sta[station]
        b = base.get((st[0], device, st[1]))
        daily, eff = compute_derived(elec, 'day', traffic)
        abn = 1 if b and daily > b * (1 + thr) else 0
        cur = conn.execute('''INSERT OR IGNORE INTO energy_records
            (station_name,stat_date,period,electricity,device_type,traffic,daily_energy,
             efficiency,is_abnormal,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                           (station, stat_date, 'day', elec, device, traffic, daily,
                            eff, abn, now_str()))
        if cur.rowcount:
            inserted += 1
        else:
            skipped += 1
    conn.commit()
    conn.close()
    return inserted, skipped, errors[:100]


@bp.route('/import/records', methods=['POST'])
@require_key()
def import_records():
    body = request.get_json(silent=True)
    items = body.get('records') if isinstance(body, dict) else body
    if not isinstance(items, list) or not items:
        return _fail(400, '请求体应为记录数组，或 {"records": [...]}', 400)
    if len(items) > 10000:
        return _fail(400, '单次最多导入 10000 条', 400)
    inserted, skipped, errors = _insert_imports(
        items, auto_create=bool((body or {}).get('auto_create_station', True)
                                if isinstance(body, dict) else True))
    try:
        from modules.alerts import api_generate_alert_for_records
        api_generate_alert_for_records()
    except Exception:
        pass
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '批量入库',
           f'提交{len(items)}条，入库{inserted}条，跳过{skipped}条')
    return _ok({'total': len(items), 'inserted': inserted, 'skipped': skipped,
                'errors': errors})


@bp.route('/import/file', methods=['POST'])
@require_key()
def import_file():
    from modules.data_import import read_file, validate_df
    import uuid
    from database import DATA_DIR
    f = request.files.get('file')
    if not f or not f.filename:
        return _fail(400, '请通过 multipart/form-data 上传 file 字段', 400)
    if not f.filename.lower().endswith(('.xlsx', '.xls', '.csv')):
        return _fail(400, '仅支持 .xlsx / .xls / .csv', 400)
    commit = str(request.form.get('commit', 'false')).lower() in ('1', 'true', 'yes')
    path = os.path.join(DATA_DIR, f'tmp_{uuid.uuid4().hex}' + os.path.splitext(f.filename)[1])
    f.save(path)
    try:
        df = read_file(path)
        valid, errors, missing = validate_df(df)
        if missing:
            return _fail(400, f'文件缺少必填列：{"、".join(missing)}', 400)
        inserted = 0
        if commit and valid:
            inserted, skipped, more = _insert_imports(valid)
            errors = errors + more
            try:
                from modules.alerts import api_generate_alert_for_records
                api_generate_alert_for_records()
            except Exception:
                pass
    finally:
        if os.path.exists(path):
            os.remove(path)
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '文件校验',
           f'{f.filename} 有效{len(valid)}行，入库{inserted}条')
    return _ok({'file': f.filename, 'total_rows': len(df), 'valid_rows': len(valid),
                'committed': commit, 'inserted': inserted, 'errors': errors[:100]})


# ==================== 统计分析 ====================
@bp.route('/stats/summary')
@require_key()
def stats_summary():
    from modules.analytics import kpi_summary
    days = request.args.get('days', default=30, type=int)
    return _ok(kpi_summary(days=days))


@bp.route('/stats/distribution')
@require_key()
def stats_distribution():
    dims = {'station_type': 's.station_type', 'device_type': 'r.device_type',
            'scenario': 's.scenario', 'month': "substr(r.stat_date,1,7)"}
    dim = request.args.get('dim', 'station_type')
    col = dims.get(dim, dims['station_type'])
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT {col} AS label, COUNT(*) AS cnt,
                ROUND(SUM(r.electricity),1) AS total_kwh,
                ROUND(AVG(r.daily_energy),2) AS avg_daily
            FROM energy_records r JOIN stations s ON s.name=r.station_name
            GROUP BY {col} ORDER BY total_kwh DESC''').fetchall()
    conn.close()
    return _ok({'dim': dim, 'items': [dict(r) for r in rows]})


@bp.route('/stats/trend')
@require_key()
def stats_trend():
    gran = request.args.get('gran', 'month')
    expr = "substr(r.stat_date,1,7)" if gran == 'month' else 'r.stat_date'
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT {expr} AS label, ROUND(SUM(r.electricity),1) AS total,
                ROUND(AVG(r.daily_energy),2) AS avg_daily
            FROM energy_records r GROUP BY {expr} ORDER BY label''').fetchall()
    conn.close()
    return _ok({'gran': gran, 'items': [dict(r) for r in rows]})


@bp.route('/stats/benchmark')
@require_key()
def stats_benchmark():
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
    return _ok(out)


@bp.route('/dashboard/overview')
@require_key()
def dashboard_overview():
    from modules.analytics import kpi_summary
    days = request.args.get('days', default=30, type=int)
    conn = get_db(ENERGY_DB)
    top = conn.execute('''SELECT station_name, ROUND(SUM(electricity),1) AS total_kwh
                          FROM energy_records GROUP BY station_name
                          ORDER BY total_kwh DESC LIMIT 10''').fetchall()
    dev = conn.execute('''SELECT device_type, ROUND(SUM(electricity),1) AS total_kwh,
                          ROUND(SUM(electricity)*100.0/(SELECT SUM(electricity)
                              FROM energy_records),2) AS ratio
                          FROM energy_records GROUP BY device_type''').fetchall()
    types = conn.execute('''SELECT s.station_type, ROUND(SUM(r.electricity),1) AS total_kwh
                            FROM energy_records r JOIN stations s ON s.name=r.station_name
                            GROUP BY s.station_type ORDER BY total_kwh DESC''').fetchall()
    conn.close()
    return _ok({'kpi': kpi_summary(days), 'top_stations': [dict(r) for r in top],
                'device_share': [dict(r) for r in dev], 'station_type_share': [dict(r) for r in types]})


@bp.route('/profile')
@require_key()
def profile_api():
    from modules.profile import build_profile
    return _ok(build_profile())


@bp.route('/forecast')
@require_key()
def forecast_api():
    from modules.analytics import forecast_energy
    station = (request.args.get('station') or '').strip() or None
    horizon = request.args.get('horizon', default=7, type=int)
    history = request.args.get('history_days', default=60, type=int)
    try:
        return _ok(forecast_energy(station=station, horizon=horizon, history_days=history))
    except ValueError as e:
        return _fail(400, str(e), 400)


# ==================== 异常识别 ====================
@bp.route('/anomalies')
@require_key()
def anomalies_list():
    from modules.anomaly import get_abnormal_stations
    data = get_abnormal_stations()
    return _ok({'total': len(data), 'items': data})


@bp.route('/anomalies/detect', methods=['POST'])
@require_key()
def anomalies_detect():
    from modules.analytics import detect_statistical_anomalies
    d = request.get_json(silent=True) or {}
    try:
        return _ok(detect_statistical_anomalies(
            method=d.get('method', 'zscore'),
            threshold=float(d.get('threshold', 3.0)),
            days=int(d.get('days', 45)),
            min_samples=int(d.get('min_samples', 10))))
    except (TypeError, ValueError) as e:
        return _fail(400, f'参数错误：{e}', 400)


@bp.route('/anomalies/rerun', methods=['POST'])
@require_key()
def anomalies_rerun():
    from modules.data_import import reflag_all
    from modules.alerts import api_generate_alert_for_records
    d = request.get_json(silent=True) or {}
    try:
        b_thr = float(d.get('baseline_threshold', 0.2))
        m_thr = float(d.get('mom_threshold', 0.1))
        if not (0 < b_thr < 2) or not (0 < m_thr < 5):
            raise ValueError
    except (TypeError, ValueError):
        return _fail(400, '阈值格式不正确（基线阈值0~2，环比阈值0~5）', 400)
    set_config('baseline_threshold', b_thr)
    set_config('mom_threshold', m_thr)
    t0 = time.time()
    n = reflag_all()
    alerts = 0
    try:
        alerts = api_generate_alert_for_records()
    except Exception:
        pass
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '重算异常',
           f'基线{b_thr} 环比{m_thr} 重标{n}')
    return _ok({'reflagged': n, 'new_alerts': alerts,
                'cost_seconds': round(time.time() - t0, 2)})


@bp.route('/anomalies/ranking')
@require_key()
def anomalies_ranking():
    by = request.args.get('by', 'station_type')
    if by not in ('station_type', 'scenario'):
        by = 'station_type'
    conn = get_db(ENERGY_DB)
    rows = conn.execute(f'''SELECT s.{by} AS dim, COUNT(DISTINCT s.name) AS station_count,
                ROUND(AVG(r.efficiency),4) AS avg_efficiency,
                ROUND(SUM(r.electricity),1) AS total_kwh,
                ROUND(AVG(r.daily_energy),2) AS avg_daily
            FROM energy_records r JOIN stations s ON s.name=r.station_name
            WHERE r.efficiency IS NOT NULL GROUP BY s.{by}
            ORDER BY avg_efficiency DESC''').fetchall()
    conn.close()
    return _ok({'by': by, 'items': [dict(r) for r in rows]})


# ==================== 节能策略 ====================
@bp.route('/strategies')
@require_key()
def strategies_list():
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute('SELECT * FROM strategies ORDER BY id').fetchall()]
    conn.close()
    return _ok({'total': len(rows), 'items': rows})


def _save_strategy(d, sid=None):
    name = (d.get('name') or '').strip()
    if not name:
        return None, '策略名称不能为空'
    try:
        s_min = float(d.get('saving_min'))
        s_max = float(d.get('saving_max'))
        if not (0 <= s_min <= s_max <= 1):
            raise ValueError
    except (TypeError, ValueError):
        return None, '节电率需为0~1的小数，且下限≤上限'
    vals = (name, d.get('station_type') or '*', d.get('scenario') or '*',
            d.get('load_condition') or '*', s_min, s_max,
            float(d.get('investment') or 0), (d.get('advice') or '').strip())
    conn = get_db(ENERGY_DB)
    if sid:
        conn.execute('''UPDATE strategies SET name=?,station_type=?,scenario=?,load_condition=?,
                        saving_min=?,saving_max=?,investment=?,advice=? WHERE id=?''', vals + (sid,))
    else:
        cur = conn.execute('''INSERT INTO strategies(name,station_type,scenario,load_condition,
                        saving_min,saving_max,investment,advice,created_at)
                        VALUES(?,?,?,?,?,?,?,?,?)''', vals + (now_str(),))
        sid = cur.lastrowid
    conn.commit()
    conn.close()
    return sid, None


@bp.route('/strategies', methods=['POST'])
@require_key(admin=True)
def strategies_create():
    sid, err = _save_strategy(request.get_json(silent=True) or {})
    if err:
        return _fail(400, err, 400)
    log_op(g.api_identity['owner'], 'admin', '开放API', '新增策略', f'#{sid}')
    return _ok({'id': sid})


@bp.route('/strategies/<int:sid>', methods=['PUT'])
@require_key(admin=True)
def strategies_update(sid):
    conn = get_db(ENERGY_DB)
    if not conn.execute('SELECT 1 FROM strategies WHERE id=?', (sid,)).fetchone():
        conn.close()
        return _fail(404, '策略不存在', 404)
    conn.close()
    new_id, err = _save_strategy(request.get_json(silent=True) or {}, sid)
    if err:
        return _fail(400, err, 400)
    log_op(g.api_identity['owner'], 'admin', '开放API', '编辑策略', f'#{sid}')
    return _ok({'id': sid})


@bp.route('/strategies/<int:sid>', methods=['DELETE'])
@require_key(admin=True)
def strategies_delete(sid):
    conn = get_db(ENERGY_DB)
    cur = conn.execute('DELETE FROM strategies WHERE id=?', (sid,))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return _fail(404, '策略不存在', 404)
    log_op(g.api_identity['owner'], 'admin', '开放API', '删除策略', f'#{sid}')
    return _ok({'deleted': sid})


@bp.route('/strategies/recommend')
@require_key()
def strategies_recommend():
    from modules.strategy import recommend_for
    station = (request.args.get('station') or '').strip()
    if not station:
        return _fail(400, '缺少 station 参数', 400)
    r = recommend_for(station)
    if r is None:
        return _fail(404, '基站不存在', 404)
    return _ok(r)


@bp.route('/strategies/recommend-all')
@require_key()
def strategies_recommend_all():
    from modules.strategy import recommend_for
    from modules.anomaly import get_abnormal_stations
    scope = request.args.get('scope', 'abnormal')
    conn = get_db(ENERGY_DB)
    if scope == 'all':
        names = [r['name'] for r in conn.execute('SELECT name FROM stations ORDER BY name')]
    else:
        names = sorted({a['station_name'] for a in get_abnormal_stations()})
    conn.close()
    results, no_match = [], 0
    for n in names:
        r = recommend_for(n)
        if r is None:
            continue
        if r.get('strategy'):
            results.append(r)
        else:
            no_match += 1
    return _ok({'scope': scope, 'total': len(names), 'matched': len(results),
                'no_match': no_match, 'items': results})


# ==================== 成效跟踪 ====================
@bp.route('/trackings')
@require_key()
def trackings_list():
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM trackings ORDER BY implement_date DESC, id DESC').fetchall()]
    conn.close()
    return _ok({'items': rows, 'track_days': get_config_int('track_days', 30)})


@bp.route('/trackings', methods=['POST'])
@require_key()
def trackings_create():
    from modules.tracking import compute_tracking
    d = request.get_json(silent=True) or {}
    station = (d.get('station_name') or '').strip()
    measure = (d.get('measure_type') or '').strip()
    impl_date = (d.get('implement_date') or '').strip()
    if not station or not measure or not impl_date:
        return _fail(400, 'station_name、measure_type、implement_date 均为必填', 400)
    try:
        datetime.strptime(impl_date, '%Y-%m-%d')
    except ValueError:
        return _fail(400, 'implement_date 格式应为 YYYY-MM-DD', 400)
    conn = get_db(ENERGY_DB)
    if not conn.execute('SELECT 1 FROM stations WHERE name=?', (station,)).fetchone():
        conn.close()
        return _fail(400, '基站不存在', 400)
    s = conn.execute('SELECT saving_min,saving_max FROM strategies WHERE name=?',
                     (measure,)).fetchone()
    est = round((s['saving_min'] + s['saving_max']) / 2, 4) if s else None
    cur = conn.execute('''INSERT INTO trackings(station_name,measure_type,implement_date,
                         est_rate,created_at) VALUES(?,?,?,?,?)''',
                       (station, measure, impl_date, est, now_str()))
    tid = cur.lastrowid
    t = conn.execute('SELECT * FROM trackings WHERE id=?', (tid,)).fetchone()
    upd = compute_tracking(t)
    conn.execute(f'UPDATE trackings SET {",".join(k + "=?" for k in upd)} WHERE id=?',
                 list(upd.values()) + [tid])
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '新增跟踪',
           f'{station} {measure} {impl_date}')
    return _ok({'id': tid, 'est_rate': est, 'result': compute_tracking(t) if t else None})


@bp.route('/trackings/refresh', methods=['POST'])
@require_key()
def trackings_refresh():
    from modules.tracking import compute_tracking
    conn = get_db(ENERGY_DB)
    rows = conn.execute('SELECT * FROM trackings').fetchall()
    for t in rows:
        upd = compute_tracking(t)
        conn.execute(f'UPDATE trackings SET {",".join(k + "=?" for k in upd)} WHERE id=?',
                     list(upd.values()) + [t['id']])
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '重算跟踪', f'{len(rows)}条')
    return _ok({'recalculated': len(rows)})


@bp.route('/trackings/<int:tid>', methods=['DELETE'])
@require_key()
def trackings_delete(tid):
    conn = get_db(ENERGY_DB)
    cur = conn.execute('DELETE FROM trackings WHERE id=?', (tid,))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        return _fail(404, '跟踪记录不存在', 404)
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '删除跟踪', f'#{tid}')
    return _ok({'deleted': tid})


# ==================== 成本核算 ====================
@bp.route('/cost/analysis')
@require_key()
def cost_analysis():
    from modules.cost import analyze_cost
    return _ok(analyze_cost())


@bp.route('/cost/config', methods=['PUT'])
@require_key()
def cost_config():
    keys = ('price', 'labor_cost', 'equipment_life', 'depreciation_rate',
            'discount_rate', 'maintenance_rate', 'carbon_factor')
    d = request.get_json(silent=True) or {}
    updated = {}
    for k in keys:
        if k in d and d[k] not in (None, ''):
            try:
                v = float(d[k])
            except (TypeError, ValueError):
                return _fail(400, f'{k} 必须为数值', 400)
            if v < 0:
                return _fail(400, f'{k} 不能为负数', 400)
            set_config(k, str(v))
            updated[k] = v
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '更新成本参数', str(updated))
    return _ok({'updated': updated, 'config': {k: get_config_float(k, 0) for k in keys}})


# ==================== 告警中心 ====================
@bp.route('/alerts')
@require_key()
def alerts_list():
    cond, params = ['1=1'], []
    for k, col in (('status', 'a.status'), ('level', 'a.level'),
                   ('alert_type', 'a.alert_type'), ('scenario', 'a.scenario')):
        if request.args.get(k):
            cond.append(f'{col}=?')
            params.append(request.args[k])
    if request.args.get('station'):
        cond.append('a.station_name LIKE ?')
        params.append('%' + request.args['station'] + '%')
    page, size, offset = _page()
    where = ' AND '.join(cond)
    conn = get_db(ENERGY_DB)
    total = conn.execute(f'SELECT COUNT(*) c FROM alerts a WHERE {where}', params).fetchone()['c']
    rows = [dict(r) for r in conn.execute(f'''SELECT a.*, st.name AS strategy_name,
                t.measure_type AS tracking_measure FROM alerts a
            LEFT JOIN strategies st ON st.id=a.strategy_id
            LEFT JOIN trackings t ON t.id=a.tracking_id
            WHERE {where} ORDER BY CASE a.level WHEN 'critical' THEN 0
                WHEN 'warning' THEN 1 ELSE 2 END, a.created_at DESC
            LIMIT ? OFFSET ?''', params + [size, offset]).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total}})


@bp.route('/alerts/stats')
@require_key()
def alerts_stats():
    conn = get_db(ENERGY_DB)
    status = {r['status']: r['c'] for r in conn.execute(
        'SELECT status, COUNT(*) c FROM alerts GROUP BY status')}
    level = {r['level']: r['c'] for r in conn.execute(
        'SELECT level, COUNT(*) c FROM alerts GROUP BY level')}
    today = datetime.now().strftime('%Y-%m-%d')
    today_new = conn.execute('SELECT COUNT(*) c FROM alerts WHERE DATE(created_at)=?',
                             (today,)).fetchone()['c']
    avg = conn.execute("""SELECT AVG(julianday(updated_at)-julianday(created_at))
                          FROM alerts WHERE status='resolved'""").fetchone()[0]
    conn.close()
    total = sum(status.values())
    return _ok({'total': total, 'status': status,
                'level': {k: level.get(k, 0) for k in ('critical', 'warning', 'info')},
                'today_new': today_new,
                'resolution_rate': round(status.get('resolved', 0) / total * 100, 1) if total else 0,
                'avg_resolve_days': round(avg, 1) if avg else 0})


@bp.route('/alerts/generate', methods=['POST'])
@require_key()
def alerts_generate():
    from modules.alerts import api_generate_alert_for_records
    created = api_generate_alert_for_records()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '生成告警', f'{created}条')
    return _ok({'created': created})


@bp.route('/alerts/<int:aid>', methods=['PATCH'])
@require_key()
def alerts_update(aid):
    d = request.get_json(silent=True) or {}
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM alerts WHERE id=?', (aid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '告警不存在', 404)
    updates, params = [], []
    for k in ('status', 'assignee', 'strategy_id', 'tracking_id'):
        if k in d:
            updates.append(f'{k}=?')
            params.append(d[k] if d[k] not in ('', None) else None)
    if d.get('note'):
        updates.append('detail=?')
        params.append((row['detail'] or '') + '\n\n[' + now_str() + '] ' + str(d['note']))
    if updates:
        updates.append('updated_at=?')
        params.append(now_str())
        params.append(aid)
        conn.execute(f'UPDATE alerts SET {",".join(updates)} WHERE id=?', params)
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '更新告警', f'#{aid}')
    return _ok({'id': aid})


@bp.route('/alerts/batch', methods=['POST'])
@require_key()
def alerts_batch():
    d = request.get_json(silent=True) or {}
    ids = d.get('ids') or []
    action = d.get('action')
    if not isinstance(ids, list) or not ids or action not in ('assign', 'resolve', 'ignore', 'processing'):
        return _fail(400, 'ids 为非空数组，action 支持 assign/resolve/ignore/processing', 400)
    marks = ','.join('?' * len(ids))
    now = now_str()
    conn = get_db(ENERGY_DB)
    if action == 'assign':
        conn.execute(f"UPDATE alerts SET assignee=?,status='processing',updated_at=? WHERE id IN ({marks})",
                     [d.get('assignee'), now] + ids)
    elif action == 'resolve':
        conn.execute(f"UPDATE alerts SET status='resolved',updated_at=? WHERE id IN ({marks})",
                     [now] + ids)
    elif action == 'ignore':
        conn.execute(f"UPDATE alerts SET status='ignored',updated_at=? WHERE id IN ({marks})",
                     [now] + ids)
    else:
        conn.execute(f"UPDATE alerts SET status='processing',updated_at=? WHERE id IN ({marks})",
                     [now] + ids)
    conn.commit()
    conn.close()
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '批量告警', f'{action} {len(ids)}条')
    return _ok({'action': action, 'affected': len(ids)})


# ==================== 运维时间线 ====================
@bp.route('/timeline/events')
@require_key()
def timeline_events():
    from modules.timeline import collect_events
    start = request.args.get('start', (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d'))
    end = request.args.get('end', datetime.now().strftime('%Y-%m-%d'))
    types = set(request.args.get('types', 'alert,strategy,tracking,review').split(','))
    return _ok(collect_events(start, end, types))


@bp.route('/timeline/flow')
@require_key()
def timeline_flow():
    conn = get_db(ENERGY_DB)
    records_abn = conn.execute('SELECT COUNT(*) c FROM energy_records WHERE is_abnormal=1').fetchone()['c']
    alert_total = conn.execute('SELECT COUNT(*) c FROM alerts').fetchone()['c']
    alert_pending = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='pending'").fetchone()['c']
    alert_resolved = conn.execute("SELECT COUNT(*) c FROM alerts WHERE status='resolved'").fetchone()['c']
    matched = conn.execute("""SELECT COUNT(*) c FROM alerts
                              WHERE tracking_id IS NOT NULL AND strategy_id IS NOT NULL""").fetchone()['c']
    tracking_total = conn.execute('SELECT COUNT(*) c FROM trackings').fetchone()['c']
    evaluated = conn.execute('SELECT COUNT(*) c FROM trackings WHERE actual_rate IS NOT NULL').fetchone()['c']
    conn.close()
    steps = [
        {'name': '异常产生', 'count': records_abn},
        {'name': '告警生成', 'count': alert_total},
        {'name': '告警指派', 'count': alert_total - alert_pending},
        {'name': '策略匹配', 'count': matched},
        {'name': '改造实施', 'count': tracking_total},
        {'name': '成效评估', 'count': evaluated},
        {'name': '告警关闭', 'count': alert_resolved},
    ]
    return _ok({'steps': steps})


# ==================== 报表 ====================
@bp.route('/reports')
@require_key()
def reports_list():
    from modules.reports import EXPORT_TYPES
    return _ok({'types': EXPORT_TYPES, 'formats': ['xlsx', 'pdf'],
                'usage': 'GET /api/v1/reports/export?type=能耗统计表&fmt=xlsx'})


@bp.route('/reports/export')
@require_key()
def reports_export():
    from modules.reports import (EXPORT_TYPES, build_rows, export_dir,
                                 write_pdf, write_xlsx)
    rtype = request.args.get('type', '')
    fmt = request.args.get('fmt', 'xlsx')
    if rtype not in EXPORT_TYPES:
        return _fail(400, f'未知报表类型，可选：{"、".join(EXPORT_TYPES)}', 400)
    if fmt not in ('xlsx', 'pdf'):
        return _fail(400, 'fmt 仅支持 xlsx 或 pdf', 400)
    head, rows = build_rows(rtype)
    if not rows:
        return _fail(404, f'{rtype}暂无数据', 404)
    fname = f"{rtype}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{fmt}"
    path = os.path.join(export_dir(), fname)
    if fmt == 'pdf':
        write_pdf(path, rtype, head, rows)
    else:
        write_xlsx(path, rtype, head, rows)
    log_op(g.api_identity['owner'], g.api_identity['role'], '开放API', '导出报表',
           f'{rtype}({fmt}) {len(rows)}行')
    return send_file(path, as_attachment=True, download_name=fname)


# ==================== 用户认证（公开接口） ====================
def _check_pwd_strength(pwd):
    import re
    if len(pwd) < 8:
        return False, '密码长度至少8位'
    if not re.search(r'[a-z]', pwd) or not re.search(r'[A-Z]', pwd) or not re.search(r'\d', pwd):
        return False, '密码需同时包含小写字母、大写字母和数字'
    return True, ''


@bp.route('/auth/register', methods=['POST'])
def auth_register():
    """公开接口：普通用户自助注册（无需鉴权）"""
    from werkzeug.security import generate_password_hash
    from database import ADMIN_DB, get_db as get_user_db
    body = request.get_json(silent=True)
    if body is None:
        body = dict(request.form) if request.form else {}
    username = (body.get('username') or '').strip()
    password = body.get('password') or ''
    password2 = body.get('password2') or body.get('password_confirm') or ''
    duty = (body.get('duty') or '').strip()
    display_name = (body.get('display_name') or '').strip()

    if not username or not password:
        return _fail(400, '用户名与密码不能为空', 400)
    if not password2:
        password2 = body.get('password_confirm') or ''
    if password != password2:
        return _fail(400, '两次输入的密码不一致', 400)
    strength_ok, strength_msg = _check_pwd_strength(password)
    if not strength_ok:
        return _fail(400, strength_msg, 400)

    conn = get_user_db(ADMIN_DB)
    if conn.execute('SELECT 1 FROM users WHERE username=?', (username,)).fetchone():
        conn.close()
        return _fail(409, '用户名已存在', 409)
    conn.execute('INSERT INTO users(username,password_hash,duty,status,created_at) VALUES(?,?,?,?,?)',
                 (username, generate_password_hash(password), duty, 'active', now_str()))
    conn.commit()
    conn.close()

    # 同步创建 user_preferences
    energy_conn = get_db(ENERGY_DB)
    energy_conn.execute('INSERT INTO user_preferences(username,display_name,duty,updated_at) VALUES(?,?,?,?)',
                        (username, display_name or username, duty, now_str()))
    energy_conn.commit()
    energy_conn.close()

    log_op(username, 'user', '开放API', '注册', f'API注册普通用户，职务：{duty}')
    return _ok({'username': username, 'role': 'user'},
               message='注册成功，请使用 POST /api/v1/auth/login 登录获取会话')


@bp.route('/auth/login', methods=['POST'])
def auth_login():
    """公开接口：登录成功后在 Cookie 中建立 Flask session（可复用浏览器会话鉴权）"""
    from werkzeug.security import check_password_hash
    from database import ADMIN_DB, SU_ADMIN_DB, get_db as get_user_db

    body = request.get_json(silent=True) or {}
    username = (body.get('username') or '').strip()
    password = body.get('password') or ''
    if not username or not password:
        return _fail(400, '用户名与密码不能为空', 400)

    # 先查管理员库
    conn = get_user_db(SU_ADMIN_DB)
    row = conn.execute('SELECT * FROM admins WHERE username=?', (username,)).fetchone()
    conn.close()
    if row and check_password_hash(row['password_hash'], password):
        session.update(username=username, role='admin')
        log_op(username, 'admin', '开放API', '登录', 'API登录管理员成功')
        return _ok({'username': username, 'role': 'admin'})

    # 再查普通用户库
    conn = get_user_db(ADMIN_DB)
    row = conn.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
    conn.close()
    if row:
        status = row['status'] or 'active'
        if status != 'active':
            return _fail(403, '账号已停用，请联系管理员', 403)
        if check_password_hash(row['password_hash'], password):
            session.update(username=username, role='user')
            conn = get_user_db(ADMIN_DB)
            conn.execute('UPDATE users SET last_login=? WHERE username=?', (now_str(), username))
            conn.commit()
            conn.close()
            log_op(username, 'user', '开放API', '登录', 'API登录普通用户成功')
            duty_val = row['duty'] if 'duty' in row.keys() and row['duty'] else ''
            return _ok({'username': username, 'role': 'user', 'display_name': duty_val})

    return _fail(401, '用户名或密码错误', 401)


@bp.route('/auth/logout', methods=['POST'])
def auth_logout():
    """公开接口：清除当前会话"""
    user, role = session.get('username'), session.get('role')
    session.clear()
    if user:
        log_op(user, role or '', '开放API', '登出', '')
    return _ok({'logged_out': True})


@bp.route('/auth/me')
@require_key()
def auth_me():
    """返回当前身份的完整个人信息"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']

    out = {'username': username, 'role': role}

    # 从 admin.db / su_admin.db 取用户基础信息
    from database import ADMIN_DB, SU_ADMIN_DB, get_db as get_user_db
    if role == 'admin':
        conn = get_user_db(SU_ADMIN_DB)
        row = conn.execute('SELECT username,created_at FROM admins WHERE username=?', (username,)).fetchone()
        conn.close()
    else:
        conn = get_user_db(ADMIN_DB)
        row = conn.execute('SELECT username,duty,status,last_login,created_at FROM users WHERE username=?',
                           (username,)).fetchone()
        conn.close()
    if row:
        out.update(dict(row))

    # 偏好设置
    conn = get_db(ENERGY_DB)
    pref = conn.execute('SELECT * FROM user_preferences WHERE username=?', (username,)).fetchone()
    if pref:
        out['preferences'] = dict(pref)

    # 数据范围（普通用户）
    if role != 'admin':
        scopes = [dict(r) for r in conn.execute(
            'SELECT station_name,granted_by,created_at FROM user_stations WHERE username=?',
            (username,)).fetchall()]
        out['station_scopes'] = scopes
        out['station_scope_count'] = len(scopes)
    conn.close()

    # 关联的 API Token 概览
    conn = get_db(ENERGY_DB)
    token_stat = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(CASE WHEN status='active' THEN 1 ELSE 0 END),0) a "
        "FROM api_tokens WHERE owner=?", (username,)).fetchone()
    out['api_tokens'] = {'total': token_stat['c'], 'active': token_stat['a']}
    conn.close()
    return _ok(out)


@bp.route('/auth/password', methods=['PUT'])
@require_key()
def auth_password():
    """修改当前登录账号的密码"""
    from werkzeug.security import check_password_hash, generate_password_hash
    from database import ADMIN_DB, SU_ADMIN_DB, get_db as get_user_db
    d = request.get_json(silent=True) or {}
    old = d.get('old_password') or ''
    new = d.get('new_password') or d.get('password') or ''
    new2 = d.get('new_password2') or d.get('password_confirm') or ''
    if not new or not new2:
        return _fail(400, '新旧密码均需填写', 400)
    if new != new2:
        return _fail(400, '两次输入的新密码不一致', 400)
    strength_ok, strength_msg = _check_pwd_strength(new)
    if not strength_ok:
        return _fail(400, strength_msg, 400)

    ident = g.api_identity
    username = ident['owner']
    db = SU_ADMIN_DB if ident['role'] == 'admin' else ADMIN_DB
    table = 'admins' if ident['role'] == 'admin' else 'users'
    conn = get_user_db(db)
    row = conn.execute(f'SELECT * FROM {table} WHERE username=?', (username,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '账号不存在', 404)
    if not check_password_hash(row['password_hash'], old):
        conn.close()
        return _fail(400, '原密码错误', 400)
    conn.execute(f'UPDATE {table} SET password_hash=? WHERE username=?', (generate_password_hash(new), username))
    conn.commit()
    conn.close()
    log_op(username, ident['role'], '开放API', '修改密码', 'API修改本人密码')
    return _ok({'updated': True})


@bp.route('/auth/preferences', methods=['PUT'])
@require_key()
def auth_preferences():
    """更新个人偏好（默认窗口、通知级别、显示名等）"""
    ident = g.api_identity
    username = ident['owner']
    d = request.get_json(silent=True) or {}
    fields = {}
    for k in ('display_name', 'duty', 'notify_level'):
        if k in d and d[k] not in (None, ''):
            fields[k] = str(d[k])[:50]
    if 'default_days' in d:
        try:
            v = int(d['default_days'])
            if 1 <= v <= 365:
                fields['default_days'] = v
        except (TypeError, ValueError):
            pass
    if not fields:
        return _fail(400, '未提供任何可更新字段', 400)
    fields['updated_at'] = now_str()
    sets = ','.join(f'{k}=?' for k in fields)
    vals = list(fields.values())
    conn = get_db(ENERGY_DB)
    conn.execute('INSERT INTO user_preferences(username) VALUES(?) '
                 f'ON CONFLICT(username) DO UPDATE SET {sets}', [username] + vals)
    conn.commit()
    pref = dict(conn.execute('SELECT * FROM user_preferences WHERE username=?', (username,)).fetchone())
    conn.close()
    return _ok(pref)


# ==================== 用户数据范围（普通用户专属过滤） ====================
def _get_user_scoped_stations(username):
    """返回 user 账号被授权的基站名列表；admin 或无授权则返回 None（表示全量）"""
    conn = get_db(ENERGY_DB)
    rows = [r['station_name'] for r in conn.execute(
        'SELECT station_name FROM user_stations WHERE username=?', (username,)).fetchall()]
    conn.close()
    if not rows:
        return None
    return rows


def _station_filter_for_user(username, role, alias='r'):
    """返回 (where_clause, params) —— admin 返回 ('1=1', [])，user 返回限定 WHERE 子句
    alias: 表别名前缀，默认 'r'（energy_records），alerts 表传 'a'"""
    if role == 'admin':
        return '1=1', []
    scoped = _get_user_scoped_stations(username)
    if scoped is None:
        return '1=1', []   # 没有配置范围时默认也看全部（防止误拦）
    if not scoped:
        return '0=1', []   # 空列表 = 无权限
    marks = ','.join('?' * len(scoped))
    return f'{alias}.station_name IN ({marks})', list(scoped)


def _station_filter_for_user_s(username, role):
    """针对 stations 表的过滤（s.name IN ...）"""
    if role == 'admin':
        return '1=1', []
    scoped = _get_user_scoped_stations(username)
    if scoped is None:
        return '1=1', []
    if not scoped:
        return '0=1', []
    marks = ','.join('?' * len(scoped))
    return f's.name IN ({marks})', list(scoped)


# ==================== 用户专属业务 API ====================

# ---------- 用户工作台 ----------
@bp.route('/user/workspace')
@require_key()
def user_workspace():
    """普通用户工作台概览：KPI + 待办 + 告警 + 推荐 + 我的基站"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    # 为不同别名的表分别生成权限过滤
    scope_wf_r, scope_params_r = _station_filter_for_user(username, role, alias='r')  # energy_records
    scope_wf_a, scope_params_a = _station_filter_for_user(username, role, alias='a')  # alerts
    scope_wf_t, scope_params_t = _station_filter_for_user(username, role, alias='t')  # trackings
    scope_wf_s, scope_params_s = _station_filter_for_user_s(username, role)            # stations

    conn = get_db(ENERGY_DB)
    # 我的基站列表 + 统计
    my_stations_sql = f"""SELECT s.id, s.name, s.station_type, s.scenario,
                                 COUNT(r.id) AS records_cnt,
                                 ROUND(COALESCE(SUM(r.electricity),0),1) AS total_kwh,
                                 ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                 COALESCE(SUM(r.is_abnormal),0) AS abnormal_cnt
                          FROM stations s
                          LEFT JOIN energy_records r ON r.station_name=s.name
                          WHERE {scope_wf_s}
                          GROUP BY s.id ORDER BY s.name"""
    my_stations = [dict(r) for r in conn.execute(my_stations_sql, scope_params_s).fetchall()]

    # 系统 KPI（按范围过滤）
    start_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
    kpi = conn.execute(f"""SELECT COUNT(DISTINCT r.station_name) AS stations,
                                 COUNT(*) AS records,
                                 ROUND(COALESCE(SUM(r.electricity),0),1) AS total_kwh,
                                 ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                 COALESCE(SUM(r.is_abnormal),0) AS abnormal_cnt
                          FROM energy_records r
                          WHERE r.stat_date>=? AND {scope_wf_r}""",
                       [start_date] + scope_params_r).fetchone()

    # 我的告警
    my_alerts_sql = f"""SELECT a.id, a.level, a.title, a.status, a.station_name,
                               a.device_type, a.created_at, a.assignee
                        FROM alerts a WHERE 1=1"""
    my_params = []
    if role != 'admin':
        my_alerts_sql += f" AND ({scope_wf_a} OR a.assignee=?)"
        my_params = scope_params_a + [username]
    # 优先展示指派给我的 + 待处理的
    my_alerts_sql += " ORDER BY CASE WHEN a.assignee=? AND a.status IN ('pending','processing') THEN 0 " \
                     "WHEN a.status IN ('pending','processing') THEN 1 ELSE 2 END, " \
                     "CASE a.level WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, a.created_at DESC LIMIT 20"
    my_params += [username]
    my_alerts = [dict(r) for r in conn.execute(my_alerts_sql, my_params).fetchall()]

    # 告警统计
    alert_stats_sql = f"""SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN status IN ('pending','processing') THEN 1 ELSE 0 END),0) AS open,
                COALESCE(SUM(CASE WHEN status='pending' AND assignee=? THEN 1 ELSE 0 END),0) AS my_pending
        FROM alerts a WHERE 1=1"""
    alert_params = [username]
    if role != 'admin':
        alert_stats_sql += f" AND ({scope_wf_a} OR a.assignee=?)"
        alert_params = [username] + scope_params_a + [username]
    alert_stats = conn.execute(alert_stats_sql, alert_params).fetchone()

    # 我的改造跟踪
    tracking_sql = f"""SELECT t.id, t.station_name, t.measure_type, t.implement_date,
                              t.est_rate, t.actual_rate, t.actual_saving, t.status
                       FROM trackings t WHERE {scope_wf_t}
                       ORDER BY t.implement_date DESC LIMIT 20"""
    my_trackings = [dict(r) for r in conn.execute(tracking_sql, scope_params_t).fetchall()]

    # 我的能耗趋势（最近 14 天）
    trend_sql = f"""SELECT stat_date, ROUND(SUM(daily_energy),2) AS v
                    FROM energy_records r WHERE {scope_wf_r}
                    GROUP BY stat_date ORDER BY stat_date DESC LIMIT 14"""
    trend = [dict(r) for r in reversed(conn.execute(trend_sql, scope_params_r).fetchall())]

    conn.close()

    # 推荐策略（前 3 个异常最重的站）
    top_abn = sorted([s for s in my_stations if s['abnormal_cnt'] and s['abnormal_cnt'] > 0],
                     key=lambda x: -x['abnormal_cnt'])[:3]
    recommendations = []
    try:
        from modules.strategy import recommend_for
        for st in top_abn:
            rec = recommend_for(st['name'])
            if rec and rec.get('strategy'):
                s = rec['strategy']
                recommendations.append({
                    'station': st['name'],
                    'station_type': st['station_type'],
                    'strategy': s['name'],
                    'saving_range': f"{s['saving_min']*100:.0f}%~{s['saving_max']*100:.0f}%",
                    'advice': s['advice'][:80] if s['advice'] else '',
                })
    except Exception:
        pass

    return _ok({
        'station_count': len(my_stations),
        'kpi_30d': {
            'stations': kpi['stations'] if kpi else 0,
            'records': kpi['records'] if kpi else 0,
            'total_kwh': kpi['total_kwh'] if kpi else 0,
            'avg_daily': kpi['avg_daily'] if kpi else 0,
            'abnormal_cnt': kpi['abnormal_cnt'] if kpi else 0,
        },
        'my_stations': my_stations[:20],
        'alerts': {
            'total': alert_stats['total'] if alert_stats else 0,
            'open': alert_stats['open'] if alert_stats else 0,
            'my_pending': alert_stats['my_pending'] if alert_stats else 0,
            'items': my_alerts,
        },
        'recommendations': recommendations,
        'trackings': my_trackings,
        'trend_14d': trend,
        'role': role,
    })


# ---------- 我的基站 ----------
@bp.route('/user/stations')
@require_key()
def user_stations():
    """返回当前用户可见的基站列表（按数据范围过滤）"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    kw = (request.args.get('keyword') or '').strip()
    stype = request.args.get('station_type')
    scen = request.args.get('scenario')
    page, size, offset = _page()

    where = ['1=1']
    params = []
    if kw:
        where.append('s.name LIKE ?'); params.append(f'%{kw}%')
    if stype:
        where.append('s.station_type=?'); params.append(stype)
    if scen:
        where.append('s.scenario=?'); params.append(scen)

    # 权限过滤
    if role == 'admin':
        perm_wf = '1=1'; perm_params = []
    else:
        scoped = _get_user_scoped_stations(username)
        if scoped is None:
            perm_wf = '1=1'; perm_params = []
        elif not scoped:
            return _ok({'items': [], 'pagination': {'page': page, 'size': size, 'total': 0}})
        else:
            marks = ','.join('?' * len(scoped))
            perm_wf = f's.name IN ({marks})'; perm_params = list(scoped)

    all_wf = ' AND '.join([where[0], perm_wf]) if where[0] != '1=1' or perm_wf != '1=1' else '1=1'
    all_params = params + perm_params

    conn = get_db(ENERGY_DB)
    total = conn.execute(f'SELECT COUNT(*) c FROM stations s WHERE {all_wf}', all_params).fetchone()['c']
    rows = conn.execute(f"""SELECT s.id, s.name, s.station_type, s.scenario,
                COUNT(r.id) AS record_cnt,
                ROUND(COALESCE(SUM(r.electricity),0),1) AS total_kwh,
                ROUND(AVG(r.daily_energy),2) AS avg_daily,
                COALESCE(SUM(r.is_abnormal),0) AS abnormal_cnt
         FROM stations s LEFT JOIN energy_records r ON r.station_name=s.name
         WHERE {all_wf} GROUP BY s.id ORDER BY s.name LIMIT ? OFFSET ?""",
                        all_params + [size, offset]).fetchall()
    conn.close()
    return _ok({'items': [dict(r) for r in rows],
                'pagination': {'page': page, 'size': size, 'total': total}})


@bp.route('/user/stations/<int:sid>')
@require_key()
def user_station_detail(sid):
    """用户可见基站详情（含画像、异常、告警、趋势）"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']

    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM stations WHERE id=?', (sid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '基站不存在', 404)
    # 权限检查
    if role != 'admin':
        scoped = _get_user_scoped_stations(username)
        if scoped is not None and row['name'] not in scoped:
            conn.close()
            return _fail(403, '无权限查看该基站', 403)
    conn.close()

    try:
        from modules.analytics import station_profile
        days = request.args.get('days', default=30, type=int)
        data = station_profile(row['name'], days=days)
    except ValueError as e:
        return _fail(400, str(e), 400)
    return _ok(data)


# ---------- 我的能耗记录（只读） ----------
@bp.route('/user/records')
@require_key()
def user_records():
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    scope_wf, scope_params = _station_filter_for_user(username, role)

    from modules.records import build_where
    where, params = build_where(request.args)
    page, size, offset = _page()

    all_wf = f'({where}) AND {scope_wf}' if scope_wf != '1=1' else where
    all_params = params + scope_params

    conn = get_db(ENERGY_DB)
    total = conn.execute(f'''SELECT COUNT(*) c FROM energy_records r
        LEFT JOIN stations s ON s.name=r.station_name WHERE {all_wf}''', all_params).fetchone()['c']
    rows = [dict(r) for r in conn.execute(f'''SELECT r.*, s.station_type, s.scenario
        FROM energy_records r LEFT JOIN stations s ON s.name=r.station_name
        WHERE {all_wf} ORDER BY r.stat_date DESC, r.station_name
        LIMIT ? OFFSET ?''', all_params + [size, offset]).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total}})


# ---------- 我的告警 ----------
@bp.route('/user/alerts')
@require_key()
def user_alerts():
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    scope_wf_a, scope_params_a = _station_filter_for_user(username, role, alias='a')  # alerts 表别名 a

    cond, params = ['1=1'], []
    for k, col in (('status', 'a.status'), ('level', 'a.level'),
                   ('alert_type', 'a.alert_type'), ('scenario', 'a.scenario')):
        if request.args.get(k):
            cond.append(f'{col}=?'); params.append(request.args[k])
    if request.args.get('station'):
        cond.append('a.station_name LIKE ?'); params.append('%' + request.args['station'] + '%')

    # 用户权限 + 指派过滤
    if role == 'admin':
        perm_wf = '1=1'; perm_params = []
    else:
        perm_wf = f"({scope_wf_a} OR a.assignee=?)"
        perm_params = scope_params_a + [username]

    page, size, offset = _page()
    all_wf = ' AND '.join(cond + [perm_wf])
    all_params = params + perm_params

    conn = get_db(ENERGY_DB)
    total = conn.execute(f'SELECT COUNT(*) c FROM alerts a WHERE {all_wf}', all_params).fetchone()['c']
    rows = [dict(r) for r in conn.execute(f'''SELECT a.*, st.name AS strategy_name,
                t.measure_type AS tracking_measure FROM alerts a
            LEFT JOIN strategies st ON st.id=a.strategy_id
            LEFT JOIN trackings t ON t.id=a.tracking_id
            WHERE {all_wf} ORDER BY CASE a.level WHEN 'critical' THEN 0
                WHEN 'warning' THEN 1 ELSE 2 END, a.created_at DESC
            LIMIT ? OFFSET ?''', all_params + [size, offset]).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total}})


@bp.route('/user/alerts/stats')
@require_key()
def user_alerts_stats():
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    scope_wf_a, scope_params_a = _station_filter_for_user(username, role, alias='a')

    if role == 'admin':
        perm_wf = '1=1'; perm_params = []
    else:
        perm_wf = f"({scope_wf_a} OR a.assignee=?)"
        perm_params = scope_params_a + [username]

    conn = get_db(ENERGY_DB)
    total = conn.execute(f'SELECT COUNT(*) c FROM alerts a WHERE {perm_wf}', perm_params).fetchone()['c']
    status_rows = conn.execute(f'SELECT status, COUNT(*) c FROM alerts a WHERE {perm_wf} GROUP BY status', perm_params)
    status = {r['status']: r['c'] for r in status_rows}
    level_rows = conn.execute(f'SELECT level, COUNT(*) c FROM alerts a WHERE {perm_wf} GROUP BY level', perm_params)
    level = {r['level']: r['c'] for r in level_rows}
    # 指派给我的
    mine = conn.execute("SELECT COUNT(*) c FROM alerts WHERE assignee=? AND status IN ('pending','processing')",
                        (username,)).fetchone()['c']
    conn.close()
    return _ok({'total': total, 'status': status,
                'level': {k: level.get(k, 0) for k in ('critical', 'warning', 'info')},
                'my_pending': mine,
                'resolution_rate': round(status.get('resolved', 0) / total * 100, 1) if total else 0})


@bp.route('/user/alerts/<int:aid>', methods=['PATCH'])
@require_key()
def user_alert_update(aid):
    """用户端可以：领取告警(status→processing + assignee)、更新备注、标记已处理/忽略"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']

    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM alerts WHERE id=?', (aid,)).fetchone()
    if not row:
        conn.close()
        return _fail(404, '告警不存在', 404)
    # 权限检查
    if role != 'admin':
        scoped = _get_user_scoped_stations(username)
        in_scope = (scoped is None) or (row['station_name'] in scoped)
        is_assignee = (row['assignee'] == username)
        if not in_scope and not is_assignee:
            conn.close()
            return _fail(403, '无权限操作该告警', 403)

    d = request.get_json(silent=True) or {}
    updates, params = [], []
    status_new = None
    cur_assignee = row['assignee'] if row['assignee'] else ''

    # 领取告警（未指派 → 我来领；已指派给我 → 幂等；指派给他人 → 失败）
    if d.get('action') == 'claim':
        if cur_assignee and cur_assignee != username:
            return _fail(400, f'该告警已被 {cur_assignee} 领取，无法再认领', 400)
        if not cur_assignee:
            updates.append('assignee=?'); params.append(username)
            updates.append("status='processing'"); status_new = 'processing'
    elif d.get('status') in ('processing', 'resolved', 'ignored'):
        updates.append('status=?'); params.append(d['status'])
        status_new = d['status']
    if d.get('note'):
        updates.append('detail=?')
        params.append((row['detail'] or '') + '\n\n[' + now_str() + '] ' + str(d['note']))

    if not updates:
        conn.close()
        return _fail(400, '未提供任何变更', 400)

    updates.append('updated_at=?'); params.append(now_str()); params.append(aid)
    conn.execute(f'UPDATE alerts SET {",".join(updates)} WHERE id=?', params)
    conn.commit()
    conn.close()
    if status_new:
        log_op(username, role, '开放API', '用户处理告警', f'#{aid}→{status_new}')
    return _ok({'id': aid})


# ---------- 我的改造跟踪（只读） ----------
@bp.route('/user/trackings')
@require_key()
def user_trackings():
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    scope_wf_t, scope_params_t = _station_filter_for_user(username, role, alias='t')

    page, size, offset = _page()
    conn = get_db(ENERGY_DB)
    total = conn.execute(f'SELECT COUNT(*) c FROM trackings t WHERE {scope_wf_t}', scope_params_t).fetchone()['c']
    rows = [dict(r) for r in conn.execute(
        f'SELECT * FROM trackings t WHERE {scope_wf_t} ORDER BY t.implement_date DESC LIMIT ? OFFSET ?',
        scope_params_t + [size, offset]).fetchall()]
    conn.close()
    return _ok({'items': rows, 'pagination': {'page': page, 'size': size, 'total': total},
                'track_days': get_config_int('track_days', 30)})


# ---------- 我的节能策略推荐 ----------
@bp.route('/user/recommendations')
@require_key()
def user_recommendations():
    """批量为当前用户可见基站（尤其是异常站）生成节能策略推荐"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']

    conn = get_db(ENERGY_DB)
    if role == 'admin':
        names = [r['name'] for r in conn.execute('SELECT name FROM stations ORDER BY name')]
    else:
        scoped = _get_user_scoped_stations(username)
        if scoped is None:
            names = [r['name'] for r in conn.execute('SELECT name FROM stations ORDER BY name')]
        else:
            names = list(scoped)
    conn.close()

    scope = request.args.get('scope', 'abnormal')
    if scope == 'abnormal':
        from modules.anomaly import get_abnormal_stations
        abnormal_names = {a['station_name'] for a in get_abnormal_stations()}
        names = [n for n in names if n in abnormal_names]

    from modules.strategy import recommend_for
    results, no_match = [], 0
    for n in names:
        r = recommend_for(n)
        if r is None:
            continue
        if r.get('strategy'):
            results.append(r)
        else:
            no_match += 1
    return _ok({'scope': scope, 'total': len(names), 'matched': len(results),
                'no_match': no_match, 'items': results})


# ---------- 我的统计分析（带范围过滤） ----------
@bp.route('/user/stats')
@require_key()
def user_stats():
    """按用户可见范围计算的 KPI 概览（与 /stats/summary 结构相同但带权限过滤）"""
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    scope_wf, scope_params = _station_filter_for_user(username, role)

    days = request.args.get('days', default=30, type=int)
    conn = get_db(ENERGY_DB)

    start = None
    max_date_row = conn.execute('SELECT MAX(stat_date) AS d FROM energy_records').fetchone()
    if max_date_row and max_date_row['d']:
        start = (datetime.strptime(max_date_row['d'], '%Y-%m-%d') - timedelta(days=days - 1)).strftime('%Y-%m-%d')

    wf = f'({scope_wf})'
    params = list(scope_params)
    if start:
        wf += ' AND r.stat_date>=?'
        params.append(start)

    agg = conn.execute(f'''SELECT COUNT(*) AS records,
                                  COUNT(DISTINCT r.station_name) AS active_stations,
                                  COALESCE(SUM(r.electricity),0) AS total_kwh,
                                  ROUND(AVG(r.efficiency),4) AS avg_efficiency,
                                  COALESCE(SUM(r.is_abnormal),0) AS abnormal_records,
                                  MIN(r.stat_date) AS date_from, MAX(r.stat_date) AS date_to
                           FROM energy_records r WHERE {wf}''', params).fetchone()

    station_cnt = conn.execute(f'SELECT COUNT(DISTINCT r.station_name) c FROM energy_records r WHERE {scope_wf}',
                               scope_params).fetchone()['c']

    price = get_config_float('price', 0.8)
    carbon_factor = get_config_float('carbon_factor', 0.5703)
    conn.close()

    total = agg['records'] or 0
    return _ok({
        'window_days': days,
        'stations_in_scope': station_cnt,
        'records': total,
        'active_stations': agg['active_stations'] or 0,
        'total_kwh': round(agg['total_kwh'] or 0, 1),
        'avg_efficiency': agg['avg_efficiency'],
        'abnormal_records': agg['abnormal_records'] or 0,
        'abnormal_ratio': round((agg['abnormal_records'] or 0) / total * 100, 2) if total else 0,
        'total_cost': round((agg['total_kwh'] or 0) * price, 2),
        'total_carbon': round((agg['total_kwh'] or 0) * carbon_factor, 1),
        'date_from': agg['date_from'],
        'date_to': agg['date_to'],
        'is_admin': role == 'admin',
    })


# ---------- 我的能耗预测（带范围过滤） ----------
@bp.route('/user/forecast')
@require_key()
def user_forecast():
    ident = g.api_identity
    username = ident['owner']
    role = ident['role']
    station = (request.args.get('station') or '').strip()

    # 如果指定了 station，先检查权限
    if station and role != 'admin':
        scoped = _get_user_scoped_stations(username)
        if scoped is not None and station not in scoped:
            return _fail(403, '无权限查看该基站数据', 403)

    try:
        from modules.analytics import forecast_energy
        horizon = request.args.get('horizon', default=7, type=int)
        history = request.args.get('history_days', default=60, type=int)
        if station:
            return _ok(forecast_energy(station=station, horizon=horizon, history_days=history))
        # 不指定 station 时，需要先取可见基站列表，然后聚合预测
        scope_wf, scope_params = _station_filter_for_user(username, role)
        conn = get_db(ENERGY_DB)
        rows = conn.execute(f'''SELECT stat_date, SUM(daily_energy) AS v
                                FROM energy_records r WHERE {scope_wf}
                                GROUP BY stat_date ORDER BY stat_date''', scope_params).fetchall()
        conn.close()
        # 写临时表或直接用 pandas
        import pandas as pd
        df = pd.DataFrame([dict(r) for r in rows])
        if df.empty or len(df) < 10:
            return _fail(400, '可见范围内历史数据不足10天，无法预测', 400)
        import numpy as np
        df = df.tail(history).reset_index(drop=True)
        df['v'] = df['v'].astype(float)
        x = np.arange(len(df))
        y = df['v'].values
        coef = np.polyfit(x, y, 1)
        trend = np.polyval(coef, x)
        resid = y - trend
        std = float(resid.std(ddof=1)) if len(resid) > 2 else 0.0
        mape = round(float(np.nanmean(np.abs(resid / np.where(y == 0, np.nan, y))) * 100), 2)
        last_date = datetime.strptime(df['stat_date'].iloc[-1], '%Y-%m-%d')
        future_x = np.arange(len(df), len(df) + horizon)
        future_dates = [(last_date + timedelta(days=i + 1)).strftime('%Y-%m-%d') for i in range(horizon)]
        fut_trend = np.polyval(coef, future_x)
        fut = [max(0.0, float(fut_trend[i])) for i in range(horizon)]
        return _ok({
            'scope': '我的可见范围汇总' if role != 'admin' else '全系统',
            'method': '线性回归趋势预测',
            'sample_days': len(df),
            'mape_pct': mape,
            'history': [{'date': df['stat_date'].iloc[i], 'value': round(float(y[i]), 2)} for i in range(len(df))],
            'forecast': [{'date': future_dates[i], 'value': round(fut[i], 2),
                          'lower': round(max(0.0, fut[i] - 1.96 * std), 2),
                          'upper': round(fut[i] + 1.96 * std, 2)} for i in range(horizon)],
        })
    except ValueError as e:
        return _fail(400, str(e), 400)


# ---------- 管理员：基站授权管理 ----------
@bp.route('/admin/user-scopes')
@require_key(admin=True)
def admin_user_scopes():
    """查看所有用户的数据范围"""
    from database import ADMIN_DB, get_db as get_user_db
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT us.username, us.station_name, us.granted_by, us.created_at
                            FROM user_stations us ORDER BY us.username, us.created_at DESC''').fetchall()
    conn.close()
    # 汇总
    summary = {}
    for r in rows:
        u = r['username']
        summary.setdefault(u, []).append(dict(r))
    # 所有用户（admin.db + su_admin.db）
    conn_u = get_user_db(ADMIN_DB)
    users = [r['username'] for r in conn_u.execute('SELECT username FROM users ORDER BY username').fetchall()]
    conn_u.close()
    return _ok({
        'users': users,
        'assignments': summary,
        'all_stations': [dict(r) for r in get_db(ENERGY_DB).execute(
            'SELECT id, name, station_type, scenario FROM stations ORDER BY name').fetchall()],
    })


@bp.route('/admin/user-scopes', methods=['POST'])
@require_key(admin=True)
def admin_user_scopes_update():
    """批量分配基站给用户：{username: 'xxx', stations: ['A站','B站']}"""
    d = request.get_json(silent=True) or {}
    username = (d.get('username') or '').strip()
    stations = d.get('stations') or []
    mode = d.get('mode', 'replace')  # replace=全量替换 / add=追加 / remove=移除
    if not username:
        return _fail(400, 'username 不能为空', 400)
    if not isinstance(stations, list):
        return _fail(400, 'stations 必须为数组', 400)

    conn = get_db(ENERGY_DB)
    # 验证基站存在
    valid_stations = [r['name'] for r in conn.execute('SELECT name FROM stations').fetchall()]
    invalid = [s for s in stations if s not in valid_stations]
    if invalid:
        conn.close()
        return _fail(400, f'以下基站不存在：{"、".join(invalid[:5])}', 400)

    if mode == 'replace':
        conn.execute('DELETE FROM user_stations WHERE username=?', (username,))
    elif mode == 'remove':
        for s in stations:
            conn.execute('DELETE FROM user_stations WHERE username=? AND station_name=?',
                         (username, s))
        conn.commit()
        conn.close()
        log_op(g.api_identity['owner'], 'admin', '开放API', '移除用户基站授权',
               f'{username} 移除 {len(stations)} 个基站')
        return _ok({'removed': len(stations)})

    # add 或 replace 下都执行 INSERT OR IGNORE
    now = now_str()
    for s in stations:
        conn.execute('INSERT OR IGNORE INTO user_stations(username,station_name,granted_by,created_at) '
                     'VALUES(?,?,?,?)', (username, s, g.api_identity['owner'], now))
    conn.commit()
    new_count = conn.execute('SELECT COUNT(*) c FROM user_stations WHERE username=?', (username,)).fetchone()['c']
    conn.close()

    # 同步创建 user_preferences
    conn = get_db(ENERGY_DB)
    conn.execute('INSERT OR IGNORE INTO user_preferences(username,updated_at) VALUES(?,?)',
                 (username, now))
    conn.commit()
    conn.close()

    log_op(g.api_identity['owner'], 'admin', '开放API', '分配用户基站授权',
           f'{username} 共 {new_count} 个基站')
    return _ok({'username': username, 'mode': mode, 'granted': len(stations),
                'total_scope': new_count})


# ==================== 文档页 ====================
@docs_bp.route('/api/docs')
@login_required
def docs_page():
    return render_template('api.html', version=API_VERSION,
                           endpoints=ENDPOINTS,
                           rate_limit=get_config_int('api_rate_limit', 120),
                           role=session.get('role'), active='api')
