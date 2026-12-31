from unittest.mock import AsyncMock, MagicMock
from datetime import date
import asyncio
import json
import traceback

import httpx
import pytest

from appointment_bot import google_calendar_services as gc_services
from appointment_bot import google_calendar_client as calendar_client
from appointment_bot import google_calendar_gateway as calendar_gateway


def mock_http_client(mocker, method_name: str, result):
    client = MagicMock()
    setattr(client, method_name, AsyncMock(return_value=result))
    mocker.patch.object(calendar_client, "get_http_client", return_value=client)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"{", b"null", b"[]", b'"SYNTHETIC_PRIVATE_EVENT_DATA"',
                                  b"{}", b'{"summary":"SYNTHETIC_PRIVATE_EVENT_DATA"}', b'{"id":null}', b'{"id":""}'])
@pytest.mark.parametrize("operation", ["get", "create", "update"])
async def test_unusable_event_success_is_typed_and_never_replays_writes(mocker, caplog, body, operation):
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="token"))
    calls = []

    def handle(request):
        calls.append(request.method)
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        mocker.patch.object(calendar_client, "get_http_client", return_value=client)
        expected = gc_services.CalendarUnavailableError if operation == "get" else gc_services.CalendarWriteUncertainError
        with pytest.raises(expected) as caught:
            if operation == "get":
                await calendar_gateway.get_event("synthetic-event")
            elif operation == "create":
                await calendar_gateway.create_event({"summary": "expected"})
            else:
                await calendar_gateway.update_event("synthetic-event", {"summary": "expected"}, "etag")
    assert calls == {"get": ["GET"], "create": ["POST"], "update": ["PUT", "GET"]}[operation]
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "SYNTHETIC_PRIVATE_EVENT_DATA" not in rendered + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"{", b"null", b"[]", b"{}", b'{"summary":"missing id"}', b'{"id":"wrong-event"}'])
async def test_malformed_successful_put_is_confirmed_by_single_readback(mocker, body):
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="token"))
    expected = {"summary": "expected", "extendedProperties": {"private": {"telegram_chat_id": "101"}}}
    calls = []

    def handle(request):
        calls.append(request.method)
        return (httpx.Response(200, content=body) if request.method == "PUT"
                else httpx.Response(200, json={"id": "synthetic-event", **expected}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        mocker.patch.object(calendar_client, "get_http_client", return_value=client)
        assert await calendar_gateway.update_event("synthetic-event", expected, "etag") == {"id": "synthetic-event", **expected}
    assert calls == ["PUT", "GET"]


@pytest.mark.asyncio
async def test_get_event_rejects_a_response_for_a_different_event(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="token"))
    response = httpx.Response(200, request=httpx.Request("GET", "https://example.test/events/requested"),
                              json={"id": "another-event"})
    client = mock_http_client(mocker, "get", response)
    with pytest.raises(gc_services.CalendarUnavailableError):
        await calendar_gateway.get_event("requested")
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_before_write_value_error_is_not_mistaken_for_uncertain_json(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="token"))
    http = mocker.patch.object(calendar_client, "get_http_client")

    def reject():
        raise ValueError("expired approval")

    with pytest.raises(ValueError, match="expired approval"):
        await calendar_gateway.update_event("synthetic-event", {"summary": "expected"}, "etag", before_write=reject)
    http.assert_not_called()


def test_google_credentials_are_loaded_lazily(mocker, tmp_path):
    missing_path = tmp_path / "missing-service-account.json"
    mocker.patch.object(calendar_client, "SERVICE_ACCOUNT_FILE_PATH", missing_path)
    mocker.patch.object(calendar_client, "CREDENTIALS", None)

    with pytest.raises(gc_services.CalendarUnavailableError, match="не найден"):
        gc_services.initialize_credentials()


def test_google_credentials_use_events_only_scope(mocker, tmp_path):
    credentials_path = tmp_path / "service-account.json"
    credentials_path.write_text("{}", encoding="utf-8")
    credentials = object()
    credentials_loader = mocker.patch(
        "appointment_bot.google_calendar_client."
        "service_account.Credentials.from_service_account_file",
        return_value=credentials,
    )
    mocker.patch.object(calendar_client, "SERVICE_ACCOUNT_FILE_PATH", credentials_path)
    mocker.patch.object(calendar_client, "CREDENTIALS", None)

    assert gc_services.initialize_credentials() is credentials
    credentials_loader.assert_called_once_with(
        credentials_path,
        scopes=("https://www.googleapis.com/auth/calendar.events",),
    )


@pytest.mark.asyncio
async def test_calendar_healthcheck_is_lightweight(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    response = httpx.Response(200, request=request, json={"items": []})
    client = mock_http_client(mocker, "get", response)

    assert await gc_services.check_calendar_access() is True
    assert client.get.await_args.kwargs["params"]["maxResults"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    None, [], "", 0, False,
    {"items": None}, {"items": {}}, {"items": ""}, {"items": 0}, {"items": False},
    {"items": [None]}, {"items": ["SYNTHETIC_PRIVATE_EVENT_DATA"]},
    {"items": {"SYNTHETIC_PRIVATE_EVENT_DATA": {}}},
])
@pytest.mark.parametrize("page_number", [1, 2])
async def test_list_events_rejects_invalid_page_without_returning_partial_events(
    mocker, caplog, payload, page_number,
):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    invalid_page = httpx.Response(200, request=request, content=json.dumps(payload))
    pages = [invalid_page] if page_number == 1 else [
        httpx.Response(200, request=request, json={
            "items": [{"id": "first", "summary": "SYNTHETIC_PRIVATE_EVENT_DATA"}],
            "nextPageToken": "page-2",
        }),
        invalid_page,
    ]
    client = mock_http_client(mocker, "get", pages[0])
    client.get.side_effect = pages

    with pytest.raises(calendar_client.CalendarServiceError) as caught:
        await calendar_gateway.list_events({})

    assert client.get.await_count == page_number
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "SYNTHETIC_PRIVATE_EVENT_DATA" not in rendered
    assert "SYNTHETIC_PRIVATE_EVENT_DATA" not in caplog.text


@pytest.mark.asyncio
async def test_list_events_invalid_json_raises_redacted_calendar_error(mocker, caplog):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    response = httpx.Response(200, request=request, text="SYNTHETIC_PRIVATE_EVENT_DATA")
    mock_http_client(mocker, "get", response)

    with pytest.raises(calendar_client.CalendarServiceError) as caught:
        await calendar_gateway.list_events({})

    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "SYNTHETIC_PRIVATE_EVENT_DATA" not in rendered
    assert "SYNTHETIC_PRIVATE_EVENT_DATA" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens", [
    ["PRIVATE_PAGE_TOKEN", "PRIVATE_PAGE_TOKEN"],
    ["PRIVATE_PAGE_TOKEN", "another-page", "PRIVATE_PAGE_TOKEN"],
    [0], [False], [[]], [{}], [1], [["PRIVATE_PAGE_TOKEN"]],
])
async def test_list_events_rejects_invalid_or_cyclic_pagination(mocker, caplog, tokens):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    pages = [httpx.Response(200, request=request, json={
        "items": [{"id": "first", "summary": "PRIVATE_EVENT_BODY"}], "nextPageToken": token,
    }) for token in tokens]
    client = mock_http_client(mocker, "get", pages[0])
    # A bounded trap makes the missing cycle guard fail instead of hanging tests.
    client.get.side_effect = [*pages, AssertionError("pagination must stop")]
    params = {"maxResults": 1}
    with pytest.raises(calendar_client.CalendarServiceError) as caught:
        await calendar_gateway.list_events(params)
    assert client.get.await_count == len(tokens)
    assert params == {"maxResults": 1}
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb)) + caplog.text
    assert "PRIVATE_PAGE_TOKEN" not in rendered and "PRIVATE_EVENT_BODY" not in rendered


@pytest.mark.asyncio
async def test_list_events_rejects_loop_to_explicit_starting_page(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    response = httpx.Response(200, request=httpx.Request("GET", "https://example.test/events"),
                              json={"items": [], "nextPageToken": "starting-page"})
    client = mock_http_client(mocker, "get", response)
    client.get.side_effect = [response, AssertionError("must not repeat starting page")]
    with pytest.raises(calendar_client.CalendarServiceError):
        await calendar_gateway.list_events({"pageToken": "starting-page"})
    client.get.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_page", [{}, {"items": []}])
async def test_list_events_preserves_empty_pages_and_pagination(mocker, empty_page):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    expected = [{"id": "event-1"}]
    pages = [
        httpx.Response(200, request=request, json={**empty_page, "nextPageToken": "page-2"}),
        httpx.Response(200, request=request, json={"items": expected, "nextPageToken": "page-3"}),
        httpx.Response(200, request=request, json=empty_page),
    ]
    client = mock_http_client(mocker, "get", pages[0])
    client.get.side_effect = pages
    params = {"maxResults": 1}

    assert await calendar_gateway.list_events(params) == expected
    assert client.get.await_count == 3
    assert params == {"maxResults": 1}
    client.get.side_effect = None
    client.get.return_value = httpx.Response(200, request=request, json=empty_page)
    assert await calendar_gateway.list_events(params) == []


@pytest.mark.asyncio
async def test_update_event_uses_etag_precondition(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("PUT", "https://example.test/event")
    response = httpx.Response(200, request=request, json={"id": "event-1"})
    client = mock_http_client(mocker, "put", response)

    result = await gc_services.update_event(
        "event-1",
        {"summary": "new"},
        '"version-1"',
    )

    assert result["id"] == "event-1"
    headers = client.put.await_args.kwargs["headers"]
    assert headers["If-Match"] == '"version-1"'


@pytest.mark.asyncio
async def test_update_event_reports_etag_conflict(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("PUT", "https://example.test/event")
    response = httpx.Response(412, request=request, json={"error": {"message": "changed"}})
    mock_http_client(mocker, "put", response)

    with pytest.raises(gc_services.CalendarConflictError):
        await gc_services.update_event("event-1", {"summary": "new"}, '"old"')


@pytest.mark.asyncio
async def test_calendar_network_error_is_not_an_empty_slot_list(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    mocker.patch.object(calendar_client.asyncio, "sleep", new_callable=AsyncMock)
    request = httpx.Request("GET", "https://example.test/events")
    client = MagicMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("offline", request=request))
    mocker.patch.object(calendar_client, "get_http_client", return_value=client)

    with pytest.raises(gc_services.CalendarUnavailableError):
        await gc_services.get_free_slots("2030-01-01")
    assert client.get.await_count == gc_services.MAX_HTTP_ATTEMPTS


@pytest.mark.asyncio
async def test_update_event_confirms_success_after_lost_response(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    put_request = httpx.Request("PUT", "https://example.test/events/event-1")
    get_request = httpx.Request("GET", "https://example.test/events/event-1")
    event_body = {
        "summary": "Клиент записан (Тест)",
        "start": {"dateTime": "2030-01-01T10:00:00+03:00"},
        "end": {"dateTime": "2030-01-01T11:00:00+03:00"},
        "extendedProperties": {"private": {"telegram_chat_id": "123"}},
    }
    confirmed_event = {
        "id": "event-1",
        "etag": '"new-version"',
        **event_body,
    }
    client = MagicMock()
    client.put = AsyncMock(
        side_effect=httpx.ReadTimeout("response lost", request=put_request)
    )
    client.get = AsyncMock(
        return_value=httpx.Response(200, request=get_request, json=confirmed_event)
    )
    mocker.patch.object(calendar_client, "get_http_client", return_value=client)

    result = await gc_services.update_event("event-1", event_body, '"old-version"')

    assert result == confirmed_event
    client.put.assert_awaited_once()
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_event_reports_unconfirmed_write_without_retry(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    put_request = httpx.Request("PUT", "https://example.test/events/event-1")
    get_request = httpx.Request("GET", "https://example.test/events/event-1")
    client = MagicMock()
    client.put = AsyncMock(
        return_value=httpx.Response(
            503,
            request=put_request,
            json={"error": "temporarily unavailable"},
        )
    )
    client.get = AsyncMock(
        return_value=httpx.Response(
            200,
            request=get_request,
            json={"id": "event-1", "summary": "Свободно"},
        )
    )
    mocker.patch.object(calendar_client, "get_http_client", return_value=client)

    with pytest.raises(gc_services.CalendarWriteUncertainError):
        await gc_services.update_event(
            "event-1",
            {"summary": "Клиент записан (Тест)"},
            '"old-version"',
        )

    client.put.assert_awaited_once()
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_event_confirms_success_after_lost_response(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    delete_request = httpx.Request("DELETE", "https://example.test/events/event-1")
    get_request = httpx.Request("GET", "https://example.test/events/event-1")
    client = MagicMock()
    client.delete = AsyncMock(
        side_effect=httpx.ReadTimeout("response lost", request=delete_request)
    )
    client.get = AsyncMock(
        return_value=httpx.Response(404, request=get_request, json={"error": "not found"})
    )
    mocker.patch.object(calendar_client, "get_http_client", return_value=client)

    assert await gc_services.delete_event("event-1", '"old-version"') is True
    client.delete.assert_awaited_once()
    client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_event_is_not_retried_when_result_is_uncertain(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("POST", "https://example.test/events")
    client = MagicMock()
    client.post = AsyncMock(
        side_effect=httpx.ReadTimeout("response lost", request=request)
    )
    mocker.patch.object(calendar_client, "get_http_client", return_value=client)

    with pytest.raises(gc_services.CalendarWriteUncertainError):
        await gc_services.create_event({"summary": "test"})

    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_all_user_appointments_reads_every_page(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    first_page = httpx.Response(
        200,
        request=request,
        json={
            "items": [{"id": "event-1", "summary": "Клиент записан (Первый)"}],
            "nextPageToken": "page-2",
        },
    )
    second_page = httpx.Response(
        200,
        request=request,
        json={"items": [{"id": "event-2", "summary": "Клиент записан (Второй)"}]},
    )
    client = mock_http_client(mocker, "get", first_page)
    client.get.side_effect = [first_page, second_page]

    result = await gc_services.get_all_user_appointments(123)

    assert [event["id"] for event in result] == ["event-1", "event-2"]
    assert client.get.await_count == 2
    assert client.get.await_args_list[1].kwargs["params"]["pageToken"] == "page-2"


def _day_event(event_id, summary="Клиент записан (Тестовый клиент)", *,
               start="2030-01-02T10:00:00+03:00", end="2030-01-02T11:00:00+03:00", **extra):
    return {"id": event_id, "summary": summary, "status": "confirmed",
            "start": {"dateTime": start}, "end": {"dateTime": end}, **extra}


@pytest.mark.asyncio
async def test_day_schedule_combines_bot_and_alter_with_one_private_minimal_query(mocker):
    events = [
        _day_event("alter-late", "alter: Другой клиент", start="2030-01-02T12:00:00Z", end="2030-01-02T13:00:00Z"),
        _day_event("alter", "  📹️  Alter:\tИмя  Фамилия\n(username) (онлайн,\tиндивидуально)  ",
                   start="2030-01-02T14:00:00+03:00", end="2030-01-02T15:00:00+03:00"),
        _day_event("naive", "Клиент записан (Другой клиент)", start="2030-01-02T11:00:00", end="2030-01-02T12:00:00"),
        _day_event("bot", "Клиент записан (Имя)", description="Synthetic private notes",
                   attendees=[{"email": "synthetic@example.test"}], htmlLink="https://example.test/private"),
    ]
    read = mocker.patch.object(gc_services, "_list_events", new_callable=AsyncMock, return_value=events)

    assert await gc_services.get_day_appointments(date(2030, 1, 2)) == [
        "10:00 — Имя", "11:00 — Другой клиент",
        "14:00 — [Alter] Имя Фамилия (username) (онлайн, индивидуально)",
        "15:00 — [Alter] Другой клиент",
    ]
    read.assert_awaited_once()
    params = read.await_args.args[0]
    assert "q" not in params and "privateExtendedProperty" not in params
    assert params["fields"] == "nextPageToken,items(id,summary,start,end,status)"
    assert params["timeMin"] == "2030-01-02T00:00:00+03:00"
    assert params["timeMax"] == "2030-01-03T00:00:00+03:00"
    assert params["singleEvents"] is True and params["orderBy"] == "startTime"


@pytest.mark.asyncio
async def test_day_schedule_skips_unrelated_cancelled_and_malformed_events(mocker):
    excluded = [
        _day_event("cancelled", "Alter: Отменённый", status="cancelled"),
        _day_event("all-day", "Alter: На весь день"),
        _day_event("missing-end", "Alter: Без конца"),
        _day_event("invalid-time", "Alter: Плохая дата", start="not-a-date"),
        _day_event("backwards", "Alter: Обратное время", end="2030-01-02T09:00:00+03:00"),
        _day_event("zero-duration", "Alter: Нулевая длина", end="2030-01-02T10:00:00+03:00"),
        *[_day_event(f"unrelated-{index}", title) for index, title in enumerate([
            "Alter:", "📲 Alter:   ", "Alteration: Другой", "Созвон с Alter: поддержка",
            "Отменено: Alter: Клиент", gc_services.settings.FREE_SLOT_SUMMARY,
            "Личное событие", None, 42,
        ])],
    ]
    excluded[1].update(start={"date": "2030-01-02"}, end={"date": "2030-01-03"})
    excluded[2].pop("end")
    mocker.patch.object(gc_services, "_list_events", new_callable=AsyncMock,
                      return_value=[*excluded, _day_event("valid")])

    assert await gc_services.get_day_appointments(date(2030, 1, 2)) == ["10:00 — Тестовый клиент"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start,end,expected", [
    ("2030-01-01T23:00:00+03:00", "2030-01-02T00:00:00+03:00", []),
    ("2030-01-01T23:00:00+03:00", "2030-01-02T00:01:00+03:00", ["23:00 — [Alter] Клиент"]),
    ("2030-01-02T00:00:00+03:00", "2030-01-02T01:00:00+03:00", ["00:00 — [Alter] Клиент"]),
    ("2030-01-02T23:00:00+03:00", "2030-01-03T00:01:00+03:00", ["23:00 — [Alter] Клиент"]),
    ("2030-01-03T00:00:00+03:00", "2030-01-03T01:00:00+03:00", []),
])
async def test_day_schedule_uses_half_open_local_day_overlap(mocker, start, end, expected):
    mocker.patch.object(gc_services, "_list_events", new_callable=AsyncMock,
                      return_value=[_day_event("boundary", "Alter: Клиент", start=start, end=end)])
    assert await gc_services.get_day_appointments(date(2030, 1, 2)) == expected


@pytest.mark.asyncio
async def test_day_schedule_merges_every_page_before_chronological_formatting(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    pages = [
        httpx.Response(200, request=request, json={"items": [
            _day_event("later", "📲 Alter: Второй", start="2030-01-02T14:00:00+03:00", end="2030-01-02T15:00:00+03:00"),
        ], "nextPageToken": "second-page"}),
        httpx.Response(200, request=request, json={"items": [_day_event("earlier", "Клиент записан (Первый)")]}),
    ]
    client = mock_http_client(mocker, "get", pages[0])
    client.get.side_effect = pages

    assert await gc_services.get_day_appointments(date(2030, 1, 2)) == [
        "10:00 — Первый", "14:00 — [Alter] Второй",
    ]
    assert client.get.await_count == 2
    for call in client.get.await_args_list:
        assert "q" not in call.kwargs["params"]
        assert call.kwargs["params"]["fields"] == "nextPageToken,items(id,summary,start,end,status)"
    assert client.get.await_args_list[1].kwargs["params"]["pageToken"] == "second-page"


@pytest.mark.asyncio
async def test_get_user_appointments_batch_groups_one_response(mocker):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    response = httpx.Response(
        200,
        request=request,
        json={
            "items": [
                {
                    "id": "event-1",
                    "summary": "Клиент записан (Первый)",
                    "extendedProperties": {"private": {"telegram_chat_id": "101"}},
                },
                {
                    "id": "event-2",
                    "summary": "Клиент записан (Второй)",
                    "extendedProperties": {"private": {"telegram_chat_id": "202"}},
                },
                {
                    "id": "other-event",
                    "summary": "Другое событие",
                    "extendedProperties": {"private": {"telegram_chat_id": "101"}},
                },
            ]
        },
    )
    client = mock_http_client(mocker, "get", response)

    result = await gc_services.get_user_appointments_batch([101, 202], days_ahead=7)

    assert [event["id"] for event in result[101]] == ["event-1"]
    assert [event["id"] for event in result[202]] == ["event-2"]
    client.get.assert_awaited_once()
    params = client.get.await_args.kwargs["params"]
    assert params["q"] == "Клиент записан"
    assert "privateExtendedProperty" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("recipients", [[101], [101, 101]])
async def test_single_recipient_batch_filters_at_source_but_rechecks_ownership(mocker, recipients):
    own = {"id": "own", "summary": "Клиент записан (Synthetic)",
           "extendedProperties": {"private": {"telegram_chat_id": "101"}}}
    foreign = {"id": "foreign", "summary": "Клиент записан (Other synthetic)",
               "extendedProperties": {"private": {"telegram_chat_id": "202"}}}
    read = mocker.patch.object(gc_services, "_list_events", new_callable=AsyncMock,
                               return_value=[own, foreign])
    assert await gc_services.get_user_appointments_batch(iter(recipients)) == {101: [own]}
    read.assert_awaited_once()
    assert read.await_args.args[0]["privateExtendedProperty"] == "telegram_chat_id=101"


@pytest.mark.asyncio
async def test_single_recipient_filter_avoids_unrelated_calendar_pages(booking_scenario):
    calendar = booking_scenario.calendar
    for index in range(2501):
        event = calendar.add_slot(f"synthetic-{index}", days=2)
        event["summary"] = "Клиент записан (Synthetic)"
        event["extendedProperties"] = {"private": {"telegram_chat_id": "101" if index == 0 else "202"}}
        calendar.events[event["id"]] = event

    # Compare identical ownership results against the previous broad batch
    # request through the same offline paginated HTTP gateway, not wall time.
    all_clients = await gc_services.get_user_appointments_batch([101, 202])
    assert len(calendar.requests) == 2
    calendar.requests.clear()
    single = await gc_services.get_user_appointments_batch([101])
    assert single[101] == all_clients[101]
    assert len(single[101]) == 1
    assert len(calendar.requests) == 1
    assert calendar.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("include_recommendations", [True, False])
async def test_get_free_slots_reads_every_page(mocker, include_recommendations):
    mocker.patch.object(calendar_client, "get_valid_token", new_callable=AsyncMock, return_value="token")
    request = httpx.Request("GET", "https://example.test/events")
    first_page = httpx.Response(
        200,
        request=request,
        json={
            "items": [
                {
                    "id": "slot-1",
                    "etag": '"v1"',
                    "summary": gc_services.settings.FREE_SLOT_SUMMARY,
                    "start": {"dateTime": "2030-01-01T10:00:00+03:00"},
                    "end": {"dateTime": "2030-01-01T11:00:00+03:00"},
                }
            ],
            "nextPageToken": "page-2",
        },
    )
    second_page = httpx.Response(
        200,
        request=request,
        json={
            "items": [
                {
                    "id": "slot-2",
                    "etag": '"v2"',
                    "summary": gc_services.settings.FREE_SLOT_SUMMARY,
                    "start": {"dateTime": "2030-01-01T12:00:00+03:00"},
                    "end": {"dateTime": "2030-01-01T13:00:00+03:00"},
                },
                {
                    "id": "neighbor",
                    "summary": "Клиент записан (Другой клиент)",
                    "start": {"dateTime": "2030-01-01T13:00:00+03:00"},
                    "end": {"dateTime": "2030-01-01T14:00:00+03:00"},
                },
            ]
        },
    )
    client = mock_http_client(mocker, "get", first_page)
    client.get.side_effect = [first_page, second_page]

    mocker.patch.object(gc_services, "AVAILABILITY_MAX_PAGES", 2)
    rank = mocker.spy(gc_services, "recommend_nearby_slots")
    options = {} if include_recommendations else {"include_recommendations": False}
    result = await gc_services.get_free_slots("2030-01-01", **options)

    assert [slot["event_id"] for slot in result] == ["slot-1", "slot-2"]
    assert [slot["etag"] for slot in result] == ['"v1"', '"v2"']
    if include_recommendations:
        assert [slot["recommended"] for slot in result] == [False, True]
        rank.assert_called_once()
    else:
        assert all("recommended" not in slot for slot in result)
        rank.assert_not_called()
    assert client.get.await_count == 2
    for call in client.get.await_args_list:
        if include_recommendations:
            assert "q" not in call.kwargs["params"]
        else:
            assert call.kwargs["params"]["q"] == gc_services.settings.FREE_SLOT_SUMMARY
    assert client.get.await_args_list[1].kwargs["params"]["pageToken"] == "page-2"
    assert "nextPageToken" in client.get.await_args.kwargs["params"]["fields"]


async def _bounded_availability(reader):
    day = date(2030, 1, 1)
    if reader == "batch":
        return await gc_services.get_user_appointments_batch([101, 202])
    if reader == "all":
        return await gc_services.get_all_user_appointments(101)
    if reader == "past":
        return await gc_services.get_past_user_appointments(101)
    if reader == "day":
        return await gc_services.get_day_appointments(day)
    if reader == "admin":
        return await gc_services.get_booking_calendar_events(day, day)
    if reader == "appointments":
        return await gc_services.get_raw_user_appointments(101)
    return await gc_services.get_free_slots_for_date_range(
        day, day, include_recommendations=reader == "recommended",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["free", "recommended", "admin", "appointments", "batch", "all", "past", "day"])
@pytest.mark.parametrize("failure", ["timeout", "page_limit"])
async def test_availability_rejects_partial_snapshot_before_parsing(mocker, reader, failure):
    request = httpx.Request("GET", "https://example.invalid/events")
    cancelled = asyncio.Event()
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="test-only"))
    mocker.patch.object(gc_services, "AVAILABILITY_MAX_PAGES", 2)
    mocker.patch.object(gc_services, "AVAILABILITY_TIMEOUT_SECONDS", 0.02)
    mocker.patch.object(gc_services, "APPOINTMENT_READ_MAX_PAGES", 2)
    mocker.patch.object(gc_services, "APPOINTMENT_READ_TIMEOUT_SECONDS", 0.02)

    async def fetch_page(*args, **kwargs):
        if "pageToken" in kwargs["params"] and failure == "timeout":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return httpx.Response(200, request=request, json={
            "items": [{"id": "partial"}],
            "nextPageToken": "page-3" if "pageToken" in kwargs["params"] else "page-2",
        })

    client = mock_http_client(mocker, "get", None)
    client.get.side_effect = fetch_page
    parse = mocker.spy(gc_services, "free_slots_from_events")
    with pytest.raises(gc_services.CalendarServiceError):
        await _bounded_availability(reader)
    assert client.get.await_count == 2
    assert cancelled.is_set() == (failure == "timeout")
    parse.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["free", "recommended", "admin", "appointments", "batch", "all", "past", "day"])
async def test_availability_preserves_calendar_errors(mocker, reader):
    error = gc_services.CalendarConflictError("Synthetic failure")
    listing = mocker.patch.object(gc_services, "_list_events", new=AsyncMock(side_effect=error))
    with pytest.raises(gc_services.CalendarConflictError) as caught:
        await _bounded_availability(reader)
    assert caught.value is error
    expected_limit = (gc_services.APPOINTMENT_READ_MAX_PAGES if reader in ("batch", "all", "past", "day")
                      else gc_services.AVAILABILITY_MAX_PAGES)
    assert listing.await_args.kwargs["max_pages"] == expected_limit


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["batch", "all", "past", "day"])
async def test_bounded_appointment_reads_propagate_cancellation(mocker, reader):
    listing = mocker.patch.object(gc_services, "_list_events", new=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await _bounded_availability(reader)
    assert listing.await_count == 1


@pytest.mark.asyncio
async def test_batch_read_budget_includes_token_wait_without_request_or_mutation(mocker):
    released = asyncio.Event()

    async def wait_token():
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    mocker.patch.object(gc_services, "APPOINTMENT_READ_TIMEOUT_SECONDS", 0.02)
    mocker.patch.object(calendar_client, "get_valid_token", side_effect=wait_token)
    request = mocker.patch.object(calendar_client, "request_with_retry", new_callable=AsyncMock)
    with pytest.raises(gc_services.CalendarServiceError):
        await gc_services.get_user_appointments_batch([101])
    assert released.is_set()
    request.assert_not_called()


@pytest.mark.asyncio
async def test_admin_availability_includes_all_pages_at_exact_budget(mocker):
    request = httpx.Request("GET", "https://example.invalid/events")
    first = {"id": "free", "etag": "version-1", "summary": gc_services.settings.FREE_SLOT_SUMMARY}
    second = {"id": "all-day", "start": {"date": "2030-01-01"}, "end": {"date": "2030-01-02"}}
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="test-only"))
    mocker.patch.object(gc_services, "AVAILABILITY_MAX_PAGES", 2)
    client = mock_http_client(mocker, "get", None)
    client.get.side_effect = [
        httpx.Response(200, request=request, json={"items": [first], "nextPageToken": "page-2"}),
        httpx.Response(200, request=request, json={"items": [second]}),
    ]
    assert await _bounded_availability("admin") == [first, second]
    assert client.get.await_count == 2


@pytest.mark.asyncio
async def test_future_user_appointments_include_all_pages_at_exact_budget(mocker):
    request = httpx.Request("GET", "https://example.invalid/events")
    first = {"id": "first", "etag": "version-1", "summary": "Клиент записан (Synthetic)"}
    second = {"id": "second", "etag": "version-2", "summary": "Клиент записан (Synthetic)"}
    mocker.patch.object(calendar_client, "get_valid_token", new=AsyncMock(return_value="test-only"))
    mocker.patch.object(gc_services, "AVAILABILITY_MAX_PAGES", 2)
    client = mock_http_client(mocker, "get", None)
    client.get.side_effect = [
        httpx.Response(200, request=request, json={"items": [first], "nextPageToken": "page-2"}),
        httpx.Response(200, request=request, json={"items": [second, {"id": "free", "summary": "Свободно"}]}),
    ]
    assert await _bounded_availability("appointments") == [first, second]
    assert client.get.await_count == 2
    assert client.get.await_args.kwargs["params"]["privateExtendedProperty"] == "telegram_chat_id=101"


@pytest.mark.asyncio
async def test_http_client_is_reused_and_closed(mocker):
    client = MagicMock()
    client.is_closed = False
    client.aclose = AsyncMock()
    constructor = mocker.patch.object(calendar_client.httpx, "AsyncClient", return_value=client)
    mocker.patch.object(calendar_client, "_HTTP_CLIENT", None)

    assert gc_services.initialize_http_client() is client
    assert gc_services.initialize_http_client() is client
    constructor.assert_called_once()

    await gc_services.close_http_client()

    client.aclose.assert_awaited_once()
    assert calendar_client._HTTP_CLIENT is None
