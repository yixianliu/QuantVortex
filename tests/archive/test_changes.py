#!/usr/bin/env python3
"""Test script to verify the changes work correctly."""

import sys
import os

sys.path.insert(0, r"D:\PythonProject\QuantVortex")

def test_auto_evolve_import():
    """Test that auto_evolve module can be imported and key functions exist."""
    from futures_quant.strategy import auto_evolve
    
    # Check key functions exist
    assert hasattr(auto_evolve, 'trigger_evolution_from_backtest'), "trigger_evolution_from_backtest not found"
    assert hasattr(auto_evolve, 'feed_best_strategies_to_prediction'), "feed_best_strategies_to_prediction not found"
    assert hasattr(auto_evolve, 'auto_tune_parameters_from_history'), "auto_tune_parameters_from_history not found"
    assert hasattr(auto_evolve, 'load_profitable'), "load_profitable not found"
    assert hasattr(auto_evolve, 'save_profitable'), "save_profitable not found"
    
    # Check load_profitable has new parameters
    import inspect
    sig = inspect.signature(auto_evolve.load_profitable)
    assert 'limit' in sig.parameters, "load_profitable should have 'limit' parameter"
    assert 'sort_by' in sig.parameters, "load_profitable should have 'sort_by' parameter"
    assert 'merge_mode' in sig.parameters, "load_profitable should have 'merge_mode' parameter"
    
    # Check save_profitable has new parameters
    sig = inspect.signature(auto_evolve.save_profitable)
    assert 'merge_mode' in sig.parameters, "save_profitable should have 'merge_mode' parameter"
    
    print("✓ auto_evolve module tests passed")

def test_gui_import():
    """Test that backtest_page module can be imported."""
    from futures_quant.ui import backtest_page
    
    # Check key classes exist
    assert hasattr(backtest_page, 'DetailCollapsiblePanel'), "DetailCollapsiblePanel not found"
    
    print("✓ backtest_page module tests passed")

def test_syntax():
    """Test Python syntax is valid."""
    import py_compile
    py_compile.compile(r"D:\PythonProject\QuantVortex\futures_quant\strategy\auto_evolve.py", doraise=True)
    py_compile.compile(r"D:\PythonProject\QuantVortex\futures_quant\ui\backtest_page.py", doraise=True)
    print("✓ Syntax check passed")

if __name__ == "__main__":
    print("Running change verification tests...\n")
    test_syntax()
    test_auto_evolve_import()
    test_gui_import()
    print("\n✓ All verification tests passed!")