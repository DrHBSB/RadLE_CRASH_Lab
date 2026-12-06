"""Direct Morning transport for verified MedGemma 2 serving profiles."""

import base64
from hashlib import sha256
from io import BytesIO
import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
from openai import APIError, APITimeoutError, OpenAI

from radle_direct_morning import normalized


MODEL_ID = "medgemma-2-e4b"
CHECKPOINT = "google/medgemma-2-E4B-it"
CHECKPOINTS = {MODEL_ID: CHECKPOINT, "medgemma-2-26b": "google/medgemma-2-26B-A4B-it"}
SETTINGS = {"temperature": 1.0, "top_p": 0.95, "top_k": 64,
            "chat_template_kwargs": {"enable_thinking": True}}
OUTPUT_CAP = 32768


class VllmMorningClient:
    transport_name = "vllm_direct"

    def __init__(self, base_url, api_key, model_id=MODEL_ID):
        if model_id not in CHECKPOINTS:
            raise ValueError("Unknown MedGemma 2 serving profile")
        self.model_id = model_id
        base = (base_url or "").strip().rstrip("/")
        target = urlsplit(base)
        if (target.scheme != "https" or not target.hostname
                or any((target.username, target.password, target.query, target.fragment))
                or not api_key or not api_key.strip()):
            raise ValueError("Provide the HTTPS vLLM base URL and API key through Colab Secrets")
        if not base.endswith("/v1"):
            base += "/v1"
        self.route_sha256 = sha256(base.encode()).hexdigest()
        self.sensitive_values = (api_key.strip(), base, target.netloc)
        self._client = OpenAI(api_key=api_key.strip(), base_url=base, max_retries=0, timeout=600,
                              http_client=httpx.Client(follow_redirects=False, timeout=600))
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self._preflight_cache = None

    def with_options(self, *, max_retries, timeout):
        if (max_retries, timeout) != (0, 600):
            raise ValueError("Morning owns retries and timeout accounting")
        return self

    def prepare_request(self, model, params):
        if (model.get("id") != self.model_id or model.get("provider") != self.transport_name
                or model.get("checkpoint") != CHECKPOINTS[self.model_id] or model.get("vllm_settings") != SETTINGS
                or model.get("expected_returned_model_ids") != [self.model_id]
                or model.get("expected_provider") != "vLLM"
                or set(params) != {"model", "max_tokens", "messages"}
                or params["model"] != self.model_id or params["max_tokens"] != OUTPUT_CAP):
            raise ValueError("Request differs from the verified MedGemma 2 Morning profile")
        message, = params["messages"]
        parts = message["content"]
        images = [part for part in parts if part["type"] == "image_url"]
        prompts = [part for part in parts if part["type"] == "text"]
        if message["role"] != "user" or not 1 <= len(images) <= 5 or len(prompts) != 1 or len(parts) != len(images) + 1:
            raise ValueError("MedGemma 2 requires one user prompt and one to five ordered images")
        extra = {"top_k": SETTINGS["top_k"], "chat_template_kwargs": SETTINGS["chat_template_kwargs"]}
        payload = dict(model=self.model_id, max_tokens=OUTPUT_CAP, temperature=SETTINGS["temperature"],
                       top_p=SETTINGS["top_p"], extra_body=extra,
                       messages=[{"role": "user", "content": images + prompts}])
        return model, dict(model=self.model_id, native_payload=payload,
                           extra_body=dict(transport=self.transport_name, **SETTINGS))

    def create(self, *, model, native_payload, extra_body):
        if (model != self.model_id or native_payload.get("model") != self.model_id
                or extra_body.get("transport") != self.transport_name):
            raise ValueError("No vLLM route for the requested checkpoint")
        try:
            response = self._client.chat.completions.create(**native_payload)
        except APITimeoutError:
            raise TimeoutError("vLLM request timed out") from None
        raw = response.model_dump(mode="json", exclude_unset=True)
        choice = (raw.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = raw.get("usage") or {}
        count = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if type(count) is not int or count < 0:
            count = None
        finish = choice.get("finish_reason")
        return normalized(raw, raw.get("id"), raw.get("model"), "vLLM", self.transport_name,
                          message.get("content") if finish == "stop" else "",
                          message.get("reasoning") or message.get("reasoning_content"),
                          usage.get("prompt_tokens"), usage.get("completion_tokens"), count,
                          finish, {"stop"}, {"length"}, {"content_filter"})

    def preflight(self, config, models):
        from PIL import Image, ImageDraw

        model, = models
        signature = json.dumps([config["output_cap"], model], sort_keys=True)
        if self._preflight_cache and self._preflight_cache[0] == signature:
            return [dict(self._preflight_cache[1])]
        try:
            listed = {item.id for item in self._client.models.list()}
        except APIError as exc:
            raise RuntimeError(f"Authenticated vLLM model list failed ({getattr(exc, 'status_code', type(exc).__name__)})") from None
        if self.model_id not in listed:
            raise RuntimeError("Expected MedGemma 2 alias is absent from the authenticated vLLM model list")
        shapes = ("circle", "circle", "square", "circle", "circle")
        parts = []
        for index, shape in enumerate(shapes):
            image = Image.new("RGB", (256, 256), "white")
            draw = ImageDraw.Draw(image)
            inset = 48 if self.model_id == MODEL_ID else 36 + 6 * index
            (draw.ellipse if shape == "circle" else draw.rectangle)((inset, inset, 256-inset, 256-inset),
                                                                    fill="black")
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            parts.append({"type": "image_url", "image_url": {"url":
                          "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")}})
        parts.append({"type": "text", "text":
                      'Name the black shape in the third image only. Ignore the shapes in images one, two, '
                      'four and five. Reply with one JSON object using "diagnosis" for the single shape '
                      'name as a string and "likert_score" for an integer from 0 through 4. Example format '
                      'only: {"diagnosis":"triangle","likert_score":4}. Do not add prose or Markdown.'})
        _, params = self.prepare_request(model, dict(model=self.model_id, max_tokens=config["output_cap"],
                                                   messages=[{"role": "user", "content": parts}]))
        try:
            response = self.create(**params)
        except (APIError, TimeoutError) as exc:
            raise RuntimeError(f"MedGemma 2 synthetic preflight failed ({getattr(exc, 'status_code', type(exc).__name__)})") from None
        choice = response.choices[0]
        usage = response.usage
        try:
            content = choice.message.content.strip()
            fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.IGNORECASE | re.DOTALL)
            answer = json.loads(fenced.group(1) if fenced else content)
            shape = answer["diagnosis"].strip().casefold()
            score = answer["likert_score"]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise RuntimeError("MedGemma 2 preflight did not return the required final JSON") from None
        checks = {
            "identity": response.model == self.model_id,
            "finish": choice.finish_reason == "stop",
            "image answer": shape == shapes[2],
            "likert": type(score) is int and 0 <= score <= 4,
            "reasoning": bool(choice.message.reasoning),
            "usage": (type(usage.prompt_tokens) is int and usage.prompt_tokens > 4500
                      and type(usage.completion_tokens) is int and usage.completion_tokens > 0),
        }
        failed = [name for name, passed in checks.items() if not passed]
        if failed:
            raise RuntimeError("MedGemma 2 preflight failed: " + ", ".join(failed))
        receipt = dict(transport=self.transport_name, returned_model=response.model,
                       generation_id=response.id, image_count=len(shapes), output_cap=OUTPUT_CAP,
                       prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
                       reasoning_characters=len(choice.message.reasoning),
                       reasoning_tokens=usage.completion_tokens_details.reasoning_tokens,
                       route_sha256=self.route_sha256)
        receipt["pass"] = True
        self._preflight_cache = (signature, receipt)
        return [dict(receipt)]

    def spending_preflight(self, models, output_cap):
        return dict(status="available", routes=self.preflight({"output_cap": output_cap}, models),
                    billing_balance_verified=False, openrouter_spending_allowed=False)
