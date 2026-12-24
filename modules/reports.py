# -*- coding: utf-8 -*-
"""报表导出与操作日志 — 6类报表导出Excel/PDF，日志查询"""
import json
import os
import subprocess
import sys
from datetime import datetime

from flask import Blueprint, jsonify, render_template, request, send_file, session

from database import (DOWN_DIR, ENERGY_DB, get_config, get_db, log_op,
                      set_config)
from modules.auth import admin_required, login_required

bp = Blueprint('reports', __name__)

EXPORT_TYPES = ['能耗统计表', '能耗特征画像表', '高耗能站点清单', '能效排名表', '节能建议清单', '碳减排核算表']


# ---------------- 报表数据装配（复用各模块口径） ----------------
def build_rows(rtype):
    """返回(表头list, 数据行list of list)"""
    conn = get_db(ENERGY_DB)
    try:
        if rtype == '能耗统计表':
            head = ['基站名称', '站型', '场景', '设备类型', '统计日期', '用电量(kWh)',
                    '日均能耗(kWh)', '能效比', '是否异常']
            rows = conn.execute('''SELECT r.station_name,s.station_type,s.scenario,r.device_type,
                        r.stat_date,r.electricity,r.daily_energy,r.efficiency,
                        CASE r.is_abnormal WHEN 1 THEN '异常' ELSE '正常' END
                        FROM energy_records r JOIN stations s ON s.name=r.station_name
                        ORDER BY r.station_name,r.stat_date LIMIT 5000''').fetchall()
            return head, [list(r) for r in rows]

        if rtype == '能耗特征画像表':
            head = ['站型', '设备类型', '场景', '平均日能耗(kWh)', '中位日能耗(kWh)',
                    'P75日能耗(kWh)', '平均能效比', '样本数', '更新时间']
            rows = conn.execute('SELECT station_type,device_type,scenario,avg_daily,median_daily,'
                                'p75_daily,avg_efficiency,sample_count,updated_at FROM baselines').fetchall()
            return head, [list(r) for r in rows]

        if rtype == '高耗能站点清单':
            from modules.anomaly import get_abnormal_stations
            head = ['基站名称', '站型', '场景', '设备类型', '平均日能耗(kWh)', '基线均值(kWh)',
                    '偏离度(%)', '最大环比(%)', '异常类型']
            return head, [[a['station_name'], a['station_type'], a['scenario'], a['device_type'],
                           a['avg_daily'], a['baseline_avg'], a['deviation'], a['max_mom'],
                           a['abn_type']] for a in get_abnormal_stations()]

        if rtype == '能效排名表':
            head = ['排名维度', '名称', '站点数', '平均能效比', '总用电量(kWh)', '平均日能耗(kWh)']
            out = []
            for dim in ('station_type', 'scenario'):
                label = '站型' if dim == 'station_type' else '场景'
                rows = conn.execute(f'''SELECT s.{dim} AS dimv, COUNT(DISTINCT s.name) AS cnt,
                            ROUND(AVG(r.efficiency),4) AS eff, ROUND(SUM(r.electricity),1) AS tot,
                            ROUND(AVG(r.daily_energy),2) AS avg_d
                            FROM energy_records r JOIN stations s ON s.name=r.station_name
                            WHERE r.efficiency IS NOT NULL GROUP BY s.{dim}
                            ORDER BY eff DESC''').fetchall()
                out += [[label, r['dimv'], r['cnt'], r['eff'], r['tot'], r['avg_d']] for r in rows]
            return head, out

        if rtype == '节能建议清单':
            from modules.strategy import recommend_for
            head = ['基站名称', '站型', '场景', '负荷等级', '推荐策略', '参考节电率',
                    '预估月节电量(kWh)', '预估月收益(元)', '建议内容']
            names = [r['name'] for r in conn.execute('SELECT name FROM stations ORDER BY name')]
            out = []
            for n in names:
                r = recommend_for(n)
                if r and r.get('strategy'):
                    s = r['strategy']
                    out.append([n, r['station_type'], r['scenario'], r['load_level'], s['name'],
                                f"{s['saving_min']*100:.0f}%~{s['saving_max']*100:.0f}%",
                                r['est']['saving_kwh'], r['est']['revenue'], s['advice']])
                elif r:
                    out.append([n, r['station_type'], r['scenario'], r['load_level'],
                                '暂无适用策略', '', '', '', '请提交管理员补充策略库'])
            return head, out

        if rtype == '碳减排核算表':
            head = ['基站名称', '节能措施', '实施日期', '预估节电率', '实施前日均(kWh)',
                    '实施后日均(kWh)', '实际节电率', '实际节电量(kWh)', '碳减排量(kg CO2)', '状态']
            rows = conn.execute('''SELECT station_name,measure_type,implement_date,est_rate,
                        before_energy,after_energy,actual_rate,actual_saving,carbon,status
                        FROM trackings ORDER BY implement_date DESC''').fetchall()
            return head, [list(r) for r in rows]
    finally:
        conn.close()
    return [], []


def export_dir():
    p = get_config('export_path', '').strip()
    if not p:
        p = DOWN_DIR
    os.makedirs(p, exist_ok=True)
    return p


def write_xlsx(path, title, head, rows):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = title[:31]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(list(r))
    for i, h in enumerate(head, 1):
        ws.column_dimensions[chr(64 + i) if i <= 26 else 'A'].width = max(12, min(30, len(str(h)) * 2 + 4))
    wb.save(path)


def write_pdf(path, title, head, rows):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    pdfmetrics.registerFont(UnicodeCIDFont('STSong-Light'))
    doc = SimpleDocTemplate(path, pagesize=landscape(A4),
                            leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm)
    story = [Paragraph(f'<font name="STSong-Light" size="16">{title}</font>'), Spacer(1, 6 * mm)]
    data = [head] + [['' if v is None else str(v) for v in r] for r in rows[:500]]
    t = Table(data, repeatRows=1)
    t.setStyle(TableStyle([
        ('FONTNAME', (0, 0), (-1, -1), 'STSong-Light'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#3b6ea5')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), 0.25, colors.grey),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f2f6fa')]),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(t)
    doc.build(story)


@bp.route('/reports')
@login_required
def page():
    return render_template('reports.html', types=EXPORT_TYPES,
                           export_path=get_config('export_path', DOWN_DIR))


@bp.route('/api/export/path', methods=['POST'])
@login_required
def save_path():
    p = (request.get_json(force=True).get('path') or '').strip()
    set_config('export_path', p)
    log_op(session['username'], session['role'], '报表导出', '修改导出路径', p or '默认down_data')
    return jsonify({'ok': True, 'msg': '导出路径已保存'})


@bp.route('/api/export')
@login_required
def export():
    rtype = request.args.get('type', '')
    fmt = request.args.get('fmt', 'xlsx')
    if rtype not in EXPORT_TYPES:
        return jsonify({'ok': False, 'msg': '未知报表类型'})
    head, rows = build_rows(rtype)
    if not rows:
        return jsonify({'ok': False, 'msg': f'{rtype}暂无数据，请先完成数据导入与计算'})
    fname = f"{rtype}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{fmt}"
    path = os.path.join(export_dir(), fname)
    try:
        if fmt == 'pdf':
            write_pdf(path, rtype, head, rows)
        else:
            write_xlsx(path, rtype, head, rows)
    except Exception as e:
        return jsonify({'ok': False, 'msg': f'导出失败：{e}'})
    log_op(session['username'], session['role'], '报表导出', '导出报表',
           f'{rtype}（{fmt}），{len(rows)}行 → {fname}')
    return send_file(path, as_attachment=True, download_name=fname)


@bp.route('/api/acceptance', methods=['POST'])
@login_required
@admin_required
def acceptance():
    """在独立子进程中运行隔离验收，未达标也返回完整报告。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        proc = subprocess.run(
            [sys.executable, os.path.join(root, 'acceptance.py'), '--json'],
            cwd=root, capture_output=True, text=True, encoding='utf-8', timeout=180)
    except subprocess.TimeoutExpired:
        return jsonify({'ok': False, 'msg': '验收超过180秒，请使用命令行检查具体环节'}), 504

    try:
        report = json.loads(proc.stdout.strip())
    except (json.JSONDecodeError, TypeError):
        return jsonify({'ok': False, 'msg': '验收输出解析失败',
                        'detail': (proc.stderr or proc.stdout or '')[-800:]}), 500
    if report.get('error'):
        return jsonify({'ok': False, 'msg': '验收执行失败：' + report['error']}), 500

    log_op(session['username'], session['role'], '系统验收', '运行隔离验收',
           f"通过{report.get('passed_count', 0)}/{report.get('total_count', 0)}项")
    return jsonify({'ok': True, 'data': report})


@bp.route('/api/logs')
@login_required
def logs():
    """操作日志查询：按模块/用户/日期筛选"""
    module = request.args.get('module', '').strip()
    username = request.args.get('username', '').strip()
    date = request.args.get('date', '').strip()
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
    sql += ' ORDER BY id DESC LIMIT 500'
    conn = get_db(ENERGY_DB)
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    conn.close()
    return jsonify({'ok': True, 'data': rows})
