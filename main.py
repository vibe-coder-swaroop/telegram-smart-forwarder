
import asyncio
import os

from source.core.Bot import Bot
from source.utils.Console import Terminal
from source.utils.Constants import (
    SESSION_FOLDER_PATH,
    RESOURCE_FILE_PATH,
    MEDIA_FOLDER_PATH,
)

console = Terminal.console


async def run_bot():
    bot = Bot()
    await bot.start()


def main():
    os.makedirs(RESOURCE_FILE_PATH, exist_ok=True)
    os.makedirs(MEDIA_FOLDER_PATH, exist_ok=True)
    os.makedirs(SESSION_FOLDER_PATH, exist_ok=True)

    try:
        asyncio.run(run_bot())

    except KeyboardInterrupt:
        console.print("\n[bold yellow]Bot stopped by user.[/bold yellow]")

    except Exception as e:
        console.print(f"[bold red]Error:[/bold red] {e}")


if __name__ == "__main__":
    main()
