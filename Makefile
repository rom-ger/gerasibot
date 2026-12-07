.DEFAULT_GOAL := run

UV ?= uv

.PHONY: run install browser-login cookies-setup cookies-status cookies-serve test check

run:
	$(UV) run --locked python start.py

install:
	$(UV) sync --locked

browser-login:
	$(UV) run --locked python browser_login.py

cookies-setup:
	$(UV) run --locked python cookies_bridge.py setup

cookies-status:
	$(UV) run --locked python cookies_bridge.py status

cookies-serve:
	$(UV) run --locked python cookies_bridge.py serve

test:
	$(UV) run --locked python -m unittest discover -s tests -v

check:
	$(UV) run --locked ruff check .
	$(UV) run --locked ruff format --check .
