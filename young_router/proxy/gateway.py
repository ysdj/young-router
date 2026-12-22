"""The LiteLLM app plus the provider-side endpoints this app serves itself.

Codex derives a provider-relative route for standalone web search
(``{base_url}/alpha/search``) and calls it on whichever gateway the client
points at.  LiteLLM answers every unknown path with 404, so the route is added
to its own app object *before* uvicorn imports it -- the app keeps its own
lifespan, middleware and startup, which a mounted sub-application would lose.

Keep this module import-only: the launcher preloads it in the forkserver, so
everything it imports is imported once for every worker.
"""

import gc
import os


def _load_app():
    # The preloader constructs thousands of long-lived models and routes.
    # Avoid repeatedly scanning the growing object graph during this import.
    thresholds = gc.get_threshold()
    try:
        if os.environ.get("YOUNG_ROUTER_CONTAINER_LISTEN_SOCKET") == "1":
            gc.set_threshold(50_000, 30, 30)
        from litellm.proxy.proxy_server import app
        return app
    finally:
        gc.set_threshold(*thresholds)


app = _load_app()

from . import agent_listing as _agent_listing
from . import antigravity as _antigravity
from . import audio_generation_endpoint as _audio_generation_endpoint
from . import claude_desktop_listing as _claude_desktop_listing
from . import image_context_endpoint as _image_context_endpoint
from . import local_listing_key as _local_listing_key
from . import reasoning_capability as _reasoning_capability
from . import route_miss as _route_miss
from . import web_forward as _web_forward
from .search_endpoint import register as _register_search_endpoint

_register_search_endpoint(app)
# A request no route matched is still this app's answer: LiteLLM's FastAPI
# leaves Starlette's ``{"detail":"Not Found"}`` there, which names no path and
# no cause, and a base URL one ``/v1`` too long is then invisible to the person
# who can fix it.  The router's not-found hook is after the routes, the
# trailing-slash redirect and the 405, so only a real miss lands here.
_route_miss.register(app)
# The page and the settings API live on Core, but on the port a person types:
# this listener forwards `/ui` and `/ipc` to the Core that started it, so one
# address serves the app and the router.  Registered after everything else so
# it is the outermost middleware and sees `/ui` before LiteLLM's own mount.
_web_forward.register(app)
# A person on this machine may read a model listing without a key; nothing else
# becomes keyless, and a published proxy keeps its 401 for remote callers.
_local_listing_key.register(app)
# Claude Desktop's own discovery reads the alias view this app publishes; the
# marker lives on the app so the listing builder can tell that request from
# every other client's /v1/models read.
_claude_desktop_listing.register(app)
_claude_desktop_listing.install_patch()
# Antigravity's Enterprise Gateway reads its picker catalog as another
# envelope over the same authenticated listing.  Registered after the Claude
# view so it is the outermost rewrite: it sees the answer LiteLLM already
# authorised, including a keyless localhost discovery that
# ``local_listing_key`` supplied the master key for.
_antigravity.register(app)
# Agent clients read model lists to fill a conversation picker; an image, video
# or audio generator holds no conversation, so these lists omit those routes while
# the runtime switch stays on.  Registered after Antigravity so it sees the
# final shape every list endpoint publishes.
_agent_listing.register(app)
# The fetch tool of the image-context pass, when this host has to serve it
# itself: a gateway whose client is elsewhere has no configuration file to edit.
_image_context_endpoint.register(app)
_audio_generation_endpoint.register(app)
_reasoning_capability.register()
