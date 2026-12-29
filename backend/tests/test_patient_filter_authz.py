"""Admins may filter by, and chat about, any patient. Others need a grant."""

import aiosqlite
import pytest

import asclepius.chat.routes as chat_routes


@pytest.fixture
async def patient(client, db_path, monkeypatch):
    """A patient nobody has a grant on, with a document and an imaging study."""
    async with aiosqlite.connect(db_path) as db:
        cur = await db.execute("INSERT INTO patients (slug, display_name) VALUES ('pf-a', 'PF A')")
        pid = cur.lastrowid
        cur = await db.execute(
            "INSERT INTO documents (patient_id, file_path, original_filename, status) "
            "VALUES (?, 'pf-a/f.pdf', 'pf-a.pdf', 'done')",
            (pid,),
        )
        await db.execute(
            "INSERT INTO imaging_studies (document_id, patient_id, modality) VALUES (?, ?, 'MR')",
            (cur.lastrowid, pid),
        )
        await db.commit()

    async def fake_chat(_db, _llm, _user_id, patient_id, _message, **_kwargs):
        return {"answer": f"patient {patient_id}", "sources": []}

    monkeypatch.setattr(chat_routes, "_build_general_llm_provider", lambda *_a, **_k: object())
    monkeypatch.setattr(chat_routes, "chat_with_rag", fake_chat)
    return pid


async def _requests(c, pid):
    params = {"patient_id": pid}
    return {
        "documents": await c.get("/api/documents", params=params),
        "imaging": await c.get("/api/imaging", params=params),
        "chat": await c.post("/api/chat", json={"patient_id": pid, "message": "hi"}),
        "history": await c.get("/api/chat/history", params=params),
        "clear": await c.delete("/api/chat/history", params=params),
    }


@pytest.mark.asyncio
async def test_patient_filters_and_chat_follow_patient_access(client, make_user_client, patient):
    viewer, _ = await make_user_client("pf-v", role="viewer", patient_grants={patient: "viewer"})
    stranger, _ = await make_user_client("pf-s", role="editor")

    for allowed in (client, viewer):  # client: an admin without a grant
        got = await _requests(allowed, patient)
        assert {k: r.status_code for k, r in got.items()} == dict.fromkeys(got, 200)
        assert "pf-a.pdf" in got["documents"].text
        assert got["imaging"].json()["total"] == 1
        assert got["chat"].json()["answer"] == f"patient {patient}"

    got = await _requests(stranger, patient)
    assert {k: r.status_code for k, r in got.items()} == dict.fromkeys(got, 403)
