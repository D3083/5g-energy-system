# -*- coding: utf-8 -*-
"""API 接口管理（管理员后台）—— 接口注册表维护、限流配置、调用审计

与用户侧「API 小助手」职责分离：本模块只对 admin 开放，可启停接口、
调整分组与说明、设置最低角色、配置全局限流并查看全量审计数据。
"""
from datetime import datetime

from flask import Blueprint, jsonify, redirect, render_template, request, session

from database import ENERGY_DB, get_config_int, get_db, log_op, set_config, now_str
from modules.api_registry import (get_endpoint, list_endpoints, modules,
                                  reset_all, sync_endpoints, toggle,
                                  update_endpoint)
from modules.auth import login_required

bp = Blueprint('api_console', __name__, url_prefix='/admin/api')


def _require_admin():
    return session.get('role') != 'admin'


@bp.route('/')
@login_required
def page():
    if _require_admin():
        return redirect('/dashboard')
    return render_template('api_admin.html', active='api_admin',
                           rate_limit=get_config_int('api_rate_limit', 120),
                           endpoint_count=len(list_endpoints(role='admin', include_disabled=True)))


# ---------------- 接口注册表 ----------------
@bp.route('/endpoints')
@login_required
def endpoints():
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    items = list_endpoints(role='admin', include_disabled=True)
    return jsonify({'ok': True, 'modules': modules(), 'items': items})


@bp.route('/endpoints/<int:eid>/toggle', methods=['POST'])
@login_required
def endpoint_toggle(eid):
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    item = get_endpoint(eid)
    if not item:
        return jsonify({'ok': False, 'msg': '接口不存在'}), 404
    new_state = toggle(eid)
    log_op(session['username'], 'admin', '接口管理', '启停接口',
           f'{item["method"]} {item["path"]} → {"启用" if new_state else "停用"}')
    return jsonify({'ok': True, 'enabled': new_state})


@bp.route('/endpoints/<int:eid>', methods=['POST'])
@login_required
def endpoint_update(eid):
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    item = get_endpoint(eid)
    if not item:
        return jsonify({'ok': False, 'msg': '接口不存在'}), 404
    d = request.get_json(silent=True) or {}
    module = (d.get('module') or '').strip() or None
    summary = d.get('summary')
    min_role = d.get('min_role')
    if min_role not in (None, '', 'user', 'admin'):
        return jsonify({'ok': False, 'msg': 'min_role 仅支持 user / admin'}), 400
    update_endpoint(eid, module=module, summary=summary, min_role=min_role or None)
    log_op(session['username'], 'admin', '接口管理', '编辑接口',
           f'{item["method"]} {item["path"]}')
    return jsonify({'ok': True, 'data': get_endpoint(eid)})


@bp.route('/endpoints/reset', methods=['POST'])
@login_required
def endpoint_reset():
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    sync_endpoints()
    reset_all()
    log_op(session['username'], 'admin', '接口管理', '恢复基线', '全部接口启用')
    return jsonify({'ok': True, 'msg': '已恢复代码基线（全部启用）'})


# ---------------- 限流配置 ----------------
@bp.route('/rate-limit', methods=['POST'])
@login_required
def rate_limit():
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    d = request.get_json(silent=True) or {}
    try:
        limit = int(d.get('limit'))
        if limit < 0 or limit > 10000:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': '限流需为 0~10000 的整数（0=不限）'}), 400
    set_config('api_rate_limit', str(limit))
    log_op(session['username'], 'admin', '接口管理', '设置限流', f'{limit} 次/分钟')
    return jsonify({'ok': True, 'limit': limit})


# ---------------- 调用审计 ----------------
@bp.route('/summary')
@login_required
def summary():
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    today = datetime.now().strftime('%Y-%m-%d')
    conn = get_db(ENERGY_DB)
    total = conn.execute('SELECT COUNT(*) c FROM api_access_logs').fetchone()['c']
    today_cnt = conn.execute('SELECT COUNT(*) c FROM api_access_logs WHERE created_at LIKE ?',
                             (today + '%',)).fetchone()['c']
    errors = conn.execute('SELECT COUNT(*) c FROM api_access_logs WHERE status_code>=400').fetchone()['c']
    avg_ms = conn.execute('SELECT AVG(cost_ms) a FROM api_access_logs').fetchone()['a']
    top = [dict(r) for r in conn.execute('''SELECT method,path,COUNT(*) cnt,
                ROUND(AVG(cost_ms),1) avg_ms FROM api_access_logs
                GROUP BY method,path ORDER BY cnt DESC LIMIT 8''').fetchall()]
    by_owner = [dict(r) for r in conn.execute('''SELECT owner,COUNT(*) cnt FROM api_access_logs
                GROUP BY owner ORDER BY cnt DESC LIMIT 8''').fetchall()]
    recent = [dict(r) for r in conn.execute('''SELECT token_name,owner,method,path,status_code,
                cost_ms,created_at FROM api_access_logs ORDER BY id DESC LIMIT 15''').fetchall()]
    keys = [dict(r) for r in conn.execute('''SELECT id,name,prefix,owner,role,status,
                source,created_at,last_used,expires_at FROM api_tokens
                ORDER BY id DESC LIMIT 50''').fetchall()]
    conn.close()
    return jsonify({'ok': True,
                    'stats': {'total': total, 'today': today_cnt,
                              'error_rate': round(errors * 100.0 / total, 1) if total else 0,
                              'avg_ms': round(avg_ms or 0, 1)},
                    'top': top, 'by_owner': by_owner,
                    'recent': recent, 'keys': keys})


@bp.route('/keys/<int:tid>', methods=['DELETE'])
@login_required
def key_revoke(tid):
    """管理员可吊销任何密钥（含用户自助创建的）"""
    if _require_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_tokens WHERE id=?', (tid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'msg': '密钥不存在'}), 404
    conn.execute("UPDATE api_tokens SET status='revoked' WHERE id=?", (tid,))
    conn.commit()
    conn.close()
    log_op(session['username'], 'admin', '接口管理', '吊销密钥',
           f'{row["name"]}（归属 {row["owner"]}）')
    return jsonify({'ok': True, 'msg': '已吊销', 'at': now_str()})
