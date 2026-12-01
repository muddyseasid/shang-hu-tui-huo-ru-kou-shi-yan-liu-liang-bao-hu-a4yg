"""扩量闸门的纯业务逻辑，不接触数据库。

所有函数只接收各来源的已物化记录行，便于在预审时点和发布时点用同一套
规则重算，保证“到生效时点用原入口核对”的可复现性。
"""

from collections import defaultdict

from ..entry_exposures.contracts import live as exposure_live
from ..entry_exposures.decision import aggregate
from ..imbalance_breaker.decision import health
from ..launch_enrollment.decision import enrollments
from ..mutex_buckets.decision import assignment
from ..runtime import instant


class RampBlocked(ValueError):
    """扩量发布被闸门拦截，reasons 给出全部命中的阻断原因。"""

    def __init__(self, reasons, checks):
        self.reasons = list(reasons)
        self.checks = checks
        super().__init__('ramp blocked: ' + ','.join(self.reasons))


def planned_weight(plan_rows, experiment):
    """从发布计划的物化行里取目标实验的分流比例，未触达该实验时返回 None。"""
    for row in plan_rows:
        if row.get('id') == experiment:
            return row.get('weight')
    return None


def _merchant_bindings(identity_rows, at):
    """把启用中的门店归属按 (主账户, 队列) 聚合，覆盖同账户的全部门店。"""
    bindings = defaultdict(set)
    for row in identity_rows:
        if row.get('enabled') and exposure_live(row, at):
            bindings[(row['merchant'], row['cohort'])].add(row['shop'])
    return bindings


def predict_groups(rows, surface, at):
    """对全部已归属主账户重算分组，返回 {实验: {主账户: 组别}}。

    复用 launch_enrollment 与 mutex_buckets 的原始裁决函数，因此上游分组
    规则（队列、层、盐分、权重）的任何变化都会在这里体现为分组差异。
    """
    identity_rows = [row for row in rows['merchant_identity'] if exposure_live(row, at)]
    enrollment_rows = [row for row in rows['launch_enrollment'] if exposure_live(row, at)]
    bucket_rows = [row for row in rows['mutex_buckets'] if exposure_live(row, at)]
    layers = defaultdict(list)
    for configuration in bucket_rows:
        layers[configuration['layer']].append(configuration)

    predictions = defaultdict(dict)
    for (merchant, cohort) in sorted(_merchant_bindings(identity_rows, at)):
        identity = {'surface': surface, 'cohort': cohort}
        candidates = enrollments(enrollment_rows, identity)
        claimed_layers = set()
        for candidate in sorted(candidates, key=lambda row: (-row['priority'], row['id'])):
            layer_name = candidate['layer']
            configured = layers.get(layer_name, [])
            if len(configured) != 1 or not configured[0]['active'] or layer_name in claimed_layers:
                continue
            claimed_layers.add(layer_name)
            _, arm = assignment(merchant, configured[0], candidate)
            predictions[candidate['id']][merchant] = arm
    return {experiment: dict(by_merchant) for experiment, by_merchant in predictions.items()}


def health_by_experiment(rows, surface, at):
    """按当前曝光与熔断规则重算各实验健康结论。

    只依据本实验自己的曝光计数与污染情况；其他实验晚到的曝光不会改变
    本实验的结论。
    """
    eligible = {
        row['id']
        for row in rows['launch_enrollment']
        if exposure_live(row, at) and row['enabled'] and row['surface'] == surface
    }
    counts, polluted = aggregate(
        [row for row in rows['entry_exposures'] if exposure_live(row, at)], eligible, at,
    )
    rules = {row['experiment']: row for row in rows['imbalance_breaker'] if exposure_live(row, at)}
    weights = {row['id']: row['weight'] for row in rows['launch_enrollment'] if exposure_live(row, at)}
    verdicts, signals = {}, {}
    for experiment in sorted(eligible):
        verdict, signal = health(
            rules.get(experiment),
            {'weight': weights.get(experiment, 0)},
            counts.get(experiment, {}),
            polluted,
        )
        verdicts[experiment] = verdict
        signals[experiment] = signal
    return verdicts, signals, counts, polluted


def review_snapshot(rows, *, experiment, surface, at, effective,
                    baseline_weight, plan_weight):
    """预审时点固化的快照：健康结论与全量分组预测。"""
    at = instant(at)
    effective = instant(effective)
    verdicts, signals, counts, polluted = health_by_experiment(rows, surface, at)
    predictions = predict_groups(rows, surface, at)
    return {
        'experiment': experiment,
        'surface': surface,
        'reviewed_at': at,
        'effective': effective,
        'baseline_weight': baseline_weight,
        'planned_weight': plan_weight,
        'health': verdicts.get(experiment),
        'imbalance_signal': signals.get(experiment),
        'exposure_counts': counts.get(experiment, {}),
        'polluted_exposures': list(polluted),
        'group_prediction': predictions.get(experiment, {}),
    }


def _check(name, passed, **detail):
    result = {'check': name, 'passed': bool(passed)}
    if detail:
        result['detail'] = detail
    return result


def evaluate_gate(snapshot, *, plan_rows, rows, surface, at):
    """发布时点对照预审快照执行全部闸门检查。

    通过时返回逐项检查结果；任一阻断项命中时抛出 RampBlocked，
    异常里仍带完整 checks 供审计。
    """
    at = instant(at)
    experiment = snapshot['experiment']
    checks, reasons = [], []

    weight = planned_weight(plan_rows, experiment)
    checks.append(_check('plan_targets_experiment', weight is not None, planned_weight=weight))
    if weight is None:
        reasons.append('experiment_not_in_plan')

    ratio_passed = weight == snapshot['planned_weight']
    checks.append(_check(
        'split_ratio_matches_prereview', ratio_passed,
        prereview_weight=snapshot['planned_weight'], publish_weight=weight,
    ))
    if not ratio_passed:
        reasons.append('split_ratio_changed')

    configured = next(
        (row for row in rows['launch_enrollment']
         if exposure_live(row, at) and row.get('id') == experiment and row.get('enabled')),
        None,
    )
    checks.append(_check('experiment_still_configured', configured is not None))
    if configured is None:
        reasons.append('experiment_not_configured')

    review_healthy = snapshot.get('health') == 'healthy'
    checks.append(_check('prereview_health_healthy', review_healthy, health=snapshot.get('health')))
    if not review_healthy:
        reasons.append('experiment_unhealthy_at_prereview')

    verdicts, _, _, _ = health_by_experiment(rows, surface, at)
    current_health = verdicts.get(experiment)
    health_passed = current_health == 'healthy'
    checks.append(_check(
        'health_conclusion_holds', health_passed,
        prereview_health=snapshot.get('health'), current_health=current_health,
    ))
    if not health_passed:
        reasons.append('experiment_unhealthy')

    predictions = predict_groups(rows, surface, at)
    current = predictions.get(experiment, {})
    reviewed = snapshot.get('group_prediction', {})

    flips = {
        merchant: {'prereview': arm, 'current': current[merchant]}
        for merchant, arm in reviewed.items()
        if merchant in current and current[merchant] != arm
    }
    regrouped = sorted(merchant for merchant in current if merchant not in reviewed)
    withdrawn = sorted(merchant for merchant in reviewed if merchant not in current)

    checks.append(_check('group_prediction_holds', not flips, flipped=flips))
    if flips:
        reasons.append('group_prediction_invalidated')
    checks.append(_check('no_new_store_regrouping', not regrouped, new_stores=regrouped))
    if regrouped:
        reasons.append('new_store_regrouped')
    checks.append(_check('withdrawn_stores_recorded', True, withdrawn=withdrawn))

    if reasons:
        raise RampBlocked(sorted(set(reasons)), checks)
    return checks
