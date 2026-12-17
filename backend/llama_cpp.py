import os
from typing import Any

import httpx2
from haystack import component, default_from_dict, default_to_dict, logging
from haystack.components.generators.utils import (
    _convert_streaming_chunks_to_chat_message,
    _normalize_messages,
)
from haystack.dataclasses import (
    ChatMessage,
    ChatRole,
    ComponentInfo,
    StreamingCallbackT,
    StreamingChunk,
    SyncStreamingCallbackT,
    select_streaming_callback,
)
from haystack.dataclasses.streaming_chunk import _invoke_streaming_callback
from haystack.utils import deserialize_callable, serialize_callable
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class ChatCompletion(BaseModel):
    """Response model for a llama.cpp completion request."""

    index: int
    content: str
    tokens: list
    id_slot: int
    stop: bool
    model: str
    stop_type: str
    generation_settings: dict


class Stream(BaseModel):
    """Response model for an event in a llama.cpp streaming response."""

    index: int
    content: str
    tokens: list[int]
    stop: bool
    id_slot: int
    tokens_predicted: int
    tokens_evaluated: int


@component
class LlamaCppChatGenerator:
    """
    Generates chat responses using a llama.cpp server.

    It uses [ChatMessage](https://docs.haystack.deepset.ai/docs/chatmessage)
    objects for input and output and supports streaming responses. Generation
    parameters can be passed when initializing the component or when calling
    `run` or `run_async`.

    ### Usage example
    ```python
    from backend.llama_cpp import LlamaCppChatGenerator
    from haystack.dataclasses import ChatMessage

    messages = [ChatMessage.from_user("What's Natural Language Processing?")]

    client = LlamaCppChatGenerator(api_base_url="http://localhost:8080")
    response = client.run(messages)
    print(response)
    ```
    Output:
    ```
    {'replies':
        [ChatMessage(_role=<ChatRole.ASSISTANT: 'assistant'>, _content=
        [TextContent(text="Natural Language Processing (NLP) is a branch of artificial intelligence
            that focuses on enabling computers to understand, interpret, and generate human language in
            a way that is meaningful and useful.")],
         _name=None,
         _meta={'model': 'gpt-5.6-terra', 'index': 0, 'finish_reason': 'stop',
         'usage': {'prompt_tokens': 15, 'completion_tokens': 36, 'total_tokens': 51}})
        ]
    }
    ```
    """

    def __init__(
        self,
        streaming_callback: StreamingCallbackT | None = None,
        api_base_url: str | None = None,
        generation_kwargs: dict[str, Any] | None = None,
        timeout: float | None = 200.0,
        http_client_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """
        Initialize the llama.cpp chat generator.

        :param streaming_callback:
            A callback invoked when a new streaming chunk is received.
        :param api_base_url:
            Base URL of the llama.cpp server.
        :param generation_kwargs:
            Parameters to use for text generation.
        :param timeout:
            Timeout in seconds for HTTP requests.
        :param http_client_kwargs:
            Additional keyword arguments for the HTTP clients.
        """

        self.generation_kwargs = generation_kwargs or {}
        self.streaming_callback = streaming_callback
        self.api_base_url = api_base_url
        self.timeout = timeout
        self.http_client_kwargs = http_client_kwargs
        # Check for duplicate tool names

        self.client: httpx2.Client | None = None
        self.async_client: httpx2.AsyncClient | None = None

    def _client_kwargs(self) -> dict[str, Any]:
        """Build keyword arguments for the synchronous and asynchronous HTTP clients."""
        timeout = (
            self.timeout
            if self.timeout is not None
            else float(os.environ.get("LLAMA_CPP_TIMEOUT", "30.0"))
        )

        return {
            "base_url": self.api_base_url,
            "timeout": timeout,
        }

    def warm_up(self) -> None:
        """
        Initialize the synchronous llama.cpp client.
        """
        if self.client is None:
            http_client = httpx2.Client(**self._client_kwargs())
            self.client = http_client

    async def warm_up_async(self) -> None:
        """
        Initialize the asynchronous llama.cpp client on the serving event loop.
        """
        if self.async_client is None:
            http_client = httpx2.AsyncClient(**self._client_kwargs())
            self.async_client = http_client

    def close(self) -> None:
        """
        Release the synchronous llama.cpp client.
        """
        if self.client is not None:
            self.client.close()
            self.client = None

    async def close_async(self) -> None:
        """
        Release the asynchronous llama.cpp client.
        """
        if self.async_client is not None:
            await self.async_client.aclose()
            self.async_client = None

    def to_dict(self) -> dict[str, Any]:
        """
        Serialize this component to a dictionary.

        :returns:
            The serialized component as a dictionary.
        """
        callback_name = (
            serialize_callable(self.streaming_callback)
            if self.streaming_callback
            else None
        )
        generation_kwargs = self.generation_kwargs.copy()

        return default_to_dict(
            self,
            streaming_callback=callback_name,
            api_base_url=self.api_base_url,
            generation_kwargs=generation_kwargs,
            timeout=self.timeout,
            http_client_kwargs=self.http_client_kwargs,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LlamaCppChatGenerator":
        """
        Deserialize this component from a dictionary.

        :param data: The dictionary representation of this component.
        :returns:
            The deserialized component instance.
        """
        init_params = data.get("init_parameters", {})
        serialized_callback_handler = init_params.get("streaming_callback")

        if serialized_callback_handler:
            data["init_parameters"]["streaming_callback"] = deserialize_callable(
                serialized_callback_handler
            )
        return default_from_dict(cls, data)

    @component.output_types(replies=list[ChatMessage])
    def run(
        self,
        messages: list[ChatMessage] | str,
        streaming_callback: StreamingCallbackT | None = None,
        generation_kwargs: dict[str, Any] | None = None,
    ) -> dict[str, list[ChatMessage]]:
        """
        Invokes chat completion based on the provided messages and generation parameters.

        :param messages:
            A list of ChatMessage instances representing the input messages. If a string is provided, it is converted
            to a list containing a ChatMessage with user role.
        :param streaming_callback:
            A callback function that is called when a new token is received from the stream.
        :param generation_kwargs:
            Additional keyword arguments for text generation. These are merged per key with the
            `generation_kwargs` passed at initialization: keys provided here take precedence, keys set
            only at initialization are kept.

        :returns:
            A dictionary with the following key:
            - `replies`: A list containing the generated responses as ChatMessage instances.
        """
        self.warm_up()

        messages = _normalize_messages(messages)

        if len(messages) == 0:
            return {"replies": []}

        streaming_callback = select_streaming_callback(
            init_callback=self.streaming_callback,
            runtime_callback=streaming_callback,
            requires_async=False,
        )

        api_args = self._prepare_api_call(
            messages=messages,
            streaming_callback=streaming_callback,
            generation_kwargs=generation_kwargs,
        )
        if streaming_callback is not None:
            completions = self._handle_stream_response(api_args, streaming_callback)

        else:
            assert self.client is not None
            response = self.client.post("/completion", json=api_args)
            response.raise_for_status()
            chat_completion = ChatCompletion.model_validate(response.json())
            completions = [
                ChatMessage.from_assistant(
                    text=chat_completion.content,
                    meta=chat_completion.generation_settings
                    | {"stop_type": chat_completion.stop_type},
                )
            ]

        self._finalize_replies(completions)
        return {"replies": completions}

    @component.output_types(replies=list[ChatMessage])
    async def run_async(
        self,
        messages: list[ChatMessage] | str,
        streaming_callback: StreamingCallbackT | None = None,
        generation_kwargs: dict[str, Any] | None = None,
    ) -> dict[str, list[ChatMessage]]:
        """
        Asynchronously invokes chat completion based on the provided messages and generation parameters.

        This is the asynchronous version of the `run` method. It has the same parameters and return values
        but can be used with `await` in async code.

        :param messages:
            A list of ChatMessage instances representing the input messages. If a string is provided, it is converted
            to a list containing a ChatMessage with user role.
        :param streaming_callback:
            A callback function that is called when a new token is received from the stream. Async callbacks are
            preferred; a sync callback is accepted but will run synchronously on the event loop and may block it.
        :param generation_kwargs:
            Additional keyword arguments for text generation. These are merged per key with the
            `generation_kwargs` passed at initialization: keys provided here take precedence, keys set
            only at initialization are kept.

        :returns:
            A dictionary with the following key:
            - `replies`: A list containing the generated responses as ChatMessage instances.
        """
        await self.warm_up_async()

        messages = _normalize_messages(messages)

        if len(messages) == 0:
            return {"replies": []}

        # validate and select the streaming callback
        streaming_callback = select_streaming_callback(
            init_callback=self.streaming_callback,
            runtime_callback=streaming_callback,
            requires_async=True,
        )

        formatted_messages = await self._convert_message_to_api_format_async(messages)

        api_args = self._prepare_api_call(
            messages=messages,
            streaming_callback=streaming_callback,
            generation_kwargs=generation_kwargs,
            formatted_messages=formatted_messages,
        )

        assert (
            self.async_client is not None
        )  # mypy: async_client is built by warm_up_async above

        if streaming_callback is not None:
            completions = await self._handle_async_stream_response(
                api_args, streaming_callback
            )

        else:
            response = await self.async_client.post("/completion", json=api_args)
            response.raise_for_status()
            chat_completion = ChatCompletion.model_validate(response.json())
            completions = [
                ChatMessage.from_assistant(
                    text=chat_completion.content,
                    meta=chat_completion.generation_settings
                    | {"stop_type": chat_completion.stop_type},
                )
            ]

        self._finalize_replies(completions)
        return {"replies": completions}

    def _finalize_replies(self, completions: list[ChatMessage]) -> None:
        """Check generated replies for a truncated finish reason."""
        for message in completions:
            _check_finish_reason(message.meta)

    def _prepare_api_call(
        self,
        *,
        messages: list[ChatMessage],
        streaming_callback: StreamingCallbackT | None = None,
        generation_kwargs: dict[str, Any] | None = None,
        formatted_messages: str | None = None,
    ) -> dict[str, Any]:
        """
        Prepare arguments for a llama.cpp completion request.

        :param messages:
            Chat messages to convert when no preformatted prompt is provided.
        :param streaming_callback:
            Streaming callback used to determine whether to stream the response.
        :param generation_kwargs:
            Runtime generation parameters to merge with initialization parameters.
        :param formatted_messages:
            Preformatted prompt to use instead of converting `messages`.
        :returns:
            Arguments for the llama.cpp completion endpoint.
        """
        # update generation kwargs by merging with the generation kwargs passed to the run method
        generation_kwargs = {**self.generation_kwargs, **(generation_kwargs or {})}

        is_streaming = streaming_callback is not None
        if is_streaming:
            generation_kwargs.setdefault("stream_options", {"include_usage": True})
        num_responses = generation_kwargs.pop("n", 1)

        if is_streaming and num_responses > 1:
            raise ValueError("Cannot stream multiple responses, please set n=1.")
        response_format = generation_kwargs.pop("response_format", None)

        # Adapt ChatMessage instances to the format expected by llama.cpp.
        if formatted_messages is None:
            formatted_messages = self._convert_message_to_api_format(messages)

        base_args = {
            "prompt": formatted_messages,
            "n": num_responses,
            **self._adapt_generation_kwargs(generation_kwargs=generation_kwargs),
        }

        final_args = {**base_args, "stream": is_streaming}

        # We only set the response_format parameter if it's not None since None is not a valid value in the API.
        if response_format:
            final_args["response_format"] = response_format
        return final_args

    def _convert_message_to_api_format(self, messages: list[ChatMessage]) -> str:
        """
        Convert chat messages to a formatted llama.cpp prompt.

        :param messages:
            Chat messages to format.
        :returns:
            The prompt returned by llama.cpp.
        """
        messages_list = self._format_messages_for_template(messages)
        assert self.client is not None
        response = self.client.post("/apply-template", json={"messages": messages_list})
        response.raise_for_status()
        return response.json()["prompt"]

    async def _convert_message_to_api_format_async(
        self, messages: list[ChatMessage]
    ) -> str:
        """
        Convert chat messages to a formatted llama.cpp prompt asynchronously.

        :param messages:
            Chat messages to format.
        :returns:
            The prompt returned by llama.cpp.
        """
        messages_list = self._format_messages_for_template(messages)
        assert self.async_client is not None
        response = await self.async_client.post(
            "/apply-template", json={"messages": messages_list}
        )
        response.raise_for_status()
        return response.json()["prompt"]

    @staticmethod
    def _format_messages_for_template(
        messages: list[ChatMessage],
    ) -> list[dict[str, str]]:
        """
        Format chat messages for llama.cpp's template endpoint.

        :param messages:
            Chat messages to format.
        :returns:
            Messages represented as role and content dictionaries.
        """
        messages_list = []
        for message in messages:
            if message.is_from(ChatRole.SYSTEM):
                messages_list.append({"role": "system", "content": message.text})
            elif message.is_from(ChatRole.USER):
                messages_list.append({"role": "user", "content": message.text})
        return messages_list

    def _adapt_generation_kwargs(
        self, generation_kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Customize how generation kwargs are passed to the API.

        Subclasses can, for example, override this method to wrap parameters in `extra_body` or add `extra_headers`.

        This method receives the merged initialization and runtime generation kwargs, excluding `n` and
        `response_format`, which are handled by `_prepare_api_call`. Subclasses that also need to customize how these
        parameters or other parts of the request are handled can override `_prepare_api_call` instead.

        :param generation_kwargs:
            Merged generation parameters.
        :returns:
            Generation parameters to include in the completion request.
        """
        return generation_kwargs

    def _handle_stream_response(
        self, api_args: dict, callback: SyncStreamingCallbackT
    ) -> list[ChatMessage]:
        """
        Handle a synchronous streaming completion response.

        :param api_args:
            Arguments for the llama.cpp completion endpoint.
        :param callback:
            Callback invoked for each streaming chunk.
        :returns:
            The generated chat message.
        """
        component_info = ComponentInfo.from_component(self)
        assert self.client is not None
        with self.client.sse("/completion", method="POST", json=api_args) as source:
            chunks = []
            for idx, event in enumerate(source):
                stream = Stream.model_validate(event.json())
                chunk = StreamingChunk(
                    content=stream.content, component_info=component_info, index=idx
                )
                chunks.append(chunk)
                callback(chunk)
        return [self._convert_streaming_chunks_to_chat_message(chunks=chunks)]

    async def _handle_async_stream_response(
        self, api_args: dict[str, Any], callback: StreamingCallbackT
    ) -> list[ChatMessage]:
        """
        Handle an asynchronous streaming completion response.

        :param api_args:
            Arguments for the llama.cpp completion endpoint.
        :param callback:
            Callback invoked for each streaming chunk.
        :returns:
            The generated chat message.
        """
        component_info = ComponentInfo.from_component(self)
        chunks: list[StreamingChunk] = []
        assert self.async_client is not None
        async with self.async_client.sse(
            "/completion", method="POST", json=api_args
        ) as source:
            source.response.raise_for_status()
            async for event in source:
                stream = Stream.model_validate(event.json())
                chunk = StreamingChunk(
                    content=stream.content,
                    component_info=component_info,
                    index=len(chunks),
                )
                chunks.append(chunk)
                await _invoke_streaming_callback(callback, chunk)
                if stream.stop:
                    break

        return [self._convert_streaming_chunks_to_chat_message(chunks=chunks)]

    def _convert_streaming_chunks_to_chat_message(
        self, chunks: list[StreamingChunk]
    ) -> ChatMessage:
        """
        Combine streaming chunks into the final ChatMessage.

        Subclasses can override this method to preserve additional fields, such as reasoning details, when combining
        chunks into the final message.

        :param chunks:
            Streaming chunks received from llama.cpp.
        :returns:
            A chat message containing the combined response.
        """
        return _convert_streaming_chunks_to_chat_message(chunks=chunks)


def _check_finish_reason(meta: dict[str, Any]) -> None:
    """
    Warn when a completion is truncated by a generation limit.

    :param meta:
        Metadata associated with the generated chat message.
    """
    if meta.get("stop_type", "") == "limit":
        logger.warning(
            "The completion for index {index} has been truncated before reaching a natural stopping point. "
            "Increase the max_completion_tokens parameter to allow for longer completions.",
            index=meta["index"],
            finish_reason=meta["finish_reason"],
        )
