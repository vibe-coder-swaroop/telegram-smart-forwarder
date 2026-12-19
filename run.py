from dotenv import load_dotenv

# Load project environment variables before importing the application.
load_dotenv()

from source.smartforward import progress
from source.smartforward.cli import main

# Apply optional production tuning (uvloop/cryptg) before asyncio.run creates the event loop.
progress.apply_runtime_tuning()

if __name__ == "__main__":
    main()
