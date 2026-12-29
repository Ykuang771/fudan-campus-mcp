"""Avoid rebuilding identical result schemas during FastMCP registration."""
from copy import deepcopy
from pydantic import BaseModel

_registered = {}


class SharedResult(BaseModel):
    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        if args or set(kwargs) != {"schema_generator"}:
            return super().model_json_schema(*args, **kwargs)
        key = (cls, kwargs["schema_generator"])
        if key not in _registered:
            _registered[key] = super().model_json_schema(**kwargs)
        return deepcopy(_registered[key])


def finish_registration():
    _registered.clear()


# Only narrow the published descriptions of shared result types. FastMCP still
# validates the original models, including error paths and required fields.
_WEEK = "semester_id day week week_start week_end"
_FIELDS = {
    "jw_semesters": "semesters " + _WEEK,
    "jw_teaching_week": _WEEK,
    "jw_selected_courses": "semester_id selected_courses",
    "jw_lessons": "semester_id lessons page total_pages total",
    "jw_syllabus": "lesson_id syllabus_url sections assessments text",
    "forum_latest": "items",
    "forum_search": "items tags",
    "forum_divisions": "divisions",
    "forum_thread": "items",
    "forum_my": "items",
    "forum_messages": "messages",
    "forum_course_reviews": "course_groups course reviews",
    "forum_reply": "items",
    "forum_post": "items",
    "forum_like": "items",
    "elearning_courses": "items",
    "elearning_course_updates": "items sources",
    "elearning_assignment_detail": "items",
    "elearning_course_files": "items page has_more_pages",
    "elearning_read_file": "items file_pages",
}


def published_result(name, schema):
    """Prune unreachable definitions in a fresh wire_schema copy only."""
    fields = _FIELDS.get(name.removeprefix("fudan_"))
    if fields is None or not schema or "properties" not in schema:
        return schema
    keep = {"source", "status", "message", "fetched_at", "truncated", *fields.split(),
            *schema.get("required", ())}
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k in keep}
    definitions = schema.pop("$defs", {})
    if name.startswith("fudan_elearning_") and name != "fudan_elearning_assignment_detail":
        item = definitions.get("Item", {})
        if "detail" not in item.get("required", ()):
            item.get("properties", {}).pop("detail", None)

    used = {}

    def visit(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                key = ref.split("/")[2]
                if key not in used and key in definitions:
                    used[key] = definitions[key]
                    visit(used[key])
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(schema)
    if used:
        schema["$defs"] = used
    return schema
