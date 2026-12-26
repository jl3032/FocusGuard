# Entry point on the PARENT's Mac, run as: python -I parent.py [open]
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from focusguard.parent import main  # noqa: E402

sys.exit(main(sys.argv))
