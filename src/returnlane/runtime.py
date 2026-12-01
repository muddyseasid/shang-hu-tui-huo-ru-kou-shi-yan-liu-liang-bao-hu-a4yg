from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import uuid

from .semantics import text


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def instant(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError('expected ISO-8601 timestamp')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('timestamp must include a time zone')
    return result.astimezone(timezone.utc).isoformat(timespec='microseconds')


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


class Conflict(ValueError):
    pass


class Missing(LookupError):
    pass


SCHEMA = '''
CREATE TABLE IF NOT EXISTS revisions (
    channel TEXT NOT NULL, revision TEXT NOT NULL, parent TEXT,
    records TEXT NOT NULL, rejected TEXT NOT NULL, content_hash TEXT NOT NULL,
    PRIMARY KEY(channel, revision)
);
CREATE TABLE IF NOT EXISTS publications (
    sequence INTEGER PRIMARY KEY, channel TEXT NOT NULL,
    revision TEXT NOT NULL, effective TEXT NOT NULL, action TEXT NOT NULL,
    FOREIGN KEY(channel,revision) REFERENCES revisions(channel,revision)
);
CREATE INDEX IF NOT EXISTS publication_lookup
    ON publications(channel, effective DESC, sequence DESC);
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY, observed TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ramp_reviews (
    channel TEXT NOT NULL,
    experiment TEXT NOT NULL,
    revision TEXT NOT NULL,
    effective TEXT NOT NULL,
    created TEXT NOT NULL,
    envelope TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    plan_rows TEXT NOT NULL,
    plan_fingerprint TEXT NOT NULL,
    consumed TEXT NOT NULL,
    PRIMARY KEY(channel, experiment)
);
'''


class Registry:
    def __init__(self, path, stages):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stages = dict(stages)
        with closing(self.connect()) as connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.executescript(SCHEMA)

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    @contextmanager
    def write(self):
        with closing(self.connect()) as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def module(self, channel):
        try:
            return self.stages[channel]
        except KeyError:
            raise Missing('unknown business channel') from None

    def current(self, connection, channel, at=None):
        sql = '''SELECT revision,effective,sequence,action FROM publications WHERE channel=?'''
        params = (channel,)
        if at is not None:
            sql += ' AND effective<=?'
            params += (at,)
        return connection.execute(sql+' ORDER BY effective DESC,sequence DESC LIMIT 1', params).fetchone()

    def revision(self, connection, channel, version):
        row = connection.execute(
            'SELECT * FROM revisions WHERE channel=? AND revision=?', (channel, version),
        ).fetchone()
        if row is None:
            raise Missing(f'revision {version!r} is unavailable in {channel}')
        return row

    def activate(self, connection, channel, version, at, expected, action):
        previous = self.current(connection, channel)
        head = previous['revision'] if previous else None
        if expected != head:
            raise Conflict(f'head changed in {channel}: {head!r}')
        if previous and at < previous['effective']:
            raise Conflict('publication cannot precede the existing head')
        event = connection.execute(
            'INSERT INTO publications(channel,revision,effective,action) VALUES(?,?,?,?)',
            (channel, version, at, action),
        )
        return {'channel': channel, 'revision': version, 'effective': at, 'sequence': event.lastrowid, 'action': action}

    def publish(self, channel, command):
        with self.write() as connection:
            return self._publish(connection, channel, command)

    def _publish(self, connection, channel, command):
        stage = self.module(channel)
        version = command.get('revision')
        if not isinstance(version, str) or not 1 <= len(version) <= 80 or not version.strip():
            raise ValueError('revision must be a nonempty string up to 80 characters')
        at = instant(command['effective'])
        expected = command.get('expected')
        rows = command['rows']
        if not isinstance(rows, list) or len(rows) > 5000:
            raise ValueError('rows must be a list with at most 5000 entries')
        mode, baseline, accepted, rejected = self.materialize(connection, channel, command, stage, expected, rows)
        if rejected and command.get('accept_partial', False) is not True:
            raise ValueError(f'{len(rejected)} rejected rows in {channel}; inspect before allowing partial publication')
        fingerprint = digest([expected, mode, accepted, rejected])
        existing = connection.execute(
            'SELECT content_hash FROM revisions WHERE channel=? AND revision=?', (channel, version),
        ).fetchone()
        if existing:
            if existing['content_hash'] != fingerprint:
                raise Conflict('revision names identify immutable content')
            prior_event = self.current(connection, channel)
            if prior_event and prior_event['revision'] == version and prior_event['effective'] == at:
                return dict(prior_event, channel=channel, rejected=rejected, records=len(accepted))
            raise Conflict('use rollback to reactivate an existing revision')
        connection.execute(
            'INSERT INTO revisions VALUES(?,?,?,?,?,?)',
            (channel, version, expected, canonical(accepted), canonical(rejected), fingerprint),
        )
        return dict(self.activate(connection, channel, version, at, expected, 'publish'),
                    records=len(accepted), rejected=rejected)

    def materialize(self, connection, channel, command, stage, expected, rows):
        mode = command.get('mode', 'replace')
        if mode not in {'replace', 'delta'}:
            raise ValueError('mode must be replace or delta')
        parent = self.revision(connection, channel, expected) if expected else None
        baseline = json.loads(parent['records']) if parent and mode == 'delta' else []
        accepted, rejected = stage.materialize(baseline, rows, allow_remove=mode == 'delta')
        return mode, baseline, accepted, rejected

    def review(self, channel, command):
        stage = self.module(channel)
        expected = command.get('expected')
        effective = instant(command['effective'])
        rows = command['rows']
        if not isinstance(rows, list) or len(rows) > 5000:
            raise ValueError('rows must be a list with at most 5000 entries')
        with closing(self.connect()) as connection:
            connection.execute('BEGIN')
            head = self.current(connection, channel)
            if expected != (head['revision'] if head else None):
                raise Conflict('revision review must use the current head')
            if head and effective < head['effective']:
                raise Conflict('proposed time precedes the active head')
            mode, _, accepted, rejected = self.materialize(connection, channel, command, stage, expected, rows)
            previous = json.loads(self.revision(connection, channel, expected)['records']) if head else []
        return {'channel': channel, 'effective': effective, 'expected': expected, 'mode': mode,
                'impact': stage.review(previous, accepted), 'rejected': rejected,
                'publishable': not rejected or command.get('accept_partial', False) is True}

    def rollback(self, channel, command):
        self.module(channel)
        with self.write() as connection:
            version = command['revision']
            self.revision(connection, channel, version)
            if command.get('expected') == version:
                raise Conflict('rollback target is already the head')
            return self.activate(connection, channel, version, instant(command['effective']),
                                 command.get('expected'), 'rollback')

    def _ramp_context(self, connection, command, at):
        from .ramp_gate import gate as ramp_gate

        channel = command.get('channel', 'launch_enrollment')
        if channel != 'launch_enrollment':
            raise ValueError('ramp gate applies to the launch_enrollment channel')
        self.module(channel)
        experiment = text(command, 'experiment')
        surface = text(command, 'surface')
        effective = instant(command['effective'])
        envelope = command.get('envelope')
        if not isinstance(envelope, dict):
            raise ValueError('envelope must be the proposed publication object')
        envelope = dict(envelope)
        envelope.setdefault('effective', command['effective'])
        head = self.current(connection, channel)
        if head is None:
            raise Missing('ramp gate requires an existing head revision to review against')
        if envelope.get('expected') != head['revision']:
            raise Conflict('ramp review must be based on the current head')
        if effective < head['effective']:
            raise Conflict('proposed time precedes the active head')
        mode, _, plan_rows, rejected = self.materialize(
            connection, channel, envelope, self.module(channel), envelope.get('expected'), envelope['rows'],
        )
        if rejected and envelope.get('accept_partial', False) is not True:
            raise ValueError(f'{len(rejected)} rejected rows in ramp envelope; inspect before allowing partial publication')
        plan_weight = ramp_gate.planned_weight(plan_rows, experiment)
        if plan_weight is None:
            raise ValueError('experiment is not touched by the ramp envelope')
        head_records = json.loads(self.revision(connection, channel, head['revision'])['records'])
        baseline_weight = next((row['weight'] for row in head_records if row.get('id') == experiment), None)
        # 健康复核与分组预测只看当前真实生效的来源；计划行仅用于目标权重、指纹与最终发布。
        rows_by_channel = {}
        for name in self.stages:
            loaded = self.active_rows(connection, name, at)
            if loaded is None:
                raise Missing(f'no effective revision for {name}')
            rows_by_channel[name] = loaded
        return {
            'channel': channel,
            'experiment': experiment,
            'surface': surface,
            'effective': effective,
            'envelope': envelope,
            'mode': mode,
            'plan_rows': plan_rows,
            'rejected': rejected,
            'baseline_weight': baseline_weight,
            'plan_weight': plan_weight,
            'rows_by_channel': rows_by_channel,
        }

    def ramp_review(self, command):
        """基于当前头版本做扩量预审，固化健康结论与分组预测，不移动发布头。"""
        from .ramp_gate import gate as ramp_gate

        at = instant(command.get('at', utc_now()))
        with self.write() as connection:
            prepared = self._ramp_context(connection, command, at)
            channel, experiment = prepared['channel'], prepared['experiment']
            rows = {name: payload[0] for name, payload in prepared['rows_by_channel'].items()}
            snapshot = ramp_gate.review_snapshot(
                rows,
                experiment=experiment,
                surface=prepared['surface'],
                at=at,
                effective=prepared['effective'],
                baseline_weight=prepared['baseline_weight'],
                plan_weight=prepared['plan_weight'],
            )
            head = self.current(connection, channel)
            consumed = {
                name: {'revision': payload[1]['revision'], 'activation': payload[1]['sequence']}
                for name, payload in prepared['rows_by_channel'].items()
            }
            record = {
                'channel': channel,
                'experiment': experiment,
                'revision': head['revision'],
                'effective': prepared['effective'],
                'created': utc_now(),
                'envelope': prepared['envelope'],
                'snapshot': snapshot,
                'plan_rows': prepared['plan_rows'],
                'plan_fingerprint': digest(prepared['plan_rows']),
                'consumed': consumed,
            }
            connection.execute('DELETE FROM ramp_reviews WHERE channel=? AND experiment=?', (channel, experiment))
            connection.execute(
                'INSERT INTO ramp_reviews VALUES(?,?,?,?,?,?,?,?,?,?)',
                (channel, experiment, head['revision'], prepared['effective'], record['created'],
                 canonical(record['envelope']), canonical(snapshot), canonical(prepared['plan_rows']),
                 record['plan_fingerprint'], canonical(consumed)),
            )
        publishable = snapshot['health'] == 'healthy' and bool(snapshot['group_prediction'])
        return {'channel': channel, 'experiment': experiment, 'publishable': publishable,
                'snapshot': snapshot, 'rejected': prepared['rejected'], 'review': record}

    def ramp_publish(self, command):
        """凭现有预审执行扩量发布；闸门未过则整体拒绝且不写入任何发布。"""
        from .ramp_gate import gate as ramp_gate
        from .ramp_gate.replay import run_pipeline

        at = instant(command.get('at', utc_now()))
        with self.write() as connection:
            prepared = self._ramp_context(connection, command, at)
            channel, experiment = prepared['channel'], prepared['experiment']
            record = connection.execute(
                'SELECT snapshot, plan_fingerprint FROM ramp_reviews WHERE channel=? AND experiment=?',
                (channel, experiment),
            ).fetchone()
            if record is None:
                raise ramp_gate.RampBlocked(['missing_prereview'], [])
            stored = json.loads(record['snapshot'])
            if digest(prepared['plan_rows']) != record['plan_fingerprint']:
                raise ramp_gate.RampBlocked(['plan_changed_after_prereview'], [])
            current_rows = {name: payload[0] for name, payload in prepared['rows_by_channel'].items()}
            checks = ramp_gate.evaluate_gate(
                stored,
                plan_rows=prepared['plan_rows'],
                rows=current_rows,
                surface=prepared['surface'],
                at=at,
            )
            # 原入口核对：在发布前用计划行模拟发布后的 launch_enrollment，其余来源保持当前生效版本。
            verification_rows = dict(prepared['rows_by_channel'])
            head_payload = verification_rows[channel]
            verification_rows[channel] = (prepared['plan_rows'], head_payload[1], head_payload[2])
            verification_request = command.get('verification_request')
            if not verification_request:
                identity_rows = current_rows['merchant_identity']
                shop = next((row['shop'] for row in identity_rows
                             if row.get('enabled') and row.get('cohort')), None)
                verification_request = {'shop': shop, 'surface': prepared['surface'],
                                        'request_id': f"ramp-{experiment}"}
            verification = run_pipeline(self, verification_rows, verification_request, at)
            publication = self._publish(connection, channel, prepared['envelope'])
            connection.execute('DELETE FROM ramp_reviews WHERE channel=? AND experiment=?', (channel, experiment))
        return {'channel': channel, 'experiment': experiment, 'effective': prepared['effective'],
                'checks': checks, 'verification': verification, 'publication': publication}

    def provision(self, fixture):
        with self.write() as connection:
            for channel, rows in fixture['channels'].items():
                if self.current(connection, channel) is None:
                    self._publish(connection, channel, {
                        'revision': 'baseline', 'effective': fixture['effective'], 'rows': rows,
                        'accept_partial': True,
                    })

    def history(self, channel):
        self.module(channel)
        with closing(self.connect()) as connection:
            entries = connection.execute('''
                SELECT p.sequence,p.revision,p.effective,p.action,r.parent,r.content_hash,r.rejected
                FROM publications p JOIN revisions r USING(channel,revision)
                WHERE p.channel=? ORDER BY p.sequence DESC LIMIT 100
            ''', (channel,)).fetchall()
            return [dict(row, rejected=json.loads(row['rejected'])) for row in entries]

    def browse(self, channel, options):
        source = self.module(channel)
        at = instant(options.get('at', utc_now()))
        with closing(self.connect()) as connection:
            connection.execute('BEGIN')
            active = self.current(connection, channel, at)
            if active is None:
                raise Missing('no effective publication')
            record = self.revision(connection, channel, active['revision'])
            rows = json.loads(record['records'])
        return dict(source.browse(rows, options, at), channel=channel, version=active['revision'],
                    sequence=active['sequence'])

    def active_rows(self, connection, channel, at):
        """返回渠道在 at 时点生效的 (记录行, 发布事件, 版本)；无生效版本返回 None。"""
        active = self.current(connection, channel, at)
        if active is None:
            return None
        revision = self.revision(connection, channel, active['revision'])
        return json.loads(revision['records']), active, revision

    def decide(self, request, *, retain=True):
        from .ramp_gate.replay import run_pipeline

        if not isinstance(request, dict):
            raise ValueError('request must be a JSON object')
        at = instant(request.get('at', utc_now()))
        with closing(self.connect()) as connection:
            connection.execute('BEGIN')
            rows_by_channel = {}
            for channel in self.stages:
                loaded = self.active_rows(connection, channel, at)
                if loaded is None:
                    return {'status': 'unavailable', 'reason': 'no_effective_revision', 'channel': channel, 'at': at}
                rows_by_channel[channel] = loaded
            decision = run_pipeline(self, rows_by_channel, request, at)
        if retain:
            decision['receipt'] = uuid.uuid4().hex
            with self.write() as connection:
                connection.execute('INSERT INTO decisions VALUES(?,?,?)',
                                   (decision['receipt'], utc_now(), canonical(decision)))
        return decision

    def receipt(self, identifier):
        with closing(self.connect()) as connection:
            row = connection.execute('SELECT payload FROM decisions WHERE id=?', (identifier,)).fetchone()
            if row is None:
                raise Missing('receipt is unavailable')
            return json.loads(row['payload'])
