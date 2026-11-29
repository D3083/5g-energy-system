# -*- coding: utf-8 -*-
"""API 小助手 —— 普通用户登录后的自助工作台

职责边界（与后台管理区分）：
  · 只能看到并使用 min_role=user 的接口
  · 只能管理属于自己的密钥（最多 2 个活跃），权限固定为 user、有效期≤90天
  · 只能查看自己的调用记录
"""
import hashlib
import secrets
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_db, log_op, now_str
from modules.api_registry import list_endpoints, modules
from modules.auth import login_required

bp = Blueprint('api_assistant', __name__, url_prefix='/assistant')

MAX_SELF_KEYS = 2
MAX_EXPIRES_DAYS = 90


def _who():
    return session.get('username', ''), session.get('role', 'user')


def _hash(raw):
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _my_keys(owner):
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT id,name,prefix,role,status,created_at,last_used,expires_at,
                          source FROM api_tokens WHERE owner=? ORDER BY id DESC''',
                        (owner,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _active_count(owner):
    conn = get_db(ENERGY_DB)
    c = conn.execute("SELECT COUNT(*) c FROM api_tokens WHERE owner=? AND status='active'",
                     (owner,)).fetchone()['c']
    conn.close()
    return c


@bp.route('/')
@login_required
def page():
    owner, role = _who()
    return render_template('api_assistant.html', active='api_assistant',
                           role=role, owner=owner,
                           max_keys=MAX_SELF_KEYS, max_days=MAX_EXPIRES_DAYS,
                           endpoint_count=len(list_endpoints(role='user')))


@bp.route('/catalog')
@login_required
def catalog():
    _owner, role = _who()
    items = list_endpoints(role='user')
    return jsonify({'ok': True, 'modules': modules(),
                    'items': [{'id': i['id'], 'method': i['method'], 'path': i['path'],
                               'module': i['module'], 'summary': i['summary']} for i in items]})


@bp.route('/keys')
@login_required
def keys_list():
    owner, _role = _who()
    return jsonify({'ok': True, 'data': _my_keys(owner),
                    'max': MAX_SELF_KEYS, 'active': _active_count(owner)})


@bp.route('/keys', methods=['POST'])
@login_required
def keys_create():
    owner, role = _who()
    if role != 'user':
        return jsonify({'ok': False, 'msg': '管理员请到「API 接口管理」中创建密钥'}), 403
    d = request.get_json(silent=True) or {}
    if (d.get('role') or 'user').lower() != 'user':
        return jsonify({'ok': False, 'msg': '普通用户只能创建 user 权限的密钥'}), 403
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'msg': '请填写密钥用途名称'}), 400
    if _active_count(owner) >= MAX_SELF_KEYS:
        return jsonify({'ok': False,
                        'msg': f'每人最多 {MAX_SELF_KEYS} 个活跃密钥，请先吊销不再使用的密钥'}), 400
    try:
        days = int(d.get('expires_days') or 30)
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': '有效期需为整数天数'}), 400
    days = max(1, min(days, MAX_EXPIRES_DAYS))
    expires_at = (datetime.now() + timedelta(days=days)).strftime('%Y-%m-%d')

    raw = 'sk-' + secrets.token_urlsafe(32)
    conn = get_db(ENERGY_DB)
    conn.execute('''INSERT INTO api_tokens(name,token_hash,prefix,owner,role,status,
                    created_at,expires_at,source,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                 (name, _hash(raw), raw[:12], owner, 'user', 'active',
                  now_str(), expires_at, 'self', owner))
    conn.commit()
    conn.close()
    log_op(owner, 'user', 'API助手', '自助创建密钥', f'{name}（{days}天）')
    return jsonify({'ok': True, 'msg': '创建成功，密钥明文仅显示一次',
                    'data': {'name': name, 'api_key': raw, 'expires_at': expires_at}})


@bp.route('/keys/<int:tid>', methods=['DELETE'])
@login_required
def keys_revoke(tid):
    owner, _role = _who()
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_tokens WHERE id=?', (tid,)).fetchone()
    if not row or row['owner'] != owner:
        conn.close()
        return jsonify({'ok': False, 'msg': '密钥不存在或不属于当前账号'}), 404
    conn.execute("UPDATE api_tokens SET status='revoked' WHERE id=?", (tid,))
    conn.commit()
    conn.close()
    log_op(owner, 'user', 'API助手', '吊销密钥', row['name'])
    return jsonify({'ok': True, 'msg': '已吊销'})


@bp.route('/history')
@login_required
def history():
    owner, _role = _who()
    conn = get_db(ENERGY_DB)
    rows = conn.execute('''SELECT method,path,status_code,cost_ms,created_at
                          FROM api_access_logs WHERE owner=? ORDER BY id DESC LIMIT 20''',
                        (owner,)).fetchall()
    conn.close()
    return jsonify({'ok': True, 'data': [dict(r) for r in rows]})
