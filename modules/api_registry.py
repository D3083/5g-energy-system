# -*- coding: utf-8 -*-
"""API 接口注册表 —— 接口目录的唯一来源，支持管理员在线启停与维护

- ENDPOINTS：代码侧接口清单（播种进 api_endpoints 表）
- normalize()：把 Flask 的 <int:rid> 与文档里的 {id} 统一成 {}，得到稳定键
- is_enabled()：请求级校验（带 10 秒缓存，避免每次调用都查库）
"""
import re
import threading
import time

from database import ENERGY_DB, get_db, now_str

API_PREFIX = '/api/v1'

# (方法, 展示路径, 业务分组, 说明)
ENDPOINTS = [
    ('GET', '/health', '系统', '健康检查：数据库连通性与数据规模'),
    ('GET', '/meta', '系统', '接口元信息：版本、模块清单、限流配置'),
    ('GET', '/openapi.json', '系统', 'OpenAPI 3.0 规范文档'),
    ('GET', '/tokens', '系统', '查询 API 密钥列表（管理员）'),
    ('POST', '/tokens', '系统', '创建 API 密钥（管理员，明文仅返回一次）'),
    ('DELETE', '/tokens/{id}', '系统', '吊销 API 密钥（管理员）'),
    ('POST', '/tokens/{id}/rotate', '系统', '轮换 API 密钥（管理员）'),
    ('GET', '/logs', '系统', '操作日志查询'),
    ('GET', '/access-logs', '系统', 'API 调用日志（管理员）'),

    ('GET', '/stations', '数据管理', '基站列表（分页/关键字/站型/场景）'),
    ('POST', '/stations', '数据管理', '新建基站档案'),
    ('GET', '/stations/{id}', '数据管理', '基站详情'),
    ('PUT', '/stations/{id}', '数据管理', '更新基站站型/场景'),
    ('DELETE', '/stations/{id}', '数据管理', '删除基站（无能耗记录时）'),
    ('GET', '/stations/{id}/profile', '分析', '单站 360 画像（能耗结构/异常/告警/推荐）'),

    ('GET', '/records', '数据管理', '能耗记录列表（分页/多条件筛选）'),
    ('POST', '/records', '数据管理', '新增能耗记录'),
    ('GET', '/records/{id}', '数据管理', '能耗记录详情'),
    ('PUT', '/records/{id}', '数据管理', '修改能耗记录'),
    ('DELETE', '/records/{id}', '数据管理', '删除能耗记录'),
    ('POST', '/records/{id}/review', '数据管理', '复核记录并关闭关联告警'),
    ('POST', '/import/records', '数据管理', 'JSON 批量入库（≤10000条）'),
    ('POST', '/import/file', '数据管理', 'Excel/CSV 文件校验与入库'),

    ('GET', '/stats/summary', '分析', '系统 KPI 概览（能耗/电费/碳排/异常/告警/节能）'),
    ('GET', '/stats/distribution', '分析', '能耗分布统计'),
    ('GET', '/stats/trend', '分析', '能耗趋势统计'),
    ('GET', '/stats/benchmark', '分析', '站型/场景能效对标'),
    ('GET', '/dashboard/overview', '分析', '看板聚合数据（KPI+TOP站点+设备占比）'),
    ('GET', '/profile', '分析', '能耗特征画像基线'),
    ('GET', '/forecast', '分析', '能耗趋势预测（线性趋势+周内季节性）'),

    ('GET', '/anomalies', '异常识别', '规则阈值异常站点清单'),
    ('POST', '/anomalies/detect', '异常识别', '统计异常检测（Z-Score / IQR / MAD 稳健算法）'),
    ('POST', '/anomalies/rerun', '异常识别', '更新阈值并全量重标+生成告警'),
    ('GET', '/anomalies/ranking', '异常识别', '能效排名'),

    ('GET', '/strategies', '节能策略', '策略库列表'),
    ('POST', '/strategies', '节能策略', '新增策略（管理员）'),
    ('PUT', '/strategies/{id}', '节能策略', '编辑策略（管理员）'),
    ('DELETE', '/strategies/{id}', '节能策略', '删除策略（管理员）'),
    ('GET', '/strategies/recommend', '节能策略', '单站节能策略推荐'),
    ('GET', '/strategies/recommend-all', '节能策略', '批量推荐（默认覆盖异常站点）'),

    ('GET', '/trackings', '成效跟踪', '改造跟踪记录列表'),
    ('POST', '/trackings', '成效跟踪', '新增改造跟踪'),
    ('POST', '/trackings/refresh', '成效跟踪', '重算全部跟踪成效'),
    ('DELETE', '/trackings/{id}', '成效跟踪', '删除跟踪记录'),

    ('GET', '/cost/analysis', '成本核算', '成本收益分析（NPV/ROI/回收期）'),
    ('PUT', '/cost/config', '成本核算', '更新成本核算参数'),

    ('GET', '/alerts', '告警中心', '告警列表（状态/级别/类型/基站筛选）'),
    ('GET', '/alerts/stats', '告警中心', '告警统计与解决率'),
    ('POST', '/alerts/generate', '告警中心', '为异常记录批量生成告警'),
    ('PATCH', '/alerts/{id}', '告警中心', '更新告警状态/指派/备注'),
    ('POST', '/alerts/batch', '告警中心', '批量指派/解决/忽略'),

    ('GET', '/timeline/events', '运维时间线', '聚合告警/策略/改造/复核事件'),
    ('GET', '/timeline/flow', '运维时间线', '运维流程漏斗统计'),

    ('GET', '/reports', '报表', '报表类型清单'),
    ('GET', '/reports/export', '报表', '导出 Excel/PDF 报表'),

    # ---- 用户端：认证 ----
    ('POST', '/auth/register', '用户认证', '公开注册普通用户（无鉴权）'),
    ('POST', '/auth/login', '用户认证', '公开登录，建立会话（无鉴权）'),
    ('POST', '/auth/logout', '用户认证', '清除当前会话（无鉴权）'),
    ('GET', '/auth/me', '用户认证', '返回当前登录身份的完整信息与数据范围'),
    ('PUT', '/auth/password', '用户认证', '修改当前账号密码'),
    ('PUT', '/auth/preferences', '用户认证', '更新个人偏好设置'),

    # ---- 用户端：业务 ----
    ('GET', '/user/workspace', '用户端', '用户工作台概览（KPI+待办+告警+推荐+趋势）'),
    ('GET', '/user/stations', '用户端', '当前用户可见的基站列表（按权限过滤）'),
    ('GET', '/user/stations/{id}', '用户端', '用户可见基站详情与360画像'),
    ('GET', '/user/records', '用户端', '用户可见能耗记录（只读、权限过滤）'),
    ('GET', '/user/alerts', '用户端', '用户可见告警（范围+指派双过滤）'),
    ('GET', '/user/alerts/stats', '用户端', '用户侧告警统计与待我处理数'),
    ('PATCH', '/user/alerts/{id}', '用户端', '领取/处理/关闭/忽略告警（加备注）'),
    ('GET', '/user/trackings', '用户端', '用户可见的改造跟踪记录（只读）'),
    ('GET', '/user/recommendations', '用户端', '批量节能策略推荐（按异常站/全部）'),
    ('GET', '/user/stats', '用户端', '按数据范围计算的KPI概览'),
    ('GET', '/user/forecast', '用户端', '用户可见范围的能耗预测'),

    # ---- 管理员：用户授权 ----
    ('GET', '/admin/user-scopes', '管理员', '查看所有用户的基站授权范围（管理员）'),
    ('POST', '/admin/user-scopes', '管理员', '分配/追加/移除用户的基站授权（管理员）'),
]

# 需要管理员角色的接口（播种 min_role 用）
ADMIN_ONLY = {
    ('GET', '/tokens'), ('POST', '/tokens'),
    ('DELETE', '/tokens/{id}'), ('POST', '/tokens/{id}/rotate'),
    ('GET', '/access-logs'),
    ('POST', '/strategies'), ('PUT', '/strategies/{id}'), ('DELETE', '/strategies/{id}'),
    ('GET', '/admin/user-scopes'), ('POST', '/admin/user-scopes'),
}

# 豁免接口：不受“接口停用”影响，保证监控探针与文档可用
EXEMPT = {('GET', '/health'), ('GET', '/openapi.json')}

_CACHE = {'map': None, 'ts': 0.0}
_LOCK = threading.Lock()
_TTL = 10.0


def normalize(method, path):
    """统一 Flask 规则与文档模板 → 'GET /api/v1/records/{}'"""
    p = path or ''
    if p and not p.startswith(API_PREFIX):
        p = API_PREFIX + p
    p = re.sub(r'<[^>]+>', '{}', p)
    p = re.sub(r'\{[^}]*\}', '{}', p)
    return f'{(method or "GET").upper()} {p}'


def sync_endpoints():
    """把代码侧清单播种到库里：新增补齐，已有条目保留管理员改动"""
    conn = get_db(ENERGY_DB)
    existing = {r['rule_key'] for r in conn.execute('SELECT rule_key FROM api_endpoints')}
    for no, (method, path, module, summary) in enumerate(ENDPOINTS):
        key = normalize(method, path)
        if key in existing:
            continue
        conn.execute('''INSERT INTO api_endpoints(rule_key,method,path,module,summary,
                        min_role,enabled,sort_no,updated_at) VALUES(?,?,?,?,?,?,?,?,?)''',
                     (key, method, path, module, summary,
                      'admin' if (method, path) in ADMIN_ONLY else 'user', 1, no, now_str()))
    conn.commit()
    conn.close()
    invalidate()


def invalidate():
    with _LOCK:
        _CACHE['map'] = None
        _CACHE['ts'] = 0.0


def _load():
    now = time.time()
    with _LOCK:
        if _CACHE['map'] is not None and now - _CACHE['ts'] < _TTL:
            return _CACHE['map']
        conn = get_db(ENERGY_DB)
        rows = conn.execute('SELECT rule_key, enabled, min_role FROM api_endpoints').fetchall()
        conn.close()
        m = {r['rule_key']: {'enabled': int(r['enabled']), 'min_role': r['min_role']} for r in rows}
        _CACHE['map'], _CACHE['ts'] = m, now
        return m


def check(method, flask_rule):
    """返回 (ok, reason)：接口是否允许本次调用"""
    key = normalize(method, flask_rule)
    item = _load().get(key)
    if item is None:            # 未登记接口默认放行，避免新增接口被误拦
        return True, ''
    if not item['enabled']:
        return False, '该接口已被管理员停用'
    return True, ''


def list_endpoints(role='user', include_disabled=False, module=''):
    conn = get_db(ENERGY_DB)
    sql = 'SELECT * FROM api_endpoints WHERE 1=1'
    args = []
    if module:
        sql += ' AND module=?'
        args.append(module)
    if not include_disabled:
        sql += ' AND enabled=1'
    if role != 'admin':
        sql += " AND min_role='user'"
    sql += ' ORDER BY sort_no, id'
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    conn.close()
    return rows


def modules():
    conn = get_db(ENERGY_DB)
    rows = [r['module'] for r in conn.execute(
        'SELECT module FROM api_endpoints GROUP BY module ORDER BY MIN(sort_no)').fetchall()]
    conn.close()
    return rows


def get_endpoint(eid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_endpoints WHERE id=?', (eid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def toggle(eid):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT enabled FROM api_endpoints WHERE id=?', (eid,)).fetchone()
    if not row:
        conn.close()
        return None
    new = 0 if int(row['enabled']) else 1
    conn.execute('UPDATE api_endpoints SET enabled=?,updated_at=? WHERE id=?',
                 (new, now_str(), eid))
    conn.commit()
    conn.close()
    invalidate()
    return new


def update_endpoint(eid, module=None, summary=None, min_role=None):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM api_endpoints WHERE id=?', (eid,)).fetchone()
    if not row:
        conn.close()
        return False
    conn.execute('UPDATE api_endpoints SET module=?,summary=?,min_role=?,updated_at=? WHERE id=?',
                 (module if module is not None else row['module'],
                  summary if summary is not None else row['summary'],
                  min_role if min_role in ('user', 'admin') else row['min_role'],
                  now_str(), eid))
    conn.commit()
    conn.close()
    invalidate()
    return True


def reset_all():
    """把启停状态与说明恢复成代码基线（保留 id）"""
    conn = get_db(ENERGY_DB)
    for method, path, module, summary in ENDPOINTS:
        conn.execute('''UPDATE api_endpoints SET module=?,summary=?,min_role=?,enabled=1,
                        updated_at=? WHERE rule_key=?''',
                     (module, summary,
                      'admin' if (method, path) in ADMIN_ONLY else 'user',
                      now_str(), normalize(method, path)))
    conn.commit()
    conn.close()
    invalidate()
