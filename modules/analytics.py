# -*- coding: utf-8 -*-
"""高级分析能力：KPI 概览、能耗趋势预测、统计异常检测、单站 360 画像
供开放 API（modules/api_v1.py）复用，也可被其他模块直接调用。
"""
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from database import ENERGY_DB, get_config_float, get_db


# ---------------- 通用 ----------------
def _max_stat_date(conn):
    row = conn.execute('SELECT MAX(stat_date) AS d FROM energy_records').fetchone()
    return row['d'] if row and row['d'] else None


def _window_start(conn, days):
    """以数据最新日期为基准回溯 days 天（避免因数据滞后而取不到数据）"""
    if not days:
        return None
    d = _max_stat_date(conn)
    if not d:
        return None
    return (datetime.strptime(d, '%Y-%m-%d') - timedelta(days=days - 1)).strftime('%Y-%m-%d')


# ---------------- KPI 概览 ----------------
def kpi_summary(days=30):
    """系统级关键指标：规模、能耗、电费、碳排、异常、告警、节能成效"""
    conn = get_db(ENERGY_DB)
    start = _window_start(conn, days)
    wf, params = ('r.stat_date>=?', [start]) if start else ('1=1', [])

    scale = conn.execute('''SELECT COUNT(*) AS stations,
                                   COUNT(DISTINCT station_type) AS types,
                                   COUNT(DISTINCT scenario) AS scenarios
                            FROM stations''').fetchone()

    agg = conn.execute(f'''SELECT COUNT(*) AS records,
                                  COUNT(DISTINCT r.station_name) AS active_stations,
                                  COALESCE(SUM(r.electricity),0) AS total_kwh,
                                  AVG(r.efficiency) AS avg_efficiency,
                                  COALESCE(SUM(r.is_abnormal),0) AS abnormal_records,
                                  COALESCE(SUM(r.reviewed),0) AS reviewed_records,
                                  MIN(r.stat_date) AS date_from, MAX(r.stat_date) AS date_to
                           FROM energy_records r WHERE {wf}''', params).fetchone()

    avg_daily = conn.execute(f'''SELECT AVG(t) AS v FROM (
                                    SELECT r.station_name, r.stat_date, SUM(r.daily_energy) AS t
                                    FROM energy_records r WHERE {wf}
                                    GROUP BY r.station_name, r.stat_date)''', params).fetchone()['v']

    peak = conn.execute(f'''SELECT r.stat_date AS d, SUM(r.daily_energy) AS v
                            FROM energy_records r WHERE {wf}
                            GROUP BY r.stat_date ORDER BY v DESC LIMIT 1''', params).fetchone()

    price = get_config_float('price', 0.8)
    carbon_factor = get_config_float('carbon_factor', 0.5703)

    alert = conn.execute('''SELECT COUNT(*) AS total,
                                   SUM(status='pending') AS pending,
                                   SUM(status='resolved') AS resolved
                            FROM alerts''').fetchone()
    track = conn.execute('''SELECT COUNT(*) AS total,
                                   SUM(actual_rate IS NOT NULL) AS evaluated,
                                   COALESCE(SUM(actual_saving),0) AS saving,
                                   COALESCE(SUM(carbon),0) AS carbon
                            FROM trackings''').fetchone()

    total = agg['records'] or 0
    abnormal_ratio = round((agg['abnormal_records'] or 0) / total * 100, 2) if total else 0
    alert_total = alert['total'] or 0
    conn.close()

    return {
        'window_days': days,
        'date_from': agg['date_from'],
        'date_to': agg['date_to'],
        'stations': scale['stations'],
        'station_types': scale['types'],
        'scenarios': scale['scenarios'],
        'active_stations': agg['active_stations'],
        'records': total,
        'total_kwh': round(agg['total_kwh'] or 0, 1),
        'avg_station_daily': round(avg_daily, 2) if avg_daily else 0,
        'avg_efficiency': round(agg['avg_efficiency'], 4) if agg['avg_efficiency'] else None,
        'peak_day': {'date': peak['d'], 'kwh': round(peak['v'], 1)} if peak else None,
        'total_cost': round((agg['total_kwh'] or 0) * price, 2),
        'total_carbon': round((agg['total_kwh'] or 0) * carbon_factor, 1),
        'abnormal_records': agg['abnormal_records'] or 0,
        'abnormal_ratio': abnormal_ratio,
        'reviewed_records': agg['reviewed_records'] or 0,
        'alerts': {'total': alert_total, 'pending': alert['pending'] or 0,
                   'resolved': alert['resolved'] or 0,
                   'resolution_rate': round((alert['resolved'] or 0) / alert_total * 100, 1)
                   if alert_total else 0},
        'saving': {'trackings': track['total'] or 0, 'evaluated': track['evaluated'] or 0,
                   'actual_saving_kwh': round(track['saving'] or 0, 1),
                   'carbon_cut_kg': round(track['carbon'] or 0, 1)},
    }


# ---------------- 能耗趋势预测 ----------------
def forecast_energy(station=None, horizon=7, history_days=60):
    """线性趋势 + 周内季节性修正的能耗预测，带 95% 置信区间与拟合误差(MAPE)

    station 为空时预测全系统日总能耗；否则预测单站日总能耗。
    """
    horizon = max(1, min(int(horizon), 60))
    conn = get_db(ENERGY_DB)
    if station:
        if not conn.execute('SELECT 1 FROM stations WHERE name=?', (station,)).fetchone():
            conn.close()
            raise ValueError(f'基站不存在：{station}')
        rows = conn.execute('''SELECT stat_date, SUM(daily_energy) AS v
                               FROM energy_records WHERE station_name=? AND daily_energy IS NOT NULL
                               GROUP BY stat_date ORDER BY stat_date''', (station,)).fetchall()
    else:
        rows = conn.execute('''SELECT stat_date, SUM(daily_energy) AS v
                               FROM energy_records WHERE daily_energy IS NOT NULL
                               GROUP BY stat_date ORDER BY stat_date''').fetchall()
    conn.close()

    df = pd.DataFrame([dict(r) for r in rows])
    if len(df) < 10:
        raise ValueError('历史数据不足 10 天，无法进行趋势预测')
    df = df.tail(history_days).reset_index(drop=True)
    df['v'] = df['v'].astype(float)

    x = np.arange(len(df))
    y = df['v'].values
    coef = np.polyfit(x, y, 1)
    trend = np.polyval(coef, x)
    resid = y - trend
    std = float(resid.std(ddof=1)) if len(resid) > 2 else 0.0

    # 周内季节性修正（按残差的星期均值）
    weekday = pd.to_datetime(df['stat_date']).dt.weekday.values
    wd_factor = {}
    for wd in range(7):
        mask = weekday == wd
        wd_factor[wd] = float(resid[mask].mean()) if mask.any() else 0.0

    # 拟合优度（MAPE）
    with np.errstate(divide='ignore', invalid='ignore'):
        mape = np.nanmean(np.abs(resid / np.where(y == 0, np.nan, y))) * 100
    mape = round(float(mape), 2)

    last_date = datetime.strptime(df['stat_date'].iloc[-1], '%Y-%m-%d')
    future_x = np.arange(len(df), len(df) + horizon)
    future_dates = [(last_date + timedelta(days=i + 1)).strftime('%Y-%m-%d')
                    for i in range(horizon)]
    fut_trend = np.polyval(coef, future_x)
    fut_wd = [(datetime.strptime(d, '%Y-%m-%d').weekday()) for d in future_dates]
    fut = [max(0.0, float(fut_trend[i]) + wd_factor[fut_wd[i]]) for i in range(horizon)]

    slope = float(coef[0])
    direction = '上升' if slope > y.mean() * 0.005 else ('下降' if slope < -y.mean() * 0.005 else '平稳')

    return {
        'scope': station or '全系统',
        'method': '线性回归趋势 + 周内季节性修正',
        'sample_days': len(df),
        'slope_kwh_per_day': round(slope, 2),
        'direction': direction,
        'mape_pct': mape,
        'history': [{'date': df['stat_date'].iloc[i], 'value': round(float(y[i]), 2)}
                    for i in range(len(df))],
        'forecast': [{'date': future_dates[i],
                      'value': round(fut[i], 2),
                      'lower': round(max(0.0, fut[i] - 1.96 * std), 2),
                      'upper': round(fut[i] + 1.96 * std, 2)} for i in range(horizon)],
    }


# ---------------- 统计异常检测 ----------------
def detect_statistical_anomalies(method='zscore', threshold=3.0, days=45, min_samples=10):
    """基于统计分布的异常检测（独立于基线阈值规则）

    method=zscore：|x-μ|/σ > threshold 判定异常（threshold 默认 3，即 3σ）
    method=iqr   ：超出 Q1/Q3 ± threshold×IQR 判定异常（threshold 默认 1.5）
    method=mad   ：稳健 Z 分数 0.6745×|x-median|/MAD > threshold（对异常段污染更鲁棒）
    days 默认取全量 45 天：窗口过短会使异常段污染基线，降低检出灵敏度。
    返回逐条异常明细及严重程度，可用于交叉验证规则阈值标红结果。
    """
    if method not in ('zscore', 'iqr', 'mad'):
        raise ValueError('method 仅支持 zscore、iqr 或 mad')
    threshold = float(threshold)
    if not (0 < threshold < 10):
        raise ValueError('threshold 需在 0~10 之间')

    conn = get_db(ENERGY_DB)
    start = _window_start(conn, days)
    sql = '''SELECT r.id, r.station_name, s.station_type, s.scenario, r.device_type,
                    r.stat_date, r.daily_energy, r.electricity
             FROM energy_records r JOIN stations s ON s.name=r.station_name
             WHERE r.daily_energy IS NOT NULL'''
    params = []
    if start:
        sql += ' AND r.stat_date>=?'
        params.append(start)
    df = pd.read_sql_query(sql, conn, params=params)
    conn.close()
    if df.empty:
        return {'method': method, 'threshold': threshold, 'days': days,
                'scanned_series': 0, 'flagged': 0, 'data': []}

    results = []
    scanned = 0
    for (name, dev), grp in df.groupby(['station_name', 'device_type']):
        if len(grp) < min_samples:
            continue
        scanned += 1
        vals = grp['daily_energy'].astype(float)
        if method == 'zscore':
            mean, std = vals.mean(), vals.std(ddof=0)
            if std <= 0:
                continue
            score = (vals - mean).abs() / std
            flag = score > threshold
            center = mean
        elif method == 'iqr':
            q1, q3 = vals.quantile(0.25), vals.quantile(0.75)
            iqr = q3 - q1
            if iqr <= 0:
                continue
            upper, lower = q3 + threshold * iqr, q1 - threshold * iqr
            flag = (vals > upper) | (vals < lower)
            score = pd.Series(0.0, index=vals.index)
            score[vals > upper] = (vals[vals > upper] - upper) / iqr
            score[vals < lower] = (lower - vals[vals < lower]) / iqr
            center = vals.median()
        else:  # mad 稳健 Z 分数
            med = vals.median()
            mad = (vals - med).abs().median()
            if mad <= 0:
                continue
            score = 0.6745 * (vals - med).abs() / mad
            flag = score > threshold
            center = med

        for idx in flag[flag].index:
            row = grp.loc[idx]
            v = float(row['daily_energy'])
            s = float(score.loc[idx])
            level = 'critical' if s >= threshold * 1.5 else 'warning'
            results.append({
                'record_id': int(row['id']),
                'station_name': name,
                'station_type': row['station_type'],
                'scenario': row['scenario'],
                'device_type': dev,
                'stat_date': row['stat_date'],
                'daily_energy': round(v, 2),
                'center_value': round(float(center), 2),
                'score': round(s, 2),
                'direction': '偏高' if v >= float(center) else '偏低',
                'level': level,
                'method': method,
            })

    results.sort(key=lambda r: -r['score'])
    return {'method': method, 'threshold': threshold, 'days': days,
            'window_start': start, 'scanned_series': scanned,
            'flagged': len(results), 'data': results[:200]}


# ---------------- 单站 360 画像 ----------------
def station_profile(name, days=30):
    """单站全景画像：档案、能耗结构、能效、异常、告警、改造与推荐策略"""
    conn = get_db(ENERGY_DB)
    st = conn.execute('SELECT * FROM stations WHERE name=?', (name,)).fetchone()
    if not st:
        conn.close()
        raise ValueError(f'基站不存在：{name}')
    start = _window_start(conn, days)
    wf, params = ('r.stat_date>=?', [start]) if start else ('1=1', [])

    summary = conn.execute(f'''SELECT COUNT(*) AS records,
                                      COALESCE(SUM(r.electricity),0) AS total_kwh,
                                      ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                      ROUND(AVG(r.traffic),2) AS avg_traffic,
                                      ROUND(AVG(r.efficiency),4) AS avg_efficiency,
                                      COALESCE(SUM(r.is_abnormal),0) AS abnormal_records,
                                      MIN(r.stat_date) AS date_from, MAX(r.stat_date) AS date_to
                               FROM energy_records r
                               WHERE r.station_name=? AND {wf}''', [name] + params).fetchone()

    devices = conn.execute(f'''SELECT r.device_type,
                                      ROUND(SUM(r.electricity),1) AS total_kwh,
                                      ROUND(AVG(r.daily_energy),2) AS avg_daily,
                                      ROUND(AVG(r.efficiency),4) AS avg_efficiency
                               FROM energy_records r
                               WHERE r.station_name=? AND {wf}
                               GROUP BY r.device_type ORDER BY total_kwh DESC''',
                           [name] + params).fetchall()

    trend_rows = conn.execute('''SELECT stat_date, ROUND(SUM(daily_energy),2) AS v
                                 FROM energy_records WHERE station_name=?
                                 GROUP BY stat_date ORDER BY stat_date DESC LIMIT ?''',
                              (name, max(int(days), 10))).fetchall()
    trend = [{'date': r['stat_date'], 'value': r['v']} for r in reversed(trend_rows)]

    abnormal = [dict(r) for r in conn.execute('''SELECT r.id, r.stat_date, r.device_type,
                        r.daily_energy, r.reviewed, r.review_reason
                    FROM energy_records r WHERE r.station_name=? AND r.is_abnormal=1
                    ORDER BY r.stat_date DESC LIMIT 20''', (name,)).fetchall()]

    alerts = [dict(r) for r in conn.execute('''SELECT id, alert_type, level, title, status, created_at
                    FROM alerts WHERE station_name=? ORDER BY created_at DESC LIMIT 10''',
                                            (name,)).fetchall()]

    trackings = [dict(r) for r in conn.execute('''SELECT id, measure_type, implement_date,
                        est_rate, actual_rate, actual_saving, status
                    FROM trackings WHERE station_name=? ORDER BY implement_date DESC''',
                                              (name,)).fetchall()]

    baseline = [dict(r) for r in conn.execute('''SELECT device_type, avg_daily, median_daily,
                        p75_daily, avg_efficiency, sample_count
                    FROM baselines WHERE station_type=? AND scenario=?''',
                                              (st['station_type'], st['scenario'])).fetchall()]
    conn.close()

    # 推荐策略（延迟导入，避免循环依赖）
    try:
        from modules.strategy import recommend_for
        rec = recommend_for(name)
    except Exception:
        rec = None

    return {
        'station': dict(st),
        'window_days': days,
        'summary': dict(summary),
        'devices': [dict(r) for r in devices],
        'trend': trend,
        'abnormal_records': abnormal,
        'alerts': alerts,
        'trackings': trackings,
        'baseline': baseline,
        'recommendation': rec,
    }
