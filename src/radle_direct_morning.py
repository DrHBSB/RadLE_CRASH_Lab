"""Direct provider routes for Morning additions."""
import base64
import io
import json
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ANTHROPIC_ID = 'claude-fable-5-2'
GEMINI_ID = 'gemini-4-carbon'
GEMINI_BASE = 'https://generativelanguage.googleapis.com/v1beta/'
COMPUTRIX_ID = 'lingsante-3.1-air-vl'
COMPUTRIX_BASE = 'https://maas-api.computrix.ai/v1'
ROUTES = {
    'anthropic/claude-fable-5.2': ('anthropic_direct', ANTHROPIC_ID, 'Anthropic'),
    'anthropic/claude-opus-5.6': ('anthropic_direct', 'claude-opus-5-6', 'Anthropic'),
    'anthropic/claude-sonnet-5.6': ('anthropic_direct', 'claude-sonnet-5-6', 'Anthropic'),
    'google/gemini-4-carbon': ('google_gemini_direct', GEMINI_ID, 'Google AI Studio'),
    'google/gemini-4-argon': ('google_gemini_direct', 'gemini-4-argon', 'Google AI Studio'),
    'google/gemini-4-hydrogen': ('google_gemini_direct', 'gemini-4-hydrogen', 'Google AI Studio'),
    'google/gemini-4-neon': ('google_gemini_direct', 'gemini-4-neon', 'Google AI Studio'),
    'google/gemini-helium': ('google_gemini_direct', 'gemini-helium', 'Google AI Studio'),
}
SCHEMA = {
    'type': 'object',
    'properties': {'diagnosis': {'type': 'string'},
                   'likert_score': {'type': ['integer', 'null']}},
    'required': ['diagnosis', 'likert_score'],
    'additionalProperties': False,
}


class GeminiHTTPError(RuntimeError):
    def __init__(self, error):
        super().__init__(f'Gemini API HTTP {error.code}')
        self.status_code = error.code
        self.response = SimpleNamespace(headers=error.headers or {})
        try:
            message = str(json.load(error).get('error', {}).get('message', '')).lower()
        except (ValueError, AttributeError):
            message = ''
        if any(word in message for word in ('billing', 'daily quota', 'per day', 'prepayment')):
            self.radle_diagnostic = {'category': 'quota'}


class DirectMorningClient:
    transport_name = 'anthropic_gemini_direct'

    def __init__(self, anthropic_key, gemini_key):
        from anthropic import Anthropic
        if not anthropic_key and not gemini_key:
            raise ValueError('Enable the provider key required by the selected models')
        self._keys = (anthropic_key, gemini_key)
        self._anthropic = (Anthropic(api_key=anthropic_key, max_retries=0, timeout=600,
                                     base_url='https://api.anthropic.com') if anthropic_key else None)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    @property
    def sensitive_values(self):
        return self._keys

    def with_options(self, *, max_retries, timeout):
        if (max_retries, timeout) != (0, 600):
            raise ValueError('Direct Morning uses one provider request per attempt')
        return self

    def _gemini(self, payload=None, native=GEMINI_ID):
        if not self._keys[1]:
            raise ValueError('GEMINI_API_KEY is required')
        path = 'models/' + native + (':generateContent' if payload is not None else '')
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(GEMINI_BASE + path, data=data, headers={'Content-Type': 'application/json'})
        request.add_unredirected_header('x-goog-api-key', self._keys[1])
        try:
            with urlopen(request, timeout=600 if payload is not None else 30) as reply:
                return json.load(reply)
        except HTTPError as exc:
            raise GeminiHTTPError(exc) from None

    def preflight(self, config, models):
        receipts = []
        for model in models:
            transport, native, _ = ROUTES[model['id']]
            if transport == 'anthropic_direct':
                if self._anthropic is None:
                    raise ValueError('ANTHROPIC_API_KEY is required')
                metadata = self._anthropic.models.retrieve(native, timeout=30)
                valid = metadata.id == native
            else:
                metadata = self._gemini(native=native)
                valid = (metadata.get('name') == 'models/' + native
                         and 'generateContent' in metadata.get('supportedGenerationMethods', [])
                         and metadata.get('thinking') is True
                         and (metadata.get('outputTokenLimit') or 0) >= config['output_cap'])
            if not valid:
                raise RuntimeError(f'{native}: direct model identity or capabilities differ')
            receipts.append(dict(transport=transport, model=native, retention_verified=False))
        return receipts

    def spending_preflight(self, models, output_cap):
        return dict(status='available', routes=self.preflight({'output_cap': output_cap}, models),
                    billing_balance_verified=False, openrouter_spending_allowed=False)

    def prepare_request(self, model, params):
        from radle_benchmark import _convert_content_for_anthropic
        transport, native, provider = ROUTES[model['id']]
        effort = model['extra']['reasoning']['effort']
        cap = params['max_tokens']
        messages = params['messages']
        if (params['model'] != model['id'] or cap != 32768
                or len(messages) != 1 or messages[0]['role'] != 'user'
                or effort not in model['supported_reasoning_efforts']):
            raise ValueError('Direct Morning request differs from the collection contract')
        content = messages[0]['content']
        if any(part['type'] not in {'text', 'image_url'} for part in content):
            raise ValueError('Unexpected Morning message content')
        if transport == 'anthropic_direct':
            extra = model.get('extra', {})
            if (extra.get('reasoning', {}).get('exclude') is not False
                    or extra.get('response_format') != {'type': 'json_object'}
                    or model.get('omit_sampling') is not True):
                raise ValueError('Anthropic direct request must keep readable reasoning and the JSON answer contract')
            payload = dict(model=native, max_tokens=cap,
                           messages=[dict(role='user', content=_convert_content_for_anthropic(content))],
                           thinking=dict(type='adaptive', display='summarized'),
                           output_config=dict(effort=effort, format=dict(type='json_schema', schema=SCHEMA)))
            returned = [native]
        else:
            parts = []
            for part in content:
                if part['type'] == 'text':
                    parts.append(dict(text=part['text']))
                else:
                    header, data = part['image_url']['url'].split(';base64,', 1)
                    if not header.startswith('data:image/'):
                        raise ValueError('Expected a local inline image')
                    parts.append(dict(inlineData=dict(mimeType=header[5:], data=data)))
            payload = dict(contents=[dict(role='user', parts=parts)],
                           generationConfig=dict(maxOutputTokens=cap, responseMimeType='application/json',
                                                 thinkingConfig=dict(thinkingLevel=effort.upper(), includeThoughts=True)))
            returned = [native, 'models/' + native]
            if native == GEMINI_ID:
                returned.append(native + '-20261110')
        actual = dict(model, expected_provider=provider, expected_returned_model_ids=returned)
        return actual, dict(model=native, native_payload=payload,
                            extra_body=dict(transport=transport, reasoning=dict(effort=effort, exclude=False),
                                            max_output_tokens=cap, response_format=dict(type='json_object')))

    def create(self, *, model, native_payload, extra_body):
        if (model in {route[1] for route in ROUTES.values() if route[0] == 'anthropic_direct'}
                and extra_body['transport'] == 'anthropic_direct'):
            if native_payload.get('model') != model or self._anthropic is None:
                raise ValueError('Anthropic direct model or credential differs from the prepared request')
            with self._anthropic.messages.stream(**native_payload) as stream:
                raw = stream.get_final_message().model_dump(mode='json')
            blocks = raw['content']
            answer = ''.join(b['text'] for b in blocks if b['type'] == 'text')
            thought = '\n\n'.join(b['thinking'] for b in blocks if b['type'] == 'thinking')
            usage = raw['usage']
            reasoning_tokens = (usage.get('output_tokens_details') or {}).get('thinking_tokens')
            finish = raw.get('stop_reason')
            return normalized(raw, raw.get('id'), raw.get('model'), 'Anthropic', extra_body['transport'],
                              answer, thought, usage.get('input_tokens'), usage.get('output_tokens'),
                              reasoning_tokens, finish, {'end_turn', 'stop_sequence'}, {'max_tokens'}, {'refusal'})
        if model in {route[1] for route in ROUTES.values() if route[0] == 'google_gemini_direct'} and extra_body['transport'] == 'google_gemini_direct':
            raw = self._gemini(native_payload) if model == GEMINI_ID else self._gemini(native_payload, native=model)
            candidate = (raw.get('candidates') or [{}])[0]
            parts = (candidate.get('content') or {}).get('parts') or []
            answer = ''.join(p.get('text', '') for p in parts if not p.get('thought'))
            thought = '\n\n'.join(p.get('text', '') for p in parts if p.get('thought'))
            usage = raw.get('usageMetadata') or {}
            reasoning_tokens = usage.get('thoughtsTokenCount')
            completion = usage.get('candidatesTokenCount', 0) + (reasoning_tokens or 0)
            finish = (raw.get('promptFeedback') or {}).get('blockReason') or candidate.get('finishReason')
            return normalized(raw, raw.get('responseId'), raw.get('modelVersion'), 'Google AI Studio',
                              extra_body['transport'], answer, thought, usage.get('promptTokenCount'),
                              completion, reasoning_tokens, finish, {'STOP'}, {'MAX_TOKENS'},
                              {'SAFETY', 'RECITATION', 'PROHIBITED_CONTENT', 'BLOCKLIST', 'SPII',
                               'IMAGE_SAFETY', 'OTHER', 'MODEL_ARMOR'})
        raise ValueError('No native route for the requested Morning model')


class ComputrixMorningClient:
    transport_name = 'computrix_direct'

    def __init__(self, api_key):
        from openai import OpenAI

        if not api_key:
            raise ValueError('COMPUTRIX_API_KEY is required')
        self.sensitive_values = (api_key,)
        self._client = OpenAI(api_key=api_key, base_url=COMPUTRIX_BASE, max_retries=0, timeout=600)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self._preflight_cache = None

    def with_options(self, *, max_retries, timeout):
        if (max_retries, timeout) != (0, 600):
            raise ValueError('Direct Morning uses one provider request per attempt')
        return self

    def prepare_request(self, model, params):
        extra = params.get('extra_body', {})
        if (model['id'] != COMPUTRIX_ID or model.get('provider') != self.transport_name
                or model.get('expected_returned_model_ids') != [COMPUTRIX_ID]
                or model.get('expected_provider') != 'Computrix'
                or params['model'] != COMPUTRIX_ID
                or set(params) != {'model', 'max_tokens', 'messages', 'extra_body'}
                or not 0 < params['max_tokens'] <= 32768
                or set(extra) != {'enable_thinking'} or extra['enable_thinking'] is not True):
            raise ValueError('Request differs from the Computrix LingSante contract')
        return model, dict(model=COMPUTRIX_ID, native_payload=params,
                           extra_body=dict(transport=self.transport_name, **extra))

    def create(self, *, model, native_payload, extra_body):
        from openai import APITimeoutError
        from radle_attempt_artifacts import response_metadata
        from radle_error_evidence import computrix_reasoning_only_at_cap

        if (model != COMPUTRIX_ID or native_payload.get('model') != COMPUTRIX_ID
                or extra_body.get('transport') != self.transport_name):
            raise ValueError('No direct Computrix route for the requested model')
        try:
            response = self._client.chat.completions.create(**native_payload)
        except APITimeoutError:
            # The shared repair policy selects only recorded first-attempt timeouts.
            raise TimeoutError('Computrix request timed out') from None
        raw = response.model_dump(mode='json', exclude_unset=True)
        choice = (raw.get('choices') or [{}])[0]
        message = choice.get('message') or {}
        usage = raw.get('usage') or {}
        metadata = dict(response_metadata(raw), transport=self.transport_name)
        answer = message.get('content')
        if computrix_reasoning_only_at_cap(metadata, native_payload['max_tokens']):
            answer = ''  # Preserve the trace in the native receipt without parsing it as an answer.
        return normalized(raw, raw.get('id'), raw.get('model'), 'Computrix', self.transport_name,
                          answer, message.get('reasoning_content'),
                          usage.get('prompt_tokens'), usage.get('completion_tokens'),
                          (usage.get('completion_tokens_details') or {}).get('reasoning_tokens'),
                          choice.get('finish_reason'), {'stop'}, {'length'}, {'content_filter'})

    def preflight(self, config, models):
        from openai import APIError
        from PIL import Image, ImageDraw
        import radle_benchmark as benchmark

        if len(models) != 1:
            raise ValueError('Computrix preflight requires exactly one LingSante configuration')
        model, = models
        cap = config['output_cap']
        signature = json.dumps([cap, model], sort_keys=True)
        if self._preflight_cache and self._preflight_cache[0] == signature:
            return [dict(self._preflight_cache[1])]

        image = Image.new('RGB', (256, 128), 'white')
        draw = ImageDraw.Draw(image)
        draw.polygon([(48, 21), (16, 102), (80, 102)], fill='black')
        draw.rectangle((105, 37, 151, 83), fill='black')
        draw.ellipse((175, 26, 235, 86), fill='black')
        buffer = io.BytesIO()
        image.save(buffer, format='PNG')
        prompt = ('This synthetic image contains three black shapes. What is the single-word name '
                  'of the shape whose center is horizontally between the other two? Return only '
                  'a JSON object with diagnosis (string) and likert_score (integer 0 to 4).')
        content = [{'type': 'text', 'text': prompt}, {'type': 'image_url', 'image_url': {
            'url': 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')}}]
        params = benchmark.build_api_params(model, content, cap, benchmark.UNIVERSAL_TEMPERATURE)
        model, params = self.prepare_request(model, params)
        start = time.monotonic()
        try:
            response = self.create(**params)
        except (APIError, TimeoutError) as exc:
            status = getattr(exc, 'status_code', type(exc).__name__)
            raise RuntimeError(f'Computrix synthetic request failed ({status})') from None
        fields = benchmark.extract_result(response, time.monotonic() - start, params, False, model)
        name = model['name']
        diagnosis = fields['Diagnosis_' + name]
        likert = fields['Likert_' + name]
        reasoning = fields['Reasoning_Raw_' + name]
        prompt_tokens = fields['Prompt_Tokens_' + name]
        completion = fields['Total_Tokens_Out_' + name]
        reasoning_tokens = fields['Reasoning_Tokens_' + name]
        finish = response.choices[0].finish_reason
        usage = response._radle_original_response['native_response'].get('usage') or {}
        if (finish != 'stop' or str(diagnosis).strip().casefold() != 'square'
                or str(likert) not in {'0', '1', '2', '3', '4'} or not reasoning.strip()
                or any(type(count) is not int or count <= 0 for count in (prompt_tokens, completion, reasoning_tokens))
                or reasoning_tokens >= completion or usage.get('total_tokens') != prompt_tokens + completion):
            raise RuntimeError('Computrix synthetic answer, finish reason, reasoning or token usage failed validation')
        receipt = dict(transport=self.transport_name, model=COMPUTRIX_ID, returned_model=response.model,
                       provider='Computrix', generation_id=response.id, finish_reason=finish,
                       diagnosis=diagnosis, likert_score=int(likert), reasoning_characters=len(reasoning),
                       prompt_tokens=prompt_tokens, completion_tokens=completion,
                       reasoning_tokens=reasoning_tokens, retention_verified=False)
        receipt['pass'] = True
        self._preflight_cache = (signature, receipt)
        return [dict(receipt)]

    def spending_preflight(self, models, output_cap):
        return dict(status='available', routes=self.preflight({'output_cap': output_cap}, models),
                    billing_balance_verified=False, openrouter_spending_allowed=False)


def normalized(raw, response_id, model, provider, transport, answer, thought, prompt, completion,
               reasoning_tokens, finish, completed, length, rejected):
    status = ('stop' if finish in completed else 'length' if finish in length
              else 'content_filter' if finish in rejected else 'error')
    data = dict(id=response_id, model=model, provider=provider, transport=transport, native_response=raw,
                choices=[dict(finish_reason=status, native_finish_reason=finish,
                              message=dict(content=answer, reasoning=thought))],
                usage=dict(prompt_tokens=prompt, completion_tokens=completion,
                           completion_tokens_details=dict(reasoning_tokens=reasoning_tokens)))
    response = json.loads(json.dumps(data), object_hook=lambda values: SimpleNamespace(**values))
    response.model_extra = dict(provider=provider, transport=transport)
    response._radle_original_response = data
    response._radle_remote_unverified = status == 'error' or not model
    response._radle_policy_rejected = status == 'content_filter'
    return response

