"""Direct Morning transport for the verified MedGemma 2 E4B serving profile."""

import base64
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
from openai import APIError, APITimeoutError, OpenAI

from radle_direct_morning import normalized


MODEL_ID = "medgemma-2-e4b"
CHECKPOINT = "google/medgemma-2-E4B-it"
SETTINGS = {"temperature": 1.0, "top_p": 0.95, "top_k": 64,
            "chat_template_kwargs": {"enable_thinking": True}}
OUTPUT_CAP = 32768


class VllmMorningClient:
    transport_name = "vllm_direct"

    def __init__(self, base_url, api_key):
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
        if (model.get("id") != MODEL_ID or model.get("provider") != self.transport_name
                or model.get("checkpoint") != CHECKPOINT or model.get("vllm_settings") != SETTINGS
                or model.get("expected_returned_model_ids") != [MODEL_ID]
                or model.get("expected_provider") != "vLLM"
                or set(params) != {"model", "max_tokens", "messages"}
                or params["model"] != MODEL_ID or params["max_tokens"] != OUTPUT_CAP):
            raise ValueError("Request differs from the verified E4B Morning profile")
        message, = params["messages"]
        parts = message["content"]
        images = [part for part in parts if part["type"] == "image_url"]
        prompts = [part for part in parts if part["type"] == "text"]
        if message["role"] != "user" or not 1 <= len(images) <= 5 or len(prompts) != 1 or len(parts) != len(images) + 1:
            raise ValueError("E4B requires one user prompt and one to five ordered images")
        extra = {"top_k": SETTINGS["top_k"], "chat_template_kwargs": SETTINGS["chat_template_kwargs"]}
        payload = dict(model=MODEL_ID, max_tokens=OUTPUT_CAP, temperature=SETTINGS["temperature"],
                       top_p=SETTINGS["top_p"], extra_body=extra,
                       messages=[{"role": "user", "content": images + prompts}])
        return model, dict(model=MODEL_ID, native_payload=payload,
                           extra_body=dict(transport=self.transport_name, **SETTINGS))

    def create(self, *, model, native_payload, extra_body):
        if (model != MODEL_ID or native_payload.get("model") != MODEL_ID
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
        if MODEL_ID not in listed:
            raise RuntimeError("Expected E4B alias is absent from the authenticated vLLM model list")
        shapes = ("circle", "circle", "square", "circle", "circle")
        parts = []
        for shape in shapes:
            image = Image.new("RGB", (256, 256), "white")
            draw = ImageDraw.Draw(image)
            (draw.ellipse if shape == "circle" else draw.rectangle)((48, 48, 208, 208), fill="black")
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            parts.append({"type": "image_url", "image_url": {"url":
                          "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")}})
        parts.append({"type": "text", "text":
                      'Name the black shape in the third image only. Ignore the shapes in images one, two, '
                      'four and five. Reply with one JSON object using "diagnosis" for the single shape '
                      'name as a string and "likert_score" for an integer from 0 through 4. Example format '
                      'only: {"diagnosis":"triangle","likert_score":4}. Do not add prose or Markdown.'})
        _, params = self.prepare_request(model, dict(model=MODEL_ID, max_tokens=config["output_cap"],
                                                   messages=[{"role": "user", "content": parts}]))
        try:
            response = self.create(**params)
        except (APIError, TimeoutError) as exc:
            raise RuntimeError(f"E4B synthetic preflight failed ({getattr(exc, 'status_code', type(exc).__name__)})") from None
        choice = response.choices[0]
        usage = response.usage
        try:
            answer = json.loads(choice.message.content)
            shape = answer["diagnosis"].strip().casefold()
            score = answer["likert_score"]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise RuntimeError("E4B preflight did not return the required final JSON") from None
        checks = {
            "identity": response.model == MODEL_ID,
            "finish": choice.finish_reason == "stop",
            "image answer": shape == shapes[2],
            "likert": type(score) is int and 0 <= score <= 4,
            "reasoning": bool(choice.message.reasoning),
            "usage": (type(usage.prompt_tokens) is int and usage.prompt_tokens > 4500
                      and type(usage.completion_tokens) is int and usage.completion_tokens > 0),
        }
        failed = [name for name, passed in checks.items() if not passed]
        if failed:
            raise RuntimeError("E4B preflight failed: " + ", ".join(failed))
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
