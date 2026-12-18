"""PyInstaller entry point. Runs the app as a package so its relative imports work."""
from ds3modmanager.app import main

if __name__ == "__main__":
    raise SystemExit(main())
