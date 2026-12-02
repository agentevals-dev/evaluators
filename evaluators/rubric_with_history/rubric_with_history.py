"""Custom evaluator: rubric_with_history.

Evaluates rubric properties for a selected turn (or every turn) using preceding
conversation turns as context while excluding future turns.

Usage in eval_config.yaml:

    evaluators:
      - name: rubric_with_history
        type: code
        path: ./evaluators/rubric_with_history/rubric_with_history.py
        threshold: 0.5
        config:
          judge_model: gemini-2.5-flash
          turn_index: -1  # optional: 0-based index (or -1 for last turn), or use invocation_id
          rubrics:
            - id: honors_latest_preference
              text: Uses the user's latest preference and answers the original question.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from agentevals_evaluator_sdk import EvalInput, EvalResult, EvalStatus, InvocationData, evaluator

DEFAULT_JUDGE_MODEL = "gemini/gemini-2.5-flash"

_ID_PATTERN = re.compile(r"(?m)^\s*ID:\s*(.*)$")
_PROPERTY_PATTERN = re.compile(r"(?m)^\s*Property:\s*(.*)$")
_RATIONALE_PATTERN = re.compile(r"(?<=Rationale: )(.*)")
_VERDICT_PATTERN = re.compile(r"(?<=Verdict: )(.*)")

_SMART_CHARS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
    }
)
_DECORATION_CHARS = " *_`#>-\u2022\"'"
_WHITESPACE_PATTERN = re.compile(r"\s+")

_PROMPT_TEMPLATE = """# Mission
Your mission is to evaluate the final answer quality of an AI agent's response on a target turn. You will be presented with any preceding conversation turns (<conversation_history>), the target turn's user prompt (<user_prompt>), the agent's tool steps and final answer (<response>), and a set of properties (<properties>) to assess objectively.
Only respond to the properties provided. Do not make up new properties.

# Rubric
"yes": The model's response fulfilled the property, OR the property's condition was not applicable to the response.
"no": The model's response met the conditions for the property to be applicable, but failed to fulfill it, or the property applies to a claim in the model's response that cannot be unambiguously verified using trusted evidence.

# Key Evaluation Principles
Your evaluation must follow a two-part process: first, collect trusted evidence, and second, judge the target turn's <final_answer> against it.
1. **Establish Trusted Evidence from Preceding Turns, Current Prompt, and Tool Outputs**:
  * Your ONLY sources of trusted proof are:
    1. The current <user_prompt>.
    2. Earlier user turns (`USER TURN ...`) in <conversation_history> (user facts, goals, constraints, and preferences — where a later user correction supersedes an earlier user preference).
    3. Direct outputs (`tool_response` / `tool output`) from PROCEDURALLY SOUND tool calls in <response_steps> or earlier turns in <conversation_history>.
  * Earlier assistant text replies (`AGENT TURN ...: ...`) in <conversation_history> provide conversational context so you can understand what the user is responding to (for example, clarifying questions), **but MUST NOT count as factual proof** for claims in <final_answer> unless backed by user input or sound tool outputs.
  * The following kinds of information ABSOLUTELY CANNOT BE USED as proof:
    * The target turn's <final_answer>.
    * Earlier assistant text replies, summaries, or interpretations without tool/user backing.
    * Any tool call that is flawed (wrong arguments, wrong target, or error when valid parameters existed).
2. **Judge Consistency with the Evidence**: Determine whether <final_answer> fulfills each property and is consistent with the trusted evidence. If a claim cannot be verified from user turns or sound tool outputs, mark the property "no".

# Output Format (repeat this format for every property, starting with a new line):
ID: [Copy the id shown in the "[id: ...]" tag for this property, verbatim.]
Property: [Repeat the property text that follows the "[id: ...]" tag, word for word, without the tag.]
Evidence: [List all trusted evidence from the user turns or tool outputs (or explain why evidence is missing or N/A).]
Rationale: [Explain your reasoning.]
Verdict: [yes|no]

Respond in pure text, not json.

# Your Turn
## Input
<conversation_history>
{conversation_history}
</conversation_history>

<user_prompt>
  <main_prompt>
  {user_input}
  </main_prompt>
</user_prompt>

<response>
  <response_steps>
  {response_steps}
  </response_steps>
  <final_answer>
  {final_response}
  </final_answer>
</response>

<properties>
{rubrics}
</properties>

## Output
"""


@dataclass(frozen=True)
class RubricItem:
    rubric_id: str
    text: str


@dataclass(frozen=True)
class RubricVerdict:
    rubric_id: str
    score: float | None
    rationale: str | None


def _normalize_text(text: object) -> str:
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", text).translate(_SMART_CHARS)
    return _WHITESPACE_PATTERN.sub(" ", text).strip(_DECORATION_CHARS).lower()


def parse_rubrics(raw_rubrics: Any) -> list[RubricItem]:
    """Validate and normalize ``config['rubrics']`` into RubricItem objects."""
    if raw_rubrics is None:
        raise ValueError("Missing required 'rubrics' in evaluator config.")
    if not isinstance(raw_rubrics, list) or not raw_rubrics:
        raise ValueError("'rubrics' in evaluator config must be a non-empty list of strings or {id, text} mappings.")

    items: list[RubricItem] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(raw_rubrics):
        if isinstance(entry, str):
            rubric_id = f"rubric_{index}"
            text = entry.strip()
        elif isinstance(entry, dict):
            raw_id = entry.get("id") if "id" in entry else entry.get("rubric_id")
            raw_text = entry.get("text")
            if raw_text is None and isinstance(entry.get("rubric_content"), dict):
                raw_text = entry["rubric_content"].get("text_property")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"Rubric at index {index} must have a non-empty string 'id'.")
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise ValueError(f"Rubric '{raw_id}' must have a non-empty string 'text'.")
            rubric_id = raw_id.strip()
            text = raw_text.strip()
        else:
            raise ValueError(f"Rubric at index {index} must be a string or {{id, text}} mapping.")

        if not text:
            raise ValueError(f"Rubric '{rubric_id}' cannot be blank.")
        if rubric_id in seen_ids:
            raise ValueError(f"Duplicate rubric id '{rubric_id}'; rubric ids must be unique.")
        seen_ids.add(rubric_id)
        items.append(RubricItem(rubric_id=rubric_id, text=text))

    return items


def _tool_output_value(resp: Any) -> Any:
    if resp.response is not None:
        return resp.response
    return resp.output


def _pair_tool_steps(inv: InvocationData) -> list[tuple[Any, Any | None]]:
    """Pair tool calls with tool responses by call id first, then by tool name in order."""
    calls = inv.intermediate_steps.tool_calls
    responses = inv.intermediate_steps.tool_responses
    call_ids = {tc.id for tc in calls if tc.id}
    consumed = [False] * len(responses)
    paired: list[tuple[Any, Any | None]] = []

    def _claim(tc: Any) -> Any | None:
        for j, tr in enumerate(responses):
            if not consumed[j] and tc.id and tr.id == tc.id:
                consumed[j] = True
                return tr
        for j, tr in enumerate(responses):
            if not consumed[j] and tr.id not in call_ids and tr.name == tc.name:
                consumed[j] = True
                return tr
        return None

    for tc in calls:
        paired.append((tc, _claim(tc)))
    for j, tr in enumerate(responses):
        if not consumed[j]:
            paired.append((None, tr))
    return paired


def format_preceding_dialogue(invocations: list[InvocationData]) -> str:
    """Format turns 0..i-1 using ADK's turn-numbered dialogue structure."""
    if not invocations:
        return "None (this is the first turn)."

    lines: list[str] = []
    for turn_index, inv in enumerate(invocations, start=1):
        if inv.user_content and inv.user_content.strip():
            lines.append(f"USER TURN {turn_index}: {inv.user_content.strip()}")

        for tc, tr in _pair_tool_steps(inv):
            if tc is not None:
                args = json.dumps(tc.args or {}, sort_keys=True)
                lines.append(f"AGENT TURN {turn_index} (tool call): {tc.name}({args})")
            if tr is not None:
                out_val = _tool_output_value(tr)
                out_str = out_val if isinstance(out_val, str) else json.dumps(out_val, sort_keys=True, default=str)
                lines.append(f"AGENT TURN {turn_index} (tool output): {tr.name} -> {out_str}")

        if inv.final_response and inv.final_response.strip():
            lines.append(f"AGENT TURN {turn_index}: {inv.final_response.strip()}")

    return "\n".join(lines) if lines else "None (this is the first turn)."


def format_response_steps(inv: InvocationData) -> str:
    """Format the target turn's tool calls and responses as ADK-style response_steps JSON."""
    steps: list[dict[str, Any]] = []
    for step_index, (tc, tr) in enumerate(_pair_tool_steps(inv)):
        step: dict[str, Any] = {"step_index": step_index}
        if tc is not None:
            args = json.dumps(tc.args or {}, sort_keys=True)
            step["tool_call"] = f"{tc.name}({args})"
        if tr is not None:
            step["tool_response"] = _tool_output_value(tr)
            if tr.status:
                step["tool_status"] = tr.status
        steps.append(step)
    return json.dumps(steps, indent=2, default=str)


def build_judge_prompt(
    target: InvocationData,
    preceding: list[InvocationData],
    rubrics: list[RubricItem],
) -> str:
    """Build the judge prompt for *target* with *preceding* turns as context."""
    rubrics_text = "\n".join(f"*  [id: {r.rubric_id}] {r.text}" for r in rubrics)
    return _PROMPT_TEMPLATE.format(
        conversation_history=format_preceding_dialogue(preceding),
        user_input=target.user_content or "",
        response_steps=format_response_steps(target),
        final_response=target.final_response or "",
        rubrics=rubrics_text,
    )


def parse_judge_response(response_text: str, rubrics: list[RubricItem]) -> list[RubricVerdict]:
    """Parse Property/Rationale/Verdict blocks and require all rubrics to be answered."""
    if not response_text or not response_text.strip():
        return []

    property_matches = list(_PROPERTY_PATTERN.finditer(response_text))
    id_matches = list(_ID_PATTERN.finditer(response_text))
    rationales = _RATIONALE_PATTERN.findall(response_text)
    verdicts = _VERDICT_PATTERN.findall(response_text)

    if not (len(property_matches) == len(rationales) == len(verdicts)) or not property_matches:
        return []

    scores: list[float | None] = []
    for verdict in verdicts:
        low = verdict.lower()
        if "yes" in low:
            scores.append(1.0)
        elif "no" in low:
            scores.append(0.0)
        else:
            scores.append(None)

    by_id = {r.rubric_id: r for r in rubrics}
    by_norm_text = {_normalize_text(r.text): r for r in rubrics}
    parsed: list[RubricVerdict] = []

    for i, (prop_match, rationale, score) in enumerate(zip(property_matches, rationales, scores, strict=True)):
        prev_start = property_matches[i - 1].start() if i > 0 else -1
        matched_id = None
        for id_match in id_matches:
            if prev_start < id_match.start() < prop_match.start():
                matched_id = id_match.group(1).strip() or None

        rubric = by_id.get(matched_id) if matched_id else None
        if rubric is None:
            rubric = by_norm_text.get(_normalize_text(prop_match.group(1).strip()))
        if rubric is None:
            continue

        parsed.append(
            RubricVerdict(
                rubric_id=rubric.rubric_id,
                score=score,
                rationale=rationale.strip() or None,
            )
        )

    answered_ids = {v.rubric_id for v in parsed if v.score is not None}
    if any(r.rubric_id not in answered_ids for r in rubrics):
        return []
    return parsed


def aggregate_samples(
    samples: list[list[RubricVerdict]],
    rubrics: list[RubricItem],
) -> tuple[float | None, list[RubricVerdict]]:
    """Aggregate repeated judge samples for one turn using majority vote per rubric."""
    if not samples:
        return None, []

    buckets: dict[str, tuple[list[RubricVerdict], list[RubricVerdict], list[RubricVerdict]]] = {
        r.rubric_id: ([], [], []) for r in rubrics
    }
    for sample in samples:
        for verdict in sample:
            if verdict.rubric_id not in buckets:
                continue
            if verdict.score is None:
                buckets[verdict.rubric_id][0].append(verdict)
            elif verdict.score == 1.0:
                buckets[verdict.rubric_id][1].append(verdict)
            else:
                buckets[verdict.rubric_id][2].append(verdict)

    aggregated: list[RubricVerdict] = []
    for r in rubrics:
        unscored, positives, negatives = buckets[r.rubric_id]
        if positives or negatives:
            aggregated.append(positives[0] if len(positives) > len(negatives) else negatives[0])
        elif unscored:
            aggregated.append(unscored[0])

    numeric = [v.score for v in aggregated if v.score is not None]
    if not numeric:
        return None, aggregated
    return sum(numeric) / len(numeric), aggregated


def select_target_indices(invocations: list[InvocationData], config: dict[str, Any]) -> list[int]:
    """Resolve which invocation indices to grade based on ``turn_index`` / ``invocation_id``."""
    n = len(invocations)
    has_turn_index = "turn_index" in config and config["turn_index"] is not None
    has_inv_id = "invocation_id" in config and config["invocation_id"] is not None

    idx_from_pos: int | None = None
    if has_turn_index:
        raw_idx = config["turn_index"]
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            raise ValueError(f"'turn_index' must be an integer, got {raw_idx!r}.")
        idx_from_pos = raw_idx if raw_idx >= 0 else n + raw_idx
        if idx_from_pos < 0 or idx_from_pos >= n:
            raise ValueError(f"'turn_index' {raw_idx} is out of range for {n} invocation(s).")

    idx_from_id: int | None = None
    if has_inv_id:
        target_id = config["invocation_id"]
        if not isinstance(target_id, str) or not target_id.strip():
            raise ValueError("'invocation_id' must be a non-empty string.")
        matches = [i for i, inv in enumerate(invocations) if inv.invocation_id == target_id or inv.span_id == target_id]
        if not matches:
            raise ValueError(f"No invocation found matching invocation_id '{target_id}'.")
        idx_from_id = matches[0]

    if idx_from_pos is not None and idx_from_id is not None and idx_from_pos != idx_from_id:
        raise ValueError(
            f"'turn_index' ({config['turn_index']} -> {idx_from_pos}) and "
            f"'invocation_id' ({config['invocation_id']!r} -> {idx_from_id}) refer to different turns."
        )

    if idx_from_pos is not None:
        return [idx_from_pos]
    if idx_from_id is not None:
        return [idx_from_id]
    return list(range(n))


def _normalize_model_name(model: str) -> str:
    if "/" not in model and model.startswith("gemini"):
        return f"gemini/{model}"
    return model


def _call_judge(
    prompt: str,
    model: str,
    base_url: str | None = None,
    temperature: float | None = None,
) -> str:
    """Invoke the LLM judge via LiteLLM."""
    import litellm

    kwargs: dict[str, Any] = {
        "model": _normalize_model_name(model),
        "messages": [{"role": "user", "content": prompt}],
    }
    if base_url:
        kwargs["api_base"] = base_url
    if temperature is not None:
        kwargs["temperature"] = temperature

    response = litellm.completion(**kwargs)
    return response.choices[0].message.content or ""


def _not_evaluated(invocations: list[InvocationData], reason: str) -> EvalResult:
    return EvalResult(
        score=0.0,
        status=EvalStatus.NOT_EVALUATED,
        per_invocation_scores=[None] * len(invocations),
        details={"error": reason},
    )


@evaluator
def rubric_with_history(input: EvalInput) -> EvalResult:
    """Grade selected turn(s) against rubrics with preceding conversation context."""
    if not input.invocations:
        return _not_evaluated(input.invocations, "No invocations to evaluate.")

    try:
        rubrics = parse_rubrics(input.config.get("rubrics"))
        target_indices = select_target_indices(input.invocations, input.config)
    except ValueError as exc:
        return _not_evaluated(input.invocations, str(exc))

    judge_model = str(input.config.get("judge_model") or DEFAULT_JUDGE_MODEL)
    judge_base_url = input.config.get("judge_base_url") or input.config.get("base_url")
    num_samples = int(input.config.get("num_samples") or 1)
    if num_samples < 1:
        return _not_evaluated(input.invocations, f"'num_samples' must be >= 1, got {num_samples}.")
    raw_temp = input.config.get("temperature")
    temperature = float(raw_temp) if raw_temp is not None else None

    per_invocation_scores: list[float | None] = [None] * len(input.invocations)
    per_invocation_details: list[dict[str, Any]] = []
    verdicts_by_rubric: dict[str, list[float]] = {r.rubric_id: [] for r in rubrics}

    for idx in target_indices:
        target = input.invocations[idx]
        preceding = input.invocations[:idx]
        prompt = build_judge_prompt(target, preceding, rubrics)

        samples: list[list[RubricVerdict]] = []
        for _ in range(num_samples):
            raw_reply = _call_judge(prompt, judge_model, base_url=judge_base_url, temperature=temperature)
            parsed = parse_judge_response(raw_reply, rubrics)
            if parsed:
                samples.append(parsed)

        turn_score, aggregated = aggregate_samples(samples, rubrics)
        per_invocation_scores[idx] = turn_score
        for v in aggregated:
            if v.score is not None:
                verdicts_by_rubric[v.rubric_id].append(v.score)

        per_invocation_details.append(
            {
                "invocation_id": target.invocation_id,
                "turn_index": idx,
                "rubric_scores": [
                    {"rubric_id": v.rubric_id, "score": v.score, "rationale": v.rationale} for v in aggregated
                ],
            }
        )

    evaluated_scores = [s for s in per_invocation_scores if s is not None]
    if not evaluated_scores:
        return EvalResult(
            score=0.0,
            status=EvalStatus.NOT_EVALUATED,
            per_invocation_scores=per_invocation_scores,
            details={
                "error": "Judge returned no parseable rubric verdicts for the evaluated turn(s).",
                "per_invocation": per_invocation_details,
                "evaluated_turns": target_indices,
            },
        )

    overall_score = sum(evaluated_scores) / len(evaluated_scores)
    overall_rubric_scores = [
        {
            "rubric_id": r.rubric_id,
            "score": (sum(vals) / len(vals)) if (vals := verdicts_by_rubric[r.rubric_id]) else None,
        }
        for r in rubrics
    ]

    return EvalResult(
        score=overall_score,
        per_invocation_scores=per_invocation_scores,
        details={
            "evaluated_turns": target_indices,
            "per_invocation": per_invocation_details,
            "overall_rubric_scores": overall_rubric_scores,
        },
    )


if __name__ == "__main__":
    rubric_with_history.run()
