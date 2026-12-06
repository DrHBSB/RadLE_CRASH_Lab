"""Read-only route checks and optional bounded synthetic smoke for Morning additions."""
import argparse
import base64
import csv
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import radle_collection_admission as admission


DIRECT_MODELS = {
    'anthropic/claude-fable-5.2': (
        'ANTHROPIC_API_KEY', 'claude-fable-5-2',
        'https://api.anthropic.com/v1/models/claude-fable-5-2'),
    'google/gemini-4-carbon': (
        'GEMINI_API_KEY', 'gemini-4-carbon',
        'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-carbon'),
    'google/gemini-4-argon': (
        'GEMINI_API_KEY', 'gemini-4-argon',
        'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-argon'),
    'google/gemini-4-hydrogen': (
        'GEMINI_API_KEY', 'gemini-4-hydrogen',
        'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen'),
    'google/gemini-4-neon': (
        'GEMINI_API_KEY', 'gemini-4-neon',
        'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-neon'),
}

SMOKE_PROMPT = ('This is a synthetic non-medical image. Identify the shape using its single-word name. '
                'Return only JSON with diagnosis (string) and likert_score (integer 0 through 4).')
DIRECT_SMOKE_PROMPT = ('This is a synthetic non-medical image with three symbols. Compare their positions and outlines. '
                       'Identify the black shape whose center is horizontally between the other two, using its '
                       'single-word name. Return only JSON with diagnosis (string) and likert_score (integer 0 through 4).')


def load_key(credential='OPENROUTER_API_KEY'):
    key = os.environ.get(credential)
    if key:
        return key
    env_file = ROOT / 'radle_api_keys.env'
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8-sig').splitlines():
            if line.strip().startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            if name.strip() == credential:
                key = value.strip().strip('"\'')
    if not key:
        raise RuntimeError(f'{credential} is unavailable')
    return key


def validate_smoke_fields(fields, model):
    name = model['name']
    diagnosis = str(fields.get('Diagnosis_' + name, '')).strip()
    likert = fields.get('Likert_' + name)
    if not diagnosis or diagnosis == 'PARSE_FAILED' or str(likert) not in {'0', '1', '2', '3', '4'}:
        raise ValueError('Synthetic response does not meet the RadLE answer schema')
    reasoning = str(fields.get('Reasoning_Raw_' + name, '')).strip()
    if model.get('require_readable_reasoning') and not reasoning:
        raise ValueError('Synthetic response lacks readable reasoning')
    return len(reasoning)


def select_models(models, requested):
    if not requested:
        return models
    found = [model for model in models if model['id'] in requested or model['name'] in requested]
    matched = {value for model in found for value in (model['id'], model['name'])}
    if set(requested) - matched:
        raise ValueError('Requested model is absent from the configured additions')
    return found


def direct_metadata(model, cap):
    route = DIRECT_MODELS.get(model['id'])
    if route is None:
        raise ValueError(f"No direct metadata route configured for {model['id']}")
    credential, native, url = route
    key = load_key(credential)
    is_gemini = credential == 'GEMINI_API_KEY'
    headers = ({'x-goog-api-key': key} if is_gemini else
               {'x-api-key': key, 'anthropic-version': '2023-06-01'})
    try:
        with urlopen(Request(url, headers=headers), timeout=20) as response:
            data = json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f'{native}: model metadata returned HTTP {exc.code}') from None
    except (URLError, TimeoutError, ValueError):
        raise RuntimeError(f'{native}: model metadata unavailable') from None
    if is_gemini:
        valid = (data.get('name') == 'models/' + native
                 and 'generateContent' in data.get('supportedGenerationMethods', [])
                 and data.get('thinking') is True
                 and (data.get('outputTokenLimit') or 0) >= cap)
    else:
        valid = data.get('id') == native
    if not valid:
        raise RuntimeError(f'{native}: direct model identity or capabilities differ')
    return dict(id=model['id'], direct_model=native, credential=credential,
                metadata_authenticated=True, retention_verified=False)


def smoke_image(*, comparison=False):
    from PIL import Image, ImageDraw

    if comparison:
        picture = Image.new('RGB', (192, 64), 'white')
        draw = ImageDraw.Draw(picture)
        draw.rectangle((10, 15, 43, 48), fill='black')
        draw.ellipse((78, 14, 114, 50), fill='black')
        draw.polygon([(164, 14), (144, 50), (184, 50)], fill='black')
        return picture
    picture = Image.new('RGB', (32, 32), 'white')
    ImageDraw.Draw(picture).ellipse((5, 5, 26, 26), fill='black')
    return picture


def smoke(model, key, cap):
    from openai import OpenAI
    import radle_benchmark as benchmark

    encoded = io.BytesIO()
    smoke_image().save(encoded, format='PNG')
    content = [
        {'type': 'text', 'text': SMOKE_PROMPT},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' +
         base64.b64encode(encoded.getvalue()).decode('ascii')}}]
    params = benchmark.build_api_params(model, content, cap, benchmark.UNIVERSAL_TEMPERATURE)
    client = OpenAI(api_key=key, base_url='https://openrouter.ai/api/v1', max_retries=0,
                    timeout=240, default_headers={'X-OpenRouter-Cache': 'false'})
    start = time.monotonic()
    response = client.chat.completions.create(**params)
    fields = benchmark.extract_result(response, time.monotonic() - start, params, False, model)
    reasoning_characters = validate_smoke_fields(fields, model)
    if response.choices[0].finish_reason != 'stop':
        raise ValueError('Synthetic response did not finish normally')
    return {'model': model['id'], 'returned_model': response.model,
            'provider': fields['Provider_' + model['name']], 'requested_effort': model['extra']['reasoning'],
            'finish_reason': response.choices[0].finish_reason, 'reasoning_characters': reasoning_characters,
            'prompt_tokens': fields['Prompt_Tokens_' + model['name']],
            'completion_tokens': fields['Total_Tokens_Out_' + model['name']],
            'reasoning_tokens': fields['Reasoning_Tokens_' + model['name']],
            'generation_id': response.id, 'pass': True}


def direct_smoke(models, client, cap):
    """Send one synthetic case through the production collector and verify its saved evidence."""
    import radle_benchmark as benchmark
    from radle_attempt_artifacts import read_verified
    from radle_concurrent_collection import collect
    from radle_job_queue import encode, replay

    with tempfile.TemporaryDirectory(prefix='radle-smoke-') as directory:
        root = Path(directory)
        images = root / 'images'
        images.mkdir()
        smoke_image(comparison=True).save(images / '1.png')
        output = root / 'results.csv'
        collect(benchmark, client=client, image_folder=images, output_csv=output,
                models=models, prompt=DIRECT_SMOKE_PROMPT, max_output_tokens=cap,
                concurrency=2, max_attempts=1, allow_partial_result=True)
        with output.open(encoding='utf-8-sig', newline='') as stream:
            row, = csv.DictReader(stream)
        journal = root / 'results.csv.concurrent' / 'queue' / 'events.jsonl'
        with journal.open(encoding='utf-8') as stream:
            manifest = json.loads(stream.readline())
        states = replay(journal, manifest)
        if row['Master_Case_ID'] != '1' or set(states) != {encode(['1', m['name']]) for m in models}:
            raise ValueError('Synthetic queue and results do not match the requested cohort')
        receipts = []
        for model in models:
            state = states[encode(['1', model['name']])]
            if state['status'] == 'success':
                receipts.append(verify_direct_smoke(row, state, model, cap, read_verified))
            else:
                result = state['value']
                receipt = {'model': model['id'], 'status': state['status'], 'attempts': state['attempts'],
                           'http_status': result.get('http_status'), 'pass': False}
                if result.get('response_receipt'):
                    archived = read_verified(result['response_receipt'])
                    native = archived['payload']['native_response']
                    receipt.update(returned_model=native.get('modelVersion'),
                                   finish_reason=(native.get('candidates') or [{}])[0].get('finishReason'),
                                   native_usage=native.get('usageMetadata'),
                                   request_sha256=archived['identity']['request_sha256'],
                                   response_sha256=result['response_receipt']['sha256'])
                receipts.append(receipt)
        return receipts


def verify_direct_smoke(row, state, model, cap, read_verified):
    name = model['name']

    def field(key):
        return row[f'{key}_{name}']

    if state['status'] != 'success' or state['attempts'] != 1:
        raise ValueError(f'{name}: synthetic request was not accepted on its first attempt')
    result = state['value']
    dispatch = read_verified(result['dispatch_receipt'])
    prepared = read_verified(dispatch['payload']['prepared'])
    response = read_verified(result['response_receipt'])
    if not dispatch['identity'] == prepared['identity'] == response['identity'] == result['request_identity']:
        raise ValueError(f'{name}: attempt evidence does not share one request identity')
    raw = response['payload']['native_response']
    candidate, *_ = raw['candidates']
    parts = candidate['content']['parts']
    thoughts = '\n\n'.join(part.get('text', '') for part in parts if part.get('thought'))
    answer = json.loads(''.join(part.get('text', '') for part in parts if not part.get('thought')))
    reasoning_characters = validate_smoke_fields(row, model)
    extra = json.loads(field('Actual_Request_Extra'))
    retry = json.loads(field('Reasoning_Retry_Metadata'))
    effort = model['extra']['reasoning']['effort']
    route = 'google_gemini_direct'
    details = prepared['payload']
    native = model['id'].removeprefix('google/')
    if (details['native_model'] != native or details['transport'] != route
            or details['max_output_tokens'] != cap or details['reasoning_retry'] != retry
            or retry['selected_effort'] != effort or retry['changed']
            or extra['max_output_tokens'] != cap or extra['reasoning']['effort'] != effort
            or extra['transport'] != route or field('Transport') != route
            or field('Reasoning_Effort_Requested') != effort):
        raise ValueError(f'{name}: saved request settings differ from the smoke contract')
    if (candidate['finishReason'] != 'STOP' or raw['modelVersion'] not in model['expected_returned_model_ids']
            or field('Actual_Provider_Model') != raw['modelVersion'] or field('OpenRouter_Response_Model') != raw['modelVersion']
            or field('Provider') != model['expected_provider'] or not raw.get('responseId')
            or field('Reasoning_Raw').strip() != thoughts.strip()
            or answer.get('diagnosis', '').strip().casefold() != 'circle'
            or answer['diagnosis'] != field('Diagnosis') or type(answer.get('likert_score')) is not int
            or answer['likert_score'] != int(field('Likert')) or json.loads(field('Raw_Response')) != answer):
        raise ValueError(f'{name}: saved diagnosis, reasoning or response provenance differs from the native response')
    usage = raw['usageMetadata']
    prompt = usage['promptTokenCount']
    visible = usage['candidatesTokenCount']
    reasoning = usage['thoughtsTokenCount']
    saved_usage = json.loads(field('Usage_JSON'))
    if (not all(type(value) is int and value > 0 for value in (prompt, visible, reasoning))
            or not prompt == int(field('Prompt_Tokens')) == saved_usage['prompt_tokens']
            or not visible + reasoning == int(field('Total_Tokens_Out')) == saved_usage['completion_tokens']
            or not reasoning == int(field('Reasoning_Tokens')) == saved_usage['completion_tokens_details']['reasoning_tokens']):
        raise ValueError(f'{name}: native token counts differ from saved usage')
    return {'model': model['id'], 'returned_model': raw['modelVersion'], 'provider': field('Provider'),
            'transport': route, 'requested_effort': effort, 'output_cap': cap, 'finish_reason': 'STOP',
            'diagnosis': field('Diagnosis'), 'likert': answer['likert_score'], 'reasoning_characters': reasoning_characters,
            'prompt_tokens': prompt, 'visible_output_tokens': visible, 'completion_tokens': visible + reasoning,
            'reasoning_tokens': reasoning, 'generation_id': raw['responseId'],
            'request_sha256': result['request_identity']['request_sha256'],
            'response_sha256': result['response_receipt']['sha256'], 'pass': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'configs/radle_collection.json'))
    parser.add_argument('--smoke', action='store_true', help='make one synthetic inference per new model')
    parser.add_argument('--direct', action='store_true', help='check native provider model metadata and optionally run a Gemini smoke')
    parser.add_argument('--model', action='append', help='limit checks to a configured model ID or name')
    parser.add_argument('--smoke-output-cap', type=int, help='OpenRouter smoke cap (default 8192). Direct smoke uses the config cap.')
    args = parser.parse_args()
    config = admission.load_config(args.config)
    models = select_models(config.get('new_models') or [], args.model)
    if not models:
        raise ValueError('The preflight requires explicit new_models')
    if config.get('transport') == 'computrix_direct':
        if not args.smoke:
            parser.error('Computrix preflight requires --smoke for one synthetic request')
        if args.smoke_output_cap is not None and args.smoke_output_cap != config['output_cap']:
            parser.error('Computrix smoke uses the configured collection cap')
        from radle_direct_morning import ComputrixMorningClient

        client = ComputrixMorningClient(load_key('COMPUTRIX_API_KEY'))
        for receipt in client.preflight(config, models):
            print(json.dumps({'smoke': receipt}))
        return
    if args.direct:
        if args.smoke and any(DIRECT_MODELS.get(model['id'], (None,))[0] != 'GEMINI_API_KEY' for model in models):
            parser.error('Direct smoke requires only Gemini models')
        if args.smoke_output_cap is not None and args.smoke_output_cap != config['output_cap']:
            parser.error('Direct smoke uses the configured collection cap')
        print(json.dumps({'metadata': [direct_metadata(model, config['output_cap']) for model in models]}))
        if args.smoke:
            from radle_direct_morning import DirectMorningClient

            client = DirectMorningClient(None, load_key('GEMINI_API_KEY'))
            receipts = direct_smoke(models, client, config['output_cap'])
            for receipt in receipts:
                print(json.dumps({'smoke': receipt}))
            if any(not receipt['pass'] for receipt in receipts):
                raise SystemExit(1)
        return
    key = load_key()
    routes = admission.preflight(config, models, key)
    print(json.dumps({'metadata': [{'id': r['id'], 'canonical_id': r['canonical_id'],
                                  'zdr_verified': r['zdr_verified'],
                                  'reasoning_profile': r['reasoning_profile']} for r in routes]}))
    if args.smoke:
        for model in models:
            print(json.dumps({'smoke': smoke(model, key, args.smoke_output_cap or 8192)}))


if __name__ == '__main__':
    main()
