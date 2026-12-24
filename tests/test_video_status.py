import pytest

from young_router.proxy import video_status


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


@pytest.mark.parametrize("seconds,expected", [(4, "4"), (4.5, "4.5"), ("5", "5"), (None, None)])
def test_numeric_seconds_from_status_response_are_accepted(seconds, expected):
    from litellm.llms.openai.videos.transformation import OpenAIVideoConfig

    video_status.install()
    payload = {
        "id": "task_1",
        "object": "video",
        "status": "in_progress",
        "progress": 30,
        "created_at": 1,
        "seconds": seconds,
    }
    video = OpenAIVideoConfig().transform_video_status_retrieve_response(
        raw_response=_Response(payload),
        logging_obj=None,
    )
    assert video.status == "in_progress"
    assert video.seconds == expected
