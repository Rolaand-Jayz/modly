"""Registry and dispatcher for video operations.

Param handling follows services.image_ops.registry (defaults, type checks,
clamping to min/max, unknown keys rejected), plus two param types video needs:
"string" and "string_list".
"""

import re
from copy import deepcopy
from math import isfinite
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional

from .types import VideoOp, VideoOpContext, VideoOpInputError, VideoOpNotFoundError, VideoOpResult

_OP_ID = re.compile(r"^[a-z][a-z0-9_-]*$")
MAX_LIST_ITEMS = 256


def _validate_param(parameter_id: str, value: Any, schema: Mapping[str, Any]) -> Any:
    param_type = schema.get("type")

    if param_type == "boolean":
        if not isinstance(value, bool):
            raise TypeError(f"Parameter {parameter_id!r} must be a boolean")
        return value

    if param_type == "select":
        allowed = {option["value"] for option in schema.get("options", [])}
        if allowed and value not in allowed:
            raise ValueError(f"Parameter {parameter_id!r} must be one of {sorted(allowed)}")
        return value

    if param_type in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"Parameter {parameter_id!r} must be numeric")
        if isinstance(value, float) and not isfinite(value):
            raise ValueError(f"Parameter {parameter_id!r} must be finite")
        if param_type == "int":
            if isinstance(value, float) and not value.is_integer():
                raise TypeError(f"Parameter {parameter_id!r} must be an integer")
            value = int(value)
        else:
            value = float(value)
        if schema.get("min") is not None:
            value = max(schema["min"], value)
        if schema.get("max") is not None:
            value = min(schema["max"], value)
        return value

    if param_type == "string":
        if not isinstance(value, str):
            raise TypeError(f"Parameter {parameter_id!r} must be a string")
        return value

    if param_type == "string_list":
        if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
            raise TypeError(f"Parameter {parameter_id!r} must be a list of strings")
        if len(value) > MAX_LIST_ITEMS:
            raise ValueError(f"Parameter {parameter_id!r} accepts at most {MAX_LIST_ITEMS} items")
        return list(value)

    return value


class VideoOpsRegistry:
    def __init__(self, operations: Iterable[VideoOp] = ()) -> None:
        self._operations: dict[str, VideoOp] = {}
        for operation in operations:
            self.register(operation)

    def register(self, operation: VideoOp) -> None:
        if not _OP_ID.fullmatch(operation.id):
            raise ValueError(f"Invalid video operation id: {operation.id!r}")
        if operation.id in self._operations:
            raise ValueError(f"Duplicate video operation id: {operation.id!r}")
        self._operations[operation.id] = operation

    def get(self, operation_id: str) -> VideoOp:
        try:
            return self._operations[operation_id]
        except KeyError as exc:
            raise VideoOpNotFoundError(operation_id) from exc

    def __iter__(self) -> Iterator[VideoOp]:
        return iter(self._operations.values())

    def describe(self) -> list[dict[str, Any]]:
        return [operation.describe() for operation in self._operations.values()]

    def resolve_params(self, operation_id: str, params: Optional[Mapping[str, Any]]) -> dict[str, Any]:
        """Apply the schema defaults, then validate and clamp. Unknown keys are rejected."""
        operation = self.get(operation_id)
        known = {schema["id"] for schema in operation.params_schema if "id" in schema}
        unknown = sorted(set(params or {}) - known)
        if unknown:
            raise ValueError(f"Unknown parameter(s) for {operation_id}: {', '.join(unknown)}")
        resolved = {
            schema["id"]: deepcopy(schema["default"])
            for schema in operation.params_schema
            if "id" in schema and "default" in schema
        }
        resolved.update(params or {})
        for schema in operation.params_schema:
            parameter_id = schema.get("id")
            if parameter_id in resolved:
                resolved[parameter_id] = _validate_param(parameter_id, resolved[parameter_id], schema)
        return resolved

    def run(
        self,
        operation_id: str,
        input_path: Path,
        params: Optional[Mapping[str, Any]],
        context: VideoOpContext,
    ) -> VideoOpResult:
        operation = self.get(operation_id)
        resolved = self.resolve_params(operation_id, params)
        path = Path(input_path)
        if operation.input == "frames":
            if not path.is_dir():
                raise VideoOpInputError(f"Frames folder not found: {path}")
        elif not path.is_file():
            raise FileNotFoundError(f"Input file not found: {path}")
        return operation.fn(path, resolved, context)
