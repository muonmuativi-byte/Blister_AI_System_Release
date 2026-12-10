"""Two explicit detection schemas; no quality/routing or hardware decisions."""
from collections import Counter
from pathlib import Path

V0_NAMES = {0: "Blister"}
V1_NAMES = {0: "blister_full", 1: "blister_partial", 2: "pocket_empty",
            3: "pocket_ok", 4: "pocket_wrong"}
BLISTER_CLASSES = frozenset(("Blister", "blister_full", "blister_partial"))
POCKET_CLASSES = ("pocket_empty", "pocket_ok", "pocket_wrong")


def profile_for(names, task="detect"):
    if task != "detect":
        raise ValueError(f"Incompatible model task {task!r}; require detect")
    if names == V0_NAMES:
        return "V0_BLISTER"
    if names == V1_NAMES:
        return "V1_BLISTER_POCKET"
    raise ValueError(f"Incompatible class schema: {names!r}; require V0 Blister or verified five-class V1")


def model_info(model, path, sha256):
    profile = profile_for(model.names, getattr(model, "task", None))
    checkpoint = getattr(model, "ckpt", None) or {}
    args = checkpoint.get("train_args") or {}
    return dict(profile=profile, task=model.task, class_count=len(model.names), names=dict(model.names),
                path=str(Path(path).resolve()), sha256=sha256, version=checkpoint.get("version"),
                training_date=checkpoint.get("date"), training_data_reference=args.get("data"),
                dataset_provenance="UNVERIFIED", expected_pockets=None, recipe_status="TBD",
                quality_mapping="UNVERIFIED", quality_status="NOT_EVALUATED",
                inference_imgsz=640 if profile == "V0_BLISTER" else 960)


def group_pockets(parents, pockets):
    """Full pocket bbox inside exactly one parent; multiple candidates never tie-break."""
    for parent in parents:
        parent.update(pockets=[], pocket_counts={name: 0 for name in POCKET_CLASSES},
                      expected_pockets=None, quality_status="NOT_EVALUATED",
                      quality_reason="NO_VERIFIED_RECIPE_OR_QUALITY_MAPPING")
    for pocket in pockets:
        x1, y1, x2, y2 = pocket["bbox_xyxy_px"]
        candidates = []
        for i, parent in enumerate(parents):
            a, b, c, d = parent["bbox_xyxy_px"]
            if a <= x1 and b <= y1 and x2 <= c and y2 <= d:
                candidates.append(i)
        status = "ASSIGNED" if len(candidates) == 1 else ("AMBIGUOUS" if candidates else "UNASSIGNED")
        pocket.update(ownership_status=status, candidate_parent_indices=candidates,
                      parent_detection_index=candidates[0] if status == "ASSIGNED" else None,
                      parent_track_id=None, quality_status="NOT_EVALUATED",
                      ownership_reason="FULL_BBOX_IN_EXACTLY_ONE_PARENT" if status == "ASSIGNED"
                      else "MULTIPLE_CONTAINING_PARENTS" if candidates else "NO_FULLY_CONTAINING_PARENT")
        if status == "ASSIGNED":
            parent = parents[candidates[0]]
            parent["pockets"].append(dict(pocket))
            parent["pocket_counts"][pocket["class_name"]] += 1
    return pockets


def ambiguous_parents(parents):
    """Defer near-duplicate parent boxes; never merge two physical products by class."""
    blocked = set()
    for i, a in enumerate(parents):
        x1, y1, x2, y2 = a["bbox_xyxy_px"]
        for j, b in enumerate(parents[:i]):
            u1, v1, u2, v2 = b["bbox_xyxy_px"]
            intersection = max(0, min(x2, u2)-max(x1, u1))*max(0, min(y2, v2)-max(y1, v1))
            union = (x2-x1)*(y2-y1)+(u2-u1)*(v2-v1)-intersection
            if intersection/union >= .85:
                blocked.update((i, j))
    return blocked


def attach_observations(snapshot, observations):
    """Attach frame-local pocket evidence after existing tracker association."""
    decisions = {observations["parent_indices"][d["detection_index"]]: d for d in snapshot["detections"]}
    pockets = observations["pockets"]
    for p in pockets:
        owner = decisions.get(p["parent_detection_index"])
        p["parent_track_id"] = owner["track_id"] if owner else None
        p["track_link_status"] = ("LINKED" if p["parent_track_id"] else
                                  "PARENT_TRACK_UNRESOLVED" if p["parent_detection_index"] is not None else p["ownership_status"])
    for parent_index, decision in decisions.items():
        decision["detection"]["pockets"] = [dict(p) for p in pockets if p["parent_detection_index"] == parent_index]
    for tr in snapshot["active_tracks"]:
        if tr["state"] == "LOST":
            tr.update(pockets=[], pocket_counts=None, pocket_evidence_status="NOT_OBSERVED")
            continue
        assigned = [dict(p) for p in pockets if p["parent_track_id"] == tr["track_id"]]
        counts = Counter(p["class_name"] for p in assigned)
        tr.update(pockets=assigned, pocket_counts={name: counts[name] for name in POCKET_CLASSES},
                  expected_pockets=None, pocket_evidence_status="CURRENT_FRAME_ONLY",
                  quality_reason="NO_VERIFIED_RECIPE_OR_QUALITY_MAPPING")
    snapshot.update(raw_detections=observations["raw_detections"], pockets=pockets,
                    unresolved_blisters=observations["unresolved_blisters"],
                    pocket_ownership_counts=dict(Counter(p["ownership_status"] for p in pockets)),
                    unlinked_pockets=sum(p["parent_track_id"] is None for p in pockets),
                    quality_reason="NO_VERIFIED_RECIPE_OR_QUALITY_MAPPING")
