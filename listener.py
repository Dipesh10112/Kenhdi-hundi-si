"""
A concise replacement for `wait_for`: simply `bot.listen(chat_id=..., timeout=...)`.
Importing it adds the `listen` method to `pyrogram.Client`.
"""
import asyncio

from pyrogram import Client

_waiters: dict[int, list[asyncio.Future]] = {}  # chat_id -> [future, ...]
_button_waiters: dict[int, list[asyncio.Future]] = {}  # chat_id -> [future, ...]


class ListenerCancelled(Exception):
    """Raised when an active login/setup listener or button prompt is cancelled by /cancel."""


async def _listen(self, chat_id, timeout=None, **kwargs):
    """Us chat ka agla (non-command) message wait karo. Timeout par asyncio.TimeoutError."""
    chat_id = int(chat_id)
    fut = asyncio.get_running_loop().create_future()
    _waiters.setdefault(chat_id, []).append(fut)
    try:
        return await asyncio.wait_for(fut, timeout)
    finally:
        lst = _waiters.get(chat_id, [])
        if fut in lst:
            lst.remove(fut)
        if not lst:
            _waiters.pop(chat_id, None)


def register_waiter(chat_id, fut: asyncio.Future):
    """Register an inline-button future so /cancel can abort it immediately."""
    cid = int(chat_id)
    _button_waiters.setdefault(cid, []).append(fut)


def unregister_waiter(chat_id, fut: asyncio.Future):
    """Remove an inline-button future from active cancellation tracking."""
    cid = int(chat_id)
    lst = _button_waiters.get(cid, [])
    if fut in lst:
        lst.remove(fut)
    if not lst:
        _button_waiters.pop(cid, None)


def has_active_waiters(chat_id) -> bool:
    """Return True if the chat has any pending bot.listen or button-click waiter."""
    cid = int(chat_id)
    return any(not f.done() for f in _waiters.get(cid, [])) or any(
        not f.done() for f in _button_waiters.get(cid, [])
    )


def cancel_waiters(chat_id) -> int:
    """Cancel all active login/setup text and button waiters in chat_id."""
    cid = int(chat_id)
    cancelled = 0
    for pool in (_waiters, _button_waiters):
        futs = pool.pop(cid, [])
        for fut in futs:
            if not fut.done():
                fut.set_exception(ListenerCancelled("Cancelled by user"))
                cancelled += 1
    return cancelled


def deliver(message):
    """True agar message kisi listener ko de diya gaya."""
    for fut in _waiters.get(message.chat.id, []):
        if not fut.done():
            fut.set_result(message)
            return True
    return False


Client.listen = _listen

__all__ = [
    "Client",
    "ListenerCancelled",
    "cancel_waiters",
    "deliver",
    "has_active_waiters",
    "register_waiter",
    "unregister_waiter",
]
