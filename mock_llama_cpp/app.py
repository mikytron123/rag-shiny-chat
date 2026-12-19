from collections.abc import AsyncGenerator
from typing import Any, Literal

import msgspec
from litestar import Litestar, get, post
from litestar.params import JSONBody
from litestar.response import Response
from litestar.response.sse import ServerSentEvent, ServerSentEventMessage
from litestar.serialization import encode_json


class Stream(msgspec.Struct):
    """Response model for an event in a llama.cpp streaming response."""

    index: int
    content: str
    stop: bool

class LlamaCppModel(msgspec.Struct):
    name: str
    model: str
    capabilities: list[str]


class LlamaCppModels(msgspec.Struct):
    models: list[LlamaCppModel]


class Message(msgspec.Struct):
    role: Literal["user", "system"]
    content: str


class Template(msgspec.Struct):
    messages: list[Message]


class TemplateResponse(msgspec.Struct):
    prompt: str


class Completion(msgspec.Struct):
    prompt: str
    stream: bool
    n_predict: int = 100


class ChatCompletion(msgspec.Struct):
    """Response model for a llama.cpp completion request."""

    index: int
    content: str
    stop: bool
    model: str
    stop_type: str


@get("/models")
async def models() -> LlamaCppModels:
    return LlamaCppModels(
        models=[
            LlamaCppModel(name="mock-llm", model="llm", capabilities=["completion"])
        ]
    )


@post("/apply-template",sync_to_thread=False)
def template(data: JSONBody[Template]) -> TemplateResponse:
    return TemplateResponse(prompt=" ".join(dd.content for dd in data.messages))

async def response_builder(
    sentence: str,
) -> AsyncGenerator[ServerSentEventMessage, None]:
    words = sentence.split()
    for idx, word in enumerate(words):
        yield ServerSentEventMessage(
            event="completion",
            data=encode_json(Stream(index=idx, content=word, stop=False)),
        )
    yield ServerSentEventMessage(
        event="completion",
        data=encode_json(Stream(index=len(words), content="", stop=True)),
    )
    yield ServerSentEventMessage(
        event="links", data=encode_json({"links": ["http://example.com"]})
    )
        

@post("/completion")
async def completion(data: JSONBody[Completion]) -> Response[Any]:
    if data.stream == False:
        return Response(
            content=ChatCompletion(
                index=0,
                content=data.prompt,
                stop=True,
                model="mock llm",
                stop_type="eos",
            ),
            media_type="application/json",
        )
    else:
        return ServerSentEvent(response_builder(data.prompt))
        
app = Litestar([models, template,completion])
