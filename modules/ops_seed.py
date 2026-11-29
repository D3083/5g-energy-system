# -*- coding: utf-8 -*-
"""南宁城区通信运维社会日历 — 生成贴近民生的运维/保障事件，供时间线展示"""
import random
from datetime import date, datetime, timedelta

from database import ENERGY_DB, get_db, now_str

# 重大活动/民生保障节点（按公历月日，覆盖广西·南宁实际节庆与保障任务）
KEY_EVENTS = [
    ((1, 1), '元旦假期通信保障', '重大保障', '重点保障·民生', 3),
    ((4, 14), '壮族三月三假期保障', '重大保障', '重点保障·文旅', 3),
    ((5, 1), '五一假期商圈高话务保障', '重大保障', '高影响·商业', 5),
    ((6, 7), '高考考点通信保障', '重大保障', '重点保障·教育', 3),
    ((6, 24), '中考考点通信保障', '重大保障', '重点保障·教育', 3),
    ((9, 1), '秋季开学季高校网络保障', '重大保障', '重点保障·教育', 7),
    ((9, 17), '中国—东盟博览会通信保障', '重大保障', '重点保障·国际会展', 5),
    ((10, 1), '国庆黄金周保障', '重大保障', '重点保障·文旅', 7),
    ((10, 15), '环广西公路自行车赛保障', '重大保障', '重点保障·赛事', 5),
    ((12, 7), '南宁国际马拉松保障', '重大保障', '重点保障·赛事', 3),
]
# 月度例行
MONTHLY = [
    (1, '电费抄表与账单核对', '电费结算', '民生·用电', 0),
    (10, '基站电费缴费截止', '电费结算', '民生·用电', 0),
    (15, '空调滤网清洗与机房巡检', '巡检维护', '民生·网络质量', 0),
    (25, '铁塔共享资源结算', '电费结算', '生产·企业', 0),
]
OPS_COLORS = {
    '重大保障': '#7c5cd6', '应急保障': '#e64545', '计划停电': '#e08a1e',
    '投诉工单': '#e07a9a', '电费结算': '#4da3ff', '巡检维护': '#34a06f',
}


def _stations(conn, scenario=None, limit=3):
    sql = 'SELECT station_name, district, area, address FROM station_meta'
    args = []
    if scenario:
        sql += ' WHERE station_name IN (SELECT name FROM stations WHERE scenario=?)'
        args.append(scenario)
    sql += ' ORDER BY RANDOM() LIMIT ?'
    args.append(limit)
    return conn.execute(sql, args).fetchall()


def seed_ops_events(days_back=180, days_fwd=30, force=False):
    """生成近半年 + 未来一月的南宁城区运维社会事件（幂等）"""
    conn = get_db(ENERGY_DB)
    exist = conn.execute('SELECT COUNT(*) FROM ops_events').fetchone()[0]
    if exist and not force:
        conn.close()
        return 0
    if force:
        conn.execute('DELETE FROM ops_events')
    rnd = random.Random(20261110)
    today = date.today()
    rows = []

    # 1) 重大活动保障（按日期落在窗口内则生成）
    for (m, d), title, etype, tag, span in KEY_EVENTS:
        for year in (today.year - 1, today.year, today.year + 1):
            try:
                ev = date(year, m, d)
            except ValueError:
                continue
            if not (today - timedelta(days=days_back) <= ev <= today + timedelta(days=days_fwd)):
                continue
            st = conn.execute('''SELECT station_name, district, area, address FROM station_meta
                ORDER BY RANDOM() LIMIT 1''').fetchone()
            status = '已完成' if ev < today else ('进行中' if ev == today else '待开展')
            rows.append((ev.isoformat(), etype, title, st['station_name'] if st else '',
                         '全市' , tag, rnd.randint(8000, 26000),
                         f"{title}（持续{span}天）：重点区域基站 7×24 小时值守，负载均衡与应急通信车预置，"
                         f"保障期间零重大投诉。责任单位：南宁分公司网络运营中心。", status))

    # 2) 月度例行（抄表/缴费/巡检/共享结算）
    cur = date(today.year, today.month, 1)
    for i in range(7):
        m_ = (cur - timedelta(days=i * 30)).replace(day=1)
        for dd, title, etype, tag, users in MONTHLY:
            try:
                ev = m_.replace(day=dd)
            except ValueError:
                continue
            if not (today - timedelta(days=days_back) <= ev <= today + timedelta(days=days_fwd)):
                continue
            status = '已完成' if ev < today else ('进行中' if ev == today else '待开展')
            rows.append((ev.isoformat(), etype, title, '', '全市', tag, users,
                         f"{ev.strftime('%Y年%m月')}{title}，覆盖全市 132 个基站，"
                         f"由能耗管理平台自动生成台账并与供电局账单核对。", status))

    # 3) 计划停电检修（每月 2 次，按城区轮换）
    districts = ['青秀区', '兴宁区', '江南区', '西乡塘区', '良庆区', '邕宁区', '武鸣区']
    for i in range(6):
        m_ = (today.replace(day=1) - timedelta(days=i * 30)).replace(day=1)
        for k in range(2):
            ev = m_ + timedelta(days=9 + k * 12)
            if not (today - timedelta(days=days_back) <= ev <= today + timedelta(days=days_fwd)):
                continue
            dist = districts[(i * 2 + k) % len(districts)]
            st = conn.execute('''SELECT station_name, district, area, address FROM station_meta
                WHERE district=? ORDER BY RANDOM() LIMIT 1''', (dist,)).fetchone()
            if not st:
                continue
            users = rnd.randint(600, 2400)
            status = '已完成' if ev < today else ('进行中' if ev == today else '待开展')
            rows.append((ev.isoformat(), '计划停电', f"{dist}计划停电检修（提前48小时公告）",
                         st['station_name'], st['district'], '民生·居民', users,
                         f"供电局计划停电检修：{st['station_name']}（{st['area']}）启用蓄电池与油机备电，"
                         f"预计影响约{users}户，已提前通过短信/公众号公告，未产生有效投诉。", status))

    # 4) 居民投诉工单（集中在住宅区站点）
    for i in range(5):
        ev = today - timedelta(days=rnd.randint(5, days_back - 10))
        st = _stations(conn, '住宅区', 1)
        if not st:
            continue
        st = st[0]
        users = rnd.randint(300, 1200)
        kinds = ['夜间网速慢', '信号弱覆盖', '电费异常疑虑', '机房噪声']
        kind = kinds[i % len(kinds)]
        rows.append((ev.isoformat(), '投诉工单', f"居民投诉：{kind}", st['station_name'],
                     st['district'], '民生·居民', users,
                     f"12345 热线转办：{st['station_name']}周边居民反映{kind}，"
                     f"运维人员 24 小时内上门核查并优化，回访满意度 100%。", '已解决'))

    # 5) 高温/台风应急保障（7-9 月）
    for year in (today.year - 1, today.year):
        for m, d, t in ((7, 20, '高温橙色预警'), (8, 12, '台风“木兰”防御')):
            try:
                ev = date(year, m, d)
            except ValueError:
                continue
            if not (today - timedelta(days=days_back) <= ev <= today + timedelta(days=days_fwd)):
                continue
            status = '已完成' if ev < today else ('进行中' if ev == today else '待开展')
            rows.append((ev.isoformat(), '应急保障', f"{t}应急通信保障", '',
                         '全市', '重点保障·应急', rnd.randint(15000, 40000),
                         f"南宁市发布{t}，启动Ⅲ级应急响应：机房空调降温、油机加满、"
                         f"重点站点双路由核查，保障期间网络运行平稳。", status))

    conn.executemany('''INSERT INTO ops_events(event_date,event_type,title,station_name,scope,
        social_tag,impact_users,detail,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                     [r + (now_str(),) for r in rows])
    conn.commit()
    conn.close()
    return len(rows)


if __name__ == '__main__':
    print('生成运维社会事件:', seed_ops_events(force=True))
