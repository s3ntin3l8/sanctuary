"""Skills over MCP (extension ``io.modelcontextprotocol/skills``, SEP-2640).

Each review playbook (``app/mcp/playbooks.py``) is published as a skill: a
``skill://<name>/SKILL.md`` resource (YAML frontmatter + markdown) that Claude
loads on its own when it fits, instead of the user picking the matching MCP
prompt by hand. The extension adds two request methods, ``skills/list`` and
``skills/get``; the files themselves are plain resources read with
``resources/read``. Every skill is one file, so ``directoryRead`` is not
offered. The text is the same for every token (no case data), so results are
publicly cacheable.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import Any, TypedDict

import yaml
from mcp.server.context import ServerRequestContext
from mcp.server.extension import (
    Extension,
    MethodBinding,
    ResourceBinding,
)
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS, PaginatedRequestParams, RequestParams

from app.mcp import playbooks

EXTENSION_ID = "io.modelcontextprotocol/skills"
MIME = "text/markdown"
# How long a client may cache a listing or a skill: the text changes only with
# a deploy.
TTL_MS = 3_600_000
PAGE_SIZE = 50

ANY_CASE = "the case the user names (find its id with list_cases if needed)"
ANY_DOCUMENT = "the document the user names (find its id with list_documents or search)"


class ResourceFields(TypedDict):
    uri: str
    name: str
    description: str
    mime_type: str


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str

    @property
    def uri(self) -> str:
        return f"skill://{self.name}/SKILL.md"

    @property
    def resource_fields(self) -> ResourceFields:
        """The metadata of the SKILL.md resource, wherever it is described
        (the extension's binding and the resources/list entry)."""
        return ResourceFields(
            uri=self.uri, name=self.name, description=self.description, mime_type=MIME
        )

    @cached_property
    def frontmatter(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description}

    @cached_property
    def content(self) -> str:
        # Dumped, not interpolated: a description holding ": " would otherwise
        # be invalid YAML, and a host must not load a skill it cannot parse.
        header = yaml.safe_dump(
            self.frontmatter, sort_keys=False, allow_unicode=True, width=10_000
        )
        return f"---\n{header}---\n\n{self.body.rstrip()}\n"

    @cached_property
    def entry(self) -> dict[str, Any]:
        """The ``Skill`` object of ``skills/list`` and ``skills/get``."""
        raw = self.content.encode()
        return {
            "uri": self.uri,
            "frontmatter": self.frontmatter,
            "resources": [
                {
                    "uri": self.uri,
                    "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                    "size": len(raw),
                }
            ],
        }


SKILLS: tuple[Skill, ...] = (
    Skill(
        "reading-sanctuary",
        "How to read Sanctuary's case data: court relays, significance tiers, "
        "the Truth Map, proposals vs. findings, provenance and the rules for "
        "citing and for untrusted document text. Load before analysing a case.",
        playbooks.READING_SANCTUARY,
    ),
    Skill(
        "audit-case",
        "Second opinion on every AI result in one Sanctuary case: check each "
        "against the documents in pipeline order and record verdicts with "
        "review_output for the user to settle.",
        playbooks.audit_case("{case_id}", ANY_CASE, playbooks.EITHER_HINT),
    ),
    Skill(
        "review-document",
        "Triage-style review of one Sanctuary document: what it asserts, the "
        "claims it touches, its deadline and key passage, proposed annotations, "
        "and a check of the AI's output for it.",
        playbooks.review_document("{document_id}", ANY_DOCUMENT, playbooks.EITHER_HINT),
    ),
    Skill(
        "case-brief",
        "Management summary of a Sanctuary case in exactly three cited bullets: "
        "legal significance, next action or deadline, financial impact.",
        playbooks.case_brief("{case_id}", ANY_CASE),
    ),
    Skill(
        "deadline-check",
        "Open and overdue deadlines for one Sanctuary case or all cases, grouped "
        "overdue / next 14 days / later, with sources and contradictions flagged.",
        playbooks.deadline_check(
            "the case the user names, or all cases this token can see",
            "Call list_action_items for that case, or list_cases and then "
            "list_action_items for each case,",
        ),
    ),
    Skill(
        "draft-reply",
        "Outline of a reply to one Sanctuary document, grounded in the Truth Map "
        "and marked as a draft for the lawyer.",
        playbooks.draft_reply("{document_id}", ANY_DOCUMENT),
    ),
)
_BY_URI = {s.uri: s for s in SKILLS}


class SkillsGetParams(RequestParams):
    uri: str


def _page(cursor: str | None) -> int:
    if cursor is None:
        return 0
    if not cursor.isdigit() or int(cursor) >= len(SKILLS):
        raise MCPError(code=INVALID_PARAMS, message="Unknown cursor.")
    return int(cursor)


async def _list(
    ctx: ServerRequestContext[Any, Any], params: PaginatedRequestParams
) -> dict[str, Any]:
    start = _page(params.cursor)
    page = SKILLS[start : start + PAGE_SIZE]
    result: dict[str, Any] = {
        "resultType": "complete",
        "skills": [s.entry for s in page],
        "ttlMs": TTL_MS,
        "cacheScope": "public",
    }
    if start + PAGE_SIZE < len(SKILLS):
        result["nextCursor"] = str(start + PAGE_SIZE)
    return result


async def _get(
    ctx: ServerRequestContext[Any, Any], params: SkillsGetParams
) -> dict[str, Any]:
    skill = _BY_URI.get(params.uri)
    if skill is None:
        raise MCPError(code=INVALID_PARAMS, message="Unknown skill.")
    return {
        "resultType": "complete",
        "skill": skill.entry,
        "ttlMs": TTL_MS,
        "cacheScope": "public",
    }


class SkillsExtension(Extension):
    identifier = EXTENSION_ID

    def resources(self) -> Sequence[ResourceBinding]:
        return tuple(
            ResourceBinding(TextResource(**s.resource_fields, text=s.content))
            for s in SKILLS
        )

    def methods(self) -> Sequence[MethodBinding]:
        return (
            MethodBinding("skills/list", PaginatedRequestParams, _list),
            MethodBinding("skills/get", SkillsGetParams, _get),
        )
