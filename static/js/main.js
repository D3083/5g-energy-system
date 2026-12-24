/* 5G基站能耗系统 — 前端公共脚本 */

// fetch 封装：GET/POST JSON，统一错误提示
async function api(url, method, body) {
    const opt = { method: method || 'GET', headers: {} };
    if (body !== undefined) {
        opt.headers['Content-Type'] = 'application/json';
        opt.body = JSON.stringify(body);
    }
    const res = await fetch(url, opt);
    if (res.status === 401) { location.href = '/login'; throw new Error('未登录'); }
    return res.json();
}

function showMsg(el, ok, text) {
    el.className = 'msg ' + (ok ? 'ok' : 'err');
    el.textContent = text;
    setTimeout(() => { el.className = 'msg'; }, 4000);
}

// 弹窗
function openModal(id) { document.getElementById(id).classList.add('show'); }
function closeModal(id) { document.getElementById(id).classList.remove('show'); }

// 修改密码（base.html 顶栏）
function bindPasswordModal() {
    const form = document.getElementById('pwd-form');
    if (!form) return;
    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        const fd = new FormData(form);
        const res = await fetch('/password', { method: 'POST', body: fd });
        const d = await res.json();
        const m = document.getElementById('pwd-msg');
        m.style.display = 'block';
        m.className = 'msg ' + (d.ok ? 'ok' : 'err');
        m.textContent = d.msg;
        if (d.ok) setTimeout(() => { closeModal('pwd-modal'); form.reset(); m.style.display = 'none'; }, 1200);
    });
}
document.addEventListener('DOMContentLoaded', bindPasswordModal);

// 数字格式化
function fmt(v, digits) {
    if (v === null || v === undefined || v === '') return '-';
    return Number(v).toFixed(digits === undefined ? 2 : digits);
}
function pct(v) { return v === null || v === undefined ? '-' : (v * 100).toFixed(1) + '%'; }

// ---------- 全局 AI 小助手（窗口内多轮对话，不跳转） ----------
let assistantGuide = null;
let assistantGuideLoading = null;
let assistantHistory = [];
let assistantBusy = false;

function assistantEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
}

function assistantLink(path, label) {
    // 仅接受本站绝对路径，避免把问答内容当作任意外部链接。
    if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) return null;
    const a = assistantEl('a', '', label || '打开对应页面');
    a.href = path;
    return a;
}

function assistantLogEl() { return document.getElementById('assistant-log'); }

function scrollAssistantLog() {
    const log = assistantLogEl();
    if (log) log.scrollTop = log.scrollHeight;
}

function appendChat(role, text, meta) {
    const log = assistantLogEl();
    if (!log) return null;
    const wrap = assistantEl('div', 'chat-msg ' + (role === 'user' ? 'me' : 'ai'));
    wrap.appendChild(assistantEl('div', 'chat-bubble', text));
    if (meta) wrap.appendChild(assistantEl('div', 'chat-meta', meta));
    log.appendChild(wrap);
    scrollAssistantLog();
    return wrap;
}

function appendTyping() {
    const log = assistantLogEl();
    if (!log) return null;
    const wrap = assistantEl('div', 'chat-msg ai');
    const bubble = assistantEl('div', 'chat-bubble chat-typing', '正在思考…');
    wrap.appendChild(bubble);
    log.appendChild(wrap);
    scrollAssistantLog();
    return wrap;
}

function clearAssistantChat() {
    assistantHistory = [];
    const log = assistantLogEl();
    if (log) log.replaceChildren();
}

function toggleAssistant(force) {
    const panel = document.getElementById('assistant-panel');
    const fab = document.getElementById('assistant-fab');
    if (!panel || !fab) return;
    const show = typeof force === 'boolean' ? force : panel.hidden;
    panel.hidden = !show;
    fab.setAttribute('aria-expanded', String(show));
    if (show) {
        loadAssistantGuide();
        const active = document.querySelector('[data-assistant-tab].active');
        if (!active || active.dataset.assistantTab === 'ask') {
            document.getElementById('assistant-input').focus();
        }
    }
}

function setAssistantTab(name) {
    document.querySelectorAll('[data-assistant-tab]').forEach(btn => {
        const active = btn.dataset.assistantTab === name;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-selected', String(active));
    });
    ['ask', 'workflows', 'requirements'].forEach(key => {
        document.getElementById('assistant-view-' + key).hidden = key !== name;
    });
    loadAssistantGuide();
}

async function askAssistant(question) {
    const q = (question || '').trim();
    if (!q || assistantBusy) return;
    const input = document.getElementById('assistant-input');
    const send = document.getElementById('assistant-send');
    assistantBusy = true;
    send.disabled = true;
    if (input) input.value = '';
    appendChat('user', q);
    assistantHistory.push({ role: 'user', content: q });
    const typing = appendTyping();
    try {
        const d = await api('/assistant/chat', 'POST', { messages: assistantHistory });
        if (typing) typing.remove();
        if (!d.ok) throw new Error(d.msg || '回答失败');
        const data = d.data || {};
        const meta = data.source === 'ai'
            ? 'DeepSeek · ' + (data.model || '大模型')
            : '内置指南';
        appendChat('ai', data.answer || '暂无回答', meta);
        assistantHistory.push({ role: 'assistant', content: data.answer || '' });
        if (assistantHistory.length > 12) assistantHistory = assistantHistory.slice(-12);
    } catch (e) {
        if (typing) typing.remove();
        appendChat('ai',
            (e.message || '回答失败') + '\n可稍后重试，或切换上方「工作流程 / 任务对照」查看内置说明。',
            '调用失败');
    } finally {
        assistantBusy = false;
        send.disabled = false;
        if (input) input.focus();
    }
}

function renderAssistantGuide(data) {
    const quick = document.getElementById('assistant-quick');
    quick.replaceChildren();
    data.quick_questions.forEach(text => {
        const btn = assistantEl('button', '', text);
        btn.type = 'button';
        btn.addEventListener('click', () => askAssistant(text));
        quick.appendChild(btn);
    });

    const workflows = document.getElementById('assistant-view-workflows');
    workflows.replaceChildren();
    data.workflows.forEach(group => {
        const card = assistantEl('div', 'assistant-guide-card');
        card.appendChild(assistantEl('h4', '', group.title));
        group.steps.forEach(step => {
            const item = assistantEl('div', 'assistant-guide-item');
            item.appendChild(assistantEl('strong', '', step.title));
            item.appendChild(assistantEl('p', '', step.detail));
            const link = assistantLink(step.link, step.link_text);
            if (link) item.appendChild(link);
            card.appendChild(item);
        });
        workflows.appendChild(card);
    });

    const requirements = document.getElementById('assistant-view-requirements');
    requirements.replaceChildren();
    requirements.appendChild(assistantEl('div', 'assistant-note', data.requirements_note));
    data.requirements.forEach(requirement => {
        const card = assistantEl('div', 'assistant-guide-card');
        card.appendChild(assistantEl('h4', '', requirement.name));
        card.appendChild(assistantEl('p', '', '系统能力：' + requirement.implemented));
        card.appendChild(assistantEl('p', 'acceptance', '验收建议：' + requirement.acceptance));
        const link = assistantLink(requirement.entry, '进入：' + requirement.entry_text);
        if (link) card.appendChild(link);
        requirements.appendChild(card);
    });
}

function loadAssistantGuide() {
    if (assistantGuide) return Promise.resolve(assistantGuide);
    if (assistantGuideLoading) return assistantGuideLoading;
    assistantGuideLoading = api('/assistant/guide').then(d => {
        if (!d.ok) throw new Error(d.msg || '指南加载失败');
        assistantGuide = d.data;
        renderAssistantGuide(assistantGuide);
        return assistantGuide;
    }).catch(e => {
        const text = e.message || '指南加载失败，请稍后重试';
        document.getElementById('assistant-quick').textContent = text;
        document.getElementById('assistant-view-workflows').textContent = text;
        document.getElementById('assistant-view-requirements').textContent = text;
        return null;
    }).finally(() => { assistantGuideLoading = null; });
    return assistantGuideLoading;
}

function bindAssistant() {
    const fab = document.getElementById('assistant-fab');
    if (!fab) return;
    fab.addEventListener('click', () => toggleAssistant());
    document.querySelector('[data-assistant-close]').addEventListener('click', () => toggleAssistant(false));
    document.querySelectorAll('[data-assistant-tab]').forEach(btn => {
        btn.addEventListener('click', () => setAssistantTab(btn.dataset.assistantTab));
    });
    document.getElementById('assistant-form').addEventListener('submit', e => {
        e.preventDefault();
        const input = document.getElementById('assistant-input');
        const question = input.value;
        askAssistant(question);
    });
    const clearBtn = document.getElementById('assistant-clear');
    if (clearBtn) clearBtn.addEventListener('click', clearAssistantChat);
    document.addEventListener('keydown', e => {
        if (e.key === 'Escape' && !document.getElementById('assistant-panel').hidden) {
            toggleAssistant(false);
        }
    });
}
document.addEventListener('DOMContentLoaded', bindAssistant);
