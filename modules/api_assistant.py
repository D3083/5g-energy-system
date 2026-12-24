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
from modules.ai_provider import SYSTEM_PROMPT, chat_completion, is_active
from modules.api_registry import list_endpoints, modules
from modules.auth import login_required

bp = Blueprint('api_assistant', __name__, url_prefix='/assistant')

MAX_SELF_KEYS = 2
MAX_EXPIRES_DAYS = 90

# 全局业务浮窗使用的固定指南。这里只提供系统说明和白名单入口，
# 不执行用户输入的 SQL 或任意地址，也不把规则问答包装成外部大模型能力。
ASSISTANT_GUIDE = {
    'quick_questions': [
        '系统有哪些数据类型？',
        '能效比是什么？在哪里看？',
        '发现异常站点后怎么处理？',
        '怎么导入能耗数据？',
        '单GB成本是什么意思？',
        '如何跟踪节能效果？',
    ],
    'workflows': [
        {
            'title': '每日巡检与异常闭环',
            'steps': [
                {'title': '1. 看运行态势', 'detail': '先看能耗、异常站点和超时告警，确定今天优先处理的对象。',
                 'link': '/dashboard', 'link_text': '打开可视化看板'},
                {'title': '2. 复核异常', 'detail': '查看异常方向、偏离程度和归因，再回到原始记录确认数据是否可信。',
                 'link': '/anomaly', 'link_text': '进入异常识别'},
                {'title': '3. 处置告警', 'detail': '优先处理超时和重点保障区域告警，记录处理过程。',
                 'link': '/alerts', 'link_text': '进入告警中心'},
                {'title': '4. 确认节能策略', 'detail': '根据负荷、站型和场景核对推荐策略及预估收益，再进入实施流程。',
                 'link': '/strategy', 'link_text': '查看节能策略'},
                {'title': '5. 跟踪实施成效', 'detail': '措施实施后登记前后能耗，核对实际节电率、节电量和碳减排量。',
                 'link': '/tracking', 'link_text': '进入成效跟踪'},
            ],
        },
        {
            'title': '周期性数据维护与汇报',
            'steps': [
                {'title': '1. 导入并校验新数据', 'detail': '上传 Excel/CSV，先处理缺失、重复、格式和范围错误，再确认入库。',
                 'link': '/import', 'link_text': '进入数据入库'},
                {'title': '2. 更新画像与统计', 'detail': '按站型、设备、场景和月份核对基线、能耗分布及能效排名。',
                 'link': '/profile', 'link_text': '查看能耗画像'},
                {'title': '3. 核对运营成本', 'detail': '选择统计周期，检查电费、需量、力调、运维、租费和单位流量运营成本。',
                 'link': '/cost', 'link_text': '进入成本核算'},
                {'title': '4. 导出报表并追溯操作', 'detail': '导出能耗、异常、建议或碳减排报表，并在日志中追溯关键操作。',
                 'link': '/reports', 'link_text': '进入报表与日志'},
            ],
        },
    ],
    'requirements_note': '对照依据：仓库《模块要求-5G基站能耗》。性能和准确率指标必须通过样本实测，不能仅凭页面存在判定达标。',
    'requirements': [
        {'name': '模块1 · 用户权限管理', 'entry': '/dashboard', 'entry_text': '当前账号',
         'implemented': '管理员/普通用户登录、注册、密码修改和账号权限。',
         'acceptance': '分别用两类账号登录，核对菜单、账号管理和越权访问。'},
        {'name': '模块2 · 数据入库', 'entry': '/import', 'entry_text': '数据入库',
         'implemented': 'Excel/CSV 校验、错误行提示、预览确认和入库。',
         'acceptance': '用含缺失/重复/错误值及10000条样本验证提示和处理耗时。'},
        {'name': '模块3 · 能耗数据管理', 'entry': '/records', 'entry_text': '能耗数据管理',
         'implemented': '组合查询、分页、新增修改删除、批量维护和异常筛选。',
         'acceptance': '核对修改后派生指标、异常复核和批量操作结果。'},
        {'name': '模块4 · 特征画像与基线', 'entry': '/profile', 'entry_text': '能耗特征画像',
         'implemented': '按站型、设备和场景统计基线、能耗特征与画像表。',
         'acceptance': '抽查分组统计量，并核对基线重算前后结果。'},
        {'name': '模块5 · 异常识别与能效评估', 'entry': '/anomaly', 'entry_text': '异常识别评估',
         'implemented': '阈值配置、异常清单、偏离分析和能效排名。',
         'acceptance': '用已知样本核对准确率，并记录全量识别耗时。'},
        {'name': '模块6 · 节能策略推荐', 'entry': '/strategy', 'entry_text': '节能策略推荐',
         'implemented': '按负荷和场景推荐策略，估算节电率、节电量和收益。',
         'acceptance': '核对高耗站点覆盖率，并用实施后数据验证估算偏差。'},
        {'name': '模块7 · 成效跟踪与碳核算', 'entry': '/tracking', 'entry_text': '成效跟踪核算',
         'implemented': '实施前后对比、实际节电率、节电量和碳减排核算。',
         'acceptance': '抽查N天窗口、实际/预估节电率及碳因子公式。'},
        {'name': '模块8 · 统计分析', 'entry': '/statistics', 'entry_text': '能耗统计分析',
         'implemented': '多维筛选、分布统计、趋势分析和横向对标。',
         'acceptance': '用同一筛选条件对比明细汇总与统计结果。'},
        {'name': '模块9 · 可视化看板', 'entry': '/dashboard', 'entry_text': '可视化看板',
         'implemented': '趋势、排行、构成、场景能效和节能前后对比图。',
         'acceptance': '核对图表单位、筛选范围和源数据一致性。'},
        {'name': '模块10 · 报表与日志', 'entry': '/reports', 'entry_text': '报表与日志',
         'implemented': '业务报表导出和关键操作日志查询。',
         'acceptance': '检查文件内容、命名、下载路径及操作是否留痕。'},
        {'name': '模块11 · 开放 API', 'entry': '/api/docs', 'entry_text': '接口文档',
         'implemented': '版本化接口、密钥鉴权、限流、文档和调用审计。',
         'acceptance': '验证无密钥、越权、过期密钥、429及统一响应结构。'},
    ],
}

ASSISTANT_INTENTS = [
    {'keywords': ['数据类型', '哪些数据', '什么数据', '数据字典'],
     'title': '系统主要数据类型',
     'answer': '业务数据包括基站与站型/场景、能耗记录、话务量、日均能耗、能效比、异常与告警、节能策略、改造成效、成本和运维事件。能耗明细用于追溯，画像和统计用于分析，策略与跟踪用于形成节能闭环。',
     'link': '/records', 'link_text': '先查看能耗明细'},
    {'keywords': ['能效比', '单位话务', 'efficiency'],
     'title': '能效比的含义与入口',
     'answer': '能效比是用电量除以话务量，表示单位话务量对应的能耗；在相同站型和场景下，通常越低越好。可在能耗数据管理中查看单条记录，在画像、异常识别和统计分析中查看分组对比。',
     'link': '/profile', 'link_text': '查看能效画像'},
    {'keywords': ['用电量', '日均能耗', '能耗是什么'],
     'title': '用电量与日均能耗',
     'answer': '用电量单位为 kWh；日均能耗由统计周期用电量折算到每天。原始值和统计日期在能耗数据管理中查询，趋势和构成可在看板或统计分析中查看。',
     'link': '/statistics', 'link_text': '查看能耗统计'},
    {'keywords': ['异常', '标红', '复核'],
     'title': '异常站点的处理顺序',
     'answer': '先在异常识别中查看异常类型、偏离基线程度和归因，再打开能耗数据管理复核原始记录；数据确认后到告警中心处置，并根据负荷和场景生成节能策略。若属于数据问题，应先修正数据，不要直接下发节能措施。',
     'link': '/anomaly', 'link_text': '开始异常复核'},
    {'keywords': ['导入', '上传', 'excel', 'csv', '入库'],
     'title': '导入能耗数据',
     'answer': '进入数据入库，上传 Excel 或 CSV，先查看字段、日期、重复值和数值范围校验结果，修正错误行并确认预览后再入库。导入后应抽查记录数和自动计算的日均能耗、能效比。',
     'link': '/import', 'link_text': '进入数据入库'},
    {'keywords': ['策略', '节能建议', '关断', '休眠'],
     'title': '如何确认节能策略',
     'answer': '策略推荐会结合话务负荷、站型和场景匹配符号/载波关断、深度休眠或工程整治措施。先核对适用条件、业务影响和预估收益，再进入实施与跟踪，不要把预估值当作实际节电量。',
     'link': '/strategy', 'link_text': '查看策略推荐'},
    {'keywords': ['跟踪', '节电效果', '碳减排', '实施后'],
     'title': '跟踪节能成效',
     'answer': '在成效跟踪中登记措施和实施日期，选择实施前后统计窗口，系统对比平均能耗并计算实际节电率、节电量；碳减排量按节电量乘碳排放因子计算。',
     'link': '/tracking', 'link_text': '进入成效跟踪'},
    {'keywords': ['单gb', '成本', '电费', '运营成本'],
     'title': '运营成本和单位流量运营成本',
     'answer': '近30天运营成本=电费+需量电费+力调电费+运维+场地租费，单位为元；单位流量运营成本=该周期运营成本÷统计期流量，单位为元/GB。社会成本是基于停电、投诉和碳价等假设的研究估算，不属于企业现金支出，也不混入看板运营成本。',
     'link': '/cost', 'link_text': '核对成本口径'},
    {'keywords': ['告警', '超时', 'sla'],
     'title': '告警巡检与处置',
     'answer': '告警中心用于查看待处理、处理中和超时事项。每日先处理严重且超时的告警，再检查重点保障区域，处理结果应同步到后续策略或成效记录。',
     'link': '/alerts', 'link_text': '进入告警中心'},
    {'keywords': ['报表', '导出', '日志'],
     'title': '导出报表与追溯操作',
     'answer': '在报表与日志中选择所需业务报表并导出；数据导入、修改、策略和成本等关键操作可在日志中追溯。验收时应同时检查导出内容和日志记录。',
     'link': '/reports', 'link_text': '进入报表与日志'},
    {'keywords': ['api', '密钥', '接口', '第三方'],
     'title': 'API 调试与密钥',
     'answer': '浮窗用于日常业务引导；接口参数调试、密钥创建和调用历史在“API 调试与密钥”页面。开放接口的完整路径和响应格式可查看接口文档。',
     'link': '/assistant', 'link_text': '打开 API 调试与密钥'},
]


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


@bp.route('/guide')
@login_required
def guide():
    """全局浮窗的快捷问题、工程师工作流程和任务要求对照。"""
    return jsonify({'ok': True, 'data': ASSISTANT_GUIDE})


def _match_intent(question):
    """按关键词命中业务意图；命中多个关键词的意图优先，避免“成本”等宽泛词抢走更具体的问题。"""
    normalized = question.lower()
    scored = []
    for item in ASSISTANT_INTENTS:
        score = sum(1 for keyword in item['keywords'] if keyword in normalized)
        if score:
            scored.append((score, item))
    return max(scored, key=lambda pair: pair[0])[1] if scored else None


MAX_CHAT_MESSAGES = 10   # 携带给模型的最近消息条数（含本轮提问）
MAX_CHAT_CHARS = 1000    # 单条消息长度上限


@bp.route('/chat', methods=['POST'])
@login_required
def chat():
    """多轮对话：小窗口里直接和 DeepSeek 大模型聊天。

    请求体 {messages:[{role:'user'|'assistant', content:'...'}, ...]}
    已接入大模型时带最近上下文调用模型；未接入或模型不可用时回退内置业务指南。
    """
    d = request.get_json(silent=True) or {}
    raw = d.get('messages')
    if not isinstance(raw, list) or not raw:
        return jsonify({'ok': False, 'msg': '请输入问题'}), 400

    history = []
    for msg in raw[-MAX_CHAT_MESSAGES:]:
        if not isinstance(msg, dict) or msg.get('role') not in ('user', 'assistant'):
            continue
        content = str(msg.get('content') or '').strip()
        if content:
            history.append({'role': msg['role'], 'content': content[:MAX_CHAT_CHARS]})
    if not history or history[-1]['role'] != 'user':
        return jsonify({'ok': False, 'msg': '最后一条消息需为提问内容'}), 400
    question = history[-1]['content']

    if is_active():
        result = chat_completion([{'role': 'system', 'content': SYSTEM_PROMPT}] + history)
        if result['ok']:
            return jsonify({'ok': True, 'data': {
                'answer': result['content'], 'source': 'ai',
                'model': result['model'], 'usage': result.get('usage') or {}}})
        error = result.get('msg', '未知错误')
    else:
        error = '尚未启用大模型'

    # 回退：命中内置意图时给出业务说明，否则说明当前状态并给出可用问题。
    item = _match_intent(question)
    if item:
        return jsonify({'ok': True, 'data': {
            'answer': item['answer'] + f'\n\n（{error}，以上为内置指南回答）',
            'source': 'rule'}})
    if not is_active():
        return jsonify({'ok': True, 'data': {
            'answer': '当前未启用大模型，只能回答系统内置问题。可以试着问：'
                      + '、'.join(ASSISTANT_GUIDE['quick_questions'][:3]) + '。\n'
                      '管理员可在「系统管理 → 大模型接入」里填写 API Key 并启用。',
            'source': 'rule'}})
    return jsonify({'ok': False, 'msg': '大模型调用失败：' + error}), 502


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
