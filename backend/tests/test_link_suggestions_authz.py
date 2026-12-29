"""Who may ask for related-document suggestions."""

import json

import aiosqlite
import pytest

import asclepius.pipeline.provider_factory as provider_factory


class _FakeLlm:
    def __init__(self, document_id):
        self.document_id = document_id

    async def _generate(self, _prompt):
        return json.dumps(
            {"suggestions": [{"document_id": self.document_id, "link_type": "related"}]}
        )

    def _parse_json(self, text):
        return json.loads(text)


@pytest.fixture
async def two_documents(client, db_path, monkeypatch):
    """Two documents of one patient nobody has a grant on. The second is suggested."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute("INSERT INTO patients (slug, display_name) VALUES ('ls-a', 'LS A')")
        pid = cur.lastrowid
        ids = []
        for n in (1, 2):
            cur = await db.execute(
                "INSERT INTO documents (patient_id, file_path, original_filename, status) "
                "VALUES (?, ?, ?, 'done')",
                (pid, f"ls-a/{n}.pdf", f"{n}.pdf"),
            )
            ids.append(cur.lastrowid)
        await db.commit()
    monkeypatch.setattr(
        provider_factory, "_build_general_llm_provider", lambda *_a, **_k: _FakeLlm(ids[1])
    )
    return pid, ids


REQUESTS = [("GET", "relevant"), ("POST", "suggest-links")]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", REQUESTS)
async def test_suggestions_follow_patient_access(
    client, make_user_client, two_documents, method, path
):
    pid, (doc, other) = two_documents
    url = f"/api/documents/{doc}/{path}"

    resp = await client.request(method, url)  # admin without a grant
    assert resp.status_code == 200, resp.text
    assert [s["document_id"] for s in resp.json()["suggestions"]] == [other]

    viewer, _ = await make_user_client("ls-v", role="viewer", patient_grants={pid: "viewer"})
    assert (await viewer.request(method, url)).status_code == 200
    stranger, _ = await make_user_client("ls-s", role="editor")
    assert (await stranger.request(method, url)).status_code == 403
