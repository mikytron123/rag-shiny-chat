import httpx2
import msgspec
from appconfig import config
from shared.api_models import ModelSchema
from shiny import App, Inputs, Outputs, Session, ui

SERVER_HOST = config.server_host
SERVER_PORT = config.server_port
client = httpx2.Client(base_url=f"http://{SERVER_HOST}:{SERVER_PORT}", timeout=120)

decoder = msgspec.json.Decoder(type=ModelSchema)

# Get available models from the server
r = client.get("/models")
choices = decoder.decode(r.content).models

app_ui = ui.page_fluid(
    ui.panel_title("LLM RAG chat bot"),
    ui.layout_sidebar(
        ui.sidebar(
            ui.input_select(id="model", label="Llama cpp models", choices=choices),
            ui.input_slider(
                id="input_temp",
                label="Temperature",
                min=0.0,
                max=2.0,
                value=0.0,
                step=0.1,
            ),
            open="closed",
            width=400,
        ),
        ui.chat_ui("chat"),
    ),
)


def server(input: Inputs, output: Outputs, session: Session) -> None:
    chat = ui.Chat(id="chat")

    async def response_to_iterator(payload: dict):
        links_list: list[str] = []
        with client.sse("/llm/stream", method="POST", json=payload) as source:
            for idx, event in enumerate(source):
                event_json = event.json()
                if event.event == "completion":
                    yield event_json["completion"]
                elif event.event == "links":
                    links_list = event_json["links"]
                else:
                    raise ValueError(f"unhandled event {event.event}")
            yield "\n\nCitations\n"
            for link in links_list:
                yield f"- {link}\n"

    @chat.on_user_submit
    async def _():
        result = chat.user_input()
        if result is not None:
            query, _ = result
        payload = {
            "model": input.model(),
            "temperature": input.input_temp(),
            "prompt": query,
        }
        response_iter = response_to_iterator(payload)
        await chat.append_message_stream(response_iter)


app = App(app_ui, server)
