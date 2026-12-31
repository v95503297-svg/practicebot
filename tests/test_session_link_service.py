"""Synthetic private invitations: ownership, lifecycle, conflicts and redaction."""

import asyncio
from copy import deepcopy

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy.exc import OperationalError

from appointment_bot.client_admin import ClientAdminRepository, ClientListChangedError
from appointment_bot.config import settings
from appointment_bot.database_models import BlockedUser, Client, ClientBookingState, ClientSessionLink
from appointment_bot.repositories import ClientRepository
from appointment_bot.session_links import ClientSessionLinkService, SessionLinkRejected, validate_session_url


ADMIN, CLIENT, OTHER = 909, 101, 102
URL = "https://www.remotemdr.com/ru/session/" + "1" * 24
NEW_URL = "https://www.remotemdr.com/ru/session/" + "2" * 24
ZOOM_URL = "https://us02web.zoom.us/j/12345678901?pwd=Synthetic.Test_1&omn=98765432109"


@pytest.fixture
def links(tmp_path, monkeypatch, migrated_scenario_template):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN])
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "links.sqlite3")
    with db.get_session() as session:
        session.add_all([Client(chat_id=CLIENT, name="Synthetic client"),
                         Client(chat_id=OTHER, name="Synthetic other")])
        session.commit()
    yield ClientSessionLinkService(db)
    db.engine.dispose()


@pytest.mark.parametrize("url", [URL, URL + "/", "  " + URL + "  ",
    "https://remotemdr.com/session/" + "1" * 24, "https://www.remotemdr.com/en/session/" + "A" * 24])
def test_direct_provider_urls_are_normalized_without_fetching(url):
    normalized, key = validate_session_url(url)
    assert normalized.startswith("https://www.remotemdr.com/")
    assert normalized.endswith(key) and len(key) == 24


@pytest.mark.parametrize("url,expected", [
    ("https://zoom.us/j/123456789", "https://zoom.us/j/123456789"),
    ("https://www.zoom.com/j/1234567890/", "https://www.zoom.com/j/1234567890"),
    (" HTTPS://US02WEB.ZOOM.US/j/12345678901/ ", "https://us02web.zoom.us/j/12345678901"),
    (ZOOM_URL, ZOOM_URL),
    ("https://clinic-test.zoom.us/j/12345678901?pwd=Synthetic%2BCode%2F%3D",
     "https://clinic-test.zoom.us/j/12345678901?pwd=Synthetic%2BCode%2F%3D"),
    ("https://us06web.zoom.com/j/12345678901?omn=98765432109&pwd=Synthetic.2",
     "https://us06web.zoom.com/j/12345678901?omn=98765432109&pwd=Synthetic.2"),
])
def test_zoom_guest_invitation_preserves_host_and_passcode(url, expected):
    normalized, key = validate_session_url(url)
    assert normalized == expected
    assert key == "zoom:" + expected.split("/j/")[1].split("?")[0]
    assert len(key) <= 24


@pytest.mark.parametrize("url", [
    "http://zoom.us/j/12345678901", "https://zoom.us.evil.invalid/j/12345678901",
    "https://evilzoom.us/j/12345678901", "https://zoоm.us/j/12345678901",
    "https://zoom.us@evil.invalid/j/12345678901", "https://user:pass@zoom.us/j/12345678901",
    "https://zoom.us:443/j/12345678901", "https://127.0.0.1/j/12345678901",
    "https://zoom.us\\@evil.invalid/j/12345678901", "https://zoom.us\n/j/12345678901",
    "https://zoom.us/../j/12345678901", "https://zoom.us/j%2F12345678901",
    "https://zoom.us/j/12345678", "https://zoom.us/j/123456789012",
    "https://zoom.us/j/１２３４５６７８９０１", "https://zoom.us/my/synthetic.client",
    "https://zoom.us/s/12345678901?zak=PRIVATE_HOST_TOKEN",
    "https://zoom.us/j/12345678901?zak=PRIVATE_HOST_TOKEN",
    "https://zoom.us/j/12345678901?%7Aak=PRIVATE_HOST_TOKEN",
    "https://zoom.us/j/12345678901?redirect=https%3A%2F%2Fevil.invalid",
    "https://zoom.us/j/12345678901?pwd=one&pwd=two",
    "https://zoom.us/j/12345678901?pwd=one&%70wd=two",
    "https://zoom.us/j/12345678901?pwd=", "https://zoom.us/j/12345678901?",
    "https://zoom.us/j/12345678901?pwd=%ZZ", "https://zoom.us/j/12345678901?pwd=%FF",
    "https://zoom.us/j/12345678901?pwd=%0A", "https://zoom.us/j/12345678901?pwd=%252F",
    "https://zoom.us/j/12345678901?pwd=one&omn=invalid",
    "https://zoom.us/j/12345678901?pwd=one&omn=98765432109&omn=98765432109",
    "https://zoom.us/j/12345678901#host", "https://zoom.us/j/12345678901 invitation",
    "https://zoom.us/j/12345678901?pwd=" + "a" * 257,
])
def test_zoom_unsafe_urls_and_host_credentials_are_rejected_without_echo(url):
    with pytest.raises(SessionLinkRejected) as rejected:
        validate_session_url(url)
    assert "12345678901" not in str(rejected.value)
    assert "PRIVATE_HOST_TOKEN" not in str(rejected.value)


@pytest.mark.parametrize("url", [None, 1, True, "", "https://www.remotemdr.com/", "http" + URL[5:],
    URL + "?redirect=https://example.invalid", URL + "#password", URL.replace("www.", "www.evil."),
    URL.replace("remotemdr.com", "remotemdr.com.evil.invalid"), URL.replace("www.remotemdr.com", "127.0.0.1"),
    URL.replace("www.remotemdr.com", "user:pass@www.remotemdr.com"),
    URL.replace(".com/", ".com:443/"), URL.replace("/ru/", "/../ru/"), URL + "\ntext",
    URL.replace("session/", "session%2f"), URL.replace(".com", ".сom"),
    "javascript:alert(1)", URL + "a", URL + "\\", URL + "\u200b", "x" * 513])
def test_unsafe_or_non_session_urls_rejected_without_echo(url):
    with pytest.raises(SessionLinkRejected) as rejected:
        validate_session_url(url)
    assert "1" * 24 not in str(rejected.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("url,new_url", [(URL, NEW_URL), (URL, ZOOM_URL), (ZOOM_URL, URL)])
async def test_save_restart_replace_remove_and_readd_are_versioned(links, url, new_url):
    assert links.get_for_client(CLIENT) is None
    initial = links.preview(ADMIN, CLIENT, url)
    saved = await links.save(ADMIN, initial)
    restarted = ClientSessionLinkService(links.db)
    assert restarted.get_for_client(CLIENT) == url
    assert restarted.get_for_client(OTHER) is None
    assert saved["version"] != initial["version"]
    with pytest.raises(SessionLinkRejected):
        await restarted.save(ADMIN, initial)
    old_remove = restarted.preview_remove(ADMIN, CLIENT)
    await restarted.save(ADMIN, restarted.preview(ADMIN, CLIENT, new_url))
    with pytest.raises(SessionLinkRejected):
        await restarted.remove(ADMIN, old_remove)
    await restarted.remove(ADMIN, restarted.preview_remove(ADMIN, CLIENT))
    assert restarted.get_for_client(CLIENT) is None
    with pytest.raises(SessionLinkRejected):
        await restarted.save(ADMIN, initial)
    await restarted.save(ADMIN, restarted.preview(ADMIN, CLIENT, url))
    assert restarted.get_for_client(CLIENT) == url


@pytest.mark.asyncio
async def test_zoom_room_ownership_ignores_region_domain_passcode_and_occurrence(links):
    alias = "https://zoom.com/j/12345678901?pwd=Another.Passcode&omn=11122233344"
    second = links.preview(ADMIN, OTHER, alias)
    await links.save(ADMIN, links.preview(ADMIN, CLIENT, ZOOM_URL))
    with pytest.raises(SessionLinkRejected, match="другим клиентом"):
        await links.save(ADMIN, second)
    with pytest.raises(SessionLinkRejected, match="другим клиентом"):
        links.preview(ADMIN, OTHER, alias)
    await links.save(ADMIN, links.preview(ADMIN, CLIENT, alias))
    assert links.get_for_client(CLIENT) == alias
    different_room = ZOOM_URL.replace("/12345678901", "/12345678902")
    await links.save(ADMIN, links.preview(ADMIN, OTHER, different_room))
    assert links.get_for_client(OTHER) == different_room


@pytest.mark.asyncio
async def test_same_session_cannot_be_assigned_to_two_clients_even_with_locale_or_host_alias(links):
    second = links.preview(ADMIN, OTHER, URL.replace("/ru/", "/en/").replace("www.", ""))
    await links.save(ADMIN, links.preview(ADMIN, CLIENT, URL))
    with pytest.raises(SessionLinkRejected, match="другим клиентом"):
        await links.save(ADMIN, second)
    with pytest.raises(SessionLinkRejected, match="другим клиентом"):
        links.preview(ADMIN, OTHER, URL)
    await links.remove(ADMIN, links.preview_remove(ADMIN, CLIENT))
    await links.save(ADMIN, links.preview(ADMIN, OTHER, URL))
    assert links.get_for_client(CLIENT) is None
    assert links.get_for_client(OTHER) == URL


@pytest.mark.asyncio
async def test_independent_services_reject_conflicting_confirmations(links):
    other_service = ClientSessionLinkService(links.db)
    one, two = links.preview(ADMIN, CLIENT, URL), other_service.preview(ADMIN, CLIENT, NEW_URL)
    results = await asyncio.gather(links.save(ADMIN, one), other_service.save(ADMIN, two), return_exceptions=True)
    assert sum(isinstance(result, SessionLinkRejected) for result in results) == 1
    assert links.get_for_client(CLIENT) in {URL, NEW_URL}


@pytest.mark.asyncio
async def test_profile_change_invalidates_pending_confirmation(links):
    preview = links.preview(ADMIN, CLIENT, URL)
    with links.db.get_session() as session:
        session.get(Client, CLIENT).name = "Changed synthetic profile"
        session.commit()
    with pytest.raises(SessionLinkRejected):
        await links.save(ADMIN, preview)
    assert links.get_for_client(CLIENT) is None


@pytest.mark.asyncio
async def test_blocked_client_cannot_read_but_admin_can_manage_the_link(links):
    with links.db.get_session() as session:
        session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
        session.commit()
    await links.save(ADMIN, links.preview(ADMIN, CLIENT, URL))
    assert links.view_admin(ADMIN, CLIENT)["url"] == URL
    with pytest.raises(SessionLinkRejected):
        links.get_for_client(CLIENT)
    await links.remove(ADMIN, links.preview_remove(ADMIN, CLIENT))


@pytest.mark.asyncio
async def test_unauthorized_admin_does_not_touch_database(links, monkeypatch):
    monkeypatch.setattr(links.db, "get_session", lambda: pytest.fail("unauthorized database access"))
    for action in (lambda: links.view_admin(OTHER, CLIENT), lambda: links.preview(OTHER, CLIENT, URL),
                   lambda: links.preview_remove(OTHER, CLIENT), lambda: links.resolve_first_booking(OTHER, "a" * 32)):
        with pytest.raises(SessionLinkRejected):
            action()
    for action in (links.save, links.remove):
        with pytest.raises(SessionLinkRejected):
            await action(OTHER, {})


@pytest.mark.parametrize("client_id", [True, 0, -1, "101", 2**63, None])
def test_invalid_identity_is_not_coerced(links, client_id):
    with pytest.raises(SessionLinkRejected):
        links.get_for_client(client_id)
    with pytest.raises(SessionLinkRejected):
        links.view_admin(ADMIN, client_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["self", "admin_one", "admin_all"])
async def test_profile_deletion_removes_links_and_first_token_but_preserves_block(links, mode):
    await links.save(ADMIN, links.preview(ADMIN, CLIENT, URL))
    old = links.preview(ADMIN, CLIENT, NEW_URL)
    token = "a" * 32
    with links.db.get_session() as session:
        session.add(ClientBookingState(chat_id=CLIENT, first_operation="b" * 64, setup_token=token, created_at=1))
        session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
        session.commit()
    assert links.resolve_first_booking(ADMIN, token) == CLIENT
    with links.db.get_session() as session:
        if mode == "self":
            assert ClientRepository(session).delete_all_user_data(CLIENT)
        else:
            repo = ClientAdminRepository(session)
            preview = repo.snapshot(None if mode == "admin_all" else CLIENT)
            session.rollback()
            assert CLIENT in repo.delete_confirmed(preview)
    with links.db.get_session() as session:
        assert session.get(ClientSessionLink, CLIENT) is None
        assert session.get(ClientBookingState, CLIENT) is None
        assert session.get(BlockedUser, CLIENT) is not None
        session.add(Client(chat_id=CLIENT, name="Synthetic client"))
        session.commit()
    # Exact same profile fields after re-registration do not revive an old draft.
    with pytest.raises(SessionLinkRejected):
        await links.save(ADMIN, old)
    with pytest.raises(SessionLinkRejected):
        links.resolve_first_booking(ADMIN, token)


@pytest.mark.asyncio
async def test_new_link_invalidates_old_deletion_snapshot(links):
    with links.db.get_session() as session:
        before = ClientAdminRepository(session).snapshot(CLIENT)
    await links.save(ADMIN, links.preview(ADMIN, CLIENT, URL))
    with links.db.get_session() as session, pytest.raises(ClientListChangedError):
        ClientAdminRepository(session).delete_confirmed(before)
    assert links.get_for_client(CLIENT) == URL


@pytest.mark.asyncio
async def test_preview_cannot_change_action_or_profile_silently(links):
    preview = links.preview(ADMIN, CLIENT, URL)
    bad = deepcopy(preview)
    bad["chat_id"] = OTHER
    with pytest.raises(SessionLinkRejected):
        await links.save(ADMIN, bad)
    with pytest.raises(SessionLinkRejected):
        await links.remove(ADMIN, preview)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [URL, ZOOM_URL])
async def test_database_failure_never_exposes_url_or_parameters(links, monkeypatch, caplog, url):
    preview = links.preview(ADMIN, CLIENT, url)
    failure = OperationalError("synthetic query", {"url": url}, RuntimeError(url))
    def fail():
        raise failure
    monkeypatch.setattr(links.db, "get_session", fail)
    for action in (lambda: links.get_for_client(CLIENT), lambda: links.view_admin(ADMIN, CLIENT),
                   lambda: links.preview(ADMIN, CLIENT, url), lambda: links.preview_remove(ADMIN, CLIENT),
                   lambda: links.resolve_first_booking(ADMIN, "a" * 32)):
        with pytest.raises(SessionLinkRejected) as rejected:
            action()
        assert url not in str(rejected.value) and rejected.value.__suppress_context__
    with pytest.raises(SessionLinkRejected) as rejected:
        await links.save(ADMIN, preview)
    assert url not in str(rejected.value) and url not in caplog.text
