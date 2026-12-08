.DEFAULT_GOAL := help
PYTHON ?= python3
CONFIG ?= config/default.yaml

.PHONY: help install run dry-run paper dashboard test

help:
	@echo "TWAP end-cycle sniper (pre-signed Buy1 and risk orders)"
	@echo "  make install"
	@echo "  make run        respects bot.dry_run in YAML (default true)"
	@echo "  make dry-run"
	@echo "  make paper"
	@echo "  make dashboard"
	@echo "  make test"

install:
	$(PYTHON) -m pip install -e ".[dev]"

run:
	$(PYTHON) -m polybot5m run --config $(CONFIG)

dry-run:
	$(PYTHON) -m polybot5m run --config $(CONFIG) --dry-run

paper:
	$(PYTHON) -m polybot5m run --config $(CONFIG) --paper

dashboard:
	$(PYTHON) -m polybot5m.dashboard.cli

test:
	$(PYTHON) -m pytest -q
