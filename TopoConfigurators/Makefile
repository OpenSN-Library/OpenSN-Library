PYTHON ?= python3

test:
	PYTHONPATH=. $(PYTHON) -m unittest discover -s opensn/tests -t . -v
	PYTHONPATH=. $(PYTHON) -m unittest tests.test_standard_smoke tests.test_standard_fixes tests.test_standard_declarative -v

check:
	$(PYTHON) opensn/tools/check_contract.py

probe:
	$(PYTHON) opensn/tools/probe_etcd_api.py

trace:
	$(PYTHON) opensn/tools/check_trace_sdk.py

etcd-check:
	$(PYTHON) opensn/tools/check_etcd_sdk.py

benchmark:
	$(PYTHON) opensn/tools/benchmark_planner.py

sync:
	./sync_sdk.sh

.PHONY: test check probe trace etcd-check benchmark sync
