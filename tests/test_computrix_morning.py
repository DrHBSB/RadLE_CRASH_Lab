"""Contract regressions for the exact Computrix LingSante route."""

from copy import deepcopy
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from httpx import Request
from openai import APITimeoutError
from openai.types.chat import ChatCompletion

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from radle_direct_morning import ComputrixMorningClient
from radle_collection_admission import load_config
from radle_error_evidence import evidence_summary, retry_review
from radle_retry_policy import TIMEOUT_REPLACEMENT_ID, eligible


MODEL_ID = 'lingsante-3.1-air-vl'
MODEL = dict(name='lingsante_3_1_air_vl_computrix', id=MODEL_ID, provider='computrix_direct',
             omit_sampling=True, require_readable_reasoning=True, supported_reasoning_efforts=[],
             expected_returned_model_ids=[MODEL_ID], expected_provider='Computrix',
             extra={'enable_thinking': True})
WIRE = {
    'id': 'fixture', 'object': 'chat.completion', 'created': 1, 'model': MODEL_ID,
    'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
        'role': 'assistant', 'content': '{"diagnosis":"square","likert_score":4}',
        'reasoning_content': 'The middle shape has four equal sides and right angles.'}}],
    'usage': {'prompt_tokens': 103, 'completion_tokens': 141, 'total_tokens': 244,
              'completion_tokens_details': {'reasoning_tokens': 125}},
}


def make_client(wire):
    client = ComputrixMorningClient('fixture-key')
    client._client = Mock()
    create = client._client.chat.completions.create
    create.return_value = ChatCompletion.model_validate(wire)
    return client, create


def test_computrix_synthetic_preflight_uses_the_shared_chat_contract():
    client, create = make_client(WIRE)
    receipt, = client.preflight({'output_cap': 32768}, [MODEL])
    assert client.with_options(max_retries=0, timeout=600) is client
    params = create.call_args.kwargs
    assert params['model'] == MODEL_ID
    assert params['max_tokens'] == 32768
    assert params['extra_body'] == {'enable_thinking': True}
    assert 'temperature' not in params
    assert params['messages'][0]['content'][1]['image_url']['url'].startswith('data:image/png;base64,')
    assert receipt['returned_model'] == MODEL_ID
    assert receipt['diagnosis'] == 'square'
    assert receipt['finish_reason'] == 'stop'
    assert (receipt['prompt_tokens'], receipt['completion_tokens'], receipt['reasoning_tokens']) == (103, 141, 125)
    assert receipt['reasoning_characters'] == len(WIRE['choices'][0]['message']['reasoning_content'])
    assert client.spending_preflight([MODEL], 32768)['status'] == 'available'
    assert create.call_count == 1


@pytest.mark.parametrize('failure', ['wrong_model', 'wrong_shape', 'missing_reasoning', 'missing_usage'])
def test_computrix_preflight_rejects_incomplete_or_incompatible_replies(failure):
    wire = deepcopy(WIRE)
    if failure == 'wrong_model':
        wire['model'] = 'lingsante-3.1-flash'
    if failure == 'wrong_shape':
        wire['choices'][0]['message']['content'] = '{"diagnosis":"circle","likert_score":4}'
    if failure == 'missing_reasoning':
        wire['choices'][0]['message'].pop('reasoning_content')
    if failure == 'missing_usage':
        wire.pop('usage')
    client, _ = make_client(wire)
    with pytest.raises(RuntimeError, match='Computrix|Returned model mismatch'):
        client.preflight({'output_cap': 32768}, [MODEL])


def test_lingsante_profile_enables_two_slots_and_bounded_repairs():
    path = Path(__file__).resolve().parents[1] / 'configs/radle_collection_lingsante_computrix.json'
    config = load_config(path)
    assert config['concurrency'] == 2
    assert config['automatic_repair'] is True
    assert config['retry_authorization']['attempts_per_pair'] == 2
    assert config['retry_authorization']['include_exhausted'] is True


def test_computrix_sdk_timeout_maps_to_the_existing_first_timeout_grant():
    client, create = make_client(WIRE)
    create.side_effect = APITimeoutError(request=Request('POST', 'https://maas-api.computrix.ai'))
    with pytest.raises(TimeoutError) as error:
        client.create(model=MODEL_ID, native_payload={'model': MODEL_ID},
                      extra_body={'transport': 'computrix_direct'})
    value = dict(execution_stage='request_error', error_type=type(error.value).__name__,
                 http_status=None, error_receipt={'sha256': 'fixture'})
    policy = dict(id=TIMEOUT_REPLACEMENT_ID, max_pairs=200, attempts_per_pair=1, spacing_seconds=60,
                  include_uncertain=True, include_quota=False, include_exhausted=False)
    assert eligible(dict(status='uncertain', attempts=1, value=value), policy)
    assert not eligible(dict(status='uncertain', attempts=2, value=value), policy)
    with pytest.raises(RuntimeError, match='Computrix synthetic request failed \\(TimeoutError\\)'):
        client.preflight({'output_cap': 32768}, [MODEL])


def test_progress_evidence_distinguishes_explicit_timeout_and_policy_filter():
    key = '["1","lingsante_3_1_air_vl_computrix"]'
    timeout = dict(status='uncertain', attempts=1, value={
        'execution_stage': 'request_error', 'error_type': 'TimeoutError', 'error_receipt': {'sha256': 'fixture'},
    })
    assert 'Request timed out.' in evidence_summary(key, timeout)
    filtered = dict(status='rejected', attempts=1, value={
        'reason': 'provider_policy_rejection', 'response_metadata': {'finish_reason': 'content_filter', 'content_length': 0},
    })
    assert retry_review(key, filtered)['review_action'] == 'retain_refusal_no_automatic_retry'


def test_computrix_caps_all_reasoning_before_the_permissive_answer_parser():
    import radle_benchmark as benchmark
    from radle_attempt_artifacts import response_metadata

    wire = deepcopy(WIRE)
    choice = wire['choices'][0]
    choice['finish_reason'] = 'length'
    choice['message'] = {'role': 'assistant', 'content': 'Possible answer: {"diagnosis":"square","likert_score":4}. Continue comparing...'}
    wire['usage'].update(completion_tokens=32768, total_tokens=32871,
                         completion_tokens_details={'reasoning_tokens': 32768})
    client, _ = make_client(wire)
    response = client.create(model=MODEL_ID, native_payload={'model': MODEL_ID, 'max_tokens': 32768},
                             extra_body={'transport': 'computrix_direct'})
    archived = response._radle_original_response
    assert archived['native_response'] == wire
    assert response_metadata(archived)['content_length'] == 0
    assert benchmark.extract_result(response, 0, {}, False, MODEL)['Diagnosis_' + MODEL['name']] == 'PARSE_FAILED'


def test_read_only_audit_projects_only_the_latest_verified_cap_nonanswers(monkeypatch):
    from hashlib import sha256
    from io import StringIO
    import json
    import radle_benchmark as benchmark
    import radle_collection_admission as admission
    import radle_job_queue as queue
    import radle_attempt_ledger as ledger

    name = MODEL['name']
    key = queue.encode(['1', name])
    saved = f'Master_Case_ID,Diagnosis_{name},Likert_{name},Prompt_Tokens_{name},Total_Tokens_Out_{name}\n1,square,4,100,32768\n'
    state = {'status': 'flagged', 'attempts': 2, 'value': {}}
    checkpoint = {'csv_sha256': sha256(saved.encode()).hexdigest(), 'states': {key: state}}
    path = Path('synthetic-results.csv')
    records = dict(case='1', model=name, event='result', event_attempt=2, response_attempt=2,
                   response_evidence_source='verified_response_artifact', transport='computrix_direct',
                   finish_reason='length', completion_tokens=32768, reasoning_tokens=32768)
    monkeypatch.setattr(Path, 'exists', lambda self: self.name in {path.name, 'checkpoint.json'})
    monkeypatch.setattr(Path, 'read_bytes', lambda self: {
        path.name: saved.encode(), 'checkpoint.json': json.dumps(checkpoint).encode(), 'events.jsonl': b'{}\n',
    }[self.name])
    monkeypatch.setattr(Path, 'read_text', lambda self, **kwargs: self.read_bytes().decode())
    monkeypatch.setattr(benchmark, 'file_sha256', lambda self: 'fixture')
    monkeypatch.setattr(queue, 'replay', lambda *args: {key: state})
    native_exists = benchmark.os.path.exists
    monkeypatch.setattr(benchmark.os.path, 'exists', lambda value: value == path or native_exists(value))
    load_csv = benchmark.pd.read_csv
    monkeypatch.setattr(benchmark.pd, 'read_csv', lambda *args, **kwargs: load_csv(StringIO(saved), **kwargs))
    monkeypatch.setattr(ledger, 'read_ledger', lambda *args: [dict(records, event_attempt=1, response_attempt=1)])
    audit = benchmark.audit_saved_collection(path, [MODEL], 1, 32768)
    assert len(audit['final_audit']['analysis_flags']) == 1
    monkeypatch.setattr(ledger, 'read_ledger', lambda *args: [dict(records, response_evidence_source='response_metadata')])
    audit = benchmark.audit_saved_collection(path, [MODEL], 1, 32768)
    assert audit['output_cap_nonanswer_pairs'] == []
    monkeypatch.setattr(ledger, 'read_ledger', lambda *args: [records])
    audit = benchmark.audit_saved_collection(path, [MODEL], 1, 32768)
    assert audit['output_cap_nonanswer_pairs'] == [('1', name)]
    assert audit['final_audit']['bucket_summary'].to_dict('records') == [{'bucket': 'terminal', 'cells': 1}]
    assert benchmark.audit_repair_target_count(audit['final_audit']) == 0
    assert audit['inference_calls'] == 0 and audit['unresolved_pairs'] == []
    assert admission.saved_collection_complete(benchmark, {'raw_results_csv': path}, [MODEL],
                                               {'expected_cases': 1, 'output_cap': 32768})


def test_same_config_repair_grants_only_archived_target_and_resumes_once(monkeypatch):
    import radle_attempt_artifacts as artifacts
    import radle_job_queue as queue
    import radle_retry_policy as retry

    name = MODEL['name']
    identity = dict(case='43', model=name, journal_attempt=1)
    value = dict(request_identity=identity, response_receipt={'sha256': 'fixture'})
    state = dict(status='flagged', attempts=1, value=value)
    raw = deepcopy(WIRE)
    raw['transport'] = 'computrix_direct'
    raw['choices'][0]['finish_reason'] = 'length'
    raw['usage'].update(completion_tokens=32768, completion_tokens_details={'reasoning_tokens': 32768})
    monkeypatch.setattr(artifacts, 'read_verified', lambda receipt: {
        'identity': identity, 'stage': 'response_received', 'payload': raw,
    })
    policy = retry.computrix_cap_repair_policy()
    key = queue.encode(['43', name])
    assert not retry.eligible(state, dict(policy, id='generic'))
    assert not retry.eligible(dict(state, value=dict(value, request_identity=dict(identity, case='99'))), policy)
    with pytest.raises(ValueError, match='key differs'):
        retry.event_for(queue.encode(['170', name]), state, policy)
    event = retry.event_for(key, state, policy)
    retry.apply(state, event)
    assert state['repair_attempt'] == 3 and retry.resumable(state, policy)
    assert not retry.eligible(state, policy)
    assert retry.resumable(dict(state, attempts=2, status='retry'), policy)
    assert not retry.resumable(dict(state, attempts=2, status='flagged'), policy)
    assert not retry.resumable(dict(state, attempts=3, status='failed'), policy)


def test_private_promotion_waits_for_both_targeted_outcomes():
    import pandas as pd
    import radle_retry_policy as retry

    rows = [dict(case=c, model=m, retry_policy_id=retry.COMPUTRIX_CAP_REPAIR_ID)
            for c, m in sorted(retry.COMPUTRIX_CAP_REPAIR_PAIRS)]
    audit = dict(attempt_ledger=pd.DataFrame(rows), output_cap_nonanswer_pairs=[], unresolved_pairs=[])
    retry.require_computrix_cap_repair_closed(audit)
    failure = dict(Master_Case_ID='43', model=MODEL['name'], status='failed', attempts=3)
    retry.require_computrix_cap_repair_closed(dict(audit, unresolved_pairs=[failure]))
    with pytest.raises(RuntimeError, match='requires closed outcomes'):
        retry.require_computrix_cap_repair_closed(dict(audit, unresolved_pairs=[dict(failure, attempts=2)]))
    with pytest.raises(RuntimeError, match='requires closed outcomes'):
        retry.require_computrix_cap_repair_closed(dict(audit, attempt_ledger=pd.DataFrame(rows[:1])))
