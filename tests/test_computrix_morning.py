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
