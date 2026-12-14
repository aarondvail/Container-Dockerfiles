import os
import pathlib

from fastapi.testclient import TestClient

from conftest import login


def test_accounts_folder_and_migration(fresh_db, tmp_path, monkeypatch):
    from jobfinder import users

    monkeypatch.setattr(users, "DATA", tmp_path)
    users._names.clear()
    admin = users.get_user("admin")                                   # the original account (schema public)
    dana = users.create_user("Dana", "dana-password-1")
    # files in the old layout
    (tmp_path / "browser" / "linkedin").mkdir(parents=True)
    (tmp_path / "browser" / "linkedin" / "Cookies").write_text("x")
    (tmp_path / "gmail_token.json").write_text("{}")
    (tmp_path / "unrelated.txt").write_text("not an account file")
    old_dana = tmp_path / "users" / dana["schema_name"]
    (old_dana / "documents").mkdir(parents=True)
    (old_dana / "documents" / "Resume.docx").write_text("r")
    with users.use(admin):
        assert users.data_dir() == tmp_path                             # still the old place until moved
    with users.use(dana):
        assert users.data_dir() == old_dana
    plan = users.migrate_data(dry_run=True)
    assert any("would move" in p for p in plan) and (tmp_path / "gmail_token.json").exists()     # dry run: nothing moved
    users.migrate_data()
    assert (tmp_path / "accounts" / "admin" / "browser" / "linkedin" / "Cookies").read_text() == "x"
    assert (tmp_path / "accounts" / "admin" / "gmail_token.json").exists()
    assert (tmp_path / "accounts" / "dana" / "documents" / "Resume.docx").exists()
    assert (tmp_path / "unrelated.txt").exists() and not (tmp_path / "users").exists()
    with users.use(admin):
        assert users.data_dir() == tmp_path / "accounts" / "admin"
    with users.use(dana):
        assert users.data_dir() == tmp_path / "accounts" / "dana"
    assert users.migrate_data() == []                                   # safe to run again
    new = users.create_user("Lee", "lee-password-12")
    with users.use(new):
        assert users.data_dir() == tmp_path / "accounts" / "lee"         # new accounts start in the new layout


def test_ai_settings_are_admins_only_and_server_wide(fresh_db, monkeypatch):
    from jobfinder import ai, users
    from jobfinder.web.main import app

    monkeypatch.setenv("OLLAMA_URL", "http://ollama.internal:11434")
    admin = login(TestClient(app))
    admin.post("/settings/ai/cluster", data={"nodes": "http://10.0.0.21:11434", "fallback": "1"})
    admin.post("/settings/ai", data={"writing": "gemma3:12b", "sorting": ""})
    users.create_user("dana", "dana-password-1")
    dana = login(TestClient(app), "dana", "dana-password-1")
    page = dana.get("/settings").text
    assert "ollama.internal" not in page and "10.0.0.21" not in page and "Run on Kubernetes" not in page
    assert "LinkedIn job pages per scan" not in page and "An admin chooses the models" in page
    assert dana.post("/settings/ai/cluster", data={"k8s": "1", "nodes": "http://evil:11434"}).status_code == 403
    assert dana.post("/settings/ai", data={"writing": "tiny"}).status_code == 403
    assert dana.post("/settings/ai/test", data={"task": "writing"}).status_code == 403
    with users.use(users.get_user("dana")):                             # the server's choice applies to everyone
        assert ai.model_for("writing") == "gemma3:12b" and ai.cluster()["nodes"] == ["http://10.0.0.21:11434"]
    page = admin.get("/settings").text
    assert "Run on Kubernetes" in page and "admins only" in page


def test_site_sign_ins_live_on_the_profile(admin_client):
    page = admin_client.get("/profile").text
    assert 'id="logins"' in page and "Saved login" in page and "/logins/linkedin" in page and "/logins/himalayas" in page
    settings = admin_client.get("/settings").text
    assert "on your <a href=\"/profile#logins\">Profile</a> now" in settings and "Saved login" not in settings
    r = admin_client.post("/settings/logins/dice", data={"enabled": "1", "mode": "session"}, follow_redirects=False)
    assert r.headers["location"].startswith("/profile") and r.headers["location"].endswith("#logins")
    assert "back to your Profile" in admin_client.get("/logins/dice").text
