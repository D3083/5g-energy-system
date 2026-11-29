# -*- coding: utf-8 -*-
"""南宁城区 5G 基站真实化数据集生成器

功能：
1. 按南宁市 6 个城区（青秀/兴宁/江南/西乡塘/良庆/邕宁/武鸣）真实地名生成 120+ 基站；
2. 依据 5G 基站功耗构成（BBU/AAU/空调电源配套）与场景作息，生成 90 天日粒度能耗；
3. 注入贴近现网的异常形态：散热劣化、设备突增、退服/计量偏低、流量下滑能效恶化；
4. 输出独立数据库文件到桌面《南宁城区5G基站能耗数据库.db》；
5. 自动对接系统 energy.db（stations/station_meta/energy_records/trackings），
   并触发基线重建、异常标记、告警生成、成效核算，形成数据闭环。

命令行：
    python -m modules.nanning_data           # 生成并导入（幂等）
    python -m modules.nanning_data --force   # 强制重建
    python -m modules.nanning_data --export-only  # 仅导出桌面库
"""
import math
import os
import random
import sqlite3
import sys
from datetime import date, datetime, timedelta

from database import ENERGY_DB, get_db, now_str, set_config

# ---------------- 城区与真实地名 ----------------
# (城区, 片区/地名, 场景, 站址数)
AREA_PLAN = [
    ('青秀区', '民族大道', '商圈', 7), ('青秀区', '万象城', '商圈', 5),
    ('青秀区', '南宁东站', '交通枢纽', 6), ('青秀区', '东盟商务区', '商圈', 4),
    ('青秀区', '金湖广场', '商圈', 4), ('青秀区', '凤岭北', '住宅区', 6),
    ('青秀区', '青秀山', '旅游景区', 4), ('青秀区', '广西医科大学', '高校', 4),
    ('兴宁区', '朝阳广场', '商圈', 6), ('兴宁区', '中山路', '商圈', 4),
    ('兴宁区', '南宁火车站', '交通枢纽', 5), ('兴宁区', '望州路', '住宅区', 4),
    ('兴宁区', '虎邱', '住宅区', 4), ('兴宁区', '人民公园', '住宅区', 3),
    ('江南区', '江南万达', '商圈', 5), ('江南区', '白沙大道', '住宅区', 4),
    ('江南区', '亭洪路', '工业园区', 4),
    ('西乡塘区', '广西大学', '高校', 6), ('西乡塘区', '相思湖', '高校', 4),
    ('西乡塘区', '高新区', '工业园区', 6), ('西乡塘区', '安吉', '住宅区', 4),
    ('西乡塘区', '明秀路', '住宅区', 3),
    ('良庆区', '五象总部基地', '商圈', 6), ('良庆区', '广西体育中心', '交通枢纽', 4),
    ('良庆区', '蟠龙', '住宅区', 4),
    ('邕宁区', '龙岗', '住宅区', 4), ('邕宁区', '蒲庙', '工业园区', 3),
    ('武鸣区', '武鸣大学城', '高校', 5), ('武鸣区', '东盟经开区', '工业园区', 4),
]

DISTRICT_CENTER = {
    '青秀区': (108.382, 22.818), '兴宁区': (108.320, 22.830),
    '江南区': (108.283, 22.760), '西乡塘区': (108.293, 22.852),
    '良庆区': (108.393, 22.740), '邕宁区': (108.487, 22.758),
    '武鸣区': (108.277, 23.158),
}

# 场景画像：能耗系数 / 夜间业务占比 / 周末系数
SCENARIO_PROFILE = {
    '商圈':     {'factor': 1.28, 'night': (0.10, 0.18), 'weekend': 1.18, 'prb': (35, 70)},
    '高校':     {'factor': 1.02, 'night': (0.08, 0.16), 'weekend': 0.84, 'prb': (28, 60)},
    '交通枢纽': {'factor': 1.35, 'night': (0.12, 0.22), 'weekend': 1.05, 'prb': (40, 75)},
    '住宅区':   {'factor': 0.86, 'night': (0.22, 0.34), 'weekend': 1.06, 'prb': (18, 45)},
    '工业园区': {'factor': 1.12, 'night': (0.28, 0.45), 'weekend': 0.55, 'prb': (15, 40)},
    '旅游景区': {'factor': 0.95, 'night': (0.10, 0.20), 'weekend': 1.32, 'prb': (22, 50)},
}

DEVICE_TYPES = ['基带单元', '射频单元', '配套设备']
DEVICE_SHARE = {'基带单元': 0.26, '射频单元': 0.58, '配套设备': 0.16}

BASE_POWER = {'宏站': (58, 96), '室分': (16, 33), '分布式皮基站': (6, 14)}
BASE_TRAFFIC = {'宏站': (160, 480), '室分': (40, 150), '分布式皮基站': (10, 55)}
CONTRACTED_KVA = {'宏站': 20, '室分': 10, '分布式皮基站': 5}
RATED_KW = {'宏站': 3.6, '室分': 1.2, '分布式皮基站': 0.5}

MML_STRATEGY_NAMES = ['深度休眠', '载波关断', '通道关断', '符号关断', '波束场景优化']

DESKTOP_DB = os.path.join(os.path.expanduser('~'), 'Desktop', '南宁城区5G基站能耗数据库.db')


def _station_type(i):
    return '宏站' if i % 3 == 0 else ('室分' if i % 3 == 1 else '分布式皮基站')


def build_stations(seed=20261105):
    """生成基站清单与扩展台账（坐标/型号/夜间占比/PRB/温度/合同容量/月流量）"""
    rnd = random.Random(seed)
    stations, metas = [], {}
    idx = 0
    for district, area, scenario, count in AREA_PLAN:
        lon0, lat0 = DISTRICT_CENTER[district]
        prof = SCENARIO_PROFILE[scenario]
        for i in range(count):
            stype = _station_type(i)
            area_short = area[2:] if area.startswith('南宁') else area
            name = f'南宁{district[:2]}{area_short}{stype}{i + 1:02d}号'
            cell_ids = [1000 + idx * 3 + k for k in range(3)]
            night = round(rnd.uniform(*prof['night']), 3)
            prb = round(rnd.uniform(*prof['prb']), 1)
            meta = {
                'station_name': name, 'district': district, 'area': area,
                'address': f'{district}{area}{rnd.randint(1, 288)}号',
                'longitude': round(lon0 + rnd.uniform(-0.035, 0.035), 6),
                'latitude': round(lat0 + rnd.uniform(-0.030, 0.030), 6),
                'vendor': rnd.choice(['华为', '华为', '中兴']),
                'bbu_model': rnd.choice(['BBU5900', 'BBU5900', 'V9200']),
                'aau_model': rnd.choice(['AAU5613', 'AAU5636', 'A9611A']),
                'nr_cell_ids': ','.join(str(c) for c in cell_ids),
                'cell_count': 3 if stype == '宏站' else (2 if stype == '室分' else 1),
                'night_ratio': night,
                'avg_prb': prb,
                'peak_prb': round(min(95, prb * rnd.uniform(1.6, 2.1)), 1),
                'bbu_temp': round(rnd.uniform(42, 58), 1),
                'power_factor': round(rnd.uniform(0.88, 0.97), 2),
                'contracted_kva': CONTRACTED_KVA[stype],
                'monthly_gb': int(rnd.uniform(1600, 3400) if stype == '宏站'
                                  else (rnd.uniform(500, 1400) if stype == '室分'
                                        else rnd.uniform(120, 480))),
                'install_year': rnd.choice([2019, 2020, 2021, 2022, 2023]),
                'has_ac': 1 if stype != '分布式皮基站' else 0,
                'rated_power_kw': RATED_KW[stype],
            }
            stations.append({'name': name, 'station_type': stype, 'scenario': scenario})
            metas[name] = meta
            idx += 1
    return stations, metas


def build_records(stations, metas, days=90, seed=20261105):
    """生成 90 天日粒度能耗记录（站×设备×日），并注入四类现网异常形态"""
    rnd = random.Random(seed + 1)
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)

    names = [s['name'] for s in stations]
    # 注入异常的站点（确定性抽样，避免与节能跟踪站冲突）
    overheat = set(rnd.sample(names, 10))                 # 散热劣化：配套/基带持续偏高
    surge = set(rnd.sample([n for n in names if n not in overheat], 6))  # 设备突增
    decline = set(rnd.sample([n for n in names if n not in overheat | surge], 4))  # 偏低
    eff_decay = set(rnd.sample([n for n in names if n not in overheat | surge | decline], 6))
    tracked = {n: rnd.uniform(0.07, 0.15) for n in rnd.sample(
        [n for n in names if n not in overheat | surge], 8)}

    rows = []
    ts = now_str()
    for s in stations:
        name, stype, scen = s['name'], s['station_type'], s['scenario']
        prof = SCENARIO_PROFILE[scen]
        p_lo, p_hi = BASE_POWER[stype]
        base_daily = rnd.uniform(p_lo, p_hi) * prof['factor']
        t_lo, t_hi = BASE_TRAFFIC[stype]
        base_traffic = rnd.uniform(t_lo, t_hi)
        impl_off = days - 32  # 节能实施日（前后都有数据）

        for d in range(days):
            day = start + timedelta(days=d)
            resid = 1 - (days - 1 - d) / (days - 1)  # 0→1 越新越大
            # 周规律
            wk = prof['weekend'] if day.weekday() >= 5 else 1.0
            # 季节（夏季空调负荷）
            season = 1 + 0.10 * math.sin((d + 25) / days * math.pi)
            noise = rnd.uniform(0.94, 1.06)
            daily = base_daily * wk * season * noise
            traffic = base_traffic * wk * noise * rnd.uniform(0.92, 1.08)

            if name in overheat and resid > 0.62:
                daily *= 1.12 + 0.18 * resid      # 逐日恶化
            if name in surge and resid > 0.86:
                daily *= rnd.uniform(1.45, 1.65)
            if name in decline and resid > 0.76:
                daily *= 0.74
            if name in eff_decay and resid > 0.55:
                traffic *= 0.62                    # 流量下滑，能耗不变 → 能效恶化
            if name in tracked and d >= impl_off:
                daily *= (1 - tracked[name])       # 措施生效
            if name in tracked and d < impl_off:
                pass

            for dev in DEVICE_TYPES:
                share = DEVICE_SHARE[dev]
                if dev == '配套设备' and day.month in (6, 7, 8, 9):
                    share *= 1.10
                ele = round(daily * share, 2)
                tr = round(traffic * (0.35 if dev == '基带单元' else
                                      (0.55 if dev == '射频单元' else 0.10)), 2)
                eff = round(ele / tr, 4) if tr > 0 else None
                rows.append((name, day.isoformat(), 'day', ele, dev, tr, ele, eff, ts))

    return rows, {'overheat': sorted(overheat), 'surge': sorted(surge),
                  'decline': sorted(decline), 'eff_decay': sorted(eff_decay),
                  'tracked': {k: round(v, 4) for k, v in tracked.items()},
                  'date_from': start.isoformat(), 'date_to': end.isoformat()}


def _baselines(conn):
    """按 站型×设备×场景 聚合基线（独立桌面库使用）"""
    return conn.execute('''
        SELECT s.station_type, r.device_type, s.scenario,
               ROUND(AVG(r.daily_energy),2) avg_daily,
               ROUND(AVG(r.efficiency),4) avg_efficiency,
               COUNT(*) sample_count
        FROM energy_records r JOIN stations s ON s.name=r.station_name
        GROUP BY s.station_type, r.device_type, s.scenario''').fetchall()


SCHEMA = '''
CREATE TABLE stations(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    station_type TEXT NOT NULL,
    scenario TEXT NOT NULL,
    district TEXT, address TEXT);

CREATE TABLE station_meta(
    station_name TEXT PRIMARY KEY,
    district TEXT, area TEXT, address TEXT,
    longitude REAL, latitude REAL,
    vendor TEXT, bbu_model TEXT, aau_model TEXT,
    nr_cell_ids TEXT, cell_count INTEGER,
    night_ratio REAL, avg_prb REAL, peak_prb REAL,
    bbu_temp REAL, power_factor REAL,
    contracted_kva REAL, monthly_gb INTEGER,
    install_year INTEGER, has_ac INTEGER, rated_power_kw REAL);

CREATE TABLE energy_records(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_name TEXT NOT NULL,
    stat_date TEXT NOT NULL,
    period TEXT DEFAULT 'day',
    electricity REAL NOT NULL,
    device_type TEXT NOT NULL,
    traffic REAL, daily_energy REAL, efficiency REAL,
    is_abnormal INTEGER DEFAULT 0,
    reviewed INTEGER DEFAULT 0,
    review_time TEXT, review_reason TEXT, created_at TEXT,
    UNIQUE(station_name, stat_date, device_type));

CREATE TABLE baselines(
    station_type TEXT NOT NULL, device_type TEXT NOT NULL, scenario TEXT NOT NULL,
    avg_daily REAL, median_daily REAL, p75_daily REAL,
    avg_efficiency REAL, sample_count INTEGER, updated_at TEXT,
    PRIMARY KEY(station_type, device_type, scenario));

CREATE TABLE trackings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_name TEXT NOT NULL, measure_type TEXT NOT NULL,
    implement_date TEXT NOT NULL, est_rate REAL,
    before_energy REAL, after_energy REAL, actual_rate REAL,
    actual_saving REAL, carbon REAL, status TEXT DEFAULT '待计算', created_at TEXT);

CREATE TABLE config(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE dataset_info(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX idx_records_station_date ON energy_records(station_name, stat_date);
CREATE INDEX idx_records_date ON energy_records(stat_date);
'''


def export_desktop_db(stations, metas, rows, info, path=DESKTOP_DB):
    """导出独立数据库文件到桌面（可直接用 SQLite 工具打开）"""
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for s in stations:
        e = metas[s['name']]
        conn.execute('INSERT INTO stations(name,station_type,scenario,district,address) VALUES(?,?,?,?,?)',
                     (s['name'], s['station_type'], s['scenario'], e['district'], e['address']))
        conn.execute('''INSERT INTO station_meta VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (e['station_name'], e['district'], e['area'], e['address'],
                      e['longitude'], e['latitude'], e['vendor'], e['bbu_model'], e['aau_model'],
                      e['nr_cell_ids'], e['cell_count'], e['night_ratio'], e['avg_prb'],
                      e['peak_prb'], e['bbu_temp'], e['power_factor'], e['contracted_kva'],
                      e['monthly_gb'], e['install_year'], e['has_ac'], e['rated_power_kw']))
    conn.executemany('''INSERT OR IGNORE INTO energy_records
        (station_name,stat_date,period,electricity,device_type,traffic,daily_energy,efficiency,created_at)
        VALUES(?,?,?,?,?,?,?,?,?)''', rows)
    for r in _baselines(conn):
        conn.execute('''INSERT OR REPLACE INTO baselines
                        (station_type,device_type,scenario,avg_daily,median_daily,p75_daily,
                         avg_efficiency,sample_count,updated_at) VALUES(?,?,?,?,?,?,?,?,?)''',
                     (r[0], r[1], r[2], r[3], r[3], r[3], r[4], r[5], now_str()))
    cfg = {'price': '0.75', 'peak_price': '1.28', 'flat_price': '0.78', 'valley_price': '0.36',
           'peak_ratio': '0.32', 'flat_ratio': '0.48', 'valley_ratio': '0.20',
           'demand_price': '38', 'carbon_factor': '0.5703'}
    for k, v in cfg.items():
        conn.execute('INSERT OR REPLACE INTO config VALUES(?,?)', (k, v))
    # 预置节能改造跟踪（与系统一致：8 个已评估样本，体现成效核算）
    measures = ['深度休眠', '载波关断', '通道关断', '符号关断',
                '波束场景优化', '机房空调温控整治', 'BBU过热竖装迁移整治', '深度休眠']
    impl = (date.today() - timedelta(days=32)).isoformat()
    for i, (n, rate) in enumerate(info['tracked'].items()):
        avg = conn.execute('''SELECT AVG(day_total) FROM (
            SELECT stat_date, SUM(daily_energy) AS day_total FROM energy_records
            WHERE station_name=? GROUP BY stat_date)''', (n,)).fetchone()[0] or 0
        saving = round(avg * 30 * rate, 1)
        conn.execute('''INSERT INTO trackings(station_name,measure_type,implement_date,est_rate,
            before_energy,after_energy,actual_rate,actual_saving,carbon,status,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                     (n, measures[i % len(measures)], impl, rate, round(avg, 1),
                      round(avg * (1 - rate), 1), rate, saving,
                      round(saving * 0.5703, 1), '已评估', now_str()))
    for k, v in info.items():
        conn.execute('INSERT OR REPLACE INTO dataset_info VALUES(?,?)', (k, str(v)))
    conn.commit()
    conn.close()
    return path


def import_to_system(stations, metas, rows, info):
    """把南宁数据集写入系统 energy.db，并重建基线/异常/告警/跟踪（数据对接）"""
    conn = get_db(ENERGY_DB)
    for t in ('energy_records', 'alerts', 'trackings', 'baselines', 'stations', 'saving_actions'):
        conn.execute(f'DELETE FROM {t}')
    conn.execute('DELETE FROM station_meta')
    conn.commit()

    for s in stations:
        e = metas[s['name']]
        conn.execute('INSERT INTO stations(name,station_type,scenario,district,address) VALUES(?,?,?,?,?)',
                     (s['name'], s['station_type'], s['scenario'], e['district'], e['address']))
        conn.execute('''INSERT OR REPLACE INTO station_meta VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                     (e['station_name'], e['district'], e['area'], e['address'],
                      e['longitude'], e['latitude'], e['vendor'], e['bbu_model'], e['aau_model'],
                      e['nr_cell_ids'], e['cell_count'], e['night_ratio'], e['avg_prb'],
                      e['peak_prb'], e['bbu_temp'], e['power_factor'], e['contracted_kva'],
                      e['monthly_gb'], e['install_year'], e['has_ac'], e['rated_power_kw']))
    conn.executemany('''INSERT OR IGNORE INTO energy_records
        (station_name,stat_date,period,electricity,device_type,traffic,daily_energy,efficiency,created_at)
        VALUES(?,?,?,?,?,?,?,?,?)''', rows)

    # 预置节能改造跟踪（与策略库措施同名，便于效果核算联动）
    impl = (date.today() - timedelta(days=32)).isoformat()
    measures = ['深度休眠', '载波关断', '通道关断', '符号关断',
                '波束场景优化', '机房空调温控整治', 'BBU过热竖装迁移整治', '深度休眠']
    for i, (n, rate) in enumerate(info['tracked'].items()):
        conn.execute('''INSERT INTO trackings(station_name,measure_type,implement_date,est_rate,created_at)
                        VALUES(?,?,?,?,?)''', (n, measures[i % len(measures)], impl, rate, now_str()))
    conn.commit()
    conn.close()

    # 自动闭环：基线 → 异常标记 → 告警 → 成效核算
    from modules.profile import rebuild_baselines, refresh_abnormal_flags
    from modules.tracking import compute_tracking
    groups = rebuild_baselines()
    flagged = refresh_abnormal_flags()
    try:
        from modules.alerts import api_generate_alert_for_records
        api_generate_alert_for_records()
    except Exception:
        pass
    c = get_db(ENERGY_DB)
    for t in c.execute('SELECT * FROM trackings').fetchall():
        upd = compute_tracking(t)
        sets = ','.join(f'{k}=?' for k in upd)
        c.execute(f'UPDATE trackings SET {sets} WHERE id=?', list(upd.values()) + [t['id']])
    # 历史节能动作归档：已评估改造 → 已闭环动作（保留历史闭环记录）
    for tr in c.execute("SELECT * FROM trackings WHERE status='已评估'").fetchall():
        est_rate = tr['est_rate'] or 0
        act_rate, act_saving = tr['actual_rate'], tr['actual_saving']
        est_saving = (round(act_saving * est_rate / act_rate, 1)
                      if (act_saving and act_rate) else act_saving)
        c.execute('''INSERT INTO saving_actions(station_name,strategy,mml_type,stage,decision,
            script,rollback_script,est_rate,est_saving,actual_rate,actual_saving,risk,owner,
            created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                  (tr['station_name'], tr['measure_type'], '', '已结案',
                   '历史节能措施（成效已评估，自动归档）', '', '',
                   est_rate, est_saving, act_rate, act_saving,
                   '低', 'system', now_str(), now_str()))
        # 对应历史工单：异常→告警→措施→成效核验→已解决（完整历史闭环）
        st = c.execute('SELECT station_type,scenario FROM stations WHERE name=?',
                       (tr['station_name'],)).fetchone()
        if st:
            c.execute('''INSERT INTO alerts(record_id,station_name,station_type,scenario,
                device_type,alert_type,level,title,detail,status,assignee,strategy_id,
                tracking_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                      (None, tr['station_name'], st['station_type'], st['scenario'], 'BBU',
                       '历史工单', 'warning',
                       f"{tr['station_name']} {tr['measure_type']} 改造前能耗偏离基线（已结案）",
                       (f"实施日期{tr['implement_date']}，改造前日均{tr['before_energy']} kWh → "
                        f"改造后{tr['after_energy']} kWh，实际节电率"
                        f"{(act_rate or 0) * 100:.1f}%，已通过成效跟踪核验并归档。"),
                       'resolved', 'system', None, tr['id'],
                       f"{tr['implement_date']} 09:00:00",
                       f"{tr['implement_date']} 15:00:00"))
    # 告警时间分布：按真实工单积压情况回填创建时间（部分超 SLA，便于体现服务考核）
    rnd = random.Random(20261110)
    sla_h = {'critical': 4, 'warning': 24, 'info': 72}
    for a in c.execute("SELECT id,level FROM alerts WHERE status='pending'").fetchall():
        lim = sla_h.get(a['level'], 24)
        p = rnd.random()
        if p < 0.30:
            hours = lim * rnd.uniform(1.2, 2.6)      # 已超时
        elif p < 0.55:
            hours = lim * rnd.uniform(0.82, 0.98)    # 即将超时
        else:
            hours = rnd.uniform(1, lim * 0.5)        # 正常
        ts = (datetime.now() - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')
        c.execute('UPDATE alerts SET created_at=?, updated_at=? WHERE id=?',
                  (ts, now_str(), a['id']))
    # 闭环一致性：未处理告警去重 + 改造已评估站点自动归档
    c.execute('''DELETE FROM alerts WHERE status='pending' AND id NOT IN (
        SELECT MAX(id) FROM alerts WHERE status='pending'
        GROUP BY station_name, device_type, alert_type)''')
    c.execute('''UPDATE alerts SET status='resolved', updated_at=?
        WHERE status IN ('pending','processing') AND station_name IN (
            SELECT station_name FROM trackings WHERE status='已评估')''', (now_str(),))
    c.commit()
    c.close()
    set_config('data_version', 'nanning-v1')
    set_config('data_source', DESKTOP_DB)
    return {'baseline_groups': groups, 'flagged_records': flagged}


def ensure_nanning_data(force=False, export_only=False):
    """系统启动/手动调用入口：生成数据、导出桌面库、对接业务库（幂等）"""
    from database import get_config
    if not force and not export_only and get_config('data_version', '') == 'nanning-v1':
        return {'skipped': True}

    stations, metas = build_stations()
    rows, info = build_records(stations, metas)
    info.update({'generated_at': now_str(), 'station_count': len(stations),
                 'record_count': len(rows), 'days': 90,
                 'districts': '、'.join(sorted({s for s in DISTRICT_CENTER})),
                 'scenarios': '、'.join(sorted(SCENARIO_PROFILE)),
                 'note': '数据依据5G基站功耗构成与南宁城区场景作息建模，用于教学演示'})
    path = export_desktop_db(stations, metas, rows, info)
    result = {'desktop_db': path, 'stations': len(stations), 'records': len(rows),
              'info': info}
    if not export_only:
        result.update(import_to_system(stations, metas, rows, info))
    return result


if __name__ == '__main__':
    from database import init_db
    init_db()
    force = '--force' in sys.argv
    export_only = '--export-only' in sys.argv
    r = ensure_nanning_data(force=force, export_only=export_only)
    print('生成结果：')
    for k, v in r.items():
        if k == 'info':
            continue
        print(f'  {k}: {v}')
