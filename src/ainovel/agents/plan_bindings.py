"""Restore only missing routing metadata from the request's reserved chapter slots."""
from copy import deepcopy

FIELDS = ('slot_id', 'point_id', 'point_ordinal')


def planning_prompt(body, schema):
    if schema.get('title') != 'PlotPointBatchPlanDraft':
        return body
    return body + '\n每章必须包含 slot_id、point_id、point_ordinal：从 stage.slots 对应项逐字复制 node_id 到 slot_id，复制 point_id 和整数 point_ordinal。ordinal 是本批从1开始的连续序号，不是全书章号。绑定示例：若预留项为 {"ordinal":1,"node_id":"p1:2","point_id":"p1","point_ordinal":2}，该章必须输出 {"ordinal":1,"slot_id":"p1:2","point_id":"p1","point_ordinal":2,...}；省略号仅说明仍需按 Schema 输出 title、goal、ending_hook 和 scenes，不得作为实际 JSON 内容。'


def restore_missing_bindings(payload, request_payload):
    stage = request_payload.get('stage')
    if not isinstance(stage, dict) or stage.get('format') != 'plot_points_v1':
        return payload
    slots, chapters = stage.get('slots'), payload.get('chapters')
    if not isinstance(slots, list) or not isinstance(chapters, list) or not 1 <= len(slots) <= 5 or len(slots) != len(chapters):
        return payload
    bindings = []
    for ordinal, (slot, chapter) in enumerate(zip(slots, chapters), 1):
        if not isinstance(slot, dict) or not isinstance(chapter, dict):
            return payload
        if any(type(item.get('ordinal')) is not int or item['ordinal'] != ordinal for item in (slot, chapter)):
            return payload
        binding = dict(slot_id=slot.get('node_id'), point_id=slot.get('point_id'), point_ordinal=slot.get('point_ordinal'))
        if type(binding['point_ordinal']) is not int or not 1 <= binding['point_ordinal'] <= 100:
            return payload
        if not isinstance(binding['point_id'], str) or binding['slot_id'] != f"{binding['point_id']}:{binding['point_ordinal']}":
            return payload
        if any(field in chapter and (type(chapter[field]) is not type(value) or chapter[field] != value) for field, value in binding.items()):
            return payload
        bindings.append(binding)
    if len({binding['slot_id'] for binding in bindings}) != len(bindings):
        return payload
    adapted = deepcopy(payload)
    for chapter, binding in zip(adapted['chapters'], bindings):
        for field, value in binding.items():
            chapter.setdefault(field, value)
    return adapted


def restored_fields(raw, validated):
    chapters = raw.get('chapters') if isinstance(raw, dict) else None
    if not isinstance(chapters, list) or len(chapters) != len(validated['chapters']):
        return []
    return [{'ordinal': index, 'fields': [field for field in FIELDS if field not in chapter]}
            for index, chapter in enumerate(chapters, 1)
            if isinstance(chapter, dict) and any(field not in chapter for field in FIELDS)]
