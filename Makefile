.DEFAULT_GOAL := run

UV ?= uv

.PHONY: run install browser-login test check

run:
	$(UV) run --locked python start.py

install:
	$(UV) sync --locked

browser-login:
	$(UV) run --locked python browser_login.py

test:
	$(UV) run --locked python -m unittest discover -s tests -v

check:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .
