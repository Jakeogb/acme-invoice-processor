"""Run the invoice process from the command line.

Regular mode (real AI, needs a key in .env):
    python main.py --invoice_path=data/invoices/invoice_1001.txt
Offline mode (stand-in code, no AI, key or internet):
    python main.py --invoice_path=data/invoices/invoice_1001.txt --offline
"""

import sys

from invoice_processor.cli import main

if __name__ == "__main__":
    sys.exit(main())
