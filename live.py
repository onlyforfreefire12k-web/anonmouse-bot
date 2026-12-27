"""
Anonymous Chat — entry point for Render (Web Service).

Starts:
  1. A Flask health server in a DAEMON background thread
     (GET / and GET /health) — this is what keeps Render's port check happy.
  2. Exactly ONE Telegram long-polling loop (bot.infinity_polling())
     in the MAIN thread.

NO webhooks, NO webhook endpoints, NO webhook secrets, NO webhook
registration, NO Gunicorn, NO multiple workers. Single process only.

Start command on Render:  python live.py
"""

import logging
import os
import threading

from flask import Flask, jsonify

import bot as anonymous_chat_bot  # bot logic lives in bot.py

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("live")

# ---------------------------------------------------------------------------
# Flask health server
# ---------------------------------------------------------------------------
app = Flask(__name__)


@app.route("/")
def index():
    return "Anonymous Chat Bot is Running! 🤍"


@app.route("/health")
def health():
    return jsonify({"status": "ok", "bot": "Anonymous Chat"}), 200


def start_health_server():
    """Run Flask in a daemon thread. Render injects the PORT env var."""
    port = int(os.environ.get("PORT", 10000))
    logger.info("Health server starting on 0.0.0.0:%s (daemon thread)", port)
    # use_reloader=False is IMPORTANT: the reloader would spawn a second
    # process and therefore a second polling loop.
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # 1. Health server in a daemon background thread.
    health_thread = threading.Thread(
        target=start_health_server, name="health-server", daemon=True
    )
    health_thread.start()

    # 2. Polling runs EXACTLY ONCE, in the MAIN thread.
    #    bot.run() removes any previously configured Telegram webhook
    #    before polling and then blocks here forever.
    anonymous_chat_bot.run()
