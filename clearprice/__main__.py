"""Run the local server: python -m clearprice [--host HOST] [--port PORT]."""

import argparse

import uvicorn


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run("clearprice.web:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
