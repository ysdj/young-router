from __future__ import annotations

import unittest

from young_router.proxy import agent_message


class AgentMessageConversionTests(unittest.TestCase):
    def test_plaintext_handoff_becomes_a_user_message(self) -> None:
        item = {
            "type": "agent_message",
            "id": "amsg_plain",
            "author": "/root",
            "recipient": "/root/child",
            "content": [
                {
                    "type": "input_text",
                    "text": "Message Type: NEW_TASK\nTask name: /root/child\n"
                    "Sender: /root\nPayload:\n",
                },
                {
                    "type": "encrypted_content",
                    "encrypted_content": "Run the digest test.",
                },
            ],
        }

        converted, stats = agent_message.agent_message_as_user_message(item)

        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(
            converted,
            {
                "type": "message",
                "role": "user",
                "id": "amsg_plain",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Message Type: NEW_TASK\nTask name: "
                        "/root/child\nSender: /root\nPayload:\n",
                    },
                    {"type": "input_text", "text": "Run the digest test."},
                ],
            },
        )
        self.assertEqual(stats["converted"], 1)
        self.assertEqual(stats["dropped_encrypted_parts"], 0)

    def test_ciphertext_is_dropped_but_the_visible_envelope_survives(self) -> None:
        item = {
            "type": "agent_message",
            "id": "amsg_ciphertext",
            "content": [
                {"type": "input_text", "text": "Message Type: NEW_TASK\n"},
                {
                    "type": "encrypted_content",
                    "encrypted_content": "gAAAAABopaque-ciphertext",
                },
            ],
        }

        converted, stats = agent_message.agent_message_as_user_message(item)

        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(
            converted["content"],
            [{"type": "input_text", "text": "Message Type: NEW_TASK\n"}],
        )
        self.assertEqual(stats["converted"], 1)
        self.assertEqual(stats["dropped_encrypted_parts"], 1)

    def test_ciphertext_only_item_is_dropped(self) -> None:
        item = {
            "type": "agent_message",
            "id": "amsg_only_ciphertext",
            "content": [
                {
                    "type": "encrypted_content",
                    "encrypted_content": "gAAAAABopaque-ciphertext",
                }
            ],
        }

        converted, stats = agent_message.agent_message_as_user_message(item)

        self.assertIsNone(converted)
        self.assertEqual(stats["dropped_empty"], 1)
        self.assertEqual(stats["dropped_encrypted_parts"], 1)

    def test_output_text_and_images_become_a_user_message(self) -> None:
        item = {
            "type": "agent_message",
            "content": [
                {"type": "output_text", "text": "child result"},
                {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
            ],
        }

        converted, _stats = agent_message.agent_message_as_user_message(item)

        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(
            converted["content"],
            [
                {"type": "input_text", "text": "child result"},
                {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
            ],
        )

    def test_other_input_items_are_untouched(self) -> None:
        items = [
            {"type": "message", "role": "user", "content": "hello"},
            {
                "type": "agent_message",
                "content": [{"type": "input_text", "text": "task"}],
            },
        ]

        updated, stats, changed = agent_message.agent_messages_as_user_messages(
            items
        )

        self.assertTrue(changed)
        self.assertEqual(stats["converted"], 1)
        self.assertEqual(updated[0], items[0])
        self.assertEqual(updated[1]["type"], "message")
        self.assertEqual(updated[1]["role"], "user")
        # The helper is pure: the caller decides whether to replace the body.
        self.assertEqual(items[1]["type"], "agent_message")

    def test_list_without_agent_messages_reports_no_change(self) -> None:
        items = [{"type": "message", "role": "user", "content": "hello"}]

        updated, stats, changed = agent_message.agent_messages_as_user_messages(
            items
        )

        self.assertFalse(changed)
        self.assertEqual(updated, items)
        self.assertEqual(stats["converted"], 0)
        self.assertEqual(stats["dropped_empty"], 0)


if __name__ == "__main__":
    unittest.main()
