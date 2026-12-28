import unittest
from unittest.mock import patch

from agentevals_evaluator_sdk import EvalInput, InvocationData

from evaluators.rubric_with_history import rubric_with_history as history


class JudgeResponseTests(unittest.TestCase):
    count = history.RubricItem("count", "Correct count.")
    name = history.RubricItem("name", "Correct name.")

    def test_rationale_formats(self):
        for separator in (" ", "\n", " \n", "\r\n"):
            with self.subTest(separator=separator):
                response = (
                    "ID: count\nProperty: Correct count.\nEvidence: 10\n"
                    f"Rationale:{separator}Reported 12.\nVerdict: no"
                )
                self.assertEqual(
                    history.parse_judge_response(response, [self.count]),
                    [history.RubricVerdict("count", 0.0, "Reported 12.")],
                )

    def test_reordered_properties_keep_their_own_rationales_and_verdicts(self):
        response = (
            "ID: name\nProperty: Reworded by the judge.\n"
            "Rationale:\nThe name matches.\n\n  See step 2.\nVerdict: YES\n\n"
            "Property: **CORRECT   COUNT.**\nRationale: Step 1 says 10.\n"
            "The answer says 12.\nVerdict: no\n"
        )
        self.assertEqual(
            history.parse_judge_response(response, [self.count, self.name]),
            [
                history.RubricVerdict("name", 1.0, "The name matches.\n\n  See step 2."),
                history.RubricVerdict("count", 0.0, "Step 1 says 10.\nThe answer says 12."),
            ],
        )

    def test_multiline_crlf_preserves_inline_label_text(self):
        rationale = 'The response says "Verdict: yes".\r\nThe count is wrong.'
        response = f"Property: Correct count.\r\nRationale: \r\n{rationale}\r\nVerdict: no\r\n"
        self.assertEqual(
            history.parse_judge_response(response, [self.count]),
            [history.RubricVerdict("count", 0.0, rationale)],
        )

    def test_verdict_uses_first_token(self):
        for verdict, score in (
            ("no - partly yes", 0.0),
            ("**Yes**", 1.0),
            ("Yes.", 1.0),
            ("(No)", 0.0),
            ("yes or no", 1.0),
        ):
            with self.subTest(verdict=verdict):
                response = f"Property: Correct count.\nRationale: Checked.\nVerdict: {verdict}"
                self.assertEqual(
                    history.parse_judge_response(response, [self.count]),
                    [history.RubricVerdict("count", score, "Checked.")],
                )

    def test_bulleted_labels_and_quoted_fields(self):
        for bullet in ("-", "*", "+"):
            with self.subTest(bullet=bullet):
                response = (
                    'Property: Correct count.\nEvidence: "Rationale: invented"\n'
                    f'  {bullet} Rationale:\nThe answer quotes "Verdict: yes".\n'
                    f'  {bullet} Verdict: no'
                )
                self.assertEqual(
                    history.parse_judge_response(response, [self.count]),
                    [history.RubricVerdict("count", 0.0, 'The answer quotes "Verdict: yes".')],
                )

    def test_bulleted_fields_stay_in_the_rationale(self):
        rationale = "Checked the record:\n- ID: 123\n- Property: count\n- Evidence: 12"
        response = f"Property: Correct count.\nRationale: {rationale}\n- Verdict: yes"
        self.assertEqual(
            history.parse_judge_response(response, [self.count]),
            [history.RubricVerdict("count", 1.0, rationale)],
        )

    def test_unknown_property_does_not_discard_an_answered_rubric(self):
        response = (
            "ID: other\nProperty: Extra property.\nRationale: Extra.\nVerdict: no\n"
            "ID: count\nProperty: Correct count.\nRationale: Matches.\nVerdict: yes"
        )
        self.assertEqual(
            history.parse_judge_response(response, [self.count]),
            [history.RubricVerdict("count", 1.0, "Matches.")],
        )
        self.assertEqual(history.parse_judge_response(response, [self.count, self.name]), [])

    def test_unknown_id_falls_back_to_normalized_text(self):
        response = "ID: other\nProperty: correct count.\nRationale: Matches.\nVerdict: yes"
        self.assertEqual(
            history.parse_judge_response(response, [self.count]),
            [history.RubricVerdict("count", 1.0, "Matches.")],
        )

    def test_id_and_property_can_start_on_following_line(self):
        response = (
            "ID:\ncount\nProperty:\nCorrect count.\nEvidence: 12\n"
            "Rationale: Matches.\nVerdict: yes"
        )
        self.assertEqual(
            history.parse_judge_response(response, [self.count]),
            [history.RubricVerdict("count", 1.0, "Matches.")],
        )

    def test_repeated_id_cannot_cover_an_omitted_rubric(self):
        response = (
            "ID: count\nProperty: Correct count.\nRationale: Wrong.\nVerdict: no\n"
            "ID: count\nProperty: Correct name.\nRationale: Matches.\nVerdict: yes"
        )
        self.assertEqual(history.parse_judge_response(response, [self.count, self.name]), [])

    def test_incomplete_or_ambiguous_blocks_invalidate_the_sample(self):
        header = "ID: count\nProperty: Correct count.\n"
        answer = "Rationale: Matches.\nVerdict: yes\n"
        for invalid in (
            "",
            "Verdict: yes",
            "Rationale:  \n\t\nVerdict: yes",
            "Rationale:\nEvidence: 3\nVerdict: yes",
            "Rationale: Matches.",
            "Rationale: Matches.\nVerdict: ",
            "Rationale: Matches.\nVerdict: unknown",
            "Rationale: Matches.\nVerdict: not sure",
            "Rationale: Matches.\nVerdict: yesterday",
            "Rationale: Matches.\nVerdict: [yes|no]",
            "Rationale: Matches.\nVerdict: yes/no",
            answer + "Verdict: yes",
            answer + "Verdict: no",
            answer + "- Verdict: no",
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(history.parse_judge_response(header + invalid, [self.count]), [])
        self.assertEqual(history.parse_judge_response(header + answer, [self.count, self.name]), [])

    def test_balanced_field_counts_cannot_hide_incomplete_properties(self):
        for response in (
            "Property: Correct count.\nProperty: Correct name.\n"
            "Rationale: Wrong.\nVerdict: no\nRationale: Matches.\nVerdict: yes",
            "Property: Correct count.\nRationale: Wrong.\n"
            "Property: Correct name.\nRationale: Matches.\nVerdict: no\nVerdict: yes",
            "Property: Correct count.\nVerdict: no\n"
            "Property: Correct name.\nRationale: Wrong.\nRationale: Matches.\nVerdict: yes",
        ):
            with self.subTest(response=response):
                self.assertEqual(history.parse_judge_response(response, [self.count, self.name]), [])

    def test_five_mixed_format_samples_all_contribute_to_majority(self):
        prefix = "Property: Correct count.\nRationale:"
        # Losing just the first yes changes a 3-2 majority into a tie.
        replies = [
            prefix + separator + "Matches.\nVerdict: yes" for separator in ("\n", " \n", " ")
        ] + [prefix + " Wrong.\nVerdict: no"] * 2
        data = EvalInput(
            metric_name="rubric_with_history",
            config={"rubrics": [self.count.text], "num_samples": 5},
            invocations=[InvocationData(user_content="Count?", final_response="12")],
        )
        with patch.object(history, "_call_judge", side_effect=replies) as judge:
            result = history.rubric_with_history(data)
        self.assertEqual(judge.call_count, 5)
        self.assertEqual(result.per_invocation_scores, [1.0])
        detail = result.details["per_invocation"][0]
        self.assertNotIn("sample_errors", detail)
        self.assertEqual(detail["rubric_scores"][0]["rationale"], "Matches.")
