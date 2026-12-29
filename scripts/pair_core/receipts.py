"""Structured JSON receipt schema validation and zero-token review grounding checks."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .common import receipt_presets
from .git_ops import _run_git, git_repo_root

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def resolve_output_schema(
    receipt_preset: str | None,
    output_schema: str | None,
    *,
    schemas_dir: Path | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Resolve and load either a bundled `--receipt` schema or custom `--output-schema`."""
    if receipt_preset and output_schema:
        raise ValueError("Pass either --receipt or --output-schema, not both.")
    if not receipt_preset and not output_schema:
        return None, None

    presets = receipt_presets(schemas_dir)
    if receipt_preset:
        preset_path = presets.get(receipt_preset)
        if preset_path is None or not preset_path.is_file():
            raise FileNotFoundError(
                f"Bundled receipt schema '{receipt_preset}' not found at: {preset_path}"
            )
        schema_path = preset_path.resolve()
    else:
        schema_path = Path(str(output_schema)).expanduser().resolve()
        if not schema_path.is_file():
            raise FileNotFoundError(f"Output schema file does not exist: {schema_path}")

    try:
        schema_obj = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to parse JSON schema {schema_path}: {exc}") from exc
    if not isinstance(schema_obj, dict):
        raise ValueError(f"JSON schema root must be an object: {schema_path}")
    return schema_path, schema_obj


def parse_json_payload(text: str) -> tuple[Any | None, str | None]:
    """Parse JSON from raw text or a fenced ```json block, returning `(obj, error)`."""
    stripped = text.strip()
    if not stripped:
        return None, "empty report text"

    try:
        return json.loads(stripped), None
    except json.JSONDecodeError:
        pass

    matches = _FENCED_JSON_RE.findall(stripped)
    for block in reversed(matches):
        try:
            return json.loads(block.strip()), None
        except json.JSONDecodeError:
            continue

    first_brace = stripped.find("{")
    last_brace = stripped.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidate = stripped[first_brace : last_brace + 1]
        try:
            return json.loads(candidate), None
        except json.JSONDecodeError as exc:
            return None, f"invalid JSON payload: {exc}"

    return None, "report does not contain a valid JSON object"


def _json_matches_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def validate_json_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a JSON payload against the Draft-07 subset used by structured receipts."""
    errors: list[str] = []

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected constant {schema['const']!r}, got {instance!r}")
        return errors

    if "enum" in schema:
        allowed = schema["enum"]
        if isinstance(allowed, list) and instance not in allowed:
            errors.append(f"{path}: value {instance!r} not in enum {allowed!r}")
            return errors

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _json_matches_type(instance, expected_type):
            errors.append(f"{path}: expected type '{expected_type}', got {type(instance).__name__}")
            return errors
    elif isinstance(expected_type, list):
        allowed_types = [t for t in expected_type if isinstance(t, str)]
        if allowed_types and not any(_json_matches_type(instance, t) for t in allowed_types):
            errors.append(
                f"{path}: expected one of types {allowed_types}, got {type(instance).__name__}"
            )
            return errors

    if isinstance(instance, str):
        min_len = schema.get("minLength")
        if isinstance(min_len, int) and len(instance) < min_len:
            errors.append(f"{path}: string length {len(instance)} < minLength {min_len}")
        max_len = schema.get("maxLength")
        if isinstance(max_len, int) and len(instance) > max_len:
            errors.append(f"{path}: string length {len(instance)} > maxLength {max_len}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and instance < minimum:
            errors.append(f"{path}: value {instance} < minimum {minimum}")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and instance > maximum:
            errors.append(f"{path}: value {instance} > maximum {maximum}")
        excl_min = schema.get("exclusiveMinimum")
        if (
            isinstance(excl_min, (int, float))
            and not isinstance(excl_min, bool)
            and instance <= excl_min
        ):
            errors.append(f"{path}: value {instance} <= exclusiveMinimum {excl_min}")
        excl_max = schema.get("exclusiveMaximum")
        if (
            isinstance(excl_max, (int, float))
            and not isinstance(excl_max, bool)
            and instance >= excl_max
        ):
            errors.append(f"{path}: value {instance} >= exclusiveMaximum {excl_max}")

    if isinstance(instance, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in instance:
                    errors.append(f"{path}: missing required property '{key}'")

        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        addl = schema.get("additionalProperties", True)
        for key, val in instance.items():
            child_path = f"{path}.{key}"
            if key in props and isinstance(props[key], dict):
                errors.extend(validate_json_schema(val, props[key], child_path))
            elif addl is False:
                errors.append(f"{path}: unexpected additional property '{key}'")
            elif isinstance(addl, dict):
                errors.extend(validate_json_schema(val, addl, child_path))

    elif isinstance(instance, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            errors.append(f"{path}: array length {len(instance)} < minItems {min_items}")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(instance) > max_items:
            errors.append(f"{path}: array length {len(instance)} > maxItems {max_items}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                errors.extend(validate_json_schema(item, item_schema, f"{path}[{idx}]"))

    return errors


def _count_file_lines(path: Path) -> int:
    try:
        with path.open("rb") as f:
            data = f.read()
        if not data:
            return 0
        return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
    except OSError:
        return -1


def _git_exists_at_head(repo_root: Path, rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    res = _run_git(repo_root, ["cat-file", "-e", f"HEAD:{norm}"])
    return res is not None and res.returncode == 0


def ground_review_findings(receipt: Any, cwd: Path) -> dict[str, Any]:
    """Zero-token deterministic sanity check of cited files and line ranges in review findings."""
    if not isinstance(receipt, dict) or not isinstance(receipt.get("findings"), list):
        return {"checked_findings": 0, "warnings": []}

    cwd_resolved = cwd.resolve()
    repo_root = git_repo_root(cwd_resolved)
    warnings: list[str] = []
    checked = 0
    deleted_in_tree = 0

    for idx, finding in enumerate(receipt["findings"]):
        if not isinstance(finding, dict):
            continue
        checked += 1
        fid = str(finding.get("id") or f"finding[{idx}]")
        raw_file = finding.get("file")
        if not isinstance(raw_file, str) or not raw_file.strip():
            warnings.append(f"{fid}: missing file path")
            continue

        raw_p = Path(raw_file)
        candidates: list[Path] = []
        if raw_p.is_absolute():
            candidates.append(raw_p)
        else:
            candidates.append(cwd_resolved / raw_p)
            if (
                repo_root is not None
                and os.path.normcase(str(repo_root)) != os.path.normcase(str(cwd_resolved))
            ):
                candidates.append(repo_root / raw_p)

        resolved_file: Path | None = None
        for cand in candidates:
            if cand.is_file():
                resolved_file = cand
                break

        if resolved_file is None:
            if repo_root is not None:
                rel_for_git = raw_file.replace("\\", "/")
                if not raw_p.is_absolute():
                    try:
                        rel_for_git = (cwd_resolved / raw_p).relative_to(repo_root).as_posix()
                    except ValueError:
                        rel_for_git = raw_file.replace("\\", "/")
                if _git_exists_at_head(repo_root, rel_for_git) or _git_exists_at_head(
                    repo_root, raw_file
                ):
                    deleted_in_tree += 1
                    continue
            warnings.append(f"{fid}: cited file not found on disk: {raw_file}")
            continue

        total_lines = _count_file_lines(resolved_file)
        if total_lines < 0:
            warnings.append(f"{fid}: could not read cited file: {raw_file}")
            continue

        line = finding.get("line")
        end_line = finding.get("end_line")
        line_int = line if isinstance(line, int) and not isinstance(line, bool) else None
        end_line_int = end_line if isinstance(end_line, int) and not isinstance(end_line, bool) else None

        if line_int is not None:
            if (
                line_int < 1
                or (total_lines > 0 and line_int > total_lines)
                or (total_lines == 0 and line_int > 1)
            ):
                warnings.append(
                    f"{fid}: line {line_int} out of range for {raw_file} (file has {total_lines} lines)"
                )
        if end_line_int is not None:
            if (
                end_line_int < 1
                or (total_lines > 0 and end_line_int > total_lines)
                or (total_lines == 0 and end_line_int > 1)
            ):
                warnings.append(
                    f"{fid}: end_line {end_line_int} out of range for {raw_file} (file has {total_lines} lines)"
                )
            elif line_int is not None and end_line_int < line_int:
                warnings.append(
                    f"{fid}: end_line ({end_line_int}) < line ({line_int}) in {raw_file}"
                )

    return {
        "checked_findings": checked,
        "deleted_in_tree": deleted_in_tree,
        "warnings": warnings,
    }
