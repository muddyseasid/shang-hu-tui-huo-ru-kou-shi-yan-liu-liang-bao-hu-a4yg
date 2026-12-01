import copy
from datetime import datetime, timezone

import pytest

from returnlane.ramp_gate.gate import RampBlocked, evaluate_gate, planned_weight, predict_groups
from returnlane.runtime import Registry
from returnlane.workflow import CHANNELS, fixture

AT = '2026-12-01T08:00:00Z'
AFTER = '2026-12-01T08:01:00Z'
EXPERIMENT = 'guided'
SURFACE = 'return'


def make_store(tmp_path, data=None):
    data = data or fixture()
    store = Registry(str(tmp_path / 'state.sqlite'), CHANNELS)
    store.provision(data)
    return store


def ramp_command(data, *, at=AT, **overrides):
    envelope = copy.deepcopy(data['change']['publication'])
    command = {
        'channel': 'launch_enrollment',
        'experiment': EXPERIMENT,
        'surface': SURFACE,
        'effective': envelope['effective'],
        'at': at,
        'envelope': envelope,
    }
    command.update(overrides)
    return command


def current_rows(store, at=AT):
    rows = {}
    with store.connect() as connection:
        for name in CHANNELS:
            revision = store.revision(connection, name, store.current(connection, name, at)['revision'])
            rows[name] = __import__('json').loads(revision['records'])
    return rows


def test_planned_weight_reads_only_the_target_experiment():
    rows = [{'id': 'other', 'weight': 10}, {'id': EXPERIMENT, 'weight': 9900}]
    assert planned_weight(rows, EXPERIMENT) == 9900
    assert planned_weight(rows, 'absent') is None


def test_predict_groups_reuses_the_live_assignment_for_every_merchant():
    store = make_store_pytest()
    rows = current_rows(store)
    predictions = predict_groups(rows, SURFACE, AT)
    # guided 与 banner 同处一个互斥层，高优先级的 guided 占层，banner 不参与分组。
    assert predictions == {EXPERIMENT: {'merchant-11': 'treatment'}}


def make_store_pytest():
    # 占位，真实夹具由 tmp_path 版本提供；保留给纯函数测试用一个临时库。
    import tempfile
    from pathlib import Path
    return make_store(Path(tempfile.mkdtemp()))


def test_healthy_prereview_persists_and_publish_takes_effect_on_schedule(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    review = store.ramp_review(ramp_command(data))
    assert review['publishable'] is True
    assert review['snapshot']['health'] == 'healthy'
    assert review['snapshot']['baseline_weight'] == 5000
    assert review['snapshot']['planned_weight'] == 9900
    assert review['snapshot']['group_prediction'] == {'merchant-11': 'treatment'}
    # 预审不移动发布头。
    assert store.history('launch_enrollment')[0]['revision'] == 'baseline'

    # 预审落库，重开进程后仍可据此发布。
    reopened = Registry(str(tmp_path / 'state.sqlite'), CHANNELS)
    outcome = reopened.ramp_publish(ramp_command(data, at=AFTER))
    assert all(check['passed'] for check in outcome['checks'])
    assert outcome['verification']['status'] == 'served'
    assert [step['channel'] for step in outcome['verification']['trace']] == list(CHANNELS)
    assert outcome['publication']['revision'] == 'guided-experiment-scaled'

    # 生效时点用原入口核对：发布后真实裁决已读取新版本（旧曝光对新权重显失衡，
    # 按保护规则回落标准入口），且成功发布后预审被消费。
    decision = reopened.decide({'shop': 'warehouse-a', 'surface': SURFACE, 'request_id': 'r1', 'at': AFTER})
    launch_step = next(step for step in decision['trace'] if step['channel'] == 'launch_enrollment')
    assert launch_step['revision'] == 'guided-experiment-scaled'
    assert decision['result']['entry'] == 'standard-return'
    # 成功发布后预审被消费：闸门表内不再有该实验的预审。
    with reopened.connect() as connection:
        remaining = connection.execute(
            'SELECT COUNT(*) FROM ramp_reviews WHERE experiment=?', (EXPERIMENT,)).fetchone()[0]
    assert remaining == 0


def test_publish_without_prereview_is_blocked_and_moves_nothing(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    with pytest.raises(RampBlocked) as exc:
        store.ramp_publish(ramp_command(data, at=AFTER))
    assert exc.value.reasons == ['missing_prereview']
    assert store.history('launch_enrollment')[0]['revision'] == 'baseline'


def test_changed_split_ratio_cannot_reuse_the_prereview(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    store.ramp_review(ramp_command(data))
    changed = copy.deepcopy(data['change']['publication'])
    changed['rows'][0]['weight'] = 7000
    with pytest.raises(RampBlocked) as exc:
        store.ramp_publish(ramp_command(data, at=AFTER, envelope=changed))
    assert 'plan_changed_after_prereview' in exc.value.reasons
    assert store.history('launch_enrollment')[0]['revision'] == 'baseline'
    # 阻断是原子的：预审仍保留，未被消费。
    with store.connect() as connection:
        assert connection.execute('SELECT COUNT(*) FROM ramp_reviews').fetchone()[0] == 1


def test_upstream_grouping_rule_change_that_flips_a_group_blocks_ramp(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    store.ramp_review(ramp_command(data))
    rows = current_rows(store)
    flip_salt = next(
        candidate for candidate in (f'salt-{i}' for i in range(500))
        if predict_groups({**rows, 'mutex_buckets': [
            {**row, 'salt_prefix': candidate} if row['id'] == 'home-layer' else row
            for row in rows['mutex_buckets']]}, SURFACE, AT)
        .get(EXPERIMENT, {}).get('merchant-11') == 'control'
    )
    store.publish('mutex_buckets', {
        'revision': 'salt-flip', 'effective': '2026-12-01T08:00:30Z', 'expected': 'baseline',
        'mode': 'delta',
        'rows': [{'id': 'home-layer', 'layer': 'returns-home', 'active': True, 'salt_prefix': flip_salt}],
    })
    with pytest.raises(RampBlocked) as exc:
        store.ramp_publish(ramp_command(data, at='2026-12-01T08:00:45Z'))
    assert 'group_prediction_invalidated' in exc.value.reasons
    detail = next(check for check in exc.value.checks if check['check'] == 'group_prediction_holds')
    assert detail['detail']['flipped'] == {
        'merchant-11': {'prereview': 'treatment', 'current': 'control'}}
    assert store.history('launch_enrollment')[0]['revision'] == 'baseline'


def test_new_same_batch_store_that_regroups_is_caught(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    store.ramp_review(ramp_command(data))
    store.publish('merchant_identity', {
        'revision': 'new-store', 'effective': '2026-12-01T08:00:30Z', 'expected': 'baseline',
        'mode': 'delta',
        'rows': [{'id': 'c', 'shop': 'warehouse-c', 'merchant': 'merchant-22',
                  'cohort': 'pilot', 'enabled': True}],
    })
    with pytest.raises(RampBlocked) as exc:
        store.ramp_publish(ramp_command(data, at='2026-12-01T08:00:45Z'))
    assert 'new_store_regrouped' in exc.value.reasons
    detail = next(check for check in exc.value.checks if check['check'] == 'no_new_store_regrouping')
    assert detail['detail']['new_stores'] == ['merchant-22']


def test_late_exposures_of_other_experiments_keep_the_ramp_on_schedule(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    store.ramp_review(ramp_command(data))
    late = [
        {'id': f'banner-late-{i}', 'exposure': f'bx{i}', 'experiment': 'banner',
         'group': 'control' if i % 2 else 'treatment',
         'observed': '2026-12-01T08:00:50Z', 'shown': True}
        for i in range(8)
    ]
    store.publish('entry_exposures', {
        'revision': 'banner-late', 'effective': '2026-12-01T08:00:55Z', 'expected': 'baseline',
        'mode': 'delta', 'rows': late,
    })
    outcome = store.ramp_publish(ramp_command(data, at='2026-12-01T08:00:58Z'))
    health_check = next(check for check in outcome['checks'] if check['check'] == 'health_conclusion_holds')
    assert health_check['detail'] == {'prereview_health': 'healthy', 'current_health': 'healthy'}
    assert all(check['passed'] for check in outcome['checks'])
    assert store.history('launch_enrollment')[0]['revision'] == 'guided-experiment-scaled'


def test_unhealthy_prereview_blocks_publication(tmp_path):
    data = fixture()
    # 额外一条有效 treatment 曝光，使 guided 计数变为 control=2/treatment=3，
    # 对 50% 基线权重产生可测偏差。
    data['channels']['entry_exposures'].append({
        'id': 'extra-treatment', 'exposure': 'x9', 'experiment': EXPERIMENT,
        'group': 'treatment', 'observed': '2026-12-01T07:55:00Z', 'shown': True,
    })
    for row in data['channels']['imbalance_breaker']:
        if row.get('id') == 'guided-guard':
            row['threshold'] = 0.1
    store = make_store(tmp_path, data)
    review = store.ramp_review(ramp_command(data))
    assert review['publishable'] is False
    assert review['snapshot']['health'] == 'traffic_imbalance'
    with pytest.raises(RampBlocked) as exc:
        store.ramp_publish(ramp_command(data, at=AFTER))
    assert 'experiment_unhealthy_at_prereview' in exc.value.reasons
    assert store.history('launch_enrollment')[0]['revision'] == 'baseline'


def test_gate_rejects_plan_that_does_not_touch_the_experiment(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    snapshot = store.ramp_review(ramp_command(data))['snapshot']
    rows = current_rows(store)
    with pytest.raises(RampBlocked) as exc:
        evaluate_gate(snapshot, plan_rows=[{'id': 'banner', 'weight': 100}],
                      rows=rows, surface=SURFACE, at=AT)
    assert 'experiment_not_in_plan' in exc.value.reasons


def test_ramp_review_requires_current_head(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    stale = ramp_command(data)
    stale['envelope']['expected'] = 'not-the-head'
    with pytest.raises(Exception):
        store.ramp_review(stale)


def test_ramp_review_records_utc_instant_and_immutable_plan_fingerprint(tmp_path):
    data = fixture()
    store = make_store(tmp_path, data)
    store.ramp_review(ramp_command(data))
    with store.connect() as connection:
        record = connection.execute('SELECT created, effective, plan_fingerprint FROM ramp_reviews').fetchone()
    assert record['created'].endswith('+00:00')
    datetime.fromisoformat(record['effective'])
    assert datetime.fromisoformat(record['created']).tzinfo is timezone.utc
    assert len(record['plan_fingerprint']) == 64
