"""Temporarily exclude explicitly tagged viewport previews from exports.

Geometry Nodes groups opt into this contract with the boolean ID property
``send2ue_preview_only``.  No modifier or node-group name is required, so other tools
can use the same export-safe contract without adding another hard-coded name here.
"""

from __future__ import annotations

import bpy


PREVIEW_ONLY_PROPERTY = "send2ue_preview_only"
STATE_KEY = "send2ue_preview_modifier_guard_state"


def is_preview_only_modifier(modifier) -> bool:
    group = getattr(modifier, "node_group", None)
    return bool(
        modifier.type == "NODES"
        and group is not None
        and group.get(PREVIEW_ONLY_PROPERTY, False)
    )


def prepare() -> int:
    """Record each preview before its first write, including partial failures."""
    cleanup()
    state = []
    bpy.app.driver_namespace[STATE_KEY] = state
    try:
        for obj in bpy.data.objects:
            for modifier in obj.modifiers:
                if not is_preview_only_modifier(modifier):
                    continue
                state.append({
                    "object": obj.name_full, "modifier": modifier.name,
                    "session_uid": getattr(obj, "session_uid", None),
                    "uid": getattr(modifier, "persistent_uid", None),
                    "show_viewport": modifier.show_viewport,
                    "show_render": modifier.show_render,
                })
                if modifier.show_viewport:
                    modifier.show_viewport = False
                if modifier.show_render:
                    modifier.show_render = False
                obj.update_tag()
        if state:
            bpy.context.view_layer.update()
        return len(state)
    except Exception:
        cleanup()
        raise


def cleanup() -> int:
    """Resolve live RNA objects by identity and retry only failed restorations."""
    namespace = bpy.app.driver_namespace
    state = namespace.get(STATE_KEY, [])
    if not state:
        namespace.pop(STATE_KEY, None)
        return 0
    by_uid = {getattr(obj, "session_uid", None): obj for obj in bpy.data.objects}
    by_name = {obj.name_full: obj for obj in bpy.data.objects}
    pending = []
    errors = []
    restored = 0
    for item in state:
        try:
            key = item.get("session_uid")
            obj = by_uid.get(key) if key is not None else by_name.get(item["object"])
            if obj is None:
                continue
            uid = item.get("uid")
            modifier = (next((m for m in obj.modifiers if m.persistent_uid == uid), None)
                        if uid is not None else obj.modifiers.get(item["modifier"]))
            if modifier is None or not is_preview_only_modifier(modifier):
                continue
            for attr in ("show_viewport", "show_render"):
                if getattr(modifier, attr) != item[attr]:
                    setattr(modifier, attr, item[attr])
            obj.update_tag()
            restored += 1
        except Exception as exc:
            pending.append(item)
            errors.append(str(exc))
    if pending:
        namespace[STATE_KEY] = pending
    else:
        namespace.pop(STATE_KEY, None)
    if restored:
        bpy.context.view_layer.update()
    if errors:
        raise RuntimeError("Preview restoration failed: " + " / ".join(errors))
    return restored
