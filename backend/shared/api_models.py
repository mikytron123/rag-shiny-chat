import msgspec


class LlamaCppModel(msgspec.Struct):
    name: str
    model: str
    capabilities: list[str]


class LllamaCppModels(msgspec.Struct):
    models: list[LlamaCppModel]


class ModelSchema(msgspec.Struct):
    models: list[str]


class LlmCompletionSchema(msgspec.Struct):
    completion: str
    links: list[str]
