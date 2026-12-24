# -*- coding: utf-8 -*-
"""大模型 API 接入（DeepSeek / OpenAI 兼容）

职责：
  · 管理员在「系统管理 → 大模型接入」里填写服务地址、API Key、模型名并测试连通性；
  · 配置保存在 energy.db 的 ai_provider 单行表中，页面只展示脱敏后的 Key；
  · 全局 AI 小助手的问答优先走大模型，未配置或调用失败时回退到内置业务指南。
"""
import json
import time
import urllib.error
import urllib.request

from flask import Blueprint, jsonify, render_template, request, session

from database import ENERGY_DB, get_db, log_op, now_str
from modules.auth import login_required

bp = Blueprint('ai_provider', __name__, url_prefix='/admin/ai')

PRESETS = {
    'deepseek': {
        'label': 'DeepSeek 官方',
        'base_url': 'https://api.deepseek.com',
        'models': ['deepseek-chat', 'deepseek-reasoner'],
        'console': 'https://platform.deepseek.com/api_keys',
    },
    'custom': {
        'label': '自定义（OpenAI 兼容）',
        'base_url': '',
        'models': [],
        'console': '',
    },
}

SYSTEM_PROMPT = """你是「5G基站能耗特征分析与节能降耗智能决策系统」内置的 AI 助手，可以和用户用中文正常对话。
回答要求：
1. 通用问题（算术、常识、写作等）直接简洁回答，不需要引导用户去看系统页面；
2. 涉及本系统业务、5G基站能耗、节能策略、成本口径的问题，结合下面的系统知识回答；
3. 具体站点数据和统计数值必须以系统页面为准，不确定就说明，不要编造站点名或数字；
4. 回答控制在 300 字以内，先给结论再给要点；分点用短横线或序号，不要使用 Markdown 加粗/标题符号；
5. 不要输出外部链接，也不要要求用户跳转；
6. 用户追问时结合上下文继续回答，保持前后一致。
系统能力（用户问“在哪里看/怎么做”时用文字说明，不要贴链接）：
- 可视化看板：能耗趋势、排行、构成、场景能效与节能前后对比；
- 数据入库：上传 Excel/CSV，校验缺失、重复、格式和范围错误后入库；
- 能耗数据管理：组合查询、分页、增删改、批量维护、异常筛选与复核；
- 能耗特征画像：按站型、设备、场景统计基线与能耗特征；
- 异常识别评估：阈值配置、异常清单、偏离分析与能效排名；
- 节能策略推荐：按负荷和场景推荐符号/载波关断、深度休眠等策略并估算收益；
- 成效跟踪核算：登记实施日期，对比前后能耗，计算实际节电率、节电量和碳减排；
- 能耗统计分析：多维筛选、分布统计、趋势分析与横向对标；
- 告警中心：待处理/处理中/超时告警的巡检与处置；
- 运维时间线：重大保障、计划停电、投诉工单、电费结算等运维事件；
- 成本收益核算：电费、需量、力调、运维、租费及单GB运营成本；
- 报表与日志：业务报表导出与关键操作追溯；
- API 调试与密钥：开放接口调试、密钥创建与调用审计。
关键口径：能效比=用电量/话务量（kWh/erl，越低越好）；日均能耗=统计期用电量/天数；
异常判定依据基线偏离、环比增幅、Z-Score；碳减排量=节电量×0.5703 kgCO2/kWh；
单GB成本=周期运营成本/统计期流量；社会成本为研究估算，不计入企业现金支出。"""


# ---------------- 配置读写 ----------------
def load_settings():
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT * FROM ai_provider WHERE id=1').fetchone()
    conn.close()
    if not row:
        return {'provider': 'deepseek', 'base_url': PRESETS['deepseek']['base_url'],
                'api_key': '', 'model': 'deepseek-chat', 'temperature': 0.6,
                'max_tokens': 800, 'enabled': 0, 'call_count': 0, 'fail_count': 0}
    return dict(row)


def mask_key(key):
    if not key:
        return ''
    if len(key) <= 10:
        return key[:3] + '****'
    return key[:6] + '****' + key[-4:]


def is_active():
    s = load_settings()
    return bool(s.get('enabled') and s.get('api_key'))


def _endpoint(base_url):
    base = (base_url or '').strip().rstrip('/')
    if base.endswith('/chat/completions'):
        return base
    return base + '/chat/completions'


def _record(ok, error=''):
    conn = get_db(ENERGY_DB)
    if ok:
        conn.execute('''UPDATE ai_provider SET call_count=call_count+1,
                        last_call_at=?, last_error='' WHERE id=1''', (now_str(),))
    else:
        conn.execute('''UPDATE ai_provider SET fail_count=fail_count+1,
                        last_call_at=?, last_error=? WHERE id=1''', (now_str(), error[:300]))
    conn.commit()
    conn.close()


def chat_completion(messages, timeout=30):
    """调用 OpenAI 兼容的 /chat/completions，返回 {ok, content|msg, model, latency_ms, usage}"""
    s = load_settings()
    if not s.get('api_key'):
        return {'ok': False, 'msg': '尚未配置 API Key'}
    payload = {
        'model': s.get('model') or 'deepseek-chat',
        'messages': messages,
        'temperature': float(s.get('temperature') or 0.6),
        'max_tokens': int(s.get('max_tokens') or 800),
        'stream': False,
    }
    req = urllib.request.Request(
        _endpoint(s.get('base_url')),
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + s['api_key']},
        method='POST')
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode('utf-8', 'ignore')
        data = json.loads(body)
        content = (data['choices'][0]['message'].get('content') or '').strip()
        if not content:
            raise ValueError('模型返回内容为空')
        latency = int((time.time() - started) * 1000)
        _record(True)
        return {'ok': True, 'content': content, 'model': payload['model'],
                'latency_ms': latency, 'usage': data.get('usage') or {}}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', 'ignore')
        try:
            detail = (json.loads(detail).get('error') or {}).get('message') or detail
        except (ValueError, AttributeError):
            pass
        msg = f'HTTP {exc.code}：{str(detail)[:180]}'
        _record(False, msg)
        return {'ok': False, 'msg': msg}
    except urllib.error.URLError as exc:
        msg = f'网络不可达：{exc.reason}'
        _record(False, msg)
        return {'ok': False, 'msg': msg}
    except Exception as exc:  # 超时、返回结构异常等
        msg = f'{type(exc).__name__}：{exc}'
        _record(False, msg)
        return {'ok': False, 'msg': msg}


# ---------------- 页面与接口 ----------------
def _is_admin():
    return session.get('role') == 'admin'


@bp.route('/')
@login_required
def page():
    s = load_settings()
    masked = mask_key(s.get('api_key'))
    s.pop('api_key', None)
    return render_template('ai_provider.html', active='ai_provider',
                           settings=s, masked=masked,
                           presets=PRESETS, system_prompt=SYSTEM_PROMPT)


@bp.route('/config')
@login_required
def config():
    if not _is_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    s = load_settings()
    masked = mask_key(s.get('api_key'))
    s.pop('api_key', None)
    return jsonify({'ok': True, 'data': s, 'masked': masked, 'active': is_active()})


@bp.route('/config', methods=['POST'])
@login_required
def save_config():
    if not _is_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    d = request.get_json(silent=True) or {}
    provider = d.get('provider') if d.get('provider') in PRESETS else 'deepseek'
    base_url = (d.get('base_url') or '').strip().rstrip('/')
    if not base_url.startswith(('http://', 'https://')):
        return jsonify({'ok': False, 'msg': '服务地址需以 http:// 或 https:// 开头'}), 400
    model = (d.get('model') or '').strip()
    if not model:
        return jsonify({'ok': False, 'msg': '请填写模型名称'}), 400
    if len(model) > 60:
        return jsonify({'ok': False, 'msg': '模型名称过长'}), 400
    try:
        temperature = round(float(d.get('temperature', 0.6)), 2)
        max_tokens = int(d.get('max_tokens', 800))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'msg': '温度和最大回复长度需为数字'}), 400
    if not 0 <= temperature <= 2:
        return jsonify({'ok': False, 'msg': '温度需在 0~2 之间'}), 400
    if not 64 <= max_tokens <= 4096:
        return jsonify({'ok': False, 'msg': '最大回复长度需在 64~4096 之间'}), 400

    current = load_settings()
    api_key = (d.get('api_key') or '').strip()
    if d.get('clear_key'):
        api_key = ''
    elif not api_key:
        api_key = current.get('api_key') or ''  # 留空表示保留原密钥
    elif provider == 'deepseek' and not api_key.startswith('sk-'):
        return jsonify({'ok': False, 'msg': 'API Key 一般以 sk- 开头，请核对后重试'}), 400
    enabled = 1 if (d.get('enabled') and api_key) else 0

    conn = get_db(ENERGY_DB)
    conn.execute('''UPDATE ai_provider SET provider=?,base_url=?,api_key=?,model=?,
                    temperature=?,max_tokens=?,enabled=?,updated_by=?,updated_at=? WHERE id=1''',
                 (provider, base_url, api_key, model, temperature, max_tokens,
                  enabled, session.get('username', ''), now_str()))
    conn.commit()
    conn.close()
    log_op(session.get('username', ''), 'admin', '大模型接入', '保存配置',
           f'{provider} / {model} / {"启用" if enabled else "停用"}')
    return jsonify({'ok': True, 'msg': '配置已保存' + ('，AI 小助手已切换到大模型' if enabled else ''),
                    'masked': mask_key(api_key), 'active': bool(enabled)})


@bp.route('/test', methods=['POST'])
@login_required
def test_connection():
    if not _is_admin():
        return jsonify({'ok': False, 'msg': '仅管理员可操作'}), 403
    s = load_settings()
    if not s.get('api_key'):
        return jsonify({'ok': False, 'msg': '请先保存 API Key 再测试'}), 400
    result = chat_completion([
        {'role': 'system', 'content': '你是连通性检测助手，请只回复“连接成功”。'},
        {'role': 'user', 'content': '请回复：连接成功'},
    ], timeout=20)
    conn = get_db(ENERGY_DB)
    conn.execute('UPDATE ai_provider SET last_test_at=?,last_test_ok=?,last_test_msg=? WHERE id=1',
                 (now_str(), 1 if result['ok'] else 0,
                  (result.get('content') or result.get('msg') or '')[:300]))
    conn.commit()
    conn.close()
    log_op(session.get('username', ''), 'admin', '大模型接入',
           '测试连接', ('成功' if result['ok'] else '失败：' + str(result.get('msg'))[:120]))
    if not result['ok']:
        return jsonify({'ok': False, 'msg': result['msg']})
    return jsonify({'ok': True, 'msg': f'连接成功，{result["latency_ms"]} ms',
                    'data': {'model': result['model'], 'reply': result['content'],
                             'usage': result.get('usage')}})
