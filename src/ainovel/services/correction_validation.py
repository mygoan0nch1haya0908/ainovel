"""Conservative local checks, never a general JSON patch or prose rewriter."""
from copy import deepcopy
import re

ROLE_LABELS = {'employer': '雇主'}


def canonical_role(role):
    return ROLE_LABELS.get(role, role)


def conflicting_role_binding(text, role, name):
    """A missing label may need interpretation; a different explicit name conflicts."""
    labels = re.finditer(re.escape(canonical_role(role)) + r'\s*[:：]\s*', text)
    return any(not re.match(re.escape(name) + r'(?=$|[\s，。；,.;\n])', text[m.end():]) for m in labels)


def name_and_qualifier(value):
    """Only the name may change; a parenthesized identity note remains exact."""
    match=re.fullmatch(r'([^（）()\n]{1,120})(（[^（）()\n]*）|\([^（）()\n]*\))?',value)
    if not match:
        raise ValueError('unsupported composite name field')
    return match.group(1),match.group(2) or ''


def name_edit(old_value,new_value):
    old_name,old_note=name_and_qualifier(old_value)
    new_name,new_note=name_and_qualifier(new_value)
    if old_note!=new_note or old_name==new_name:
        raise ValueError('name correction must preserve identity qualifier')
    return old_name,new_name


def replace_name_leaf(payload, path, old_value, new_value):
    if (not isinstance(path,str) or not path.startswith('/state_delta/')
            or re.search(r'~(?![01])',path)):
        raise ValueError('unsupported correction target')
    parts=[part.replace('~1','/').replace('~0','~') for part in path.split('/')[1:]]
    if any(not part for part in parts) or not old_value or not new_value or old_value==new_value:
        raise ValueError('invalid name correction')
    result=deepcopy(payload)
    node=result
    for part in parts[:-1]:
        if not isinstance(node,dict) or part not in node:
            raise ValueError('missing correction target')
        node=node[part]
    if not isinstance(node,dict) or not isinstance(node.get(parts[-1]),str) or node[parts[-1]]!=old_value:
        raise ValueError('correction old value mismatch')
    node[parts[-1]]=new_value
    return result


def explicit_role_binding(text,role,name,old_name):
    """Accept only an explicit single role label, not co-occurrence or similarity."""
    if not all(isinstance(value,str) and value.strip() for value in (text,role,name,old_name)):
        return False
    if old_name in text or any(word in text for word in ('别名','化名','冒充','疑似','可能','不是','并非','假称','alias')):
        return False
    labels=list(re.finditer(re.escape(canonical_role(role))+r'\s*[:：]\s*',text))
    if len(labels)!=1:
        return False
    tail=text[labels[0].end():]
    return bool(re.match(re.escape(name)+r'(?=$|[\s，。；,.;\n])',tail))
