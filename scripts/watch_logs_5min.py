#!/usr/bin/env python3
"""Watch beowned logs for 5 minutes."""
import os
import sys
import time

LOG = os.environ.get("BEOWNED_LOG", "/tmp/beowned_uvicorn.log")
DURATION = int(os.environ.get("WATCH_SECONDS", "300"))

def main():
    print(f"Watching {LOG} for {DURATION} seconds... (Ctrl+C to stop early)")
    if not os.path.exists(LOG):
        print(f"Log not found: {LOG}")
        sys.exit(1)
    with open(LOG, "r", errors="replace") as f:
        f.seek(0, 2)  # end
        end_time = time.time() + DURATION
        try:
            while time.time() < end_time:
                line = f.readline()
                if line:
                    print(line, end="")
                else:
                    time.sleep(0.2)
        except KeyboardInterrupt:
            print("\nStopped early.")
    print("\nDone watching.")

if __name__ == "__main__":
    main()
