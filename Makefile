.DEFAULT_GOAL := run

UV ?= uv

.PHONY: run install browser-login cookies-setup cookies-status cookies-serve test check service-install service-start service-stop service-status

run:
	$(UV) run --locked python start.py

install:
	$(UV) sync --locked

service-install:
	$(UV) run --locked python macos_service.py install

service-start:
	$(UV) run --locked python macos_service.py start

service-stop:
	$(UV) run --locked python macos_service.py stop

service-status:
	$(UV) run --locked python macos_service.py status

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
