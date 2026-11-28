"""Skills over MCP: the review playbooks are listed, fetched and read as skills."""

import hashlib
import json

from app.mcp import playbooks, skills
from app.models.enums import ApiTokenAccess

VERSION = "2026-07-28"


def _modern(client, secret: str, method: str, params: dict | None = None) -> dict:
    """A request on protocol 2026-07-28 (per-request envelope, no session)."""
    body = {
        **(params or {}),
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
        },
    }
    resp = client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {secret}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "mcp-protocol-version": VERSION,
            "mcp-method": method,
            # Name-bearing methods repeat their name or uri in a header.
            **({"mcp-name": params["uri"]} if method == "resources/read" else {}),
        },
        content=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": body}
        ),
    )
    assert resp.status_code in (200, 400), resp.text
    return resp.json()


def test_discovery_advertises_skills_with_resources(mcp_client, make_token, alice):
    body = _modern(mcp_client, make_token(alice), "server/discover")
    caps = body["result"]["capabilities"]
    assert "resources" in caps
    assert caps["extensions"]["io.modelcontextprotocol/skills"] == {}


def test_list_names_every_playbook_with_a_digest_of_its_file(
    mcp_client, make_token, alice
):
    body = _modern(mcp_client, make_token(alice), "skills/list")
    result = body["result"]
    assert result["cacheScope"] == "public" and result["ttlMs"] > 0
    assert "nextCursor" not in result
    names = {s["frontmatter"]["name"] for s in result["skills"]}
    assert names == {
        "reading-sanctuary",
        "audit-case",
        "review-document",
        "case-brief",
        "deadline-check",
        "draft-reply",
    }
    for entry in result["skills"]:
        name = entry["frontmatter"]["name"]
        assert entry["uri"] == f"skill://{name}/SKILL.md"
        assert entry["frontmatter"]["description"]
        [file] = entry["resources"]
        assert file["uri"] == entry["uri"]


def test_get_and_read_return_the_file_the_digest_describes(
    mcp_client, make_token, alice
):
    secret = make_token(alice)
    uri = "skill://audit-case/SKILL.md"
    got = _modern(mcp_client, secret, "skills/get", {"uri": uri})["result"]["skill"]
    read = _modern(mcp_client, secret, "resources/read", {"uri": uri})
    [content] = read["result"]["contents"]
    assert content["mimeType"] == "text/markdown"
    raw = content["text"].encode()
    [file] = got["resources"]
    assert file["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert file["size"] == len(raw)
    # Frontmatter first, as the Agent Skills format requires.
    assert content["text"].startswith("---\nname: audit-case\ndescription: ")
    assert "review_output" in content["text"]


def test_an_unknown_skill_is_invalid_params(mcp_client, make_token, alice):
    body = _modern(
        mcp_client, make_token(alice), "skills/get", {"uri": "skill://nope/SKILL.md"}
    )
    assert body["error"]["code"] == -32602


def test_skills_need_a_token(mcp_client):
    resp = mcp_client.post(
        "/mcp",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        content=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "skills/list", "params": {}}
        ),
    )
    assert resp.status_code == 401


def test_the_prompt_and_the_skill_share_one_text(
    mcp_session, make_token, make_case, alice
):
    """The audit_case prompt renders the very playbook the skill publishes."""
    make_case("A-1", alice.id)
    session = mcp_session(make_token(alice, access=ApiTokenAccess.READ_WRITE))
    error, text = session.get_prompt("audit_case", case_id="A-1")
    assert not error
    assert text == playbooks.audit_case("A-1", "case A-1", playbooks.WRITE_HINT)
    skill = next(s for s in skills.SKILLS if s.name == "audit-case")
    assert skill.body == playbooks.audit_case(
        "{case_id}", skills.ANY_CASE, playbooks.EITHER_HINT
    )


def test_every_skill_name_matches_its_uri_and_stays_small():
    for s in skills.SKILLS:
        assert s.uri == f"skill://{s.name}/SKILL.md"
        # Claude Code loads at most 100 KB per text file.
        assert len(s.content.encode()) < 100_000
