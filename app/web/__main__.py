from __future__ import annotations

import sys
from pathlib import Path


def main() -> None:
    """Launch the LatLon Scout Streamlit prototype."""
    from streamlit.web.cli import main as streamlit_main

    app_path = Path(__file__).with_name("streamlit_app.py")
    sys.argv = ["streamlit", "run", str(app_path), *sys.argv[1:]]
    raise SystemExit(streamlit_main())


if __name__ == "__main__":
    main()
