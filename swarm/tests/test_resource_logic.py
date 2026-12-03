"""Границы квот и неизменность исходных данных при отказе."""
import ast
from pathlib import Path

import pytest

from pattern.resource_logic import (
    all_budgets_fit, change_resources, fits, same_resources, zero_resources,
)


def vector(count=3, disk=40, ram=768, cpu=1500):
    return dict(vm_count=count, disk_bytes=disk, ram_mib=ram, cpu_mcpu=cpu)


def test_request_fits_exact_remaining_budget():
    assert fits(vector(), vector(1, 8, 256, 500),
                vector(1, 4, 256, 500), vector(1, 28, 256, 500))


@pytest.mark.parametrize("name", ["vm_count", "disk_bytes", "ram_mib", "cpu_mcpu"])
def test_each_resource_can_independently_reject_request(name):
    limits = vector()
    request = vector(1, 4, 256, 500)
    request[name] = limits[name] + 1
    assert not fits(limits, zero_resources(), zero_resources(), request)


@pytest.mark.parametrize("value", [True, -1, 1.5, "1"])
def test_invalid_resource_value_fails_closed(value):
    request = vector(1, 4, 256, 500)
    request["ram_mib"] = value
    assert not fits(vector(), zero_resources(), zero_resources(), request)


def test_missing_resource_fails_closed():
    request = vector(1, 4, 256, 500)
    del request["cpu_mcpu"]
    assert not fits(vector(), zero_resources(), zero_resources(), request)


def test_project_limit_rejects_despite_free_server_budget():
    budgets = [
        dict(limits=vector(), allocated=zero_resources(), reserved=zero_resources()),
        dict(limits=vector(count=1), allocated=zero_resources(),
             reserved=vector(1, 4, 256, 500)),
    ]
    assert not all_budgets_fit(budgets, vector(1, 4, 256, 500))


def test_underflow_does_not_modify_original_vector():
    before = vector(1, 4, 256, 500)
    with pytest.raises(RuntimeError, match="negative_accounting"):
        change_resources(before, vector(2, 4, 256, 500), -1)
    assert before == vector(1, 4, 256, 500)


def test_completed_reservation_transfers_without_changing_total():
    request = vector(1, 4, 256, 500)
    reserved = change_resources(zero_resources(), request, 1)
    allocated = change_resources(zero_resources(), request, 1)
    released = change_resources(reserved, request, -1)
    assert allocated == request
    assert released == zero_resources()
    assert reserved == request


def test_resource_confirmation_rejects_boolean_and_unknown_fields():
    expected = vector(1, 4, 256, 500)
    assert same_resources(expected, expected)
    assert not same_resources(expected | {"vm_count": True}, expected)
    assert not same_resources(expected | {"unexpected": 1}, expected)
    assert not same_resources(expected | {"ram_mib": 512}, expected)
    assert not same_resources(None, expected)


def test_algorithm_module_has_no_library_imports_or_aggregate_helpers():
    source = Path(__file__).parents[1] / "pattern/resource_logic.py"
    tree = ast.parse(source.read_text())
    for node in ast.walk(tree):
        assert not isinstance(node, (ast.Import, ast.ImportFrom))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"sum", "any", "all", "min", "max", "sorted"}
