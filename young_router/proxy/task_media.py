"""Bridge card task deployments after LiteLLM selects the route."""

import asyncio
import base64
import re
import time
from collections.abc import Mapping
from fractions import Fraction
from mimetypes import guess_extension
from urllib.parse import urlsplit

import httpx
import litellm
from litellm.types.utils import ImageResponse
from litellm.types.videos.main import VideoObject
from litellm.types.videos.utils import extract_original_video_id

from ..generic_tasks import tasks_url

_RATIOS = dict(
    zip(
        ("21:9", "16:9", "4:3", "1:1", "3:4", "9:16"),
        (
            "Ultrawide",
            "Widescreen",
            "Standard",
            "Square",
            "Portrait Standard",
            "Portrait Widescreen",
        ),
    )
)
_STATUS = {
    "queued": "queued",
    "processing": "in_progress",
    "completed": "completed",
    "failed": "failed",
}


def _invalid(message):
    return litellm.BadRequestError(message=message, model="", llm_provider="openai")


def _upload(value, field):
    if isinstance(value, Mapping):
        value = value.get("image_url", value.get("url"))
        if isinstance(value, Mapping):
            value = value.get("url")
    if isinstance(value, str):
        header, _, data = value.partition(",")
        if not header.startswith("data:") or not header.endswith(";base64"):
            raise _invalid(f"{field} requires an upload or base64 data URL")
        mime = header[5:-7]
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise _invalid(f"Invalid base64 in {field}") from None
        return (field + (guess_extension(mime) or ""), raw, mime)
    if isinstance(value, tuple):
        return value
    if hasattr(value, "file"):
        return (value.filename, value.file, value.content_type)
    if isinstance(value, bytes) or hasattr(value, "read"):
        return (getattr(value, "name", None) or field + ".jpg", value)
    raise _invalid(f"Unsupported upload for {field}")


def _fields(name, prompt, options, image):
    args = {
        **(options.get("extra_body") or {}),
        **(options.get("parameters") or {}),
        **options,
    }
    fields = {"task_name": name, "prompt": prompt}
    size = args.get("size")
    ratio = args.get("aspect_ratio")
    resolution = args.get("resolution")
    if size and size != "auto":
        if not re.fullmatch("[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", str(size)):
            raise _invalid("Expected size WIDTHxHEIGHT")
        w, h = map(int, size.split("x"))
        if image and name != "gpt_image":
            fields.update(width=w, height=h)
        else:
            frac = Fraction(w, h)
            ratio = ratio or {
                (1344, 768): "16:9",
                (768, 1344): "9:16",
                (854, 480): "16:9",
                (480, 854): "9:16",
            }.get((w, h), f"{frac.numerator}:{frac.denominator}")
            if not image:
                resolution = resolution or (
                    "480p"
                    if min(w, h) <= 480
                    else "768p"
                    if min(w, h) <= 768
                    else "1080p"
                )
    if image:
        if args.get("n") not in (None, 1, "1"):
            raise _invalid("One image per task")
        for key in ("width", "height"):
            if args.get(key) is not None:
                fields[key] = args[key]
        if ratio:
            fields["aspect_ratio"] = ratio
    else:
        duration = (
            args.get("seconds")
            if args.get("seconds") is not None
            else args.get("duration")
        )
        if duration is not None:
            fields["duration"] = duration
        if resolution is not None:
            code = str(resolution).lower()
            fields["resolution"] = {"480p": "0.4", "768p": "1", "1080p": "2"}.get(
                code, code
            )
            if fields["resolution"] not in ("0.4", "1", "2"):
                raise _invalid("Unsupported video resolution; use 480p, 768p or 1080p")
        if name == "minimax_h3_video_ref":
            fields["video_orientation"] = args.get("video_orientation") or (
                "portrait" if ratio == "9:16" else "landscape"
            )
        elif ratio:
            fields["aspect_ratio"] = (
                f"{ratio} ({_RATIOS[ratio]})" if ratio in _RATIOS else ratio
            )
    return fields


def _files(name, args):
    uploads = {}

    def add(field, value):
        if field in uploads:
            raise _invalid(f"Duplicate {field}")
        uploads[field] = _upload(value, field)

    for field, value in args.items():
        if value is not None and re.fullmatch(
            r"first_frame|last_frame|ref_[0-5]|ref_(audio|video)_[0-2]", field
        ):
            add(field, value)
    if args.get("image") is not None:
        items = args["image"] if isinstance(args["image"], list) else [args["image"]]
        for value in items:
            add("file", value)
    if args.get("input_reference") is not None:
        field = {
            "minimax_h3_multi_ref": "ref_0",
            "minimax_h3_video_ref": "ref_video_0",
        }.get(name, "first_frame")
        add(field, args["input_reference"])
    for i, item in enumerate(args.get("frame_images") or []):
        if i >= 2:
            raise _invalid("At most two frames")
        add(("first_frame", "last_frame")[i], item)
    for group, prefix, limit in [
        ("input_references", "ref_", 6),
        ("ref_audio", "ref_audio_", 3),
        ("ref_video", "ref_video_", 3),
    ]:
        for i, item in enumerate(args.get(group) or []):
            if i >= limit:
                raise _invalid(f"At most {limit} {group}")
            add(prefix + str(i), item)
    required = {
        "threeview": "file",
        "minimax_h3_multi_ref": "ref_0",
        "minimax_h3_video_ref": "ref_video_0",
    }.get(name)
    if required and required not in uploads:
        raise _invalid(f"{name} requires {required}")
    if "last_frame" in uploads and "first_frame" not in uploads:
        raise _invalid("last_frame requires first_frame")
    return uploads


def _id(value):
    if not isinstance(value, str) or not re.fullmatch("[a-zA-Z0-9_-]+", value):
        raise _invalid("Invalid task id")
    return value


class Tasks:
    def __init__(self, client, options):
        self.client = client
        self.url = tasks_url(options["api_base"])
        self.key = options.get("api_key")
        if not self.key:
            raise _invalid("Missing task API key")

    async def request(self, path="", files=None):
        response = await self.client.request(
            "POST" if files else "GET",
            self.url + path,
            headers={"X-Card-Key": self.key},
            files=files,
        )
        if not response.is_success:
            raise litellm.APIError(
                status_code=response.status_code,
                message=response.text.replace(self.key, "***")[:500],
                llm_provider="openai",
                model="",
            )
        body = response.json()
        if body.get("success") is not True or not isinstance(body.get("data"), dict):
            raise ValueError("Invalid task response")
        return body["data"]

    async def read(self, path):
        # Other requests can share this card. Only repeat the rate-limited GET.
        for attempt in range(3):
            try:
                return await self.request(path)
            except litellm.APIError as error:
                if error.status_code != 429 or attempt == 2:
                    raise
                await asyncio.sleep(3 + attempt)

    async def result(self, task_id, url_only=False):
        info = await self.read("/" + task_id + "/file-url")
        url = info["url"]
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username:
            raise ValueError("Invalid task result URL")
        if url_only:
            return url
        async with httpx.AsyncClient(
            timeout=600, trust_env=False, follow_redirects=True
        ) as client:
            media = await client.get(
                url + ("&" if parsed.query else "?") + "download=1"
            )
        if not media.is_success or not media.content:
            raise ValueError(f"Task media download failed ({media.status_code})")
        return media.content


def _video(task_id, task, model, seconds=None):
    video = VideoObject(
        id=task_id,
        object="video",
        model=model,
        status=_STATUS[task["status"]],
        progress=task.get("progress"),
        seconds=str(seconds) if seconds else None,
        error={"message": task["error"]} if task.get("error") else None,
    )
    video.hidden_params["custom_llm_provider"] = "openai"
    return video


async def dispatch(operation, **options):
    model = str(options.get("model") or "").removeprefix("openai/")
    timeout = options.get("timeout") or 600
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        api = Tasks(client, options)
        if operation in ("avideo_status", "avideo_content"):
            task_id = _id(extract_original_video_id(options["video_id"]))
            if operation == "avideo_content":
                return await api.result(task_id)
            return _video(task_id, await api.read("/" + task_id), model)
        image = operation.startswith("aimage")
        fields = _fields(model, options["prompt"], options, image)
        parts = {k: (None, str(v)) for k, v in fields.items()}
        upload_args = {**(options.get("extra_body") or {}), **options}
        parts.update(_files(model, upload_args))
        task = await api.request(files=parts)
        task_id = _id(task["task_id"])
        if not image:
            return _video(task_id, task, model, fields.get("duration"))
        async with asyncio.timeout(
            timeout if isinstance(timeout, (float, int)) else timeout.read
        ):
            while _STATUS[task["status"]] in ("queued", "in_progress"):
                await asyncio.sleep(3)
                task = await api.read("/" + task_id)
            if task["status"] == "failed":
                raise ValueError(task.get("error") or "Image generation failed")
            if options.get("response_format") == "url":
                item = {"url": await api.result(task_id, True)}
            else:
                raw = await api.result(task_id)
                item = {"b64_json": base64.b64encode(raw).decode("ascii")}
            return ImageResponse(created=int(time.time()), data=[item])
