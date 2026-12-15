from dotenv import load_dotenv

# Load project environment variables before importing the application.
load_dotenv()

from source.smartforward.cli import main

if __name__ == "__main__":
    main()
