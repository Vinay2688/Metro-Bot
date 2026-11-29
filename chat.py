import asyncio
from bot import MetroBot

async def main():
    bot = MetroBot()
    names = await bot.start()
    print("Connected. Tools:", names)
    print("Ask about buses. Type 'quit' to exit.")
    print("Test location with:  /loc 39.1015 -84.5108   (just /loc to clear)\n")

    messages = bot.new_conversation()
    loc = None
    try:
        while True:
            user = input("You: ").strip()
            if user.lower() in {"quit", "exit"}:
                break
            if not user:
                continue
            if user.startswith("/loc"):
                parts = user.split()
                try:
                    loc = (float(parts[1]), float(parts[2])) if len(parts) >= 3 else None
                except ValueError:
                    print("Usage: /loc 39.1015 -84.5108\n")
                    continue
                print("Location set.\n" if loc else "Location cleared.\n")
                continue
            answer = await bot.ask(messages, user, location=loc,
                                   on_tool=lambda n, a: print(f"  [calling tool {n} {a}]"))
            print("Bot:", answer, "\n")
    finally:
        await bot.stop()

asyncio.run(main())