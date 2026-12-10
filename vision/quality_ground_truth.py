"""Strict per-Object UID ground-truth records for real quality validation."""
from copy import deepcopy
import json
from pathlib import Path


REAL_SOURCES={'REAL_LIVE','REAL_REPLAY'}
LABELS={'OK','MISSING','BROKEN','WRONG_MODEL'}
DISPOSITIONS={'ACCEPT_FOR_VALIDATION','EXCLUDE_OCCLUDED','EXCLUDE_AMBIGUOUS','EXCLUDE_OTHER'}


def validate_ground_truth_record(value):
    if not isinstance(value,dict) or value.get('schema_version')!='vision-quality-ground-truth/v1':
        raise ValueError('Unsupported ground-truth schema')
    if value.get('source') not in REAL_SOURCES:
        raise ValueError('Ground truth accepts REAL_LIVE/REAL_REPLAY only; synthetic/test is forbidden')
    for key in ('vision_session_id','tracking_generation','object_uid','recipe_revision','reviewed_by','reviewed_at_utc'):
        if not isinstance(value.get(key),str) or not value[key].strip():
            raise ValueError(f'Missing ground-truth identity/review field: {key}')
    disposition=value.get('review_disposition')
    if disposition not in DISPOSITIONS:
        raise ValueError('Unknown review disposition')
    label=value.get('quality_label')
    if disposition=='ACCEPT_FOR_VALIDATION' and label not in LABELS:
        raise ValueError('Accepted real record requires one official quality label')
    if disposition!='ACCEPT_FOR_VALIDATION' and label is not None:
        raise ValueError('Excluded record must not carry a quality label')
    evidence=value.get('evidence') or {}
    if (not isinstance(evidence.get('frames_sha256'),str) or len(evidence['frames_sha256'])!=64
            or not isinstance(evidence.get('frame_ids'),list) or not evidence['frame_ids']
            or any(not isinstance(x,str) or not x for x in evidence['frame_ids'])):
        raise ValueError('Immutable frames hash and non-empty frame IDs required')
    if not isinstance(value.get('defect_notes'),str) or not value['defect_notes'].strip():
        raise ValueError('Operator defect/OK evidence notes required')
    return deepcopy(value)


def save_ground_truth_record(path,value):
    record=validate_ground_truth_record(value); path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('x',encoding='utf-8') as stream:
        stream.write(json.dumps(record,indent=2,ensure_ascii=False,allow_nan=False)+'\n')
    return record
