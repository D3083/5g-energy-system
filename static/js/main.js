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
