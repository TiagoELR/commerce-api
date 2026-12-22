"""Outbox worker loop, metrics startup and CLI argument handling."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import app.worker as worker_module
from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _stub_observability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_module, "configure_observability", lambda **_kwargs: None)
    monkeypatch.setattr(worker_module, "shutdown_observability", lambda: None)


class _FakeEvent:
    def __init__(self) -> None:
        self._set = False
        self.wait_calls = 0

    def set(self) -> None:
        self._set = True

    def is_set(self) -> bool:
        return self._set

    async def wait(self) -> bool:
        self.wait_calls += 1
        if not self._set and self.wait_calls == 1:
            raise TimeoutError
        return True


class _FakeLoop:
    def __init__(self) -> None:
        self.handlers: dict[object, object] = {}

    def add_signal_handler(self, sig: object, callback: object) -> None:
        self.handlers[sig] = callback


def _install_fake_asyncio(monkeypatch: pytest.MonkeyPatch) -> list[_FakeEvent]:
    events: list[_FakeEvent] = []

    class _Event(_FakeEvent):
        def __init__(self) -> None:
            super().__init__()
            events.append(self)

    fake_asyncio = SimpleNamespace(
        Event=_Event,
        get_running_loop=lambda: _FakeLoop(),
        wait_for=asyncio.wait_for,
    )
    monkeypatch.setattr(worker_module, "asyncio", fake_asyncio)
    return events


def test_worker_main_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []

    async def fake_run(*, once: bool = False) -> None:
        calls.append(once)

    monkeypatch.setattr(worker_module, "run", fake_run)

    assert worker_module.main(["--once"]) == 0
    assert calls == [True]


async def test_worker_loop_starts_metrics_and_exits_on_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _install_fake_asyncio(monkeypatch)
    ports: list[int] = []
    dispatch_calls: list[int] = []

    async def noop() -> None:
        return None

    async def fake_dispatch() -> int:
        dispatch_calls.append(1)
        events[0].set()
        return 1

    monkeypatch.setattr(worker_module, "start_http_server", lambda port: ports.append(port))
    monkeypatch.setattr(worker_module, "dispatch_batch", fake_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", noop)

    await worker_module.run(once=False)

    assert dispatch_calls == [1]
    assert ports == [get_settings().worker_metrics_port]


async def test_worker_loop_survives_metrics_error_and_empty_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _install_fake_asyncio(monkeypatch)
    dispatch_calls: list[int] = []

    async def noop() -> None:
        return None

    def fail_metrics(_port: int) -> None:
        raise OSError("port already in use")

    async def fake_dispatch() -> int:
        dispatch_calls.append(1)
        if len(dispatch_calls) > 1:
            events[0].set()
        return 0

    monkeypatch.setattr(worker_module, "start_http_server", fail_metrics)
    monkeypatch.setattr(worker_module, "dispatch_batch", fake_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", noop)

    await worker_module.run(once=False)

    assert dispatch_calls == [1, 1]
    assert events[0].wait_calls == 2


async def test_worker_loop_survives_batch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _install_fake_asyncio(monkeypatch)
    dispatch_calls: list[int] = []

    async def noop() -> None:
        return None

    async def flaky_dispatch() -> int:
        dispatch_calls.append(1)
        if len(dispatch_calls) == 1:
            raise RuntimeError("database unavailable")
        events[0].set()
        return 1

    monkeypatch.setattr(worker_module, "start_http_server", lambda _port: None)
    monkeypatch.setattr(worker_module, "dispatch_batch", flaky_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", noop)

    await worker_module.run(once=False)

    assert dispatch_calls == [1, 1]
    assert events[0].wait_calls == 1


async def test_worker_once_propagates_batch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _install_fake_asyncio(monkeypatch)
    disposed: list[bool] = []

    async def noop() -> None:
        return None

    async def broken_dispatch() -> int:
        raise RuntimeError("database offline")

    async def dispose() -> None:
        disposed.append(True)

    monkeypatch.setattr(worker_module, "dispatch_batch", broken_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", dispose)

    with pytest.raises(RuntimeError, match="database offline"):
        await worker_module.run(once=True)

    assert events[0].wait_calls == 0
    assert disposed == [True]


async def test_worker_survives_engine_dispose_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _install_fake_asyncio(monkeypatch)

    async def fake_dispatch() -> int:
        events[0].set()
        return 1

    async def broken_dispose() -> None:
        raise RuntimeError("engine dispose failed")

    monkeypatch.setattr(worker_module, "start_http_server", lambda _port: None)
    monkeypatch.setattr(worker_module, "dispatch_batch", fake_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", broken_dispose)

    await worker_module.run(once=False)

    assert events[0].is_set()


async def test_worker_configures_observability_and_flushes_on_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _install_fake_asyncio(monkeypatch)
    calls: list[tuple[str, dict[str, object] | None]] = []
    disposed: list[bool] = []

    async def fake_dispatch() -> int:
        events[0].set()
        return 1

    async def dispose() -> None:
        disposed.append(True)

    monkeypatch.setattr(
        worker_module,
        "configure_observability",
        lambda **kwargs: calls.append(("configure", kwargs)),
    )
    monkeypatch.setattr(
        worker_module, "shutdown_observability", lambda: calls.append(("shutdown", None))
    )
    monkeypatch.setattr(worker_module, "start_http_server", lambda _port: None)
    monkeypatch.setattr(worker_module, "dispatch_batch", fake_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", dispose)

    await worker_module.run(once=False)

    expected_name = f"{get_settings().otel_service_name}-worker"
    assert calls == [("configure", {"service_name": expected_name}), ("shutdown", None)]
    assert disposed == [True]


async def test_worker_survives_observability_shutdown_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _install_fake_asyncio(monkeypatch)
    disposed: list[bool] = []

    async def fake_dispatch() -> int:
        events[0].set()
        return 1

    async def dispose() -> None:
        disposed.append(True)

    def broken_shutdown() -> None:
        raise RuntimeError("observability flush failed")

    monkeypatch.setattr(worker_module, "shutdown_observability", broken_shutdown)
    monkeypatch.setattr(worker_module, "start_http_server", lambda _port: None)
    monkeypatch.setattr(worker_module, "dispatch_batch", fake_dispatch)
    monkeypatch.setattr(worker_module, "dispose_engine", dispose)

    await worker_module.run(once=False)

    assert disposed == [True]
