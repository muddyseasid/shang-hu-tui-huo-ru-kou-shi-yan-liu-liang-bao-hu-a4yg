"""原入口裁决流水线。

Registry.decide 与扩量闸门的“原入口核对”共用同一条流水线，避免两条
路径出现语义漂移。
"""

import json


def run_pipeline(store, rows_by_channel, request, at):
    """按注册顺序执行各阶段，返回与 Registry.decide 同构的裁决结构。

    rows_by_channel 提供每个渠道在目标时点生效的 (记录行, 发布事件, 版本)；
    若某个渠道缺生效版本，按原入口约定返回 unavailable。
    """
    from ..runtime import digest

    context = {}
    dependencies = {}
    trace = []
    result = None
    for channel, stage in store.stages.items():
        if channel not in rows_by_channel:
            return {'status': 'unavailable', 'reason': 'no_effective_revision', 'channel': channel, 'at': at}
        rows, active, revision = rows_by_channel[channel]
        consumed = {name: dependencies[name] for name in stage.UPSTREAM}
        result = stage.run(rows, request, context, at)
        dependency = digest([channel, active['sequence'], revision['content_hash'], consumed, result])
        dependencies[channel] = dependency
        trace.append({
            'channel': channel,
            'revision': active['revision'],
            'activation': active['sequence'],
            'depends_on': consumed,
            'fingerprint': dependency,
            'quarantined': len(json.loads(revision['rejected'])),
        })
        context[channel] = result
    return {'status': 'served', 'at': at, 'trace': trace, 'result': result}
