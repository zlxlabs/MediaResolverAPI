.PHONY: lint test

lint:
	uv run --extra dev pytest -q tests/test_security_contract_and_guards.py

test:
	uv run --extra dev pytest
