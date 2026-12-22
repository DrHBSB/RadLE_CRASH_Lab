"""Bounded requests, one durable writer, and provider-independent recovery."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import threading
import time
import warnings


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


@dataclass(frozen=True)
class Job:
    case: str
    model: str
    request: dict

    @property
    def key(self):
        return encode([self.case, self.model])


@dataclass
class Outcome:
    status: str  # success, flagged, retry, terminal, quota, blocked, uncertain, rejected, failed
    value: dict = field(default_factory=dict)
    retry_after: float = 0


STATUSES = {"success", "flagged", "retry", "terminal", "quota", "blocked", "uncertain", "rejected", "failed"}


def has_attempt(state, max_attempts):
    """Display and scheduling share the same durable attempt bound."""
    return state['attempts'] < state.get('repair_attempt', max_attempts + state.get('first_503_replacement', 0))


def record_503_replacement(state, event):
    if (state.get('first_503_replacement') or event['status'] != 'retry'
            or event['value'].get('http_status') != 503):
        raise ValueError('Invalid first HTTP 503 replacement')
    state['first_503_replacement'] = 1
    if 'repair_attempt' in state:
        state['repair_attempt'] += 1


def repair_candidate(state, policy, max_attempts):
    from radle_retry_policy import eligible
    if state['status'] == 'pending' and state['attempts'] < max_attempts:
        return False
    return eligible(state, policy)


def verified_embedded_error(state, key, journal):
    """Verify the exact archived response for an earlier blocked attempt."""
    value = state.get('value') or {}
    receipt, identity = value.get('response_receipt'), value.get('request_identity')
    if (state['status'] != 'blocked' or value.get('execution_stage') != 'local_response_processing'
            or not value.get('response_received') or value.get('remote_outcome_unknown')
            or not isinstance(receipt, dict)
            or not isinstance(identity, dict)):
        return None
    from radle_attempt_artifacts import read_verified, embedded_transient_error
    name = Path(receipt['path']).name
    if not name.startswith(identity.get('attempt_id', '') + '.response_received.'):
        raise ValueError('Response receipt filename does not match attempt')
    path = Path(journal).parent.parent / 'attempt_artifacts' / name
    artifact = read_verified({'path': str(path), 'sha256': receipt['sha256']})
    case, model = json.loads(key)
    if (artifact.get('stage') != 'response_received' or artifact.get('identity') != identity
            or identity.get('case') != case or identity.get('model') != model
            or identity.get('journal_attempt') != state['attempts']):
        raise ValueError('Blocked response identity mismatch')
    return embedded_transient_error(artifact['payload'])


def apply_unused_grant_revocation(state, event):
    from radle_retry_policy import fingerprint
    policy = state.get('retry_policy') or {}
    if (state['status'] != 'pending' or state['attempts'] != 0
            or state.get('retry_authorizations') != [policy.get('id')]
            or state.get('repair_attempt') != policy.get('attempts_per_pair')
            or event.get('policy_id') != policy.get('id')
            or event.get('prior_sha256') != fingerprint(state)):
        raise ValueError('Unused retry grant does not match unstarted job')
    for field in ('retry_policy', 'retry_authorizations', 'repair_attempt'):
        state.pop(field, None)


def apply_embedded_error_reclassification(state, event, verified_code):
    if (verified_code is None or event.get('code') != verified_code
            or event.get('attempt') != state['attempts']
            or event.get('receipt_sha256') != state['value']['response_receipt']['sha256']):
        raise ValueError('Embedded error reclassification evidence mismatch')
    value = dict(state['value'], http_status=verified_code, execution_stage='embedded_provider_error',
                 recovered_from_archived_response=True)
    state.update(status='retry', value=value, ready_at=0)


def model_pacing(states):
    """Recover scheduling evidence without changing request authority."""
    policies = {}
    for key, state in states.items():
        evidence = state.get('value', {}).get('model_pacing')
        if not isinstance(evidence, dict):
            continue
        stamp, until = evidence.get('updated_at'), evidence.get('until')
        if not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0
                   for v in (stamp, until)):
            raise ValueError('Invalid model cooldown evidence')
        model = json.loads(key)[1]
        if stamp >= policies.get(model, {}).get('updated_at', -1):
            policies[model] = dict(evidence)
    return policies


@contextmanager
def graceful_interrupt(stop):
    # A SIGINT between fsync and the state update must not replay a saved event.
    # Calls must have bounded transport timeouts so draining finishes promptly.
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


@contextmanager
def writer_lock(folder):
    lock = folder / "writer.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise RuntimeError("Writer lock exists; verify the old process before recovery") from None
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(str(os.getpid()))
            handle.flush()
            os.fsync(handle.fileno())
        yield
    finally:
        lock.unlink()


def append(path, event):
    if (event.get('type') in {'result', 'archived_response_recovered'} and event.get('value', {}).get('request_identity')
            and 'response_receipt' in event['value']):
        from radle_attempt_artifacts import persist
        value = event['value']
        receipt = persist(path.parent.parent / 'attempt_artifacts',
                          value['request_identity'], 'journal_result', value)
        event = dict(event, value_reference={'file': Path(receipt['path']).name,
                                            'sha256': receipt['sha256']})
        del event['value']
    # Encode before opening, so serialization failures do not damage the log.
    data = (encode(event) + "\n").encode("utf-8")
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def resolve_event(event, journal):
    """Read compact results only from verified, private immutable run artifacts."""
    if 'value_reference' not in event:
        return event
    from radle_attempt_artifacts import read_verified
    ref = event['value_reference']
    name = ref['file']
    if event.get('type') not in {'result', 'archived_response_recovered'} or 'value' in event or Path(name).name != name:
        raise ValueError('Invalid immutable result reference')
    artifact = read_verified({'path': str(Path(journal).parent.parent / 'attempt_artifacts' / name),
                              'sha256': ref['sha256']})
    ident = artifact['identity']
    if (artifact['stage'] != 'journal_result' or encode([ident['case'], ident['model']]) != event['key']
            or ident['journal_attempt'] != event['attempt']):
        raise ValueError('Immutable result identity mismatch')
    return dict(event, value=artifact['payload'])


def identity(manifest):
    # Code is recorded provenance; inputs, requests, jobs and budgets are identity.
    value = json.loads(encode(manifest))
    contract = value.get("contract")
    if isinstance(contract, dict):
        for key in ("source_sha256", "adapter_sha256", "scheduler_sha256"):
            contract.pop(key, None)
    return value


def apply_archived_response_recovery(state, event, journal):
    from radle_responses_recovery import completed_archive
    source = completed_archive(state, journal)
    before, after = state['value'], event.get('value') or {}
    if (source is None or event['attempt'] != state['attempts'] or event['status'] not in {'success', 'flagged'}
            or after.get('recovered_from_archived_response') is not True
            or not after.get('fields')
            or (after.get('recovered_generation') or {}).get('id') != source['payload']['id']
            or any(before.get(key) != after.get(key) for key in ('response_receipt','request_identity','dispatch_receipt','attempt_history'))):
        raise ValueError('Archived response recovery does not match original attempt')
    state.update(status=event['status'], value=after, ready_at=0)


def replay(path, manifest):
    states = {key: {"status": "pending", "attempts": manifest.get("initial_attempts", {}).get(key, 0), "ready_at": 0, "value": {}}
              for key in manifest["jobs"]}
    if not path.exists():
        append(path, manifest)
        return states
    data = path.read_bytes()
    if not data.endswith(b"\n"):
        raise ValueError("Incomplete journal tail; preserve and review before recovery")
    records = [resolve_event(json.loads(line), path) for line in data.splitlines()]
    if not records or identity(records[0]) != identity(manifest):
        raise ValueError("Run identity changed; refuse to reuse journal")
    for index, event in enumerate(records[1:], 1):
        if event['type'] == 'checkpoint_recovery':
            if index != 1 or set(event['states']) != set(states):
                raise ValueError('Invalid recovery snapshot position or cohort')
            from radle_journal_recovery import sha, repair_grants
            archive = path.with_name('events.original.' + event['original_sha256'] + '.jsonl')
            if sha(archive) != event['original_sha256']:
                raise ValueError('Recovery archive hash mismatch')
            grants = repair_grants(archive.read_bytes(), manifest, path)
            for key, restored in event['states'].items():
                grant = grants.get(key, {})
                if (type(restored['attempts']) is not int
                        or not states[key]['attempts'] <= restored['attempts'] <= grant.get('repair_attempt', manifest['max_attempts'] + grant.get('first_503_replacement', 0))
                        or restored['status'] not in STATUSES | {'pending'}
                        or any(restored.get(field) != grant.get(field) for field in ('repair_attempt', 'repair_round', 'retry_authorizations', 'retry_policy', 'first_503_replacement'))):
                    raise ValueError('Invalid recovery snapshot state')
            states = event['states']
            continue
        if event["type"] == "code_version":
            continue
        state = states[event["key"]]
        if event["type"] == "start":
            if state.get('retry_policy'):
                from radle_retry_policy import resumable
                if not resumable(state, state['retry_policy']):
                    raise ValueError('Invalid start after protected or held retry outcome')
            if (state["status"] not in {"pending", "retry", "quota", "blocked"}
                    and event["attempt"] != state.get("repair_attempt")
                    and not (state.get('retry_policy') and event['attempt'] <= state['repair_attempt'])):
                raise ValueError("Invalid start transition")
            if event["attempt"] != state["attempts"] + 1:
                raise ValueError("Invalid attempt sequence")
            state.update(status="uncertain", attempts=event["attempt"])
        elif event['type'] == 'retry_pass_authorized':
            from radle_retry_policy import apply
            apply(state, event)
        elif event['type'] == 'unused_retry_grant_revoked':
            apply_unused_grant_revocation(state, event)
        elif event['type'] == 'embedded_error_reclassified':
            code = verified_embedded_error(state, event['key'], path)
            apply_embedded_error_reclassification(state, event, code)
        elif event['type'] == 'archived_response_recovered':
            apply_archived_response_recovery(state, event, path)
        elif event["type"] == "repair_authorized":
            if (state['status'] not in {'uncertain', 'terminal', 'rejected'}
                    or 'repair_attempt' in state
                    or event.get('attempt') != state['attempts'] + 1):
                raise ValueError('Invalid repair authorization')
            state['repair_attempt'] = event['attempt']
        elif event["type"] in {"repair_round2_authorized", "repair_round3_authorized", "repair_round4_authorized"}:
            round_number = {'repair_round2_authorized': 2, 'repair_round3_authorized': 3, 'repair_round4_authorized': 4}[event['type']]
            if (state['status'] != 'failed'
                    or state.get('repair_attempt') != state['attempts']
                    or not (state.get('repair_round', 1) in {1, 2, 3} if round_number == 4 else state.get('repair_round', 1) == round_number - 1)
                    or state['value'].get('repair_outcome') not in ({'terminal', 'retry', 'quota'} if round_number == 4 else {'terminal', 'retry'})
                    or state['value'].get('remote_outcome_unknown')
                    or event.get('attempt') != state['attempts'] + 1
                    or event.get('authorization') != {2: '20261010-user-round2', 3: '20261011-user-round3', 4: '20261015-user-round4'}[round_number]):
                raise ValueError('Invalid second repair round authorization')
            state['repair_round'] = round_number
            state['repair_attempt'] = event['attempt']
        elif event["type"] == "review_hold":
            # An explicit evidence review can isolate a previously global block.
            # Preserve every original event and attempt; this does not send a request.
            if state['status'] not in {'blocked', 'quota'} or event.get('attempt') != state['attempts']:
                raise ValueError('Invalid review hold transition')
            if not isinstance(event.get('reason'), str) or not event['reason'].strip():
                raise ValueError('Review hold requires a reason')
            value = dict(state['value'])
            value['review_hold_reason'] = event['reason']
            state.update(status='uncertain', value=value)
        elif event["type"] == "result":
            if state["status"] != "uncertain" or state["attempts"] != event["attempt"]:
                raise ValueError("Result without its request start")
            if event["status"] not in STATUSES:
                raise ValueError("Invalid outcome state")
            if event.get('first_503_replacement'):
                record_503_replacement(state, event)
            state.update(status=event["status"], value=event["value"], ready_at=event["ready_at"])
        else:
            raise ValueError("Unknown journal event")
    return states


def run(jobs, call, folder, *, concurrency=2, max_attempts=3, contract=None,
        stop=None, resume_blocked=False, checkpoint=None, initial_attempts=None, on_event=None, heartbeat_seconds=30, selected_keys=None, repair_once=False, journal_recovery=None, repair_round=1, retry_authorization=None, first_503_seen=None, archived_response_recovery=None):
    """call(job, attempt) makes ONE bounded-time request, with SDK retries disabled.

    checkpoint is an optional coordinator callback after each durable result.
    Unknown exceptions are held for review while unrelated jobs continue.
    Account/access failures pause new dispatches and drain in-flight calls.
    repair_once explicitly grants at most one durable extra attempt per unresolved job.
    """
    if type(repair_round) is not int or repair_round not in {1, 2, 3, 4}:
        raise ValueError('Only explicitly supported repair rounds 1 through 4 are allowed')
    if retry_authorization is not None:
        from radle_retry_policy import validate
        validate(retry_authorization)
        if repair_once or not resume_blocked:
            raise ValueError('Explicit retry pass requires billing resume and excludes legacy repair mode')
    if type(concurrency) is not int or concurrency < 1:
        raise ValueError("concurrency must be a positive integer")
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    # Copy inputs once to detach caller-owned mutable dictionaries.
    jobs = [Job(**json.loads(encode(asdict(job)))) for job in jobs]
    by_key = {job.key: job for job in jobs}
    if len(by_key) != len(jobs):
        raise ValueError("Duplicate case/model job")
    selected = set(by_key) if selected_keys is None else set(selected_keys)
    if not selected <= set(by_key):
        raise ValueError("Selected jobs must belong to the original journal")
    initial_attempts = initial_attempts or {}
    if any(k not in by_key or type(v) is not int or v < 0 for k, v in initial_attempts.items()):
        raise ValueError("Invalid inherited attempt counts")
    manifest = {"schema": 1, "max_attempts": max_attempts, "contract": contract,
                "initial_attempts": initial_attempts,
                "jobs": {job.key: hashlib.sha256(encode(asdict(job)).encode()).hexdigest()
                         for job in jobs}}
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    journal = folder / "events.jsonl"
    stop = stop or threading.Event()
    seen_503 = set(first_503_seen or ())
    with graceful_interrupt(stop), writer_lock(folder):
        try:
            states = replay(journal, manifest)
        except (ValueError, UnicodeDecodeError):
            if journal_recovery is None:
                raise
            states = journal_recovery(journal, manifest)
        code = {k: v for k, v in (contract or {}).items() if k in
                {"source_sha256", "adapter_sha256", "scheduler_sha256"}} if isinstance(contract, dict) else {}
        if code:
            append(journal, {"type": "code_version", "at": time.time(), "hashes": code})
        if resume_blocked or retry_authorization is not None:
            from radle_retry_policy import fingerprint
            for key, state in states.items():
                if key not in selected:
                    continue
                if (state['status'] == 'pending' and state['attempts'] == 0
                        and manifest.get('initial_attempts', {}).get(key, 0) == 0
                        and state.get('retry_policy')):
                    event = {'type': 'unused_retry_grant_revoked', 'key': key,
                             'policy_id': state['retry_policy']['id'], 'prior_sha256': fingerprint(state)}
                    apply_unused_grant_revocation(state, event)
                    append(journal, event)
                if retry_authorization is not None:
                    continue
                if archived_response_recovery is not None:
                    from radle_responses_recovery import completed_archive
                    if completed_archive(state, journal) is not None:
                        # A failure here leaves the original blocked state intact. A
                        # completed response must never go through ordinary dispatch.
                        recovered = archived_response_recovery(by_key[key], state, journal)
                        event = dict(recovered, type='archived_response_recovered', key=key, attempt=state['attempts'])
                        checked = dict(state)
                        apply_archived_response_recovery(checked, event, journal)
                        append(journal, event)
                        states[key] = checked
                        if checkpoint:
                            checkpoint(states)
                        job = by_key[key]
                        print(f'RECOVERED case {job.case}/{job.model} from saved response; no inference.', flush=True)
                        continue
                embedded = verified_embedded_error(state, key, journal)
                if embedded is not None:
                    event = {'type': 'embedded_error_reclassified', 'key': key,
                             'attempt': state['attempts'], 'code': embedded,
                             'receipt_sha256': state['value']['response_receipt']['sha256']}
                    append(journal, event)
                    apply_embedded_error_reclassification(state, event, embedded)
        # A deliberate resume rechecks known rejections before spending on other jobs.
        recovery = [k for k, s in states.items() if k in selected and s["status"] in {"quota", "blocked"}]
        paused = bool(recovery) and not resume_blocked
        # An authorized resume may continue unrelated jobs while exhausted
        # access/quota pairs stay held. Never grant them an extra attempt.
        if resume_blocked:
            recovery = [k for k in recovery if states[k]["attempts"] < max_attempts]
        recovery_prior = {k: states[k]['status'] for k in recovery}
        if retry_authorization is not None and recovery:
            # A repair pass cannot dispatch blocked ordinary jobs. Stop for review
            # rather than authorizing unstarted work or waiting forever.
            paused = True
        if not resume_blocked:
            paused = paused or any(
                key in selected and state['status'] == 'failed'
                and state['value'].get('repair_outcome') in {'quota', 'blocked'}
                for key, state in states.items())
            recovery = []
        allowed = {"pending", "retry"} | ({"quota", "blocked"} if resume_blocked else set())
        pending = [key for key, state in states.items()
                   if key in selected and state["status"] in allowed
                   and state["attempts"] < max_attempts + state.get('first_503_replacement', 0)]
        finalized = []
        if repair_once or retry_authorization is not None:
            for key, state in states.items():
                if (key in selected and state['status'] == 'uncertain'
                        and (state.get('repair_attempt') == state['attempts']
                             or state.get('retry_policy'))):
                    # A dispatched repair has no saved result. Do not send it twice.
                    value = dict(state['value'], repair_outcome='uncertain',
                                 remote_outcome_unknown=True, response_received=False)
                    prior_identity = value.pop('request_identity', None)
                    if prior_identity is not None:
                        value['prior_request_identity'] = prior_identity
                    append(journal, {'type': 'result', 'key': key, 'attempt': state['attempts'],
                                     'status': 'failed', 'value': value, 'ready_at': 0})
                    state.update(status='failed', value=value, ready_at=0)
                    finalized.append(key)
            if retry_authorization is not None:
                from radle_retry_policy import eligible, event_for, apply, resumable
                policy = retry_authorization
                candidates = [k for k, s in states.items()
                              if k in selected and repair_candidate(s, policy, max_attempts)]
                previously = [k for k, s in states.items() if policy['id'] in s.get('retry_authorizations', [])]
                if len(set(candidates + previously)) > policy['max_pairs']:
                    raise ValueError('Retry candidates exceed the explicit maximum pair count')
                # Explicit pass selects only its own grants, never ordinary or older unused authority.
                pending = []
                if not paused:
                    for key in candidates:
                        event = event_for(key, states[key], policy)
                        append(journal, event)
                        apply(states[key], event)
                    for key, state in states.items():
                        if key in selected and resumable(state, policy):
                            pending.append(key)
                if checkpoint:
                    checkpoint(states)
            if not paused and retry_authorization is None:
                if repair_round in {2, 3, 4}:
                    for key, state in states.items():
                        if (key in selected and state['status'] == 'failed'
                                and state.get('repair_attempt') == state['attempts']
                                and (state.get('repair_round', 1) in {1, 2, 3} if repair_round == 4 else state.get('repair_round', 1) == repair_round - 1)
                                and state['value'].get('repair_outcome') in ({'terminal', 'retry', 'quota'} if repair_round == 4 else {'terminal', 'retry'})
                                and not state['value'].get('remote_outcome_unknown')):
                            attempt = state['attempts'] + 1
                            append(journal, {'type': f'repair_round{repair_round}_authorized', 'key': key,
                                            'attempt': attempt, 'authorization': {2: '20261010-user-round2', 3: '20261011-user-round3', 4: '20261015-user-round4'}[repair_round]})
                            state.update(repair_round=repair_round, repair_attempt=attempt)
                        if (key in selected and state.get('repair_round') == repair_round
                                and state['status'] == 'failed'
                                and state['attempts'] < state['repair_attempt']):
                            state['ready_at'] = 0
                            pending.append(key)
                for key, state in states.items():
                    if repair_round != 1 or key not in selected or state['status'] not in {'uncertain', 'terminal', 'rejected'}:
                        continue
                    if 'repair_attempt' not in state:
                        attempt = state['attempts'] + 1
                        append(journal, {'type': 'repair_authorized', 'key': key, 'attempt': attempt})
                        state['repair_attempt'] = attempt
                    if state['attempts'] < state['repair_attempt']:
                        state['ready_at'] = 0
                        pending.append(key)
        active = {}
        pacing = model_pacing(states)
        calls = 0
        last_heartbeat = time.monotonic()
        def report(event, key=None):
            if on_event:
                try:
                    on_event(event, key, states, tuple(active.values()))
                    if paused and active and event != 'pausing':
                        on_event('pausing', None, states, tuple(active.values()))
                except Exception:
                    try:
                        warnings.warn("Progress display failed; collection and saving continue.", RuntimeWarning)
                    except Exception:
                        # A warnings-as-errors policy must not turn a UI fault into a collection fault.
                        pass
        report("resumed")
        for key in finalized:
            report('saved', key)
            if checkpoint:
                checkpoint(states)
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            while active or (pending and not paused and not stop.is_set()):
                try:
                    # Do not refill until all observed completions have been saved.
                    while pending and len(active) < concurrency and not paused and not stop.is_set():
                        now = time.time()
                        eligible = recovery[:1] if recovery else pending
                        ready = [k for k in eligible if k in pending and states[k]["ready_at"] <= now
                                 and pacing.get(by_key[k].model, {}).get('until', 0) <= now
                                 and not (pacing.get(by_key[k].model, {}).get('limited', False)
                                          and any(by_key[a].model == by_key[k].model for a in active.values()))]
                        active_models = {by_key[k].model for k in active.values()}
                        # Spread ready work across models; fill spare slots when no alternative is ready.
                        key = next((k for k in ready if by_key[k].model not in active_models),
                                   ready[0] if ready else None)
                        if key is None:
                            break
                        pending.remove(key)
                        state = states[key]
                        attempt = state["attempts"] + 1
                        append(journal, {"type": "start", "key": key, "attempt": attempt})
                        state.update(status="uncertain", attempts=attempt)
                        # Workers get a private request; only the coordinator sees states.
                        job = Job(**json.loads(encode(asdict(by_key[key]))))
                        active[pool.submit(call, job, attempt)] = key
                        calls += 1
                        report("started", key)
                    if time.monotonic() - last_heartbeat >= heartbeat_seconds:
                        report("heartbeat")
                        last_heartbeat = time.monotonic()
                    if not active:
                        if pending and not paused and not stop.is_set():
                            next_ready = min(max(states[k]['ready_at'], pacing.get(by_key[k].model, {}).get('until', 0)) for k in pending)
                            stop.wait(min(.05, max(.001, next_ready - time.time())))
                        continue
                    done, _ = wait(active, timeout=.05, return_when=FIRST_COMPLETED)
                    for future in done:
                        key = active[future]
                        state = states[key]
                        try:
                            outcome = future.result()
                            if not isinstance(outcome, Outcome) or outcome.status not in STATUSES:
                                raise ValueError("Invalid adapter result")
                            if not math.isfinite(outcome.retry_after) or outcome.retry_after < 0:
                                raise ValueError("Invalid retry delay")
                            encode(outcome.value)
                        except Exception as exc:
                            # Do not journal provider exception text: it may contain secrets.
                            outcome = Outcome("uncertain", {"error_type": type(exc).__name__})
                        account_failure = outcome.status in {'quota', 'blocked'}
                        model = by_key[key].model
                        if outcome.value.get('http_status') == 429:
                            policy = dict(updated_at=time.time(),
                                          until=max(pacing.get(model, {}).get('until', 0),
                                                    time.time() + outcome.retry_after), limited=True)
                            pacing[model] = policy
                            outcome.value = dict(outcome.value, model_pacing=policy)
                        elif outcome.status in {'success', 'flagged'} and model in pacing:
                            policy = dict(updated_at=time.time(), until=pacing[model]['until'], limited=False)
                            pacing[model] = policy
                            outcome.value = dict(outcome.value, model_pacing=policy)
                        replacement = (first_503_seen is not None and key not in seen_503
                                       and not state.get('first_503_replacement')
                                       and outcome.status == 'retry' and outcome.value.get('http_status') == 503)
                        if replacement:
                            record_503_replacement(state, dict(status=outcome.status, value=outcome.value))
                            seen_503.add(key)
                        if retry_authorization is not None and outcome.status in {'terminal', 'retry'}:
                            outcome.retry_after = max(outcome.retry_after, retry_authorization['spacing_seconds'])
                            if state['attempts'] < state['repair_attempt']:
                                outcome.status = 'retry'
                        if ((state.get('repair_attempt') == state['attempts']
                             or (retry_authorization is not None and outcome.status in {'uncertain', 'quota', 'blocked', 'rejected'}))
                                and outcome.status not in {'success', 'flagged'}):
                            value = dict(outcome.value, repair_outcome=outcome.status)
                            if outcome.status == 'uncertain':
                                value['remote_outcome_unknown'] = True
                            outcome = Outcome('failed', value, outcome.retry_after)
                        if outcome.status == "retry" and not has_attempt(state, max_attempts):
                            outcome.status = "terminal"
                        ready_at = time.time() + outcome.retry_after
                        event = {"type": "result", "key": key,
                                         "attempt": state["attempts"], "status": outcome.status,
                                         "value": outcome.value, "ready_at": ready_at}
                        if replacement:
                            event['first_503_replacement'] = True
                        append(journal, event)
                        state.update(status=outcome.status, value=outcome.value, ready_at=ready_at)
                        del active[future]
                        if key in recovery:
                            recovery.remove(key)
                            if recovery_prior[key] == "quota" and outcome.status not in {"success", "flagged", "rejected"}:
                                paused = True
                        if account_failure:
                            paused = True
                        elif outcome.status == "retry":
                            pending.append(key)
                        report("saved", key)
                        if checkpoint:
                            checkpoint(states)
                except KeyboardInterrupt:
                    # Stop dispatching, retain and save already submitted responses.
                    stop.set()
        report("stopped")
        return {"calls": calls, "states": states,
                "complete": all(s["status"] in {"success", "flagged", "terminal", "failed"}
                                for s in states.values()),
                "paused": paused or stop.is_set()}
