"""Address book CRUD, default handling and ownership isolation."""

from __future__ import annotations

import uuid

from httpx import AsyncClient

from tests.helpers import API, auth_headers, register_and_login


def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "label": "Home",
        "recipient": "Test Customer",
        "line1": "Rua A, 1",
        "city": "Sao Paulo",
        "state": "SP",
        "postal_code": "01000-000",
        "country": "BR",
    }
    return {**base, **overrides}


async def test_address_lifecycle_and_defaults(client: AsyncClient, outbox: dict[str, str]) -> None:
    headers = auth_headers(await register_and_login(client, outbox, "addr@example.com"))

    assert (await client.get(f"{API}/addresses", headers=headers)).json() == []

    first = await client.post(f"{API}/addresses", headers=headers, json=_payload())
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["is_default"] is True  # first address becomes default

    second = await client.post(
        f"{API}/addresses",
        headers=headers,
        json=_payload(label="Work", line1="Av B, 2", is_default=False),
    )
    assert second.status_code == 201
    assert second.json()["is_default"] is False

    third = await client.post(
        f"{API}/addresses",
        headers=headers,
        json=_payload(label="Other", line1="Rua C, 3", is_default=True),
    )
    assert third.status_code == 201
    assert third.json()["is_default"] is True

    listed = await client.get(f"{API}/addresses", headers=headers)
    rows = listed.json()
    assert len(rows) == 3
    assert rows[0]["id"] == third.json()["id"]
    assert sum(1 for row in rows if row["is_default"]) == 1
    assert all(not row["is_default"] for row in rows if row["id"] != third.json()["id"])

    promoted = await client.patch(
        f"{API}/addresses/{first_body['id']}",
        headers=headers,
        json={"is_default": True, "label": "Casa", "city": "Campinas"},
    )
    assert promoted.status_code == 200
    assert promoted.json()["is_default"] is True
    assert promoted.json()["label"] == "Casa"
    assert promoted.json()["city"] == "Campinas"

    listed = (await client.get(f"{API}/addresses", headers=headers)).json()
    assert sum(1 for row in listed if row["is_default"]) == 1
    assert listed[0]["id"] == first_body["id"]

    missing = uuid.uuid4()
    assert (
        await client.patch(f"{API}/addresses/{missing}", headers=headers, json={"label": "X"})
    ).status_code == 404

    deleted = await client.delete(f"{API}/addresses/{second.json()['id']}", headers=headers)
    assert deleted.status_code == 204
    remaining = (await client.get(f"{API}/addresses", headers=headers)).json()
    assert {row["id"] for row in remaining} == {first_body["id"], third.json()["id"]}

    assert (await client.delete(f"{API}/addresses/{missing}", headers=headers)).status_code == 404


async def test_address_validation(client: AsyncClient, outbox: dict[str, str]) -> None:
    headers = auth_headers(await register_and_login(client, outbox, "val@example.com"))

    bad_country = await client.post(
        f"{API}/addresses", headers=headers, json=_payload(country="BRL")
    )
    assert bad_country.status_code == 422
    assert bad_country.json()["code"] == "VALIDATION_ERROR"

    missing_line = {key: value for key, value in _payload().items() if key != "line1"}
    assert (
        await client.post(f"{API}/addresses", headers=headers, json=missing_line)
    ).status_code == 422


async def test_address_isolation_between_users(client: AsyncClient, outbox: dict[str, str]) -> None:
    first = auth_headers(await register_and_login(client, outbox, "a@example.com"))
    second = auth_headers(await register_and_login(client, outbox, "b@example.com"))

    created = await client.post(f"{API}/addresses", headers=first, json=_payload())
    assert created.status_code == 201
    address_id = created.json()["id"]

    assert (await client.get(f"{API}/addresses", headers=second)).json() == []
    patch = await client.patch(
        f"{API}/addresses/{address_id}", headers=second, json={"label": "Hack"}
    )
    assert patch.status_code == 404
    assert patch.json()["code"] == "ADDRESS_NOT_FOUND"
    assert (await client.delete(f"{API}/addresses/{address_id}", headers=second)).status_code == 404

    still = (await client.get(f"{API}/addresses", headers=first)).json()
    assert len(still) == 1
    assert still[0]["label"] == "Home"
