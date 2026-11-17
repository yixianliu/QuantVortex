#!/usr/bin/env python3
import sys
sys.path.insert(0, r"D:\PythonProject\QuantVortex")

# Test 1: Compile auto_evolve.py
import py_compile
try:
    py_compile.compile(r"D:\PythonProject\QuantVortex\futures_quant\strategy\auto_evolve.py", doraise=True)
    print("✓ auto_evolve.py: Syntax OK")
except py_compile.PyCompileError as e:
    print(f"✗ auto_evolve.py: Syntax Error - {e}")
    sys.exit(1)

# Test 2: Compile backtest_page.py
try:
    py_compile.compile(r"D:\PythonProject\QuantVortex\futures_quant\ui\backtest_page.py", doraise=True)
    print("✓ backtest_page.py: Syntax OK")
except py_compile.PyCompileError as e:
    print(f"✗ backtest_page.py: Syntax Error - {e}")
    sys.exit(1)

# Test 3: Import tests
print("\n--- Import tests ---")
try:
    from futures_quant.strategy import auto_evolve
    print("✓ auto_evolve module import OK")
    
    # Check key functions exist
    assert hasattr(auto_evolve, 'trigger_evolution_from_backtest'), "trigger_evolution_from_backtest not found"
    assert hasattr(auto_evolve, 'feed_best_strategies_to_prediction'), "feed_best_strategies_to_prediction not found"
    assert hasattr(auto_evolve, 'auto_tune_parameters_from_history'), "auto_tune_parameters_from_history not found"
    print("✓ Key functions exist in auto_evolve")
    
    # Check load_profitable has limit and sort_by
    import inspect
    sig = inspect.signature(auto_evolve.load_profitable)
    assert 'limit' in sig.parameters, "load_profitable should have 'limit' parameter"
    assert 'sort_by' in sig.parameters, "load_profitable should have 'sort_by' parameter"
    print("✓ load_profitable has limit and sort_by parameters")
    
    # Check save_profitable has merge_mode
    sig = inspect.signature(auto_evolve.save_profitable)
    assert 'merge_mode' in sig.parameters, "save_profitable should have 'merge_mode' parameter"
    print("✓ save_profitable has merge_mode parameter")
    
except Exception as e:
    print(f"✗ Import test failed: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)

try:
    from futures_quant.ui import backtest_page
    print("✓ backtest_page module import OK")
    
    # Check DetailCollapsiblePanel exists
    assert hasattr(backtest_page, 'DetailCollapsiblePanel'), "DetailCollapsiblePanel not found"
    print("✓ DetailCollapsiblePanel class exists")
    
except Exception as e:
    print(f"✗ backtest_page import test failed: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)

print("\n✓✓✓ All verification tests passed!")