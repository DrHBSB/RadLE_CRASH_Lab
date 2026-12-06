from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image
from openai.types.chat import ChatCompletion

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import radle_benchmark as rb
from radle_collection_admission import load_config
from radle_vllm_morning import VllmMorningClient


def test_vllm_request_and_nullable_usage():
    config = load_config(Path(__file__).resolve().parents[1] / "configs/radle_collection_medgemma2_e4b.json")
    model, = config["new_models"]
    client = VllmMorningClient("https://fixture.invalid/v1", "fixture-key")
    client._client = Mock()
    create = client._client.chat.completions.create
    body = dict(id="fixture", object="chat.completion", created=1, model=model["id"],
                choices=[dict(index=0, finish_reason="stop", message=dict(
                    role="assistant", content='{"diagnosis":"square","likert_score":4}',
                    reasoning="A synthetic explanation."))],
                usage=dict(prompt_tokens=20, completion_tokens=30, total_tokens=50))
    create.return_value = ChatCompletion.model_validate(body)
    text = {"type": "text", "text": "Frozen prompt."}
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    _, wire = client.prepare_request(model, rb.build_api_params(model, [text, image], 32768, .01))
    out = client.create(**wire)
    request = create.call_args.kwargs
    assert request["max_tokens"] == 32768
    assert request["temperature"] == 1.0 and request["top_p"] == 0.95
    assert request["extra_body"] == {"top_k": 64, "chat_template_kwargs": {"enable_thinking": True}}
    assert request["messages"][0]["content"] == [image, text]
    fields = rb.extract_result(out, 1, wire, False, model)
    assert fields["Diagnosis_" + model["name"]] == "square"
    assert fields["Reasoning_Raw_" + model["name"]] == "A synthetic explanation."
    assert fields["Reasoning_Tokens_" + model["name"]] is None
    capped = deepcopy(body)
    capped["choices"][0]["finish_reason"] = "length"
    create.return_value = ChatCompletion.model_validate(capped)
    out = client.create(**wire)
    assert out.choices[0].message.content == ""
    assert out._radle_original_response["native_response"]["choices"][0]["message"]["content"]
    with pytest.raises(ValueError):
        client.prepare_request(model, rb.build_api_params(model, [text, image], 16384, .01))


@pytest.mark.parametrize("url", ["http://fixture.invalid", "https://user@fixture.invalid", "https://fixture.invalid/?token=x"])
def test_vllm_refuses_to_send_credentials_to_ambiguous_urls(url):
    with pytest.raises(ValueError):
        VllmMorningClient(url, "fixture-key")


@pytest.mark.parametrize("variant", ["e4b", "26b"])
def test_five_image_preflight_caches_only_a_verified_full_budget_response(variant):
    config = load_config(Path(__file__).resolve().parents[1] / f"configs/radle_collection_medgemma2_{variant}.json")
    model, = config["new_models"]
    client = VllmMorningClient("https://fixture.invalid/v1", "fixture-key", model_id=model["id"])
    client._client = Mock()
    client._client.models.list.return_value = [SimpleNamespace(id=model["id"])]
    create = client._client.chat.completions.create
    create.return_value = ChatCompletion.model_validate(dict(
        id="fixture", object="chat.completion", created=1, model=model["id"],
        choices=[dict(index=0, finish_reason="stop", message=dict(
                    role="assistant", content=('{"diagnosis":"square","likert_score":4}' if variant == "e4b"
                        else '```json\n{"diagnosis":"square","likert_score":4}\n```'),
                    reasoning="Middle shape."))],
        usage=dict(prompt_tokens=5500, completion_tokens=30, total_tokens=5530)))
    receipt, = client.preflight(config, [model])
    assert receipt["pass"] and receipt["image_count"] == 5 and receipt["reasoning_tokens"] is None
    request = create.call_args.kwargs
    assert request["max_tokens"] == 32768
    parts = request["messages"][0]["content"]
    assert [part["type"] for part in parts] == ["image_url"] * 5 + ["text"]
    if variant == "e4b":
        assert parts[0] == parts[1] == parts[3] == parts[4] and parts[2] != parts[0]
    else:
        assert len({part["image_url"]["url"] for part in parts[:5]}) == 5
    assert client.spending_preflight([model], 32768)["routes"] == [receipt]
    assert create.call_count == 1


def test_shared_collector_journals_vllm_and_resumes_without_resend(tmp_path):
    import json
    import radle_concurrent_collection as collector
    from radle_attempt_artifacts import read_verified
    import radle_job_queue as queue

    config = load_config(Path(__file__).resolve().parents[1] / "configs/radle_collection_medgemma2_e4b.json")
    model, = config["new_models"]
    client = VllmMorningClient("https://fixture.invalid/v1", "fixture-key")
    client._client = Mock()
    create = client._client.chat.completions.create
    wire = dict(id="fixture", object="chat.completion", created=1, model=model["id"],
                choices=[dict(index=0, finish_reason="stop", message=dict(
                    role="assistant", content='{"diagnosis":"square","likert_score":4}',
                    reasoning="A synthetic explanation."))],
                usage=dict(prompt_tokens=20, completion_tokens=30, total_tokens=50))
    create.return_value = ChatCompletion.model_validate(wire)
    client.preflight = Mock(return_value=[{"pass": True}])
    images = tmp_path / "i"
    images.mkdir()
    Image.new("RGB", (8, 8)).save(images / "1.png")
    output = tmp_path / "r.csv"
    kwargs = dict(client=client, image_folder=images, output_csv=output, models=[model],
                  concurrency=1, max_attempts=2, max_output_tokens=32768, resume_blocked=True)
    first = collector.collect(rb, **kwargs)
    second = collector.collect(rb, **kwargs)
    assert create.call_count == 1
    assert first.equals(second)
    assert first.loc[0, "Transport_" + model["name"]] == "vllm_direct"
    journal = Path(str(output) + ".concurrent") / "queue/events.jsonl"
    manifest = json.loads(journal.read_text().splitlines()[0])
    state = queue.replay(journal, manifest)[queue.encode(["1", model["name"]])]
    assert state["status"] == "success" and state["attempts"] == 1
    artifact = read_verified(state["value"]["response_receipt"])
    assert artifact["payload"]["native_response"] == wire
    assert artifact["payload"]["usage"]["completion_tokens_details"]["reasoning_tokens"] is None
