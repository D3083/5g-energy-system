# -*- coding: utf-8 -*-
"""用户权限管理 — 管理员(su_admin.db) / 普通用户(admin.db)"""
from functools import wraps

from flask import (Blueprint, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from database import ADMIN_DB, SU_ADMIN_DB, get_db, log_op, now_str

bp = Blueprint('auth', __name__)


# ---------------- 装饰器 ----------------
def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if 'username' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'msg': '未登录'}), 401
            return redirect(url_for('auth.login'))
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if session.get('role') != 'admin':
            return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
        return f(*args, **kwargs)
    return wrapper


# ---------------- 密码强度校验 ----------------
def check_password_strength(pwd):
    """返回 (ok, msg)：至少8位，含大小写字母+数字"""
    if len(pwd) < 8:
        return False, '密码长度至少8位'
    import re
    if not re.search(r'[a-z]', pwd) or not re.search(r'[A-Z]', pwd) or not re.search(r'\d', pwd):
        return False, '密码需同时包含小写字母、大写字母和数字'
    return True, ''


# ---------------- 页面 ----------------
@bp.route('/')
def index():
    if 'username' in session:
        return redirect(url_for('dashboard.page'))
    return redirect(url_for('auth.login'))


@bp.route('/login', methods=['GET', 'POST'])
def login():
    msg = ''
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        # 先查管理员库，再查普通用户库
        conn = get_db(SU_ADMIN_DB)
        row = conn.execute('SELECT * FROM admins WHERE username=?', (username,)).fetchone()
        conn.close()
        if row and check_password_hash(row['password_hash'], password):
            # 管理员无停用字段
            session.update(username=username, role='admin')
            log_op(username, 'admin', '用户权限', '登录', '管理员登录成功')
            return redirect(url_for('dashboard.page'))
        conn = get_db(ADMIN_DB)
        row = conn.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        if row:
            # 检查账号是否被停用
            status = row['status'] if row['status'] else 'active'
            if status != 'active':
                conn.close()
                msg = '该账号已被停用，请联系管理员'
                return render_template('login.html', msg=msg)
        conn.close()
        if row and check_password_hash(row['password_hash'], password):
            session.update(username=username, role='user')
            # 更新最后登录时间
            conn = get_db(ADMIN_DB)
            conn.execute('UPDATE users SET last_login=? WHERE username=?',
                         (now_str(), username))
            conn.commit()
            conn.close()
            log_op(username, 'user', '用户权限', '登录', '普通用户登录成功')
            return redirect(url_for('dashboard.page'))
        msg = '用户名或密码错误'
    return render_template('login.html', msg=msg)


@bp.route('/register', methods=['GET', 'POST'])
def register():
    """普通用户自由注册"""
    msg = ''
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        password2 = request.form.get('password2', '')
        duty = request.form.get('duty', '').strip()
        if not username or not password:
            msg = '用户名与密码不能为空'
        elif password != password2:
            msg = '两次输入的密码不一致'
        else:
            strength_ok, strength_msg = check_password_strength(password)
            if not strength_ok:
                msg = strength_msg
            else:
                conn = get_db(ADMIN_DB)
                try:
                    conn.execute('INSERT INTO users(username,password_hash,duty,created_at) VALUES(?,?,?,?)',
                                 (username, generate_password_hash(password), duty, now_str()))
                    conn.commit()
                    log_op(username, 'user', '用户权限', '注册', f'注册普通用户，职务：{duty}')
                    return redirect(url_for('auth.login'))
                except Exception:
                    msg = '用户名已存在，请更换'
                finally:
                    conn.close()
    return render_template('register.html', msg=msg)


@bp.route('/logout')
def logout():
    log_op(session.get('username', ''), session.get('role', ''), '用户权限', '注销', '')
    session.clear()
    return redirect(url_for('auth.login'))


@bp.route('/password', methods=['POST'])
@login_required
def change_password():
    old = request.form.get('old_password', '')
    new = request.form.get('new_password', '')
    new2 = request.form.get('new_password2', '')
    if not new:
        return jsonify({'ok': False, 'msg': '新密码不能为空'})
    if new != new2:
        return jsonify({'ok': False, 'msg': '两次输入的新密码不一致'})
    strength_ok, strength_msg = check_password_strength(new)
    if not strength_ok:
        return jsonify({'ok': False, 'msg': strength_msg})
    db = SU_ADMIN_DB if session['role'] == 'admin' else ADMIN_DB
    table = 'admins' if session['role'] == 'admin' else 'users'
    conn = get_db(db)
    row = conn.execute(f'SELECT * FROM {table} WHERE username=?', (session['username'],)).fetchone()
    if not row or not check_password_hash(row['password_hash'], old):
        conn.close()
        return jsonify({'ok': False, 'msg': '原密码错误'})
    conn.execute(f'UPDATE {table} SET password_hash=? WHERE username=?',
                 (generate_password_hash(new), session['username']))
    conn.commit()
    conn.close()
    log_op(session['username'], session['role'], '用户权限', '修改密码', '本人修改')
    return jsonify({'ok': True, 'msg': '密码修改成功'})


# ---------------- 账号管理（仅管理员） ----------------
@bp.route('/users')
@login_required
@admin_required
def users_page():
    return render_template('users.html')


@bp.route('/api/users')
@login_required
@admin_required
def api_users():
    """查看用户列表，支持按用户名/身份搜索"""
    keyword = request.args.get('kw', '').strip()
    identity = request.args.get('identity', '').strip()
    conn = get_db(ADMIN_DB)
    where = []; params = []
    if keyword:
        where.append('username LIKE ?'); params.append(f'%{keyword}%')
    if identity in ('admin', 'user'):
        # 混合库过滤
        pass
    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''
    users = [dict(r) for r in conn.execute(
        f"SELECT id,username,duty,status,last_login,created_at,'user' AS identity FROM users {where_sql} ORDER BY id",
        params).fetchall()]
    conn.close()
    conn = get_db(SU_ADMIN_DB)
    admins = [dict(r) for r in conn.execute(
        "SELECT id,username,'' AS duty,'active' AS status,NULL AS last_login,created_at,'admin' AS identity FROM admins ORDER BY id").fetchall()]
    conn.close()
    all_data = users + admins
    if identity == 'admin':
        all_data = [u for u in all_data if u['identity'] == 'admin']
    elif identity == 'user':
        all_data = [u for u in all_data if u['identity'] == 'user']
    return jsonify({'ok': True, 'data': all_data,
                    'stats': {'total': len(all_data),
                              'active': sum(1 for u in all_data if u.get('status','active')=='active'),
                              'disabled': sum(1 for u in all_data if u.get('status')=='disabled'),
                              'admin_cnt': sum(1 for u in all_data if u['identity']=='admin')}})


@bp.route('/api/users/add', methods=['POST'])
@login_required
@admin_required
def api_user_add():
    d = request.get_json(force=True)
    username = (d.get('username') or '').strip()
    password = d.get('password') or ''
    password2 = d.get('password2') or ''
    duty = (d.get('duty') or '').strip()
    identity = d.get('identity', 'user')
    if not username or not password:
        return jsonify({'ok': False, 'msg': '用户名与密码不能为空'})
    if password != password2:
        return jsonify({'ok': False, 'msg': '两次输入的密码不一致'})
    strength_ok, strength_msg = check_password_strength(password)
    if not strength_ok:
        return jsonify({'ok': False, 'msg': strength_msg})
    db, table = (SU_ADMIN_DB, 'admins') if identity == 'admin' else (ADMIN_DB, 'users')
    conn = get_db(db)
    try:
        if table == 'users':
            conn.execute('INSERT INTO users(username,password_hash,duty,status,created_at) VALUES(?,?,?,?,?)',
                         (username, generate_password_hash(password), duty, 'active', now_str()))
        else:
            conn.execute('INSERT INTO admins(username,password_hash,created_at) VALUES(?,?,?)',
                         (username, generate_password_hash(password), now_str()))
        conn.commit()
        log_op(session['username'], 'admin', '用户权限', '新增账号',
               f'新增{"管理员" if identity == "admin" else "普通用户"}：{username}，职务：{duty}')
        return jsonify({'ok': True, 'msg': '添加成功'})
    except Exception:
        return jsonify({'ok': False, 'msg': '用户名已存在，请更换'})
    finally:
        conn.close()


@bp.route('/api/users/reset', methods=['POST'])
@login_required
@admin_required
def api_user_reset():
    d = request.get_json(force=True)
    username = d.get('username')
    identity = d.get('identity', 'user')
    new = d.get('password') or ''
    new2 = d.get('password2') or ''
    if not new:
        return jsonify({'ok': False, 'msg': '新密码不能为空'})
    if new != new2:
        return jsonify({'ok': False, 'msg': '两次输入的密码不一致'})
    strength_ok, strength_msg = check_password_strength(new)
    if not strength_ok:
        return jsonify({'ok': False, 'msg': strength_msg})
    db, table = (SU_ADMIN_DB, 'admins') if identity == 'admin' else (ADMIN_DB, 'users')
    conn = get_db(db)
    conn.execute(f'UPDATE {table} SET password_hash=? WHERE username=?',
                 (generate_password_hash(new), username))
    conn.commit()
    conn.close()
    log_op(session['username'], 'admin', '用户权限', '重置密码', f'重置{username}的密码')
    return jsonify({'ok': True, 'msg': '密码已重置'})


@bp.route('/api/users/toggle_status', methods=['POST'])
@login_required
@admin_required
def api_user_toggle_status():
    """启用/停用账号（仅普通用户可停用，内置管理员不可停用）"""
    d = request.get_json(force=True)
    username = d.get('username')
    identity = d.get('identity', 'user')
    if identity == 'admin':
        return jsonify({'ok': False, 'msg': '管理员账号不支持停用'})
    if username == session['username']:
        return jsonify({'ok': False, 'msg': '不能停用自己的账号'})
    conn = get_db(ADMIN_DB)
    row = conn.execute('SELECT status FROM users WHERE username=?', (username,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'ok': False, 'msg': '账号不存在'})
    new_status = 'disabled' if row['status'] == 'active' else 'active'
    conn.execute('UPDATE users SET status=? WHERE username=?', (new_status, username))
    conn.commit()
    conn.close()
    label = '停用' if new_status == 'disabled' else '启用'
    log_op(session['username'], 'admin', '用户权限', label + '账号', username)
    return jsonify({'ok': True, 'msg': f'已{label}账号 {username}', 'new_status': new_status})


@bp.route('/api/users/update', methods=['POST'])
@login_required
@admin_required
def api_user_update():
    """编辑普通用户的职务信息"""
    d = request.get_json(force=True)
    username = d.get('username')
    duty = (d.get('duty') or '').strip()
    if not username:
        return jsonify({'ok': False, 'msg': '缺少用户名'})
    conn = get_db(ADMIN_DB)
    conn.execute('UPDATE users SET duty=? WHERE username=?', (duty, username))
    conn.commit()
    conn.close()
    log_op(session['username'], 'admin', '用户权限', '编辑职务', f'{username}→{duty}')
    return jsonify({'ok': True, 'msg': '职务已更新'})


@bp.route('/api/users/delete', methods=['POST'])
@login_required
@admin_required
def api_user_delete():
    """支持批量删除：可传 ids 数组 或 单个 username"""
    d = request.get_json(force=True)
    ids = d.get('ids', [])
    username = d.get('username')
    identity = d.get('identity', 'user')

    if ids:
        # 批量删除
        if identity == 'admin':
            return jsonify({'ok': False, 'msg': '批量删除仅支持普通用户'})
        marks = ','.join('?' * len(ids))
        conn = get_db(ADMIN_DB)
        conn.execute(f'DELETE FROM users WHERE id IN ({marks}) AND username!=?', ids + [session['username']])
        conn.commit()
        conn.close()
        log_op(session['username'], 'admin', '用户权限', '批量删除账号', f'删除{len(ids)}个普通用户')
        return jsonify({'ok': True, 'msg': f'已删除{len(ids)}个账号'})

    if not username:
        return jsonify({'ok': False, 'msg': '缺少用户名'})
    if identity == 'admin' and username in ('su_1', 'su_2'):
        return jsonify({'ok': False, 'msg': '内置管理员不可删除'})
    if username == session['username']:
        return jsonify({'ok': False, 'msg': '不能删除自己的账号'})
    db, table = (SU_ADMIN_DB, 'admins') if identity == 'admin' else (ADMIN_DB, 'users')
    conn = get_db(db)
    conn.execute(f'DELETE FROM {table} WHERE username=?', (username,))
    conn.commit()
    conn.close()
    log_op(session['username'], 'admin', '用户权限', '删除账号', f'删除{username}')
    return jsonify({'ok': True, 'msg': '已删除'})
