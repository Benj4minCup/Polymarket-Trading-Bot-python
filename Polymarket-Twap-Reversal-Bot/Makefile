.DEFAULT_GOAL := help
PYTHON ?= python3
CONFIG ?= config/default.yaml

.PHONY: help install run dry-run paper dashboard

help:
	@echo "TWAP reversal bot (Buy1/Buy2/Buy3; gates off in default.yaml)"
	@echo "  make install"
	@echo "  make run"
	@echo "  make dry-run"
	@echo "  make paper"
	@echo "  make dashboard"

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
