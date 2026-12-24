UV ?= uv
RUN = $(UV) run --locked

.PHONY: sync up up-monitoring migrate lint test scenarios reset live-smoke
sync:
	$(UV) sync --locked

up:
	$(RUN) python scripts/native.py

up-monitoring:
	$(RUN) python scripts/native.py --monitoring

migrate:
	$(RUN) python -m healing.bootstrap

lint:
	$(RUN) ruff check .
	$(RUN) ruff format --check .

test:
	$(RUN) python -m pytest -ra

scenarios:
	$(RUN) python -m pytest -m lab -ra tests/test_lab.py

reset:
	$(RUN) python -m healing.lab_cli reset

live-smoke:
	$(RUN) python -m healing.smoke $(LIVE_SMOKE_ARGS)

.PHONY: benchmark benchmark-live restore-drill check-monitoring
benchmark:
	$(RUN) python -m healing.benchmark

benchmark-live:
	$(RUN) python -m healing.benchmark --mode live

restore-drill:
	$(RUN) python -m healing.restore_drill

check-monitoring:
	$(RUN) python scripts/native.py --check-monitoring

.PHONY: source-archive
source-archive:
	git archive --format=zip --output=self-healing-source.zip HEAD
