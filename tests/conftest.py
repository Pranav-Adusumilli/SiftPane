"""Synchronization helpers for tests that run a real background worker."""

import threading

import pytest


@pytest.fixture
def watch_triage(monkeypatch):
    """Signal after the requested number of distinct triages have been published."""
    def watch(worker, count=1):
        done = threading.Event()
        lock = threading.Lock()
        completed = set()
        emit = worker._emit

        def observed(kind, event):
            emit(kind, event)
            if kind == "event_triaged":
                with lock:
                    completed.add(event.event_id)
                    if len(completed) >= count:
                        done.set()

        monkeypatch.setattr(worker, "_emit", observed)
        return done

    return watch
