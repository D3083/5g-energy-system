# -*- coding: utf-8 -*-
"""数据库层：admin.db(普通用户) / su_admin.db(管理员) / energy.db(业务数据)"""
import os
import sqlite3
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, 'data')
ADMIN_DB = os.path.join(DATA_DIR, 'admin.db')
SU_ADMIN_DB = os.path.join(DATA_DIR, 'su_admin.db')
ENERGY_DB = os.path.join(DATA_DIR, 'energy.db')
DOWN_DIR = os.path.join(BASE_DIR, 'down_data')

DEFAULT_CONFIG = {
    'baseline_threshold': '0.2',    # 高于基线比例阈值（默认20%判为异常）
    'mom_threshold': '0.1',         # 环比增幅阈值
    'low_threshold': '0.15',        # 低于基线比例阈值（判偏低/退服）
    'zscore_threshold': '3.0',      # Z-Score 判定阈值
    'price': '0.75',                # 综合电价 元/kWh（广西一般工商业）
    'carbon_factor': '0.5703',      # 碳排放因子 kg CO2/kWh（全国电网平均）
    'track_days': '30',             # 节能改造成效跟踪天数N
    'export_path': '',              # 报表导出路径（空=默认down_data）
    # ---------- 分时电价（广西一般工商业 1-10kV 参考） ----------
    'peak_price': '1.28',           # 峰段电价
    'flat_price': '0.78',           # 平段电价
    'valley_price': '0.36',         # 谷段电价
    'peak_ratio': '0.32',           # 峰段用电占比
    'flat_ratio': '0.48',           # 平段用电占比
    'valley_ratio': '0.20',         # 谷段用电占比
    'demand_price': '38',           # 需量电价 元/kVA/月
    'pf_target': '0.90',            # 功率因数考核标准
    'pf_penalty': '0.015',          # 功率因数每低0.01的罚金比例
    'om_cost_station': '420',       # 单站月度运维成本 元
    'site_rent': '1500',            # 单站月度场地/铁塔租费 元
    # ---------- 社会成本参数（民生/治理视角） ----------
    'carbon_price': '60',           # 碳价 元/吨CO2（全国碳市场参考）
    'outage_hours_year': '8',       # 单站年均停电时长 小时（影响居民通信）
    'outage_loss_per_user': '0.6',  # 停电每小时每户社会损失 元/户·小时
    'complaint_rate': '2.5',        # 每万用户月投诉件数
    'complaint_cost': '120',        # 单件投诉处理成本 元
    'sla_penalty': '500',           # 严重告警超时违约金 元/单
    'key_event_times': '6',         # 年度重大活动/应急保障次数
    'key_event_cost': '200',        # 单站单次保障成本 元
    'renewable_ratio': '0.15',      # 绿电占比（降低碳排）
    # ---------- 成本核算参数 ----------
    'labor_cost': '1500',           # 单次改造人工成本 元/站
    'equipment_life': '5',          # 节能设备寿命 年
    'depreciation_rate': '0.2',     # 年折旧率
    'discount_rate': '0.04',        # 折现率（年化）
    'maintenance_rate': '0.05',     # 年维护成本率（相对于设备原值）
    # ---------- 开放 API 参数 ----------
    'api_rate_limit': '120',        # 单个密钥每分钟请求上限（0=不限制）
    # ---------- 数据集版本 ----------
    'data_version': '',             # 数据集版本标记（nanning-v1）
    'data_source': '',              # 数据来源文件
}


def now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def get_db(path=ENERGY_DB):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(DOWN_DIR, exist_ok=True)
    from werkzeug.security import generate_password_hash

    # ---------- 普通用户库 admin.db ----------
    conn = get_db(ADMIN_DB)
    conn.execute('''CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        duty TEXT DEFAULT '',
        status TEXT DEFAULT 'active',    -- active=启用 disabled=停用
        last_login TEXT,
        created_at TEXT)''')
    # 兼容旧库：自动补列
    try: conn.execute('ALTER TABLE users ADD COLUMN status TEXT DEFAULT "active"')
    except Exception: pass
    try: conn.execute('ALTER TABLE users ADD COLUMN last_login TEXT')
    except Exception: pass
    conn.commit()
    conn.close()

    # ---------- 管理员库 su_admin.db ----------
    conn = get_db(SU_ADMIN_DB)
    conn.execute('''CREATE TABLE IF NOT EXISTS admins(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT)''')
    for su in ('su_1', 'su_2'):
        if not conn.execute('SELECT 1 FROM admins WHERE username=?', (su,)).fetchone():
            conn.execute('INSERT INTO admins(username,password_hash,created_at) VALUES(?,?,?)',
                         (su, generate_password_hash('123456'), now_str()))
    conn.commit()
    conn.close()

    # ---------- 业务库 energy.db ----------
    conn = get_db(ENERGY_DB)
    conn.executescript('''
    CREATE TABLE IF NOT EXISTS stations(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        station_type TEXT NOT NULL,     -- 站型：宏站/室分/分布式皮基站
        scenario TEXT NOT NULL,         -- 场景：商圈/高校/交通枢纽/住宅区/工业园区/旅游景区
        district TEXT DEFAULT '',       -- 所属城区（南宁：青秀/兴宁/江南/西乡塘/良庆/邕宁/武鸣）
        address TEXT DEFAULT '');       -- 站址地址

    CREATE TABLE IF NOT EXISTS energy_records(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        station_name TEXT NOT NULL,
        stat_date TEXT NOT NULL,        -- 统一YYYY-MM-DD（月度数据为当月1日）
        period TEXT DEFAULT 'day',      -- day=日数据 month=月数据
        electricity REAL NOT NULL,      -- 用电量 kWh
        device_type TEXT NOT NULL,      -- 设备类型：基带单元/射频单元/配套设备
        traffic REAL,                   -- 话务量 erl（可选）
        daily_energy REAL,              -- 日均能耗 kWh（自动计算）
        efficiency REAL,                -- 能效比=用电量/话务量（自动计算）
        is_abnormal INTEGER DEFAULT 0,  -- 异常标红标记
        reviewed INTEGER DEFAULT 0,     -- 复核标记
        review_time TEXT,
        review_reason TEXT,             -- 复核时填写的原因说明
        created_at TEXT,
        UNIQUE(station_name, stat_date, device_type));

    CREATE TABLE IF NOT EXISTS baselines(
        station_type TEXT NOT NULL,
        device_type TEXT NOT NULL,
        scenario TEXT NOT NULL,
        avg_daily REAL, median_daily REAL, p75_daily REAL,
        avg_efficiency REAL, sample_count INTEGER, updated_at TEXT,
        PRIMARY KEY(station_type, device_type, scenario));

    CREATE TABLE IF NOT EXISTS strategies(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,             -- 策略名称：符号关断/载波关断/深度休眠/通道关断
        station_type TEXT DEFAULT '*',  -- 适用站型（*为全部）
        scenario TEXT DEFAULT '*',      -- 适用场景（*为全部）
        load_condition TEXT DEFAULT '*',-- 适用负荷条件：低负荷/中负荷/高负荷/*
        saving_min REAL, saving_max REAL,   -- 节电率参考区间(小数)
        investment REAL DEFAULT 0,      -- 设备改造投资估算（元，0=按站型估算）
        advice TEXT DEFAULT '',
        created_at TEXT);

    CREATE TABLE IF NOT EXISTS trackings(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        station_name TEXT NOT NULL,
        measure_type TEXT NOT NULL,     -- 节能措施类型
        implement_date TEXT NOT NULL,   -- 实施日期
        est_rate REAL,                  -- 预估节电率
        before_energy REAL, after_energy REAL,  -- 实施前/后N天平均日能耗
        actual_rate REAL,               -- 实际节电率
        actual_saving REAL,             -- 实际节电量 kWh
        carbon REAL,                    -- 碳减排量 kg CO2
        status TEXT DEFAULT '待计算',
        created_at TEXT);

    CREATE TABLE IF NOT EXISTS operation_logs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT, role TEXT, module TEXT, action TEXT, detail TEXT, created_at TEXT);

    CREATE TABLE IF NOT EXISTS config(
        key TEXT PRIMARY KEY, value TEXT);

    CREATE TABLE IF NOT EXISTS alerts(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        record_id INTEGER,                 -- 关联 energy_records.id
        station_name TEXT NOT NULL,
        station_type TEXT,
        scenario TEXT,
        device_type TEXT,
        alert_type TEXT NOT NULL,          -- 异常类型：基线偏离/环比激增/能效偏低/其他
        level TEXT DEFAULT 'warning',      -- 严重程度：info/warning/critical
        title TEXT NOT NULL,
        detail TEXT,
        status TEXT DEFAULT 'pending',     -- pending待处理/processing处理中/resolved已解决/ignored已忽略
        assignee TEXT,                     -- 指派处理人
        strategy_id INTEGER,               -- 关联节能策略（处理方案）
        tracking_id INTEGER,               -- 关联改造跟踪（处理结果）
        created_at TEXT,
        updated_at TEXT);

    CREATE TABLE IF NOT EXISTS api_tokens(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,                -- 密钥名称/用途说明
        token_hash TEXT UNIQUE NOT NULL,   -- SHA-256（不存明文）
        prefix TEXT,                       -- 密钥前缀，用于列表识别
        owner TEXT NOT NULL,               -- 归属账号
        role TEXT DEFAULT 'user',          -- user/admin（决定接口权限）
        status TEXT DEFAULT 'active',      -- active/revoked
        created_at TEXT,
        last_used TEXT,
        expires_at TEXT);                  -- 到期日期 YYYY-MM-DD，空=长期有效

    CREATE TABLE IF NOT EXISTS api_access_logs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_name TEXT, owner TEXT, method TEXT, path TEXT,
        status_code INTEGER, ip TEXT, cost_ms INTEGER, created_at TEXT);

    CREATE TABLE IF NOT EXISTS api_endpoints(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_key TEXT UNIQUE NOT NULL,   -- 规范化键："GET /api/v1/records/{}"
        method TEXT NOT NULL,
        path TEXT NOT NULL,              -- 展示路径：/records/{id}
        module TEXT NOT NULL,            -- 业务分组
        summary TEXT DEFAULT '',
        min_role TEXT DEFAULT 'user',    -- 最低角色：user/admin
        enabled INTEGER DEFAULT 1,       -- 1启用 0停用
        sort_no INTEGER DEFAULT 0,
        updated_at TEXT);

    CREATE TABLE IF NOT EXISTS user_stations(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,          -- 关联 admin.db 的 users.username
        station_name TEXT NOT NULL,      -- 关联 energy.db 的 stations.name
        granted_by TEXT,                 -- 授权操作人
        created_at TEXT,
        UNIQUE(username, station_name));

    CREATE TABLE IF NOT EXISTS user_preferences(
        username TEXT PRIMARY KEY,
        display_name TEXT DEFAULT '',
        duty TEXT DEFAULT '',
        default_days INTEGER DEFAULT 30,
        notify_level TEXT DEFAULT 'warning',  -- info/warning/critical
        updated_at TEXT);

    CREATE TABLE IF NOT EXISTS station_meta(
        station_name TEXT PRIMARY KEY,   -- 站点扩展台账
        district TEXT, area TEXT, address TEXT,
        longitude REAL, latitude REAL,
        vendor TEXT, bbu_model TEXT, aau_model TEXT,
        nr_cell_ids TEXT,                -- 该站的小区标识（NRDUCellId，逗号分隔）
        cell_count INTEGER,
        night_ratio REAL,                -- 夜间(0-6点)业务量占比
        avg_prb REAL, peak_prb REAL,     -- 平均/峰值 PRB 利用率(%)
        bbu_temp REAL,                   -- BBU 单板温度(℃)
        power_factor REAL,               -- 功率因数
        contracted_kva REAL,             -- 合同容量 kVA
        monthly_gb INTEGER,              -- 月均流量 GB
        install_year INTEGER, has_ac INTEGER, rated_power_kw REAL);

    CREATE TABLE IF NOT EXISTS saving_actions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        station_name TEXT NOT NULL,
        alert_id INTEGER,                -- 来源告警
        strategy TEXT,                   -- 策略名称
        mml_type TEXT,                   -- MML 节能类型
        stage TEXT DEFAULT '已生成',      -- 已生成/已审核/脚本已下发/跟踪中/已闭环/已回滚
        decision TEXT,                   -- 判定依据(JSON)
        script TEXT,                     -- 下发的 MML 脚本
        rollback_script TEXT,            -- 回滚脚本
        est_rate REAL, est_saving REAL,  -- 预估节电率/节电量
        actual_rate REAL, actual_saving REAL,
        risk TEXT, owner TEXT,
        created_at TEXT, updated_at TEXT);

    CREATE TABLE IF NOT EXISTS cost_snapshots(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot_date TEXT,
        station_count INTEGER, total_kwh REAL,
        energy_cost REAL, demand_cost REAL, pf_cost REAL,
        om_cost REAL, rent_cost REAL, total_cost REAL,
        total_gb REAL, cost_per_gb REAL,
        saving_kwh REAL, saving_amount REAL, carbon_saved REAL,
        social_cost REAL, comprehensive_cost REAL, comprehensive_cost_per_gb REAL,
        created_at TEXT);

    CREATE TABLE IF NOT EXISTS ops_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_date TEXT, event_type TEXT, title TEXT,
        station_name TEXT DEFAULT '', scope TEXT DEFAULT '',
        social_tag TEXT DEFAULT '', impact_users INTEGER DEFAULT 0,
        detail TEXT DEFAULT '', status TEXT DEFAULT '已完成',
        created_at TEXT);

    CREATE TABLE IF NOT EXISTS ai_provider(
        id INTEGER PRIMARY KEY CHECK(id=1),     -- 单行配置：系统只接一个大模型服务
        provider TEXT DEFAULT 'deepseek',       -- deepseek / custom（OpenAI 兼容）
        base_url TEXT DEFAULT 'https://api.deepseek.com',
        api_key TEXT DEFAULT '',                -- 明文仅用于本地调用，页面展示脱敏
        model TEXT DEFAULT 'deepseek-chat',
        temperature REAL DEFAULT 0.6,
        max_tokens INTEGER DEFAULT 800,
        enabled INTEGER DEFAULT 0,              -- 1=AI 小助手走大模型
        updated_by TEXT DEFAULT '',
        updated_at TEXT,
        last_test_at TEXT, last_test_ok INTEGER, last_test_msg TEXT DEFAULT '',
        call_count INTEGER DEFAULT 0,           -- 累计成功调用
        fail_count INTEGER DEFAULT 0,           -- 累计失败调用
        last_call_at TEXT, last_error TEXT DEFAULT '');
    ''' )
    conn.execute('INSERT OR IGNORE INTO ai_provider(id) VALUES(1)')
    # 兼容旧库补列
    try: conn.execute('ALTER TABLE energy_records ADD COLUMN review_reason TEXT')
    except Exception: pass
    for table, cols in (
        ('stations', [('district','TEXT DEFAULT ""'),('address','TEXT DEFAULT ""')]),
        ('alerts', [('record_id','INTEGER'),('station_name','TEXT'),('station_type','TEXT'),
                    ('scenario','TEXT'),('device_type','TEXT'),('alert_type','TEXT DEFAULT ""'),
                    ('level','TEXT DEFAULT "warning"'),('title','TEXT'),('detail','TEXT'),
                    ('status','TEXT DEFAULT "pending"'),('assignee','TEXT'),('strategy_id','INTEGER'),
                    ('tracking_id','INTEGER'),('created_at','TEXT'),('updated_at','TEXT')]),
        ('users', [('status','TEXT DEFAULT "active"'),('last_login','TEXT')]),
        ('strategies', [('investment','REAL DEFAULT 0')]),
        ('api_tokens', [('source','TEXT DEFAULT "admin"'),('created_by','TEXT')]),
        ('cost_snapshots', [('social_cost','REAL'),('comprehensive_cost','REAL'),
                            ('comprehensive_cost_per_gb','REAL')]),
    ):
        for col, typ in cols:
            try: conn.execute(f'ALTER TABLE {table} ADD COLUMN {col} {typ}')
            except Exception: pass
    for k, v in DEFAULT_CONFIG.items():
        conn.execute('INSERT OR IGNORE INTO config(key,value) VALUES(?,?)', (k, v))
    conn.commit()
    conn.close()


# ---------------- 配置读写 ----------------
def get_config(key, default=''):
    conn = get_db(ENERGY_DB)
    row = conn.execute('SELECT value FROM config WHERE key=?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else default


def get_config_float(key, default=0.0):
    try:
        return float(get_config(key, str(default)))
    except (TypeError, ValueError):
        return default


def get_config_int(key, default=0):
    try:
        return int(float(get_config(key, str(default))))
    except (TypeError, ValueError):
        return default


def set_config(key, value):
    conn = get_db(ENERGY_DB)
    conn.execute('INSERT INTO config(key,value) VALUES(?,?) '
                 'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))
    conn.commit()
    conn.close()


# ---------------- 操作日志 ----------------
def log_op(username, role, module, action, detail=''):
    conn = get_db(ENERGY_DB)
    conn.execute('INSERT INTO operation_logs(username,role,module,action,detail,created_at) '
                 'VALUES(?,?,?,?,?,?)', (username, role, module, action, detail, now_str()))
    conn.commit()
    conn.close()
