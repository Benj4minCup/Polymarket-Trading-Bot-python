.DEFAULT_GOAL := help
PYTHON ?= python3
CONFIG ?= config/default.yaml

.PHONY: help install run dry-run paper

help:
	@echo "Hug bot (multi-wallet buy1)"
	@echo "  make install    pip install -e ."
	@echo "  make run        polybot5m run"
	@echo "  make dry-run    log orders, do not send"
	@echo "  make paper      paper trading path"

install:
	$(PYTHON) -m pip install -e .

run:
	$(PYTHON) -m polybot5m run --config $(CONFIG)

dry-run:
	$(PYTHON) -m polybot5m run --config $(CONFIG) --dry-run

paper:
	$(PYTHON) -m polybot5m run --config $(CONFIG) --paper
