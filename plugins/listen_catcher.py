from pyrogram import filters, StopPropagation

from listener import Client, deliver


# This runs first (Group -100). If a listen() call is waiting,
# then a normal (non-command) message is delivered to it, and no other handlers are executed.
@Client.on_message(filters.incoming, group=-100)
async def catch_for_listener(client, message):
    text = message.text or message.caption or ""
    if text.startswith("/"):
        return  # commands hamesha handlers tak jayein
    if deliver(message):
        raise StopPropagation
