"""Versioned Product Recipe persistence with a hard production approval gate."""
from copy import deepcopy
import json
from pathlib import Path

from vision.quality_decision import QualityRecipe


def validate_recipe_document(value, *, usage='production'):
    if usage not in ('production', 'diagnostic'):
        raise ValueError('Recipe usage must be production or diagnostic')
    if not isinstance(value, dict):
        raise ValueError('Recipe document must be an object')
    for key in ('product_identity', 'model_identity', 'review_status', 'source_evidence'):
        if not isinstance(value.get(key), dict):
            raise ValueError(f'Missing recipe provenance: {key}')
    model = value['model_identity']
    if (model.get('profile') != value.get('model_profile')
            or not isinstance(model.get('sha256'), str) or len(model['sha256']) != 64):
        raise ValueError('Model identity/profile mismatch')
    if usage == 'production':
        approval = value.get('approval') or {}
        if (value.get('approval_status') != 'APPROVED'
                or not all(isinstance(approval.get(k), str) and approval[k].strip()
                           for k in ('approved_by', 'approved_at_utc', 'approval_evidence'))):
            raise ValueError('Production recipe requires explicit operator approval record')
    return QualityRecipe(value, allow_unapproved=usage == 'diagnostic')


def load_recipe(path, *, usage='production'):
    value = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    return validate_recipe_document(value, usage=usage)


def save_recipe_draft(path, value):
    if value.get('approval_status') != 'PROPOSED':
        raise ValueError('Draft writer accepts PROPOSED recipes only')
    validate_recipe_document(value, usage='diagnostic')
    content = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        stream.write(content+'\n')
    return deepcopy(value)


def save_approved_recipe(path, value):
    """Persist a reviewed revision only when its explicit approval record is complete."""
    if value.get('approval_status') != 'APPROVED':
        raise ValueError('Approved writer requires approval_status=APPROVED')
    validate_recipe_document(value, usage='production')
    content=json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False)
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x',encoding='utf-8') as stream:
        stream.write(content+'\n')
    return deepcopy(value)
