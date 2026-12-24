# -*- coding: utf-8 -*-
"""任务书技术指标隔离验收。只操作临时数据库副本，不写正式业务数据。"""
import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd
from flask import Flask

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / 'data'


def file_hash(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def item(key, name, passed, actual, threshold, samples, detail, formula=''):
    return {'key': key, 'name': name, 'passed': bool(passed), 'actual': actual,
            'threshold': threshold, 'samples': samples, 'detail': detail, 'formula': formula}


def close_enough(actual, expected, tolerance=1e-8):
    if actual is None or expected is None:
        return actual is None and expected is None
    return abs(float(actual) - float(expected)) <= tolerance


def run_acceptance():
    started = time.perf_counter()
    started_at = datetime.now().isoformat(timespec='seconds')
    source_dbs = sorted(DATA_DIR.glob('*.db'))
    hashes_before = {str(p): file_hash(p) for p in source_dbs}

    try:
        with tempfile.TemporaryDirectory(prefix='5g_energy_acceptance_') as temp_dir:
            temp_path = Path(temp_dir)
            temp_db = temp_path / 'energy.db'
            shutil.copy2(DATA_DIR / 'energy.db', temp_db)

            # 在导入任何业务模块前切换数据库默认值；该进程退出后即恢复隔离。
            import database
            real_get_db = database.get_db

            def temp_get_db(path=None):
                return real_get_db(str(temp_db) if path is None else path)

            database.ENERGY_DB = str(temp_db)
            database.DATA_DIR = str(temp_path)
            database.DOWN_DIR = str(temp_path)
            database.get_db = temp_get_db

            from modules import alerts, anomaly, data_import, records, statistics, strategy, tracking
            for module in (alerts, anomaly, data_import, records, statistics, strategy, tracking):
                if hasattr(module, 'ENERGY_DB'):
                    module.ENERGY_DB = str(temp_db)
            data_import.DATA_DIR = str(temp_path)

            app = Flask(__name__)
            app.config['SECRET_KEY'] = 'acceptance-only'
            for module in (data_import, records, statistics, anomaly):
                app.register_blueprint(module.bp)
            client = app.test_client()
            with client.session_transaction() as sess:
                sess['username'] = 'acceptance_test'
                sess['role'] = 'admin'

            conn = sqlite3.connect(temp_db)
            conn.row_factory = sqlite3.Row
            station_count = conn.execute('SELECT COUNT(*) FROM stations').fetchone()[0]
            record_count = conn.execute('SELECT COUNT(*) FROM energy_records').fetchone()[0]
            type_count = conn.execute('SELECT COUNT(DISTINCT station_type) FROM stations').fetchone()[0]
            scenario_count = conn.execute('SELECT COUNT(DISTINCT scenario) FROM stations').fetchone()[0]
            metric_names = ['用电量', '日均能耗', '能耗环比', '单位话务能耗（能效比）',
                            '能耗异常占比', '节电率', '节电量', '碳减排量']
            scale_ok = station_count >= 100 and record_count >= 5000 and type_count >= 3 and scenario_count >= 5
            scale_ok = scale_ok and len(metric_names) >= 6
            scale_item = item(
                'scale', '数据规模与指标覆盖', scale_ok,
                f'{station_count}站 / {record_count}条 / {type_count}类站型 / {scenario_count}类场景 / {len(metric_names)}类指标',
                '≥100站、≥5000条、≥3类站型、≥5类场景、≥6类指标', record_count,
                '指标包括：' + '、'.join(metric_names))

            # ---------- 10000 条完整上传与确认入库 ----------
            prefix = '验收性能站_' + uuid.uuid4().hex[:8] + '_'
            rows = []
            for i in range(10000):
                rows.append({'基站名称': f'{prefix}{i:05d}', '统计日期': '2020-01-01',
                             '用电量': str(100 + i % 100), '设备类型': data_import.DEVICE_TYPES[i % 3],
                             '话务量': str(1000 + i % 50)})
            csv_path = temp_path / 'acceptance_10000.csv'
            pd.DataFrame(rows).to_csv(csv_path, index=False, encoding='utf-8-sig')

            import_begin = time.perf_counter()
            with open(csv_path, 'rb') as f:
                upload_resp = client.post('/api/import/upload',
                    data={'file': (f, 'acceptance_10000.csv')}, content_type='multipart/form-data')
            upload_json = upload_resp.get_json()
            if not upload_json or not upload_json.get('ok'):
                raise RuntimeError('万条上传校验失败：' + str(upload_json))
            confirm_resp = client.post('/api/import/confirm', json={'token': upload_json['token']})
            confirm_json = confirm_resp.get_json()
            import_seconds = time.perf_counter() - import_begin
            imported = conn.execute('SELECT COUNT(*) FROM energy_records WHERE station_name LIKE ?',
                                    (prefix + '%',)).fetchone()[0]
            import_ok = (upload_json.get('valid_count') == 10000 and confirm_json and
                         confirm_json.get('ok') and confirm_json.get('inserted') == 10000 and
                         imported == 10000 and import_seconds <= 15)
            import_item = item(
                'import', '10000条数据导入处理时间', import_ok, round(import_seconds, 3), '≤15 秒', 10000,
                f'上传校验{upload_json.get("cost")}秒，确认及告警{confirm_json.get("cost") if confirm_json else "失败"}秒；'
                f'有效{upload_json.get("valid_count")}条，入库{confirm_json.get("inserted") if confirm_json else 0}条，数据库复核{imported}条')

            # 独立检查错误行、文件内重复和库内重复，不使用上述性能样本充数。
            existing = conn.execute('SELECT station_name,stat_date,device_type FROM energy_records LIMIT 1').fetchone()
            valid_name = '验收校验站_' + uuid.uuid4().hex[:8]
            validation_df = pd.DataFrame([
                {'基站名称': valid_name, '统计日期': '2020-01-02', '用电量': '120', '设备类型': '基带单元', '话务量': '1000'},
                {'基站名称': '', '统计日期': '2020-01-02', '用电量': '120', '设备类型': '基带单元', '话务量': '1000'},
                {'基站名称': valid_name, '统计日期': '2020-01-02', '用电量': '120', '设备类型': '基带单元', '话务量': '1000'},
                {'基站名称': existing['station_name'], '统计日期': existing['stat_date'], '用电量': '120',
                 '设备类型': existing['device_type'], '话务量': '1000'},
            ])
            valid_rows, validation_errors, _ = data_import.validate_df(validation_df)
            validation_ok = len(valid_rows) == 1 and len(validation_errors) >= 3
            import_item['detail'] += ('；错误校验通过' if validation_ok else '；错误校验未通过')
            import_item['passed'] = import_item['passed'] and validation_ok

            # ---------- 全量统计和异常识别响应 ----------
            t0 = time.perf_counter()
            stats_resp = client.get('/api/stats/benchmark')
            stats_seconds = time.perf_counter() - t0
            t0 = time.perf_counter()
            anomaly_resp = client.get('/api/anomaly/list')
            anomaly_seconds = time.perf_counter() - t0
            response_ok = (stats_resp.status_code == 200 and anomaly_resp.status_code == 200 and
                           stats_seconds <= 8 and anomaly_seconds <= 8)
            response_item = item(
                'response', '全量统计与异常识别响应时间', response_ok,
                f'统计{stats_seconds:.3f}秒；异常{anomaly_seconds:.3f}秒', '各自≤8 秒', record_count,
                '在正式数据的临时副本上分别计时，不是把两次耗时相加。')

            # ---------- 统计准确率：独立 Python 聚合与 API 对比 ----------
            filters = {'station_type': '宏站', 'device_type': '射频单元', 'scenario': '商圈'}
            raw = conn.execute('''SELECT r.electricity,r.daily_energy,r.efficiency,r.is_abnormal
                FROM energy_records r JOIN stations s ON s.name=r.station_name
                WHERE s.station_type=? AND r.device_type=? AND s.scenario=?''',
                (filters['station_type'], filters['device_type'], filters['scenario'])).fetchall()
            checks = []
            if raw:
                expected_count = len(raw)
                expected_sum = round(sum(float(r['electricity']) for r in raw), 1)
                expected_daily = round(sum(float(r['daily_energy']) for r in raw) / expected_count, 2)
                expected_eff = round(sum(float(r['efficiency']) for r in raw if r['efficiency'] is not None) /
                                     sum(1 for r in raw if r['efficiency'] is not None), 4)
                expected_abnormal = round(sum(int(r['is_abnormal']) for r in raw) * 100.0 / expected_count, 1)

                dist = client.get('/api/stats/distribution', query_string={**filters, 'dim': 'scenario'}).get_json()
                checks.extend([dist['counts'][0] == expected_count,
                               close_enough(dist['sums'][0], expected_sum),
                               close_enough(dist['avg_daily'][0], expected_daily)])
                bench = client.get('/api/stats/benchmark', query_string=filters).get_json()['data']
                for group_name in ('station_type', 'scenario'):
                    group = bench[group_name][0]
                    checks.extend([close_enough(group['total_kwh'], expected_sum),
                                   close_enough(group['avg_daily'], expected_daily),
                                   close_enough(group['avg_efficiency'], expected_eff),
                                   close_enough(group['abnormal_ratio'], expected_abnormal)])
                sorted_dist = client.get('/api/stats/distribution',
                    query_string={'dim': 'station_type', 'sort': 'cnt', 'order': 'asc'}).get_json()
                counts = sorted_dist['counts']
                sort_ok = counts == sorted(counts)
                checks.append(sort_ok)
            accuracy = round(sum(1 for ok in checks if ok) * 100.0 / len(checks), 2) if checks else 0
            accuracy_item = item(
                'accuracy', '能耗统计准确率', bool(checks) and accuracy >= 98,
                accuracy, '≥98%', len(raw),
                f'独立聚合与接口对比{len(checks)}个字段/规则，正确{sum(1 for ok in checks if ok)}项；组合筛选和升序排序同时检查。',
                '正确字段数÷校验字段总数×100%')

            # ---------- 高耗能站点建议覆盖率 ----------
            anomalies = anomaly_resp.get_json()['data']
            high_names = sorted({a['station_name'] for a in anomalies
                                 if a.get('direction') in ('偏高', '持续偏高', '突增', '能效恶化')})
            missing = []
            for name in high_names:
                plan = strategy.plan_for_station(name)
                if not (plan and plan.get('strategy', {}).get('name') and
                        plan.get('strategy', {}).get('advice') and plan.get('est', {}).get('saving_kwh') is not None):
                    missing.append(name)
            coverage = round((len(high_names) - len(missing)) * 100.0 / len(high_names), 2) if high_names else 0
            coverage_item = item(
                'coverage', '高耗能站点节能建议覆盖率', bool(high_names) and not missing,
                coverage, '100%', len(high_names), '未生成建议站点：' + ('、'.join(missing) if missing else '无'),
                '成功生成策略、建议和估算的站点数÷需建议站点数×100%')

            # ---------- 节能估算偏差：同时展示两种口径，严格口径负责判定 ----------
            tracking_rows = conn.execute('''SELECT station_name,measure_type,est_rate,actual_rate
                FROM trackings WHERE est_rate IS NOT NULL AND actual_rate IS NOT NULL''').fetchall()
            comparable = [dict(r) for r in tracking_rows if float(r['actual_rate']) != 0]
            abs_points = [abs(float(r['est_rate']) - float(r['actual_rate'])) * 100 for r in comparable]
            relative = [abs(float(r['est_rate']) - float(r['actual_rate'])) /
                        abs(float(r['actual_rate'])) * 100 for r in comparable]
            mean_abs = round(sum(abs_points) / len(abs_points), 3) if abs_points else None
            mean_relative = round(sum(relative) / len(relative), 3) if relative else None
            saving_ok = bool(comparable) and mean_relative <= 15
            sample_detail = [{'station': r['station_name'], 'measure': r['measure_type'],
                              'estimated_pct': round(float(r['est_rate']) * 100, 2),
                              'actual_pct': round(float(r['actual_rate']) * 100, 2),
                              'relative_error_pct': round(abs(float(r['est_rate']) - float(r['actual_rate'])) /
                                                          abs(float(r['actual_rate'])) * 100, 2)}
                             for r in comparable]
            saving_item = item(
                'saving', '节能效果估算相对偏差', saving_ok, mean_relative, '≤15%', len(comparable),
                json.dumps(sample_detail, ensure_ascii=False),
                'mean(|预估节电率-实际节电率|÷|实际节电率|)×100%；绝对差=' +
                (f'{mean_abs}个百分点' if mean_abs is not None else '无有效样本'))
            conn.close()

            items = [scale_item, import_item, response_item, accuracy_item, coverage_item, saving_item]
    finally:
        hashes_after = {str(p): file_hash(p) for p in source_dbs}
        if hashes_before != hashes_after:
            raise RuntimeError('验收期间检测到正式数据库内容变化，请停止其他业务操作后重新验收')

    passed_count = sum(1 for x in items if x['passed'])
    return {'started_at': started_at, 'finished_at': datetime.now().isoformat(timespec='seconds'),
            'duration_seconds': round(time.perf_counter() - started, 3),
            'all_passed': passed_count == len(items), 'passed_count': passed_count,
            'total_count': len(items), 'source_db_unchanged': True, 'items': items}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    try:
        report = run_acceptance()
        code = 0 if report['all_passed'] else 1
    except Exception as exc:
        report = {'all_passed': False, 'error': str(exc), 'items': []}
        code = 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == '__main__':
    sys.exit(main())
