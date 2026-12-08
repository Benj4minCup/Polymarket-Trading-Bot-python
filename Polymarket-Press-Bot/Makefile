.DEFAULT_GOAL := help
PYTHON ?= python3
CONFIG ?= config/default.yaml

.PHONY: help install press dry-run monitor test

help:
	@echo "Press bot (keyboard limit orders)"
	@echo "  make install"
	@echo "  make press      interactive hotkeys (needs a TTY)"
	@echo "  make dry-run    press without sending orders"
	@echo "  make monitor    polybot5m run"
	@echo "  make test"

install:
	$(PYTHON) -m pip install -e ".[dev]"

press:
	$(PYTHON) -m polybot5m press --config $(CONFIG)

dry-run:
	$(PYTHON) -m polybot5m press --config $(CONFIG) --dry-run

monitor:
	$(PYTHON) -m polybot5m run --config $(CONFIG)

test:
	$(PYTHON) -m pytest -q
