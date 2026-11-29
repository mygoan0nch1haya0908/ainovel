from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class RevisionDraftInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    kind: Literal['plan', 'content']
    source_workflow_id: str
    source_batch_id: str | None = None
    chapter_ordinals: list[int] = Field(default_factory=list)
    feedback: str = Field(max_length=16000)
    changes_plan: bool = False

    @model_validator(mode='after')
    def validate_scope(self):
        self.feedback = self.feedback.strip()
        if not self.feedback or not self.source_workflow_id.strip():
            raise ValueError('feedback and source are required')
        if len(self.chapter_ordinals) != len(set(self.chapter_ordinals)) or any(n < 1 or n > 5 for n in self.chapter_ordinals):
            raise ValueError('invalid chapter selection')
        if self.kind == 'content' and (not self.source_batch_id or not self.chapter_ordinals):
            raise ValueError('content revision requires batch and chapters')
        if self.kind == 'plan' and self.chapter_ordinals:
            raise ValueError('plan revision covers entire batch')
        return self


class RevisionSourceView(BaseModel):
    plan: dict
    plan_artifact_id: str
    chapters: list[dict] = Field(default_factory=list)
    rejection_reason: str = ''
    rejection_id: str | None = None
    baseline: dict

