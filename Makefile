.PHONY: lint test

lint:
	uv run --no-project --with pytest pytest -q tests/test_security_contract_and_guards.py

test:
	uv run --extra dev pytest
