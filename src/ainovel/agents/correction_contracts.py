"""Versioned, untrusted proposals; parsing never authorizes applying a change."""
import re
from typing import Annotated, Literal
from pydantic import Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError
from ainovel.agents.contracts import AgentSchema, ChapterSummaryDelta

Nonblank = Annotated[str, StringConstraints(min_length=1, pattern=r'\S')]
Hash = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]


class EvidenceRef(AgentSchema):
    source_type: Literal['chapter_draft','approved_plan','constitution','character_entity']
    source_id: Nonblank
    source_version: Nonblank
    content_hash: Hash
    field_path: Nonblank
    start: int = Field(ge=0, strict=True)
    end: int = Field(gt=0, strict=True)
    quote: Nonblank

    @model_validator(mode='after')
    def valid_interval(self):
        if self.end <= self.start or self.end-self.start != len(self.quote):
            raise PydanticCustomError('evidence_interval_invalid', 'evidence interval must match exact Unicode quote')
        return self


class NameCorrection(AgentSchema):
    summary_id: Nonblank
    summary_hash: Hash
    path: Nonblank = Field(description='JSON Pointer to a summary leaf, e.g. /state_delta/case_status/employer; never a dotted path')
    old_value: Nonblank
    new_value: Nonblank
    entity_id: Nonblank | None
    role: Nonblank
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=16)

    @field_validator('path')
    @classmethod
    def safe_pointer(cls, value):
        if (value != '/summary' and not value.startswith('/state_delta/')) or re.search(r'~(?![01])',value):
            raise PydanticCustomError('correction_path_invalid', 'only summary and state-delta leaf paths are allowed')
        if any(not part for part in value.split('/')[1:]):
            raise PydanticCustomError('correction_path_invalid', 'empty pointer segment')
        return value

    @model_validator(mode='after')
    def actual_change(self):
        if self.old_value == self.new_value:
            raise PydanticCustomError('correction_unchanged', 'correction must change a value')
        return self


class CorrectionProposal(AgentSchema):
    corrections: list[NameCorrection] = Field(max_length=20)
    unresolved_reasons: list[Nonblank] = Field(max_length=20)


class CompactNameCorrection(AgentSchema):
    target_id: str = Field(pattern=r'^t[1-9][0-9]?$')
    new_value: str = Field(min_length=1, max_length=120, pattern=r'\S')
    evidence_ids: list[Annotated[str, StringConstraints(pattern=r'^e[1-9][0-9]?$')]] = Field(min_length=2, max_length=6)


class CompactCorrectionProposal(AgentSchema):
    corrections: list[CompactNameCorrection] = Field(max_length=20)
    unresolved_reasons: list[Annotated[str, StringConstraints(min_length=1, max_length=240)]] = Field(max_length=20)


class CharacterObservation(AgentSchema):
    observation_key: Nonblank
    name: Nonblank
    identity: str
    entity_id: Nonblank | None
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=16)


class ChapterSummaryWithCharacters(ChapterSummaryDelta):
    character_observations: list[CharacterObservation] = Field(max_length=30)

    @model_validator(mode='after')
    def unique_observations(self):
        keys=[value.observation_key for value in self.character_observations]
        if len(keys)!=len(set(keys)):
            raise ValueError('duplicate observation key')
        return self


class CharacterExtraction(AgentSchema):
    character_observations: list[CharacterObservation] = Field(max_length=30)

    @model_validator(mode='after')
    def unique_observations(self):
        keys = [item.observation_key for item in self.character_observations]
        if len(keys) != len(set(keys)):
            raise ValueError('duplicate observation key')
        return self
