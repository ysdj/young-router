from __future__ import annotations

from hook_test_utils import *


class HookWebSearchProtocolTests(HookTestCase):
    async def test_inline_tool_tag_explanation_is_not_truncated(self):
        hooks, _ = load_hook_module()
        text = "The filter only knows " + chr(96) + "<tool_call>" + chr(96) + "; this is an explanation."
        text_filter = hooks._RawToolCallTextFilter()
        self.assertEqual("".join(text_filter.consume(char) for char in text), text)
        self.assertEqual(hooks._strip_raw_tool_call_blocks(text), text)
        self.assertEqual(hooks._strip_raw_tool_call_blocks("."), ".")

    def test_a_dsml_parameter_that_is_not_json_after_all_stays_text(self):
        # ``string="false"`` says the body is JSON; the body is still the
        # model's own text.  Parsing it unguarded raised through the stream
        # filter and its callers, which ended the client's stream.
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"

        def call(body: str) -> str:
            return (
                f'<{marker} calls><{marker} invoke name="shell">'
                f'<{marker} parameter name="timeout" string="false">{body}</{marker} parameter>'
                f"</{marker} invoke></{marker} calls>"
            )

        [parsed] = hooks._raw_dsml_tool_call_items(call("295"))
        self.assertEqual({"timeout": 295}, json.loads(parsed["arguments"]))
        [kept] = hooks._raw_dsml_tool_call_items(call("sleep 295"))
        self.assertEqual({"timeout": "sleep 295"}, json.loads(kept["arguments"]))
        self.assertEqual("shell", kept["name"])

    def test_fenced_dsml_example_is_not_a_tool_call(self):
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = "<" + marker + ' calls>\n<' + marker + ' invoke name="save_report">\n</' + marker + ' invoke>\n</' + marker + ' calls>'
        text = chr(96) * 3 + "xml\n" + raw + "\n" + chr(96) * 3
        self.assertEqual(hooks._raw_dsml_tool_call_items(text), [])
        self.assertEqual(hooks._strip_raw_tool_call_blocks(text), text)

    def test_dsml_invoke_without_calls_wrapper_is_parsed(self):
        # The live leak (2026-12-23): the model wrote the invoke directly,
        # with no ``calls`` opener and no closing tags at all.
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = (
            '<' + marker + ' invoke name="exec">\n'
            '<' + marker + ' parameter name="cmd" string="true">ls /tmp</' + marker + ' parameter>\n'
            '<' + marker + ' parameter name="max_output_tokens" string="false">5000</' + marker + ' parameter>'
        )

        [call] = hooks._raw_dsml_tool_call_items(raw)

        self.assertEqual("exec", call["name"])
        self.assertEqual(
            {"cmd": "ls /tmp", "max_output_tokens": 5000},
            json.loads(call["arguments"]),
        )
        self.assertEqual("", hooks._strip_raw_tool_call_blocks(raw))

    def test_dsml_invoke_without_calls_wrapper_hides_every_split(self):
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = (
            '<' + marker + ' invoke name="exec">\n'
            '<' + marker + ' parameter name="cmd" string="true">ls /tmp</' + marker + ' parameter>'
        )
        for step in (1, 2, 3, 5, 11, len(raw)):
            with self.subTest(step=step):
                text_filter = hooks._RawToolCallTextFilter()
                visible = "".join(
                    text_filter.consume(raw[index:index + step])
                    for index in range(0, len(raw), step)
                )
                self.assertEqual("", visible)
                self.assertNotIn("DSML", visible)
                [call] = text_filter.take_raw_tool_call_items()
                self.assertEqual("exec", call["name"])

    def test_orphan_dsml_closing_tags_are_dropped(self):
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = "answer\n</" + marker + " parameter></" + marker + " invoke>"

        self.assertEqual("answer\n", hooks._strip_raw_tool_call_blocks(raw))
        text_filter = hooks._RawToolCallTextFilter()
        visible = "".join(text_filter.consume(char) for char in raw)
        self.assertEqual("answer\n", visible)

    def test_fenced_dsml_invoke_example_is_not_a_tool_call(self):
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = '<' + marker + ' invoke name="exec"><' + marker + ' parameter name="cmd">ls</' + marker + ' parameter>'
        text = chr(96) * 3 + "xml\n" + raw + "\n" + chr(96) * 3
        self.assertEqual(hooks._raw_dsml_tool_call_items(text), [])
        self.assertEqual(hooks._strip_raw_tool_call_blocks(text), text)

    def test_response_sanitizer_converts_unwrapped_dsml_invoke_and_cleans_reasoning(self):
        hooks, _ = load_hook_module()
        marker = "\uff5c\uff5cDSML\uff5c\uff5c"
        raw = '<' + marker + ' invoke name="exec"><' + marker + ' parameter name="cmd">ls</' + marker + ' parameter>'
        response = {
            "id": "resp_1",
            "status": "completed",
            "output_text": raw,
            "output": [
                {
                    "id": "rs_1",
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [{"type": "summary_text", "text": "thinking " + raw}],
                },
                {
                    "id": "msg_1",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": raw}],
                },
            ],
        }

        cleaned = hooks._sanitize_response_stream_payload(
            response,
            {"reasoning": {"summary": "detailed"}},
        )

        serialized = json.dumps(cleaned, ensure_ascii=False)
        self.assertNotIn("DSML", serialized)
        types = [item.get("type") for item in cleaned["output"]]
        self.assertEqual(["reasoning", "function_call"], types)
        self.assertEqual("thinking ", cleaned["output"][0]["summary"][0]["text"])
        self.assertEqual("exec", cleaned["output"][1]["name"])
        self.assertEqual(
            {"cmd": "ls"},
            json.loads(cleaned["output"][1]["arguments"]),
        )
