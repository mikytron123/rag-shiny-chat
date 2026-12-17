import asyncio
from collections.abc import AsyncGenerator

import httpx2
import msgspec
from appconfig import config
from constants import alpha, collection_name, k
from haystack import Pipeline
from haystack.components.builders import ChatPromptBuilder
from haystack.dataclasses import ChatMessage, StreamingChunk
from haystack_integrations.components.embedders.huggingface_api import (
    HuggingFaceAPITextEmbedder,
)
from haystack_integrations.components.retrievers.weaviate import WeaviateHybridRetriever
from haystack_integrations.document_stores.weaviate import WeaviateDocumentStore
from litestar import Litestar, get, post
from litestar.datastructures import State
from litestar.exceptions import HTTPException
from litestar.params import JSONBody
from litestar.response import ServerSentEvent, ServerSentEventMessage
from litestar.serialization import encode_json
from llama_cpp import LlamaCppChatGenerator
from pydantic import BaseModel, Field
from redistore import RedisStore
from shared.api_models import LllamaCppModels, LlmCompletionSchema, ModelSchema
from telemetry import Telemetry
from weaviatestore import WeaviateStore

import weaviate

LLAMA_CPP_HOST = config.llama_cpp_host
LLAMA_CPP_PORT = config.llama_cpp_port
WEAVIATE_HOST = config.weaviate_host
WEAVIATE_PORT = config.weaviate_port
TEI_HOST = config.tei_host
TEI_PORT = config.tei_port
REDIS_HOST = config.redis_host
REDIS_PORT = config.redis_port
EMBEDDING_MODEL = config.model
LLM = config.llm


class Parameters(BaseModel):
    model: str
    temperature: float = Field(..., ge=0)
    prompt: str


def on_startup(app: Litestar)->None:
    """Initializes database and clients on startup"""

    app.state.telemetry = telemetry

    # Initialize database clients, embedding model, LLM, and guardrails
    db_client = weaviate.connect_to_local(host=WEAVIATE_HOST, port=(WEAVIATE_PORT))
    tei_url = f"http://{TEI_HOST}:{TEI_PORT}"
    text_embedder = HuggingFaceAPITextEmbedder(
        api_type="text_embeddings_inference",
        api_params={"url": tei_url},
    )

    app.state.db_client = WeaviateStore(
        weaviate_client=db_client,
        embedding_client=text_embedder,
        embedding_model=EMBEDDING_MODEL,
        llm=LLM,
    )

    app.state.redis_client = RedisStore(host=REDIS_HOST, port=REDIS_PORT)


def on_shutdown(app: Litestar)->None:
    telemetry: Telemetry = app.state.telemetry
    telemetry.flush()
    client: WeaviateStore = app.state.db_client
    client.close()


def create_template() -> ChatPromptBuilder:
    template = [
        ChatMessage.from_system(
            """You are an AI assistant for answering questions about the Polars python library."""
        ),
        ChatMessage.from_user(
            """You are given the following extracted parts of a long document and a question. Provide a conversational answer.
            If you don't know the answer, just say "Hmm, I'm not sure." Don't try to make up an answer.
            If the question is not about Polars, politely inform them that you are tuned to only answer questions about Polars.
            Question: {{input}}
            =========
            {% for doc in documents %}
                {{ doc.content }}
            {% endfor %}
            =========
            Answer in Markdown"""
        ),
    ]
    prompt_builder = ChatPromptBuilder(template=template, required_variables="*")
    return prompt_builder


def create_chain()->Pipeline:
    weaviate_url = f"http://{WEAVIATE_HOST}:{WEAVIATE_PORT}"
    tei_url = f"http://{TEI_HOST}:{TEI_PORT}"
    text_embedder = HuggingFaceAPITextEmbedder(
        api_type="text_embeddings_inference",
        api_params={"url": tei_url},
    )
    # query_embedding = text_embedder.run(data.prompt)
    document_store = WeaviateDocumentStore(
        url=weaviate_url,
        collection_settings={
            "class": collection_name,
        },
    )
    retriever = WeaviateHybridRetriever(
        document_store=document_store,
        top_k=k,
        alpha=alpha,
    )
    chat_generator = LlamaCppChatGenerator(
        api_base_url=f"http://{LLAMA_CPP_HOST}:{LLAMA_CPP_PORT}",
        generation_kwargs={"n_predict": 1024},
    )

    prompt_builer = create_template()
    rag_pipeline = Pipeline()
    rag_pipeline.add_component("text_embed", text_embedder)
    rag_pipeline.add_component("retriever", retriever)
    rag_pipeline.add_component("prompt_builder", prompt_builer)
    rag_pipeline.add_component("llm", chat_generator)

    rag_pipeline.connect("text_embed.embedding", "retriever.query_embedding")
    rag_pipeline.connect("retriever", "prompt_builder")
    rag_pipeline.connect("prompt_builder.prompt", "llm.messages")

    return rag_pipeline


def retreive_cache(
    vec_db_client: WeaviateStore, redis_client: RedisStore, prompt: str
) -> LlmCompletionSchema | None:
    """Retrieves cached response if available"""

    result = vec_db_client.search_vector_cache(prompt)
    if len(result) == 0:
        vec_db_client.insert_vector_cache(prompt)
        return

    cached_data = redis_client.retrieve_data(result[0])
    if cached_data is None and result[0] != prompt:
        vec_db_client.insert_vector_cache(prompt)
    return cached_data


async def llm_generator(
    state: State,
    data: Parameters,
) -> AsyncGenerator[ServerSentEventMessage, None]:
    """Stream completion chunks and retrieved document links as SSE events."""

    telemetry = state.telemetry
    vec_db_client: WeaviateStore = state.db_client
    redis_client: RedisStore = state.redis_client

    cached_data = retreive_cache(vec_db_client, redis_client, data.prompt)
    if cached_data is not None:
        telemetry.record_cache_request()

        completion: str = cached_data.completion
        link_list: list[str] = cached_data.links

        yield ServerSentEventMessage(
            event="completion", data=encode_json({"completion": completion})
        )
        yield ServerSentEventMessage(
            event="links", data=encode_json({"links": link_list})
        )
        return

    rag_pipeline = create_chain()
    chunks: asyncio.Queue[str | None] = asyncio.Queue()

    async def streaming_callback(chunk: StreamingChunk) -> None:
        await chunks.put(chunk.content)

    async def run_pipeline():
        try:
            return await rag_pipeline.run_async(
                {
                    "text_embed": {"text": data.prompt},
                    "retriever": {"query": data.prompt},
                    "prompt_builder": {"input": data.prompt},
                    "llm": {
                        "streaming_callback": streaming_callback,
                        "generation_kwargs": {"temperature": data.temperature},
                    },
                },
                include_outputs_from={"retriever"},
            )
        finally:
            chunks.put_nowait(None)

    pipeline_task = asyncio.create_task(run_pipeline())
    completion_parts: list[str] = []
    try:
        chunk = await chunks.get()
        while chunk is not None:
            completion_parts.append(chunk)
            yield ServerSentEventMessage(
                event="completion", data=encode_json({"completion": chunk})
            )
            chunk = await chunks.get()

        result = await pipeline_task
    finally:
        if not pipeline_task.done():
            pipeline_task.cancel()
            try:
                await pipeline_task
            except asyncio.CancelledError:
                pass

    documents = result.get("retriever", {}).get("documents", [])
    links = list(
        dict.fromkeys(
            doc.meta["link"] for doc in documents if doc.meta.get("link") is not None
        )
    )
    completion = "".join(completion_parts)
    redis_client.store_data(
        input_string=data.prompt,
        value={"completion": completion, "links": links},
    )

    yield ServerSentEventMessage(event="links", data=encode_json({"links": links}))


@post("/llm/stream")
async def post_llm_stream(
    state: State,
    data: JSONBody[Parameters],
) -> ServerSentEvent:
    return ServerSentEvent(llm_generator(state, data))


@get("models")
async def get_models() -> ModelSchema:
    with httpx2.Client(base_url=f"http://{LLAMA_CPP_HOST}:{LLAMA_CPP_PORT}") as client:
        response = client.get("/models").json()
    models = msgspec.convert(response, LllamaCppModels)

    model_schema = ModelSchema(models=[model.name for model in models.models])
    return model_schema


@post("/llm/invoke")
async def post_llm(
    state: State,
    data: JSONBody[Parameters],
) -> LlmCompletionSchema:
    try:
        telemetry = state.telemetry
        vec_db_client: WeaviateStore = state.db_client
        redis_client: RedisStore = state.redis_client

        cached_data = retreive_cache(vec_db_client, redis_client, data.prompt)

        if cached_data is not None:
            telemetry.record_cache_request()
            return cached_data

        rag_pipeline = create_chain()
        ans = rag_pipeline.run(
            {
                "text_embed": {"text": data.prompt},
                "retriever": {"query": data.prompt},
                "prompt_builder": {"input": data.prompt},
                "llm": {
                    "generation_kwargs": {"temperature": data.temperature},
                },
            },
            include_outputs_from={"retriever"},
        )
        documents = ans.get("retriever", {}).get("documents", [])
        links_list = list(
            dict.fromkeys(
                doc.meta["link"]
                for doc in documents
                if doc.meta.get("link") is not None
            )
        )
        completion = ans.get("llm", {}).get("replies", [])[0].text

        redis_value = {"completion": completion, "links": links_list}
        redis_client.store_data(input_string=data.prompt, value=redis_value)

        return LlmCompletionSchema(completion=completion, links=links_list)
    except Exception as e:
        print(e)
        raise HTTPException(status_code=400, detail=str(e))


telemetry = Telemetry()
plugins = telemetry.get_plugins()

app = Litestar(
    [get_models, post_llm, post_llm_stream],
    on_startup=[on_startup],
    on_shutdown=[on_shutdown],
    plugins=plugins,
)
