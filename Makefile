export PYTHONPATH := src

.PHONY: test validate profile
test:
	python -m pytest

validate:
	python -m enterprise_data_agent.cli validate --pack models --catalog testdata/fixture/catalog.json

profile:
	python -m enterprise_data_agent.cli profile --catalog testdata/fixture/catalog.json --config config/default.json --out out/profile
