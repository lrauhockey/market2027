"""Market 2027 Flask app."""
import argparse

from flask import Flask, render_template

import config  # noqa: F401  loads .env before the app is built


def create_app():
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template("index.html")

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the Market 2027 dev server.")
    parser.add_argument("--port", type=int, default=5080, help="port to listen on (default: 5080)")
    args = parser.parse_args()
    create_app().run(host="127.0.0.1", port=args.port)
