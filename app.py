# -*- coding: utf-8 -*-
"""基于Python的5G基站能耗特征分析与节能降耗智能决策系统 — Flask入口"""
#
import numpy as np
from flask import Flask
from flask.json.provider import DefaultJSONProvider

from database import init_db
from sample_data import run_seed


class NumpyJSONProvider(DefaultJSONProvider):
    """让pandas聚合产生的numpy标量可被jsonify序列化"""
    @staticmethod
    def default(obj):
        if isinstance(obj, np.generic):
            return obj.item()
        return DefaultJSONProvider.default(obj)


def create_app():
    app = Flask(__name__)
    app.secret_key = '5g-energy-2026-secret'
    app.config['MAX_CONTENT_LENGTH'] = 32 * 1024 * 1024  # 上传文件≤32MB
    app.json = NumpyJSONProvider(app)

    init_db()
    run_seed()  # 数据库为空时自动生成示例数据（100基站/7500条记录）

    # 南宁城区真实化数据集：首次运行自动生成桌面库并对接系统（幂等，仅执行一次）
    try:
        from modules.nanning_data import ensure_nanning_data
        ensure_nanning_data()
    except Exception as exc:  # 数据生成失败不阻断系统启动
        print(f'[nanning] 数据集初始化跳过：{exc}')

    # 运维社会日历（重大保障/计划停电/投诉工单/电费结算），幂等
    try:
        from modules.ops_seed import seed_ops_events
        seed_ops_events()
    except Exception as exc:
        print(f'[ops] 运维日历初始化跳过：{exc}')

    from modules.auth import bp as auth_bp
    from modules.data_import import bp as import_bp
    from modules.records import bp as records_bp
    from modules.profile import bp as profile_bp
    from modules.anomaly import bp as anomaly_bp
    from modules.strategy import bp as strategy_bp
    from modules.tracking import bp as tracking_bp
    from modules.statistics import bp as stats_bp
    from modules.dashboard import bp as dash_bp
    from modules.reports import bp as reports_bp
    from modules.alerts import bp as alerts_bp
    from modules.timeline import bp as timeline_bp
    from modules.cost import bp as cost_bp
    from modules.api_v1 import bp as api_bp, docs_bp as api_docs_bp
    from modules.api_assistant import bp as assistant_bp
    from modules.api_console import bp as console_bp
    from modules.ai_provider import bp as ai_provider_bp
    from modules.api_registry import sync_endpoints

    for b in (auth_bp, import_bp, records_bp, profile_bp, anomaly_bp,
              strategy_bp, tracking_bp, stats_bp, dash_bp, reports_bp, alerts_bp,
              timeline_bp, cost_bp, api_bp, api_docs_bp,
              assistant_bp, console_bp, ai_provider_bp):
        app.register_blueprint(b)

    sync_endpoints()  # 接口注册表播种（新增接口自动补登记，保留管理员改动）
    try:
        from modules.cost import snapshot_costs
        from database import get_db, ENERGY_DB
        conn = get_db(ENERGY_DB)
        n = conn.execute('SELECT COUNT(*) FROM cost_snapshots').fetchone()[0]
        conn.close()
        if not n:
            snapshot_costs()
    except Exception as exc:
        print(f'[cost] 初始快照跳过：{exc}')
    return app


if __name__ == '__main__':
    create_app().run(host='127.0.0.1', port=5000, debug=False)
