.PHONY: setup up down migrate test test-integration test-concurrency simulate load-test lint format logs
setup:
	python scripts/configure.py --eval
up:
	docker compose up --build -d --wait
down:
	docker compose down
migrate:
	docker compose run --rm migrate
test test-integration:
	docker compose run --rm --build tests
test-concurrency:
	docker compose run --rm --build tests python -m pytest -q -k race
simulate:
	docker compose exec api python scripts/simulator.py --output /tmp/report.json
load-test:
	docker compose exec api python scripts/simulator.py --orders 300 --customers 300 --output /tmp/report.json
lint:
	ruff check .
	mypy app
format:
	ruff check --fix .
	ruff format .
logs:
	docker compose logs -f api worker beat
