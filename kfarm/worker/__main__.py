"""Run the KFARM worker with its local JSON configuration."""

import json
import logging
import os
import signal
from pathlib import Path

from ..domain import origin
from .runtime import Agent


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = json.loads(Path(os.environ["KFARM_AGENT_CONFIG"]).read_text())
    lab = os.getenv("KFARM_LAB") == "1"
    public = origin(settings["public"], allow_http=lab or settings.get("allow_http") is True)
    agent = Agent(settings["worker_id"], settings["token"], public,
                  origin(settings["catalog"], lab), Path(settings["storage"]), settings.get("threads", 16),
                  settings.get("ca") or None)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: agent.stop.set())
    agent.run()


if __name__ == "__main__":
    main()
