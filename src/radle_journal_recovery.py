"""Fail-closed recovery from a CSV-bound checkpoint, retaining the original log."""
import csv
import hashlib
import json
import os
from pathlib import Path


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def repair_grants(original, manifest, journal, depth=0):
    """Reconstruct extra-attempt authority from archived durable events, never counts alone."""
    if depth > 16:
        raise ValueError('Recovery refused: archive chain too deep')
    lines = original.splitlines()
    from radle_job_queue import identity
    if not lines or identity(json.loads(lines[0])) != identity(manifest):
        raise ValueError('Recovery refused: archive identity mismatch')
    grants, results, started = {}, {}, set()
    for number, line in enumerate(lines[1:], 2):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        from radle_job_queue import resolve_event
        event = resolve_event(event, journal)
        kind = event.get('type')
        if kind == 'checkpoint_recovery':
            if number != 2:
                raise ValueError('Recovery refused: invalid prior snapshot position')
            archive = journal.with_name('events.original.' + event['original_sha256'] + '.jsonl')
            if sha(archive) != event['original_sha256']:
                raise ValueError('Recovery refused: prior archive hash mismatch')
            grants = repair_grants(archive.read_bytes(), manifest, journal, depth + 1)
            if set(event['states']) != set(manifest['jobs']):
                raise ValueError('Recovery refused: prior snapshot cohort mismatch')
            for key, state in event['states'].items():
                grant = grants.get(key, {})
                if (type(state['attempts']) is not int
                        or not manifest.get('initial_attempts', {}).get(key, 0) <= state['attempts'] <= grant.get('repair_attempt', manifest['max_attempts'] + grant.get('first_503_replacement', 0))
                        or state['status'] not in {'pending', 'success', 'flagged', 'terminal', 'failed', 'uncertain', 'retry', 'quota', 'blocked', 'rejected'}
                        or any(state.get(field) != grant.get(field) for field in ('repair_attempt', 'repair_round', 'retry_authorizations', 'retry_policy', 'first_503_replacement'))):
                    raise ValueError('Recovery refused: invalid prior snapshot state')
                results[key] = dict(attempt=state['attempts'], status=state['status'], value=state.get('value', {}))
        elif kind == 'start':
            started.add(event['key'])
        elif kind == 'result':
            key = event['key']
            if event.get('first_503_replacement'):
                from radle_job_queue import record_503_replacement
                record_503_replacement(grants.setdefault(key, {}), event)
            previous = results.get(key)
            if previous is None or event['attempt'] >= previous['attempt']:
                results[key] = event
        elif kind == 'retry_pass_authorized':
            from radle_retry_policy import apply
            key = event['key']
            if key not in manifest['jobs']:
                raise ValueError('Recovery refused: missing prior retry evidence')
            prior = results.get(key)
            state = (dict(status=prior['status'], attempts=prior['attempt'], value=prior.get('value', {}))
                     if prior else dict(status='pending', attempts=manifest.get('initial_attempts', {}).get(key, 0), value={}))
            state.update(grants.get(key, {}))
            apply(state, event)
            grants[key] = {k: state[k] for k in ('repair_attempt', 'repair_round', 'retry_authorizations', 'retry_policy', 'first_503_replacement') if k in state}
        elif kind == 'unused_retry_grant_revoked':
            from radle_job_queue import apply_unused_grant_revocation
            key = event['key']
            prior = results.get(key)
            if ((prior and (prior['status'] != 'pending' or prior['attempt'] != 0))
                    or key in started or key not in grants):
                raise ValueError('Recovery refused: revoked grant has prior result')
            state = dict(status='pending', attempts=manifest.get('initial_attempts', {}).get(key, 0), value={})
            state.update(grants[key])
            apply_unused_grant_revocation(state, event)
            del grants[key]
        elif kind == 'embedded_error_reclassified':
            from radle_job_queue import apply_embedded_error_reclassification, verified_embedded_error
            key = event['key']; prior = results.get(key)
            if not prior:
                raise ValueError('Recovery refused: missing blocked response')
            state = dict(status=prior['status'], attempts=prior['attempt'], value=prior.get('value', {}))
            code = verified_embedded_error(state, key, journal)
            apply_embedded_error_reclassification(state, event, code)
            results[key] = dict(attempt=state['attempts'], status=state['status'], value=state['value'])
        elif kind == 'archived_response_recovered':
            from radle_job_queue import apply_archived_response_recovery
            key = event['key']
            prior = results.get(key)
            if not prior:
                raise ValueError('Recovery refused: missing original archived response')
            state = dict(status=prior['status'], attempts=prior['attempt'], value=prior['value'])
            apply_archived_response_recovery(state, event, journal)
            results[key] = dict(attempt=state['attempts'], status=state['status'], value=state['value'])
        elif kind in {'repair_authorized', 'repair_round2_authorized', 'repair_round3_authorized', 'repair_round4_authorized'}:
            key, attempt = event['key'], event['attempt']
            prior = results.get(key)
            previous_grant = grants.get(key)
            if key not in manifest['jobs'] or type(attempt) is not int or attempt < 1:
                raise ValueError('Recovery refused: invalid repair grant')
            if kind == 'repair_authorized':
                valid = (previous_grant is None and prior is not None
                         and prior['status'] == 'terminal' and prior['attempt'] == attempt - 1
                         and attempt <= manifest['max_attempts'] + 1)
                round_number = 1
            else:
                round_number = {'repair_round2_authorized': 2, 'repair_round3_authorized': 3, 'repair_round4_authorized': 4}[kind]
                valid = (previous_grant is not None and (previous_grant['repair_round'] in {1, 2, 3} if round_number == 4 else previous_grant['repair_round'] == round_number - 1)
                         and previous_grant['repair_attempt'] == attempt - 1
                         and prior is not None and prior['attempt'] == attempt - 1
                         and prior['status'] == 'failed'
                         and prior['value'].get('repair_outcome') in ({'terminal', 'retry', 'quota'} if round_number == 4 else {'terminal', 'retry'})
                         and not prior['value'].get('remote_outcome_unknown')
                         and event.get('authorization') == {2: '20261010-user-round2', 3: '20261011-user-round3', 4: '20261015-user-round4'}[round_number])
            if not valid:
                raise ValueError('Recovery refused: unproven repair authorization')
            grants.setdefault(key, {}).update(repair_attempt=attempt, repair_round=round_number)
    return grants


def recover(queue, journal, manifest, output_csv, checkpoint_path, *, validate_only=False):
    """Validate checkpoint evidence; writes require both writer locks held by caller.

    validate_only returns reconstructed states without changing any file.
    """
    original = journal.read_bytes()
    lines = original.splitlines()
    if not lines or queue.identity(json.loads(lines[0])) != queue.identity(manifest):
        raise ValueError('Recovery refused: run identity changed')
    checkpoint_bytes = Path(checkpoint_path).read_bytes()
    checkpoint = json.loads(checkpoint_bytes)
    if sha(output_csv) != checkpoint['csv_sha256']:
        raise ValueError('Recovery refused: checkpoint CSV hash mismatch')
    saved = checkpoint['states']
    if set(saved) != set(manifest['jobs']):
        raise ValueError('Recovery refused: checkpoint cohort mismatch')
    states = {}
    grants = repair_grants(original, manifest, journal)
    for key, item in saved.items():
        attempt = item['attempts']
        inherited = manifest.get('initial_attempts', {}).get(key, 0)
        grant = grants.get(key, {})
        limit = grant.get('repair_attempt', manifest['max_attempts'] + grant.get('first_503_replacement', 0))
        if (type(attempt) is not int or not inherited <= attempt <= limit
                or item['status'] not in queue.STATUSES | {'pending'}):
            raise ValueError('Recovery refused: invalid checkpoint state')
        states[key] = dict(item, ready_at=0, value={})
        if key in grants:
            states[key].update(grants[key])
    invalid = []
    latest = {}
    for number, line in enumerate(lines[1:], 2):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            invalid.append(number)
            continue
        event = queue.resolve_event(event, journal)
        kind = event.get('type')
        if kind == 'checkpoint_recovery':
            # A recovered log can itself suffer a later interrupted Drive write.
            # Validate its original receipt rather than treating it as a new call.
            if number != 2:
                raise ValueError('Recovery refused: invalid prior snapshot position')
            archive = journal.with_name('events.original.' + event['original_sha256'] + '.jsonl')
            if sha(archive) != event['original_sha256']:
                raise ValueError('Recovery refused: prior archive hash mismatch')
            prior_states = event['states']
            if set(prior_states) != set(states):
                raise ValueError('Recovery refused: prior snapshot cohort mismatch')
            for key, prior in prior_states.items():
                attempt = prior['attempts']
                inherited = manifest.get('initial_attempts', {}).get(key, 0)
                if (type(attempt) is not int
                        or not inherited <= attempt <= states[key]['attempts']
                        or prior['status'] not in queue.STATUSES | {'pending'}):
                    raise ValueError('Recovery refused: invalid prior snapshot state')
                latest[key] = dict(attempt=attempt, status=prior['status'],
                                   value=prior.get('value', {}), snapshot=True)
            continue
        if kind in {'code_version', 'repair_authorized', 'repair_round2_authorized', 'repair_round3_authorized', 'repair_round4_authorized', 'retry_pass_authorized', 'unused_retry_grant_revoked'}:
            continue
        if kind == 'embedded_error_reclassified':
            key = event['key']; prior = latest.get(key)
            if key not in states or prior is None:
                raise ValueError('Recovery refused: missing blocked response')
            old = dict(status=prior['status'], attempts=prior['attempt'], value=prior.get('value', {}))
            code = queue.verified_embedded_error(old, key, journal)
            queue.apply_embedded_error_reclassification(old, event, code)
            latest[key] = dict(attempt=old['attempts'], status=old['status'], value=old['value'],
                               reclassified_from=prior['status'])
            continue
        if kind == 'archived_response_recovered':
            key = event['key']
            prior = latest.get(key)
            if not prior or event['attempt'] > states[key]['attempts']:
                raise ValueError('Recovery refused: missing original archived response')
            old = dict(status=prior['status'], attempts=prior['attempt'], value=prior['value'])
            queue.apply_archived_response_recovery(old, event, journal)
            latest[key] = dict(attempt=old['attempts'], status=old['status'], value=old['value'],
                               reclassified_from=prior['status'])
            continue
        if kind not in {'start', 'result'}:
            raise ValueError('Recovery refused: unsupported journal event')
        key = event['key']
        if key not in states or type(event['attempt']) is not int or event['attempt'] > states[key]['attempts']:
            raise ValueError('Recovery refused: journal exceeds checkpoint attempts')
        if kind == 'result':
            if event['status'] not in queue.STATUSES:
                raise ValueError('Recovery refused: invalid journal status')
            previous = latest.get(key)
            if previous and previous.get('snapshot') and event['attempt'] == previous['attempt']:
                if (previous['status'] not in {'pending', 'uncertain'}
                        and (event['status'] != previous['status'] or event['value'] != previous['value'])):
                    raise ValueError('Recovery refused: conflicting snapshot result')
                latest[key] = event
                continue
            if previous is None or event['attempt'] > previous['attempt']:
                latest[key] = event
            elif event['attempt'] == previous['attempt'] and event != previous:
                raise ValueError('Recovery refused: conflicting results')
    for key, event in latest.items():
        state = states[key]
        if event['attempt'] == state['attempts']:
            if event['status'] != state['status'] and event.get('reclassified_from') != state['status']:
                raise ValueError('Recovery refused: journal/checkpoint status conflict')
            state.update(status=event['status'], value=event['value'])
    for key, state in states.items():
        if state['status'] == 'failed' and not state['value'].get('repair_outcome'):
            # Missing outcome evidence must never qualify for another paid repair.
            state['value'] = dict(state['value'], repair_outcome='uncertain', remote_outcome_unknown=True)
    # CSV is authoritative for saved fields only after its exact hash matches.
    # Long reasoning traces can exceed the standard library's 128 KiB default.
    csv.field_size_limit(2**31 - 1)
    with Path(output_csv).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        if 'Master_Case_ID' not in (reader.fieldnames or []):
            raise ValueError('Recovery refused: missing case ID')
        rows = {}
        for row in reader:
            case = row['Master_Case_ID']
            if case in rows:
                raise ValueError('Recovery refused: duplicate case ID')
            rows[case] = row
    for key, state in states.items():
        case, model = json.loads(key)
        if case not in rows:
            raise ValueError('Recovery refused: missing case')
        fields = {k: v for k, v in rows[case].items() if k.endswith('_' + model)}
        if state['status'] in {'success', 'flagged'}:
            if not fields.get('Diagnosis_' + model) or not fields.get('Raw_Response_' + model):
                raise ValueError('Recovery refused: saved answer fields missing')
        # Preserve prior fields even for failed/retry jobs, as normal replay does.
        if fields:
            state['value'] = dict(state['value'], fields=fields)
    digest = hashlib.sha256(original).hexdigest()
    if validate_only:
        if (sha(journal) != digest or Path(checkpoint_path).read_bytes() != checkpoint_bytes
                or sha(output_csv) != checkpoint['csv_sha256']):
            raise ValueError('Audit refused: files changed during checkpoint validation')
        print('AUDIT VALIDATED: CSV-bound checkpoint; damaged journal unchanged; no API calls.', flush=True)
        return states
    archive = journal.with_name('events.original.' + digest + '.jsonl')
    if archive.exists():
        if sha(archive) != digest:
            raise ValueError('Recovery refused: archive mismatch')
    else:
        with archive.open('xb') as handle:
            handle.write(original)
            handle.flush()
            os.fsync(handle.fileno())
    if sha(archive) != digest:
        raise ValueError('Recovery refused: archive verification failed')
    receipt = {'type': 'checkpoint_recovery', 'original_sha256': digest,
               'checkpoint_sha256': hashlib.sha256(checkpoint_bytes).hexdigest(),
               'csv_sha256': checkpoint['csv_sha256'], 'invalid_lines': invalid,
               'states': states}
    candidate = journal.with_name('events.recovery.candidate.jsonl')
    data = (queue.encode(manifest) + '\n' + queue.encode(receipt) + '\n').encode()
    with candidate.open('wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    if queue.replay(candidate, manifest) != states:
        raise ValueError('Recovery refused: replay verification failed')
    if (sha(journal) != digest or Path(checkpoint_path).read_bytes() != checkpoint_bytes
            or sha(output_csv) != checkpoint['csv_sha256']):
        raise ValueError('Recovery refused: files changed during recovery')
    os.replace(candidate, journal)
    if journal.read_bytes() != data:
        raise ValueError('Recovery replacement verification failed; original archive retained')
    print('RECOVERED: CSV-bound checkpoint; original journal archived; attempts unchanged.', flush=True)
    return states
