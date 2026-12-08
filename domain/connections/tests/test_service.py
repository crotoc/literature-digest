import pytest

from caps.secrets import DecryptFailed, generate_key
from domain.connections.service import (
    ConnectionNotFound,
    clear_secret,
    create_connection,
    delete_connection,
    get_connection,
    get_decrypted_secret,
    list_connections,
    rotate_secret,
    set_default_connection,
    update_connection,
)

ACCOUNT = 1
OTHER_ACCOUNT = 2
KEY = generate_key()
OTHER_KEY = generate_key()


def _make_connection(db, *, kind="source_credential", name="Crossref", **kwargs):
    return create_connection(db, account_id=ACCOUNT, kind=kind, name=name, **kwargs)


# ── create_connection / get_connection ────────────────────────────────────


def test_create_connection_with_secret_requires_key(db):
    with pytest.raises(ValueError):
        _make_connection(db, secret_plain="sk-abc123")


def test_create_default_connection_demotes_previous_default(db):
    first = _make_connection(db, kind="ai_profile", name="GPT", is_default=True)
    second = _make_connection(db, kind="ai_profile", name="Claude", is_default=True)

    assert get_connection(db, first.id).is_default is False
    assert get_connection(db, second.id).is_default is True


def test_create_default_connection_does_not_affect_other_account(db):
    mine = create_connection(db, account_id=ACCOUNT, kind="ai_profile", name="Mine", is_default=True)
    create_connection(db, account_id=OTHER_ACCOUNT, kind="ai_profile", name="Theirs", is_default=True)

    assert get_connection(db, mine.id).is_default is True


# ── list_connections ──────────────────────────────────────────────────────


def test_list_connections_scoped_to_account(db):
    _make_connection(db)
    create_connection(db, account_id=OTHER_ACCOUNT, kind="source_credential", name="Not mine")

    connections = list_connections(db, account_id=ACCOUNT)
    assert len(connections) == 1
    assert connections[0].name == "Crossref"


# ── update_connection ────────────────────────────────────────────────────


def test_update_connection_only_touches_passed_fields(db):
    connection = _make_connection(db, config={"a": 1})
    updated = update_connection(db, connection.id, name="New Name")
    assert updated.name == "New Name"
    assert updated.config == {"a": 1}


# ── set_default_connection ───────────────────────────────────────────────


def test_set_default_connection_promotes_and_demotes(db):
    old_default = _make_connection(db, kind="ai_profile", name="GPT", is_default=True)
    other = _make_connection(db, kind="ai_profile", name="Claude")

    promoted = set_default_connection(db, other.id)
    assert promoted.is_default is True
    assert get_connection(db, old_default.id).is_default is False


# ── delete_connection ────────────────────────────────────────────────────


def test_delete_connection_ok(db):
    connection = _make_connection(db)
    delete_connection(db, connection.id)
    with pytest.raises(ConnectionNotFound):
        get_connection(db, connection.id)


# ── 凭据加解密 ─────────────────────────────────────────────────────────────


def test_get_decrypted_secret_round_trips(db):
    connection = _make_connection(db, secret_plain="sk-abc123", secret_key=KEY)
    assert get_decrypted_secret(db, connection.id, secret_key=KEY) == "sk-abc123"


def test_get_decrypted_secret_wrong_key_raises(db):
    connection = _make_connection(db, secret_plain="sk-abc123", secret_key=KEY)
    with pytest.raises(DecryptFailed):
        get_decrypted_secret(db, connection.id, secret_key=OTHER_KEY)


def test_rotate_secret_replaces_ciphertext(db):
    connection = _make_connection(db, secret_plain="sk-old", secret_key=KEY)
    rotated = rotate_secret(db, connection.id, secret_plain="sk-new", secret_key=KEY)
    assert rotated.has_secret is True
    assert get_decrypted_secret(db, connection.id, secret_key=KEY) == "sk-new"


def test_clear_secret_removes_it(db):
    connection = _make_connection(db, secret_plain="sk-abc123", secret_key=KEY)
    cleared = clear_secret(db, connection.id)
    assert cleared.has_secret is False
    assert get_decrypted_secret(db, connection.id, secret_key=KEY) is None
