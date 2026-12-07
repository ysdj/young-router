from hook_test_utils import *


class CodexContractEdgesTests(HookTestCase):
    def test_minimal_effort_is_the_same_answer_in_both_spellings(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        self.assertFalse(contract._request_thinks({"reasoning": "minimal"}))
        self.assertFalse(contract._request_thinks({"reasoning": {"effort": "minimal"}}))
        # A level above it still asks for thinking, so the two branches keep
        # their shared meaning rather than agreeing on False for everything.
        self.assertTrue(contract._request_thinks({"reasoning": "low"}))
        self.assertTrue(contract._request_thinks({"reasoning": {"effort": "low"}}))

    def test_minimal_effort_reads_through_case_and_surrounding_space(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module

        self.assertFalse(contract._request_thinks({"reasoning": " Minimal "}))
        self.assertFalse(contract._request_thinks({"reasoning": {"effort": " MINIMAL "}}))

    def test_browser_complete_marker_is_commentary_then_continues(self) -> None:
        hooks, _ = load_hook_module()
        contract = hooks._codex_contract_module
        marker = '::browser-complete{title="Reviewed Hyperlipid evidence"}'
        self.assertTrue(contract.is_browser_complete_marker(marker))
        self.assertFalse(contract.is_browser_complete_marker("text before " + marker))

        chunk = {
            "type": "response.completed",
            "response": {
                "end_turn": True,
                "output_text": marker,
                "output": [{
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": marker}],
                }],
            },
        }
        shaped = hooks._shape_browser_complete_chunk(chunk, {"input": []})
        response = hooks._stream_chunk_dump(shaped)["response"]
        self.assertFalse(response["end_turn"])
        self.assertEqual(response["output"][0]["phase"], "commentary")
        self.assertEqual(response["output"][-1]["phase"], "commentary")
        self.assertIn("Continue the original request", response["output"][-1]["content"][0]["text"])

        mirror_only = {
            "type": "response.completed",
            "response": {"end_turn": True, "output_text": marker, "output": []},
        }
        mirror_response = hooks._stream_chunk_dump(
            hooks._shape_browser_complete_chunk(mirror_only, {"input": []})
        )["response"]
        self.assertFalse(mirror_response["end_turn"])
        self.assertEqual(mirror_response["output"][0]["phase"], "commentary")
        self.assertEqual(mirror_response["output"][-1]["phase"], "commentary")

        # One continuation only: the replay already holds the marker, so the
        # second one must not be turned into another sample forever.
        replay = {"input": [{
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": marker}],
        }]}
        self.assertEqual(contract.trailing_browser_complete_markers(replay), 1)
        self.assertIs(hooks._shape_browser_complete_chunk(chunk, replay), chunk)
