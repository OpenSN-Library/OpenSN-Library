PYTHON ?= python3

test:
	PYTHONPATH=.. $(PYTHON) -m unittest opensn.tests.test_units opensn.tests.test_schema opensn.tests.test_write opensn.tests.test_provisioning opensn.tests.test_flow opensn.tests.test_store opensn.tests.test_editing opensn.tests.test_declarative -v

check:
	$(PYTHON) opensn/tools/check_contract.py

probe:
	$(PYTHON) opensn/tools/probe_etcd_api.py

trace:
	$(PYTHON) opensn/tools/check_trace_sdk.py

etcd-check:
	$(PYTHON) opensn/tools/check_etcd_sdk.py

.PHONY: test check probe trace etcd-check
