"""
OpenAI-compatible chat provider for Tokeo applications.

A thin synchronous client over the OpenAI-compatible chat-completions transport,
the protocol that Ollama, llama.cpp, vLLM, MLX and the commercial APIs all
speak, so one provider serves them all. It is a dumb transport: it posts the
messages (and any tool specs) to ```{base_url}/chat/completions``` and maps the
reply into a ```TokeoAiChatResult```, turning the native ```tool_calls``` into
```TokeoAiToolCall``` objects; the governors only ever see that one form.

It is sync on purpose: the agent loop is synchronous and
needs the whole result before it can run the next tool round. Streaming, if it
ever lands, is an additive path for the final text turn, not a change here.

Connection options come from the profile like any other component, so the
```key``` benefits from the normal config resolution (plain text, ```${ENV}```
expansion, or the encrypted vault) without anything special here.
"""

import json

import httpx2

from tokeo.core.utils.validate import is_filled_str
from tokeo.core.ai import TokeoAiError, TokeoAiProvider, TokeoAiChatResult, TokeoAiToolCall, TokeoAiUsage


class TokeoAiOaiCompatProvider(TokeoAiProvider):
    """
    Provider for any OpenAI-compatible chat-completions endpoint.

    Resolved from a profile whose ```type``` is ```oai_compat```. The profile
    options carry the connection options; a fresh ```httpx2.Client``` is built
    per call, so the provider keeps no per-call state and is safe to reuse.

    ### Notes

    - The profile names the ```model``` (required) at its top level; the
        connection is under ```options```: ```base_url``` (required, e.g.
        ```http://localhost:11434/v1```), ```key``` (optional bearer token; omit
        for an open local endpoint), ```timeout``` (seconds, default 120;
        inference is slow, so the default is generous)
    - The unmodified server reply is kept on ```TokeoAiChatResult.raw```, so a
        caller can always inspect exactly what came back
    - Errors become a clear ```TokeoAiError```: an unreachable endpoint, a
        timeout, or a non-2xx status (with a short body excerpt), never a
        raw transport traceback across the boundary

    """

    class Meta:
        """OpenAI-compatible provider meta-data."""

        # the keys a profile may set under options, with their defaults
        config_defaults = dict(
            # the base url of the endpoint, e.g. http://localhost:8000/v1
            base_url=None,
            # the api key, sent as bearer token; None sends none
            key=None,
            # seconds for one request to the endpoint
            timeout=120,
        )

    def chat(self, messages, profile, tools=None, model_params=None):
        """
        Post the messages to the endpoint and return a normalized result.

        ### Args

        - **messages** (list): Chat messages as plain OpenAI-style dicts
        - **profile** (dict): The resolved profile; carries ```model``` and,
            under ```options```, ```base_url```, optional ```key``` and
            ```timeout```
        - **tools** (list|None): OpenAI-style function specs to offer; sent
            only when non-empty
        - **model_params** (dict|None): Per-call model parameters; merged over
            the profile's ```model_params``` (the call's keys win), so a caller
            can adjust sampling for one request without touching the config

        ### Returns

        - **TokeoAiChatResult**: Text, reasoning, refusal, tool_calls, usage,
            finish_reason, system_fingerprint, and the raw reply

        ### Raises

        - **TokeoAiError**: On missing options, an unreachable endpoint, a
            timeout, or a non-2xx response

        """
        options = dict(self.Meta.config_defaults, **(profile.get('options') or {}))
        base_url, key, timeout = options['base_url'], options['key'], options['timeout']
        model = profile.get('model')
        if not base_url or not model:
            raise TokeoAiError('oai_compat profile needs model and options.base_url')

        # model parameters: the profile's model_params are the base, the call's
        # override them key by key, so a caller tweaks one request without editing
        # the config. passed straight through to the model; no validation here,
        # the endpoint owns the valid ranges (they vary by model)
        params = dict(profile.get('model_params') or {})
        if model_params:
            params.update(model_params)

        # model is the one fixed key a param may override: a call can target a
        # different model on the same endpoint without a second profile. it is
        # pulled out of params so it does not appear twice in the body; messages
        # and tools stay fixed and can never be shadowed by a stray param
        use_model = params.pop('model', None) or model

        # the request body: the chat-completions shape. params are spread in
        # first, then the fixed keys, so messages/tools can never be shadowed.
        # tools travel only when offered
        body = {**params, 'model': use_model, 'messages': messages or []}
        if tools:
            body['tools'] = tools
        headers = {'Content-Type': 'application/json'}
        if key:
            headers['Authorization'] = f'Bearer {key}'

        url = f'{base_url.rstrip("/")}/chat/completions'
        try:
            # a per-call client: no shared state, closed when the call ends
            with httpx2.Client(timeout=timeout) as client:
                response = client.post(url, json=body, headers=headers)
        except httpx2.ConnectError as err:
            raise TokeoAiError(f'oai_compat endpoint not reachable at {base_url!r}: {err}')
        except httpx2.TimeoutException as err:
            raise TokeoAiError(f'oai_compat request to {base_url!r} timed out after {timeout}s: {err}')
        except httpx2.HTTPError as err:
            raise TokeoAiError(f'oai_compat transport error against {base_url!r}: {err}')

        if response.status_code >= 400:
            # surface the status and a short body excerpt, not a traceback
            error = response.text[:200]
            raise TokeoAiError(f'oai_compat endpoint returned HTTP {response.status_code}: {error!r}')

        try:
            data = response.json()
        except ValueError as err:
            raise TokeoAiError(f'oai_compat endpoint returned non-JSON body: {err}')

        return self._create_result(data)

    def _create_result(self, data):
        # map a chat-completions reply into a TokeoAiChatResult; missing fields
        # degrade to sensible empties rather than raising, so an odd-but-valid reply
        # is still usable and fully visible on ```raw```
        choices = data.get('choices') or [{}]
        first = choices[0] if choices else {}
        message = first.get('message') or {}
        text = message.get('content') or ''
        # some endpoints split the model's thinking into its own field; keep it
        # apart from the answer text when present (non-standard: only reasoning
        # models report it, so it is harvested when there, never required)
        reasoning = message.get('reasoning') or message.get('reasoning_content') or ''
        # a structured-outputs refusal is a real reply, not empty content; keep
        # it apart so a caller can tell "declined" from "no content"
        refusal = message.get('refusal') or ''
        tool_calls = self._parse_tool_calls(message.get('tool_calls') or [])
        usage = self._parse_usage(data.get('usage'))
        finish_reason = first.get('finish_reason')
        return TokeoAiChatResult(
            text=text,
            reasoning=reasoning,
            refusal=refusal,
            tool_calls=tool_calls,
            usage=usage,
            finish_reason=finish_reason,
            system_fingerprint=data.get('system_fingerprint'),
            raw=data,
        )

    def _parse_tool_calls(self, raw_calls):
        # turn native function tool_calls into our TokeoAiToolCall objects.
        # arguments arrive as a JSON STRING in the openai shape, so parse it; empty
        # means no arguments. anything else, malformed json or json that is no
        # object, is kept as it came: the loop refuses that call and the trace
        # shows what the model really sent
        calls = []
        for index, call in enumerate(raw_calls):
            function = call.get('function') or {}
            name = function.get('name')
            if not name:
                continue
            raw_args = function.get('arguments')
            if isinstance(raw_args, dict):
                arguments = raw_args
            elif is_filled_str(raw_args):
                try:
                    arguments = json.loads(raw_args)
                except ValueError:
                    arguments = raw_args
            elif raw_args is None or raw_args == '':
                arguments = {}
            else:
                arguments = raw_args
            calls.append(TokeoAiToolCall(id=call.get('id') or f'call_{index + 1}', name=name, arguments=arguments))
        return calls

    def _parse_usage(self, raw_usage):
        # map the usage block when the endpoint reports one; absent on many
        # local servers, so None is a normal outcome
        if not isinstance(raw_usage, dict):
            return None
        return TokeoAiUsage(
            prompt_tokens=raw_usage.get('prompt_tokens') or 0,
            completion_tokens=raw_usage.get('completion_tokens') or 0,
            total_tokens=raw_usage.get('total_tokens') or 0,
        )
