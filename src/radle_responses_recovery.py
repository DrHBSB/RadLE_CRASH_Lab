"""Verify and reprocess a completed OpenRouter response without inference."""
import copy
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from radle_attempt_artifacts import read_verified, response_metadata


def completed_archive(state, journal):
    value = state['value']
    receipt = value.get('response_receipt')
    identity = value.get('request_identity')
    if (state['status'] != 'blocked' or value.get('execution_stage') != 'local_response_processing'
            or value.get('response_received') is not True or value.get('remote_outcome_unknown')
            or not receipt or not identity):
        return None
    artifact = load_artifact(receipt, identity, 'response_received', journal)
    raw = artifact['payload']
    if raw.get('status') == 'completed' and raw.get('model', '').startswith('openai/') and raw.get('id'):
        return artifact
    return None


def load_artifact(receipt, identity, stage, journal):
    filename = Path(receipt['path']).name
    if filename != f"{identity['attempt_id']}.{stage}.{receipt['sha256']}.json":
        raise ValueError('Archived attempt filename mismatch')
    artifact = read_verified(dict(receipt, path=str(Path(journal).parent.parent/'attempt_artifacts'/filename)))
    if artifact['identity'] != identity or artifact['stage'] != stage:
        raise ValueError('Archived attempt identity mismatch')
    return artifact


def validate_metadata(raw, metadata, model):
    accepted = set(model.get('expected_returned_model_ids', []))
    if (not metadata or metadata.get('id') != raw.get('id')
            or metadata.get('provider_name') != model.get('expected_provider')
            or metadata.get('model') not in accepted - {model['id']}
            or raw.get('model') not in accepted):
        raise ValueError('Archived generation provider or snapshot cannot be verified')
    usage = raw.get('usage') or {}
    comparisons = ((metadata.get('total_cost'), usage.get('cost')),
                   (metadata.get('native_tokens_prompt'), usage.get('input_tokens')),
                   (metadata.get('native_tokens_completion'), usage.get('output_tokens')),
                   (metadata.get('native_tokens_reasoning'), (usage.get('output_tokens_details') or {}).get('reasoning_tokens')))
    if any(a is None or b is None or Decimal(str(a)) != Decimal(str(b)) for a,b in comparisons):
        raise ValueError('Archived generation usage differs from read-only metadata')


def recover_fields(rb, client, state, journal, model, content, cap, temperature):
    import pandas as pd
    original = completed_archive(state, journal)
    if original is None or model.get('api_surface') != 'responses':
        return None
    identity = original['identity']
    value = state['value']
    dispatch = load_artifact(value['dispatch_receipt'], identity, 'dispatch_entered', journal)
    prepared = load_artifact(dispatch['payload']['prepared'], identity, 'prepared', journal)['payload']
    decision = prepared['reasoning_retry']
    requested = copy.deepcopy(model)
    requested['extra']['reasoning']['effort'] = decision['selected_effort']
    params = rb.build_api_params(requested, content, cap, temperature)
    digest = hashlib.sha256(json.dumps(params, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')).hexdigest()
    if (identity['journal_attempt'] != state['attempts'] or prepared['api_surface'] != 'responses'
            or prepared['max_output_tokens'] != cap or digest != identity['request_sha256']):
        raise ValueError('Archived request does not match the frozen collection')
    raw = copy.deepcopy(original['payload'])
    rb.enrich_openrouter_provider(raw, client)
    metadata = raw.get('generation_metadata')
    validate_metadata(original['payload'], metadata, model)
    fields = rb.extract_result(rb.normalize_openrouter_responses_response(raw, model), None, params, False, model)
    name = model['name']
    fields['Timestamp_UTC_' + name] = original['recorded_utc']
    fields['Reasoning_Effort_Requested_' + name] = decision['selected_effort']
    fields['Reasoning_Retry_Metadata_' + name] = json.dumps(decision, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    info = rb.classify_cell_for_audit(pd.Series(fields), name, attempts=0, max_output_tokens=cap,
        require_token_usage=rb.requires_positive_token_usage(model), require_readable_reasoning=model.get('require_readable_reasoning', False))
    if info['bucket'] not in {'accepted', 'analysis_flag'} or info.get('needs_api_repair'):
        raise ValueError('Archived response did not pass the saved-answer audit')
    evidence = {k:metadata[k] for k in ('id','model','provider_name','total_cost','native_tokens_prompt','native_tokens_completion','native_tokens_reasoning')}
    return dict(status='success' if info['bucket']=='accepted' else 'flagged', value=dict(value,
        fields=rb.make_json_safe(fields), reason=info['reason'], response_metadata=response_metadata(raw),
        execution_stage='validated_archived_response', recovered_from_archived_response=True,
        recovered_generation=evidence))
