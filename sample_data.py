# -*- coding: utf-8 -*-
"""示例数据生成：≥100个5G基站、≥5000条能耗记录，3类站型×5类场景，含少量异常站点。
数据模型与站名取材自题目12参考资料（B-数据与字段参考）：
  - 《5G网络规划与建设》：AAU/BBU/配套功耗构成，S111宏站典型功耗≤3600W、峰值≤4500W
  - 《南宁市共和分局/畅春湖模块局/虎邱分局（BBU过热整治）方案》：真实局站名与
    "空调老旧制冷不足→BBU过热→能耗异常偏高→竖装迁移/风道/空调整治"工程案例
  - 《波束场景优化提升5G分流案例》：节能关断与波束场景（分流比/感知）的权衡
"""
import random
from datetime import date, timedelta

from database import get_db, ENERGY_DB, now_str

STATION_TYPES = ['宏站', '室分', '分布式皮基站']
SCENARIOS = ['商圈', '高校', '交通枢纽', '住宅区', '工业园区']
# 设备类型对应5G基站功耗构成：基带单元=BBU(如中兴V9200/华为BBU5900)、
# 射频单元=AAU/RRU(如中兴A9611)、配套设备=电源(DCPD)/空调/机柜等
DEVICE_TYPES = ['基带单元', '射频单元', '配套设备']

# 各站型基础日功耗(kWh)与话务量(erl)大致范围
# 宏站口径对齐《5G网络规划与建设》S111站型：典型功耗≤3600W → 3.6kW×24h≈86.4kWh/日
BASE_POWER = {'宏站': (60, 95), '室分': (18, 35), '分布式皮基站': (8, 18)}
BASE_TRAFFIC = {'宏站': (150, 500), '室分': (40, 180), '分布式皮基站': (10, 80)}
# 功耗构成（射频单元AAU为耗能主体，基带单元BBU次之，配套含电源/空调）
DEVICE_SHARE = {'基带单元': 0.28, '射频单元': 0.57, '配套设备': 0.15}
SCENARIO_FACTOR = {'商圈': 1.25, '高校': 1.0, '交通枢纽': 1.35, '住宅区': 0.85, '工业园区': 1.1}

# 真实局站/小区名（取自参考资料中的南宁工程案例地名），每场景前2个站采用真实命名
REAL_SITES = ['南宁市共和分局', '南宁市畅春湖模块局', '南宁市虎邱分局', '南宁市望州路135号',
              '大嘉汇', '广福汽车', '虎邱一里', '大鸡村路', '中海雍翠峰', '虎邱东路']
# BBU过热整治原型站（取自参考资料）：空调老旧/冷气泄露→散热不良→BBU过热(单板温度70~83℃)
# 能耗特征：基带单元(BBU)与配套设备(空调满载)能耗持续偏高
OVERHEAT_KEYWORDS = ['虎邱', '共和', '畅春湖']
OVERHEAT_FACTOR = {'基带单元': 1.30, '射频单元': 1.0, '配套设备': 1.45}

STRATEGY_SEED = [
    ('符号关断', '宏站', '*', '高负荷', 0.03, 0.08,
     '高峰时段按需关断部分符号时隙，适用于话务量持续较高的宏站，对业务感知影响小。'
     '注意与波束场景优化权衡：分流比偏低的小区宜先做波束场景调优（参考望州路案例）再评估关断。'),
    ('载波关断', '*', '商圈', '中负荷', 0.05, 0.12,
     '在话务量回落时段关断部分载波，保留基础覆盖，适用于潮汐效应明显的商圈场景。'),
    ('深度休眠', '*', '住宅区', '低负荷', 0.10, 0.20,
     '夜间长时段无业务时AAU进入深度休眠，最大化节电，适用于夜间低话务的住宅区/室分站点。'),
    ('通道关断', '宏站', '高校', '中负荷', 0.06, 0.15,
     '关闭部分射频通道降低发射功率，适用于有规律的低业务时段（如高校夜间、假期）。'),
    ('深度休眠', '分布式皮基站', '工业园区', '低负荷', 0.12, 0.22,
     '工业园区夜间停工时段小区深度休眠，按作息时间表自动唤醒。'),
    ('载波关断', '室分', '交通枢纽', '中负荷', 0.04, 0.10,
     '交通枢纽夜间班次间隔期关断冗余载波，早晚高峰前自动恢复。'),
    # ---- 工程整治类策略（取自《南宁市BBU过热整治方案》真实案例）----
    ('BBU过热竖装迁移整治', '*', '*', '*', 0.04, 0.10,
     '参考南宁市共和分局/虎邱分局BBU过热整治方案：对单板温度≥70℃的过热BBU，'
     '迁移至竖装综合柜子框并分离风道相反设备，改善散热、降低整机功耗与空调负荷。'),
    ('机房空调温控整治', '*', '*', '*', 0.05, 0.12,
     '参考南宁市畅春湖模块局案例：更换老旧空调、修复门窗冷气泄露，机房温度稳定26℃，'
     '降低配套制冷能耗，同步缓解BBU过热。'),
    ('波束场景优化', '宏站', '商圈', '*', 0.02, 0.06,
     '参考南宁市望州路案例：按楼宇类型配置波束场景（如高层SCENARIO_13改为DEFAULT），'
     '5G流量提升92.5%；与节能关断相互制约，先优化分流再评估关断窗口。'),
]


def seed_stations(conn):
    """生成100个基站：每场景前2个站采用参考资料中的真实南宁局站命名，其余按编号命名。
    返回 (站点数, 过热整治原型站名集合)"""
    count = 0
    overheat = set()
    for s_idx, scenario in enumerate(SCENARIOS):
        for i in range(20):  # 每场景20个 = 100个
            st = STATION_TYPES[i % 3]
            if i < 2:  # 真实局站命名：商圈=共和分局/畅春湖模块局，高校=虎邱分局/望州路…依序取材
                site = REAL_SITES[(s_idx * 2 + i) % len(REAL_SITES)]
                name = f'{site}{st}'
            else:
                name = f'{scenario}{st}{i + 1:03d}号'
            conn.execute('INSERT OR IGNORE INTO stations(name,station_type,scenario) VALUES(?,?,?)',
                         (name, st, scenario))
            count += 1
            if any(k in name for k in OVERHEAT_KEYWORDS):
                overheat.add(name)
    return count, overheat


def seed_records(conn, days=45, overheat=()):
    """生成能耗记录：100站×3设备×45天 = 13500条，含约8%异常偏高站点；
    过热整治原型站（空调老旧/BBU过热）全程基带与配套能耗偏高（取自BBU过热整治案例）；
    前6个基站在节能实施日后能耗按预估节电率下降（配合成效跟踪演示）"""
    stations = conn.execute('SELECT name,station_type,scenario FROM stations ORDER BY id').fetchall()
    rates = [0.07, 0.09, 0.15, 0.10, 0.06, 0.08]  # 与 seed_trackings 措施区间中值对应
    tracked = {s['name']: rates[i] for i, s in enumerate(stations[:6])}
    # 异常站点需避开节能跟踪站，避免异常升高盖过改造后的能耗下降
    abnormal_stations = {s['name'] for s in stations
                         if hash(s['name']) % 100 < 8 and s['name'] not in tracked}
    overheat = set(overheat)
    start = date.today() - timedelta(days=50)  # 记录区间：今天-50天 ~ 今天-6天
    impl_date = date.today() - timedelta(days=28)  # 节能实施日（前后均有数据）
    rows = []
    ts = now_str()
    for s in stations:
        name, stype, scen = s['name'], s['station_type'], s['scenario']
        p_lo, p_hi = BASE_POWER[stype]
        t_lo, t_hi = BASE_TRAFFIC[stype]
        factor = SCENARIO_FACTOR[scen]
        base_daily = random.uniform(p_lo, p_hi) * factor
        is_abn = name in abnormal_stations
        is_overheat = name in overheat
        for d in range(days):
            day = start + timedelta(days=d)
            noise = random.uniform(0.9, 1.1)
            daily = base_daily * noise
            if is_abn and d > days - 15:
                daily *= random.uniform(1.25, 1.45)  # 近15天能耗异常偏高
            if name in tracked and day >= impl_date:
                daily *= (1 - tracked[name])  # 节能改造后能耗下降
            traffic = round(random.uniform(t_lo, t_hi) * factor * noise, 2)
            for dev in DEVICE_TYPES:
                # 过热原型站：BBU散热不良功耗升高、空调老旧满载运行（整治案例特征）
                dev_factor = OVERHEAT_FACTOR[dev] if is_overheat else 1.0
                ele = round(daily * DEVICE_SHARE[dev] * dev_factor, 2)
                tr = round(traffic * (0.55 if dev == '射频单元' else (0.35 if dev == '基带单元' else 0.10)), 2)
                eff = round(ele / tr, 4) if tr > 0 else None
                rows.append((name, day.isoformat(), 'day', ele, dev, tr, ele, eff, ts))
    conn.executemany('''INSERT OR IGNORE INTO energy_records
        (station_name,stat_date,period,electricity,device_type,traffic,daily_energy,efficiency,created_at)
        VALUES(?,?,?,?,?,?,?,?,?)''', rows)
    return len(rows)


def seed_strategies(conn):
    for row in STRATEGY_SEED:
        conn.execute('''INSERT INTO strategies(name,station_type,scenario,load_condition,
            saving_min,saving_max,advice,created_at)
            SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS
            (SELECT 1 FROM strategies WHERE name=? AND station_type=? AND scenario=?)''',
                     (*row, now_str(), row[0], row[1], row[2]))


def seed_trackings(conn):
    """预置节能改造记录：前两条为参考资料中的工程整治措施（BBU过热整治/空调整治），
    其余为软件节能策略，便于成效跟踪/看板演示"""
    if conn.execute('SELECT COUNT(*) c FROM trackings').fetchone()['c'] > 0:
        return
    stations = conn.execute('SELECT name FROM stations ORDER BY id LIMIT 6').fetchall()
    measures = ['BBU过热竖装迁移整治', '机房空调温控整治', '深度休眠', '通道关断', '符号关断', '载波关断']
    rates = [0.07, 0.09, 0.15, 0.10, 0.06, 0.08]
    impl = (date.today() - timedelta(days=28)).isoformat()
    for i, s in enumerate(stations):
        conn.execute('''INSERT INTO trackings(station_name,measure_type,implement_date,est_rate,created_at)
            VALUES(?,?,?,?,?)''', (s['name'], measures[i], impl, rates[i], now_str()))


def refresh_all_trackings():
    """首启时对预置跟踪记录做成效核算"""
    from modules.tracking import compute_tracking
    conn = get_db(ENERGY_DB)
    rows = conn.execute('SELECT * FROM trackings').fetchall()
    for t in rows:
        upd = compute_tracking(t)
        sets = ','.join(f'{k}=?' for k in upd)
        conn.execute(f'UPDATE trackings SET {sets} WHERE id=?', list(upd.values()) + [t['id']])
    conn.commit()
    conn.close()


def run_seed():
    conn = get_db(ENERGY_DB)
    try:
        n_sta = conn.execute('SELECT COUNT(*) c FROM stations').fetchone()['c']
        if n_sta == 0:
            random.seed(2026)
            ns, overheat = seed_stations(conn)
            nr = seed_records(conn, overheat=overheat)
            seed_strategies(conn)
            seed_trackings(conn)
            conn.commit()
            # 首启即完成基线画像、异常标记与成效核算，打开系统即有完整演示数据
            from modules.profile import rebuild_baselines, refresh_abnormal_flags
            rebuild_baselines()
            refresh_abnormal_flags()
            refresh_all_trackings()
            return ns, nr
        return 0, 0
    finally:
        conn.close()


if __name__ == '__main__':
    from database import init_db
    init_db()
    print('seeded:', run_seed())
