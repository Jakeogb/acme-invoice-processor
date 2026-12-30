"""Open the local web page: python web.py, then visit http://127.0.0.1:8000"""

import sys

from invoice_processor.web import main

if __name__ == "__main__":
    sys.exit(main())
