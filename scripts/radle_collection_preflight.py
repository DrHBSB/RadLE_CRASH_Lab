"""Read-only route checks and optional bounded synthetic smoke for Morning additions."""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import radle_collection_admission as admission


def load_key():
    key = os.environ.get('OPENROUTER_API_KEY')
    if key:
        return key
    for line in (ROOT / 'radle_api_keys.env').read_text(encoding='utf-8-sig').splitlines():
        if line.strip().startswith('#') or '=' not in line:
            continue
        name, value = line.split('=', 1)
        if name.strip() == 'OPENROUTER_API_KEY':
            key = value.strip().strip('"\'')
    if not key:
        raise RuntimeError('OPENROUTER_API_KEY is unavailable')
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


def smoke(model, key, cap):
    from openai import OpenAI
    from PIL import Image, ImageDraw
    import radle_benchmark as benchmark

    picture = Image.new('RGB', (32, 32), 'white')
    ImageDraw.Draw(picture).ellipse((5, 5, 26, 26), fill='black')
    encoded = io.BytesIO()
    picture.save(encoded, format='PNG')
    content = [
        {'type': 'text', 'text': 'This is a synthetic non-medical image. Identify the shape. '
         'Return only JSON with diagnosis (string) and likert_score (integer 0 through 4).'},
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=str(ROOT / 'configs/radle_collection.json'))
    parser.add_argument('--smoke', action='store_true', help='make one synthetic inference per new model')
    parser.add_argument('--model', action='append', help='limit checks to a configured model ID or name')
    parser.add_argument('--smoke-output-cap', type=int, default=8192)
    args = parser.parse_args()
    config = admission.load_config(args.config)
    models = select_models(config.get('new_models') or [], args.model)
    if not models:
        raise ValueError('The preflight requires explicit new_models')
    key = load_key()
    routes = admission.preflight(config, models, key)
    print(json.dumps({'metadata': [{'id': r['id'], 'canonical_id': r['canonical_id'],
                                  'zdr_verified': r['zdr_verified'],
                                  'reasoning_profile': r['reasoning_profile']} for r in routes]}))
    if args.smoke:
        for model in models:
            print(json.dumps({'smoke': smoke(model, key, args.smoke_output_cap)}))


if __name__ == '__main__':
    main()
