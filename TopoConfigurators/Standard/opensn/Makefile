PYTHON ?= python3

test:
	cd .. && PYTHONPATH=. $(PYTHON) -m unittest discover -s opensn/tests -t . -v

check:
	$(PYTHON) opensn/tools/check_contract.py

probe:
	$(PYTHON) opensn/tools/probe_etcd_api.py

trace:
	$(PYTHON) opensn/tools/check_trace_sdk.py opensn/tests/fixtures/contract_v1

etcd-check:
	$(PYTHON) opensn/tools/check_etcd_sdk.py

benchmark:
	$(PYTHON) opensn/tools/benchmark_planner.py

.PHONY: test check probe trace etcd-check benchmark
