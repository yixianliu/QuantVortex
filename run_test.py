#!/usr/bin/env python
"""Run integration tests directly."""
import sys
sys.path.insert(0, r'd:\PythonProject\QuantVortex')

from futures_quant.tests.test_integration import *

import pytest

if __name__ == "__main__":
    exit_code = pytest.main([
        r'd:\PythonProject\QuantVortex\futures_quant\tests\test_integration.py',
        '-v', '--tb=short', '-p', 'no:anyio'
    ])
    sys.exit(exit_code)