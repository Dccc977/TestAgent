"""Provider preferences for the four workbench workflows."""

import json
from typing import Literal, Annotated

from pydantic import BaseModel, Field, StringConstraints

from config import ModelProvider
from utils.artifacts import write_text_atomic


class WorkflowModels(BaseModel):
    generate: ModelProvider
    review: ModelProvider
    app: ModelProvider
    ego: ModelProvider
    magpie_models: dict[Literal['generate', 'review', 'app', 'ego'], Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=1, max_length=240, pattern=r'^[^\x00-\x1f\x7f]+$')]] = Field(default_factory=dict)

    def for_workflow(self, settings, workflow):
        provider = getattr(self, workflow)
        update = {'QA_MODEL_PROVIDER': provider}
        if provider == 'magpie' and workflow in self.magpie_models:
            update['MAGPIE_MODEL_ID'] = self.magpie_models[workflow]
        return settings.model_copy(update=update)

    @classmethod
    def load(cls, path, settings):
        if path.is_file():
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        return cls(generate=settings.AGENT_RUNTIME, review=settings.AGENT_RUNTIME,
                   app=settings.QA_MODEL_PROVIDER, ego=settings.QA_MODEL_PROVIDER)

    def save(self, path):
        write_text_atomic(str(path), json.dumps(self.model_dump(), ensure_ascii=False, indent=2) + "\n")
