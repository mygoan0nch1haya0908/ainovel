from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

from pydantic import BaseModel, ValidationError
from ainovel.agents.contracts import ChapterDraft
from ainovel.services.counting import count_visible_characters
from ainovel.providers.diagnostics import FailureReason, ResponseFailure

from ainovel.providers.contracts import (
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ProviderError,
    ProviderProtocolError,
    ProviderUnavailable,
)

ResultType = TypeVar("ResultType", bound=BaseModel)
INVALID_PROVIDER_RESPONSE = "provider returned an invalid response"


@dataclass(frozen=True)
class AgentRunResult(Generic[ResultType]):
    result: ResultType
    response: ModelResponse


class AgentRunner:
    def run(
        self, provider: ModelProvider, request: ModelRequest, result_type: type[ResultType]
    ) -> ResultType:
        return self.run_with_response(provider, request, result_type).result

    def run_with_response(
        self, provider: ModelProvider, request: ModelRequest, result_type: type[ResultType]
    ) -> AgentRunResult[ResultType]:
        try:
            response = provider.generate(request)
        except ProviderError:
            raise
        except Exception:
            raise ProviderUnavailable("provider is unavailable") from None
        response = self._validate_provider_response(response)
        structured = response.structured
        from ainovel.agents.contracts import PlotPointBatchPlanDraft
        if result_type is PlotPointBatchPlanDraft:
            from ainovel.agents.plan_bindings import restore_missing_bindings
            structured = restore_missing_bindings(structured, request.input_payload)
        from ainovel.agents.correction_contracts import CorrectionProposal
        if result_type is CorrectionProposal:
            from ainovel.agents.correction_paths import normalize_correction_paths
            structured = normalize_correction_paths(structured, request.input_payload)
        validation_type = result_type
        try:
            if result_type is CorrectionProposal and request.input_payload.get('format') == 'correction_context_v2':
                from ainovel.agents.correction_contracts import CompactCorrectionProposal
                from ainovel.services.correction_context import expand_compact_correction
                validation_type = CompactCorrectionProposal
                structured = expand_compact_correction(structured, request.input_payload)
                validation_type = result_type
            result = result_type.model_validate(structured)
        except (ValidationError, ValueError) as validation_error:
            reason = FailureReason.SCHEMA
            count = None
            if result_type is ChapterDraft:
                title = response.structured.get('title')
                body = response.structured.get('body')
                if isinstance(title, str) and isinstance(body, str):
                    if not title.strip() or not body.strip():
                        reason = FailureReason.CHAPTER_EMPTY
                    else:
                        count = count_visible_characters(body)
                        if count < 4500:
                            reason = FailureReason.TOO_SHORT
                        elif count > 6000:
                            reason = FailureReason.TOO_LONG
            failure = ResponseFailure(
                reason, visible_count=count, response=response
            )
            from ainovel.providers.llm_diagnostic import diagnostic_for_error
            failure.diagnostic = diagnostic_for_error(failure)
            from ainovel.agents.schema_diagnostics import safe_schema_issues
            failure.schema_issues = safe_schema_issues(
                validation_error.errors(include_input=False, include_context=False, include_url=False)
                if isinstance(validation_error, ValidationError) else [{'loc': ['corrections'], 'type': 'value_error'}],
                validation_type.model_json_schema(),
            )
            failure.schema_name = validation_type.__name__
            from ainovel.agents.contracts import ChapterSummaryDelta
            if result_type is ChapterSummaryDelta:
                from ainovel.agents.schema_diagnostics import json_type
                failure.schema_name = 'ChapterSummaryDelta'
                for issue in failure.schema_issues:
                    if issue['loc'] in (['summary'], ['state_delta']):
                        field = issue['loc'][0]
                        issue['expected_type'] = 'string' if field == 'summary' else 'object'
                        issue['actual_type'] = json_type(structured[field]) if field in structured else 'missing'
            raise failure from None
        return AgentRunResult(result=result, response=response)

    @staticmethod
    def _validate_provider_response(response: object) -> ModelResponse:
        if not isinstance(response, ModelResponse):
            raise ProviderProtocolError(INVALID_PROVIDER_RESPONSE) from None
        if not isinstance(response.structured, dict) or not all(
            isinstance(key, str) for key in response.structured
        ):
            raise ProviderProtocolError(INVALID_PROVIDER_RESPONSE) from None
        if response.text is not None and not isinstance(response.text, str):
            raise ProviderProtocolError(INVALID_PROVIDER_RESPONSE) from None
        if response.provider_response_id is not None and not isinstance(
            response.provider_response_id, str
        ):
            raise ProviderProtocolError(INVALID_PROVIDER_RESPONSE) from None
        for value in (response.input_tokens, response.output_tokens):
            if value is not None and (type(value) is not int or value < 0):
                raise ProviderProtocolError(INVALID_PROVIDER_RESPONSE) from None
        if type(response.latency_ms) is not int or response.latency_ms < 0:
            raise ProviderProtocolError(INVALID_PROVIDER_RESPONSE) from None
        return response
