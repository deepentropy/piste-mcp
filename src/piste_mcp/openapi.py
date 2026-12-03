"""Lecture des spécifications Swagger 2 / OpenAPI 3 et résumé compact pour un LLM."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
SPEC_SUFFIXES = (".json", ".yaml", ".yml")


@dataclass
class Operation:
    operation_id: str
    method: str
    path: str
    summary: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    parameters: list[dict[str, Any]] = field(default_factory=list)
    request_body: dict[str, Any] | None = None
    responses: dict[str, Any] = field(default_factory=dict)
    deprecated: bool = False


def _clip(text: str | None, n: int = 300) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


class Spec:
    def __init__(self, doc: dict[str, Any], source: Path | None = None):
        self.doc = doc
        self.source = source
        self.version = "swagger2" if str(doc.get("swagger", "")).startswith("2") else "openapi3"
        self.title = doc.get("info", {}).get("title", "")
        self.operations: dict[str, Operation] = {}
        self._parse()

    @classmethod
    def load(cls, path: Path) -> "Spec":
        text = path.read_text(encoding="utf-8-sig")
        doc = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
        if not isinstance(doc, dict) or "paths" not in doc:
            raise ValueError(f"{path.name} n'est pas une spécification OpenAPI/Swagger")
        return cls(doc, path)

    # ------------------------------------------------------------------ base path
    @property
    def base_path(self) -> str | None:
        """Chemin de base déclaré par la spec (servers[0].url ou basePath)."""
        if self.version == "swagger2":
            bp = self.doc.get("basePath")
            return bp.rstrip("/") if bp else None
        servers = self.doc.get("servers") or []
        if servers and isinstance(servers[0], dict) and servers[0].get("url"):
            path = urlparse(servers[0]["url"]).path
            return path.rstrip("/") or None
        return None

    # ------------------------------------------------------------------ parsing
    def _parse(self) -> None:
        used: set[str] = set()
        for path, item in (self.doc.get("paths") or {}).items():
            if not isinstance(item, dict):
                continue
            common = item.get("parameters", [])
            for method in HTTP_METHODS:
                op = item.get(method)
                if not isinstance(op, dict):
                    continue
                op_id = op.get("operationId") or re.sub(r"[^A-Za-z0-9]+", "_", f"{method}{path}").strip("_")
                if op_id in used:
                    op_id = f"{op_id}_{method}"
                used.add(op_id)
                params, body = [], None
                for p in [*common, *op.get("parameters", [])]:
                    p = self.deref(p)
                    if p.get("in") == "body":
                        body = {"required": p.get("required", False), "content_type": "application/json", "schema": p.get("schema", {})}
                    else:
                        params.append(p)
                if "requestBody" in op:
                    rb = self.deref(op["requestBody"])
                    content = rb.get("content", {})
                    ctype = "application/json" if "application/json" in content else next(iter(content), "application/json")
                    body = {"required": rb.get("required", False), "content_type": ctype, "schema": content.get(ctype, {}).get("schema", {})}
                self.operations[op_id] = Operation(
                    operation_id=op_id,
                    method=method.upper(),
                    path=path,
                    summary=_clip(op.get("summary"), 200),
                    description=op.get("description") or "",
                    tags=op.get("tags", []),
                    parameters=params,
                    request_body=body,
                    responses=op.get("responses", {}),
                    deprecated=bool(op.get("deprecated")),
                )

    def deref(self, obj: Any) -> Any:
        seen = 0
        while isinstance(obj, dict) and "$ref" in obj and seen < 20:
            obj = self._lookup(obj["$ref"])
            seen += 1
        return obj

    def _lookup(self, ref: str) -> Any:
        if not ref.startswith("#/"):
            return {"description": f"référence externe {ref}"}
        node: Any = self.doc
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            node = node.get(part, {}) if isinstance(node, dict) else {}
        return node

    # ------------------------------------------------------------------ recherche
    def find(self, name: str) -> Operation | None:
        if name in self.operations:
            return self.operations[name]
        lowered = name.lower()
        for op in self.operations.values():
            if op.operation_id.lower() == lowered:
                return op
        m = re.match(r"^\s*([A-Za-z]+)\s+(\S+)\s*$", name)
        if m:
            method, path = m.group(1).upper(), m.group(2)
            for op in self.operations.values():
                if op.method == method and op.path.rstrip("/") == path.rstrip("/"):
                    return op
        return None

    def list(self, contains: str | None = None, tag: str | None = None) -> list[dict[str, Any]]:
        out = []
        needle = (contains or "").lower()
        for op in self.operations.values():
            if tag and tag.lower() not in [t.lower() for t in op.tags]:
                continue
            hay = f"{op.operation_id} {op.path} {op.summary} {' '.join(op.tags)}".lower()
            if needle and needle not in hay:
                continue
            item = {"operation": op.operation_id, "method": op.method, "path": op.path}
            if op.summary:
                item["summary"] = op.summary
            if op.deprecated:
                item["deprecated"] = True
            out.append(item)
        return out

    # ------------------------------------------------------------------ description
    def describe(self, op: Operation, depth: int = 4) -> dict[str, Any]:
        out: dict[str, Any] = {"operation": op.operation_id, "method": op.method, "path": op.path}
        if op.summary:
            out["summary"] = op.summary
        if op.description:
            out["description"] = _clip(op.description, 1500)
        if op.tags:
            out["tags"] = op.tags
        params = []
        for p in op.parameters:
            schema = p.get("schema") or {k: p[k] for k in ("type", "format", "enum", "items", "default") if k in p}
            entry = {"name": p.get("name"), "in": p.get("in"), "required": bool(p.get("required"))}
            if p.get("description"):
                entry["description"] = _clip(p["description"])
            entry["schema"] = self.compact(schema, depth)
            params.append(entry)
        if params:
            out["parameters"] = params
        if op.request_body:
            out["body"] = {
                "required": op.request_body["required"],
                "content_type": op.request_body["content_type"],
                "schema": self.compact(op.request_body["schema"], depth),
            }
        responses = {}
        for code, resp in (op.responses or {}).items():
            resp = self.deref(resp)
            entry: dict[str, Any] = {}
            if isinstance(resp, dict):
                if resp.get("description"):
                    entry["description"] = _clip(resp["description"], 200)
                schema = resp.get("schema")
                if schema is None and isinstance(resp.get("content"), dict):
                    content = resp["content"]
                    ctype = "application/json" if "application/json" in content else next(iter(content), None)
                    schema = content.get(ctype, {}).get("schema") if ctype else None
                if schema and str(code).startswith("2"):
                    entry["schema"] = self.compact(schema, min(depth, 3))
            responses[str(code)] = entry
        if responses:
            out["responses"] = responses
        return out

    def compact(self, schema: Any, depth: int = 4, _stack: tuple[str, ...] = ()) -> Any:
        """Schéma simplifié : types, champs, obligatoires, enums ; références cycliques coupées."""
        if not isinstance(schema, dict):
            return schema
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            if name in _stack or depth <= 0:
                return f"<{name}>"
            return self.compact(self._lookup(schema["$ref"]), depth, (*_stack, name))
        for combo in ("allOf", "oneOf", "anyOf"):
            if combo in schema:
                parts = [self.compact(s, depth, _stack) for s in schema[combo]]
                if combo == "allOf":
                    merged: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
                    for part in parts:
                        if isinstance(part, dict):
                            merged["properties"].update(part.get("properties", {}))
                            merged["required"] += part.get("required", [])
                    if not merged["required"]:
                        merged.pop("required")
                    return merged
                return {combo: parts}
        out: dict[str, Any] = {}
        for key in ("type", "format", "enum", "default", "example", "pattern", "maxLength", "minimum", "maximum"):
            if key in schema:
                out[key] = schema[key]
        if schema.get("description"):
            out["description"] = _clip(schema["description"], 200)
        if "properties" in schema:
            if depth <= 0:
                out["properties"] = "…"
            else:
                out["properties"] = {k: self.compact(v, depth - 1, _stack) for k, v in schema["properties"].items()}
            if schema.get("required"):
                out["required"] = schema["required"]
        if "items" in schema:
            out["items"] = self.compact(schema["items"], depth - 1, _stack) if depth > 0 else "…"
        if isinstance(schema.get("additionalProperties"), dict):
            out["additionalProperties"] = self.compact(schema["additionalProperties"], depth - 1, _stack)
        return out
