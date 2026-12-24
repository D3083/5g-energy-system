# -*- coding: utf-8 -*-
"""数据入库 — Excel/CSV批量导入、逐行逐列校验、预览确认后写入SQLite"""
import os
import time
import uuid
from datetime import datetime

import pandas as pd
from flask import Blueprint, jsonify, render_template, request, session

from database import DATA_DIR, ENERGY_DB, get_config_float, get_db, log_op
from modules.auth import login_required

bp = Blueprint('data_import', __name__)

REQUIRED_COLS = ['基站名称', '统计日期', '用电量', '设备类型']
OPTIONAL_COLS = ['话务量']
DATE_FORMATS = ['%Y-%m-%d', '%Y/%m/%d', '%Y-%m', '%Y/%m']
DATE_HINT = '%Y-%m-%d（年-月-日）、%Y/%m/%d（年/月/日）、%Y-%m（年-月）、%Y/%m（年/月）'
DEVICE_TYPES = ['基带单元', '射频单元', '配套设备']

_tmp_files = {}  # token -> 临时文件路径


def parse_date(val):
    """返回(标准化日期, period)；失败返回(None, None)"""
    s = str(val).strip()
    for fmt in DATE_FORMATS:
        try:
            dt = datetime.strptime(s, fmt)
            period = 'day' if '%d' in fmt else 'month'
            return dt.strftime('%Y-%m-%d'), period
        except ValueError:
            continue
    return None, None


def read_file(path):
    if path.lower().endswith('.csv'):
        for enc in ('utf-8-sig', 'gbk'):
            try:
                return pd.read_csv(path, encoding=enc, dtype=str)
            except UnicodeDecodeError:
                continue
        return pd.read_csv(path, encoding='utf-8', dtype=str, errors='ignore')
    return pd.read_excel(path, dtype=str)


def validate_df(df):
    """逐行逐列校验，返回(valid_rows, errors, missing_cols)"""
    df.columns = [str(c).strip() for c in df.columns]
    missing_cols = [c for c in REQUIRED_COLS if c not in df.columns]
    if missing_cols:
        return [], [], missing_cols

    today = datetime.now().date()
    errors, valid = [], []
    seen = {}

    # 库中已有 (station,date,device) 组合
    conn = get_db(ENERGY_DB)
    exist = {(r['station_name'], r['stat_date'], r['device_type'])
             for r in conn.execute('SELECT station_name,stat_date,device_type FROM energy_records')}
    conn.close()

    for idx, row in df.iterrows():
        r = idx + 2  # Excel行号（含表头）
        rec, row_has_error = {}, False
        for col in REQUIRED_COLS:
            val = row.get(col)
            if val is None or str(val).strip() == '' or str(val).strip().lower() == 'nan':
                errors.append(f'第{r}行[{col}]：内容缺失')
                row_has_error = True
        if row_has_error:
            continue

        station = str(row['基站名称']).strip()
        date_s = str(row['统计日期']).strip()
        elec_s = str(row['用电量']).strip()
        device = str(row['设备类型']).strip()
        traffic_s = str(row.get('话务量', '') or '').strip()

        stat_date, period = parse_date(date_s)
        if stat_date is None:
            errors.append(f'第{r}行[统计日期]：日期格式不符合要求，请以 {DATE_HINT} 形式输入')
            row_has_error = True
        elif datetime.strptime(stat_date, '%Y-%m-%d').date() > today:
            errors.append(f'第{r}行[统计日期]：统计日期不得晚于当前日期')
            row_has_error = True

        try:
            elec = float(elec_s)
            if elec < 0:
                raise ValueError
        except ValueError:
            errors.append(f'第{r}行[用电量]：数值不符合该列输入格式（用电量必须为非负数值）')
            row_has_error = True
            elec = None

        if device not in DEVICE_TYPES:
            errors.append(f'第{r}行[设备类型]：仅支持 {"、".join(DEVICE_TYPES)}，当前为「{device}」')
            row_has_error = True

        traffic = None
        if traffic_s and traffic_s.lower() != 'nan':
            try:
                traffic = float(traffic_s)
                if traffic < 0:
                    raise ValueError
            except ValueError:
                errors.append(f'第{r}行[话务量]：数值不符合该列输入格式（话务量必须为非负数值）')
                row_has_error = True

        if row_has_error:
            continue

        key = (station, stat_date, device)
        if key in seen:
            errors.append(f'第{r}行：与文件内第{seen[key]}行重复（{station} {stat_date} {device}）')
            continue
        seen[key] = r
        if key in exist:
            errors.append(f'第{r}行：与库中已有记录重复（{station} {stat_date} {device}）')
            continue

        valid.append({'row': r, 'station_name': station, 'stat_date': stat_date,
                      'period': period, 'electricity': elec, 'device_type': device,
                      'traffic': traffic})
    return valid, errors, []


def compute_derived(electricity, period, traffic):
    """自动计算日均能耗与能效比"""
    daily = round(electricity / 30, 2) if period == 'month' else round(electricity, 2)
    eff = round(electricity / traffic, 4) if traffic and traffic > 0 else None
    return daily, eff


def mark_abnormal(station_name, device_type, daily_energy):
    """按基线阈值判定异常（无基线则不判定）"""
    conn = get_db(ENERGY_DB)
    row = conn.execute('''SELECT b.avg_daily FROM baselines b
        JOIN stations s ON s.station_type=b.station_type AND s.scenario=b.scenario
        WHERE s.name=? AND b.device_type=?''', (station_name, device_type)).fetchone()
    conn.close()
    if not row or not row['avg_daily']:
        return 0
    thr = get_config_float('baseline_threshold', 0.2)
    return 1 if daily_energy > row['avg_daily'] * (1 + thr) else 0


def reflag_all():
    """全量重标异常（单连接批量版，供画像重建/阈值调整后调用），返回重标条数"""
    conn = get_db(ENERGY_DB)
    thr = get_config_float('baseline_threshold', 0.2)
    sta = {r['name']: (r['station_type'], r['scenario'])
           for r in conn.execute('SELECT name,station_type,scenario FROM stations')}
    base = {(r['station_type'], r['device_type'], r['scenario']): r['avg_daily']
            for r in conn.execute('SELECT station_type,device_type,scenario,avg_daily FROM baselines')}
    rows = conn.execute('SELECT id,station_name,device_type,daily_energy FROM energy_records '
                        'WHERE reviewed=0').fetchall()
    updates = []
    for r in rows:
        st = sta.get(r['station_name'])
        b = base.get((st[0], r['device_type'], st[1])) if st else None
        abn = 1 if b and (r['daily_energy'] or 0) > b * (1 + thr) else 0
        updates.append((abn, r['id']))
    conn.executemany('UPDATE energy_records SET is_abnormal=? WHERE id=?', updates)
    conn.commit()
    conn.close()
    return len(updates)


@bp.route('/import')
@login_required
def page():
    return render_template('import.html')


@bp.route('/api/import/upload', methods=['POST'])
@login_required
def upload():
    """上传→校验→返回预览与错误清单（不入库）"""
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'ok': False, 'msg': '请选择Excel/CSV文件'})
    if not f.filename.lower().endswith(('.xlsx', '.xls', '.csv')):
        return jsonify({'ok': False, 'msg': '仅支持 .xlsx / .xls / .csv 格式'})

    token = uuid.uuid4().hex
    path = os.path.join(DATA_DIR, f'tmp_{token}' + os.path.splitext(f.filename)[1])
    f.save(path)
    t0 = time.time()
    try:
        df = read_file(path)
    except Exception as e:
        os.remove(path)
        return jsonify({'ok': False, 'msg': f'文件读取失败：{e}'})
    valid, errors, missing = validate_df(df)
    cost = round(time.time() - t0, 2)
    if missing:
        os.remove(path)
        return jsonify({'ok': False,
                        'msg': f'文件缺少必填字段列：{"、".join(missing)}（需包含：{"、".join(REQUIRED_COLS)}）'})
    _tmp_files[token] = path
    log_op(session['username'], session['role'], '数据入库', '上传校验',
           f'文件{f.filename}：{len(df)}行，有效{len(valid)}行，错误{len(errors)}条，校验耗时{cost}s')
    return jsonify({'ok': True, 'token': token, 'total': len(df),
                    'valid_count': len(valid), 'errors': errors,
                    'preview': valid[:50], 'cost': cost})


@bp.route('/api/import/confirm', methods=['POST'])
@login_required
def confirm():
    """预览确认后写入SQLite"""
    token = request.get_json(force=True).get('token')
    path = _tmp_files.pop(token, None)
    if not path or not os.path.exists(path):
        return jsonify({'ok': False, 'msg': '导入会话已失效，请重新上传'})
    t0 = time.time()
    df = read_file(path)
    valid, errors, _ = validate_df(df)

    conn = get_db(ENERGY_DB)
    try:
        # 预加载站点和基线，避免每一行都重新打开数据库或逐站查询。
        station_names = {r['name'] for r in conn.execute('SELECT name FROM stations')}
        baseline_by_station = {
            (r['station_name'], r['device_type']): r['avg_daily']
            for r in conn.execute('''SELECT s.name AS station_name, b.device_type, b.avg_daily
                FROM baselines b JOIN stations s
                ON s.station_type=b.station_type AND s.scenario=b.scenario''')
            if r['avg_daily']
        }
        threshold = get_config_float('baseline_threshold', 0.2)

        # 未登记基站沿用原有默认档案规则，集中批量建档。
        new_station_names = {v['station_name'] for v in valid} - station_names
        if new_station_names:
            conn.executemany('INSERT OR IGNORE INTO stations(name,station_type,scenario) VALUES(?,?,?)',
                             [(name, '宏站', '商圈') for name in sorted(new_station_names)])

        rows = []
        for v in valid:
            daily, eff = compute_derived(v['electricity'], v['period'], v['traffic'])
            baseline = baseline_by_station.get((v['station_name'], v['device_type']))
            abn = 1 if baseline and daily > baseline * (1 + threshold) else 0
            rows.append((v['station_name'], v['stat_date'], v['period'], v['electricity'],
                         v['device_type'], v['traffic'], daily, eff, abn))

        # 唯一约束仍由数据库保证；total_changes 只统计真正新增的记录。
        before_changes = conn.total_changes
        conn.executemany('''INSERT OR IGNORE INTO energy_records
            (station_name,stat_date,period,electricity,device_type,traffic,
             daily_energy,efficiency,is_abnormal,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,datetime('now','localtime'))''', rows)
        inserted = conn.total_changes - before_changes
        conn.commit()
    finally:
        conn.close()
        os.remove(path)
    cost = round(time.time() - t0, 2)
    # 入库完成后自动生成新告警
    alert_cnt = 0
    try:
        from modules.alerts import api_generate_alert_for_records
        alert_cnt = api_generate_alert_for_records()
    except Exception:
        pass
    log_op(session['username'], session['role'], '数据入库', '确认入库',
           f'入库{inserted}条，跳过错误{len(errors)}条，耗时{cost}s，生成告警{alert_cnt}条')
    return jsonify({'ok': True, 'inserted': inserted, 'errors': errors, 'cost': cost,
                    'new_alerts': alert_cnt})
