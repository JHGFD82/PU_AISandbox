"""Citation service for the citations plugin.

Registered by plugin.py as ``src.services.citation_service``, which is what makes ``sandbox.citation_service``
available on a ``SandboxProcessor`` without any change to core.

This file only asks the model; ``footnotes.py`` is the part that knows about
Word documents and what to ask.
"""

from __future__ import annotations

from typing import Any, Optional

from src.errors import CLIError
from src.services.api_errors import handle_api_errors
from src.services.base_service import BaseService
from src.settings import CITATIONS_ROLE

# Long enough for the footnotes of one group of citations. Each footnote is a
# few dozen words; the reply is the footnotes and a little markup around them.
CITATION_MAX_TOKENS = 12000
# Footnotes should follow the source details exactly, not vary them.
CITATION_TEMPERATURE = 0.2
CITATION_TOP_P = 1.0


class CitationService(BaseService):
    """Asks the AI model to write Chicago-style footnotes for a group of citations."""

    # Which models this service's work should use — see
    # ``src/runtime/model_role.py``. Read by ``BaseService._get_model()``.
    model_role = CITATIONS_ROLE

    def write_footnotes(self, prompt: str) -> dict[str, Any]:
        """Send one request for footnotes and return the model's reply with what it cost.

        Args:
            prompt: The request, built by ``CitationDocument.prompt_for()``.

        Returns:
            A dictionary with the model's reply text (``'content'``), the
            model that answered (``'model'``), and this request's billing
            (``'prompt_tokens'``, ``'completion_tokens'``, ``'cost'``; all
            ``None`` if the service did not report usage).

        Raises:
            CLIError: If the reply was cut off before the model finished
                      (too many citations for one reply), or the model can't be
                      reached.
            RuntimeError: If every retry failed to get a reply.
        """
        model = self._get_model()
        temperature, top_p, max_tokens = self._resolve_sampling_params(
            model, CITATION_TEMPERATURE, CITATION_TOP_P, CITATION_MAX_TOKENS,
        )

        def _attempt(_attempt_num: int) -> Optional[tuple[Any, str]]:
            response = self._create_completion(
                model=model, messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens, temperature=temperature, top_p=top_p,
            )
            content = self._extract_response_content(response)
            return (response, content) if content is not None else None

        try:
            response, content = self._run_with_retry(_attempt, model, operation="turning citations into footnotes")
        except Exception as e:
            handle_api_errors(e, model)
            raise

        # The model stopped because it ran out of room, not because it was
        # done: the list of footnotes ends mid-way, and the last ones would
        # silently be missing.
        if response.choices[0].finish_reason == "length":
            raise CLIError(
                f"{model} stopped writing before it had finished the footnotes. Choose a model that "
                "can write longer replies, or raise the maximum reply length in the options."
            )

        usage = self._record_response_usage(response, model)
        return {
            "content": content,
            "model": response.model or model,
            "prompt_tokens": usage.prompt_tokens if usage else None,
            "completion_tokens": usage.completion_tokens if usage else None,
            "cost": usage.total_cost if usage else None,
        }
