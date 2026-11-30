from fastapi.testclient import TestClient

from rushline.main import app


def test_health_returns_ok():
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_chat_page_is_served():
    response = TestClient(app).get("/chat")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "/runs/" in response.text and "Last-Event-ID" in response.text


def test_separate_database_password_replaces_the_one_in_the_url():
    from rushline.config import Settings

    settings = Settings(
        database_url="postgresql+asyncpg://app:placeholder@db.internal:5432/rushline",
        database_password="s3cret/with@chars",
    )

    assert settings.sqlalchemy_url() == (
        "postgresql+asyncpg://app:s3cret%2Fwith%40chars@db.internal:5432/rushline"
    )


def test_tests_run_offline_even_with_a_key_in_env_file():
    from rushline.config import Settings

    assert Settings().openai_api_key is None  # conftest blanks it unless RUSHLINE_LIVE_EVALS=1
    assert Settings(openai_api_key="").openai_api_key is None
