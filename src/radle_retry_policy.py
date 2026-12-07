"""Reusable, explicitly authorized spaced retries; never reset history."""
import hashlib
import json


TIMEOUT_REPLACEMENT_ID = 'radle-morning-first-timeout-replacement-v1'
CAP_FOLLOWUP_ID = 'radle-morning-cap-followup-v1'
RATE_LIMIT_FOLLOWUP_ID = 'radle-morning-openrouter-429-followup-v1'
RATE_LIMIT_SECOND_ID = 'radle-morning-openrouter-429-second-v1'
RATE_LIMIT_REPAIR_IDS = (RATE_LIMIT_FOLLOWUP_ID, RATE_LIMIT_SECOND_ID)
CONTENT_FILTER_FOLLOWUP_ID = 'radle-morning-openrouter-content-filter-followup-v1'
CONTENT_FILTER_SECOND_ID = 'radle-morning-openrouter-content-filter-second-v1'
COMPUTRIX_CAP_REPAIR_ID = 'radle-lingsante-archived-cap-repair-20261126'
COMPUTRIX_CAP_REPAIR_PAIRS = frozenset((case, 'lingsante_3_1_air_vl_computrix') for case in ('43', '170'))


def archived_computrix_cap_reply(state):
    from radle_attempt_artifacts import read_verified, response_metadata
    from radle_error_evidence import computrix_reasoning_only_at_cap

    value = state.get('value', {})
    identity = value.get('request_identity') or {}
    receipt = value.get('response_receipt')
    if (state['status'] != 'flagged' or state['attempts'] != 1 or not receipt
            or (identity.get('case'), identity.get('model')) not in COMPUTRIX_CAP_REPAIR_PAIRS):
        return False
    artifact = read_verified(receipt)
    return (identity.get('journal_attempt') == 1 and artifact['identity'] == identity
            and artifact['stage'] == 'response_received'
            and computrix_reasoning_only_at_cap(response_metadata(artifact['payload']), 32768))


def validate(policy):
    if (not isinstance(policy, dict) or set(policy) !=
            {'id', 'max_pairs', 'attempts_per_pair', 'spacing_seconds',
             'include_uncertain', 'include_quota', 'include_exhausted'}
            or not isinstance(policy['id'], str) or not 1 <= len(policy['id']) <= 128
            or type(policy['max_pairs']) is not int or policy['max_pairs'] < 1
            or type(policy['attempts_per_pair']) is not int or not 1 <= policy['attempts_per_pair'] <= 2
            or type(policy['spacing_seconds']) is not int or policy['spacing_seconds'] < 60
            or any(type(policy[k]) is not bool for k in
                   ('include_uncertain', 'include_quota', 'include_exhausted'))):
        raise ValueError('Invalid explicit retry policy')
    return policy


def direct_repair_passes(base_policy):
    """Use the same bounded direct repair policies for dispatch and closure."""
    return (
        base_policy,
        dict(base_policy, id=TIMEOUT_REPLACEMENT_ID, attempts_per_pair=1,
             include_uncertain=True, include_exhausted=False),
        dict(base_policy, id=CAP_FOLLOWUP_ID, attempts_per_pair=1, include_exhausted=False),
    )


def basis(state):
    result = {k: state.get(k) for k in ('status', 'attempts', 'repair_attempt', 'repair_round',
                                     'retry_authorizations', 'retry_policy')} | {
        'repair_outcome': state.get('value', {}).get('repair_outcome'),
        'remote_outcome_unknown': bool(state.get('value', {}).get('remote_outcome_unknown'))}
    if state.get('repair_attempt') is not None and not state.get('retry_policy'):
        result['repair_round'] = state.get('repair_round', 1)
    return result


def fingerprint(state):
    return hashlib.sha256(json.dumps(basis(state), sort_keys=True,
                         separators=(',', ':')).encode()).hexdigest()


def rate_limit_repair_passes(base_policy, attempts):
    """Keep each persisted grant stable when extending the repair budget."""
    if type(attempts) is not int or not 0 <= attempts <= len(RATE_LIMIT_REPAIR_IDS):
        raise ValueError('Invalid OpenRouter rate-limit repair budget')
    return [dict(base_policy, id=repair_id, attempts_per_pair=1, spacing_seconds=120,
                 include_uncertain=False, include_quota=False, include_exhausted=True)
            for repair_id in RATE_LIMIT_REPAIR_IDS[:attempts]]


def eligible(state, policy):
    validate(policy)
    value = state.get('value', {})
    status = state['status']
    authorizations = state.get('retry_authorizations', [])
    if policy['id'] == COMPUTRIX_CAP_REPAIR_ID:
        return (not authorizations and not state.get('repair_attempt')
                and policy == computrix_cap_repair_policy() and archived_computrix_cap_reply(state))
    if (policy['id'] in authorizations
            or status in {'success', 'flagged', 'rejected', 'blocked'}
            or value.get('repair_outcome') in {'rejected', 'blocked'}):
        return False
    if (status == 'uncertain' or value.get('remote_outcome_unknown')) and not policy['include_uncertain']:
        return False
    if (status == 'quota' or value.get('repair_outcome') == 'quota') and not policy['include_quota']:
        return False
    if status == 'pending' and not policy['include_exhausted']:
        return False
    if policy['id'] in RATE_LIMIT_REPAIR_IDS:
        index = RATE_LIMIT_REPAIR_IDS.index(policy['id'])
        expected_status = 'terminal' if index == 0 else 'failed'
        return (policy['attempts_per_pair'] == 1 and status == expected_status
                and value.get('http_status') == 429
                and not value.get('remote_outcome_unknown')
                and tuple(authorizations) == RATE_LIMIT_REPAIR_IDS[:index]
                and (index == 0 or state['attempts'] == state.get('repair_attempt')))
    if policy['id'] == CONTENT_FILTER_FOLLOWUP_ID:
        metadata = value.get('response_metadata') or {}
        return (policy['attempts_per_pair'] == 1 and status == 'terminal'
                and metadata.get('finish_reason') == 'content_filter'
                and value.get('response_received') is True and bool(value.get('response_receipt'))
                and not value.get('remote_outcome_unknown') and not authorizations)
    if policy['id'] == CONTENT_FILTER_SECOND_ID:
        metadata = value.get('response_metadata') or {}
        return (policy['attempts_per_pair'] == 1 and status == 'failed'
                and authorizations == [CONTENT_FILTER_FOLLOWUP_ID]
                and state['attempts'] == state.get('repair_attempt')
                and metadata.get('finish_reason') == 'content_filter'
                and value.get('response_received') is True and bool(value.get('response_receipt'))
                and not value.get('remote_outcome_unknown'))
    if TIMEOUT_REPLACEMENT_ID in authorizations:
        # A consumed timeout grant can transition only to one verified cap repair.
        from radle_reasoning_ceiling import confirmed_hit
        history = value.get('attempt_history') or {}
        metadata = value.get('response_metadata') or {}
        if (policy['id'] != CAP_FOLLOWUP_ID or policy['attempts_per_pair'] != 1
                or state['attempts'] != 2 or status != 'failed'
                or value.get('remote_outcome_unknown') or not value.get('response_received')
                or not value.get('response_receipt') or history.get('collection_attempt') != 2
                or metadata.get('content_length') != 0 or metadata.get('finish_reason') != 'length'
                or not confirmed_hit(dict(metadata, event='result', http_status=value.get('http_status'),
                                          configured_output_cap=history.get('max_output_tokens')))):
            return False
    if policy['id'] == TIMEOUT_REPLACEMENT_ID:
        return (policy['attempts_per_pair'] == 1
                and status == 'uncertain' and state['attempts'] == 1
                and value.get('execution_stage') == 'request_error'
                and value.get('error_type') == 'TimeoutError'
                and value.get('http_status') is None
                and bool(value.get('error_receipt'))
                and not value.get('response_receipt'))
    if policy['id'] == CAP_FOLLOWUP_ID:
        decision = (value.get('attempt_history') or {}).get('reasoning_retry') or {}
        return (status in {'failed', 'terminal'}
                and value.get('reason') == 'output_cap_reached_without_final_answer'
                and decision.get('selected_effort') in {'max', 'xhigh', 'high', 'medium'})
    return status in {'failed', 'terminal', 'retry', 'uncertain', 'quota', 'pending'}


def event_for(key, state, policy):
    if not eligible(state, policy):
        raise ValueError('Pair is not eligible for this retry policy')
    verify_computrix_cap_key(key, state, policy)
    return dict(type='retry_pass_authorized', key=key, attempt=state['attempts'] + policy['attempts_per_pair'],
                policy=dict(policy), prior_sha256=fingerprint(state))


def apply(state, event):
    policy = validate(event['policy'])
    verify_computrix_cap_key(event['key'], state, policy)
    if (not eligible(state, policy) or event['attempt'] != state['attempts'] + policy['attempts_per_pair']
            or event.get('prior_sha256') != fingerprint(state)):
        raise ValueError('Retry authorization does not match prior evidence')
    state['retry_authorizations'] = list(state.get('retry_authorizations', [])) + [policy['id']]
    if state.get('repair_attempt') is not None and not state.get('retry_policy'):
        state.setdefault('repair_round', 1)
    state['repair_attempt'] = event['attempt']
    state['retry_policy'] = dict(policy)


def resumable(state, policy):
    before_first = state['attempts'] == state.get('repair_attempt', 0) - policy['attempts_per_pair']
    return (state.get('retry_authorizations', [])[-1:] == [policy['id']]
            and state.get('retry_policy') == policy
            and state['attempts'] < state['repair_attempt']
            and (before_first or (not state.get('value', {}).get('remote_outcome_unknown')
                 and state.get('value', {}).get('repair_outcome') not in {'quota', 'blocked', 'rejected', 'uncertain'}))
            and (state['status'] not in {'success', 'flagged', 'rejected', 'blocked'}
                 or (policy['id'] == COMPUTRIX_CAP_REPAIR_ID and before_first
                     and archived_computrix_cap_reply(state))))


def computrix_cap_repair_policy():
    return dict(id=COMPUTRIX_CAP_REPAIR_ID, max_pairs=len(COMPUTRIX_CAP_REPAIR_PAIRS), attempts_per_pair=2,
                spacing_seconds=60, include_uncertain=False, include_quota=False, include_exhausted=False)


def verify_computrix_cap_key(key, state, policy):
    if policy['id'] == COMPUTRIX_CAP_REPAIR_ID:
        identity = state.get('value', {}).get('request_identity') or {}
        if json.loads(key) != [identity.get('case'), identity.get('model')]:
            raise ValueError('Computrix cap repair key differs from its archived response')


def require_computrix_cap_repair_closed(audit):
    ledger = audit['attempt_ledger']
    grants = ledger.loc[ledger['retry_policy_id'].eq(COMPUTRIX_CAP_REPAIR_ID)] if 'retry_policy_id' in ledger else ledger.iloc[:0]
    granted = set(zip(grants['case'], grants['model']))
    pending = audit.get('unresolved_pairs', [])
    if (granted != COMPUTRIX_CAP_REPAIR_PAIRS or audit.get('output_cap_nonanswer_pairs')
            or any((str(p['Master_Case_ID']), p['model']) not in COMPUTRIX_CAP_REPAIR_PAIRS
                   or p['status'] != 'failed' or p['attempts'] != 3 for p in pending)):
        raise RuntimeError('Private promotion requires closed outcomes from the two authorized Computrix repairs')
