.PHONY: lint test

lint:
	bash scripts/secret_scan.sh

test:
	uv run --extra dev pytest
