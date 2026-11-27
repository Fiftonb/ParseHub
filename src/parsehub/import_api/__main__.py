from .config import ImportApiConfig
from .server import run_server


def main() -> None:
    run_server(ImportApiConfig.from_env())


if __name__ == "__main__":
    main()
