from __future__ import annotations

from .. import claude_aliases as _claude_aliases_module
from . import anthropic_non_stream as _anthropic_non_stream_module
from . import audio_input as _audio_input_module
from . import antigravity as _antigravity_module
from . import image_generation as _image_generation_module
from . import generation_tools
from . import image_context as _image_context_module
from . import image_inputs as _image_inputs_module
from . import images_wire_bridge as _images_wire_bridge_module
from . import messages_web_search as _messages_web_search_module
from . import codex_contract as _codex_contract_module
from . import codex_message_phase as _codex_message_phase_module
from . import codex_workspace as _codex_workspace_module
from . import context_window as _context_window_module
from . import responses_fragments as _responses_fragments_module
from . import responses_output as _responses_output_module
from . import responses_request as _responses_request_module
from . import codex_fast_tier as _codex_fast_tier_module
from . import responses_execution as _responses_execution_module
from . import responses_surfaces as _responses_surfaces_module
from . import tool_history as _tool_history_module
from . import tool_result_images as _tool_result_images_module
from . import web_search_native as _web_search_native_module
from . import reasoning as _reasoning_module
from . import routing as _routing_module
from . import client_fingerprint as _client_fingerprint_module
from . import state as _state_module
from . import patches as _patches_module
from . import streaming as _streaming_module
from . import system_prompt_guard as _system_prompt_guard_module
from . import tools as _tools_module
from . import trace as _trace_module


from .base import (
    Any,
    AsyncIterator,
    CustomLogger,
    Dict,
    List,
    Optional,
    _TERMINAL_FAILURE_REQUEST_KEY,
    _without_internal_request_keys,
    asyncio,
)



class YoungRouterHook(CustomLogger):
    @staticmethod
    def _late_terminal_callback_outcome(kwargs: Optional[dict]) -> Optional[str]:
        """Return the terminal outcome when this callback belongs to an old hop."""

        if not isinstance(kwargs, dict):
            return None
        request_ids: list[str] = []
        for request_id in (
            _routing_module._trace_request_id(kwargs),
            _routing_module._pending_request_log_id_from_marker(
                _routing_module._selected_deployment_marker_from_box()
            ),
        ):
            if isinstance(request_id, str) and request_id.strip() and request_id not in request_ids:
                request_ids.append(request_id.strip())
        if not request_ids:
            return None
        deployment_id = _routing_module._deployment_id_from_request(kwargs)
        call_id = _routing_module._litellm_call_id(kwargs)
        for request_id in request_ids:
            outcome = _state_module._terminal_attempt_outcome(
                request_id,
                deployment_id,
                call_id,
            )
            if outcome:
                return outcome
        return None

    async def async_pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: dict,
        call_type: Any,
    ) -> Optional[dict]:
        """Record what the replay carries before LiteLLM counts it.

        The replay reaches the upstream as the client sent it, except for the
        repairs below -- pairing a cut tool history and lifting a picture out of
        a ``tool_result``.  Both are shape repairs the client's own data already
        supports, and both have to happen before a deployment is chosen.  The
        image-context pass that decides which images go out runs later, in
        ``async_pre_call_deployment_hook``, with every other adaptation.
        """

        if not isinstance(data, dict):
            return None

        def guard_system_prompt(result: Optional[dict]) -> Optional[dict]:
            candidate = result if isinstance(result, dict) else data
            prepared = _system_prompt_guard_module.prepare_deployment_call(
                candidate,
                call_type,
            )
            return prepared if prepared is not None else result

        # Claude Desktop's picker can only offer ids that read as an Anthropic
        # model, so this app hands it a derived alias and keeps the real public
        # name behind it (``claude_aliases``).  This hook is the only place that
        # runs before deployment selection, so the alias has to become the
        # public name here or the router refuses it as an unknown model.
        _claude_aliases_module.rewrite_request_model(data)
        # Antigravity's picker sends a reasoning variant as ``<public>:<high>``.
        # The suffix is not a route name; split it here, beside the Claude alias
        # rewrite, so deployment selection sees the public name and the route's
        # own reasoning mapping sees the level.  The body this hook hands back
        # must be the rewritten one: a later pass that changes nothing returns
        # ``rewritten``, and leaving it ``None`` would hand LiteLLM the original
        # suffixed model.
        rewritten = None
        _antigravity_model = _antigravity_module.rewrite_request_model(data)
        if _antigravity_model is not None:
            data = _antigravity_model
            rewritten = data
        # Both passes need the original tool-media positions, before any system
        # guidance is prepended. Image retirement replaces parts in place.
        antigravity_images = _image_context_module._with_antigravity_image_context(data)
        if antigravity_images is not None:
            data = antigravity_images
            rewritten = data
        plan = _antigravity_module.continue_open_plan(data)
        if plan is not None:
            data = plan
            rewritten = data
        media = await generation_tools.expose(data, call_type, user_api_key_dict)
        if media is not None:
            data = rewritten = media
        # This hook runs once per client turn, before any deployment is chosen,
        # so it is where the turn gets the identifier its hops share.  A model's
        # concurrency cap is counted per turn: the hop that advances to a peer
        # takes the peer's slot and gives the first route's back, never holding
        # two for one request.
        _routing_module._ensure_attempt_lease_id(data)
        _streaming_module._head_hedge_request_names(data)
        # Both wires validate the same invariant: a tool result belongs to a
        # call that is still in the history, and a call is answered before the
        # next turn starts.  A thread whose turn was cut replays one half of a
        # pair, and the route refuses the whole body (``400 orphaned tool_result
        # in conversation history``, ``工具记录不完整``, ``No tool call found for
        # function call output``) -- a verdict no resend changes, so the turn
        # ends on "start a new task".  Pairing happens here, before a deployment
        # is chosen, so every wire, bridge and hop sees the same replay.  It is
        # not a reason to stop: the passes below still apply to the paired body.
        #: What this hook hands back when nothing below shortens the body.  It
        #: starts as "the client's own replay" and is replaced by whichever
        #: earlier pass rewrote it, so a later pass never returns the body an
        #: earlier one replaced.  ``return paired`` did exactly that: the
        #: picture lift ran, logged its five pictures, and the hook then handed
        #: the original body back.
        paired = _tool_history_module.paired_request(data)
        if paired is not None:
            data = paired
            rewritten = paired
        # A picture inside a tool result is a shape the client's wire allows and
        # an OpenAI-compatible upstream cannot read: the bridge serialises it as
        # a data URL and the upstream tokenizes the base64 as prose.  Measured
        # on the live relay, the same 473 KB image cost 327,716 prompt tokens
        # inside a result and 1,053 as an ordinary image part -- and only in the
        # second shape could the model see it.  Lifting the pictures out is what
        # makes a figure cost a figure, so it runs before the size passes below
        # price the body (see ``tool_result_images``).
        promoted = _tool_result_images_module.promoted_tool_result_images(data)
        if promoted is not None:
            data = promoted
            rewritten = promoted
        if not _responses_request_module._request_is_responses_api(data):
            # Claude Code's ``WebSearch`` is a second Messages request whose
            # only job is one stated query (see ``messages_web_search``).  The
            # search has to run before the deployment is chosen: the body that
            # reaches the model is the one this pass rewrites, and the marker
            # it leaves is how the answer gets the blocks the client reads.
            searched = await _messages_web_search_module.prepare(data)
            if searched is not None:
                data = searched
                rewritten = searched
            # Messages replays the same history and meets the same cap.  The
            # route refuses an oversized prompt with a plain 400, and on its
            # streaming path the same refusal arrives as an
            # ``upstream_error`` frame that reads "Upstream access forbidden" --
            # so a thread one message past the cap retries forever and never
            # learns why.  Shortening here is the only place that runs before
            # the request is spent, and it leaves the shape of the replay
            # alone (see ``context_window``).
            fitted_messages = _context_window_module.apply(data)
            if fitted_messages is not None:
                # The shrink drops whole turns, and a turn it drops can be the
                # one that carried a call whose answer is still in the replay.
                # Pairing ran on the body before that, so the answer is now an
                # orphan the wire refuses -- ``messages.22.content.5:
                # unexpected `tool_use_id` found in `tool_result` blocks`` on a
                # 1279-item body the pass had cut to 133.  Pairing again on
                # what the shrink produced is the only place that sees the
                # result and the call that is left.
                repaired = _tool_history_module.paired_request(fitted_messages)
                result = repaired if repaired is not None else fitted_messages
                return guard_system_prompt(result)
            return guard_system_prompt(rewritten)
        # A fallback model can replay one exact lifecycle JSON transcript as
        # ordinary assistant text. Resolve only its single declared lifecycle
        # name before deployment selection, so the provider receives a real
        # named tool choice; never copy its parameters into an executable item.
        if _codex_contract_module._is_codex_responses_request(data):
            trailing_progress = (
                _responses_request_module._codex_replay_trailing_progress_messages(
                    data
                )
            )
            textual_choice = _codex_contract_module._codex_textual_lifecycle_tool_choice(
                data
            )
            lifecycle_choice = _codex_contract_module.required_tool_call_choice(data)
            effective_choice = (
                textual_choice
                if textual_choice is not None
                and lifecycle_choice in (None, "required")
                else lifecycle_choice
            )
            if (
                trailing_progress >= _codex_contract_module._CODEX_PROGRESS_LOOP_MESSAGES
                and effective_choice is not None
                and data.get("tool_choice") in (None, "auto")
            ):
                data = _codex_contract_module._with_injected_tool_choice(
                    data,
                    (
                        {"type": "function", "name": effective_choice}
                        if effective_choice != "required"
                        else "required"
                    ),
                )
                rewritten = data
                _trace_module._request_route_trace(
                    "codex_textual_lifecycle_choice_predeployment",
                    data,
                    choice=effective_choice,
                    trailing_progress_messages=trailing_progress,
                )
        # Record this before any bridge or surface adapter rewrites the input:
        # a Chat-shaped route replays this history as messages and the answer it
        # returns covers the whole restored context.
        _routing_module._remember_restored_reasoning_replay(
            data,
            _responses_execution_module._chat_bridge_reasoning_included(data),
        )
        # This hook is the only place that runs before deployment selection, and
        # deployment selection is what refuses an oversized replay outright
        # ("no models have context window large enough for this call").
        # Shortening has to happen here or not at all: afterwards the refusal
        # exists and Codex has already told the user to start a new thread.
        fitted = _context_window_module.apply(data)
        if fitted is not None:
            # Same reason as the Messages branch above: the shrink can leave a
            # result whose call it dropped, and pairing has already run.
            repaired = _tool_history_module.paired_request(fitted)
            result = repaired if repaired is not None else fitted
            return guard_system_prompt(result)
        return guard_system_prompt(rewritten)

    def _record_recent_request_started(self, kwargs: Dict[str, Any]) -> None:
        """Publish a bounded progress row before the upstream call begins."""
        if _images_wire_bridge_module._is_inner_bridge_call(kwargs):
            # The Images bridge's own conversation call is the transport of an
            # attempt this row already belongs to: it is not a second turn, and
            # its terminal callbacks are suppressed below, so a row for it
            # would never be closed.
            return
        record = _routing_module._request_log_record("pending", kwargs)
        # The row states when *this attempt* started, not when the turn did.
        # Hops of one turn share a request id, and a retry that copied the
        # turn's start sorted before the failure that caused it while its own
        # stale window was already half spent; ``started_at`` keeps the turn's
        # start for the reader that wants the whole turn's age.
        record["ts"] = _state_module._utc_now_iso()
        # A request id is the join key used when later success/failure/stream
        # callbacks replace this progress row.  Do not emit an unjoinable
        # pending row that would remain as a duplicate legacy request entry.
        if record.get("request_id"):
            # A new attempt under this request id means the previous one is
            # over.  If the router recorded that refusal, that is the row it
            # gets now: nothing else would ever write it (no callback follows a
            # stream that failed after it started).
            _state_module._close_abandoned_recent_request(record["request_id"])
            if _state_module._append_recent_request(record) is not None:
                # Pin this row on the selected route marker so the stream that
                # carries the attempt can refresh it, and close it if the
                # attempt ends without any terminal callback (client
                # disconnect, failover teardown, worker exit).
                _routing_module._remember_pending_request_log_id(
                    record.get("request_id")
                )
                _state_module._schedule_recent_request_settlement(record)

    async def async_log_success_event(
        self,
        kwargs: dict,
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        if _routing_module._is_codex_compaction_capability_probe(kwargs):
            return
        # A whole-body turn bridged through ``stream: true`` already logs the
        # assembled answer's own row; the inner deployment call is a transport
        # detail, not a second turn.
        if _anthropic_non_stream_module._is_inner_bridge_call(kwargs):
            return
        if _images_wire_bridge_module._is_inner_bridge_call(kwargs):
            # The Images bridge's own conversation call: the attempt that owns
            # it writes the one row, and the picture it returns is that row's
            # answer.
            return
        # Every turn ends here, whichever shape carried it -- a streaming body
        # that finished, a non-streaming answer, a Responses call LiteLLM serves
        # as a fake stream.  The slot this turn claimed is not in flight any
        # more; without this it stayed counted until the lease aged out (two
        # hours), and enough of them parked the whole route.  Releasing is a
        # no-op for a turn that holds nothing (a listing, a health read).
        _routing_module._release_request_concurrency_slots(kwargs, deployment_only=True)
        if self._late_terminal_callback_outcome(kwargs) is not None:
            # Timeout/failover/cancellation already settled this attempt. The
            # transport can still invoke its normal-close callback, but that
            # close is not a second client-visible answer and must not clear the
            # route's failure state.
            return
        # A model-list or health read is not a turn: it selects no route, so the
        # row it would add has no model, cost, or usage.  See
        # ``_is_local_control_plane_read``.
        if _routing_module._is_local_control_plane_read(kwargs):
            return
        streaming = kwargs.get("stream") is True
        completed_stream = (
            "async_complete_streaming_response" in kwargs
            or _streaming_module._responses_stream_chunk_is_completed(response_obj)
        )
        # The transport said this turn's HTTP body closed normally -- but the
        # body was a ``response.failed`` this proxy built, because the route cut
        # the turn.  Reading that as a delivered answer logged a success row and
        # cleared the cooldown the same attempt had just earned, 0.4 s later
        # (live 2026-11-19 on the gateway), so the next replay selected the
        # route that had just cut one.  The terminal that ends the client's turn
        # decides this, not the shape of the close.
        terminal_failure = None
        if isinstance(kwargs, dict):
            terminal_failure = kwargs.get(_TERMINAL_FAILURE_REQUEST_KEY)
        if terminal_failure is None:
            # This callback receives a copy of the request that never carried
            # the flag above; the turn's verdict is held under its request
            # identifiers so that both copies can find it.
            terminal_failure = _routing_module._peek_terminal_failure_for_request(
                kwargs
            )
        # The reader closed this turn before the attempt reported.  The
        # cancellation path wrote the row's real ending; the transport's
        # normal close is not a delivery for it, and a charge the cancellation
        # path recorded for a stalled primary is not a second row either.
        # Clearing the route's failure count here would turn every abandoned
        # slow turn into a fresh start for the route that caused it (live
        # 2026-12-10 03:31: the order-0 gemini route produced no head for
        # 39 s, the reader left, and its success callback cleared the count).
        if _state_module._request_was_client_cancelled(
            _routing_module._trace_request_id(kwargs)
        ) or _state_module._request_was_client_cancelled(
            _routing_module._litellm_call_id(kwargs)
        ):
            return
        if terminal_failure is not None:
            # A fallback attempt shares the turn's identifiers with the attempt
            # that failed, so the verdict alone cannot say which callback it
            # belongs to.  The call id usually can: a retry -- on this route or
            # another -- allocates a new one, and its success must leave the
            # verdict (and the cooldown the failed route just earned) for that
            # attempt's own callback.  It is not proof on its own, though: a
            # dispatch built from this turn's copies carries the turn's call id
            # in its metadata, so two attempts of one turn can present the same
            # id.  The route the verdict names is the stronger fact -- a close
            # logged for a different deployment did not serve that failure, and
            # a delivered answer is not retroactively that route's ending
            # (live 2026-12-10 10:49: the sibling's 402 was stamped on the
            # youyangai answer that had just delivered 475k tokens).  Without
            # this split the failed attempt's own success callback -- the
            # transport closed normally because the proxy turned the failure
            # into a fallback -- cleared the cooldown 60 ms later, and the dead
            # route stayed first.
            failed_deployment_id = getattr(
                terminal_failure, "failed_deployment_id", None
            )
            served_deployment_id = _routing_module._deployment_id_from_request(
                kwargs
            )
            failed_call_id = getattr(
                terminal_failure,
                _routing_module._FAILED_ATTEMPT_CALL_ID_ATTR,
                None,
            )
            served_call_id = _routing_module._litellm_call_id(kwargs)
            different_call = (
                isinstance(failed_call_id, str)
                and failed_call_id.strip()
                and isinstance(served_call_id, str)
                and served_call_id.strip()
                and failed_call_id.strip() != served_call_id.strip()
            )
            different_deployment = (
                isinstance(failed_deployment_id, str)
                and failed_deployment_id.strip()
                and isinstance(served_deployment_id, str)
                and served_deployment_id.strip()
                and failed_deployment_id.strip() != served_deployment_id.strip()
            )
            if different_call or different_deployment:
                if isinstance(kwargs, dict):
                    kwargs.pop(_TERMINAL_FAILURE_REQUEST_KEY, None)
                terminal_failure = None
            else:
                if isinstance(kwargs, dict):
                    kwargs.pop(_TERMINAL_FAILURE_REQUEST_KEY, None)
                _routing_module._take_terminal_failure_for_request(kwargs)
        if terminal_failure is not None:
            if _routing_module._is_local_shutdown_exception(terminal_failure):
                # This worker's own retirement cut the turn, and the stop the
                # client was handed says so.  That is neither a delivered answer
                # nor a route failure: the row is closed as a worker handover
                # (``worker_reload``), not as the success the transport's normal
                # close would otherwise write and not as a service restart the
                # still-serving proxy never performed.  Live 2026-11-20 15:11 the
                # reference install logged 成功 for a Cherry Studio chat turn
                # this exact retirement had cut with ``router_restarting``, and
                # ``deployment_success`` cleared the route's failure count 0.3 s
                # later.
                _close_request_row_for_worker_handover(kwargs)
                return
            previous_exception = kwargs.get("exception")
            if not isinstance(previous_exception, Exception):
                kwargs["exception"] = terminal_failure
            try:
                _trace_codex_fast_tier_result(
                    kwargs, response_obj, outcome="failure"
                )
                _state_module._append_recent_request(
                    _routing_module._request_log_record(
                        "failure", kwargs, response_obj, start_time, end_time
                    )
                )
            finally:
                if previous_exception is None:
                    kwargs.pop("exception", None)
                else:
                    kwargs["exception"] = previous_exception
            return
        _trace_codex_fast_tier_result(kwargs, response_obj, outcome="success")
        # A completed stream is a delivered answer: it clears the route's
        # failure count exactly like a whole-body success.  Only the stream's
        # start is not evidence -- the attempt may still fail after the first
        # frame -- so a turn that is still streaming does not clear here.
        if not streaming or completed_stream:
            _routing_module._record_deployment_success_for_cooldown(kwargs)
        status = "stream" if streaming and not completed_stream else "success"
        _state_module._append_recent_request(
            _routing_module._request_log_record(status, kwargs, response_obj, start_time, end_time)
        )

    async def async_log_failure_event(
        self,
        kwargs: dict,
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        if _routing_module._is_codex_compaction_capability_probe(kwargs):
            return
        if _images_wire_bridge_module._is_inner_bridge_call(kwargs):
            # The bridge's own conversation call failed, which is the attempt's
            # failure too -- but the attempt reports it once, in its own words.
            return
        # A bridged deployment call that failed is the client's failure too:
        # its success is suppressed (the assembled answer logs once), but its
        # failure is the only evidence of why the whole-body turn ended.  When
        # this was skipped the request stayed 发送中 in the log while the client
        # was already retrying -- the retry loop had no row to explain it.
        # A client-facing failure callback may also run; a second failure row
        # is honest duplication, a missing one is a lie.
        # A failed turn has no attempt in flight either; its slot goes back the
        # moment the failure is known, not when the lease expires.  A streaming
        # turn is no exception: a recovery round claims the slot its next
        # attempt needs, and the stream releases again when the body ends.
        _routing_module._release_request_concurrency_slots(kwargs, deployment_only=True)
        if self._late_terminal_callback_outcome(kwargs) is not None:
            return
        # A listing or health read that failed never became a turn.  Left
        # logged, every ``/v1/models`` read a client or this app's own
        # client-model loop made while a worker was still loading its key became
        # a 本机网关拒绝密钥 row -- hundreds of them, all reading as failures of
        # requests nobody made.  A key a client cannot use still shows on the
        # turn it sends.
        if _routing_module._is_local_control_plane_read(kwargs):
            return
        _trace_codex_fast_tier_result(kwargs, response_obj, outcome="failure")
        if _routing_module._should_suppress_recent_failure_log(kwargs, response_obj):
            return
        if _routing_module._hold_queued_request_row(kwargs, response_obj):
            return
        _state_module._append_recent_request(
            _routing_module._request_log_record("failure", kwargs, response_obj, start_time, end_time)
        )

    async def async_log_stream_event(
        self,
        kwargs: dict,
        response_obj: Any,
        start_time: Any,
        end_time: Any,
    ) -> None:
        if _routing_module._is_codex_compaction_capability_probe(kwargs):
            return
        if _anthropic_non_stream_module._is_inner_bridge_call(kwargs):
            return
        if _images_wire_bridge_module._is_inner_bridge_call(kwargs):
            return
        if _routing_module._is_local_control_plane_read(kwargs):
            return
        if self._late_terminal_callback_outcome(kwargs) is not None:
            _routing_module._release_request_concurrency_slots(kwargs, deployment_only=True)
            return
        failed = _codex_fast_tier_module._response_indicates_failure(response_obj)
        completed = _streaming_module._responses_stream_chunk_is_completed(
            response_obj
        ) or _streaming_module._stream_chunk_is_native_terminal(response_obj)
        if failed:
            _trace_codex_fast_tier_result(kwargs, response_obj, outcome="stream_failure")
        elif completed:
            _trace_codex_fast_tier_result(kwargs, response_obj, outcome="stream_completed")
        if completed:
            _routing_module._record_deployment_success_for_cooldown(kwargs)
        status = "failure" if failed else "success" if completed else "stream"
        _state_module._append_recent_request(
            _routing_module._request_log_record(status, kwargs, response_obj, start_time, end_time)
        )

    async def async_pre_call_deployment_hook(
        self,
        kwargs: Dict[str, Any],
        call_type: Any,
    ) -> Optional[dict]:
        is_compaction_capability_probe = (
            _routing_module._is_codex_compaction_capability_probe(kwargs)
        )
        if not is_compaction_capability_probe:
            _routing_module._record_request_started_time(kwargs)
            self._record_recent_request_started(kwargs)
        modified_kwargs = kwargs
        changed = False
        for update_request in (
            _codex_fast_tier_module._with_codex_fast_default_service_tier,
            _reasoning_module._with_model_reasoning_mapping,
            _reasoning_module._with_model_reasoning_parameter_support,
            _routing_module._without_context_sized_output_budget,
            _responses_request_module._with_dsh_messages_plaintext_content_restored,
            _responses_request_module._with_plaintext_agent_message_content_restored,
            _responses_request_module._with_agent_message_items_as_messages,
            _responses_request_module._with_codex_function_call_arguments_repaired,
            _responses_request_module._with_codex_function_call_output_text,
            _responses_request_module._with_replayed_reasoning_placeholders_removed,
            _responses_request_module._with_historical_reasoning_notes_removed,
            _responses_request_module._with_replayed_tool_control_transcripts_removed,
            *(_image_context_module.CODEX_IMAGE_CONTEXT_REQUEST_STEPS),
            *(_image_context_module.CLAUDE_IMAGE_CONTEXT_REQUEST_STEPS),
            _responses_request_module._with_internal_litellm_metadata,
            _responses_request_module._with_mcp_auto_approval,
            _responses_request_module._with_codex_openrouter_native_web_search_tool,
            *_codex_contract_module.CODEX_CONTRACT_REQUEST_STEPS,
            _responses_request_module._with_empty_tool_controls_removed,
            _responses_request_module._with_codex_compaction_controls,
            _responses_surfaces_module._with_responses_native_tool_output_images,
            _responses_request_module._with_responses_native_extra_body,
            _responses_request_module._without_rejected_reasoning,
            _responses_request_module._with_responses_headers,
            _responses_request_module._with_streaming_plaintext_headers,
            _responses_request_module._with_stream_request_timeout,
            _responses_request_module._with_incoming_user_agent_header,
            _responses_request_module._with_owned_user_agent_header,
            _responses_request_module._with_browser_compatible_headers,
        ):
            image_budget_before = None
            image_budget_event = None
            if update_request in (
                _image_context_module._with_codex_image_context,
                _image_context_module._with_claude_image_context,
            ):
                image_budget_before = _image_inputs_module._image_input_budget(modified_kwargs)
                image_budget_event = (
                    "claude_image_context"
                    if update_request is _image_context_module._with_claude_image_context
                    else "codex_image_context"
                )
            updated_kwargs = update_request(modified_kwargs)
            if image_budget_before is not None:
                _trace_module._route_trace(
                    image_budget_event,
                    request_id=_routing_module._trace_request_id(modified_kwargs),
                    session=_routing_module._trace_session_context(modified_kwargs),
                    changed=updated_kwargs is not None,
                    before=image_budget_before,
                    after=_image_inputs_module._image_input_budget(
                        updated_kwargs if updated_kwargs is not None else modified_kwargs
                    ),
                )
            if updated_kwargs is None:
                continue
            modified_kwargs = updated_kwargs
            changed = True
            if update_request is _codex_fast_tier_module._with_codex_fast_default_service_tier:
                _trace_codex_fast_tier_injected(modified_kwargs)
        native_client_tool_kwargs = (
            _responses_surfaces_module._with_responses_native_client_tool_passthrough(
                modified_kwargs
            )
        )
        if native_client_tool_kwargs is not None:
            modified_kwargs = native_client_tool_kwargs
            changed = True
        if not is_compaction_capability_probe:
            await _routing_module._ensure_codex_compaction_capability(modified_kwargs)
        # A route that refused an earlier turn because it only serves one client
        # family is asked again with that client's marks.  The mark is per route
        # and expires, and it is the only place this proxy adds an identity the
        # caller did not send: a route earns it by refusing first.
        fingerprint_kwargs = _client_fingerprint_module.with_marks(
            modified_kwargs,
            anthropic_wire=_call_type_is_anthropic_messages(call_type),
        )
        if fingerprint_kwargs is not None:
            modified_kwargs = fingerprint_kwargs
            changed = True
        system_prompt_kwargs = _system_prompt_guard_module.prepare_deployment_call(
            modified_kwargs,
            call_type,
        )
        if system_prompt_kwargs is not None:
            modified_kwargs = system_prompt_kwargs
            changed = True
        # Last stop before the provider: this proxy's own routing keys must not
        # reach a payload validator.  The Anthropic adapter rejects unknown
        # fields outright, and these ride along on exactly the fallback path
        # that most needs to keep working.
        stripped_kwargs = _without_internal_request_keys(modified_kwargs)
        if stripped_kwargs is not None:
            return stripped_kwargs
        return modified_kwargs if changed else None
    async def async_filter_deployments(
        self,
        model: str,
        healthy_deployments: List[dict],
        messages: Optional[List[Dict[str, Any]]],
        request_kwargs: Optional[dict] = None,
        parent_otel_span: Any = None,
    ) -> List[dict]:
        try:
            original_deployments = healthy_deployments
            candidate_deployments = _responses_request_module._with_retry_target_constraints(
                healthy_deployments,
                request_kwargs,
            )
            after_constraints = candidate_deployments
            if (
                candidate_deployments
                and _audio_input_module.has_audio(request_kwargs)
                and _audio_input_module.codex_audio_replay_without_old_previews(request_kwargs) is None
            ):
                blocked = _audio_input_module.blocked_deployments(request_kwargs)
                if blocked:
                    remaining = [
                        deployment for deployment in candidate_deployments
                        if _responses_request_module._deployment_id(deployment) not in blocked
                    ]
                    if len(remaining) != len(candidate_deployments):
                        _trace_module._request_route_trace(
                            "audio_input_deployments_skipped",
                            request_kwargs,
                            model_group=model,
                            deployment_ids=sorted(
                                _responses_request_module._deployment_id(deployment)
                                for deployment in candidate_deployments
                                if _responses_request_module._deployment_id(deployment) in blocked
                            ),
                        )
                    candidate_deployments = remaining
            # A route this process never received an address for is not a route
            # it can serve.  Narrowed before the cooldown is consulted, so a
            # worker this host never staged can neither be selected nor parked
            # on evidence from a refusal that was never about it; its only other
            # life is a full round trip that ends in the provider's own
            # "Missing credentials".
            (
                candidate_deployments,
                unresolved_address_deployments,
                unresolved_address_filtered,
            ) = _routing_module._with_resolvable_deployment_addresses(
                candidate_deployments
            )
            after_addresses = candidate_deployments
            candidate_deployments, cooldown_deployments, cooldown_filtered = (
                _routing_module._with_active_deployment_cooldowns(
                    candidate_deployments,
                    request_kwargs=request_kwargs,
                )
            )
            after_cooldown = candidate_deployments
            responses_image_input_filtered = False
            # A route at its concurrency cap can serve nothing, so it leaves the
            # candidate pool exactly as a cooled route does.  The cap is per
            # route, and the group is only narrowed while a free route remains:
            # a group whose every route is full keeps its pool, because a single
            # route's model group has nowhere else to go -- that attempt is told
            # its limit was reached after the request is routed, and another hop
            # is never invented for it.
            # A route at its concurrency cap is busy, not broken.  When the
            # whole group is at its cap, the recovery round queues the turn here
            # and serves it as soon as a running request finishes; refusing it
            # was the only answer a client could complete with a retry against
            # the same full pool, which is what made one at-cap group look like
            # an outage.  Only that round may wait -- an ordinary attempt returns
            # at once and is refused, which is what hands the turn to the round
            # that can wait while the client still receives keepalives.
            concurrency_saturated: list[dict[str, Any]] = []
            concurrency_filtered = False
            if candidate_deployments:
                (
                    concurrency_available,
                    concurrency_saturated,
                    concurrency_filtered,
                ) = _routing_module._with_active_model_concurrency(
                    candidate_deployments,
                    request_kwargs=request_kwargs,
                )
                if not concurrency_available and concurrency_saturated:
                    concurrency_available = (
                        await _routing_module._await_model_concurrency_slot(
                            candidate_deployments,
                            request_kwargs=request_kwargs,
                        )
                    )
                if concurrency_available:
                    candidate_deployments = concurrency_available
                else:
                    concurrency_filtered = False

            has_image_generation_tool = _tools_module._request_has_image_generation_tool(request_kwargs)
            image_tool_unsupported_deployments: list[dict[str, Any]] = []
            image_tool_unsupported_filtered = False

            if has_image_generation_tool:
                (
                    candidate_deployments,
                    image_tool_unsupported_deployments,
                    image_tool_unsupported_filtered,
                ) = _routing_module._with_active_image_generation_tool_unsupported(
                    candidate_deployments,
                    request_kwargs=request_kwargs,
                )

            if (
                not has_image_generation_tool
                and _image_inputs_module._request_has_image_input(request_kwargs)
                and _responses_request_module._request_is_responses_api(request_kwargs)
            ):
                responses_image_safe = [
                    deployment
                    for deployment in candidate_deployments
                    if _image_inputs_module._deployment_allows_responses_image_input(deployment)
                ]
                responses_image_input_filtered = len(responses_image_safe) < len(
                    candidate_deployments
                )
                candidate_deployments = responses_image_safe or candidate_deployments

            (
                candidate_deployments,
                session_affinity_deployment_id,
                session_affinity_applied,
            ) = _routing_module._with_session_deployment_affinity(
                candidate_deployments,
                request_kwargs,
                model,
            )

            # A live head hedge of this turn is already prefilling these bytes
            # on its own route.  Handing that deployment to another attempt is
            # not a second chance for the turn, it is the same prefill bought
            # twice from one upstream account -- and silence on a route looks
            # identical whoever asked, so both copies wait the same time and
            # read the same refusal.  Dropping the last candidate of a target
            # order is what tells the walk to take the next order instead (live
            # 2026-11-26: the order-1 fallback duplicated the hedge's own
            # 50 KB prefill and spent 52 s on it).  The reservation names this
            # turn's routes only, so another turn still sees all of them.
            hedge_reserved_deployments = (
                _streaming_module._live_head_hedge_deployment_ids(request_kwargs)
            )
            if hedge_reserved_deployments:
                candidate_deployments = [
                    deployment
                    for deployment in candidate_deployments
                    if _responses_request_module._deployment_id(deployment)
                    not in hedge_reserved_deployments
                ]

            _trace_module._route_trace(
                "filter_deployments",
                request_id=_routing_module._trace_request_id(request_kwargs),
                session=_routing_module._trace_session_context(request_kwargs),
                model_group=model,
                target_order=_responses_request_module._request_target_order(request_kwargs),
                excluded_deployment_ids=sorted(_responses_request_module._request_excluded_deployment_ids(request_kwargs)),
                hedge_reserved_deployments=sorted(hedge_reserved_deployments),
                has_image_generation_tool=has_image_generation_tool,
                has_web_search_tool=_tools_module._request_has_web_search_tool(request_kwargs),
                has_image_input=_image_inputs_module._request_has_image_input(request_kwargs),
                deployment_cooldown_filtered=cooldown_filtered,
                deployment_cooldown_all_candidates=bool(
                    cooldown_deployments and not after_cooldown
                ),
                deployment_cooldown_deployments=cooldown_deployments,
                unresolved_address_filtered=unresolved_address_filtered,
                unresolved_address_all_candidates=bool(
                    unresolved_address_deployments and not candidate_deployments
                ),
                unresolved_address_deployments=unresolved_address_deployments,
                image_tool_unsupported_filtered=image_tool_unsupported_filtered,
                image_tool_unsupported_all_candidates=bool(
                    image_tool_unsupported_deployments and not candidate_deployments
                ),
                image_tool_unsupported_deployments=image_tool_unsupported_deployments,
                responses_image_input_filtered=responses_image_input_filtered,
                session_affinity_deployment_id=session_affinity_deployment_id,
                session_affinity_applied=session_affinity_applied,
                concurrency_filtered=concurrency_filtered,
                concurrency_all_candidates=bool(
                    concurrency_saturated and not concurrency_filtered
                ),
                concurrency_saturated=concurrency_saturated,
                request_preview=_trace_module._trace_request_preview(request_kwargs, messages=messages),
                request=_trace_module._trace_request_summary(request_kwargs, messages=messages),
                healthy=_routing_module._trace_deployments(original_deployments),
                after_constraints=_routing_module._trace_deployments(after_constraints),
                after_addresses=_routing_module._trace_deployments(after_addresses),
                after_cooldown=_routing_module._trace_deployments(after_cooldown),
                selected_candidates=_routing_module._trace_deployments(candidate_deployments),
            )
            return candidate_deployments
        except Exception as exc:
            _trace_module._route_trace(
                "filter_deployments_error",
                request_id=_routing_module._trace_request_id(request_kwargs),
                session=_routing_module._trace_session_context(request_kwargs),
                model_group=model,
                request_preview=_trace_module._trace_request_preview(request_kwargs, messages=messages),
                request=_trace_module._trace_request_summary(request_kwargs, messages=messages),
                exception=_routing_module._trace_exception(exc),
            )
            return healthy_deployments

    async def async_post_call_success_deployment_hook(
        self,
        request_data: dict,
        response: Any,
        call_type: Any,
    ) -> Optional[Any]:
        if request_data.get("stream") is not True:
            response = await _streaming_module._verify_system_prompt_non_streaming_response(
                response,
                request_data,
            )
            _streaming_module._validate_antigravity_completion([response], request_data)
            _routing_module._record_deployment_success_for_cooldown(request_data)
            # The turn is over, so the slot it claimed is not in flight.  Without
            # this a successful turn held its route's slot until the lease aged
            # out -- two hours of "busy" per turn -- and eight of them parked the
            # whole route: observed live 2026-11-04, two probe turns left two
            # leases behind and every route of the group read as saturated.
            _routing_module._release_request_concurrency_slots(request_data)
        response = _image_inputs_module._sanitize_response_echoed_request_images_for_delivery(response, request_data)
        _web_search_native_module._mark_provider_native_web_search_event(
            request_data, response
        )
        response = _web_search_native_module._sanitize_response_stream_payload(
            response,
            request_data,
        )
        response = _responses_output_module._sanitize_reasoning_wrapper_response(
            response,
            request_data,
        )
        if (
            not _tools_module._request_has_image_generation_tool(request_data)
            or not _image_generation_module._response_should_trigger_image_generation_fallback(response)
        ):
            return response
        if _image_generation_module._response_is_image_generation_policy_refusal(
            response
        ):
            return response
        if not _image_generation_module._request_forces_image_generation_tool(
            request_data
        ):
            payload = _streaming_module._build_forced_image_generation_payload(request_data, stream=False)
            if payload is None:
                raise RuntimeError(
                    "image_generation forced probe payload could not be built"
                )
            fallback_response = await _streaming_module._call_forced_image_generation_payload(
                payload
            )
            if not _image_generation_module._response_should_trigger_image_generation_fallback(
                fallback_response
            ):
                return fallback_response
            if _image_generation_module._response_is_image_generation_policy_refusal(
                fallback_response
            ):
                return fallback_response
        raise _image_generation_module._image_generation_tool_runtime_fallback_exception(
            capability_unsupported=True,
        )

    async def async_post_call_failure_hook(
        self,
        request_data: dict,
        original_exception: Exception,
        user_api_key_dict: Any,
        traceback_str: Optional[str] = None,
    ) -> None:
        _routing_module._mark_image_generation_tool_exhaustion(
            original_exception, request_data
        )
        # A route refusal can end before a deployment callback runs. In that
        # path the turn may own only a queue ticket, so release must also
        # withdraw the ticket or every later request can remain behind it.
        _routing_module._release_request_concurrency_slots(request_data)

    async def async_post_call_success_hook(
        self,
        user_api_key_dict: Any,
        data: dict,
        response: Any,
    ) -> Any:
        routes = generation_tools.owned.get()
        if not routes or data.get('stream'):
            return response
        generation_tools.owned.set({})
        return await generation_tools.execute(response, routes, data)

    async def async_post_call_response_headers_hook(
        self,
        data: dict,
        user_api_key_dict: Any,
        response: Any,
        request_headers: Any = None,
    ) -> dict:
        """Put a fact about the adapted stream on the real HTTP response.

        Codex reads ``x-reasoning-included`` from the streaming HTTP headers
        before the first SSE event and uses it to decide whether its own token
        estimate must add the earlier encrypted reasoning again.  No key inside
        the event body reaches that decision, so a marker written into
        ``response.created`` is invisible to it and a 185k-token context still
        looked like 400k.

        Only an adapted stream carries the fact: it replayed the client's
        context as ordinary messages, so the upstream counted every restored
        token.  A native Responses answer keeps whatever header its own
        upstream sent, and this hook adds nothing.
        """

        restored = _responses_execution_module._restored_reasoning_included(response)
        _trace_module._route_trace(
            "responses_reasoning_included_header",
            request_id=_routing_module._trace_request_id(data),
            session=_routing_module._trace_session_context(data),
            model_group=_responses_execution_module._request_model_group(data),
            applied=restored,
            response_type=type(response).__name__,
        )
        if not restored:
            return {}
        return {_responses_execution_module.REASONING_INCLUDED_HEADER: "true"}

    async def async_post_call_streaming_iterator_hook(
        self,
        user_api_key_dict: Any,
        response: Any,
        request_data: dict,
    ) -> AsyncIterator[Any]:
        if isinstance(response, _audio_input_module.UnavailableStream):
            async for chunk in response:
                yield chunk
            return
        needs_terminal_delivery = (
            _streaming_module._responses_stream_requires_terminal_delivery(
                request_data
            )
        )
        terminal_delivered = False
        visible_answer_delivered = False
        opening_delivered = False
        sequence_number = 0

        async def unavailable_completion(
            failure_chunk: Any = None,
        ) -> AsyncIterator[Any]:
            nonlocal sequence_number
            failure_dump = _streaming_module._stream_chunk_dump(failure_chunk)
            failure_response = failure_dump.get("response")
            failure_id = (
                failure_response.get("id")
                if isinstance(failure_response, dict)
                else None
            )
            response_id = _streaming_module._announced_response_id(request_data)
            if not response_id and isinstance(failure_id, str) and failure_id:
                response_id = failure_id
            generated = _audio_input_module.unavailable_response(
                {**request_data, "stream": True},
                response_id=response_id,
            )
            if not isinstance(generated, _audio_input_module.UnavailableStream):
                return
            async for generated_chunk in generated:
                dumped = _streaming_module._stream_chunk_dump(generated_chunk)
                event_type = _streaming_module._stream_chunk_type(dumped)
                if opening_delivered and event_type in {
                    "response.created",
                    "response.in_progress",
                }:
                    continue
                event = dict(dumped)
                if "sequence_number" in event or sequence_number:
                    sequence_number += 1
                    event["sequence_number"] = sequence_number
                yield _streaming_module._json_stream_event(event)

        # The keepalive heartbeat wraps the complete delivery pipeline (start
        # buffering, guarded delivery, fallback and recovery rounds), so the
        # downstream client keeps receiving bytes while any internal wait is
        # in progress. Keepalive chunks intentionally bypass deliver_chunk():
        # they are already in final wire form and carry no output to adapt.
        # Set by the ``GeneratorExit``/``CancelledError`` branch below: this
        # generator was closed at a suspended ``yield``, which is what a reader
        # that stopped reading does to it.  A stream that simply finished ends
        # by leaving the loop normally and must not be reported as a stop.
        _stream_ended_by_its_reader = False
        delivery = self._post_call_streaming_iterator_pipeline(
            user_api_key_dict, response, request_data,
        )
        codex = _codex_contract_module._is_codex_responses_request(request_data)
        if codex or _web_search_native_module._public_reasoning_is_allowed(request_data):
            delivery = _responses_fragments_module.rejoin(delivery, request_data, join_messages=codex)
        if codex:
            delivery = _codex_message_phase_module.drop_empty_activity_messages(delivery)
            workspace_retry = _codex_workspace_module.receipt_state(request_data)
            if workspace_retry is not None:
                delivery = _codex_workspace_module.recover_handoff(delivery, request_data, workspace_retry)
            if any(
                _responses_request_module._header_value(headers, "Originator") == "Codex Desktop"
                for headers in _responses_request_module._incoming_request_headers(request_data)
            ):
                delivery = _codex_message_phase_module.keep_activity_open(delivery)
        routes = generation_tools.owned.get()
        if routes:
            generation_tools.owned.set({})
            delivery = generation_tools.stream(delivery, request_data, routes)
        try:
            async for chunk in _streaming_module._yield_downstream_keepalive_stream(
                delivery, request_data,
            ):
                # A dropped chunk is not a frame.  ``deliver_chunk`` answers
                # ``None`` for an event this client must not see (a reasoning
                # summary it never asked for), and a ``None`` that reaches
                # LiteLLM's serializer is written as the literal ``data: None`` --
                # a body every Responses client rejects as malformed JSON, which is
                # how a turn being recovered was cut by the frames meant to keep it
                # alive.  Every delivery path below funnels through here, so the
                # drop is applied once, at the wire boundary that would otherwise
                # invent a payload for it.
                if chunk is None:
                    continue
                dumped = _streaming_module._stream_chunk_dump(chunk)
                event_type = _streaming_module._stream_chunk_type(dumped)
                if event_type == "response.completed" and isinstance(dumped.get("response"), dict):
                    _responses_request_module._record_reasoning_replay(request_data, dumped["response"])
                if event_type in {
                    "response.created",
                    "response.in_progress",
                }:
                    opening_delivered = True
                if _streaming_module._stream_chunk_has_visible_text_output(chunk):
                    visible_answer_delivered = True
                if needs_terminal_delivery and (
                    _streaming_module._responses_stream_chunk_state_terminal(chunk)
                ):
                    if event_type == "response.failed":
                        _streaming_module._remember_audio_input_refusal_from_chunk(
                            chunk,
                            request_data,
                        )
                        if (
                            not visible_answer_delivered
                            and _audio_input_module.all_routes_refused(request_data)
                        ):
                            terminal_delivered = True
                            async for replacement in unavailable_completion(chunk):
                                yield replacement
                            return
                    terminal_delivered = True
                if isinstance(dumped, dict):
                    raw_sequence = dumped.get("sequence_number")
                    if isinstance(raw_sequence, int):
                        sequence_number = max(sequence_number, raw_sequence)
                yield chunk
        except (GeneratorExit, asyncio.CancelledError) as exc:
            if (
                isinstance(exc, asyncio.CancelledError)
                and not terminal_delivered
                and _routing_module._is_local_shutdown_exception(exc)
            ):
                # This worker is being replaced, so the shutdown patch cancels
                # the turns it can no longer finish (see
                # ``base._retire_remaining_streams``).  A cancellation is a
                # ``BaseException``: the ``except Exception`` below never sees
                # it, and letting it through closes the body with no terminal
                # frame.  A Chat client reads that close as a finished turn --
                # Cherry Studio reports the half-written body as ``Invalid
                # response: the provider response could not be processed``, so
                # the user is told the model answered garbage when the router's
                # own restart cut the turn.  This is the wire boundary of the
                # turn, so the stop every other path of this turn reports is
                # stated here too.
                terminal_delivered = True
                if needs_terminal_delivery:
                    yield _streaming_module._synthesized_failed_response_event(
                        request_data,
                        exc,
                    )
                else:
                    yield (
                        _streaming_module._synthesized_native_stream_error_chunk(
                            request_data,
                            exc,
                        )
                    )
                _trace_module._request_route_trace(
                    "stream_local_shutdown_terminal_delivered",
                    request_data,
                    surface=(
                        "responses" if needs_terminal_delivery else "native"
                    ),
                )
                return
            _stream_ended_by_its_reader = True
            raise
        except Exception as exc:
            # The turn ended in an error.  On the Messages and Chat wires no
            # failure callback follows a stream that failed (LiteLLM reports it
            # through its own post-call hook, not through the logging callback),
            # so the row this turn published is closed here, with the same
            # classification the callback would have written.  A turn whose
            # failure the callback did report already closed that row, and this
            # is then a no-op.
            _routing_module._settle_failed_attempt(request_data, exc)
            if (
                needs_terminal_delivery
                and not visible_answer_delivered
                and _audio_input_module.all_routes_refused(request_data)
            ):
                terminal_delivered = True
                async for replacement in unavailable_completion():
                    yield replacement
                return
            # The reader has nothing to read the end of this body from: this
            # shape ends a turn at its terminal event, so a body that closes
            # without one is a turn left open -- the client waits until a person
            # presses stop, and the answer that never came is reported as a
            # stream that "ended before a terminal response event".  Every
            # internal path already tries to deliver a classified stop; this is
            # the wire boundary that guarantees it when one of them ends by
            # raising instead.
            if (
                not needs_terminal_delivery
                or terminal_delivered
                or not (
                    _routing_module._is_local_shutdown_exception(exc)
                    or _streaming_module._stream_failure_ended_without_terminal(exc)
                )
            ):
                raise
            terminal_delivered = True
            terminal_event = _streaming_module._synthesized_failed_response_event(
                request_data,
                exc,
            )
            _trace_module._request_route_trace(
                "responses_stream_terminal_event_synthesized",
                request_data,
                reason="pipeline_exception",
                exception=_routing_module._trace_exception(exc),
                request=_trace_module._trace_request_summary(request_data),
            )
            yield terminal_event
        finally:
            # This generator ending is the turn ending, whatever ended it: the
            # answer completed, a terminal error frame was delivered, the client
            # stopped reading, or this worker was torn down mid-answer.  A slot
            # whose turn is over is not a request in flight, and the lease only
            # ages out after the whole request budget -- two hours of a route
            # counted as busy with nobody behind it.  Enough of those park a
            # whole model group at its cap.
            _routing_module._release_request_concurrency_slots(request_data)
            # A person pressing stop is the one end of a turn no callback will
            # ever report: LiteLLM's stream reader fires the failure callback
            # only for an error it saw itself, so a closed downstream body left
            # the progress row saying 发送中 until the stale window (fifteen
            # minutes) or a worker restart closed it.  This generator is the one
            # place that knows the reader went away, so it is where that ending
            # is recorded -- but only when the reader is what ended the
            # generator (``GeneratorExit``/``CancelledError`` at a suspended
            # yield), never when the answer ran to its own end.
            if _stream_ended_by_its_reader:
                _settle_client_stopped_stream(request_data)

    async def _post_call_streaming_iterator_pipeline(
        self,
        user_api_key_dict: Any,
        response: Any,
        request_data: dict,
    ) -> AsyncIterator[Any]:
        selected_marker = _routing_module._selected_deployment_marker_from_response(
            response
        )
        if selected_marker is not None:
            _routing_module._apply_selected_deployment_marker_to_request(
                request_data,
                selected_marker,
            )
            _system_prompt_guard_module.adopt_state_from_marker(
                request_data,
                selected_marker,
            )

        def deliver_chunk(chunk: Any) -> Any:
            return _streaming_module._responses_stream_chunk_for_delivery(
                chunk,
                request_data,
            )

        emit_image_generation_saved_paths = (
            _responses_request_module._request_has_codex_client_evidence(request_data)
            or (
                _responses_request_module._request_is_responses_api(request_data)
                and _image_generation_module._image_generation_session_component(request_data)
                != "unknown-session"
            )
        )
        image_generation_saved_paths: list[str] = []
        # Which image calls this response already told the client it opened.  One
        # response's frames share it, so a route that streams a real opening
        # frame is left alone and only the done-only completion is repaired.
        image_generation_opened_item_ids: set[str] = set()

        reasoning_summary = _patches_module.ReasoningSummaryDelivery(request_data)

        async def deliver_stream(stream: AsyncIterator[Any]) -> AsyncIterator[Any]:
            async for stream_chunk in stream:
                for chunk in reasoning_summary.feed(stream_chunk):
                    for image_chunk in image_generation_chunks_for_delivery(chunk):
                        yield deliver_chunk(image_chunk)

        def image_generation_chunks_for_delivery(stream_chunk: Any) -> list[Any]:
            return _image_generation_module._image_generation_stream_chunks_for_delivery(
                stream_chunk,
                request_data,
                image_generation_saved_paths,
                image_generation_opened_item_ids,
                attach_paths=emit_image_generation_saved_paths,
            )

        response = _image_inputs_module._sanitize_response_echoed_request_images_for_delivery(response, request_data)
        if not _responses_output_module._response_is_async_iterable(response):
            _web_search_native_module._mark_provider_native_web_search_event(
                request_data, response
            )
        if (
            _tools_module._request_has_web_search_tool(request_data)
            and _responses_output_module._response_is_async_iterable(response)
        ):
            response = _web_search_native_module._adapt_provider_hidden_web_search_stream(
                response,
                request_data,
            )
        if (
            not _tools_module._request_has_image_generation_tool(request_data)
            or (
                _image_generation_module._request_forces_image_generation_tool(
                    request_data
                )
                and _responses_request_module._request_already_attempted_streaming_fallback(
                    request_data
                )
            )
        ):
            async for chunk in deliver_stream(_streaming_module._yield_start_buffered_stream_with_error_fallback(
                response,
                request_data,
            )):
                yield chunk
            return

        buffer: List[Any] = []
        text = ""
        should_fallback = False
        should_passthrough = False

        if not _responses_output_module._response_is_async_iterable(response):
            async for chunk in deliver_stream(
                _streaming_module._non_streaming_response_as_stream(response, request_data)
            ):
                yield chunk
            return

        try:
            async for chunk in _streaming_module._stream_with_idle_timeout(response, request_data):
                _web_search_native_module._mark_provider_native_web_search_event(
                    request_data, chunk
                )
                sanitized_chunk = _web_search_native_module._sanitize_web_search_stream_chunk(
                    chunk,
                    request_data,
                )
                if sanitized_chunk is None:
                    continue
                chunk = sanitized_chunk
                if _streaming_module._is_route_recovery_sse_keepalive(chunk):
                    yield chunk
                    continue
                chunk_exception = _streaming_module._stream_chunk_priority_error_exception(chunk)
                if chunk_exception is not None:
                    async for fallback_chunk in _streaming_module._yield_streaming_error_fallback_or_raise(
                        request_data,
                        chunk_exception,
                    ):
                        for delivered_chunk in image_generation_chunks_for_delivery(fallback_chunk):
                            yield deliver_chunk(delivered_chunk)
                    return
                buffer.append(chunk)
                if _image_generation_module._response_has_image_generation_activity(chunk):
                    should_passthrough = True
                    break

                chunk_text = _responses_output_module._response_text(chunk)
                if chunk_text:
                    text = f"{text}\n{chunk_text}" if text else chunk_text
                    if _image_generation_module._response_is_image_generation_policy_refusal(
                        {"output_text": text}
                    ):
                        should_passthrough = True
                        break
                    if _image_generation_module._response_is_image_generation_unavailable_refusal({"output_text": text}):
                        should_fallback = True
                        break
        except Exception as exc:
            async for fallback_chunk in _streaming_module._yield_streaming_error_fallback_or_raise(
                request_data,
                exc,
            ):
                for delivered_chunk in image_generation_chunks_for_delivery(fallback_chunk):
                    yield deliver_chunk(delivered_chunk)
            return

        if should_passthrough:
            async for chunk in deliver_stream(
                _streaming_module._yield_guarded_original_stream(buffer, response, request_data)
            ):
                yield chunk
            return

        if not should_fallback and _image_generation_module._response_should_trigger_image_generation_fallback({"output_text": text}):
            should_fallback = True

        if should_fallback:
            if _image_generation_module._request_forces_image_generation_tool(
                request_data
            ):
                fallback_exception = (
                    _image_generation_module._image_generation_tool_runtime_fallback_exception(
                        capability_unsupported=True,
                    )
                )
                async for fallback_chunk in _streaming_module._yield_streaming_error_fallback_or_raise(
                    request_data,
                    fallback_exception,
                ):
                    for delivered_chunk in image_generation_chunks_for_delivery(fallback_chunk):
                        yield deliver_chunk(delivered_chunk)
                return

            payload = _streaming_module._build_forced_image_generation_payload(
                request_data,
                stream=True,
            )
            if payload is None:
                raise RuntimeError(
                    "image_generation forced probe payload could not be built"
                )
            try:
                async for chunk in deliver_stream(
                    _streaming_module._stream_forced_image_generation_payload(payload)
                ):
                    yield chunk
                return
            except Exception as exc:
                async for fallback_chunk in _streaming_module._yield_streaming_error_fallback_or_raise(
                    request_data,
                    exc,
                ):
                    for delivered_chunk in image_generation_chunks_for_delivery(fallback_chunk):
                        yield deliver_chunk(delivered_chunk)
                return

        async for chunk in deliver_stream(
            _streaming_module._yield_guarded_original_stream(
                buffer, _streaming_module._empty_async_iterator(), request_data
            )
        ):
            yield chunk


def _call_type_is_anthropic_messages(call_type: Any) -> bool:
    """Whether this attempt speaks the Anthropic Messages wire.

    Only that wire carries the two body fields a client gate reads (``system``
    and ``metadata``).  On every other wire the marks stay header-only: writing
    them into a Chat payload would be a second translation this module does not
    own.
    """

    value = str(getattr(call_type, "value", call_type) or "")
    return value in {"anthropic_messages", "aanthropic_messages"}


def _settle_client_stopped_stream(request_data: dict) -> None:
    """Close this turn's progress row as stopped by the client.

    Every other ending reaches the log through a callback: a delivered answer
    through the success callback, an upstream failure through the failure one.
    A reader that closed the connection produces neither, and the row it left
    behind read 发送中 for the whole stale window -- the stop a person pressed
    was the one ending the log could not name.  The request id is the join key
    the progress row was published under (``_record_recent_request_started``
    pins it on the selected route marker), so reading it back closes the row
    that belongs to this turn and to no other.
    """

    if not isinstance(request_data, dict):
        return
    if _routing_module._proxy_shutdown_in_progress():
        # A worker being replaced ends every stream it holds; those rows belong
        # to the restart path (``settle_stale_recent_requests``), and naming
        # that a client stop would send the reader to the wrong side.
        return
    request_id = _routing_module._trace_request_id(request_data)
    if not request_id:
        return
    if _state_module._settle_recent_request(request_id, "client_disconnect"):
        _trace_module._request_route_trace(
            "request_log_closed_for_client_disconnect",
            request_data,
            request=_trace_module._trace_request_summary(request_data),
        )


def _close_request_row_for_worker_handover(request_data: dict) -> bool:
    """Close this turn's progress row as cut by this worker's retirement.

    The boot settlement already owns rows an earlier *process* left in flight
    (``settle_stale_recent_requests``), but it only sees them at the next
    start, and by then the success callback has replaced the row with a
    delivered answer -- a stream that was cancelled at the wire boundary
    returns from its generator, so LiteLLM read the transport's close and wrote
    成功 for a turn the client was just told was cut.  Closing it at the moment
    the verdict is known keeps the log on the same side as the frame the client
    received, and the boot settlement then finds a terminal row and leaves it
    alone.

    The reason is ``worker_reload``, not ``service_restart``: a graceful stop
    of this worker is a rolling handover (a settings reload, or a reload the
    user asked for) while the service itself keeps serving.  Naming it a
    restart told the reader a service restart happened at the row's own
    request time, even though the service was never stopped (live 2026-12-01
    15:19: a C→C chat row said 服务重启 while the proxy had only rolled its
    workers).  A real replacement process settles its leftovers through the
    boot sweep, which keeps the ``service_restart`` words.
    """

    if not isinstance(request_data, dict):
        return False
    request_id = _routing_module._trace_request_id(request_data)
    if not request_id:
        return False
    if not _state_module._settle_recent_request(request_id, "worker_reload"):
        # Nothing of this attempt is still open: either another ending already
        # closed its row (a client stop, the stale watch) or the turn never
        # published one.  Inventing a second row here would be a second writer
        # for the same attempt, so the only thing worth leaving is the fact
        # that the success callback found nothing to close.
        _trace_module._request_route_trace(
            "request_log_worker_handover_row_missing",
            request_data,
            request=_trace_module._trace_request_summary(request_data),
        )
        return False
    _trace_module._request_route_trace(
        "request_log_closed_for_worker_handover",
        request_data,
        request=_trace_module._trace_request_summary(request_data),
    )
    return True


def _trace_codex_fast_tier_result(
    request_kwargs: dict,
    response_obj: Any,
    *,
    outcome: str,
) -> None:
    """Record the requested/final tier without serializing request credentials."""

    injected_tier = _codex_fast_tier_module._codex_fast_default_service_tier(
        request_kwargs
    )
    if injected_tier is None:
        return
    upstream_tier = _codex_fast_tier_module._response_service_tier(response_obj)
    _trace_module._route_trace(
        "codex_fast_default_service_tier_result",
        request_id=_routing_module._trace_request_id(request_kwargs),
        session=_routing_module._trace_session_context(request_kwargs),
        model_group=_responses_execution_module._request_model_group(request_kwargs),
        deployment_id=_routing_module._deployment_id_from_request(request_kwargs),
        route_key=_routing_module._deployment_route_key_from_request(request_kwargs),
        outcome=outcome,
        codex_fast_default_injected=True,
        service_tier=injected_tier,
        requested_service_tier=injected_tier,
        upstream_service_tier=upstream_tier,
        final_service_tier=upstream_tier,
        final_request_service_tier=_codex_fast_tier_module._request_service_tier(
            request_kwargs
        ),
        final_tier_confirmed=upstream_tier is not None,
        upstream_tier_reported=upstream_tier is not None,
        upstream_priority_confirmed=upstream_tier == injected_tier,
        upstream_tier_differs=(
            upstream_tier is not None and upstream_tier != injected_tier
        ),
        priority_rejected_or_unconfirmed=(
            outcome in {"failure", "stream_failure"}
            or upstream_tier != injected_tier
        ),
    )


def _trace_codex_fast_tier_injected(request_kwargs: dict) -> None:
    # One event, one implementation: ``patches`` traces the same injection from
    # the failover wrapper, and two copies had already drifted (this one looked
    # the tier up twice and recorded a row even when no tier was injected).
    _patches_module._trace_codex_fast_tier_injected(request_kwargs)
