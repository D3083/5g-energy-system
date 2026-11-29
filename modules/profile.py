# -*- coding: utf-8 -*-
"""能耗特征画像 — 按站型×设备类型×场景构建能耗基线，输出特征指标"""
import time

import pandas as pd
from flask import Blueprint, jsonify, render_template, session

from database import ENERGY_DB, get_db, log_op, now_str
from modules.auth import login_required

bp = Blueprint('profile', __name__)


def rebuild_baselines():
    """基于energy_records JOIN stations，按站型×设备×场景聚合生成基线表"""
    conn = get_db(ENERGY_DB)
    df = pd.read_sql_query('''SELECT s.station_type, s.scenario, r.device_type,
                                     r.daily_energy, r.efficiency
                              FROM energy_records r JOIN stations s ON s.name=r.station_name
                              WHERE r.daily_energy IS NOT NULL''', conn)
    conn.close()
    if df.empty:
        return 0

    def p75(x):
        return x.quantile(0.75)

    g = df.groupby(['station_type', 'device_type', 'scenario'])
    agg = g.agg(avg_daily=('daily_energy', 'mean'),
                median_daily=('daily_energy', 'median'),
                p75_daily=('daily_energy', p75),
                avg_efficiency=('efficiency', 'mean'),
                sample_count=('daily_energy', 'count')).reset_index()

    conn = get_db(ENERGY_DB)
    conn.execute('DELETE FROM baselines')
    for _, r in agg.iterrows():
        conn.execute('''INSERT INTO baselines(station_type,device_type,scenario,
                        avg_daily,median_daily,p75_daily,avg_efficiency,sample_count,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?)''',
                     (r['station_type'], r['device_type'], r['scenario'],
                      round(r['avg_daily'], 2), round(r['median_daily'], 2),
                      round(r['p75_daily'], 2),
                      round(r['avg_efficiency'], 4) if pd.notna(r['avg_efficiency']) else None,
                      int(r['sample_count']), now_str()))
    conn.commit()
    conn.close()
    return len(agg)


def refresh_abnormal_flags():
    """基线更新后重新标记所有记录异常状态（批量单连接）"""
    from modules.data_import import reflag_all
    return reflag_all()


@bp.route('/profile')
@login_required
def page():
    return render_template('profile.html')


@bp.route('/api/profile/rebuild', methods=['POST'])
@login_required
def rebuild():
    t0 = time.time()
    groups = rebuild_baselines()
    flagged = refresh_abnormal_flags()
    cost = round(time.time() - t0, 2)
    log_op(session['username'], session['role'], '特征画像', '重建基线',
           f'生成{groups}组基线，重标{flagged}条记录，耗时{cost}s')
    return jsonify({'ok': True, 'msg': f'基线重建完成：{groups}组画像，重标{flagged}条记录，耗时{cost}s'})


def build_profile():
    """基线画像列表 + 各组特征（纯函数，供页面与 API 复用）"""
    conn = get_db(ENERGY_DB)
    baselines = [dict(r) for r in conn.execute(
        'SELECT * FROM baselines ORDER BY station_type,device_type,scenario').fetchall()]

    df = pd.read_sql_query('''SELECT s.station_type, s.scenario, r.device_type,
                                     r.stat_date, r.daily_energy
                              FROM energy_records r JOIN stations s ON s.name=r.station_name
                              WHERE r.daily_energy IS NOT NULL''', conn)
    conn.close()

    features = []
    if not df.empty:
        df['month'] = df['stat_date'].str.slice(0, 7)
        for (st, sc, dt_), grp in df.groupby(['station_type', 'scenario', 'device_type']):
            total = grp['daily_energy'].sum()
            if total <= 0:
                continue
            # 高峰日（前25%天数）与低谷日（后25%天数）能耗占比
            s_sorted = grp.sort_values('daily_energy', ascending=False)
            k = max(1, int(len(s_sorted) * 0.25))
            high_ratio = round(s_sorted.head(k)['daily_energy'].sum() / total * 100, 1)
            low_ratio = round(s_sorted.tail(k)['daily_energy'].sum() / total * 100, 1)
            # 月度能耗曲线
            month_curve = grp.groupby('month')['daily_energy'].sum().round(1)
            features.append({'station_type': st, 'scenario': sc, 'device_type': dt_,
                             'high_ratio': high_ratio, 'low_ratio': low_ratio,
                             'months': list(month_curve.index),
                             'month_values': list(month_curve.values)})

    return {'baselines': baselines, 'features': features}


@bp.route('/api/profile')
@login_required
def api_profile():
    """基线画像列表 + 各组特征（高峰日/低谷日占比、月度曲线）"""
    return jsonify({'ok': True, **build_profile()})
