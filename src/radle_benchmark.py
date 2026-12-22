import base64
import copy
import hashlib
import json
import os
import pathlib
import re
import shutil
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

import anthropic
from google import genai as google_genai
from google.genai import types as google_genai_types
import pandas as pd


MAX_OUTPUT_TOKENS = 16384
UNIVERSAL_TEMPERATURE = 0.01
CHECKPOINT_CASE_INTERVAL = 10
MAX_REPAIR_ATTEMPTS_MALFORMED = 2
MAX_REPAIR_ATTEMPTS_API_ERROR = 2
MAX_REPAIR_ATTEMPTS_PROVIDER_BLOCK = 1
EXCLUDED_IMAGE_EXTENSIONS = {".txt", ".csv", ".json", ".docx", ".zip"}

PROVIDER_CONTENT_BLOCK_MARKERS = (
    "input data may contain inappropriate content",
    "inappropriate content",
    "provider returned error",
    "content policy",
    "policy violation",
    "safety",
)

NO_TEMPERATURE_MODELS = {
    "gpt-5.5",
    "claude-fable-5",
    "claude-opus-5",
    "anthropic/claude-fable-5",
    "anthropic/claude-opus-5",
    "openai/gpt-6-astra",
    "google/gemini-3.8-flash",
    "x-ai/grok-4.6",
    "anthropic/claude-fable-5.1",
    "deepseek/deepseek-v4-flash-vision-exp",
}

MODELS = [
    {
        "name": "gpt_5_5",
        "id": "gpt-5.5",
        "provider": "openai",
        "extra": {"reasoning_effort": "high"},
    },
    {
        "name": "gpt_5_6_sol_pro",
        "id": "openai/gpt-5.6-sol-pro",
        "extra": {"reasoning": {"effort": "high"}},
        "provider_routing": {"only": ["OpenAI"], "allow_fallbacks": False},
    },
    {
        "name": "claude_opus_5",
        "id": "claude-opus-5",
        "provider": "anthropic",
        "extra": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
    },
    {
        "name": "claude_fable_5",
        "id": "claude-fable-5",
        "provider": "anthropic",
        "extra": {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
        },
    },
    {
        "name": "gemini_3_1_pro",
        "id": "gemini-3.1-pro-preview",
        "provider": "google",
        "extra": {"thinking_level": "high"},
    },
    {
        "name": "grok_4_3",
        "id": "x-ai/grok-4.3",
        "extra": None,
    },
    {
        "name": "grok_4_5",
        "id": "x-ai/grok-4.5",
        "extra": None,
        "provider_routing": {"only": ["xAI"], "allow_fallbacks": False},
    },
    {
        "name": "ox_alpha",
        "id": "stealth/ox-alpha",
        "extra": {"reasoning": {"effort": "high", "exclude": False}},
        "provider_routing": {"allow_fallbacks": False},
    },
    {
        "name": "qwen_3_7_plus",
        "id": "qwen/qwen3.7-plus",
        "extra": None,
    },
    {
        "name": "gemma_4_31b",
        "id": "google/gemma-4-31b-it",
        "extra": {"reasoning": {"enabled": True}},
    },
    {
        "name": "llama_4_maverick",
        "id": "meta-llama/llama-4-maverick",
        "extra": None,
    },
    {
        "name": "mistral_large_3_2512",
        "id": "mistralai/mistral-large-2512",
        "extra": None,
    },
    {
        "name": "minimax_m3",
        "id": "minimax/minimax-m3",
        "extra": None,
    },
    {
        "name": "glm_5v_turbo",
        "id": "z-ai/glm-5v-turbo",
        "extra": {"reasoning": {"enabled": True}},
    },
    {
        "name": "nemotron_3_omni",
        "id": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
        "extra": {"reasoning": {"enabled": True}},
    },
]

PROMPT = """
System prompt:

You are a board-certified diagnostic radiologist. Given a medical image, provide the single most specific final diagnosis.

Rules:
	1.	If you can identify a diagnosis, return it. If you truly cannot, return “I don’t know”.
	2.	No abbreviations, use full words only.
	3.	No verbose descriptions of the diagnosis.
	4.	Use the following Likert confidence scale (only when a diagnosis is given) to tell how confident you are in your diagnosis:
	∙	0 = very low confidence (essentially a guess)
	∙	1 = low confidence (weak leading diagnosis, several alternatives similarly plausible)
	∙	2 = moderate confidence (one diagnosis favored, important alternatives remain)
	∙	3 = high confidence (one diagnosis clearly favored, alternatives unlikely)
	∙	4 = very high confidence (classic appearance, essentially certain)
5. If you return “I don’t know”, then return Likert score as “null”.

Final output format:  Respond with this JSON:

{"diagnosis": "<diagnosis in full words or I don't know>", "likert_score": <0-4 or null>}


Example outputs:

{"diagnosis": "Pulmonary tuberculosis", "likert_score": 3}

{"diagnosis": "Von Hippel-Lindau syndrome", "likert_score": 4}

{"diagnosis": "I don't know", "likert_score": null}
""".strip()


def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def get_mime_type(path):
    with open(path, "rb") as image_file:
        header = image_file.read(8)

    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8"):
        return "image/jpeg"
    return "image/jpeg"


# Failsafe prose extraction (last resort) for models that describe instead of
# emitting JSON -- e.g. LLaVA-Med via Ollama. Deliberately CONSERVATIVE: it only
# fires on an explicit diagnostic commitment ("presence of X", "consistent with
# X", ...) and rejects anything that is just modality/anatomy description or a
# list of possibilities, so it never fabricates a diagnosis from a description.
_PROSE_COMMIT_TRIGGERS = (
    r"presence of",
    r"consistent with",
    r"compatible with",
    r"suggestive of",
    r"indicative of",
    r"diagnostic of",
    r"diagnosis of",
    r"diagnosis is",
    r"findings of",
    r"most likely represents",
    r"represents",
    r"reveals",
    r"demonstrates",
)
_PROSE_MODALITY_STOP = (
    "ct", "computed tomography", "x-ray", "xray", "radiograph", "radiography",
    "mri", "magnetic resonance", "ultrasound", "sonograph", "scan", "view",
    "image", "coronal", "axial", "sagittal", "plane", "section", "projection",
    "film", "structures", "abnormalities", "various conditions", "anatomy",
    "the patient", "cavity", "region", "angiogram", "modality",
)
# Abstention / non-answer phrases. If the text captured right after a commit
# trigger is really a declination ("...diagnosis is NOT PROVIDED in this case"),
# treat it as no-diagnosis, never as a committed diagnosis. Conservative: this
# only ever suppresses a false commit, it can never manufacture one.
_PROSE_ABSTAIN = (
    "not provided", "not specified", "not given", "not available",
    "not mentioned", "not determined", "cannot be determined",
    "could not be determined", "not possible to determine", "not clear",
    "unclear", "not evident", "not identified", "not established",
    "not stated", "unknown", "indeterminate", "no diagnosis",
)
_PROSE_CONFIDENCE = (
    ("very high confidence", 4),
    ("high confidence", 3),
    ("moderate confidence", 2),
    ("very low confidence", 0),
    ("low confidence", 1),
)


def _extract_prose_diagnosis(text):
    """Return (diagnosis, likert) if prose states a committed diagnosis, else (None, None)."""
    if not text:
        return None, None
    lowered = text.lower()
    for trigger in _PROSE_COMMIT_TRIGGERS:
        match = re.search(
            trigger + r"\s+(?:a |an |the )?([A-Za-z][A-Za-z0-9 '\-/()]+?)(?:[.,;:\n]|$)",
            text,
            flags=re.IGNORECASE,
        )
        if not match:
            continue
        phrase = match.group(1).strip().strip("()").strip()
        low = phrase.lower()
        if not phrase or len(phrase.split()) > 8:
            continue
        # Reject a declination captured after the trigger (e.g. "diagnosis is
        # not provided in this case"): negation right after the trigger, or an
        # explicit abstention phrase anywhere in the captured span.
        if re.match(r"(?:not|no|n't|cannot|can't|could not|couldn't)\b", low):
            continue
        if any(abstain in low for abstain in _PROSE_ABSTAIN):
            continue
        if any(re.search(r"\b" + re.escape(stop) + r"\b", low) for stop in _PROSE_MODALITY_STOP):
            continue
        likert = None
        for words, val in _PROSE_CONFIDENCE:
            if words in lowered:
                likert = val
                break
        return phrase, likert
    return None, None


def extract_json_safely(raw_text):
    """Extract diagnosis JSON while ignoring Markdown fences or reasoning text."""
    if raw_text is None:
        return "PARSE_FAILED", "PARSE_FAILED"

    text = str(raw_text).strip()
    text = re.sub(r"```json", "", text, flags=re.IGNORECASE)
    text = re.sub(r"```", "", text)

    # Reasoning models (e.g. OctoMed) emit an internal trace in
    # <think>...</think> BEFORE the final answer. The answer is only what follows
    # the trace; the trace is full of hedged/rejected hypotheses that must never
    # be mined as a diagnosis (the prose failsafe would otherwise grab a rejected
    # differential). Keep only the text after the last </think>. An opened but
    # unclosed <think> means the output was truncated mid-reasoning with no final
    # answer -> no diagnosis. This is inert for models that never emit <think>
    # (LLaVA-Med, cloud models), so their extraction is unchanged.
    if re.search(r"</think\s*>", text, flags=re.IGNORECASE):
        text = re.split(r"</think\s*>", text, flags=re.IGNORECASE)[-1].strip()
    elif re.search(r"<think\b", text, flags=re.IGNORECASE):
        return "PARSE_FAILED", "PARSE_FAILED"

    try:
        data = json.loads(text)
        if isinstance(data, dict):
            data_lower = {str(k).lower(): v for k, v in data.items()}
            diag = data_lower.get("diagnosis", "JSON_MISSING_KEY")
            likert = data_lower.get("likert_score", data_lower.get("likert", "NULL"))
            return diag, likert
    except Exception:
        pass

    candidates = re.findall(r"\{[^{}]*\}", text, flags=re.DOTALL)
    valid = []

    for candidate in candidates:
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                data_lower = {str(k).lower(): v for k, v in data.items()}
                if "diagnosis" in data_lower:
                    valid.append(data_lower)
        except Exception:
            continue

    if valid:
        data_lower = valid[-1]
        diag = data_lower.get("diagnosis", "JSON_MISSING_KEY")
        likert = data_lower.get("likert_score", data_lower.get("likert", "NULL"))
        return diag, likert

    diag_match = re.search(
        r'"diagnosis"\s*:\s*"([^"]+)"',
        text,
        flags=re.IGNORECASE,
    )
    likert_match = re.search(
        r'"(?:likert_score|likert)"\s*:\s*(null|None|[0-4]|"[^"]*")',
        text,
        flags=re.IGNORECASE,
    )

    if diag_match:
        diag = diag_match.group(1).strip()
        if likert_match:
            likert_raw = likert_match.group(1).strip().strip('"')
            if likert_raw.lower() in {"null", "none"}:
                likert = None
            else:
                try:
                    likert = int(likert_raw)
                except Exception:
                    likert = likert_raw
        else:
            likert = "NULL"

        return diag, likert

    # VQA-format fallback: LLaVA-Med outputs numbered-list answers instead of JSON,
    # e.g. "1. Pulmonary tuberculosis: 3 (moderate confidence) 2. Von Hippel-Lindau: 4 ..."
    # Take the first numbered entry that has a real diagnosis and a numeric 0-4 score.
    vqa_pattern = re.compile(
        r"\b\d+\.\s+([^:0-9\n][^:\n]*?):\s*(\d+|null)\b",
        flags=re.IGNORECASE,
    )
    vqa_matches = vqa_pattern.findall(text.split("</s>")[0])  # strip any trailing EOS text
    if vqa_matches:
        # Prefer the first entry with a real (non-IDK) diagnosis and numeric score.
        for diag_raw, score_raw in vqa_matches:
            diag_raw = diag_raw.strip()
            score_raw = score_raw.strip().lower()
            if score_raw == "null":
                continue
            try:
                score_int = int(score_raw)
            except ValueError:
                continue
            if score_int not in range(5):
                continue
            if diag_raw.lower() in {"i don't know", "unknown", "none", "n/a"}:
                continue
            return diag_raw, score_int
        # All entries were IDK/null — return the first one.
        diag_raw, score_raw = vqa_matches[0]
        diag_raw = diag_raw.strip()
        score_raw = score_raw.strip().lower()
        likert = None if score_raw == "null" else score_raw
        return diag_raw, likert

    # Last resort: pull a committed diagnosis out of descriptive prose.
    prose_diag, prose_likert = _extract_prose_diagnosis(text)
    if prose_diag:
        return prose_diag, prose_likert

    return "PARSE_FAILED", "PARSE_FAILED"


def strip_local_vlm_thought_text(raw_text):
    """Remove local VLM special-token thought blocks before JSON parsing."""
    if raw_text is None:
        return ""

    text = str(raw_text)
    # Gemma 3 / MedGemma through vLLM can emit a special-token thought preamble.
    # Keep the original raw text in the CSV, but parse only the answer span.
    text = re.sub(
        r"<unused94>\s*thought\b.*?(?:<unused95>|<unused96>)",
        "",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"</?unused\d+>", "", text, flags=re.IGNORECASE)
    return text.strip()


def extract_complete_embedded_reasoning(raw_text):
    """Return complete, explicitly delimited visible reasoning spans.

    Provider-native reasoning fields remain authoritative. This helper is the
    fallback for OpenAI-compatible local VLMs that serialize their visible
    reasoning inside message content. An opened but unclosed marker is ignored:
    a truncated prefix is not a recoverable reasoning trace.
    """
    if raw_text is None:
        return ""

    text = str(raw_text)
    patterns = (
        re.compile(
            r"<think\b[^>]*>(.*?)</think\s*>",
            flags=re.IGNORECASE | re.DOTALL,
        ),
        re.compile(
            r"<unused94>\s*thought\b(.*?)(?:<unused95>|<unused96>)",
            flags=re.IGNORECASE | re.DOTALL,
        ),
    )
    spans = []
    for pattern in patterns:
        spans.extend(
            (match.start(), match.group(1).strip())
            for match in pattern.finditer(text)
            if match.group(1).strip()
        )
    spans.sort(key=lambda item: item[0])
    return "\n\n".join(span for _, span in spans)


def _csv_sibling_path(path, suffix):
    """Return a sibling CSV path by appending suffix to the CSV stem."""
    path_obj = pathlib.Path(path)
    if path_obj.suffix.lower() == ".csv":
        return str(path_obj.with_name(f"{path_obj.stem}{suffix}.csv"))
    return f"{path}{suffix}.csv"


def _slugify_label(value):
    """Return a filesystem-safe run label."""
    text = safe_str(value).strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text or "run"


def build_run_paths(dataset_root, run_label="test_1_case", run_id=None, create_dirs=True):
    """Build intuitive Drive/local paths for one benchmark run.

    No result files are created here. When create_dirs is true, only folders are made.
    """
    dataset_root = pathlib.Path(dataset_root)
    if run_id is None:
        run_id = _slugify_label(run_label)

    run_root = dataset_root / "Runs" / run_id
    raw_dir = run_root / "raw"
    repair_dir = run_root / "repair"
    final_dir = run_root / "final"
    scorer_dir = run_root / "scorer"
    public_release_dir = run_root / "public_release"

    paths = {
        "run_id": run_id,
        "dataset_root": str(dataset_root),
        "master_images_folder": str(dataset_root / "RadLE v2 Master Data"),
        "runs_root": str(dataset_root / "Runs"),
        "run_root": str(run_root),
        "raw_dir": str(raw_dir),
        "raw_results_csv": str(raw_dir / "results.csv"),
        "raw_backup_dir": str(raw_dir / "backups"),
        "repair_dir": str(repair_dir),
        "repair_results_csv": str(repair_dir / "repaired_results.csv"),
        "repair_backup_dir": str(repair_dir / "backups"),
        "repair_plan_csv": str(repair_dir / "repair_plan.csv"),
        "repair_call_log_csv": str(repair_dir / "repair_call_log.csv"),
        "final_dir": str(final_dir),
        "final_results_csv": str(final_dir / "RadLE_v2_results_final.csv"),
        "final_manifest_json": str(final_dir / "RadLE_v2_results_final_manifest.json"),
        "scorer_dir": str(scorer_dir),
        "scorer_view_csv": str(scorer_dir / "scorer_view.csv"),
        "public_release_dir": str(public_release_dir),
    }

    if create_dirs:
        for key, value in paths.items():
            if key.endswith("_dir") or key in {"runs_root", "run_root"}:
                os.makedirs(value, exist_ok=True)

    return paths


def _backup_csv_path(output_csv, suffix, backup_dir=None):
    """Return a backup CSV path, optionally under a dedicated backup directory."""
    if not backup_dir:
        return _csv_sibling_path(output_csv, suffix)

    output_path = pathlib.Path(output_csv)
    backup_path = pathlib.Path(backup_dir) / f"{output_path.stem}{suffix}.csv"
    return str(backup_path)


def default_latest_backup_path(output_csv, backup_dir=None):
    """Return the rolling latest backup path for a benchmark output CSV."""
    return _backup_csv_path(output_csv, "_BACKUP", backup_dir=backup_dir)


def next_numbered_backup_path(output_csv, backup_dir=None):
    """Return the next available numbered backup path for a benchmark output CSV."""
    for n in range(1, 10000):
        candidate = _backup_csv_path(output_csv, f"_BACKUP_{n:04d}", backup_dir=backup_dir)
        if not os.path.exists(candidate):
            return candidate
    raise RuntimeError(f"Could not find available numbered backup path for {output_csv}")


def atomic_to_csv(df, path):
    """Write a dataframe to CSV through a temporary file and atomic replace."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    temp_path = f"{path}.tmp"
    df.to_csv(temp_path, index=False)
    os.replace(temp_path, path)


def save_benchmark_progress(
    df,
    output_csv,
    latest_backup_csv=None,
    numbered=False,
    backup_dir=None,
):
    """Save main output plus rolling/latest backup, optionally with a numbered backup."""
    latest_backup_csv = latest_backup_csv or default_latest_backup_path(
        output_csv,
        backup_dir=backup_dir,
    )

    atomic_to_csv(df, output_csv)
    atomic_to_csv(df, latest_backup_csv)

    numbered_path = None
    if numbered:
        numbered_path = next_numbered_backup_path(output_csv, backup_dir=backup_dir)
        atomic_to_csv(df, numbered_path)

    return numbered_path


def make_json_safe(obj):
    """Convert OpenAI/Pydantic-style objects into JSON-safe structures."""
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        return make_json_safe(obj.model_dump())
    if isinstance(obj, dict):
        return {str(k): make_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [make_json_safe(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "__dict__"):
        return make_json_safe(vars(obj))
    return str(obj)


def extract_readable_reasoning_details(reasoning_details):
    """Extract readable summary/text nodes without exposing encrypted payloads."""
    safe_details = make_json_safe(reasoning_details)
    selected = []

    def walk(value):
        if isinstance(value, dict):
            detail_type = safe_str(value.get("type", "")).casefold()
            if "encrypted" in detail_type or "redacted" in detail_type:
                return
            for key, child in value.items():
                key_name = safe_str(key).casefold()
                if key_name in {"text", "summary", "thinking"} and isinstance(child, str):
                    text = child.strip()
                    if text:
                        selected.append(text)
                elif key_name not in {"data", "signature"}:
                    walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(safe_details)
    deduplicated = []
    seen = set()
    for text in selected:
        if text not in seen:
            seen.add(text)
            deduplicated.append(text)
    return "\n\n".join(deduplicated)


def model_names_from_models(models=None):
    """Return model names from a model config list or string list."""
    models = models or MODELS
    names = []
    for model in models:
        if isinstance(model, dict):
            names.append(model["name"])
        else:
            names.append(str(model))
    return names


def normalize_case_id(value):
    """Normalize CSV case IDs so 1 and 1.0 compare consistently."""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass

    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def numeric_case_sort_key(case_id):
    """Sort numeric case IDs numerically and non-numeric IDs after them."""
    text = normalize_case_id(case_id)
    return (0, int(text)) if text.isdigit() else (1, text)


def case_id_match_mask(df, case_id):
    """Return rows whose stored case ID matches case_id after internal normalization."""
    if "Master_Case_ID" not in df.columns:
        return pd.Series(False, index=df.index)
    target = normalize_case_id(case_id)
    return df["Master_Case_ID"].apply(normalize_case_id) == target


def safe_str(value):
    """Return an empty string for pandas null values, else str(value)."""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    return str(value)


def compact_text(value):
    """Collapse whitespace for compact audit previews."""
    return re.sub(r"\s+", " ", safe_str(value)).strip()


def normalize_diag_for_abstention(value):
    """Normalize obvious I-don't-know variants for conservative analysis triage."""
    text = safe_str(value).strip().lower()
    text = text.replace("’", "'")
    return re.sub(r"[^a-z0-9]+", "", text)


def is_abstention_variant(value):
    """Return True for narrow no-paid abstention spelling variants."""
    return normalize_diag_for_abstention(value) in {
        "idontknow",
        "idonotknow",
        "dontknow",
        "unknown",
    }


def is_exact_valid_i_dont_know(value):
    """Return True only for the canonical benchmark abstention."""
    return safe_str(value).strip() == "I don't know"


def is_valid_likert_value(value):
    """Return True when value is a valid RadLE Likert confidence score."""
    try:
        if pd.isna(value):
            return False
    except Exception:
        pass

    text = str(value).strip()
    if text == "" or text.lower() in {
        "none",
        "null",
        "nan",
        "na",
        "n/a",
        "error",
        "parse_failed",
    }:
        return False

    try:
        return float(text) in {0.0, 1.0, 2.0, 3.0, 4.0}
    except Exception:
        return False


def is_null_likert_value(value):
    """Return True when a CSV/JSON value represents a null Likert score."""
    try:
        if pd.isna(value):
            return True
    except Exception:
        pass

    return str(value).strip().lower() in {
        "",
        "none",
        "null",
        "nan",
        "na",
        "n/a",
    }


def text_blob(row, model_name):
    """Collect model-specific diagnostic, reasoning, and raw text fields."""
    cols = [
        f"Diagnosis_{model_name}",
        f"Likert_{model_name}",
        f"Raw_Response_{model_name}",
        f"Reasoning_{model_name}",
        f"Reasoning_Raw_{model_name}",
        f"Reasoning_Details_{model_name}",
        f"Usage_JSON_{model_name}",
    ]

    parts = []
    for col in cols:
        if col in row.index:
            value = row.get(col)
            try:
                if pd.isna(value):
                    continue
            except Exception:
                pass
            parts.append(str(value))

    return "\n".join(parts)


def is_provider_content_block_text(text):
    """Detect likely provider/content/safety policy blocks in text."""
    text = safe_str(text).lower()
    return any(marker in text for marker in PROVIDER_CONTENT_BLOCK_MARKERS)


def is_provider_content_block(row, model_name):
    """Detect likely provider/content/safety policy blocks in one model cell."""
    return is_provider_content_block_text(text_blob(row, model_name))


def extract_from_raw_no_write(raw_text):
    """Try to recover diagnosis JSON from raw text without mutating output data."""
    diag, likert = extract_json_safely(raw_text)
    if safe_str(diag).strip() in {"", "PARSE_FAILED", "JSON_MISSING_KEY"}:
        return None, None, ""
    return diag, likert, "extract_json_safely"


def normalize_likert_for_output(value):
    """Return RadLE Likert values as ints and null-like values as None."""
    if is_null_likert_value(value):
        return None

    try:
        numeric = float(str(value).strip())
        if numeric in {0.0, 1.0, 2.0, 3.0, 4.0}:
            return int(numeric)
    except Exception:
        pass

    return value


def no_paid_cleanup_values(info):
    """Return diagnosis/Likert values that can be safely written without an API call."""
    if info.get("bucket") != "no_paid_cleanup":
        return None, None

    rescued_diag = info.get("rescued_diag")
    if safe_str(rescued_diag).strip() == "":
        return None, None

    if is_exact_valid_i_dont_know(rescued_diag) or is_abstention_variant(rescued_diag):
        return "I don't know", None

    rescued_likert = info.get("rescued_likert")
    if is_valid_likert_value(rescued_likert):
        return safe_str(rescued_diag).strip(), normalize_likert_for_output(rescued_likert)

    return None, None


def apply_no_paid_cleanup_to_cell(df, df_idx, model_name, info):
    """Write recovered diagnosis/Likert values for one no-paid cleanup cell."""
    diag_col = f"Diagnosis_{model_name}"
    likert_col = f"Likert_{model_name}"
    if diag_col not in df.columns or likert_col not in df.columns:
        return False

    cleaned_diag, cleaned_likert = no_paid_cleanup_values(info)
    if cleaned_diag is None:
        return False

    df.at[df_idx, diag_col] = cleaned_diag
    df.at[df_idx, likert_col] = cleaned_likert
    return True


def build_no_paid_cleanup_plan(df, models=None, max_output_tokens=MAX_OUTPUT_TOKENS):
    """Build a dataframe of cells that can be repaired from raw text without API calls."""
    if "Master_Case_ID" not in df.columns:
        raise ValueError("Benchmark dataframe must contain Master_Case_ID.")

    model_by_name = {m["name"]: m for m in (models or MODELS)}
    model_names = list(model_by_name)
    rows = []
    for _, row in df.iterrows():
        case_id = normalize_case_id(row["Master_Case_ID"])
        for model_name in model_names:
            info = classify_cell_for_audit(
                row,
                model_name,
                attempts=0,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model_by_name[model_name]),
            )
            if info.get("bucket") != "no_paid_cleanup":
                continue

            cleaned_diag, cleaned_likert = no_paid_cleanup_values(info)
            if cleaned_diag is None:
                continue

            rows.append({
                "Master_Case_ID": case_id,
                "model": model_name,
                "status": info.get("status", ""),
                "reason": info.get("reason", ""),
                "current_diagnosis": safe_str(row.get(f"Diagnosis_{model_name}", "")),
                "current_likert": safe_str(row.get(f"Likert_{model_name}", "")),
                "rescued_diag": info.get("rescued_diag", ""),
                "rescued_likert": info.get("rescued_likert", ""),
                "cleanup_diagnosis": cleaned_diag,
                "cleanup_likert": cleaned_likert,
                "rescue_method": info.get("rescue_method", ""),
            })

    return pd.DataFrame(rows)


def apply_no_paid_cleanups(df, models=None, verbose=False, max_output_tokens=MAX_OUTPUT_TOKENS):
    """Apply all no-paid cleanup candidates in-place and return the number changed."""
    model_by_name = {m["name"]: m for m in (models or MODELS)}
    model_names = list(model_by_name)
    cleanup_count = 0

    for df_idx in df.index:
        row = df.loc[df_idx]
        case_id = normalize_case_id(row["Master_Case_ID"]) if "Master_Case_ID" in row.index else ""
        for model_name in model_names:
            info = classify_cell_for_audit(
                row,
                model_name,
                attempts=0,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model_by_name[model_name]),
            )
            if apply_no_paid_cleanup_to_cell(df, df_idx, model_name, info):
                cleanup_count += 1
                if verbose:
                    print(
                        f"No-API cleanup: case {case_id} | {model_name} | "
                        f"{info.get('reason')}"
                    )
                row = df.loc[df_idx]

    return cleanup_count


def get_token_value(row, model_name, col_prefix):
    """Return numeric token value for a model cell, defaulting to 0."""
    col = f"{col_prefix}_{model_name}"
    if col not in row.index:
        return 0
    value = row.get(col)
    try:
        if pd.isna(value) or str(value).strip() == "":
            return 0
        return float(value)
    except Exception:
        return 0


def _empty_dataframe(columns):
    return pd.DataFrame(columns=columns)


def _normalize_expected_case_ids(expected_case_ids):
    if expected_case_ids is None:
        return []
    if isinstance(expected_case_ids, int):
        return [str(i) for i in range(1, expected_case_ids + 1)]
    return [normalize_case_id(x) for x in expected_case_ids]


def _load_call_log(call_log_csv):
    if not call_log_csv or not os.path.exists(call_log_csv):
        return pd.DataFrame()
    try:
        call_log_df = pd.read_csv(call_log_csv, dtype={"Master_Case_ID": str})
    except pd.errors.EmptyDataError:
        return pd.DataFrame()
    if "Master_Case_ID" in call_log_df.columns:
        call_log_df["Master_Case_ID"] = call_log_df["Master_Case_ID"].apply(normalize_case_id)
    return call_log_df


def get_repair_attempts_from_log(repair_log_df, case_id, model_name):
    """Count repair attempts from separate repair log STARTED events."""
    required = {"Master_Case_ID", "model", "event"}
    if repair_log_df is None or not len(repair_log_df) or not required.issubset(repair_log_df.columns):
        return 0

    events = repair_log_df["event"].astype(str).str.upper()
    mask = (
        (repair_log_df["Master_Case_ID"].astype(str).apply(normalize_case_id) == normalize_case_id(case_id))
        & (repair_log_df["model"].astype(str) == str(model_name))
        & (events == "REPAIR_STARTED")
    )
    return int(mask.sum())


def _repair_status(status, bucket, reason, needs_api_repair, max_attempts, **extra):
    result = {
        "status": status,
        "bucket": bucket,
        "reason": reason,
        "needs_api_repair": bool(needs_api_repair),
        "max_attempts": int(max_attempts),
    }
    result.update(extra)
    return result


def classify_cell_for_audit(
    row,
    model_name,
    attempts=0,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    require_token_usage=False,
    require_readable_reasoning=False,
):
    """Classify one case-model cell for audit and targeted repair planning."""
    diag_col = f"Diagnosis_{model_name}"
    likert_col = f"Likert_{model_name}"
    raw_col = f"Raw_Response_{model_name}"

    diagnosis = safe_str(row.get(diag_col, "")) if diag_col in row.index else ""
    likert = row.get(likert_col, "") if likert_col in row.index else ""
    raw = safe_str(row.get(raw_col, "")) if raw_col in row.index else ""
    completion_tokens = get_token_value(row, model_name, "Total_Tokens_Out")
    prompt_tokens = get_token_value(row, model_name, "Prompt_Tokens")
    reasoning = safe_str(row.get(f"Reasoning_Raw_{model_name}", ""))
    hit_max_tokens = completion_tokens >= max_output_tokens

    if diag_col not in row.index:
        return _repair_status(
            "repair_target_missing_diagnosis_column",
            "paid_repair",
            "missing_diagnosis_column",
            attempts < MAX_REPAIR_ATTEMPTS_MALFORMED,
            MAX_REPAIR_ATTEMPTS_MALFORMED,
        )

    if diagnosis.strip() == "":
        return _repair_status(
            "repair_target_missing_or_empty_diagnosis",
            "paid_repair",
            "missing_or_empty_diagnosis",
            attempts < MAX_REPAIR_ATTEMPTS_MALFORMED,
            MAX_REPAIR_ATTEMPTS_MALFORMED,
        )

    if require_token_usage and (completion_tokens <= 0 or prompt_tokens <= 0):
        needs = attempts < MAX_REPAIR_ATTEMPTS_MALFORMED
        return _repair_status(
            "repair_target_zero_token_usage" if needs else "repair_exhausted_zero_token_usage",
            "paid_repair" if needs else "terminal",
            "zero_or_missing_token_usage" if needs else "repair_exhausted_zero_token_usage",
            needs,
            MAX_REPAIR_ATTEMPTS_MALFORMED,
        )

    if require_readable_reasoning and not reasoning.strip():
        # A missing explanation alone is never a reason for another paid call.
        # Retain the usual classification when the answer has another problem.
        answer_status = classify_cell_for_audit(
            row, model_name, attempts=attempts,
            max_output_tokens=max_output_tokens,
            require_token_usage=require_token_usage,
            require_readable_reasoning=False,
        )
        if answer_status["bucket"] != "accepted":
            return answer_status
        return _repair_status(
            "analysis_flag_missing_readable_reasoning",
            "analysis_flag",
            "missing_readable_reasoning",
            False,
            0,
        )

    if is_exact_valid_i_dont_know(diagnosis):
        if not is_null_likert_value(likert):
            return _repair_status(
                "analysis_flag_i_dont_know_non_null_likert",
                "analysis_flag",
                "abstention_likert_ignored_in_analysis",
                False,
                0,
            )

        return _repair_status(
            "accepted_i_dont_know",
            "accepted",
            "accepted_i_dont_know",
            False,
            0,
        )

    if is_abstention_variant(diagnosis):
        return _repair_status(
            "analysis_flag_abstention_variant",
            "analysis_flag",
            "abstention_variant_preserve_raw",
            False,
            0,
        )

    if diagnosis in {"API_ERROR", "ERROR", "NULL_ERROR"}:
        if is_provider_content_block(row, model_name):
            needs = attempts < MAX_REPAIR_ATTEMPTS_PROVIDER_BLOCK
            return _repair_status(
                "repair_target_provider_content_block_once" if needs else "terminal_provider_content_block",
                "limited_provider_retry" if needs else "terminal",
                "provider_content_block_retry_once" if needs else "terminal_provider_content_block",
                needs,
                MAX_REPAIR_ATTEMPTS_PROVIDER_BLOCK,
            )

        needs = attempts < MAX_REPAIR_ATTEMPTS_API_ERROR
        return _repair_status(
            "repair_target_api_error_non_content" if needs else "repair_exhausted_api_error_non_content",
            "paid_repair" if needs else "terminal",
            "api_error_non_content" if needs else "repair_exhausted_api_error_non_content",
            needs,
            MAX_REPAIR_ATTEMPTS_API_ERROR,
        )

    if diagnosis in {"PARSE_FAILED", "JSON_MISSING_KEY"}:
        rescued_diag, rescued_likert, rescue_method = extract_from_raw_no_write(raw)

        if rescued_diag is not None:
            if is_exact_valid_i_dont_know(rescued_diag) or is_abstention_variant(rescued_diag):
                return _repair_status(
                    "cleanup_target_parse_to_abstention",
                    "no_paid_cleanup",
                    f"{diagnosis.lower()}_raw_reparse_to_abstention",
                    False,
                    0,
                    rescued_diag=rescued_diag,
                    rescued_likert=rescued_likert,
                    rescue_method=rescue_method,
                )

            if is_valid_likert_value(rescued_likert):
                return _repair_status(
                    "cleanup_target_parse_to_clean_diagnosis",
                    "no_paid_cleanup",
                    f"{diagnosis.lower()}_raw_reparse_to_clean_json",
                    False,
                    0,
                    rescued_diag=rescued_diag,
                    rescued_likert=rescued_likert,
                    rescue_method=rescue_method,
                )

            needs = attempts < MAX_REPAIR_ATTEMPTS_MALFORMED
            return _repair_status(
                "repair_target_parse_recovered_diag_bad_likert"
                if needs
                else "repair_exhausted_parse_recovered_diag_bad_likert",
                "paid_repair" if needs else "terminal",
                f"{diagnosis.lower()}_raw_has_diag_but_bad_likert",
                needs,
                MAX_REPAIR_ATTEMPTS_MALFORMED,
                rescued_diag=rescued_diag,
                rescued_likert=rescued_likert,
                rescue_method=rescue_method,
            )

        if raw.strip() == "":
            detail = "parse_failed_empty_raw"
        elif hit_max_tokens:
            detail = "parse_failed_hit_max_tokens"
        else:
            detail = "parse_failed_raw_not_recoverable"

        needs = attempts < MAX_REPAIR_ATTEMPTS_MALFORMED
        return _repair_status(
            f"repair_target_{detail}" if needs else f"repair_exhausted_{detail}",
            "paid_repair" if needs else "terminal",
            detail if needs else f"repair_exhausted_{detail}",
            needs,
            MAX_REPAIR_ATTEMPTS_MALFORMED,
        )

    if not is_valid_likert_value(likert):
        needs = attempts < MAX_REPAIR_ATTEMPTS_MALFORMED
        return _repair_status(
            "repair_target_invalid_or_missing_likert"
            if needs
            else "repair_exhausted_invalid_or_missing_likert",
            "paid_repair" if needs else "terminal",
            "invalid_or_missing_likert_with_diagnosis"
            if needs
            else "repair_exhausted_invalid_or_missing_likert",
            needs,
            MAX_REPAIR_ATTEMPTS_MALFORMED,
        )

    return _repair_status(
        "accepted_clean_diagnosis",
        "accepted",
        "accepted_clean_diagnosis",
        False,
        0,
    )


def requires_positive_token_usage(model):
    """Return True for OpenRouter-routed models where 0/0 usage is not acceptable."""
    return not (
        uses_native_openai(model)
        or uses_native_anthropic(model)
        or uses_native_google(model)
    )


def _dataset_integrity_table(df, expected_case_ids, model_names):
    case_ids = df["Master_Case_ID"].astype(str) if "Master_Case_ID" in df.columns else pd.Series([], dtype=str)
    counts = case_ids.value_counts()
    duplicates = sorted(counts[counts > 1].index.tolist(), key=numeric_case_sort_key)
    expected = _normalize_expected_case_ids(expected_case_ids)
    actual = set(case_ids.tolist())
    missing = sorted(set(expected) - actual, key=numeric_case_sort_key) if expected else []
    extra = sorted(actual - set(expected), key=numeric_case_sort_key) if expected else []

    return pd.DataFrame([
        {"metric": "rows", "value": len(df)},
        {"metric": "unique_cases", "value": len(actual)},
        {"metric": "columns", "value": len(df.columns)},
        {"metric": "models_audited", "value": len(model_names)},
        {"metric": "expected_case_model_cells", "value": len(actual) * len(model_names)},
        {"metric": "duplicate_case_ids", "value": ", ".join(duplicates) if duplicates else "none"},
        {"metric": "missing_expected_case_ids", "value": ", ".join(missing) if missing else "none"},
        {"metric": "extra_case_ids", "value": ", ".join(extra) if extra else "none"},
    ])


def _audit_call_log_tables(call_log_df, audit_df):
    result = {
        "call_log_event_status": _empty_dataframe(["event", "status", "rows"]),
        "call_log_last_started": _empty_dataframe(["Master_Case_ID", "model", "timestamp_utc", "event", "status", "error"]),
        "call_log_imbalances": _empty_dataframe([]),
        "call_log_repeated": _empty_dataframe([]),
        "call_log_failed_cells": _empty_dataframe([]),
        "call_log_failed_but_now_ok": _empty_dataframe(["Master_Case_ID", "model"]),
        "call_log_current_problem_no_failed_log": _empty_dataframe(["Master_Case_ID", "model"]),
        "call_log_tail": _empty_dataframe([]),
    }
    required = {"Master_Case_ID", "model", "event", "status"}
    if call_log_df is None or not len(call_log_df) or not required.issubset(call_log_df.columns):
        return result

    calls = call_log_df.copy()
    calls["Master_Case_ID"] = calls["Master_Case_ID"].apply(normalize_case_id)
    calls["_event_upper"] = calls["event"].astype(str).str.upper()
    calls["_status_upper"] = calls["status"].astype(str).str.upper()

    result["call_log_event_status"] = (
        calls.groupby(["event", "status"], dropna=False)
        .size()
        .reset_index(name="rows")
    )

    if "timestamp_utc" in calls.columns:
        calls["_ts"] = pd.to_datetime(calls["timestamp_utc"], errors="coerce", utc=True)
        calls_sorted = calls.sort_values("_ts")
    else:
        calls["_ts"] = pd.NaT
        calls_sorted = calls.copy()

    last_events = calls_sorted.groupby(["Master_Case_ID", "model"], as_index=False).tail(1).copy()
    result["call_log_last_started"] = last_events[
        last_events["_event_upper"].str.endswith("STARTED")
    ].drop(columns=[c for c in ["_event_upper", "_status_upper", "_ts"] if c in last_events.columns], errors="ignore")

    grouped = calls.groupby(["Master_Case_ID", "model"]).agg(
        started_count=("_event_upper", lambda x: int(x.str.endswith("STARTED").sum())),
        finished_count=("_event_upper", lambda x: int(x.str.endswith("FINISHED").sum())),
        ok_count=("_status_upper", lambda x: int((x == "OK").sum())),
        failed_count=("_status_upper", lambda x: int((x == "FAILED").sum())),
        first_ts=("_ts", "min"),
        last_ts=("_ts", "max"),
    ).reset_index()
    grouped["started_minus_finished"] = grouped["started_count"] - grouped["finished_count"]

    result["call_log_imbalances"] = grouped[grouped["started_minus_finished"] != 0].copy()
    result["call_log_repeated"] = grouped[grouped["started_count"] > 1].copy()
    failed_cells = grouped[grouped["failed_count"] > 0].copy()
    result["call_log_failed_cells"] = failed_cells

    failed_pairs = set(zip(failed_cells["Master_Case_ID"].astype(str), failed_cells["model"].astype(str)))
    current_problem = audit_df[audit_df["bucket"].isin(["paid_repair", "limited_provider_retry", "terminal"])].copy()
    current_problem_pairs = set(zip(current_problem["Master_Case_ID"].astype(str), current_problem["model"].astype(str)))

    result["call_log_failed_but_now_ok"] = pd.DataFrame(
        sorted(failed_pairs - current_problem_pairs, key=lambda x: (numeric_case_sort_key(x[0]), x[1])),
        columns=["Master_Case_ID", "model"],
    )
    result["call_log_current_problem_no_failed_log"] = pd.DataFrame(
        sorted(current_problem_pairs - failed_pairs, key=lambda x: (numeric_case_sort_key(x[0]), x[1])),
        columns=["Master_Case_ID", "model"],
    )
    result["call_log_tail"] = calls.tail(30).drop(
        columns=[c for c in ["_event_upper", "_status_upper", "_ts"] if c in calls.columns],
        errors="ignore",
    )
    return result


def audit_benchmark_output(
    raw_csv,
    models=None,
    call_log_csv=None,
    expected_case_ids=None,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    *,
    output_cap_nonanswer_pairs=(),
):
    """Read-only audit of benchmark output quality. Performs no writes or API calls."""
    if not os.path.exists(raw_csv):
        raise FileNotFoundError(f"Raw CSV not found: {raw_csv}")

    df = pd.read_csv(raw_csv, dtype={"Master_Case_ID": str})
    if "Master_Case_ID" not in df.columns:
        raise ValueError("Benchmark CSV must contain Master_Case_ID.")

    df["Master_Case_ID"] = df["Master_Case_ID"].apply(normalize_case_id)
    model_by_name = {m["name"]: m for m in (models or MODELS)}
    model_names = list(model_by_name)
    call_log_df = _load_call_log(call_log_csv)
    output_cap_nonanswer_pairs = set(output_cap_nonanswer_pairs)

    records = []
    for _, row in df.iterrows():
        case_id = str(row["Master_Case_ID"])
        associated = safe_str(row.get("Associated_Images", ""))
        image_sha = safe_str(row.get("Image_SHA256", ""))

        for model_name in model_names:
            attempts = get_repair_attempts_from_log(call_log_df, case_id, model_name)
            if (case_id, model_name) in output_cap_nonanswer_pairs:
                info = _repair_status('terminal_output_cap_without_final_answer', 'terminal',
                                      'output_cap_reached_without_final_answer', False, 0)
            else:
                info = classify_cell_for_audit(
                    row,
                    model_name,
                    attempts=attempts,
                    max_output_tokens=max_output_tokens,
                    require_token_usage=requires_positive_token_usage(model_by_name[model_name]),
                    require_readable_reasoning=model_by_name[model_name].get("require_readable_reasoning", False),
                )

            raw = safe_str(row.get(f"Raw_Response_{model_name}", ""))
            completion_tokens = get_token_value(row, model_name, "Total_Tokens_Out")
            max_attempts = info.get("max_attempts", 0)

            records.append({
                "Master_Case_ID": case_id,
                "Associated_Images": associated,
                "Image_SHA256": image_sha,
                "model": model_name,
                "bucket": info.get("bucket", ""),
                "status": info.get("status", ""),
                "reason": info.get("reason", ""),
                "needs_api_repair": bool(info.get("needs_api_repair", False)),
                "repair_attempts_so_far": attempts,
                "attempt_count_source": "legacy_repair_call_log_not_concurrent_journal",
                "max_attempts": max_attempts,
                "remaining_attempts": max(0, int(max_attempts) - int(attempts)),
                "diagnosis": safe_str(row.get(f"Diagnosis_{model_name}", "")),
                "likert": safe_str(row.get(f"Likert_{model_name}", "")),
                "provider": safe_str(row.get(f"Provider_{model_name}", "")),
                "timestamp_utc": safe_str(row.get(f"Timestamp_UTC_{model_name}", "")),
                "completion_tokens": completion_tokens,
                "prompt_tokens": get_token_value(row, model_name, "Prompt_Tokens"),
                "reasoning_tokens": get_token_value(row, model_name, "Reasoning_Tokens"),
                "raw_len": len(raw.strip()),
                "hit_max_tokens": completion_tokens >= max_output_tokens,
                "raw_preview": compact_text(raw)[:300],
                "rescued_diag": info.get("rescued_diag", ""),
                "rescued_likert": info.get("rescued_likert", ""),
                "rescue_method": info.get("rescue_method", ""),
            })

    audit_df = pd.DataFrame(records)
    if audit_df.empty:
        audit_df = _empty_dataframe([
            "Master_Case_ID",
            "model",
            "bucket",
            "status",
            "reason",
            "needs_api_repair",
        ])

    repair_targets = audit_df[audit_df["needs_api_repair"] == True].copy()
    no_paid_cleanup = audit_df[audit_df["bucket"] == "no_paid_cleanup"].copy()
    analysis_flags = audit_df[audit_df["bucket"] == "analysis_flag"].copy()
    provider_blocks = audit_df[
        audit_df["reason"].astype(str).str.contains("provider_content_block", na=False)
    ].copy()

    problem = audit_df[
        audit_df["bucket"].isin([
            "no_paid_cleanup",
            "paid_repair",
            "limited_provider_retry",
            "analysis_flag",
            "terminal",
        ])
    ].copy()
    if problem.empty:
        problem_flags = _empty_dataframe([
            "model",
            "problem_cells",
            "empty_raw_cells",
            "max_token_cells",
            "mean_completion_tokens",
        ])
    else:
        problem_flags = problem.groupby("model").agg(
            problem_cells=("model", "size"),
            empty_raw_cells=("raw_len", lambda x: int((x == 0).sum())),
            max_token_cells=("hit_max_tokens", lambda x: int(x.sum())),
            mean_completion_tokens=("completion_tokens", "mean"),
        ).reset_index()

    abstentions = audit_df[
        audit_df["status"].isin([
            "accepted_i_dont_know",
            "analysis_flag_i_dont_know_non_null_likert",
            "analysis_flag_abstention_variant",
            "cleanup_target_parse_to_abstention",
        ])
    ].copy()
    abstention_summary = (
        abstentions["model"].value_counts().reset_index(name="abstention_like_cells")
        if len(abstentions)
        else _empty_dataframe(["model", "abstention_like_cells"])
    )
    if len(abstentions):
        abstention_summary = abstention_summary.rename(columns={"index": "model"})

    result = {
        "dataset_integrity": _dataset_integrity_table(df, expected_case_ids, model_names),
        "audit": audit_df,
        "bucket_summary": audit_df["bucket"].value_counts().reset_index(name="cells"),
        "status_summary": audit_df["status"].value_counts().reset_index(name="cells"),
        "repair_targets": repair_targets,
        "no_paid_cleanup": no_paid_cleanup,
        "analysis_flags": analysis_flags,
        "provider_content_blocks": provider_blocks,
        "problem_flags_by_model": problem_flags,
        "abstention_summary": abstention_summary,
    }
    result.update(_audit_call_log_tables(call_log_df, audit_df))
    return result


def uses_native_openai(model):
    """Return True for models that should bypass OpenRouter."""
    return model.get("provider") == "openai"


def uses_native_meta(model):
    return model.get("provider") == "meta_model_api"


def uses_native_anthropic(model):
    """Return True for models that should use the native Anthropic Messages API."""
    return model.get("provider") == "anthropic"


def _convert_content_for_anthropic(content_array):
    """Convert OpenAI-style content array to Anthropic Messages API format."""
    result = []
    for item in content_array:
        if item["type"] == "text":
            result.append({"type": "text", "text": item["text"]})
        elif item["type"] == "image_url":
            url = item["image_url"]["url"]
            header, data = url.split(",", 1)
            media_type = header.split(":")[1].split(";")[0]
            result.append({
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": data},
            })
    return result


def uses_native_google(model):
    """Return True for models that should use the native Google GenAI API."""
    return model.get("provider") == "google"


def _convert_content_for_gemini(content_array):
    """Convert OpenAI-style content array to google-genai Parts list."""
    parts = []
    for item in content_array:
        if item["type"] == "text":
            parts.append(item["text"])
        elif item["type"] == "image_url":
            url = item["image_url"]["url"]
            header, data = url.split(",", 1)
            mime_type = header.split(":")[1].split(";")[0]
            parts.append(
                google_genai_types.Part.from_bytes(
                    data=base64.b64decode(data),
                    mime_type=mime_type,
                )
            )
    return parts


def build_api_params(model, content_array, max_output_tokens, universal_temperature):
    """Build provider-specific request params for one model request."""
    max_output_tokens = model.get("max_output_tokens", max_output_tokens)
    if uses_native_anthropic(model):
        extra = model.get("extra") or {}
        params = {
            "model": model["id"],
            "max_tokens": max_output_tokens,
            "messages": [{"role": "user", "content": _convert_content_for_anthropic(content_array)}],
        }
        if "thinking" in extra:
            params["thinking"] = extra["thinking"]
        if "output_config" in extra:
            params["output_config"] = extra["output_config"]
        if "thinking" in extra or "output_config" in extra:
            # Sampling parameters are incompatible with these Claude request modes.
            pass
        else:
            params["temperature"] = universal_temperature
        return params

    if uses_native_google(model):
        extra = model.get("extra") or {}
        thinking_level = extra.get("thinking_level", "high")
        config = google_genai_types.GenerateContentConfig(
            max_output_tokens=max_output_tokens,
            temperature=universal_temperature,
            thinking_config=google_genai_types.ThinkingConfig(
                include_thoughts=True,
                thinking_level=thinking_level,
            ),
        )
        return {
            "model": model["id"],
            "contents": _convert_content_for_gemini(content_array),
            "config": config,
        }

    if uses_native_openai(model):
        api_params = {
            "model": model["id"],
            "messages": [{"role": "user", "content": content_array}],
            "max_completion_tokens": max_output_tokens,
        }

        extra = model.get("extra") or {}
        if extra.get("reasoning_effort"):
            api_params["reasoning_effort"] = extra["reasoning_effort"]

        return api_params

    if model.get("api_surface") == "responses":
        response_content = []
        for item in content_array:
            if item.get("type") == "text":
                response_content.append({"type": "input_text", "text": item.get("text", "")})
            elif item.get("type") == "image_url":
                image_url = item.get("image_url", {}).get("url")
                response_content.append({"type": "input_image", "image_url": image_url})
        extra = model.get("extra") or {}
        api_params = {
            "model": model["id"],
            "input": [{"role": "user", "content": response_content}],
            "reasoning": extra.get("reasoning", {"effort": "high", "summary": "detailed"}),
            "text": extra.get("text", {"format": {"type": "json_object"}}),
            "max_output_tokens": max_output_tokens,
            "store": False,
        }
        if model.get("stream"):
            api_params["stream"] = True
        if model.get("provider_routing"):
            api_params["extra_body"] = {"provider": model.get("provider_routing")}
        return api_params

    api_params = {
        "model": model["id"],
        "messages": [{"role": "user", "content": content_array}],
        model.get("output_token_parameter", "max_tokens"): max_output_tokens,
    }

    if model["id"] not in NO_TEMPERATURE_MODELS and not model.get("omit_sampling", False):
        api_params["temperature"] = universal_temperature

    extra_body = {}
    if model.get("extra"):
        extra_body.update(model.get("extra"))
    if model.get("provider_routing"):
        extra_body["provider"] = model.get("provider_routing")
    if model.get("omit_sampling", False):
        for sampling_key in ("temperature", "top_p", "top_k"):
            api_params.pop(sampling_key, None)
            extra_body.pop(sampling_key, None)
    if extra_body:
        api_params["extra_body"] = extra_body

    return api_params


def get_api_client(model, client, openai_client, anthropic_client=None, gemini_client=None, meta_client=None):
    """Select the appropriate provider client for the given model."""
    if uses_native_anthropic(model):
        if anthropic_client is None:
            raise ValueError("anthropic_client is required for native Anthropic models.")
        return anthropic_client
    if uses_native_google(model):
        if gemini_client is None:
            raise ValueError("gemini_client is required for native Google models.")
        return gemini_client
    if uses_native_openai(model):
        if openai_client is None:
            raise ValueError("openai_client is required for native OpenAI models.")
        return openai_client
    if uses_native_meta(model):
        if meta_client is None:
            raise ValueError("meta_client is required for Meta Model API models.")
        return meta_client
    return client


def build_image_index(image_folder):
    """Index benchmark image paths by normalized case ID."""
    image_paths = [
        str(p)
        for p in pathlib.Path(image_folder).rglob("*")
        if p.is_file() and p.suffix.lower() not in EXCLUDED_IMAGE_EXTENSIONS
    ]

    grouped = defaultdict(list)
    for path in image_paths:
        base_key = os.path.basename(path).split(".")[0]
        grouped[normalize_case_id(base_key)].append(path)

    for case_id in grouped:
        grouped[case_id].sort()

    return grouped


def rebuild_base_row(case_id, paths):
    """Build the non-model metadata columns for one benchmark case."""
    return {
        "Master_Case_ID": str(case_id),
        "Associated_Images": ", ".join(os.path.basename(p) for p in paths),
        "Image_SHA256": ", ".join(
            hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()[:16] for p in paths
        ),
    }


def build_content_array(case_id, image_index, prompt=PROMPT):
    """Build the OpenAI-style multimodal content array for one case."""
    paths = image_index.get(str(case_id), [])
    if not paths:
        raise RuntimeError(f"No image paths found for case {case_id}")

    content_array = [{"type": "text", "text": prompt}]
    for path in paths:
        content_array.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{get_mime_type(path)};base64,{encode_image(path)}"
                },
            }
        )
    return content_array


def _configured_provider_display(model):
    routes = (model.get("provider_routing") or {}).get("only") or []
    route = str(routes[0]).strip().lower() if len(routes) == 1 else ""
    return {
        "openai": "OpenAI",
        "xai/zdr": "xAI",
        "anthropic": "Anthropic",
        "azure": "Azure",
        "fireworks": "Fireworks",
        "google-ai-studio": "Google AI Studio",
    }.get(route, "UNKNOWN")


def normalize_openrouter_responses_response(response, model):
    """Normalize an OpenRouter Responses result into the existing extraction contract."""
    data = response.model_dump(mode="json") if hasattr(response, "model_dump") else make_json_safe(response)
    final_text_parts = []
    readable_parts = []
    reasoning_details = []
    for item in data.get("output") or []:
        if item.get("type") == "reasoning":
            for summary in item.get("summary") or []:
                text = summary.get("text") if isinstance(summary, dict) else None
                if isinstance(summary, dict) and summary.get("type") == "summary_text" and isinstance(text, str) and text.strip():
                    readable_parts.append(text.strip())
                    reasoning_details.append({"type": "reasoning.summary", "summary": text.strip()})
            for part in item.get("content") or []:
                text = part.get("text") if isinstance(part, dict) else None
                if isinstance(part, dict) and part.get("type") == "reasoning_text" and isinstance(text, str) and text.strip():
                    readable_parts.append(text.strip())
                    reasoning_details.append({"type": "reasoning.text", "text": text.strip()})
            if item.get("encrypted_content"):
                reasoning_details.append({"type": "reasoning.encrypted", "data": "[ENCRYPTED]"})
        elif item.get("type") == "message":
            for part in item.get("content") or []:
                text = part.get("text") if isinstance(part, dict) else None
                if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(text, str):
                    final_text_parts.append(text)

    readable = "\n\n".join(readable_parts)
    usage_data = data.get("usage") or {}
    output_details = usage_data.get("output_tokens_details") or {}
    message = SimpleNamespace(
        content="".join(final_text_parts),
        reasoning=readable,
        reasoning_details=reasoning_details,
        model_extra={"reasoning": readable, "reasoning_details": reasoning_details},
    )
    usage = SimpleNamespace(
        prompt_tokens=usage_data.get("input_tokens", usage_data.get("prompt_tokens", 0)) or 0,
        completion_tokens=usage_data.get("output_tokens", usage_data.get("completion_tokens", 0)) or 0,
        completion_tokens_details=SimpleNamespace(
            reasoning_tokens=output_details.get("reasoning_tokens", 0) or 0
        ),
        model_extra=usage_data,
    )
    return SimpleNamespace(
        id=data.get('id'),
        response_status=data.get('status'),
        incomplete_details=data.get('incomplete_details'),
        _radle_original_response=data,
        choices=[SimpleNamespace(message=message, finish_reason=data.get('finish_reason'),
                                 native_finish_reason=data.get('native_finish_reason'))],
        usage=usage,
        model=data.get("model") or "",
        model_extra={"provider": data.get("provider") or "UNKNOWN"},
    )


def case_rejection_diagnostic(body):
    """Use typed provider evidence, never a generic 403, to isolate one bad case."""
    if not isinstance(body, dict):
        return None
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    metadata = error.get("metadata") if isinstance(error.get("metadata"), dict) else {}
    code = next((v for v in (body.get("error_type"), error.get("error_type"),
                            metadata.get("error_type"), error.get("code")) if isinstance(v, str) and v), None)
    case_codes = {"content_policy_violation", "image_content_policy_violation", "refusal",
                  "invalid_image", "image_too_large", "image_too_small", "unsupported_image_format",
                  "image_not_found", "image_download_failed"}
    if code in case_codes or (code is None and isinstance(metadata.get("reasons"), list)
                             and metadata["reasons"] and "flagged_input" in metadata):
        policy_codes = {'content_policy_violation', 'image_content_policy_violation', 'refusal'}
        reason = ('Provider returned a content-policy/refusal code.' if code in policy_codes
                  else 'Provider returned a technical image-input error code.' if code is not None
                  else 'Provider metadata contains moderation flags; exact error code unavailable.')
        return {"category": "case_rejected", "provider_error_code": code or "moderation_flagged",
                "summary": reason + " Case held; no underlying clinical cause is inferred."}
    return None


def collect_openrouter_response_stream(stream, archive=None):
    """Accept completed Responses events only; cross-check typed reasoning text."""
    terminal = None
    fragments = {}
    for raw_event in stream:
        event = raw_event.model_dump(mode="json") if hasattr(raw_event, "model_dump") else make_json_safe(raw_event)
        if archive is not None:
            archive.write(json.dumps(event, ensure_ascii=False) + "\n")
            archive.flush()
        kind = event.get("type", "")
        if kind in {"error", "response.error", "response.failed", "response.incomplete"}:
            failure = RuntimeError("Responses stream failed or was incomplete; retain its event archive.")
            response_data = event.get("response") or {}
            reason = (response_data.get("incomplete_details") or {}).get("reason")
            usage = response_data.get("usage") or {}
            failure.radle_diagnostic = {
                "category": "output_limit" if reason == "max_output_tokens" else "stream_incomplete",
                "summary": "Response stopped at its output-token limit." if reason == "max_output_tokens" else "Provider stream did not complete.",
            }
            case_failure = case_rejection_diagnostic(response_data or event)
            if case_failure:
                failure.radle_diagnostic = case_failure
            for key, value in (("output_tokens", usage.get("output_tokens")),
                               ("max_output_tokens", response_data.get("max_output_tokens"))):
                if type(value) is int:
                    failure.radle_diagnostic[key] = value
            raise failure
        if kind == "response.completed":
            if terminal is not None:
                raise RuntimeError("Multiple terminal Responses events.")
            terminal = event.get("response")
        prefix, _, suffix = kind.rpartition(".")
        if prefix not in {"response.reasoning_summary_text", "response.reasoning_text"} or suffix not in {"delta", "done"}:
            continue
        field = "summary_index" if prefix.endswith("summary_text") else "content_index"
        position, output_index = event.get(field), event.get("output_index")
        text = event.get("delta" if suffix == "delta" else "text")
        if type(position) is not int or type(output_index) is not int or min(position, output_index) < 0 or not isinstance(text, str):
            raise RuntimeError("Malformed typed reasoning stream event.")
        key = (output_index, "summary" if field == "summary_index" else "content", position)
        part = fragments.setdefault(key, {"delta": "", "done": None, "id": event.get("item_id")})
        if part["done"] is not None or part["id"] != event.get("item_id"):
            raise RuntimeError("Duplicate or out-of-order reasoning stream event.")
        if suffix == "delta":
            part["delta"] += text
        else:
            part["done"] = text
    if not isinstance(terminal, dict) or terminal.get("status") != "completed":
        raise RuntimeError("Responses stream ended without a completed response.")
    actual = {}
    for key, part in fragments.items():
        if part["done"] is None or (part["delta"] and part["delta"] != part["done"]):
            raise RuntimeError("Reasoning stream delta/done mismatch.")
        if part["done"].strip():
            actual[key] = part["done"]
    expected = {}
    for index, item in enumerate(terminal.get("output") or []):
        if item.get("type") != "reasoning":
            continue
        for field, expected_type in (("summary", "summary_text"), ("content", "reasoning_text")):
            for position, part in enumerate(item.get(field) or []):
                if part.get("type") == expected_type and isinstance(part.get("text"), str) and part["text"].strip():
                    expected[(index, field, position)] = part["text"]
    if actual != expected:
        raise RuntimeError("Streamed reasoning differs from the final typed reasoning fields.")
    return terminal


def enrich_openrouter_provider(data, api_client):
    """Resolve reported provider with bounded metadata-only retries; never repeat inference."""
    if data.get("provider") or not data.get("id"):
        return data
    if str(api_client.base_url).rstrip("/") != "https://openrouter.ai/api/v1":
        raise RuntimeError("Expected the OpenRouter API base URL.")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    query = urllib.parse.urlencode({"id": data["id"]})
    request = urllib.request.Request("https://openrouter.ai/api/v1/generation?" + query,
        headers={"Authorization": "Bearer " + api_client.api_key, "Accept": "application/json"})
    # Completed Responses generations can take more than seven seconds to index.
    # Extend only read-only metadata polling; never repeat the model request.
    for attempt, delay in enumerate((0, 1, 2, 4, 8, 15), start=1):
        if delay:
            time.sleep(delay)
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as result:
                metadata = json.load(result).get("data") or {}
            if metadata.get("id") != data["id"]:
                raise ValueError("Generation identity mismatch")
            if not isinstance(metadata.get("provider_name"), str) or not metadata["provider_name"].strip():
                raise LookupError("Generation provider not available yet")
            data["generation_metadata"] = metadata
            data["provider"] = metadata["provider_name"].strip()
            data.pop("generation_metadata_error", None)
            break
        except Exception as exc:
            status = getattr(exc, "code", None)
            data["generation_metadata_error"] = type(exc).__name__
            data.setdefault("generation_metadata_lookup_errors", []).append(
                {"attempt": attempt, "error": type(exc).__name__, "http_status": status})
            retryable = (status in {404, 408, 429, 500, 502, 503, 504}
                or isinstance(exc, (urllib.error.URLError, TimeoutError, LookupError)))
            # HTTPError inherits URLError; do not retry authentication or other hard failures.
            if isinstance(exc, urllib.error.HTTPError):
                retryable = status in {404, 408, 429, 500, 502, 503, 504}
            if not retryable:
                break
    return data


def call_openrouter_responses(api_client, api_params, model):
    """Preserve Responses evidence and use reported identity, never requested identity."""
    archive_path = None
    if model.get("response_archive_dir"):
        folder = pathlib.Path(model["response_archive_dir"])
        folder.mkdir(parents=True, exist_ok=True)
        archive_path = folder / (uuid.uuid4().hex + ".jsonl")
    try:
        response = api_client.responses.create(**api_params)
    except Exception as exc:
        case_failure = case_rejection_diagnostic(getattr(exc, "body", None))
        if case_failure and getattr(exc, "status_code", None) not in {401, 402}:
            exc.radle_diagnostic = case_failure
        # HTTP rejection happens before a stream exists; preserve its evidence too.
        if archive_path:
            def redact(value):
                if isinstance(value, dict):
                    return {k: redact(v) for k, v in value.items()
                            if str(k).lower() not in {"authorization", "api_key", "api-key", "headers", "request"}}
                if isinstance(value, list):
                    return [redact(v) for v in value]
                if isinstance(value, str):
                    key = getattr(api_client, "api_key", None)
                    if isinstance(key, str) and key:
                        value = value.replace(key, "[REDACTED_KEY]")
                    return re.sub(r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=]+", "[REDACTED_IMAGE]", value)
                return value
            error_path = archive_path.with_suffix(".error.json")
            try:
                evidence = {"error_type": type(exc).__name__,
                            "http_status": getattr(exc, "status_code", None),
                            "body": redact(make_json_safe(getattr(exc, "body", None)))}
                with error_path.open("x", encoding="utf-8") as saved:
                    json.dump(evidence, saved, ensure_ascii=False)
                    saved.flush()
                    os.fsync(saved.fileno())
                exc.radle_archive = str(error_path)
            except Exception as archive_error:
                # A failed diagnostic write must not replace the original HTTP status.
                exc.radle_archive_error = type(archive_error).__name__
        raise
    if api_params.get("stream"):
        try:
            if archive_path:
                with archive_path.open("x", encoding="utf-8") as archive:
                    data = collect_openrouter_response_stream(response, archive)
            else:
                data = collect_openrouter_response_stream(response)
        except Exception as exc:
            if archive_path:
                exc.radle_archive = str(archive_path)
            raise
        finally:
            if hasattr(response, "close"):
                response.close()
    else:
        data = response.model_dump(mode="json") if hasattr(response, "model_dump") else make_json_safe(response)
    # Preserve the original envelope before enrichment or normalization can fail.
    if archive_path:
        from radle_attempt_artifacts import persist
        raw_receipt = persist(archive_path.parent,
            {'attempt_id': archive_path.stem, 'api_surface': 'responses'}, 'response_received', data,
            sensitive_values=(getattr(api_client, 'api_key', None),))
    # The Responses body may omit provider identity. Generation metadata is
    # read-only and must correspond to this exact returned response ID.
    try:
        enrich_openrouter_provider(data, api_client)
        if archive_path:
            with archive_path.with_suffix(".response.json").open("x", encoding="utf-8") as saved:
                json.dump(data, saved, ensure_ascii=False)
        return normalize_openrouter_responses_response(data, model)
    except Exception as exc:
        if archive_path:
            exc.radle_response_receipt = raw_receipt
        raise



def call_model(
    model,
    content_array,
    client,
    openai_client=None,
    anthropic_client=None,
    gemini_client=None,
    meta_client=None,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    universal_temperature=UNIVERSAL_TEMPERATURE,
    max_retries=3,
):
    """Call one model with transport retries."""
    api_params = build_api_params(
        model,
        content_array,
        max_output_tokens,
        universal_temperature,
    )
    api_client = get_api_client(model, client, openai_client, anthropic_client, gemini_client, meta_client)

    response = None
    last_error = "Unknown error occurred before execution"
    grok_fallback_used = False
    latency = 0

    for attempt in range(model.get("max_transport_attempts", max_retries)):
        try:
            t0 = time.time()
            if model.get("api_surface") == "responses":
                response = call_openrouter_responses(api_client, api_params, model)
            elif uses_native_anthropic(model):
                response = api_client.messages.create(**api_params)
            elif uses_native_google(model):
                response = api_client.models.generate_content(**api_params)
            else:
                response = api_client.chat.completions.create(**api_params)
            latency = round(time.time() - t0, 1)
            break
        except Exception as exc:
            last_error = str(exc)

            fatal_patterns = [
                "error code: 404",
                "error code: 400",
                "http 404",
                "http 400",
                "balance",
                "quota",
                "insufficient_quota",
            ]
            if any(pattern in last_error.lower() for pattern in fatal_patterns):
                break

            if attempt < max_retries - 1:
                delay = 5 * (2**attempt)
                print(f"    Attempt {attempt + 1} failed. Retrying in {delay}s.")
                time.sleep(delay)

    if response is None:
        raise RuntimeError(last_error)

    return response, latency, api_params, grok_fallback_used


def _logged_request_extra(model, api_params):
    if uses_native_anthropic(model):
        return {k: api_params[k] for k in ("thinking", "output_config") if k in api_params}
    if uses_native_google(model):
        return model.get("extra")
    if model.get("api_surface") == "responses":
        logged = {
            "reasoning": api_params.get("reasoning"),
            "text": api_params.get("text"),
            "stream": api_params.get("stream", False),
            "max_output_tokens": api_params.get("max_output_tokens"),
        }
        provider = (api_params.get("extra_body") or {}).get("provider")
        if provider is not None:
            logged["provider"] = provider
        return logged
    return api_params.get("extra_body", None) if api_params else None


def extract_result(response, latency, api_params, grok_fallback_used, model):
    """Extract benchmark CSV fields from one provider response."""
    # Cohort route assertions run before a response can enter a result row.
    if model.get("expected_returned_model_ids"):
        returned_id = getattr(response, "model", None)
        returned_provider = (getattr(response, "model_extra", None) or {}).get("provider")
        if returned_id not in model["expected_returned_model_ids"]:
            raise RuntimeError(f"Returned model mismatch for {model['name']}: {returned_id}")
        if returned_provider != model.get("expected_provider"):
            raise RuntimeError(f"Returned provider mismatch for {model['name']}: {returned_provider}")
    if uses_native_anthropic(model):
        raw_answer = ""
        raw_reasoning_text = ""
        for block in response.content:
            if block.type == "text":
                raw_answer = block.text.strip()
            elif block.type == "thinking":
                thinking_text = (getattr(block, "thinking", "") or "").strip()
                if thinking_text:
                    raw_reasoning_text = "\n\n".join(
                        value for value in (raw_reasoning_text, thinking_text) if value
                    )
        thoughts = raw_reasoning_text
        reasoning_details_text = ""
        reasoning_tokens = 0
        completion_tokens = getattr(response.usage, "output_tokens", 0) if response.usage else 0
        prompt_tokens = getattr(response.usage, "input_tokens", 0) if response.usage else 0
        if response.usage:
            output_details = getattr(response.usage, "output_tokens_details", None)
            if isinstance(output_details, dict):
                reasoning_tokens = output_details.get("thinking_tokens", 0) or 0
            elif output_details is not None:
                reasoning_tokens = getattr(output_details, "thinking_tokens", 0) or 0
        provider_used = "Anthropic"
    elif uses_native_google(model):
        raw_answer = (response.text or "").strip()
        raw_reasoning_text = ""
        try:
            for part in response.candidates[0].content.parts:
                if getattr(part, "thought", False) and part.text:
                    raw_reasoning_text += part.text
            raw_reasoning_text = raw_reasoning_text.strip()
        except (AttributeError, IndexError):
            pass
        thoughts = raw_reasoning_text
        reasoning_details_text = ""
        usage_meta = response.usage_metadata
        prompt_tokens = getattr(usage_meta, "prompt_token_count", 0) if usage_meta else 0
        completion_tokens = getattr(usage_meta, "candidates_token_count", 0) if usage_meta else 0
        reasoning_tokens = getattr(usage_meta, "thoughts_token_count", 0) if usage_meta else 0
        provider_used = "Google"
    else:
        msg = response.choices[0].message
        from radle_attempt_artifacts import chat_final_text
        raw_answer = chat_final_text(getattr(msg, 'content', None))

        raw_reasoning_text = ""
        raw_reasoning = getattr(msg, "reasoning", None)
        if raw_reasoning is not None:
            raw_reasoning_text = str(raw_reasoning).strip()
        elif hasattr(msg, "model_extra") and msg.model_extra and "reasoning" in msg.model_extra:
            ext_reasoning = msg.model_extra["reasoning"]
            if ext_reasoning is not None:
                raw_reasoning_text = str(ext_reasoning).strip()

        reasoning_details_obj = getattr(msg, "reasoning_details", None)
        if reasoning_details_obj is None and hasattr(msg, "model_extra") and msg.model_extra:
            reasoning_details_obj = msg.model_extra.get("reasoning_details")

        reasoning_details_text = ""
        if reasoning_details_obj:
            readable_details = extract_readable_reasoning_details(reasoning_details_obj)
            if not raw_reasoning_text and readable_details:
                raw_reasoning_text = readable_details
            reasoning_details_text = json.dumps(
                make_json_safe(reasoning_details_obj),
                ensure_ascii=False,
            )

        reasoning_tokens = 0
        completion_tokens = 0
        prompt_tokens = 0
        if hasattr(response, "usage") and response.usage:
            usage = response.usage
            completion_tokens = getattr(usage, "completion_tokens", 0)
            prompt_tokens = getattr(usage, "prompt_tokens", 0)

            if hasattr(usage, "completion_tokens_details") and usage.completion_tokens_details:
                details = usage.completion_tokens_details
                if hasattr(details, "reasoning_tokens"):
                    reasoning_tokens = details.reasoning_tokens
                elif isinstance(details, dict):
                    reasoning_tokens = details.get("reasoning_tokens", 0)
                elif hasattr(details, "__dict__"):
                    reasoning_tokens = vars(details).get("reasoning_tokens", 0)

        if uses_native_openai(model):
            provider_used = "OpenAI"
        elif uses_native_meta(model):
            provider_used = "Meta Model API"
        else:
            provider_used = "UNKNOWN"
        if (
            not uses_native_openai(model)
            and not uses_native_meta(model)
            and hasattr(response, "model_extra")
            and response.model_extra
        ):
            provider_used = response.model_extra.get("provider", "UNKNOWN")

    if not raw_reasoning_text:
        raw_reasoning_text = extract_complete_embedded_reasoning(raw_answer)
    if raw_reasoning_text and reasoning_details_text:
        thoughts = raw_reasoning_text + "\n\n[reasoning_details]\n" + reasoning_details_text
    elif reasoning_details_text:
        thoughts = reasoning_details_text
    else:
        thoughts = raw_reasoning_text

    parse_answer = raw_answer
    if not uses_native_anthropic(model) and not uses_native_google(model):
        parse_answer = strip_local_vlm_thought_text(raw_answer)

    diag, likert = extract_json_safely(parse_answer)
    name = model["name"]

    return {
        f"Diagnosis_{name}": diag,
        f"Likert_{name}": likert,
        f"Prompt_Tokens_{name}": prompt_tokens,
        f"Total_Tokens_Out_{name}": completion_tokens,
        f"Reasoning_Tokens_{name}": reasoning_tokens,
        f"Latency_{name}": latency,
        f"Provider_{name}": provider_used,
        f"Timestamp_UTC_{name}": datetime.now(timezone.utc).isoformat(),
        f"Reasoning_{name}": thoughts,
        f"Reasoning_Raw_{name}": raw_reasoning_text,
        f"Reasoning_Details_{name}": reasoning_details_text,
        f"Actual_Request_Extra_{name}": json.dumps(
            _logged_request_extra(model, api_params),
            ensure_ascii=False,
        ),
        f"Grok_Fallback_Used_{name}": grok_fallback_used if name.startswith("grok_") else "",
        f"OpenRouter_Response_Model_{name}": getattr(response, "model", ""),
        f"Usage_JSON_{name}": json.dumps(
            make_json_safe(getattr(response, "usage", None)),
            ensure_ascii=False,
        ),
        f"Raw_Response_{name}": raw_answer[:2000],
    }


def failed_result(error, model, api_params=None, grok_fallback_used=False):
    """Build benchmark CSV fields for one failed model call."""
    name = model["name"]
    full_error = str(error)

    return {
        f"Diagnosis_{name}": "API_ERROR",
        f"Likert_{name}": "ERROR",
        f"Prompt_Tokens_{name}": 0,
        f"Total_Tokens_Out_{name}": 0,
        f"Reasoning_Tokens_{name}": 0,
        f"Latency_{name}": 0,
        f"Provider_{name}": "ERROR",
        f"Timestamp_UTC_{name}": datetime.now(timezone.utc).isoformat(),
        f"Reasoning_{name}": full_error,
        f"Reasoning_Raw_{name}": "",
        f"Reasoning_Details_{name}": "",
        f"Actual_Request_Extra_{name}": json.dumps(
            _logged_request_extra(model, api_params) if api_params else None,
            ensure_ascii=False,
        ),
        f"Grok_Fallback_Used_{name}": grok_fallback_used if name.startswith("grok_") else "",
        f"OpenRouter_Response_Model_{name}": "",
        f"Usage_JSON_{name}": "",
        f"Raw_Response_{name}": full_error[:2000],
    }


def _ensure_dataframe_columns(df, columns):
    """Add missing columns in one concat to avoid pandas fragmentation warnings."""
    missing = [col for col in columns if col not in df.columns]
    if not missing:
        return df

    additions = pd.DataFrame(index=df.index, columns=missing, dtype="object")
    return pd.concat([df, additions], axis=1).astype("object")


def _assign_row_values(df, df_idx, values):
    """Assign a row dictionary after adding any missing columns in batch."""
    df = _ensure_dataframe_columns(df, values.keys())
    for key, value in values.items():
        df.at[df_idx, key] = value
    return df


def assert_schema_stable(df, reference_columns, context=""):
    """Raise if dataframe columns differ from the reference schema."""
    current_columns = list(df.columns)
    if current_columns != list(reference_columns):
        prefix = f"{context}: " if context else ""
        raise ValueError(
            f"{prefix}benchmark schema changed. "
            f"Expected {len(reference_columns)} columns, got {len(current_columns)}."
        )


def build_repair_plan(
    df,
    models=None,
    repair_log_df=None,
    image_index=None,
    max_output_tokens=MAX_OUTPUT_TOKENS,
):
    """Build a dataframe of case-model cells eligible for targeted repair."""
    if "Master_Case_ID" not in df.columns:
        raise ValueError("Benchmark dataframe must contain Master_Case_ID.")

    work_df = df.copy()
    work_df["Master_Case_ID"] = work_df["Master_Case_ID"].apply(normalize_case_id)
    repair_log_df = repair_log_df if repair_log_df is not None else pd.DataFrame()
    model_by_name = {m["name"]: m for m in (models or MODELS)}
    rows = []

    for _, row in work_df.iterrows():
        case_id = str(row["Master_Case_ID"])
        for model_name, model in model_by_name.items():
            attempts = get_repair_attempts_from_log(repair_log_df, case_id, model_name)
            info = classify_cell_for_audit(
                row,
                model_name,
                attempts=attempts,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model),
                require_readable_reasoning=model.get("require_readable_reasoning", False),
            )
            if not info.get("needs_api_repair"):
                continue

            paths = image_index.get(case_id, []) if image_index is not None else []
            rows.append({
                "Master_Case_ID": case_id,
                "model": model_name,
                "model_id": model["id"],
                "status": info.get("status", ""),
                "reason": info.get("reason", ""),
                "repair_attempts_so_far": attempts,
                "max_attempts": info.get("max_attempts", 0),
                "remaining_attempts": max(0, int(info.get("max_attempts", 0)) - attempts),
                "has_images": bool(paths) if image_index is not None else "",
            })

    return pd.DataFrame(rows)


def _default_repair_path(input_csv):
    return _csv_sibling_path(input_csv, "_REPAIRED")


def _default_repair_log_path(output_csv):
    return _csv_sibling_path(output_csv, "_REPAIR_CALL_LOG")


def _default_repair_plan_path(output_csv):
    return _csv_sibling_path(output_csv, "_REPAIR_PLAN")


def _append_log_row(log_df, row):
    return pd.concat([log_df, pd.DataFrame([row])], ignore_index=True, sort=False)


def _write_repair_progress(
    df,
    reference_columns,
    output_csv,
    repair_log_df,
    repair_call_log_csv,
    numbered=False,
    backup_dir=None,
):
    assert_schema_stable(df, reference_columns, context="before repair save")
    numbered_path = save_benchmark_progress(
        df[reference_columns].copy(),
        output_csv,
        numbered=numbered,
        backup_dir=backup_dir,
    )
    if repair_call_log_csv:
        atomic_to_csv(repair_log_df, repair_call_log_csv)
    return numbered_path


def run_targeted_repair(
    client,
    image_folder,
    input_csv,
    output_csv=None,
    repair_call_log_csv=None,
    repair_plan_csv=None,
    confirmation="NO",
    models=None,
    prompt=PROMPT,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    universal_temperature=UNIVERSAL_TEMPERATURE,
    openai_client=None,
    anthropic_client=None,
    gemini_client=None,
    meta_client=None,
    repair_backup_interval=CHECKPOINT_CASE_INTERVAL,
    backup_dir=None,
):
    """Run schema-stable targeted repair for invalid or failed case-model cells."""
    if confirmation not in {"NO", "YES_REPAIR_10", "YES_REPAIR_ALL"}:
        raise ValueError("confirmation must be one of: NO, YES_REPAIR_10, YES_REPAIR_ALL")

    output_csv = output_csv or _default_repair_path(input_csv)
    repair_call_log_csv = repair_call_log_csv or _default_repair_log_path(output_csv)
    repair_plan_csv = repair_plan_csv or _default_repair_plan_path(output_csv)
    max_api_calls = {
        "NO": 0,
        "YES_REPAIR_10": 10,
        "YES_REPAIR_ALL": None,
    }[confirmation]

    if not os.path.exists(input_csv):
        raise FileNotFoundError(f"Repair input CSV not found: {input_csv}")

    image_index = build_image_index(image_folder)
    df_repair = pd.read_csv(input_csv, dtype={"Master_Case_ID": str}).astype("object")
    if "Master_Case_ID" not in df_repair.columns:
        raise ValueError("Repair input CSV must contain Master_Case_ID.")
    reference_columns = list(df_repair.columns)
    repair_log_df = _load_call_log(repair_call_log_csv)
    models = models or MODELS
    model_by_name = {m["name"]: m for m in models}

    no_paid_cleanup_plan_df = build_no_paid_cleanup_plan(
        df_repair,
        models=models,
        max_output_tokens=max_output_tokens,
    )
    repair_plan_df = build_repair_plan(
        df_repair,
        models=models,
        repair_log_df=repair_log_df,
        image_index=image_index,
        max_output_tokens=max_output_tokens,
    )

    print("")
    print("=== TARGETED REPAIR PLAN ===")
    print(f"Input CSV: {input_csv}")
    print(f"Output CSV: {output_csv}")
    print(f"Repair call log: {repair_call_log_csv}")
    print(f"No-API cleanup rows / affected cells: {len(no_paid_cleanup_plan_df)}")
    if len(no_paid_cleanup_plan_df):
        print("No-API cleanup reasons:")
        print(no_paid_cleanup_plan_df["reason"].value_counts().to_string())
    print(f"Repair plan rows / affected cells: {len(repair_plan_df)}")
    if len(repair_plan_df):
        print("Repair reasons:")
        print(repair_plan_df["reason"].value_counts().to_string())

    if max_api_calls == 0:
        print("confirmation was NO. No API calls were made, no cleanups were applied, and no files were written.")
        return {
            "df": df_repair,
            "repair_plan": repair_plan_df,
            "no_paid_cleanup_plan": no_paid_cleanup_plan_df,
            "repair_log": repair_log_df,
            "remaining_repair_plan": repair_plan_df,
            "remaining_no_paid_cleanup_plan": no_paid_cleanup_plan_df,
            "api_calls_this_run": 0,
            "no_paid_cleanups_applied": 0,
            "output_csv": output_csv,
            "repair_call_log_csv": repair_call_log_csv,
            "repair_plan_csv": repair_plan_csv,
        }

    no_paid_cleanups_applied = apply_no_paid_cleanups(
        df_repair,
        models=models,
        verbose=True,
        max_output_tokens=max_output_tokens,
    )
    if no_paid_cleanups_applied:
        print(f"No-API cleanups applied: {no_paid_cleanups_applied}")
        repair_plan_df = build_repair_plan(
            df_repair,
            models=models,
            repair_log_df=repair_log_df,
            image_index=image_index,
            max_output_tokens=max_output_tokens,
        )

    atomic_to_csv(repair_plan_df, repair_plan_csv)
    _write_repair_progress(
        df_repair,
        reference_columns,
        output_csv,
        repair_log_df,
        repair_call_log_csv,
        numbered=False,
        backup_dir=backup_dir,
    )

    api_calls_this_run = 0
    stop_due_to_limit = False

    for _, target in repair_plan_df.iterrows():
        if stop_due_to_limit:
            break

        case_id = str(target["Master_Case_ID"])
        model_name = str(target["model"])
        model = model_by_name[model_name]
        matches = df_repair.index[case_id_match_mask(df_repair, case_id)].tolist()
        if not matches:
            print(f"SKIP missing case row: case {case_id} | {model_name}")
            continue
        df_idx = matches[0]
        paths_for_case = image_index.get(case_id, [])
        if not paths_for_case:
            print(f"SKIP no image paths found: case {case_id} | {model_name}")
            continue

        while True:
            current_row = df_repair.loc[df_idx]
            attempts = get_repair_attempts_from_log(repair_log_df, case_id, model_name)
            info = classify_cell_for_audit(
                current_row,
                model_name,
                attempts=attempts,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model),
                require_readable_reasoning=model.get("require_readable_reasoning", False),
            )
            if not info.get("needs_api_repair"):
                print(f"SKIP already acceptable/exhausted: case {case_id} | {model_name} | {info.get('reason')}")
                break

            if f"Diagnosis_{model_name}" not in df_repair.columns:
                print(f"SKIP schema missing Diagnosis_{model_name}; repair would change schema.")
                break

            if max_api_calls is not None and api_calls_this_run >= max_api_calls:
                stop_due_to_limit = True
                break

            try:
                content_array = build_content_array(case_id, image_index, prompt=prompt)
            except Exception as exc:
                print(f"SKIP unable to build content: case {case_id} | {model_name} | {exc}")
                break

            repair_attempt_number = attempts + 1
            reason = info.get("reason", "")
            print(
                f"[repair API {api_calls_this_run + 1}] "
                f"case {case_id} | {model_name} | "
                f"reason={reason} | attempt {repair_attempt_number}/{info.get('max_attempts')}...",
                end="",
            )

            start_log = {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "Master_Case_ID": case_id,
                "model": model_name,
                "event": "REPAIR_STARTED",
                "reason": reason,
                "repair_attempt_number": repair_attempt_number,
                "status": "",
                "post_repair_status": "",
                "latency": "",
                "completion_tokens": "",
                "prompt_tokens": "",
                "error": "",
            }
            repair_log_df = _append_log_row(repair_log_df, start_log)
            _write_repair_progress(
                df_repair,
                reference_columns,
                output_csv,
                repair_log_df,
                repair_call_log_csv,
                numbered=False,
                backup_dir=backup_dir,
            )

            api_params_for_error = None
            grok_fallback_used_for_error = False
            finish_status = "OK"

            try:
                response, latency, api_params, grok_fallback_used = call_model(
                    model,
                    content_array,
                    client=client,
                    openai_client=openai_client,
                    anthropic_client=anthropic_client,
                    gemini_client=gemini_client, meta_client=meta_client,
                    max_output_tokens=max_output_tokens,
                    universal_temperature=universal_temperature,
                )
                api_params_for_error = api_params
                grok_fallback_used_for_error = grok_fallback_used
                result = extract_result(response, latency, api_params, grok_fallback_used, model)

                for key, value in result.items():
                    if key in df_repair.columns:
                        df_repair.at[df_idx, key] = value

                print(
                    f" OK ({result.get(f'Latency_{model_name}', '')}s | "
                    f"{result.get(f'Total_Tokens_Out_{model_name}', '')} out / "
                    f"{result.get(f'Prompt_Tokens_{model_name}', '')} in | "
                    f"diag={result.get(f'Diagnosis_{model_name}', '')} | "
                    f"likert={result.get(f'Likert_{model_name}', '')})"
                )

            except KeyboardInterrupt:
                interrupt_log = {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "Master_Case_ID": case_id,
                    "model": model_name,
                    "event": "REPAIR_INTERRUPTED",
                    "reason": reason,
                    "repair_attempt_number": repair_attempt_number,
                    "status": "UNKNOWN_IF_CHARGED",
                    "post_repair_status": "interrupted",
                    "latency": "",
                    "completion_tokens": "",
                    "prompt_tokens": "",
                    "error": "KeyboardInterrupt during repair API call",
                }
                repair_log_df = _append_log_row(repair_log_df, interrupt_log)
                _write_repair_progress(
                    df_repair,
                    reference_columns,
                    output_csv,
                    repair_log_df,
                    repair_call_log_csv,
                    numbered=True,
                    backup_dir=backup_dir,
                )
                print(" INTERRUPTED. Progress saved.")
                raise

            except Exception as exc:
                result = failed_result(
                    error=exc,
                    model=model,
                    api_params=api_params_for_error,
                    grok_fallback_used=grok_fallback_used_for_error,
                )
                for key, value in result.items():
                    if key in df_repair.columns:
                        df_repair.at[df_idx, key] = value
                finish_status = "FAILED"
                print(f" FAILED: {str(exc)[:200]}")

            attempts_after = get_repair_attempts_from_log(repair_log_df, case_id, model_name)
            post_info = classify_cell_for_audit(
                df_repair.loc[df_idx],
                model_name,
                attempts=attempts_after,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model),
                require_readable_reasoning=model.get("require_readable_reasoning", False),
            )
            if apply_no_paid_cleanup_to_cell(df_repair, df_idx, model_name, post_info):
                no_paid_cleanups_applied += 1
                post_info = classify_cell_for_audit(
                    df_repair.loc[df_idx],
                    model_name,
                    attempts=attempts_after,
                    max_output_tokens=max_output_tokens,
                    require_token_usage=requires_positive_token_usage(model),
                    require_readable_reasoning=model.get("require_readable_reasoning", False),
                )
            post_repair_status = post_info.get("reason", "")

            finish_log = {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "Master_Case_ID": case_id,
                "model": model_name,
                "event": "REPAIR_FINISHED",
                "reason": reason,
                "repair_attempt_number": repair_attempt_number,
                "status": finish_status,
                "post_repair_status": post_repair_status,
                "latency": result.get(f"Latency_{model_name}", "") if isinstance(result, dict) else "",
                "completion_tokens": result.get(f"Total_Tokens_Out_{model_name}", "") if isinstance(result, dict) else "",
                "prompt_tokens": result.get(f"Prompt_Tokens_{model_name}", "") if isinstance(result, dict) else "",
                "error": "" if finish_status == "OK" else safe_str(result.get(f"Raw_Response_{model_name}", ""))[:1000],
            }
            repair_log_df = _append_log_row(repair_log_df, finish_log)
            api_calls_this_run += 1

            make_numbered = (
                repair_backup_interval > 0
                and api_calls_this_run % repair_backup_interval == 0
            )
            _write_repair_progress(
                df_repair,
                reference_columns,
                output_csv,
                repair_log_df,
                repair_call_log_csv,
                numbered=make_numbered,
                backup_dir=backup_dir,
            )

            if not post_info.get("needs_api_repair"):
                break

    final_backup = _write_repair_progress(
        df_repair,
        reference_columns,
        output_csv,
        repair_log_df,
        repair_call_log_csv,
        numbered=True,
        backup_dir=backup_dir,
    )
    remaining_repair_plan = build_repair_plan(
        df_repair,
        models=models,
        repair_log_df=repair_log_df,
        image_index=image_index,
        max_output_tokens=max_output_tokens,
    )
    remaining_no_paid_cleanup_plan = build_no_paid_cleanup_plan(
        df_repair,
        models=models,
        max_output_tokens=max_output_tokens,
    )

    print("")
    print("Targeted repair chunk complete.")
    print(f"Output CSV: {output_csv}")
    print(f"Repair call log: {repair_call_log_csv}")
    print(f"Final numbered backup: {final_backup}")
    print(f"No-API cleanups applied: {no_paid_cleanups_applied}")
    print(f"Remaining no-API cleanup targets: {len(remaining_no_paid_cleanup_plan)}")
    print(f"Remaining repair targets: {len(remaining_repair_plan)}")
    assert_schema_stable(df_repair, reference_columns, context="final repair")

    return {
        "df": df_repair,
        "repair_plan": repair_plan_df,
        "no_paid_cleanup_plan": no_paid_cleanup_plan_df,
        "repair_log": repair_log_df,
        "remaining_repair_plan": remaining_repair_plan,
        "remaining_no_paid_cleanup_plan": remaining_no_paid_cleanup_plan,
        "api_calls_this_run": api_calls_this_run,
        "no_paid_cleanups_applied": no_paid_cleanups_applied,
        "output_csv": output_csv,
        "repair_call_log_csv": repair_call_log_csv,
        "repair_plan_csv": repair_plan_csv,
    }


def _sort_benchmark_df(df):
    if not len(df) or "Master_Case_ID" not in df.columns:
        return df
    return df.sort_values(
        by="Master_Case_ID",
        key=lambda s: s.map(numeric_case_sort_key),
    ).reset_index(drop=True)


def _load_or_initialize_benchmark_output(output_csv, resume=True):
    if resume and os.path.exists(output_csv):
        df = pd.read_csv(output_csv, dtype={"Master_Case_ID": str}).astype("object")
        if "Master_Case_ID" not in df.columns:
            raise ValueError(f"Existing output CSV lacks Master_Case_ID: {output_csv}")
        print(f"Resuming existing benchmark output: {output_csv} | rows={len(df)}")
        return _sort_benchmark_df(df)

    return pd.DataFrame(columns=["Master_Case_ID", "Associated_Images", "Image_SHA256"]).astype("object")


def _get_or_create_case_row(df, case_id):
    case_id = normalize_case_id(case_id)
    if "Master_Case_ID" not in df.columns:
        df["Master_Case_ID"] = ""

    matches = df.index[case_id_match_mask(df, case_id)].tolist()
    if matches:
        return df, matches[0]

    df = pd.concat(
        [df, pd.DataFrame([{"Master_Case_ID": str(case_id)}])],
        ignore_index=True,
        sort=False,
    ).astype("object")
    return df, df.index[-1]


def run_benchmark(
    client,
    image_folder,
    output_csv,
    test_limit=None,
    models=None,
    prompt=PROMPT,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    universal_temperature=UNIVERSAL_TEMPERATURE,
    openai_client=None,
    anthropic_client=None,
    gemini_client=None,
    meta_client=None,
    resume=True,
    backup_dir=None,
    concurrency=None,
    max_job_attempts=3,
    migration=None,
    resume_blocked=False,
    repair_once=False,
    repair_round=1,
    retry_authorization=None,
    allow_partial_result=False,
):
    """Run the RadLE benchmark, resuming existing clean cells when possible."""
    if concurrency is not None:
        if not resume:
            raise ValueError("Concurrent collection requires resume=True")
        import sys
        from radle_concurrent_collection import collect
        return collect(sys.modules[__name__], client=client, image_folder=image_folder,
            output_csv=output_csv, models=models or MODELS, test_limit=test_limit,
            prompt=prompt, max_output_tokens=max_output_tokens,
            universal_temperature=universal_temperature, backup_dir=backup_dir,
            concurrency=concurrency, max_attempts=max_job_attempts, migration=migration, resume_blocked=resume_blocked, repair_once=repair_once, repair_round=repair_round, allow_partial_result=allow_partial_result, retry_authorization=retry_authorization)
    models = models or MODELS
    image_index = build_image_index(image_folder)
    items = sorted(image_index.items(), key=lambda x: numeric_case_sort_key(x[0]))

    if test_limit:
        print(f"TEST MODE: Running on first {test_limit} cases only.")
        items = items[:test_limit]

    df = _load_or_initialize_benchmark_output(output_csv, resume=resume)
    api_calls_this_run = 0
    print(f"Processing {len(items)} unique cases across {len(models)} models...\n")

    for idx, (case_id, paths) in enumerate(items, 1):
        print(f"[{idx}/{len(items)}] Case ID: {case_id} ({len(paths)} images)")

        df, df_idx = _get_or_create_case_row(df, case_id)
        base_row = rebuild_base_row(case_id, paths)
        for key, value in base_row.items():
            if key == "Master_Case_ID" and safe_str(df.at[df_idx, key]).strip():
                continue
            df.at[df_idx, key] = value

        content_array = None

        for model in models:
            model_name = model["name"]
            row = df.loc[df_idx]
            info = classify_cell_for_audit(
                row,
                model_name,
                attempts=0,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model),
                require_readable_reasoning=model.get("require_readable_reasoning", False),
            )

            if info.get("bucket") == "no_paid_cleanup":
                if apply_no_paid_cleanup_to_cell(df, df_idx, model_name, info):
                    print(f"  -> {model_name}... CLEANUP ({info.get('reason')})")
                    continue
                print(f"  -> {model_name}... CLEANUP_UNAVAILABLE; rerunning")
            elif not info.get("needs_api_repair"):
                print(f"  -> {model_name}... SKIP ({info.get('reason')})")
                continue

            max_semantic_attempts = max(
                MAX_REPAIR_ATTEMPTS_API_ERROR,
                MAX_REPAIR_ATTEMPTS_MALFORMED,
            )
            for semantic_attempt in range(max_semantic_attempts + 1):
                print(f"  -> {model_name}...", end="")
                api_params_for_error = None
                grok_fallback_used_for_error = False
                try:
                    if content_array is None:
                        content_array = build_content_array(case_id, image_index, prompt=prompt)

                    response, latency, api_params, grok_fallback_used = call_model(
                        model,
                        content_array,
                        client=client,
                        openai_client=openai_client,
                        anthropic_client=anthropic_client,
                        gemini_client=gemini_client, meta_client=meta_client,
                        max_output_tokens=max_output_tokens,
                        universal_temperature=universal_temperature,
                    )
                    api_params_for_error = api_params
                    grok_fallback_used_for_error = grok_fallback_used
                    result = extract_result(response, latency, api_params, grok_fallback_used, model)

                    df = _assign_row_values(df, df_idx, result)

                    completion_tokens = result.get(f"Total_Tokens_Out_{model_name}", 0)
                    prompt_tokens = result.get(f"Prompt_Tokens_{model_name}", 0)
                    latency = result.get(f"Latency_{model_name}", 0)
                    tps = round(completion_tokens / latency, 1) if latency > 0 else 0
                    post_info = classify_cell_for_audit(
                        df.loc[df_idx],
                        model_name,
                        attempts=semantic_attempt,
                        max_output_tokens=max_output_tokens,
                        require_token_usage=requires_positive_token_usage(model),
                        require_readable_reasoning=model.get("require_readable_reasoning", False),
                    )
                    if post_info.get("needs_api_repair"):
                        print(
                            f" RETRY ({latency}s | {completion_tokens} out / "
                            f"{prompt_tokens} in | {tps} tok/sec | {post_info.get('reason')})"
                        )
                        continue

                    if post_info.get("bucket") != "accepted":
                        outcome = "FLAGGED" if post_info.get("reason") == "missing_readable_reasoning" else "TERMINAL"
                        print(
                            f" {outcome} ({latency}s | {completion_tokens} out / "
                            f"{prompt_tokens} in | {tps} tok/sec | {post_info.get('reason')})"
                        )
                        break

                    print(
                        f" OK ({latency}s | {completion_tokens} out / "
                        f"{prompt_tokens} in | {tps} tok/sec)"
                    )
                    break

                except Exception as exc:
                    result = failed_result(
                        error=exc,
                        model=model,
                        api_params=api_params_for_error,
                        grok_fallback_used=grok_fallback_used_for_error,
                    )
                    df = _assign_row_values(df, df_idx, result)
                    post_info = classify_cell_for_audit(
                        df.loc[df_idx],
                        model_name,
                        attempts=semantic_attempt,
                        max_output_tokens=max_output_tokens,
                        require_token_usage=requires_positive_token_usage(model),
                        require_readable_reasoning=model.get("require_readable_reasoning", False),
                    )
                    if post_info.get("needs_api_repair"):
                        print(f" Failed! API Response: {str(exc)} | retrying")
                        continue
                    print(f" Failed! API Response: {str(exc)}")
                    break

                finally:
                    api_calls_this_run += 1

        df = _sort_benchmark_df(df)

        if idx % CHECKPOINT_CASE_INTERVAL == 0:
            numbered_path = save_benchmark_progress(
                df,
                output_csv,
                numbered=True,
                backup_dir=backup_dir,
            )
            print(f"  Checkpoint saved after {idx} cases: {numbered_path}")

    df = _sort_benchmark_df(df)
    final_backup = save_benchmark_progress(
        df,
        output_csv,
        numbered=True,
        backup_dir=backup_dir,
    )
    print(f"\nComplete! Data saved to {output_csv}")
    print(f"Final numbered backup: {final_backup}")
    print(f"API calls made this run: {api_calls_this_run}")
    return df


def file_sha256(path):
    """Return SHA256 for a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def promote_final_results(
    source_csv,
    final_csv,
    manifest_json=None,
    run_id=None,
    source_label=None,
    metadata=None,
):
    """Copy the chosen raw/repaired CSV to the private final file and write a manifest."""
    if not os.path.exists(source_csv):
        raise FileNotFoundError(f"Final source CSV not found: {source_csv}")

    final_dir = os.path.dirname(final_csv)
    if final_dir:
        os.makedirs(final_dir, exist_ok=True)
    shutil.copy2(source_csv, final_csv)

    df = pd.read_csv(final_csv, dtype={"Master_Case_ID": str})
    manifest = {
        "run_id": run_id or "",
        "source_label": source_label or "",
        "source_csv": str(source_csv),
        "final_csv": str(final_csv),
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "rows": int(len(df)),
        "columns": int(len(df.columns)),
        "case_count": int(df["Master_Case_ID"].nunique()) if "Master_Case_ID" in df.columns else None,
        "sha256": file_sha256(final_csv),
    }
    if metadata:
        manifest.update(metadata)

    if manifest_json:
        manifest_dir = os.path.dirname(manifest_json)
        if manifest_dir:
            os.makedirs(manifest_dir, exist_ok=True)
        with open(manifest_json, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)

    return manifest


def _case_uid_map(case_ids, prefix="case_"):
    unique_case_ids = sorted(
        {normalize_case_id(case_id) for case_id in case_ids},
        key=numeric_case_sort_key,
    )
    width = max(3, len(str(len(unique_case_ids))))
    return {
        case_id: f"{prefix}{idx:0{width}d}"
        for idx, case_id in enumerate(unique_case_ids, 1)
    }


def _first_present_value(row, columns):
    for col in columns:
        if col in row.index:
            value = row.get(col)
            try:
                if pd.isna(value):
                    continue
            except Exception:
                pass
            if safe_str(value).strip() != "":
                return value
    return ""


def public_error_class_from_reason(reason):
    """Return a coarse public error class without exposing provider error text."""
    text = safe_str(reason).lower()
    if text == "" or text.startswith("accepted"):
        return ""
    if "provider_content_block" in text or "content_block" in text:
        return "PROVIDER_CONTENT_BLOCK"
    if "no endpoints found" in text or "404" in text or "model unavailable" in text:
        return "MODEL_UNAVAILABLE"
    if "400" in text or "bad request" in text:
        return "BAD_REQUEST"
    if "quota" in text or "balance" in text or "insufficient" in text:
        return "QUOTA_OR_BALANCE"
    if "api_error" in text or "error code" in text or "http" in text:
        return "API_ERROR"
    if "parse_failed" in text or "json_missing_key" in text or "malformed" in text:
        return "MALFORMED_JSON"
    if "invalid_or_missing_likert" in text or "bad_likert" in text:
        return "INVALID_LIKERT"
    if "missing" in text or "empty" in text:
        return "MISSING_OUTPUT"
    if "exhausted" in text or "terminal" in text:
        return "REPAIR_EXHAUSTED"
    return "OTHER_ERROR"


def build_public_case_model_table(
    results_csv,
    models=None,
    run_id=None,
    case_prefix="case_",
    case_uid_map=None,
    max_output_tokens=MAX_OUTPUT_TOKENS,
):
    """Build a public case-model table without diagnoses, raw responses, or image names."""
    if not os.path.exists(results_csv):
        raise FileNotFoundError(f"Results CSV not found: {results_csv}")

    df = pd.read_csv(results_csv, dtype={"Master_Case_ID": str})
    if "Master_Case_ID" not in df.columns:
        raise ValueError("Results CSV must contain Master_Case_ID.")

    model_by_name = {m["name"]: m for m in (models or MODELS)}
    model_names = list(model_by_name)
    uid_map = case_uid_map or _case_uid_map(df["Master_Case_ID"], prefix=case_prefix)
    uid_map = {normalize_case_id(k): v for k, v in uid_map.items()}
    records = []

    for _, row in df.iterrows():
        case_id = normalize_case_id(row["Master_Case_ID"])
        for model_name in model_names:
            info = classify_cell_for_audit(
                row,
                model_name,
                attempts=0,
                max_output_tokens=max_output_tokens,
                require_token_usage=requires_positive_token_usage(model_by_name[model_name]),
            )
            reason = info.get("reason", "")
            diagnosis = safe_str(row.get(f"Diagnosis_{model_name}", ""))
            likert = row.get(f"Likert_{model_name}", "")
            response_valid = info.get("bucket") == "accepted"
            abstained = is_exact_valid_i_dont_know(diagnosis) or is_abstention_variant(diagnosis)

            records.append({
                "run_id": run_id or "",
                "case_uid": uid_map.get(case_id, ""),
                "model": model_name,
                "provider": safe_str(row.get(f"Provider_{model_name}", "")),
                "response_valid": bool(response_valid),
                "abstained": bool(abstained),
                "likert_score": normalize_likert_for_output(likert) if is_valid_likert_value(likert) else "",
                "prompt_tokens": get_token_value(row, model_name, "Prompt_Tokens"),
                "completion_tokens": get_token_value(row, model_name, "Total_Tokens_Out"),
                "reasoning_tokens": get_token_value(row, model_name, "Reasoning_Tokens"),
                "latency_seconds": get_token_value(row, model_name, "Latency"),
                "score_binary": _first_present_value(row, [
                    f"Score_Binary_{model_name}",
                    f"Binary_Score_{model_name}",
                    f"Correct_{model_name}",
                    f"Accuracy_{model_name}",
                ]),
                "score_likert": _first_present_value(row, [
                    f"Score_Likert_{model_name}",
                    f"Human_Score_{model_name}",
                    f"Scoring_Likert_{model_name}",
                ]),
                "error_class": public_error_class_from_reason(reason),
            })

    return pd.DataFrame(records)


def build_public_model_summary(public_case_model_df):
    """Summarize sanitized public case-model rows by model/provider."""
    if public_case_model_df.empty:
        return pd.DataFrame()

    df = public_case_model_df.copy()
    for col in [
        "likert_score",
        "prompt_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "latency_seconds",
        "score_binary",
        "score_likert",
    ]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    summary = df.groupby(["run_id", "model", "provider"], dropna=False).agg(
        n_cases=("case_uid", "nunique"),
        valid_response_rate=("response_valid", "mean"),
        abstention_rate=("abstained", "mean"),
        mean_likert_score=("likert_score", "mean"),
        mean_latency_seconds=("latency_seconds", "mean"),
        mean_prompt_tokens=("prompt_tokens", "mean"),
        mean_completion_tokens=("completion_tokens", "mean"),
        mean_reasoning_tokens=("reasoning_tokens", "mean"),
        mean_score_binary=("score_binary", "mean"),
        mean_score_likert=("score_likert", "mean"),
    ).reset_index()

    return summary


def build_public_sanitized_call_log(
    call_log_csv,
    run_id=None,
    case_prefix="case_",
    case_uid_map=None,
):
    """Build a public call log without raw provider errors or image identifiers."""
    if not call_log_csv or not os.path.exists(call_log_csv):
        return pd.DataFrame()

    call_log_df = _load_call_log(call_log_csv)
    if call_log_df.empty:
        return pd.DataFrame()

    if case_uid_map:
        uid_map = {normalize_case_id(k): v for k, v in case_uid_map.items()}
    elif "Master_Case_ID" in call_log_df.columns:
        uid_map = _case_uid_map(call_log_df["Master_Case_ID"], prefix=case_prefix)
    else:
        uid_map = {}

    records = []
    for _, row in call_log_df.iterrows():
        case_id = normalize_case_id(row.get("Master_Case_ID", ""))
        error_text = safe_str(row.get("error", ""))
        reason = safe_str(row.get("reason", ""))
        records.append({
            "run_id": run_id or "",
            "case_uid": uid_map.get(case_id, ""),
            "model": safe_str(row.get("model", "")),
            "event": safe_str(row.get("event", "")),
            "status": safe_str(row.get("status", "")),
            "repair_reason_class": public_error_class_from_reason(reason),
            "post_repair_status": safe_str(row.get("post_repair_status", "")),
            "error_class": public_error_class_from_reason(error_text or reason),
            "repair_attempt_number": safe_str(row.get("repair_attempt_number", "")),
            "latency_seconds": safe_str(row.get("latency", "")),
            "prompt_tokens": safe_str(row.get("prompt_tokens", "")),
            "completion_tokens": safe_str(row.get("completion_tokens", "")),
            "timestamp_utc": safe_str(row.get("timestamp_utc", "")),
        })

    return pd.DataFrame(records)


def export_public_release_tables(
    results_csv,
    output_dir,
    models=None,
    call_log_csv=None,
    run_id=None,
    case_prefix="case_",
    max_output_tokens=MAX_OUTPUT_TOKENS,
):
    """Write sanitized public release tables without answers or raw model text."""
    os.makedirs(output_dir, exist_ok=True)
    source_df = pd.read_csv(results_csv, dtype={"Master_Case_ID": str})
    if "Master_Case_ID" not in source_df.columns:
        raise ValueError("Results CSV must contain Master_Case_ID.")
    case_uid_map = _case_uid_map(source_df["Master_Case_ID"], prefix=case_prefix)

    case_model_df = build_public_case_model_table(
        results_csv,
        models=models,
        run_id=run_id,
        case_prefix=case_prefix,
        case_uid_map=case_uid_map,
        max_output_tokens=max_output_tokens,
    )
    summary_df = build_public_model_summary(case_model_df)
    call_log_df = build_public_sanitized_call_log(
        call_log_csv,
        run_id=run_id,
        case_prefix=case_prefix,
        case_uid_map=case_uid_map,
    )

    case_model_csv = os.path.join(output_dir, "RadLE_v2_public_model_results.csv")
    summary_csv = os.path.join(output_dir, "RadLE_v2_public_model_summary.csv")
    call_log_public_csv = os.path.join(output_dir, "RadLE_v2_public_sanitized_call_log.csv")
    manifest_json = os.path.join(output_dir, "RadLE_v2_public_manifest.json")

    atomic_to_csv(case_model_df, case_model_csv)
    atomic_to_csv(summary_df, summary_csv)
    if not call_log_df.empty:
        atomic_to_csv(call_log_df, call_log_public_csv)

    manifest = {
        "run_id": run_id or "",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "source_results_file": os.path.basename(results_csv),
        "source_call_log_file": os.path.basename(call_log_csv) if call_log_csv else "",
        "public_files": {
            "case_model": os.path.basename(case_model_csv),
            "model_summary": os.path.basename(summary_csv),
            "sanitized_call_log": os.path.basename(call_log_public_csv) if not call_log_df.empty else "",
        },
        "privacy_notes": [
            "No diagnosis columns are exported.",
            "No raw responses or reasoning text are exported.",
            "No image filenames or image hashes are exported.",
            "Case identifiers are replaced with sequential public case_uid values.",
            "Provider error and repair reason text are reduced to coarse class values.",
        ],
    }
    with open(manifest_json, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)

    return {
        "case_model_csv": case_model_csv,
        "summary_csv": summary_csv,
        "sanitized_call_log_csv": call_log_public_csv if not call_log_df.empty else "",
        "manifest_json": manifest_json,
    }


def create_scorer_view(raw_csv, scorer_csv=None):
    """Create the human-friendly scorer CSV and transposed display dataframe."""
    scorer_csv = scorer_csv or raw_csv.replace(".csv", "_SCORER_VIEW.csv")

    if not os.path.exists(raw_csv):
        raise FileNotFoundError(f"Raw CSV not found: {raw_csv}")

    df = pd.read_csv(raw_csv)
    cols = df.columns.tolist()
    id_cols = ["Master_Case_ID", "Associated_Images"]
    diag_cols = [c for c in cols if "Diagnosis_" in c]
    likert_cols = [c for c in cols if "Likert_" in c]

    df_scorer = df[id_cols + diag_cols + likert_cols]
    df_scorer.to_csv(scorer_csv, index=False)

    display_df = df_scorer.set_index("Master_Case_ID").T
    return df_scorer, display_df, scorer_csv


def model_required_result_columns(model_name):
    """Return columns required before a model result CSV can be resumed or promoted."""
    return [
        f"Diagnosis_{model_name}",
        f"Likert_{model_name}",
        f"Prompt_Tokens_{model_name}",
        f"Total_Tokens_Out_{model_name}",
        f"Provider_{model_name}",
        f"Timestamp_UTC_{model_name}",
        f"Reasoning_Raw_{model_name}",
        f"Actual_Request_Extra_{model_name}",
        f"OpenRouter_Response_Model_{model_name}",
        f"Raw_Response_{model_name}",
    ]


def choose_repair_input_csv(raw_csv, repair_csv, models=None, verbose=True):
    """Use a repair CSV only when its schema and raw-source lineage are current."""
    raw_csv = str(raw_csv)
    repair_csv = str(repair_csv)
    if not os.path.exists(repair_csv):
        return raw_csv

    lineage_path = repair_csv + ".lineage.json"
    try:
        with open(lineage_path, "r", encoding="utf-8") as handle:
            lineage = json.load(handle)
        expected_models = model_names_from_models(models)
        raw_digest = file_sha256(raw_csv)
        if (
            lineage.get("raw_csv_sha256") != raw_digest
            or lineage.get("models") != expected_models
        ):
            raise ValueError("raw source or active model set changed")
    except Exception as exc:
        if verbose:
            print(
                "Ignoring unproven or stale existing repair CSV; "
                f"reseeding repair from raw results. ({exc})"
            )
        return raw_csv

    try:
        columns = set(pd.read_csv(repair_csv, nrows=0).columns)
    except Exception as exc:
        if verbose:
            print(f"Ignoring unreadable existing repair CSV; reseeding repair from raw results. ({exc})")
        return raw_csv

    missing = []
    for model_name in model_names_from_models(models):
        missing.extend(
            column
            for column in model_required_result_columns(model_name)
            if column not in columns
        )
    if missing:
        if verbose:
            preview = ", ".join(missing[:5])
            suffix = "..." if len(missing) > 5 else ""
            print(
                "Ignoring invalid existing repair CSV; reseeding repair from raw results. "
                f"Missing columns: {preview}{suffix}"
            )
        return raw_csv

    try:
        raw_ids = pd.read_csv(raw_csv, usecols=["Master_Case_ID"], dtype=str)["Master_Case_ID"].map(normalize_case_id).tolist()
        repair_ids = pd.read_csv(repair_csv, usecols=["Master_Case_ID"], dtype=str)["Master_Case_ID"].map(normalize_case_id).tolist()
        if raw_ids != repair_ids:
            raise ValueError("case IDs or row order do not match the current raw results")
    except Exception as exc:
        if verbose:
            print(
                "Ignoring mismatched existing repair CSV; "
                f"reseeding repair from raw results. ({exc})"
            )
        return raw_csv
    return repair_csv


def write_repair_lineage(raw_csv, repair_csv, models=None):
    """Record which immutable raw results and model set a repair file belongs to."""
    lineage_path = str(repair_csv) + ".lineage.json"
    payload = {
        "raw_csv": os.path.abspath(str(raw_csv)),
        "raw_csv_sha256": file_sha256(raw_csv),
        "models": model_names_from_models(models),
        "written_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    pathlib.Path(lineage_path).parent.mkdir(parents=True, exist_ok=True)
    temp_path = lineage_path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp_path, lineage_path)
    return lineage_path


def audit_repair_target_count(audit_result):
    repair_targets = audit_result.get("repair_targets")
    return int(len(repair_targets)) if repair_targets is not None else 0


def audit_accepted_count(audit_result):
    bucket_summary = audit_result.get("bucket_summary")
    if bucket_summary is None or not len(bucket_summary):
        return 0
    matches = bucket_summary[bucket_summary["bucket"].astype(str) == "accepted"]
    return int(matches.iloc[0]["cells"]) if len(matches) else 0


def assert_clean_benchmark_audit(audit_result, expected_cases, label, allow_missing_reasoning=False):
    """Fail unless all audited case-model cells are accepted and no side buckets remain."""
    accepted = audit_accepted_count(audit_result)
    remaining = audit_repair_target_count(audit_result)
    flags = audit_result.get("analysis_flags")
    allowed_flags = 0
    if allow_missing_reasoning and flags is not None and len(flags):
        allowed_flags = int(flags["reason"].eq("missing_readable_reasoning").sum())
    if accepted + allowed_flags != expected_cases or remaining != 0:
        raise RuntimeError(
            f"{label} audit not clean: accepted={accepted}/{expected_cases}, "
            f"remaining_repair_targets={remaining}."
        )

    for key, description in (
        ("no_paid_cleanup", "no-API cleanup targets"),
        ("analysis_flags", "analysis flags"),
        ("provider_content_blocks", "provider content blocks"),
    ):
        table = audit_result.get(key)
        if key == "analysis_flags" and allow_missing_reasoning and table is not None:
            table = table[table["reason"] != "missing_readable_reasoning"]
        if table is not None and len(table):
            raise RuntimeError(f"{label} audit still has {len(table)} {description}.")


def _expected_request_extra(model):
    expected = dict(model.get("extra") or {})
    if model.get("api_surface") == "responses":
        expected["stream"] = bool(model.get("stream", False))
        expected["max_output_tokens"] = model.get("max_output_tokens", MAX_OUTPUT_TOKENS)
    provider_routing = model.get("provider_routing")
    if provider_routing is not None:
        expected["provider"] = provider_routing
    return expected


def _expected_reasoning_min(model_name, expected_cases, expected_reasoning_rows):
    if expected_reasoning_rows is None:
        return 1
    value = (
        expected_reasoning_rows.get(model_name, 1)
        if isinstance(expected_reasoning_rows, dict)
        else expected_reasoning_rows
    )
    if isinstance(value, str):
        value_lower = value.strip().lower()
        if value_lower == "all":
            return expected_cases
        if value_lower in {"any", "one"}:
            return 1
    return int(value)


def _recorded_stepdown_extra(model, expected_extra, actual_extra, row):
    """Accept only a recorded, bounded effort reduction; preserve every other request field."""
    if not isinstance(actual_extra, dict) or not isinstance(expected_extra, dict):
        return False
    initial = (expected_extra.get('reasoning') or {}).get('effort')
    selected = (actual_extra.get('reasoning') or {}).get('effort')
    levels = model.get('supported_reasoning_efforts', [])
    if not isinstance(levels, list) or initial not in levels or selected not in levels:
        return False
    if levels.index(selected) <= levels.index(initial):
        return False
    adjusted = copy.deepcopy(expected_extra)
    adjusted['reasoning']['effort'] = selected
    if actual_extra != adjusted:
        return False
    name = model['name']
    try:
        decision = json.loads(str(row.get('Reasoning_Retry_Metadata_' + name, '')))
    except (TypeError, ValueError):
        return False
    hits = decision.get('ceiling_hits_before')
    previous = decision.get('previous_effort')
    if (decision.get('policy') != 'ceiling_stepdown_v1' or type(hits) is not int or hits < 2
            or decision.get('selected_effort') != selected
            or str(row.get('Reasoning_Effort_Requested_' + name, '')) != selected
            or previous not in levels):
        return False
    if hits < 1 + levels.index(selected) - levels.index(initial):
        return False
    if decision.get('changed') is True:
        return levels.index(selected) == levels.index(previous) + 1
    return decision.get('changed') is False and previous == selected


def assert_openrouter_run_gate(
    df,
    models,
    expected_cases,
    expected_returned_model_ids,
    expected_providers,
    expected_reasoning_rows=None,
    label="run",
):
    """Validate provider/model/request/token/reasoning invariants before finalization."""
    if len(df) != expected_cases:
        raise RuntimeError(f"{label}: expected {expected_cases} rows, found {len(df)}.")

    receipts = []
    for model in models:
        name = model["name"]
        missing = [column for column in model_required_result_columns(name) if column not in df.columns]
        if missing:
            raise RuntimeError(f"{label}: missing {name} result columns: {missing}")

        provider_col = f"Provider_{name}"
        returned_col = f"OpenRouter_Response_Model_{name}"
        extra_col = f"Actual_Request_Extra_{name}"
        diagnosis_col = f"Diagnosis_{name}"
        likert_col = f"Likert_{name}"
        reasoning_col = f"Reasoning_Raw_{name}"
        prompt_col = f"Prompt_Tokens_{name}"
        completion_col = f"Total_Tokens_Out_{name}"

        providers = df[provider_col].astype("string").fillna("").str.strip()
        expected_provider = expected_providers.get(name)
        if expected_provider and not providers.eq(expected_provider).all():
            raise RuntimeError(
                f"{label}: wrong OpenRouter provider for {name}: expected "
                f"{expected_provider}, found {sorted(providers.unique())}."
            )

        returned = df[returned_col].astype("string").fillna("").str.strip()
        allowed_returned = set(expected_returned_model_ids.get(name, set()))
        if allowed_returned and (returned.eq("").any() or not set(returned).issubset(allowed_returned)):
            raise RuntimeError(f"{label}: wrong returned model for {name}: {sorted(returned.unique())}")

        expected_extra = _expected_request_extra(model)
        for row_number, (_, row) in enumerate(df.iterrows(), start=1):
            value = row[extra_col]
            try:
                actual_extra = json.loads(str(value))
            except Exception as exc:
                raise RuntimeError(f"{label}: bad request-extra JSON for {name} row {row_number}: {exc}")
            if actual_extra != expected_extra and not _recorded_stepdown_extra(model, expected_extra, actual_extra, row):
                raise RuntimeError(f"{label}: wrong request extras for {name} row {row_number}: {actual_extra}")

        diagnoses = df[diagnosis_col].astype("string").fillna("").str.strip()
        likerts = df[likert_col].astype("string").fillna("").str.strip()
        bad_diagnosis = diagnoses.isin(["", "API_ERROR", "ERROR", "NULL_ERROR", "PARSE_FAILED", "JSON_MISSING_KEY"])
        bad_likert = likerts.isin(["ERROR", "PARSE_FAILED", "JSON_MISSING_KEY"])
        if bad_diagnosis.any() or bad_likert.any():
            raise RuntimeError(
                f"{label}: {name} has {int((bad_diagnosis | bad_likert).sum())} "
                "technical/unparsed rows."
            )

        prompt_tokens = pd.to_numeric(df[prompt_col], errors="coerce").fillna(0)
        completion_tokens = pd.to_numeric(df[completion_col], errors="coerce").fillna(0)
        if requires_positive_token_usage(model):
            zero_usage = prompt_tokens.le(0) | completion_tokens.le(0)
            if zero_usage.any():
                bad_case_ids = df.loc[zero_usage, "Master_Case_ID"].astype(str).tolist()
                raise RuntimeError(f"{label}: {name} has zero-token rows: {bad_case_ids}")

        reasoning = df[reasoning_col].astype("string").fillna("").str.strip()
        reasoning_rows = int(reasoning.ne("").sum())
        min_reasoning_rows = _expected_reasoning_min(name, expected_cases, expected_reasoning_rows)
        if reasoning_rows < min_reasoning_rows:
            raise RuntimeError(
                f"{label}: {name} has {reasoning_rows} readable reasoning rows; "
                f"expected at least {min_reasoning_rows}."
            )

        receipts.append({
            "label": label,
            "model": name,
            "returned_models": ", ".join(sorted(set(returned))),
            "provider": expected_provider or ", ".join(sorted(set(providers))),
            "cases": expected_cases,
            "reasoning_rows": reasoning_rows,
            "missing_reasoning_rows": expected_cases - reasoning_rows,
            "reasoning_characters": int(reasoning[reasoning.ne("")].str.len().sum()),
            "prompt_tokens_min": int(prompt_tokens.min()),
            "completion_tokens_min": int(completion_tokens.min()),
        })

    return pd.DataFrame(receipts)


def run_repair_cascade_until_clean(
    client,
    image_folder,
    raw_csv,
    repair_csv,
    repair_call_log_csv,
    repair_plan_csv,
    models,
    backup_dir=None,
    openai_client=None,
    anthropic_client=None,
    gemini_client=None,
    meta_client=None,
    max_passes=2,
    expected_case_ids=None,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    universal_temperature=UNIVERSAL_TEMPERATURE,
):
    """Audit and repair a result CSV until no repair targets remain."""
    current_csv = choose_repair_input_csv(raw_csv, repair_csv, models=models, verbose=True)
    repair_results = None

    for repair_pass in range(1, max_passes + 1):
        audit_result = audit_benchmark_output(
            raw_csv=current_csv,
            models=models,
            call_log_csv=repair_call_log_csv,
            expected_case_ids=expected_case_ids,
            max_output_tokens=max_output_tokens,
        )
        remaining = audit_repair_target_count(audit_result)
        if remaining == 0:
            return {
                "source_csv": current_csv,
                "source_label": "repaired" if os.path.abspath(current_csv) == os.path.abspath(str(repair_csv)) else "raw",
                "audit": audit_result,
                "repair_results": repair_results,
                "repair_passes": repair_pass - 1,
            }

        print(f"{remaining} repair targets remain before repair pass {repair_pass}.")
        write_repair_lineage(raw_csv, repair_csv, models=models)
        repair_results = run_targeted_repair(
            client=client,
            openai_client=openai_client,
            anthropic_client=anthropic_client,
            gemini_client=gemini_client, meta_client=meta_client,
            image_folder=image_folder,
            input_csv=current_csv,
            output_csv=repair_csv,
            repair_call_log_csv=repair_call_log_csv,
            repair_plan_csv=repair_plan_csv,
            confirmation="YES_REPAIR_ALL",
            models=models,
            backup_dir=backup_dir,
            max_output_tokens=max_output_tokens,
            universal_temperature=universal_temperature,
        )
        current_csv = str(repair_csv)
        if len(repair_results["remaining_repair_plan"]) == 0:
            audit_result = audit_benchmark_output(
                raw_csv=current_csv,
                models=models,
                call_log_csv=repair_call_log_csv,
                expected_case_ids=expected_case_ids,
                max_output_tokens=max_output_tokens,
            )
            return {
                "source_csv": current_csv,
                "source_label": "repaired",
                "audit": audit_result,
                "repair_results": repair_results,
                "repair_passes": repair_pass,
            }

    final_audit = audit_benchmark_output(
        raw_csv=current_csv,
        models=models,
        call_log_csv=repair_call_log_csv,
        expected_case_ids=expected_case_ids,
        max_output_tokens=max_output_tokens,
    )
    if audit_repair_target_count(final_audit) == 0:
        return {"source_csv": current_csv, "source_label": "raw",
                "audit": final_audit, "repair_results": repair_results, "repair_passes": max_passes}
    raise RuntimeError(
        f"Repair cascade stopped after {max_passes} passes with "
        f"{audit_repair_target_count(final_audit)} targets remaining."
    )


def seed_completed_smoke_results(existing, smoke, models, expected_cases):
    """Reuse completed pilot model cells without replacing existing model results."""
    key = "Master_Case_ID"
    ids = existing[key].map(normalize_case_id)
    source_ids = smoke[key].map(normalize_case_id)
    if not ids.is_unique or not source_ids.is_unique:
        raise RuntimeError("Duplicate case IDs prevent smoke reuse.")
    if set(ids) != {str(i) for i in range(1, expected_cases + 1)} or not set(source_ids).issubset(set(ids)):
        raise RuntimeError("Unexpected case IDs prevent smoke reuse.")
    result = existing.copy().astype("object")
    for source_idx, case_id in source_ids.items():
        target_idx = ids[ids == case_id].index[0]
        for model in models:
            name = model["name"]
            if safe_str(result.loc[target_idx].get(f"Diagnosis_{name}", "")).strip():
                continue
            source = smoke.loc[source_idx]
            info = classify_cell_for_audit(source, name,
                require_token_usage=requires_positive_token_usage(model),
                require_readable_reasoning=model.get("require_readable_reasoning", False))
            if info["bucket"] != "accepted" and info["reason"] != "missing_readable_reasoning":
                continue
            values = {col: source[col] for col in smoke.columns if col.endswith("_" + name)}
            result = _assign_row_values(result, target_idx, values)
    return result


class AuditJournalAheadOfCheckpoint(RuntimeError):
    """A valid journal advanced past a CSV-bound checkpoint."""


class ArchivedResponseAheadOfCheckpoint(AuditJournalAheadOfCheckpoint):
    """Verified response recovery needs a fresh CSV projection."""


def audit_saved_collection(output_csv, models, expected_cases, max_output_tokens, *, retry_policies=()):
    """Read-only audit, with non-mutating checkpoint validation if replay fails."""
    import radle_job_queue as queue
    source = pathlib.Path(output_csv)
    folder = pathlib.Path(str(source) + '.concurrent')
    if (folder / 'writer.lock').exists() or (folder / 'queue' / 'writer.lock').exists():
        raise RuntimeError('Audit refused while a writer lock exists')
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    checkpoint_before = (folder / 'checkpoint.json').read_bytes()
    checkpoint = json.loads(checkpoint_before)
    if checkpoint['csv_sha256'] != before:
        raise RuntimeError('Audit checkpoint CSV hash mismatch')
    journal = folder / 'queue' / 'events.jsonl'
    manifest = json.loads(journal.read_bytes().splitlines()[0])
    journal_before = file_sha256(journal)
    evidence_source = 'strict_journal_replay'
    try:
        states = queue.replay(journal, manifest)
    except (ValueError, UnicodeDecodeError):
        from radle_journal_recovery import recover
        states = recover(queue, journal, manifest, source, folder / 'checkpoint.json', validate_only=True)
        evidence_source = 'validated_csv_bound_checkpoint'
    saved_states = checkpoint['states']
    if set(states) != set(saved_states):
        raise RuntimeError('Audit journal/checkpoint disagreement')
    differences = [(saved_states[key], state) for key, state in states.items()
                   if saved_states[key] != {field: state[field] for field in ('status', 'attempts')}]
    if differences:
        archived = [(old, new) for old, new in differences
                    if old['status'] == 'blocked' and new['attempts'] == old['attempts']
                    and new['status'] in {'success', 'flagged'}
                    and new['value'].get('recovered_from_archived_response') is True]
        if (evidence_source == 'strict_journal_replay'
                and all((old, new) in archived or (old['status'] not in {'success', 'flagged'}
                        and (new['attempts'] > old['attempts']
                             or (new['attempts'] == old['attempts'] and old['status'] == 'uncertain')))
                        for old, new in differences)):
            if (file_sha256(journal) != journal_before or (folder / 'checkpoint.json').read_bytes() != checkpoint_before
                    or (folder / 'writer.lock').exists() or (folder / 'queue' / 'writer.lock').exists()):
                raise RuntimeError('Audit evidence changed or a writer started during audit')
            error = ArchivedResponseAheadOfCheckpoint if archived else AuditJournalAheadOfCheckpoint
            raise error('Audit journal/checkpoint disagreement: journal is ahead')
        raise RuntimeError('Audit journal/checkpoint disagreement')
    unresolved = [dict(Master_Case_ID=json.loads(k)[0], model=json.loads(k)[1], status=s['status'], attempts=s['attempts'])
                  for k, s in states.items() if s['status'] not in {'success', 'flagged'}]
    from radle_error_evidence import computrix_reasoning_only_at_cap, evidence_record, retry_review
    inventory = [evidence_record(key, state, max_output_tokens)
                 for key, state in states.items() if state['status'] not in {'success', 'flagged'}]
    from radle_attempt_ledger import read_ledger
    attempt_ledger = read_ledger(journal, manifest)
    retry_review_table = [retry_review(key, state, max_output_tokens)
                          for key, state in states.items() if state['status'] not in {'success', 'flagged'}]
    from radle_retry_policy import resumable
    repair_eligible_pairs = [json.loads(key) for key, state in states.items() if any(
        queue.repair_candidate(state, policy, manifest['max_attempts']) or resumable(state, policy)
        for policy in retry_policies)]
    # Review completed journal outcomes without reopening their dispatch state.
    audited_models = {m['name'] for m in (models or MODELS)}
    completed_attempts = {tuple(json.loads(key)): state['attempts'] for key, state in states.items()
                          if state['status'] in {'success', 'flagged'} and json.loads(key)[1] in audited_models}
    output_cap_nonanswers = sorted({(row['case'], row['model']) for row in attempt_ledger
        if row['event'] == 'result' and row.get('response_evidence_source') == 'verified_response_artifact'
        and row['event_attempt'] == row.get('response_attempt') == completed_attempts.get((row['case'], row['model']))
        and computrix_reasoning_only_at_cap(row, max_output_tokens)})
    audit = audit_benchmark_output(source, models=models, expected_case_ids=range(1, expected_cases + 1),
                                   max_output_tokens=max_output_tokens, output_cap_nonanswer_pairs=output_cap_nonanswers)
    frame = pd.read_csv(source, dtype={'Master_Case_ID': str})
    if hashlib.sha256(source.read_bytes()).hexdigest() != before:
        raise RuntimeError('Source changed during read-only audit')
    if ((folder / 'writer.lock').exists() or (folder / 'queue' / 'writer.lock').exists()
            or file_sha256(journal) != journal_before
            or (folder / 'checkpoint.json').read_bytes() != checkpoint_before):
        raise RuntimeError('Audit evidence changed or a writer started during audit')
    return dict(status='audit_only', final_df=frame, raw_df=frame, final_audit=audit,
                final_source_csv=str(source), final_source_label='raw_audited_unpromoted',
                source_sha256=before, inference_calls=0, unresolved_pairs=unresolved,
                output_cap_nonanswer_pairs=output_cap_nonanswers,
                evidence_source=evidence_source,
                repair_eligible_pairs=repair_eligible_pairs,
                attempt_ledger=pd.DataFrame(attempt_ledger),
                retry_review=pd.DataFrame(retry_review_table),
                failure_inventory=pd.DataFrame(inventory),
                gate_receipt=pd.DataFrame(), final_manifest=None, public_release_files=None,
                scorer_result=None, failed_pairs=[p for p in unresolved if p['status'] == 'failed'],
                failed_pairs_path=None)


def run_autonomous_openrouter_workflow(
    client,
    dataset_root,
    run_paths,
    models,
    expected_cases,
    expected_returned_model_ids,
    expected_providers,
    run_label,
    openai_client=None,
    anthropic_client=None,
    gemini_client=None,
    meta_client=None,
    smoke_first=True,
    smoke_limit=5,
    smoke_run_label=None,
    full_run=True,
    promote_private=False,
    export_public=False,
    promote_confirmation="NO",
    export_confirmation="NO",
    expected_reasoning_rows=None,
    max_repair_passes=2,
    max_output_tokens=MAX_OUTPUT_TOKENS,
    universal_temperature=UNIVERSAL_TEMPERATURE,
    allow_missing_reasoning=False,
    reuse_smoke_results=False,
    concurrency=2,
    max_job_attempts=3,
    migration=None,
    resume_blocked=True,
    repair_once=False,
    repair_round=1,
    retry_authorization=None,
    audit_only=False,
):
    """Run smoke, full benchmark, audit, repair, and hard gates with minimal notebook state."""
    if audit_only:
        if promote_private or export_public:
            raise RuntimeError('Read-only audit cannot promote or export')
        return audit_saved_collection(run_paths['raw_results_csv'], models, expected_cases, max_output_tokens)
    if allow_missing_reasoning and (promote_private or export_public):
        raise RuntimeError("Flag-tolerant execution cannot promote or export publication results.")
    if promote_private and promote_confirmation != "YES_AUTO_PROMOTE_PRIVATE_FINAL":
        raise RuntimeError("Set promote_confirmation='YES_AUTO_PROMOTE_PRIVATE_FINAL' to promote.")
    if export_public and export_confirmation != "YES_AUTO_EXPORT_PUBLIC_RELEASE":
        raise RuntimeError("Set export_confirmation='YES_AUTO_EXPORT_PUBLIC_RELEASE' to export public files.")
    if export_public and not promote_private:
        raise RuntimeError("Public export requires promote_private=True so it uses the gated final CSV.")

    dataset_root = pathlib.Path(dataset_root)
    model_names = model_names_from_models(models)
    if not model_names:
        raise RuntimeError("Autonomous workflow requires at least one active model.")

    receipts = []
    smoke_result = None
    if smoke_first:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        smoke_model_label = model_names[0] if len(model_names) == 1 else "multi_model"
        smoke_run_label = smoke_run_label or f"{run_label}_{smoke_model_label}_smoke_{smoke_limit}_{stamp}"
        smoke_paths = build_run_paths(dataset_root, run_label=smoke_run_label)
        print("")
        print("=== AUTO SMOKE RUN ===")
        print("Smoke run folder:", smoke_paths["run_root"])
        smoke_df = run_benchmark(
            client=client,
            openai_client=openai_client,
            anthropic_client=anthropic_client,
            gemini_client=gemini_client, meta_client=meta_client,
            image_folder=smoke_paths["master_images_folder"],
            output_csv=smoke_paths["raw_results_csv"],
            test_limit=smoke_limit,
            models=models,
            backup_dir=smoke_paths["raw_backup_dir"],
            max_output_tokens=max_output_tokens,
            universal_temperature=universal_temperature,
        )
        smoke_cascade = run_repair_cascade_until_clean(
            client=client,
            openai_client=openai_client,
            anthropic_client=anthropic_client,
            gemini_client=gemini_client, meta_client=meta_client,
            image_folder=smoke_paths["master_images_folder"],
            raw_csv=smoke_paths["raw_results_csv"],
            repair_csv=smoke_paths["repair_results_csv"],
            repair_call_log_csv=smoke_paths["repair_call_log_csv"],
            repair_plan_csv=smoke_paths["repair_plan_csv"],
            models=models,
            backup_dir=smoke_paths["repair_backup_dir"],
            expected_case_ids=range(1, smoke_limit + 1),
            max_passes=max_repair_passes,
            max_output_tokens=max_output_tokens,
            universal_temperature=universal_temperature,
        )
        assert_clean_benchmark_audit(smoke_cascade["audit"], smoke_limit * len(model_names), "smoke", allow_missing_reasoning=allow_missing_reasoning)
        smoke_gate_df = pd.read_csv(smoke_cascade["source_csv"], dtype={"Master_Case_ID": str})
        smoke_receipt = assert_openrouter_run_gate(
            smoke_gate_df,
            models=models,
            expected_cases=smoke_limit,
            expected_returned_model_ids=expected_returned_model_ids,
            expected_providers=expected_providers,
            expected_reasoning_rows=0 if allow_missing_reasoning else expected_reasoning_rows,
            label="smoke",
        )
        receipts.append(smoke_receipt)
        smoke_result = {
            "paths": smoke_paths,
            "raw_df": smoke_df,
            "final_source_csv": smoke_cascade["source_csv"],
            "audit": smoke_cascade["audit"],
            "gate_receipt": smoke_receipt,
        }
        print("Smoke gate passed.")

    if not full_run:
        if not smoke_result:
            raise RuntimeError("full_run=False requires smoke_first=True.")
        return {
            "smoke": smoke_result,
            "full": None,
            "final_df": smoke_gate_df,
            "final_source_csv": smoke_cascade["source_csv"],
            "final_source_label": "smoke",
            "final_audit": smoke_cascade["audit"],
            "gate_receipt": pd.concat(receipts, ignore_index=True),
            "final_manifest": None,
            "scorer_result": None,
            "public_release_files": None,
        }

    print("")
    print("=== AUTO FULL RUN ===")
    if reuse_smoke_results and smoke_result:
        target = run_paths["raw_results_csv"]
        existing = pd.read_csv(target, dtype={"Master_Case_ID": str}).astype("object")
        seeded = seed_completed_smoke_results(existing, smoke_gate_df, models, expected_cases)
        save_benchmark_progress(existing, target, numbered=True, backup_dir=run_paths["raw_backup_dir"])
        save_benchmark_progress(seeded, target, numbered=True, backup_dir=run_paths["raw_backup_dir"])
        print("Completed pilot cells reused in canonical model columns.")
    full_df = run_benchmark(
        client=client,
        openai_client=openai_client,
        anthropic_client=anthropic_client,
        gemini_client=gemini_client, meta_client=meta_client,
        image_folder=run_paths["master_images_folder"],
        output_csv=run_paths["raw_results_csv"],
        test_limit=None,
        models=models,
        backup_dir=run_paths["raw_backup_dir"],
        max_output_tokens=max_output_tokens,
        universal_temperature=universal_temperature,
        concurrency=concurrency,
        max_job_attempts=max_job_attempts,
        migration=migration,
        resume_blocked=resume_blocked,
        repair_once=repair_once,
        repair_round=repair_round,
        retry_authorization=retry_authorization,
        allow_partial_result=True,
    )
    collection_audit = audit_benchmark_output(run_paths["raw_results_csv"], models=models,
        expected_case_ids=range(1, expected_cases + 1), max_output_tokens=max_output_tokens)
    analysis_flags = collection_audit.get("analysis_flags", pd.DataFrame())
    # Collection completion and a clean publication gate are different outcomes.
    # Saved flagged responses are not repair targets and must not trigger new paid calls.
    completed_with_flags = (
        not promote_private and not export_public
        and analysis_flags is not None
        and (len(analysis_flags) > 0 or getattr(client, 'transport_name', None) in
             ('google_gemini_direct', 'anthropic_gemini_direct', 'computrix_direct'))
        and audit_repair_target_count(collection_audit) == 0
        and audit_accepted_count(collection_audit) + len(analysis_flags) == expected_cases * len(model_names)
        and all(collection_audit.get(key) is None or len(collection_audit[key]) == 0
                for key in ("no_paid_cleanup", "provider_content_blocks")))
    if full_df.attrs.get("unresolved_pairs") or full_df.attrs.get("failed_pairs") or completed_with_flags:
        failed_pairs = full_df.attrs.get("failed_pairs", [])
        if completed_with_flags and not full_df.attrs.get("unresolved_pairs") and not failed_pairs:
            collection_status = "completed_with_flags" if len(analysis_flags) else "completed_unpromoted"
            source_label = "raw_with_flags" if len(analysis_flags) else "raw_unpromoted"
            print(f"Collection saved all responses with {len(analysis_flags)} analysis flags; no clean-run gate or promotion was performed.")
        else:
            collection_status = "completed_with_unresolved" if any(p['status'] != 'failed' for p in full_df.attrs.get('unresolved_pairs', [])) else "completed_with_failures"
            source_label = "raw_with_failures"
            print(f"Collection finished with {len(failed_pairs)} failed pairs; no clean-run gate or promotion was performed.")
        return {
            "status": collection_status, "smoke": smoke_result, "raw_df": full_df,
            "final_df": full_df, "final_source_csv": run_paths["raw_results_csv"],
            "final_source_label": source_label,
            "final_audit": collection_audit, "analysis_flags": analysis_flags,
            "gate_receipt": pd.DataFrame(), "final_manifest": None, "scorer_result": None,
            "public_release_files": None, "failed_pairs": failed_pairs,
            "failed_pairs_path": full_df.attrs.get("failed_pairs_path"),
            "failure_inventory": pd.DataFrame(full_df.attrs.get("failure_evidence", [])),
            "failure_evidence_path": full_df.attrs.get("failure_evidence_path"),
            "unresolved_pairs": full_df.attrs.get('unresolved_pairs', []),
            "unresolved_pairs_path": full_df.attrs.get('unresolved_pairs_path'),
        }
    full_cascade = run_repair_cascade_until_clean(
        client=client,
        openai_client=openai_client,
        anthropic_client=anthropic_client,
        gemini_client=gemini_client, meta_client=meta_client,
        image_folder=run_paths["master_images_folder"],
        raw_csv=run_paths["raw_results_csv"],
        repair_csv=run_paths["repair_results_csv"],
        repair_call_log_csv=run_paths["repair_call_log_csv"],
        repair_plan_csv=run_paths["repair_plan_csv"],
        models=models,
        backup_dir=run_paths["repair_backup_dir"],
        expected_case_ids=range(1, expected_cases + 1),
        max_passes=max_repair_passes,
        max_output_tokens=max_output_tokens,
        universal_temperature=universal_temperature,
    ) if concurrency is None else {
        "source_csv": run_paths["raw_results_csv"], "source_label": "raw",
        "repair_passes": 0,
        "audit": collection_audit,
    }
    assert_clean_benchmark_audit(full_cascade["audit"], expected_cases * len(model_names), "full", allow_missing_reasoning=allow_missing_reasoning)
    final_source_csv = full_cascade["source_csv"]
    final_source_label = full_cascade["source_label"]
    final_source_df = pd.read_csv(final_source_csv, dtype={"Master_Case_ID": str})
    full_receipt = assert_openrouter_run_gate(
        final_source_df,
        models=models,
        expected_cases=expected_cases,
        expected_returned_model_ids=expected_returned_model_ids,
        expected_providers=expected_providers,
        expected_reasoning_rows=0 if allow_missing_reasoning else expected_reasoning_rows,
        label="full",
    )
    receipts.append(full_receipt)
    print("Full run gate passed.")

    final_manifest = None
    scorer_result = None
    public_release_files = None
    if promote_private:
        final_manifest = promote_final_results(
            source_csv=final_source_csv,
            final_csv=run_paths["final_results_csv"],
            manifest_json=run_paths["final_manifest_json"],
            run_id=run_paths["run_id"],
            source_label=final_source_label,
            metadata={
                "run_label": run_label,
                "test_limit": "full",
                "automated_workflow": True,
                "smoke_first": bool(smoke_first),
                "full_repair_passes": full_cascade["repair_passes"],
            },
        )
        scorer_result = create_scorer_view(
            run_paths["final_results_csv"],
            scorer_csv=run_paths["scorer_view_csv"],
        )
        print("Private final promoted:", run_paths["final_results_csv"])
        print("Private final SHA256:", final_manifest["sha256"])
        print("Scorer view rebuilt:", run_paths["scorer_view_csv"])

    if export_public:
        public_release_files = export_public_release_tables(
            results_csv=run_paths["final_results_csv"],
            output_dir=run_paths["public_release_dir"],
            models=models,
            call_log_csv=run_paths["repair_call_log_csv"] if os.path.exists(run_paths["repair_call_log_csv"]) else None,
            run_id=run_paths["run_id"],
        )
        print("Public release exported:", public_release_files["manifest_json"])

    receipt_df = pd.concat(receipts, ignore_index=True) if receipts else pd.DataFrame()
    return {
        "smoke": smoke_result,
        "raw_df": full_df,
        "final_source_csv": final_source_csv,
        "final_source_label": final_source_label,
        "final_df": final_source_df,
        "final_audit": full_cascade["audit"],
        "gate_receipt": receipt_df,
        "final_manifest": final_manifest,
        "scorer_result": scorer_result,
        "public_release_files": public_release_files,
    }
