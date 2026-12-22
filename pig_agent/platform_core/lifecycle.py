"""Lifecycle shared by agent handlers and registered tool calls."""
from dataclasses import dataclass
from time import perf_counter
from typing import Callable
from uuid import uuid4
import logging


@dataclass(frozen=True)
class Invocation:
    id: str
    kind: str
    capability: str
    parent: str | None = None


@dataclass(frozen=True)
class Hooks:
    before: Callable[[Invocation],None] = lambda _:None
    verify: Callable[[Invocation,object],None] = lambda _call,_result:None
    on_error: Callable[[Invocation,Exception],None] = lambda _call,_error:None
    on_finish: Callable[[Invocation],None] = lambda _:None


class Lifecycle:
    """Observers receive immutable metadata only. Policy and validation run before execution."""
    def __init__(self, emit=None, cancelled=None, hooks=()):
        self.emit = emit or (lambda event: None)
        self.cancelled = cancelled or (lambda: False)
        self.hooks = tuple(hooks)

    def call(self, kind, capability, execute: Callable, *, authorize=lambda: None,
             validate=lambda: None, verify=lambda result: result, parent=None):
        call = Invocation(uuid4().hex, kind, capability, parent)
        started = perf_counter()
        def event(phase, **fields):
            try:
                self.emit(dict(invocation=call.id, kind=call.kind, capability=call.capability,
                               parent=call.parent, phase=phase, elapsed_ms=round((perf_counter()-started)*1000,3),
                               **fields))
            except Exception:
                logging.getLogger(__name__).warning("Lifecycle observation failed")
        def notify(callback,*args):
            try:
                callback(*args)
            except Exception:
                logging.getLogger(__name__).warning("Lifecycle cleanup callback failed")
        event("requested")
        try:
            if self.cancelled():
                raise RuntimeError("执行已取消")
            authorize()
            event("authorized")
            validate()
            for hook in self.hooks:
                hook.before(call)
            event("validated")
            if self.cancelled():
                raise RuntimeError("执行已取消")
            event("started")
            result = execute()
            result = verify(result)
            for hook in reversed(self.hooks):
                hook.verify(call,result)
            event("verified")
            event("completed")
            return result
        except Exception as exc:
            event("failed",error=type(exc).__name__)
            for hook in reversed(self.hooks):
                notify(hook.on_error,call,exc)
            raise
        finally:
            for hook in reversed(self.hooks):
                notify(hook.on_finish,call)
            event("settled")
