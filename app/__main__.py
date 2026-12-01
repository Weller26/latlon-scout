import sys

from dotenv import load_dotenv

from app.cli.arguments import parse_args
from app.geodata import GeodataProviderError


def main() -> None:
    load_dotenv()
    args = parse_args()
    try:
        print(args.handler(args))
    except (GeodataProviderError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
