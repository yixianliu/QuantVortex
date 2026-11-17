#!/usr/bin/env python
import os, sys

os.chdir(r"D:\PythonProject\QuantVortex")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR"] = "D:/PythonProject/QuantVortex/.pytest_tmp/sd-state"
os.environ["QUANTVORTEX_NO_PERSIST"] = "1"

sys.path.insert(0, r".")
from tests.e2e.test_market_sentiment import main

exit_code = main()
sys.exit(exit_code)