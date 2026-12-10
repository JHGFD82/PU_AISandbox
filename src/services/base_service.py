"""Foundation class that all AI service modules build on.

Subclasses (such as ``TranslationService`` and ``ImageProcessorService``) get
a working AI client connection, token tracking, retry handling, and prompt
construction for free by inheriting from ``BaseService``. Plugin developers
do not use this class directly — it is wired up automatically by
``SandboxProcessor``.
"""

import logging
import os
import re
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from portkey_ai import Portkey
from collections.abc import Iterator as ABCIterator

from ..errors import CLIError

from ..models import (
    endpoint_model_name, model_max_tokens_field, model_rejected_fields,
    record_rejected_field, resolve_model, maybe_sync_model_pricing,
    get_model_max_completion_tokens, get_model_max_output_tokens, response_cap,
    within_output_limit,
)
from ..max_tokens import MaxTokens, ModelMaximum, number_behind
from ..tracking.token_tracker import TokenTracker, TokenUsage
from .api_config import endpoint_client
from .api_errors import (
    APISignal, classify_api_error, is_transient_error, rejected_request_field,
)
from .constants import MAX_RETRIES, REQUEST_TIMEOUT_SECONDS, RETRY_DELAY_SECONDS

if TYPE_CHECKING:  # pragma: no cover - import only for type checking
    from ..runtime.model_role import ModelRole
    from .api_config import APIConfig

# Parts of a request that can never be dropped, however a provider phrases its
# objection. Without this, one badly-worded error could talk the sandbox into
# sending a request with no model or no conversation in it.
_REQUIRED_REQUEST_FIELDS = frozenset({"model", "messages", "stream"})

# How many times one request may be trimmed and re-sent because the provider
# named a field it won't accept. More than one because a request can carry
# several fields a given model dislikes and providers report them one at a
# time; capped so a provider that objects to everything can't turn a single
# message into an unbounded run of API calls.
_MAX_FIELD_REFUSALS = 3


def _client_with_a_time_limit(api_key: str) -> Portkey:
    """Build the gateway client, with a limit on how long it will wait.

    Without one, a provider that accepts a request and then stops answering
    leaves it waiting for something that is never coming. There is no retry to
    rescue it and no error to report: a translation simply never finishes, and
    in the browser that is a job whose progress bar never moves again. It is
    not a rare shape of failure — it is what a provider outage usually looks
    like from the client's side.

    Two limits, because they stop different things:

    * ``request_timeout`` is sent to the gateway and asks *it* to give up. That
      covers a gateway still talking to us while the provider behind it hangs.
    * the HTTP client's own timeout is enforced on this computer, and is what
      saves a request when nothing comes back at all — including when the
      gateway itself is the thing that has gone quiet.

    The connect limit is short and the read limit is long, deliberately. Being
    unable to reach the gateway is known within seconds and there is no reason
    to sit on it; waiting for a model to compose a full page of translated text
    is ordinary and can genuinely take minutes, so cutting that off would break
    real work rather than protect it.

    Args:
        api_key: The professor's API key for the gateway.

    Returns:
        A client that will eventually give up.
    """
    import httpx

    seconds = REQUEST_TIMEOUT_SECONDS
    return Portkey(
        api_key=api_key,
        # Milliseconds, unlike every other duration in this codebase, and the
        # constructor accepts any keyword without complaint — passing seconds,
        # or misspelling the name as `timeout`, is accepted in silence and
        # simply does nothing. Both mistakes have been made here already.
        request_timeout=int(seconds * 1000),
        http_client=httpx.Client(timeout=httpx.Timeout(
            connect=15.0, read=seconds, write=seconds, pool=15.0,
        )),
    )


class BaseService:
    """Common foundation for all AI services that route requests through the PortKey gateway.

    Provides a ready-to-use AI client connection, shared token tracking,
    retry handling with automatic waits on failure, and helpers for building
    and sending API requests. All concrete service classes (e.g.
    ``TranslationService``, ``ImageProcessorService``) inherit from this class
    and add their own prompt-construction logic on top.

    Subclasses set ``model_role`` to say which models their work should use,
    and are responsible for constructing their own prompts before calling
    ``_run_with_retry()``.
    """

    # Which models this service's work should use, in order of preference, and
    # whether they have to be able to read images. Owned by the plugin that
    # owns the service (see ``src/runtime/model_role.py``) — the sandbox is told
    # the preference rather than keeping one, so adding a plugin never means
    # editing anything here. ``None`` means no preference at all, which sends
    # resolution straight to the cheapest model that fits; that is rarely what
    # anyone means, so a service that calls a model should set this.
    model_role: Optional["ModelRole"] = None

    # Which AI service this one is talking to. Empty means the Princeton
    # sandbox, which is what nearly every service is on and the only service
    # with prices the sandbox knows. Set by ``use_endpoint()`` when something
    # points this service somewhere else.
    endpoint_name: str = ""

    # The endpoint this service was pointed at, or None for the sandbox. Read by
    # ``_get_model()``, which must not look a model up in the catalog when the
    # catalog does not describe the service answering.
    _endpoint: Optional["APIConfig"] = None

    def __init__(
        self,
        api_key: str,
        professor: Optional[str] = None,
        token_tracker: Optional[TokenTracker] = None,
        token_tracker_file: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_tokens: Optional[MaxTokens] = None,
    ) -> None:
        """Connect to the AI gateway and prepare token tracking for a professor.

        Sets up the PortKey AI client using the provided API key, attaches a
        token tracker so every call is logged against the correct professor's
        budget, and stores any custom model or sampling overrides for use in
        later API calls.

        Args:
            api_key: The API key (private credential) used to authenticate
                     with the PortKey gateway. Obtained via ``get_api_key()``
                     in ``src/config.py``.
            professor: The professor's safe-filename identifier
                       (e.g. ``'heller'``), used to write usage to the correct
                       tracking file. ``None`` only in tests — in normal
                       operation this is supplied by ``SandboxProcessor``.
            token_tracker: An existing ``TokenTracker`` instance to share
                           across services in the same session, so that totals
                           are not double-counted. When ``None``, a new tracker
                           is created automatically for this service.
            token_tracker_file: Path to an alternative usage file used by the
                                auto-created tracker. ``None`` in normal
                                operation; redirected to a temporary file in
                                tests.
            model: Override the default model name for this service
                   (e.g. ``'gpt-4o-mini'``). ``None`` means use the catalog
                   default for this service's role.
            temperature: Override how varied or creative the model's responses
                         are (a number from ``0.0`` to ``2.0``). ``None`` means
                         use the service default.
            top_p: Alternative way to control response variety — limits the
                   model to the most probable portion of its output
                   (``0.0`` to ``1.0``). ``None`` means use the service
                   default.
            max_tokens: Cap on how long the model's response can be, measured
                        in tokens (roughly one token per word), or "max" for
                        the longest answer the model can give. ``None`` means
                        use the cap recorded for that model in the
                        catalog, or the service's own if it has none.
        """
        self.professor = professor
        self.custom_model = model
        self.custom_temperature = temperature
        self.custom_top_p = top_p
        self.custom_max_tokens = max_tokens
        self.client = _client_with_a_time_limit(api_key)
        # Kept so that a model met for the first time can be tested with the
        # same credential the request itself is using — see resolve_model().
        self._api_key = api_key
        self.token_tracker = (
            token_tracker
            if token_tracker is not None
            else TokenTracker(professor=professor or "", data_file=token_tracker_file)
        )
        self.system_note: Optional[str] = None
        self.user_note: Optional[str] = None
        self._suppress_inline_print: bool = False

    def _resolve_sampling_params(
        self,
        model: str,
        default_temperature: float,
        default_top_p: float,
        default_max_tokens: MaxTokens,
    ) -> tuple[float, float, int]:
        """Return the temperature, top-p, and max-tokens values to use for an API call.

        Applies any custom overrides set at construction time, falling back to
        the service's own defaults when none were provided.

        Args:
            model: The model name being used — needed to look up any per-model
                   token-limit override in the catalog (e.g. ``'gpt-4o'``).
            default_temperature: The service's default temperature to use when
                                 no override was set (e.g. ``0.3``).
            default_top_p: The service's default top-p value (e.g. ``0.95``).
            default_max_tokens: The service's default response-length cap in
                                tokens (e.g. ``4096``), or "max".

        Returns:
            A three-item tuple of ``(temperature, top_p, max_tokens)`` with
            overrides applied.
        """
        temperature = self.custom_temperature if self.custom_temperature is not None else default_temperature
        top_p = self.custom_top_p if self.custom_top_p is not None else default_top_p
        max_tokens = self._max_tokens_for(self._catalog_model_name(model), default_max_tokens)
        if self.custom_temperature is not None or self.custom_top_p is not None:
            logging.debug(f"Sampling params: temperature={temperature}, top_p={top_p}")
        return temperature, top_p, max_tokens

    def _max_tokens_for(self, catalog_model: str, default: MaxTokens) -> int:
        """Return how long an answer to ask this model for, in tokens.

        A length asked for with ``-M`` (or in a job's form) wins; otherwise the
        service's own setting applies, raised to the catalog's figure for a
        model that needs more room (see ``get_model_max_completion_tokens()``).
        Either can be "max", meaning the longest answer the model can give.

        Args:
            catalog_model: The model, under the name the catalog holds it by —
                           see ``_catalog_model_name()``.
            default: The service's own response-length setting, e.g.
                     ``TRANSLATION_MAX_TOKENS``: a number, or "max".

        Returns:
            The number of tokens to ask for.
        """
        wanted = self.custom_max_tokens if self.custom_max_tokens is not None else default
        if isinstance(wanted, ModelMaximum):
            if get_model_max_output_tokens(catalog_model) is None:
                self._say_limit_is_unknown(catalog_model)
            return response_cap(catalog_model, wanted, fallback=number_behind(default))
        if self.custom_max_tokens is not None:
            return wanted
        return get_model_max_completion_tokens(catalog_model, wanted)

    def _say_limit_is_unknown(self, model: str) -> None:
        """Tell the person "max" can't be honoured exactly, because nobody knows this model's limit.

        Said once per model for each service, for the same reason as
        ``_say_cap_was_lowered()``.

        Args:
            model: The model, as the catalog names it.
        """
        already_said = self.__dict__.setdefault("_unknown_limits", set())
        if model in already_said:
            return
        already_said.add(model)
        logging.warning(
            "The response length is set to \"max\", but how long an answer %s "
            "can give hasn't been found out, so the usual length for this job "
            "is asked for instead. Running `python main.py settings test-model "
            "%s` may find it out; not every provider says.", model, model,
        )

    def use_endpoint(self, api_config: "APIConfig") -> None:
        """Point this service at an AI service other than the Princeton sandbox.

        Everything that makes a service talk somewhere else happens here, in one
        call, rather than by reaching into it from outside and rearranging it
        afterwards. What changes is the connection, the name recorded against
        its usage, and where its model name comes from — nothing else about the
        service differs, which is why no subclass needs to know this exists.

        Args:
            api_config: The endpoint's definition and credential, from
                        ``load_api_config()``.

        Raises:
            CLIError: If the endpoint is not marked ``openai_compatible``. That
                      is the only kind this can talk to, and a setting that was
                      read and then ignored is worse than one that is refused —
                      it looks like it took effect.
        """
        if not api_config.openai_compatible:
            raise CLIError(
                f"The endpoint '{api_config.api_name}' is not set up as an "
                "OpenAI-compatible one, and that is the only kind the sandbox can "
                "talk to. Add 'openai_compatible = true' to its settings if it does "
                "speak that way; if it doesn't, it cannot be used from here."
            )
        self.client = endpoint_client(api_config)
        self._endpoint = api_config
        self.endpoint_name = api_config.api_name

    def _get_model(self) -> str:
        """Return the model to use, honouring this service's declared preference.

        Uses whatever the caller asked for on the command line if they asked
        for anything; otherwise works down this service's ``model_role`` list
        and, failing all of it, the cheapest model that fits. Also makes sure
        the model's price is current before returning, since pricing feeds
        straight into per-professor budget tracking.

        A service pointed at an alternate endpoint skips all of that and uses
        the name it was given, since the catalog describes the sandbox's
        models and not that endpoint's.

        Subclasses rarely need to override this — setting ``model_role`` is
        normally the whole of it. ``resolve_model()`` already says which model
        it fell back to and why, so an override that only logged that is not
        worth keeping.
        """
        if self._endpoint is not None:
            # An endpoint of somebody's own runs whatever models it runs, and the
            # catalog describes the sandbox's. Resolving against it would pick
            # a model this service cannot reach, and pricing it would invent a
            # figure — see the endpoint's own usage reporting.
            model = self.custom_model or self._endpoint.default_model
            if not model:
                raise CLIError(
                    f"No model was named for the endpoint '{self._endpoint.api_name}'. "
                    f"Give one as '{self._endpoint.api_name}:the-model-name', or set "
                    "'default_model' in that endpoint's settings."
                )
            return model
        model = resolve_model(
            requested_model=self.custom_model, role=self.model_role, api_key=self._api_key
        )
        maybe_sync_model_pricing(model)
        return model

    def _catalog_model_name(self, model: str) -> str:
        """Return the name the catalog holds this model under.

        A model is known by two names, and they are not the same one. What a
        request has to send is the name the service answering knows it by
        (``qwen3.8:27b-mlx``); what ``model_catalog.json`` records against it —
        whether it can read images, what it refuses, how long a reply it can be
        asked for — is filed under the name ``-m`` takes, which for one of this
        installation's own endpoints puts the endpoint in front
        (``my_mac_studio:qwen3.8:27b-mlx``). Asking the catalog about the first
        name finds nothing, which could incorrectly rule out a model that can
        read images. Every question put to the catalog goes through here.

        Args:
            model: The model name as ``_get_model()`` returns it — what the
                   request will send.

        Returns:
            The catalog's name for it. The same name, for a model on the
            Princeton sandbox, where there is no endpoint to name.
        """
        if self._endpoint is not None:
            return endpoint_model_name(self._endpoint.api_name, model)
        return model

    def _extract_response_content(self, response: Any) -> Optional[str]:
        """Safely extract the text content from an API response choice.

        Returns the content string if present and a valid str, otherwise None.
        """
        if response.choices and response.choices[0].message:
            content = response.choices[0].message.content
            if isinstance(content, str):
                return content
        return None

    @staticmethod
    def _is_claude_family_model(model: str) -> bool:
        """Return True when *model* appears to target Anthropic Claude."""
        lower = model.lower()
        return "claude" in lower or lower.startswith("anthropic/")

    def _build_image_content_block(self, model: str, data_url: str) -> dict[str, Any]:
        """Wrap a base64-encoded image in the format the target model expects.

        Different AI providers require different JSON structures around an
        image. Most models use the OpenAI-style ``image_url`` format. Models
        in the Claude family (made by Anthropic) require their own ``image``
        block format with the image data embedded directly. This function
        detects which family the model belongs to and returns the appropriate
        structure so the API call is accepted without modification.

        Args:
            model: The model name being used (e.g. ``'gpt-4o'``,
                   ``'claude-3-5-sonnet'``).
            data_url: The image encoded as a data URL string — a self-contained
                      text representation that includes the image type and
                      the raw image data encoded in base64
                      (e.g. ``'data:image/png;base64,iVBOR...'``).

        Returns:
            A dictionary ready to include in the ``content`` list of an API
            message, formatted correctly for the given model.
        """
        if self._is_claude_family_model(model):
            m = re.match(r"^data:([^;]+);base64,(.+)$", data_url, re.DOTALL)
            if m:
                media_type, base64_data = m.group(1), m.group(2)
                return {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64_data,
                    },
                }
            logging.warning(
                "Claude model selected but image was not a data URL; "
                "falling back to image_url payload format."
            )

        return {"type": "image_url", "image_url": {"url": data_url}}

    def _image_messages(
        self, model: str, system_role: str, system_prompt: str, user_prompt: str, data_url: str,
    ) -> list[dict[str, Any]]:
        """Return the messages for a request about one image: the instructions, then the image.

        Args:
            model: The model the request goes to, which decides how the image
                   is wrapped (see ``_build_image_content_block()``).
            system_role: The role name the model expects for its standing
                         instructions (``'system'`` or ``'developer'``).
            system_prompt: The standing instructions.
            user_prompt: What to do with this image, sent alongside it.
            data_url: The image, as a data URL.

        Returns:
            Two messages, ready to send or to add a follow-up exchange to.
        """
        return [
            {"role": system_role, "content": system_prompt},
            {"role": "user", "content": [
                {"type": "text", "text": user_prompt},
                self._build_image_content_block(model, data_url),
            ]},
        ]

    @staticmethod
    def _image_for_request(image_processor: Any, file_path: str) -> Optional[str]:
        """Return an image ready to send to a model, or ``None`` if the page is blank.

        A blank page is skipped rather than sent, since asking a model to read
        nothing costs money and can only come back empty.

        Args:
            image_processor: The service's ``ImageProcessor``, which checks for
                             blank pages and converts the image.
            file_path: Where the image is on disk.

        Returns:
            The image as a data URL — its contents turned into text so it can
            travel inside the request — or ``None`` for a blank page.

        Raises:
            Exception: Whatever went wrong reading the image, after logging it.
        """
        name = os.path.basename(file_path)
        if image_processor.is_blank_image(file_path):
            logging.info(f"Skipping blank image {name} — no API call made.")
            return None
        try:
            return image_processor.local_image_to_data_url(file_path)
        except Exception as e:
            logging.error(f"Failed to read image {name}: {e}")
            raise

    @staticmethod
    def _text_or_retry(response: Any, what: str, attempt: int) -> Optional[str]:
        """Return the reply's text, or ``None`` — meaning "try again" — if it has none worth keeping.

        For use inside a ``_run_with_retry()`` attempt, where returning ``None``
        asks for another attempt. A reply with no text, text of the wrong
        kind, or only blank space is treated that way, and the reason is
        logged so a run that keeps retrying can be explained afterwards.

        Args:
            response: The raw reply from the model.
            what: What was being asked for, for the log, e.g.
                  ``'OCR refinement pass 2'``.
            attempt: Which attempt this is, counting from 0.
        """
        if not (response.choices and response.choices[0].message):
            logging.warning(f"{what}: no choices in the API response. Retrying...")
            return None
        content = response.choices[0].message.content
        if content is None:
            logging.warning(f"{what} returned None content. Raw message: {response.choices[0].message}")
            return None
        if not isinstance(content, str):
            logging.warning(f"Unexpected content type {type(content)}: {content!r}. Retrying...")
            return None
        if not content.strip():
            logging.warning(f"{what} returned empty content (attempt {attempt + 1}/{MAX_RETRIES}). Retrying...")
            return None
        return content

    def _build_completion_kwargs(
        self,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: Optional[float],
        top_p: Optional[float],
        stream: bool,
        extra_kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """Assemble the keyword arguments for a chat completion request, streaming or not.

        Shared by ``_create_completion()`` and ``_create_completion_stream()``
        so the model-specific quirks (the ``max_tokens`` vs
        ``max_completion_tokens`` parameter name, which models reject
        ``temperature``/``top_p`` entirely) are handled in exactly one place
        regardless of which one a caller uses.

        Args:
            model: The model to use for this request (e.g. ``'gpt-4o'``).
            messages: The conversation history to send, as a list of
                      ``{'role': ..., 'content': ...}`` dictionaries.
            max_tokens: Maximum number of tokens allowed in the response.
            temperature: How varied or creative the response should be
                         (``0.0``–``2.0``). ``None`` omits this parameter
                         from the API call entirely.
            top_p: Alternative response-variety control (``0.0``–``1.0``).
                   ``None`` omits this parameter.
            stream: Whether this request should stream its response back
                    incrementally. When ``True``, also asks the API for a
                    final usage-only chunk (``stream_options.include_usage``)
                    so billing can still be recorded once the stream ends.
            extra_kwargs: Any additional keyword arguments to forward
                          directly to the API call (e.g. ``frequency_penalty``).

        Returns:
            The complete keyword-argument dictionary ready to pass to
            ``self.client.chat.completions.create(**kwargs)``.
        """
        kwargs: dict[str, Any] = {
            "model": model,
            "stream": stream,
            "messages": messages,
            **extra_kwargs,
        }
        if stream:
            kwargs["stream_options"] = {"include_usage": True}
        if temperature is not None:
            kwargs["temperature"] = temperature
        if top_p is not None:
            kwargs["top_p"] = top_p

        # Whichever name this model wants for the response-length cap, and no
        # more than the model can give: above its limit the request is refused.
        catalog_model = self._catalog_model_name(model)
        allowed = within_output_limit(catalog_model, max_tokens)
        if allowed < max_tokens:
            self._say_cap_was_lowered(catalog_model, max_tokens, allowed)
        kwargs[model_max_tokens_field(catalog_model)] = allowed

        # Everything this model is known to refuse comes out here, in one pass:
        # sampling parameters a reasoning model won't take, request fields a
        # provider route rejects, anything learned from a refusal (see
        # model_rejected_fields()). One list rather than a flag per quirk, so
        # the next awkwardness needs a catalog entry and no new code.
        for field in model_rejected_fields(self._catalog_model_name(model)):
            if field in _REQUIRED_REQUEST_FIELDS:
                continue
            kwargs.pop(field, None)
        return kwargs

    def _say_cap_was_lowered(self, model: str, asked: int, allowed: int) -> None:
        """Tell the person their response-length cap was more than the model can give.

        Said once per model for each service, not once per request: a
        translation of a long document sends one request per page, and the
        same sentence forty times over would bury everything else.

        Args:
            model: The model, as the catalog names it.
            asked: The cap that was asked for.
            allowed: The model's limit, which is what is sent instead.
        """
        already_said = self.__dict__.setdefault("_lowered_caps", set())
        if (model, asked) in already_said:
            return
        already_said.add((model, asked))
        logging.warning(
            "%s can write at most %s tokens in one answer, so that is what was "
            "asked for instead of %s.", model, f"{allowed:,}", f"{asked:,}",
        )

    def _send_completion(self, kwargs: dict[str, Any], model: str) -> Any:
        """Make one chat request, learning from the provider if it refuses a field.

        Providers disagree about which optional parts of a request they
        accept, and there is no way to know in advance. When one replies that
        a particular field isn't allowed, this records that against the model
        (so later requests leave it out) and sends the request again without
        it — the person gets their answer instead of an error, and the same
        refusal doesn't happen twice.

        Retrying is safe here in a way that a mid-stream failure is not: a
        refusal like this is the provider rejecting the request outright, so
        nothing has been generated or shown to anyone yet. See
        ``_create_completion_stream()``'s note on why a stream that has
        already delivered text can't be restarted.

        Args:
            kwargs: The request, as built by ``_build_completion_kwargs()``.
            model: The model being called, used to record what it refused.

        Returns:
            Whatever the API returns — a finished response, or an iterator of
            chunks if this request asked to stream.

        Raises:
            Exception: Whatever the API raised, if it isn't a refusal of one
                       named field, or if leaving that field out doesn't
                       help. Callers classify it as they always have.
        """
        # Bounded rather than a single retry: a request can carry more than
        # one field a given model dislikes, and providers report them one at
        # a time. Bounded rather than open-ended so a provider that keeps
        # objecting can't turn one message into an endless run of API calls.
        for _ in range(_MAX_FIELD_REFUSALS):
            try:
                return self.client.chat.completions.create(**kwargs)  # type: ignore[misc]
            except Exception as error:
                field = rejected_request_field(str(error))
                # Only act on a field this request actually sent. A pattern
                # that reads the wrong word out of an unfamiliar error would
                # otherwise record nonsense against the model, and dropping
                # something that was never there would leave the real problem
                # untouched while looking like it had been handled.
                if field is None or field not in kwargs or field in _REQUIRED_REQUEST_FIELDS:
                    raise
                record_rejected_field(self._catalog_model_name(model), field, str(error)[:200])
                kwargs.pop(field, None)
        return self.client.chat.completions.create(**kwargs)  # type: ignore[misc]

    def _create_completion(
        self,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        **extra_kwargs: Any,
    ) -> Any:
        """Send a chat request to the AI API and return the raw response.

        Automatically uses the correct parameter name for the response-length
        cap (``max_tokens`` or ``max_completion_tokens`` depending on the
        model) and omits temperature and top-p entirely for models that do
        not accept them. Any additional keyword arguments are forwarded
        directly to the API call.

        Args:
            model: The model to use for this request (e.g. ``'gpt-4o'``).
            messages: The conversation history to send, as a list of
                      ``{'role': ..., 'content': ...}`` dictionaries.
            max_tokens: Maximum number of tokens allowed in the response.
            temperature: How varied or creative the response should be
                         (``0.0``–``2.0``). ``None`` causes this parameter to
                         be omitted from the API call entirely.
            top_p: Alternative response-variety control (``0.0``–``1.0``).
                   ``None`` causes this parameter to be omitted.

        Returns:
            The raw API response object, passed internally to
            ``_record_response_usage()`` to log token counts and to
            ``_extract_response_content()`` to extract the text.
        """
        kwargs = self._build_completion_kwargs(
            model, messages, max_tokens, temperature, top_p, stream=False, extra_kwargs=extra_kwargs,
        )
        return self._send_completion(kwargs, model)

    def _create_completion_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        **extra_kwargs: Any,
    ) -> Any:
        """Send a chat request and return a live stream of response chunks instead of one final reply.

        Each yielded chunk follows the OpenAI ``ChatCompletionChunk`` shape
        (Portkey normalizes every provider, including Anthropic/Claude, into
        this same format) — most chunks carry a small piece of new text at
        ``chunk.choices[0].delta.content``; because this method asks for
        ``stream_options.include_usage``, one final chunk (with an empty
        ``choices`` list) carries the completed call's token counts at
        ``chunk.usage`` instead of any text. See ``ChatService.stream_message()``
        for how the two are told apart and turned into billing data.

        Note: unlike ``_create_completion()``, callers of this method handle
        their own errors — ``_run_with_retry()``'s retry-on-transient-error
        behavior doesn't extend cleanly to a stream that fails partway
        through, since visible partial content has already reached the
        person by then; restarting it from scratch would silently duplicate
        or discard what they've already seen. Only the request itself (before
        any chunk is yielded) is safe to retry, so streaming callers are
        expected to treat a mid-stream failure as a hard stop, not a retry.

        Args:
            model: The model to use for this request (e.g. ``'gpt-4o'``).
            messages: The conversation history to send, as a list of
                      ``{'role': ..., 'content': ...}`` dictionaries.
            max_tokens: Maximum number of tokens allowed in the response.
            temperature: How varied or creative the response should be
                         (``0.0``–``2.0``). ``None`` omits this parameter.
            top_p: Alternative response-variety control (``0.0``–``1.0``).
                   ``None`` omits this parameter.

        Returns:
            An iterator of response chunks, consumed as they arrive.
        """
        kwargs = self._build_completion_kwargs(
            model, messages, max_tokens, temperature, top_p, stream=True, extra_kwargs=extra_kwargs,
        )
        return self._send_completion(kwargs, model)

    def _record_response_usage(self, response: Any, model: str, critical: bool = False) -> Optional[TokenUsage]:
        """Record token usage from an API response and log a summary.

        Args:
            response: The raw API response object.
            model: The model name used for the request (fallback if response.model is absent).
            critical: When True, logs a CRITICAL error instead of a warning when usage is missing.
                      Set this for operations (e.g. OCR, image translation) where missing billing
                      data indicates a serious configuration problem.

        Returns:
            The record of what this call used and cost, or ``None`` if the API
            didn't report any usage figures.

            Most callers ignore this — they only need the usage written down.
            It's returned for the few that also need to *show* the cost of the
            call they just made, such as the web interface printing "$0.0031"
            under a reply. Without it, those callers had no way to get the
            number back and were re-implementing this method's body to obtain
            it, which meant two copies of the same "did the response report
            usage?" logic drifting apart.
        """
        assert not isinstance(response, ABCIterator), "Unexpected stream response received."

        if os.getenv("PU_SANDBOX_DEBUG_API") == "1":
            raw = None
            try:
                if hasattr(response, "model_dump_json"):
                    raw = response.model_dump_json()  # type: ignore[attr-defined]
                elif hasattr(response, "model_dump"):
                    raw = str(response.model_dump())  # type: ignore[attr-defined]
                elif hasattr(response, "to_dict"):
                    raw = str(response.to_dict())  # type: ignore[attr-defined]
                else:
                    raw = repr(response)
            except Exception as raw_err:
                raw = f"<failed to serialize response: {raw_err}>"
            logging.debug(f"Raw API response payload: {raw}")

        if response.id:
            logging.debug(f"API call successful. Response ID: {response.id}")
        if response.model:
            logging.debug(f"Model used: {response.model}")

        if (
            response.usage
            and response.usage.prompt_tokens is not None
            and response.usage.completion_tokens is not None
            and response.usage.total_tokens is not None
        ):
            usage = self.token_tracker.record_usage(
                model=response.model or model,
                prompt_tokens=response.usage.prompt_tokens,
                completion_tokens=response.usage.completion_tokens,
                total_tokens=response.usage.total_tokens,
                requested_model=model,
                endpoint=self.endpoint_name,
            )
            # In parallel mode (_suppress_inline_print=True) the tqdm postfix already
            # shows running totals, so demote per-call token info to DEBUG.
            _token_level = (
                logging.DEBUG
                if self._suppress_inline_print
                else logging.INFO
            )
            logging.log(
                _token_level,
                f"Tokens used \u2014 prompt: {response.usage.prompt_tokens}, "
                f"completion: {response.usage.completion_tokens}, "
                f"total: {response.usage.total_tokens}, "
                f"cost: ${usage.total_cost:.4f}"
            )
            return usage

        if critical:
            logging.error("CRITICAL: No token usage in response. Token tracking failed!")
        else:
            logging.warning("No token usage information available in response.")

        # The provider read the question and wrote the answer, and bills for
        # both. The only thing missing is this sandbox's record of it, so the
        # call is noted as uncounted rather than passed over — that is what lets
        # a month say how much of itself it could not measure, instead of
        # quietly reporting too little.
        #
        # This is the one place every service finds out that a reply came back
        # unpriced, which is why it belongs here. Noting it in one service and
        # not the others is how translating a three-hundred-page book could go
        # entirely uncounted while a single chat turn was reported faithfully.
        #
        # Not for an alternate endpoint, though. Those are recorded with tokens
        # and no money on purpose — see ``TokenTracker._costs_for()`` — because
        # the sandbox has no idea what somebody's own cluster charges. Counting
        # one here would tell a professor their university bill is understated
        # when it is not, and send them to OIT to ask about a call OIT never saw.
        if not self.endpoint_name:
            self.token_tracker.record_unreported_call(
                response.model or model,
                note="the provider reported no usage for this call",
            )
        return None

    def _run_with_retry(
        self,
        body_fn: Callable[[int], Any],
        model: str,
        operation: str = "API call",
        timeout_msg: Optional[str] = None,
        return_signal_on_error: bool = False,
    ) -> Any:
        """Run a request and automatically retry it if the API returns a temporary error.

        Waits the same short pause between attempts (``retry_delay_seconds``
        in the settings file) and gives up after ``max_retries``. Errors that
        are likely permanent — an invalid API key, a model this installation
        can't reach — are re-raised immediately rather than retried, since
        waiting doesn't make those come right.

        Args:
            body_fn: The function containing the actual API call, called once
                     per attempt with the attempt number (starting at ``0``).
                     A non-``None`` return value signals success and exits the
                     loop; a ``None`` return value signals an empty response
                     and triggers another attempt.
            model: The model name being used — needed to classify what kind of
                   error occurred (e.g. ``'gpt-4o'``).
            operation: A short human-readable label shown in log messages to
                       identify what was being attempted (e.g. ``'OCR'``,
                       ``'translation'``).
            timeout_msg: The error message to raise if all retry attempts are
                         exhausted without a successful response. Defaults to a
                         generic message if not provided.
            return_signal_on_error: When ``True``, returns an ``APISignal``
                                    value instead of raising an exception on
                                    unrecoverable errors. The translation
                                    pipeline uses this so a single failed page
                                    does not abort the entire job. When
                                    ``False`` (the default), raises the
                                    exception so the caller can handle it.

        Returns:
            The value returned by ``body_fn`` on success, or an ``APISignal``
            when ``return_signal_on_error=True`` and all retries failed.

        Raises:
            RuntimeError: All retries exhausted and ``return_signal_on_error``
                          is ``False``.
            Exception: Any non-retryable error from the API when
                       ``return_signal_on_error`` is ``False``.
        """
        if timeout_msg is None:
            timeout_msg = f"{operation} returned no content after {MAX_RETRIES} retries."

        for attempt in range(MAX_RETRIES):
            try:
                # Wait here so every retry pauses exactly once, whichever
                # error caused it.
                if attempt > 0:
                    logging.info(
                        f"Retrying {operation} "
                        f"(attempt {attempt + 1}/{MAX_RETRIES}) after {RETRY_DELAY_SECONDS:.1f}s..."
                    )
                    time.sleep(RETRY_DELAY_SECONDS)
                result = body_fn(attempt)
                if result is not None:
                    return result
            except Exception as e:
                if is_transient_error(e) and attempt < MAX_RETRIES - 1:
                    logging.warning(
                        f"Transient server error on {operation} "
                        f"(attempt {attempt + 1}/{MAX_RETRIES}), retrying in "
                        f"{RETRY_DELAY_SECONDS:.1f}s: {e}"
                    )
                    continue
                signal = classify_api_error(e, model)
                if signal == APISignal.CONTENT_FILTER and attempt < MAX_RETRIES - 1:
                    logging.warning(
                        f"Content filter triggered on {operation} "
                        f"(attempt {attempt + 1}/{MAX_RETRIES}). Retrying..."
                    )
                    continue
                logging.error(f"{operation} error: {e}")
                if return_signal_on_error:
                    return signal
                raise

        if return_signal_on_error:
            logging.error(
                f"Content filter triggered on {operation} after {MAX_RETRIES} attempts, skipping."
            )
            return APISignal.CONTENT_FILTER
        raise RuntimeError(timeout_msg)
