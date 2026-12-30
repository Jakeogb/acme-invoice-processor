"""Open the app, then visit http://127.0.0.1:8000

Regular mode (real AI, needs a key in .env):              python web.py
Offline mode (stand-in code, no AI, key or internet):     python web.py --offline
"""

import sys

from invoice_processor.web import main

if __name__ == "__main__":
    sys.exit(main())
