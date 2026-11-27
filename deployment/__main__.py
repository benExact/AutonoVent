"""Allow python -m deployment from the repository folder."""

from deployment.deploy import main

if __name__ == "__main__":
    raise SystemExit(main())
