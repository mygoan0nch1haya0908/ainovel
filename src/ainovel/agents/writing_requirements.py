"""Runtime writing requirements, including workflows with older prompt snapshots."""


def writing_prompt(body: str, step_kind: str) -> str:
    if step_kind != 'WRITING':
        return body
    return body + '''
【单章正文长度要求】只生成当前这一章，不是整批章节。body 必须为 4500–6000 个可见字符，目标约 5200。
计数只包含 body 正文：空格、换行不计，汉字、标点、数字和字母均计入；标题、JSON 字段和解释不计。
按 chapter_plan.scenes 的顺序展开，每个场景的 target_characters 是正文篇幅预算，不是内容摘要字数。
用具体行动、人物互动、阻碍、选择及后果落实已批准目标，不能用概述代替场景，也不能提前完成后续章节剧情。
若有 repair：以 repair.draft 的最新完整草稿为基础，保留情节与因果，在原有场景中扩写；minimum_gap 是最低净增字符数，target_gap 是到目标篇幅的净增字符数。
返回完整修订后的 title 和 body，而不是补充片段或扩写说明；避免删掉原文后重新写成更短的摘要。
结束前检查各场景是否充分展开，再落实已批准的章末钩子；不要把自报字数、重复句子或无关描写当作正文填充。
max_output_tokens 只是容量上限，不是篇幅目标。仅按既定 JSON Schema 输出，不增加字数字段。
'''


def length_requirement() -> dict[str, object]:
    return dict(minimum=4500, maximum=6000, target=5200,
                counting='body_only_non_whitespace_characters_including_punctuation')
