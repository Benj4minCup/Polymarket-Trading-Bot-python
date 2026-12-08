.DEFAULT_GOAL := help
PYTHON ?= python3
CONFIG ?= config/default.yaml

.PHONY: help install run dry-run paper test

help:
	@echo "Hook bot (late-slug Buy1/Buy2 and Risk1/Risk2)"
	@echo "  make install"
	@echo "  make run"
	@echo "  make dry-run"
	@echo "  make paper"
	@echo "  make test"

install:
	$(PYTHON) -m pip install -e ".[dev]"

run:
	$(PYTHON) -m polybot5m run --config $(CONFIG)

dry-run:
	$(PYTHON) -m polybot5m run --config $(CONFIG) --dry-run

paper:
	$(PYTHON) -m polybot5m run --config $(CONFIG) --paper

test:
	$(PYTHON) -m pytest -q
