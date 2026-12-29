export PYTHONPATH := src

.PHONY: test validate eval profile
test:
	python -m pytest

validate:
	python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json

eval:
	python -m enterprise_data_agent.eval --mode retrieval

profile:
	python -m enterprise_data_agent.cli profile --catalog testdata/fixture/catalog.json --config config/default.json --out out/profile
